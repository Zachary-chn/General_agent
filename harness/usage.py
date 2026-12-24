"""One client invocation per row. Reservations never span an open transaction."""

import json
from dataclasses import dataclass
from uuid import uuid4

from .store import Conflict


class RunStop(Exception):
    def __init__(self, reason: str, **details):
        super().__init__(reason)
        self.reason = reason
        self.details = details


@dataclass(frozen=True)
class Scope:
    run: str
    attempt: int
    branch: str = ""


def token_count(usage):
    tokens = usage.get("total_tokens") if usage else None
    return tokens if type(tokens) is int and tokens >= 0 else None


class Budget:
    """Single service owner, like Store and the scheduler ledger."""

    def __init__(self, store, policy):
        self.store = store
        self.db = store.db
        self.policy = policy
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS model_budgets(
                run TEXT PRIMARY KEY REFERENCES runs, token_limit INTEGER);
            CREATE TABLE IF NOT EXISTS model_calls(
                id TEXT PRIMARY KEY, run TEXT NOT NULL REFERENCES model_budgets,
                branch TEXT NOT NULL, attempt INTEGER NOT NULL, purpose TEXT NOT NULL,
                estimate INTEGER NOT NULL, tokens INTEGER, status TEXT NOT NULL,
                started REAL DEFAULT (unixepoch('subsec')), ended REAL,
                alias TEXT, detail TEXT);
            CREATE INDEX IF NOT EXISTS calls_by_run ON model_calls(run,branch,purpose);
            UPDATE model_calls SET status='unknown', ended=unixepoch('subsec')
                WHERE status='reserved';
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(model_calls)")}
        with self.db:
            for name in ("alias", "detail"):
                if name not in columns:
                    self.db.execute(f"ALTER TABLE model_calls ADD COLUMN {name} TEXT")

    def calls(self, rid):
        """Per physical client request. Null fields also cover historical rows."""
        rows = self.db.execute(
            """SELECT id AS request_id, run, branch, attempt, purpose, alias,
                      estimate, tokens, status, started, ended, detail
               FROM model_calls WHERE run=? ORDER BY rowid""",
            (rid,),
        )
        fields = (
            "duration_ms",
            "failure",
            "input_tokens",
            "output_tokens",
            "http_status",
            "correlated",
            "deployment_id",
            "actual_model",
            "retries",
            "fallbacks",
        )
        result = []
        for row in rows:
            call = dict(row)
            detail = json.loads(call.pop("detail") or "{}")
            call.update({name: detail.get(name) for name in fields})
            result.append(call)
        return result

    def check_active(self, scope):
        if not scope.branch:
            self.store.assert_active(scope.run, scope.attempt)
            return
        row = self.db.execute(
            """SELECT d.status FROM delegations d JOIN runs r ON d.run=r.id
               WHERE d.run=? AND d.id=? AND d.attempt=?
               AND (r.status='running' OR json_extract(d.request,'$.background')=1)""",
            (scope.run, scope.branch, scope.attempt),
        ).fetchone()
        if not row or row["status"] != "running":
            raise Conflict("Worker attempt is no longer active")

    def _totals(self, rid, branch=None):
        sql = """SELECT COUNT(*) AS calls, COALESCE(SUM(tokens),0) AS tokens,
            COALESCE(SUM(CASE WHEN status='reserved' THEN estimate ELSE 0 END),0) AS reserved,
            COUNT(*) FILTER(WHERE status='unknown') AS unknown_usage,
            COUNT(*) FILTER(WHERE status='reserved') AS in_flight,
            COUNT(*) FILTER(WHERE purpose='model') AS turns,
            COUNT(*) FILTER(WHERE purpose='summary') AS summaries
            FROM model_calls WHERE run=?"""
        params = [rid]
        if branch is not None:
            sql += " AND branch=?"
            params.append(branch)
        return dict(self.db.execute(sql, params).fetchone())

    def summary(self, rid):
        totals = self._totals(rid)
        row = self.db.execute(
            "SELECT token_limit FROM model_budgets WHERE run=?", (rid,)
        ).fetchone()
        limit = row[0] if row else self.policy.token_limit
        background = self.db.execute(
            """SELECT COUNT(*) FROM delegations WHERE run=?
            AND status IN ('queued','running','cancelling','interrupted')
            AND json_extract(request,'$.background')=1""",
            (rid,),
        ).fetchone()[0]
        return dict(
            totals,
            token_limit=limit,
            background_pending=background,
            overrun=max(0, totals["tokens"] - limit) if limit is not None else 0,
        )

    @staticmethod
    def _allow(totals, limit, estimate):
        if limit is None:
            return
        if totals["unknown_usage"]:
            raise RunStop("unknown_usage")
        remaining = limit - totals["tokens"] - totals["reserved"]
        if remaining < estimate:
            raise RunStop("token_limit", remaining=remaining, requested=estimate)

    def bind(self, rid):
        # A refusal of the very first request must not roll back the original
        # limit. It remains observable across restarts and policy changes.
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO model_budgets VALUES(?,?)",
                (rid, self.policy.token_limit),
            )

    def reserve(self, scope, purpose, estimate, *, branch_limit=None, alias=None):
        ident = uuid4().hex
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.check_active(scope)
            limit = self.db.execute(
                "SELECT token_limit FROM model_budgets WHERE run=?", (scope.run,)
            ).fetchone()[0]
            if limit != self.policy.token_limit:
                raise RunStop("configuration_changed", field="token_limit")
            if purpose == "compiled" and limit is not None:
                raise RunStop("unmetered_worker")
            self._allow(self._totals(scope.run), limit, estimate)
            if (
                not scope.branch
                and self._totals(scope.run, "")["turns"] >= self.policy.max_turns
            ):
                raise RunStop("turn_limit")
            if scope.branch and branch_limit is not None:
                self._allow(
                    self._totals(scope.run, scope.branch), branch_limit, estimate
                )
            self.db.execute(
                """INSERT INTO model_calls(id,run,branch,attempt,purpose,estimate,status,alias)
                VALUES(?,?,?,?,?,?,'reserved',?)""",
                (
                    ident,
                    scope.run,
                    scope.branch,
                    scope.attempt,
                    purpose,
                    estimate,
                    alias,
                ),
            )
        return ident

    def check_dispatch(self, scope, branch_limit):
        # A tool batch needs a subsequent model turn to consume its receipts.
        if (
            not scope.branch
            and self._totals(scope.run, "")["turns"] >= self.policy.max_turns
        ):
            raise RunStop("turn_limit")
        for branch, limit in [
            (None, self.policy.token_limit),
            (scope.branch, branch_limit),
        ]:
            if limit is not None and self._totals(scope.run, branch)["tokens"] >= limit:
                raise RunStop("token_limit", remaining=0)

    def settle(self, ident, tokens, *, detail=None):
        with self.db:
            return (
                self.db.execute(
                    """UPDATE model_calls SET tokens=?, status=?, ended=unixepoch('subsec'), detail=?
                   WHERE id=? AND status='reserved'""",
                    (
                        tokens,
                        "unknown" if tokens is None else "known",
                        json.dumps(detail or {}),
                        ident,
                    ),
                ).rowcount
                == 1
            )

    def check_spent(self, scope, branch_limit=None):
        self.check_active(scope)
        # Other live requests own their reservations. Only confirmed overrun
        # or unknown consumption blocks the current response.
        for branch, limit in [
            (None, self.policy.token_limit),
            (scope.branch, branch_limit),
        ]:
            if limit is None:
                continue
            totals = self._totals(scope.run, branch)
            if totals["unknown_usage"]:
                raise RunStop("unknown_usage")
            if totals["tokens"] > limit:
                raise RunStop("token_limit", overrun=totals["tokens"] - limit)
