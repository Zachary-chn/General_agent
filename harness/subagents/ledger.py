"""Durable task identities and transitions, owned by one event loop."""

import json
import time
from dataclasses import dataclass
from uuid import uuid4

from ..store import Conflict, Store
from .acceptance import Acceptance, recorded_acceptance

FINISHED = frozenset(
    {"succeeded", "failed", "timeout", "cancelled", "rejected", "blocked"}
)
ALLOWED = {
    "queued": {"running", "rejected", "failed", "cancelling", "timeout", "interrupted"},
    "running": {
        "succeeded",
        "failed",
        "timeout",
        "cancelling",
        "interrupted",
        "blocked",
    },
    "cancelling": {"cancelled", "interrupted"},
    "interrupted": {"queued", "blocked", "cancelled"},
}


@dataclass(frozen=True)
class Dispatch:
    run: str
    attempt: int
    message: str
    call: str
    ordinal: int


def decode(row):
    item = {**row, **{k: json.loads(row[k]) for k in ("artifacts", "request")}}
    report = recorded_acceptance(item)
    item["background"] = item["request"].get("background", False)
    item["acceptance"] = report
    item["usable_as_evidence"] = item["status"] == "succeeded" and report[
        "verdict"
    ] in {"not_requested", "passed"}
    return item


class Ledger:
    def __init__(self, store: Store):
        self.store = store
        self.db = store.db
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS delegations(
          id TEXT PRIMARY KEY, run TEXT NOT NULL REFERENCES runs, attempt INTEGER NOT NULL,
          message TEXT NOT NULL, call TEXT NOT NULL, ordinal INTEGER NOT NULL,
          role TEXT NOT NULL, request TEXT NOT NULL, fingerprint TEXT NOT NULL,
          status TEXT NOT NULL, reason TEXT, result TEXT, artifacts TEXT NOT NULL DEFAULT '[]',
          created REAL NOT NULL, started REAL, ended REAL, prepared INTEGER NOT NULL DEFAULT 0,
          turns INTEGER NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0,
          unknown_usage INTEGER NOT NULL DEFAULT 0, checkpoint TEXT NOT NULL,
          acceptance TEXT, UNIQUE(run,message,call));
        CREATE INDEX IF NOT EXISTS child_by_run ON delegations(run,status);
        """)
        if "acceptance" not in {
            col["name"] for col in store.all("PRAGMA table_info(delegations)")
        }:
            self.db.execute("ALTER TABLE delegations ADD COLUMN acceptance TEXT")
        for row in store.all(
            "SELECT * FROM delegations WHERE status IN ('queued','running','cancelling')"
        ):
            target = (
                "cancelled"
                if row["status"] == "cancelling" and row["reason"] != "shutdown"
                else "interrupted"
            )
            self.transition(row, target, "process_exit")

    def get(self, ident):
        rows = self.store.all("SELECT * FROM delegations WHERE id=?", ident)
        if not rows:
            raise KeyError(ident)
        return decode(rows[0])

    def background(self, thread: str, ident: str) -> dict:
        """Only detached tasks can be addressed across runs of one thread."""
        rows = self.store.all(
            """SELECT d.* FROM delegations d JOIN runs r ON d.run=r.id
               WHERE r.thread=? AND d.id=? AND json_extract(d.request,'$.background')=1""",
            thread,
            ident,
        )
        if not rows:
            raise KeyError(ident)
        return decode(rows[0])

    def background_tasks(self, thread: str, limit=20, offset=0) -> list[dict]:
        """Keep active tasks visible without loading answers into model context."""
        if not 1 <= limit <= 50 or offset < 0:
            raise ValueError("Invalid background page")
        return self.store.all(
            """SELECT d.id, d.run, d.role, d.status, d.turns, d.tokens
               FROM delegations d JOIN runs r ON d.run=r.id
               WHERE r.thread=? AND json_extract(d.request,'$.background')=1
               ORDER BY d.status IN ('queued','running','cancelling') DESC,
                        COALESCE(d.ended,d.created) DESC, d.rowid DESC LIMIT ? OFFSET ?""",
            thread,
            limit,
            offset,
        )

    def visible(self, run: dict, ident: str) -> dict:
        task = self.get(ident)
        if task["run"] == run["id"]:
            return task
        return self.background(run["thread"], ident)

    def children(self, run):
        return [
            decode(r)
            for r in self.store.all(
                """SELECT * FROM delegations WHERE run=?
               ORDER BY MIN(rowid) OVER (PARTITION BY message), ordinal""",
                run,
            )
        ]

    def batches(self, run: str) -> list[dict]:
        """One projection per model turn, without loading results or file snapshots."""
        records = self.store.all(
            """SELECT id, message, ordinal, role, status, reason, attempt, artifacts, acceptance,
                      json_remove(request, '$.instruction', '$.snapshot.user_request',
                                  '$.snapshot.evidence', '$.versions') AS request
                 FROM delegations WHERE run=?
                ORDER BY MIN(rowid) OVER (PARTITION BY message), ordinal""",
            run,
        )
        groups = {}
        for record in records:
            item = decode(record)
            dispatch = item.pop("message")
            request = item.pop("request")
            refs = request.get("evidence", ()) if "snapshot" in request else ()
            item["acceptance"] = item["acceptance"]["verdict"]
            item["depends_on"] = list(dict.fromkeys(refs))
            groups.setdefault(dispatch, []).append(item)
        return [{"dispatch": key, "tasks": tasks} for key, tasks in groups.items()]

    def _event(self, row):
        self.store._add(
            row["run"],
            "child",
            {
                "child": row["id"],
                "background": row["background"],
                "call": row["call"],
                "message": row["message"],
                "role": row["role"],
                "attempt": row["attempt"],
                "status": row["status"],
                "reason": row["reason"],
                "acceptance": row["acceptance"]["verdict"],
                "usable_as_evidence": row["usable_as_evidence"],
                "tokens": row["tokens"],
                "unknown_usage": row["unknown_usage"],
                "instruction": row["request"].get("instruction", "")[:160]
                if row["status"] == "queued"
                else "",
            },
        )

    def register(
        self,
        key: Dispatch,
        request: dict,
        fingerprint: str,
        *,
        per_message: int,
        per_run: int,
        denied=None,
    ):
        """Return (row, owns_execution). No await between lookup and claim."""
        with self.db:
            parent = self.store.get("runs", key.run)
            if parent["attempt"] != key.attempt or parent["status"] != "running":
                raise Conflict("Stale parent attempt")
            existing = self.store.all(
                "SELECT * FROM delegations WHERE run=? AND message=? AND call=?",
                key.run,
                key.message,
                key.call,
            )
            if existing:
                row = decode(existing[0])
                if row["request"] != request:
                    raise Conflict("Dispatch arguments changed")
                if row["status"] != "interrupted":
                    return row, False
                if row["fingerprint"] != fingerprint or denied:
                    return self.transition(
                        row, "blocked", "configuration_changed"
                    ), False
                return self.transition(row, "queued", attempt=key.attempt), True

            # Rank within the original AI response, not coroutine arrival order.
            prior = self.db.execute(
                """SELECT COUNT(*) FROM delegations
                WHERE run=? AND message<>? AND status!='rejected'""",
                (key.run, key.message),
            ).fetchone()[0]
            if key.ordinal >= per_message:
                denied = "message_limit"
            elif prior + key.ordinal >= per_run:
                denied = "run_limit"
            ident = uuid4().hex
            now = time.time()
            self.db.execute(
                """INSERT INTO delegations
                (id,run,attempt,message,call,ordinal,role,request,fingerprint,status,reason,created,ended,checkpoint)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ident,
                    key.run,
                    key.attempt,
                    key.message,
                    key.call,
                    key.ordinal,
                    request["role"],
                    json.dumps(request, ensure_ascii=False),
                    fingerprint,
                    "rejected" if denied else "queued",
                    denied,
                    now,
                    now if denied else None,
                    "worker-" + ident,
                ),
            )
            row = self.get(ident)
            self._event(row)
            return row, not denied

    def transition(
        self,
        task,
        status,
        reason=None,
        *,
        attempt=None,
        result=None,
        artifacts=(),
        acceptance: Acceptance | None = None,
    ):
        with self.db:
            row = self.get(task["id"])
            if row["attempt"] != task["attempt"] or status not in ALLOWED.get(
                row["status"], ()
            ):
                raise Conflict(
                    f"Illegal or stale child transition {row['status']} -> {status}"
                )
            now = time.time()
            self.db.execute(
                """UPDATE delegations SET status=?, reason=?,attempt=?,
                started=?,ended=?,result=?,artifacts=?,acceptance=? WHERE id=?""",
                (
                    status,
                    reason,
                    attempt or row["attempt"],
                    now
                    if status == "running"
                    else None
                    if status == "queued"
                    else row["started"],
                    now if status in FINISHED or status == "interrupted" else None,
                    result,
                    json.dumps(artifacts or row["artifacts"], ensure_ascii=False),
                    json.dumps(acceptance, ensure_ascii=False)
                    if acceptance is not None
                    else None,
                    row["id"],
                ),
            )
            updated = self.get(row["id"])
            self._event(updated)
            return updated

    def prepared(self, row):
        with self.db:
            self.db.execute(
                "UPDATE delegations SET prepared=1 WHERE id=? AND status='running' AND attempt=?",
                (row["id"], row["attempt"]),
            )

    def record_outputs(self, row, names):
        """Publish metadata only after the workspace's atomic replace succeeds."""
        with self.db:
            changed = self.db.execute(
                """UPDATE delegations SET artifacts=?
                   WHERE id=? AND attempt=? AND status='running'""",
                (json.dumps(names, ensure_ascii=False), row["id"], row["attempt"]),
            ).rowcount
            if not changed:
                raise Conflict("Late worker output")

    def usage(self, row, usage, *, turn=True):
        tokens = usage.get("total_tokens") if usage else None
        with self.db:
            changed = self.db.execute(
                """UPDATE delegations SET turns=turns+?, tokens=tokens+?,
                unknown_usage=unknown_usage+? WHERE id=? AND attempt=? AND status IN ('running','cancelling')""",
                (
                    int(turn),
                    tokens or 0,
                    int(tokens is None),
                    row["id"],
                    row["attempt"],
                ),
            ).rowcount
            if not changed:
                raise Conflict("Late worker usage")

    def totals(self, run):
        return self.store.all(
            """SELECT COUNT(*) AS tasks,COALESCE(SUM(turns),0) AS turns,
            COALESCE(SUM(tokens),0) AS tokens,COALESCE(SUM(unknown_usage),0) AS unknown_usage
            FROM delegations WHERE run=?""",
            run,
        )[0]
