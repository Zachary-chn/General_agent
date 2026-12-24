import json
import sqlite3
import time
from uuid import uuid4

ACTIVE = {"queued", "running", "cancelling"}
TERMINAL = {"failed", "succeeded", "cancelled", "interrupted"}


class Conflict(Exception):
    pass


class Store:
    """All short transactions run on the owning event loop, with no await inside."""

    def __init__(self, root):
        root.mkdir(exist_ok=True, parents=True)
        self.db = sqlite3.connect(root / "runs.sqlite", timeout=3)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS threads(id TEXT PRIMARY KEY, title TEXT, created REAL);
            CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, thread TEXT REFERENCES threads,
                prompt TEXT, status TEXT, result TEXT, created REAL, updated REAL, attempt INTEGER);
            CREATE UNIQUE INDEX IF NOT EXISTS active_run ON runs(thread)
                WHERE status IN ('queued','running','cancelling');
            CREATE TABLE IF NOT EXISTS run_attempts(
                run TEXT NOT NULL REFERENCES runs, attempt INTEGER NOT NULL,
                status TEXT NOT NULL, queued REAL NOT NULL, started REAL,
                cancel_requested REAL, finished REAL, reason TEXT, details TEXT,
                result TEXT, PRIMARY KEY(run,attempt));
            -- An older database only knows its most recent attempt.
            INSERT OR IGNORE INTO run_attempts(run,attempt,status,queued,finished,result)
                SELECT id,attempt,status,created,
                    CASE WHEN status NOT IN ('queued','running','cancelling') THEN updated END,
                    result FROM runs;
            CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, run TEXT REFERENCES runs,
                kind TEXT, payload TEXT, at REAL);
            CREATE INDEX IF NOT EXISTS stream ON events(run,seq);
            CREATE TABLE IF NOT EXISTS pending(seq INTEGER PRIMARY KEY, run TEXT UNIQUE, text TEXT);
            CREATE TABLE IF NOT EXISTS facts(key TEXT PRIMARY KEY,value TEXT,digest TEXT,vector TEXT,source TEXT);
        """)
        for row in self.all(
            "SELECT id,attempt,status FROM runs WHERE status IN ('queued','running','cancelling')"
        ):
            if row["status"] == "cancelling":
                self.settle_cancel(row["id"], row["attempt"])
            else:
                self.finish(
                    row["id"],
                    "interrupted",
                    "服务重启，可从检查点恢复",
                    attempt=row["attempt"],
                    reason="process_exit",
                )

    def all(self, sql, *params):
        return [dict(row) for row in self.db.execute(sql, params)]

    def get(self, table, ident):
        assert table in ("threads", "runs")
        row = self.db.execute(f"SELECT * FROM {table} WHERE id=?", (ident,)).fetchone()
        if row is None:
            raise KeyError(ident)
        if table == "runs":
            attempt = self.db.execute(
                "SELECT reason,details FROM run_attempts WHERE run=? AND attempt=?",
                (ident, row["attempt"]),
            ).fetchone()
            return dict(
                row,
                reason=attempt["reason"],
                details=json.loads(attempt["details"] or "{}"),
            )
        return dict(row)

    def attempts(self, rid):
        rows = self.all("SELECT * FROM run_attempts WHERE run=? ORDER BY attempt", rid)
        return [dict(row, details=json.loads(row["details"] or "{}")) for row in rows]

    def assert_active(self, rid, attempt):
        if not self.db.execute(
            "SELECT 1 FROM runs WHERE id=? AND attempt=? AND status='running'",
            (rid, attempt),
        ).fetchone():
            raise Conflict("运行已停止或尝试已过期")

    def thread(self, title):
        tid = uuid4().hex
        with self.db:
            self.db.execute(
                "INSERT INTO threads VALUES(?,?,?)", (tid, title, time.time())
            )
        return self.get("threads", tid)

    def history(self, tid):
        self.get("threads", tid)
        return self.all("SELECT * FROM runs WHERE thread=? ORDER BY rowid", tid)

    def _add(self, rid, kind, payload):
        self.db.execute(
            "INSERT INTO events(run,kind,payload,at) VALUES(?,?,?,?)",
            (rid, kind, json.dumps(payload, ensure_ascii=False), time.time()),
        )

    def emit(self, rid, kind, **payload):
        with self.db:
            self._add(rid, kind, payload)

    def events(self, rid, after=0):
        return [
            dict(row, payload=json.loads(row["payload"]))
            for row in self.all(
                "SELECT * FROM events WHERE run=? AND seq>? ORDER BY seq", rid, after
            )
        ]

    def begin(self, tid, prompt, resume=None):
        self.get("threads", tid)
        now = time.time()
        rid = resume or uuid4().hex
        with self.db:
            prev = self.db.execute(
                "SELECT id,status,attempt FROM runs WHERE thread=? ORDER BY rowid DESC LIMIT 1",
                (tid,),
            ).fetchone()
            if prev and prev["status"] in ACTIVE:
                raise Conflict("该会话已有任务运行中")
            if resume:
                if not prev or prev["id"] != rid or prev["status"] == "succeeded":
                    raise Conflict("只能恢复最后一次未成功的任务")
                attempt = prev["attempt"] + 1
                changed = self.db.execute(
                    """UPDATE runs SET status='queued',result='',updated=?,attempt=?
                       WHERE id=? AND attempt=? AND status=?""",
                    (now, attempt, rid, prev["attempt"], prev["status"]),
                ).rowcount
                if not changed:
                    raise Conflict("恢复目标已变化")
            else:
                attempt = 1
                self.db.execute(
                    """INSERT INTO runs(id,thread,prompt,status,result,created,updated,attempt)
                       VALUES(?,?,?,'queued','',?,?,1)""",
                    (rid, tid, prompt, now, now),
                )
            self.db.execute(
                "INSERT INTO run_attempts(run,attempt,status,queued) VALUES(?,?,'queued',?)",
                (rid, attempt, now),
            )
            self._add(rid, "status", {"status": "queued", "attempt": attempt})
        return self.get("runs", rid)

    def start(self, rid, attempt=None):
        if attempt is None:
            attempt = self.get("runs", rid)["attempt"]
        now = time.time()
        with self.db:
            changed = self.db.execute(
                "UPDATE runs SET status='running',updated=? WHERE id=? AND attempt=? AND status='queued'",
                (now, rid, attempt),
            ).rowcount
            if not changed:
                raise Conflict("非法启动状态或尝试已过期")
            self.db.execute(
                "UPDATE run_attempts SET status='running',started=? WHERE run=? AND attempt=?",
                (now, rid, attempt),
            )
            self._add(rid, "status", {"status": "running", "attempt": attempt})

    def request_cancel(self, rid, attempt, reason):
        """Commit the winning cancellation before signalling the worker."""
        now = time.time()
        with self.db:
            changed = self.db.execute(
                """UPDATE runs SET status='cancelling',updated=?
                   WHERE id=? AND attempt=? AND status IN ('queued','running')""",
                (now, rid, attempt),
            ).rowcount
            if not changed:
                return False
            self.db.execute(
                """UPDATE run_attempts SET status='cancelling',cancel_requested=?,reason=?
                   WHERE run=? AND attempt=?""",
                (now, reason, rid, attempt),
            )
            self._add(
                rid,
                "status",
                {"status": "cancelling", "attempt": attempt, "reason": reason},
            )
        return True

    def settle_cancel(self, rid, attempt):
        row = self.get("runs", rid)
        if row["attempt"] != attempt or row["status"] != "cancelling":
            return False
        status = "interrupted" if row["reason"] == "shutdown" else "cancelled"
        return self.finish(rid, status, "", attempt=attempt, reason=row["reason"])

    def finish(
        self,
        rid,
        status,
        result,
        remember=False,
        *,
        attempt=None,
        reason=None,
        details=None,
        memory_enqueue=None,
    ):
        """The terminal attempt, public run, memory intent and event commit together."""
        if status not in TERMINAL:
            raise ValueError("非法运行终态")
        row = self.get("runs", rid)
        if attempt is None:
            attempt = row["attempt"]
        if row["attempt"] != attempt or row["status"] not in ACTIVE:
            return False
        if row["status"] == "cancelling":
            expected = "interrupted" if row["reason"] == "shutdown" else "cancelled"
            if status != expected:
                return False
            reason = row["reason"]
        if status == "succeeded" and row["status"] != "running":
            return False
        now = time.time()
        with self.db:
            changed = self.db.execute(
                """UPDATE runs SET status=?,result=?,updated=?
                   WHERE id=? AND attempt=? AND status=?""",
                (status, result, now, rid, attempt, row["status"]),
            ).rowcount
            if not changed:
                return False
            self.db.execute(
                """UPDATE run_attempts SET status=?,finished=?,result=?,reason=?,details=?
                   WHERE run=? AND attempt=?""",
                (
                    status,
                    now,
                    result,
                    reason,
                    json.dumps(details or {}, ensure_ascii=False),
                    rid,
                    attempt,
                ),
            )
            if status == "succeeded" and memory_enqueue is not None:
                memory_enqueue(row)
            elif status == "succeeded" and remember:
                self.db.execute(
                    "INSERT INTO pending(run,text) SELECT id,prompt FROM runs WHERE id=?",
                    (rid,),
                )
            self._add(
                rid,
                "status",
                {
                    "status": status,
                    "result": result,
                    "attempt": attempt,
                    "reason": reason,
                },
            )
        return True
