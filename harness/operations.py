"""Durable receipts for tool sends that can outlive a graph attempt."""

import asyncio
import hashlib
import json
import os
from contextlib import nullcontext
from weakref import WeakValueDictionary

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.errors import GraphBubbleUp, GraphInterrupt

from .artifacts import HISTORY, RESULTS
from .control import RunStop
from .execution import Journal, bind_job
from .files import MAX_FILE, bind_edit, matching_names, prepare_edit
from .mcp import MCPNotSent
from .store import Conflict, Store


def tool_effect(name: str) -> str:
    """Only the reserved local tools have a verifiable replay protocol."""
    if name in {"delegate", "background_task", "read_output"}:
        return "p2"
    if name in {"list_files", "read_file", "grep", "memory_search"}:
        return "read"
    if name in {"write_file", "edit_file"}:
        return "write"
    if name in {"run_python", "run_skill", "run_shell"}:
        return "sandbox"
    return "external"


def _digest(value):
    data = json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(data.encode()).hexdigest()


def _file_version(path):
    try:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except FileNotFoundError:
        return "absent"


def _snapshot(workspace, name, args, artifacts=None, skills=None):
    """Return (input or previous version, expected replacement). None is unknown."""
    try:
        if name in {"list_files", "grep"}:
            pattern = args.get("pattern", "*")
            if not isinstance(pattern, str):
                return None, None
            names = matching_names(workspace, pattern)
            if name == "grep":
                return _digest(
                    [(n, _file_version(workspace.path(n))) for n in names]
                ), None
            return _digest(names), None
        target = args.get("name")
        if not isinstance(target, str):
            return None, None
        if name == "edit_file":
            output = getattr(workspace, "output_store", workspace)
            # A worker's read path can resolve to its immutable input even
            # though publication always goes to its private output directory.
            prior = _digest(
                (
                    _file_version(workspace.path(target)),
                    _file_version(output.path(target)),
                )
            )
            old, new = args.get("old_string"), args.get("new_string")
            if not isinstance(old, str) or not isinstance(new, str):
                return prior, None
            try:
                data = prepare_edit(workspace, target, old, new)
            except (OSError, ValueError):
                return prior, None
            return prior, hashlib.sha256(data).hexdigest()
        if name == "write_file" and isinstance(args.get("content"), str):
            output = getattr(workspace, "output_store", workspace)
            data = args["content"].encode()
            if len(data) <= MAX_FILE:
                return _file_version(output.path(target)), hashlib.sha256(
                    data
                ).hexdigest()
        if name == "read_file":
            if target.startswith((HISTORY, RESULTS)):
                if artifacts is None:
                    return None, None
                # Version just the page, including its continuation marker.
                page = artifacts.read(
                    target, args.get("offset", 0), args.get("length", 4000)
                )
                return _digest(page), None
            if target.startswith("/"):
                if skills is None:
                    return None, None
                return _digest(
                    skills.read(target, args.get("offset", 0), args.get("length", 4000))
                ), None
            return _file_version(workspace.path(target)), None
    except (OSError, ValueError, TypeError):
        # Let the ordinary tool validation produce a paired error on first use.
        pass
    return None, None


def _receipt(row, text, *, status="success"):
    return ToolMessage(
        id="op-" + row["id"],
        name=row["name"],
        tool_call_id=row["call"],
        content=text,
        status=status,
    )


def _replay(row, workspace, artifacts=None):
    result = ToolMessage.model_validate_json(row["result"])
    ref = result.additional_kwargs.get("relay_offload")
    if ref is None:
        return result
    try:
        if ref["name"].startswith(RESULTS):
            if artifacts and artifacts.verify(ref):
                return result
        else:
            # Receipts created before private storage used flat workspace names.
            output = getattr(workspace, "output_store", workspace)
            path = output.path(ref["name"])
            if (
                path.stat().st_size == ref["size"]
                and _file_version(path) == ref["sha256"]
            ):
                return result
    except (KeyError, AttributeError, TypeError, OSError, ValueError):
        pass
    return _receipt(row, "原工具结果文件缺失或已变化，无法恢复。", status="error")


def _public(row):
    keys = (
        "id",
        "run",
        "branch",
        "dispatch",
        "call",
        "name",
        "args_digest",
        "state",
        "reason",
    )
    return {key: row[key] for key in keys}


class Operations:
    """One instance per Store, shared by the lead and worker graphs."""

    def __init__(self, store: Store):
        self.store = store
        self.locks = WeakValueDictionary()
        with store.db:
            store.db.execute("""
                CREATE TABLE IF NOT EXISTS tool_operations(
                    id TEXT PRIMARY KEY, run TEXT NOT NULL REFERENCES runs, branch TEXT,
                    dispatch TEXT NOT NULL, call TEXT NOT NULL, name TEXT NOT NULL,
                    args_digest TEXT NOT NULL, fingerprint TEXT NOT NULL, scope TEXT NOT NULL,
                    effect TEXT NOT NULL, prior TEXT, expected TEXT,
                    state TEXT NOT NULL, reason TEXT, result TEXT
                )
            """)
            store.db.execute("""
                CREATE INDEX IF NOT EXISTS operations_by_run ON tool_operations(run, state)
            """)
            # A process exit can leave the remote side ahead of the local receipt.
            for row in store.all(
                "SELECT * FROM tool_operations WHERE state='started' AND effect='external'"
            ):
                self._transition(row, "pending", "process_exit")
        self.jobs = Journal(store)
        for row in store.all(
            """SELECT t.* FROM tool_operations t JOIN sandbox_jobs j ON t.id=j.operation
               WHERE t.state='started' AND j.receipt IS NULL"""
        ):
            self._transition(row, "pending", "sandbox_outcome_unknown")

    def middleware(
        self,
        *,
        run: dict,
        branch: str | None,
        workspace,
        tools: list,
        fingerprint: str,
        artifacts=None,
        skills=None,
        effects=None,
    ):
        return OperationMiddleware(
            self, run, branch, workspace, tools, fingerprint, artifacts, skills, effects
        )

    def pending(self, rid):
        return [
            self._details(row)
            for row in self.store.all(
                "SELECT * FROM tool_operations WHERE run=? AND state='pending' ORDER BY rowid",
                rid,
            )
        ]

    def _details(self, row):
        info = _public(row)
        if row["effect"] == "sandbox":
            info["published"] = self.jobs.published(row["id"])
        return info

    def _lookup(self, rid, ident):
        rows = self.store.all(
            "SELECT * FROM tool_operations WHERE run=? AND id=?", rid, ident
        )
        return rows[0] if rows else None

    def resolve(self, rid, operation_id, decision, result=None):
        """Trusted caller's decision. This never invokes the tool or resumes the run."""
        row = self._lookup(rid, operation_id)
        if not row:
            raise KeyError(operation_id)
        if row["state"] != "pending":
            raise Conflict("操作不在待核对状态")
        if decision == "completed":
            if not isinstance(result, str):
                raise ValueError("确认已完成时须提供工具结果")
            message = _receipt(row, result)
        elif decision == "abandon":
            message = _receipt(
                row, "调用方已放弃该操作，执行结果未知。", status="error"
            )
        elif decision == "not_executed":
            message = None
        else:
            raise ValueError("无效的核对决定")
        self._transition(row, "done" if message else "cleared", decision, message)
        return self._details(row)

    def _start(self, row, prior, expected):
        with self.store.db:
            changed = self.store.db.execute(
                """
                INSERT INTO tool_operations(
                    id, run, branch, dispatch, call, name, args_digest, fingerprint, scope,
                    effect, prior, expected, state
                ) VALUES(
                    :id, :run, :branch, :dispatch, :call, :name, :args_digest, :fingerprint,
                    :scope, :effect, :prior, :expected, 'started'
                ) ON CONFLICT(id) DO UPDATE SET
                    prior=excluded.prior, expected=excluded.expected, state='started', reason=NULL
                WHERE tool_operations.state IN ('cleared', 'waiting')
            """,
                dict(row, prior=prior, expected=expected),
            ).rowcount
            if not changed:
                raise Conflict("操作已派发")
            row.update(state="started", prior=prior, expected=expected, reason=None)
            self.store._add(row["run"], "operation", _public(row))

    def _transition(self, row, state, reason, message=None):
        data = (
            message.model_dump_json(exclude={"artifact"})
            if message is not None
            else None
        )
        with self.store.db:
            changed = self.store.db.execute(
                """UPDATE tool_operations SET state=?, reason=?, result=?
                   WHERE id=? AND state=?""",
                (state, reason, data, row["id"], row["state"]),
            ).rowcount
            if not changed:
                raise Conflict("操作状态已变化")
            if row["effect"] == "sandbox":
                self.jobs.settle(row["id"], state)
            row.update(state=state, reason=reason)
            self.store._add(row["run"], "operation", self._details(row))

    def _lock(self, key):
        return self.locks.setdefault(key, asyncio.Lock())


class OperationMiddleware(AgentMiddleware):
    def __init__(
        self,
        operations,
        run,
        branch,
        workspace,
        tools,
        fingerprint,
        artifacts=None,
        skills=None,
        effects=None,
    ):
        self.skills = skills
        self.effects = effects or {}
        self.artifacts = artifacts
        self.operations = operations
        self.run = run
        self.branch = branch
        self.workspace = workspace
        self.scope = _digest(
            (run["thread"], os.path.normcase(workspace.root.resolve()))
        )
        self.allowed = {tool.name: tool for tool in tools}
        self.fingerprint = fingerprint

    def _identity(self, request):
        call = request.tool_call
        latest = next(
            (
                m
                for m in reversed(request.state["messages"])
                if isinstance(m, AIMessage)
            ),
            None,
        )
        dispatch = latest.response_metadata.get("relay_dispatch") if latest else None
        if not dispatch or not call.get("id") or not self.fingerprint:
            raise RunStop("operation_conflict", call=call.get("id"))
        op_id = _digest((self.run["id"], self.branch, dispatch, call["id"]))
        matches = [c for c in latest.tool_calls if c["id"] == call["id"]]
        if (
            len(matches) != 1
            or matches[0]["name"] != call["name"]
            or matches[0]["args"] != call["args"]
        ):
            raise RunStop("operation_conflict", operation_id=op_id)
        return {
            "id": op_id,
            "run": self.run["id"],
            "branch": self.branch,
            "dispatch": dispatch,
            "call": call["id"],
            "name": call["name"],
            "args_digest": _digest(call["args"]),
            "fingerprint": self.fingerprint,
            "scope": self.scope,
            "effect": self.effects.get(call["name"], tool_effect(call["name"])),
        }

    async def awrap_tool_call(self, request, handler):
        call = request.tool_call
        name = call["name"]
        if request.tool is None or self.allowed.get(name) is not request.tool:
            return ToolMessage(
                content="当前角色无权调用该工具。",
                status="error",
                name=name,
                tool_call_id=call["id"],
            )
        # Revalidate live memory searches instead of replaying revoked values.
        if tool_effect(name) == "p2" or name == "memory_search":
            return await handler(request)

        identity = self._identity(request)
        target = call["args"].get("name")
        target_lock = nullcontext()
        if identity["effect"] == "write" and isinstance(target, str):
            target_lock = self.operations._lock(
                ("file", self.scope, os.path.normcase(target))
            )
        async with self.operations._lock(("operation", identity["id"])), target_lock:
            with (
                bind_job(identity) if identity["effect"] == "sandbox" else nullcontext()
            ):
                return await self._invoke(identity, request, handler)

    async def _invoke(self, identity, request, handler):
        ops = self.operations
        row = ops._lookup(identity["run"], identity["id"])
        if row:
            if any(row[key] != value for key, value in identity.items()):
                raise RunStop("operation_conflict", operation_id=row["id"])
            if row["state"] == "done":
                return _replay(row, self.workspace, self.artifacts)
            if row["state"] == "pending":
                raise RunStop("operation_pending", operation_id=row["id"])

        args = request.tool_call["args"]
        snapshot_args = (
            self.workspace,
            identity["name"],
            args,
            self.artifacts,
            self.skills,
        )
        if identity["name"] == "grep":
            prior, expected = await asyncio.to_thread(_snapshot, *snapshot_args)
        else:
            prior, expected = _snapshot(*snapshot_args)
        if not row or row["state"] != "started":
            row = identity
            ops._start(row, prior, expected)
        elif row["effect"] == "external":
            self._pause(row, "outcome_unknown")
        elif row["effect"] != "sandbox" and row["name"] not in self.effects:
            # Local reads and writes need version reconciliation. Remote reads
            # have no file version, sandbox jobs have their own export journal.
            # On a completed edit, the previous text may no longer occur.
            # Verify the destination before requiring the edit to be repeatable.
            actual = prior
            if row["name"] == "edit_file" and row["expected"]:
                output = getattr(self.workspace, "output_store", self.workspace)
                try:
                    actual = _file_version(output.path(args["name"]))
                except (OSError, ValueError):
                    self._pause(row, "version_unknown")
            if (
                row["effect"] == "write"
                and row["expected"]
                and actual == row["expected"]
            ):
                if getattr(self.workspace, "on_write", None):
                    self.workspace.on_write(self.workspace.outputs())
                result = _receipt(row, args["name"])
                ops._transition(row, "done", "write_verified", result)
                return result
            if prior is None or row["expected"] != expected:
                self._pause(row, "version_unknown")
            if prior != row["prior"]:
                self._pause(row, "version_changed")

        try:
            with bind_edit(expected) if row["name"] == "edit_file" else nullcontext():
                result = await handler(request)
        except GraphInterrupt:
            # interrupt() restarts this node on Command(resume=...). Tools
            # must request that input before performing any side effects.
            ops._transition(row, "waiting", "graph_interrupt")
            raise
        except MCPNotSent:
            ops._transition(row, "waiting", "not_sent")
            raise
        except (asyncio.CancelledError, GraphBubbleUp, RunStop) as exc:
            if row["effect"] == "external":
                ops._transition(row, "pending", "interrupted")
            elif row["effect"] == "sandbox":
                if isinstance(exc, RunStop) and exc.reason in {
                    "publication_conflict",
                    "sandbox_outcome_unknown",
                }:
                    self._pause(row, exc.reason)
                job = ops.jobs.get(row["id"])
                if job and job["receipt"] is None:
                    ops._transition(row, "pending", "sandbox_outcome_unknown")
            raise
        except Exception:
            if row["effect"] == "external":
                ops._transition(row, "pending", "outcome_unknown")
                raise RunStop("operation_pending", operation_id=row["id"]) from None
            raise

        if not isinstance(result, ToolMessage) or result.tool_call_id != row["call"]:
            self._pause(row, "invalid_receipt")
        if row["effect"] == "external" and result.additional_kwargs.get(
            "relay_tool_exception"
        ):
            self._pause(row, "outcome_unknown")
        if (
            row["effect"] == "sandbox"
            and result.additional_kwargs.get("relay_tool_exception")
            and ops.jobs.get(row["id"])
        ):
            self._pause(row, "sandbox_receipt_unavailable")
        result = result.model_copy(
            update={"id": "op-" + row["id"], "name": row["name"]}
        )
        ops._transition(row, "done", "returned", result)
        return result

    def _pause(self, row, reason):
        self.operations._transition(row, "pending", reason)
        raise RunStop("operation_pending", operation_id=row["id"])
