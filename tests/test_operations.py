import asyncio
import hashlib
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from harness.files import Workspace
from harness.operations import Operations
from harness.store import Conflict, Store
from harness.usage import RunStop


@pytest.fixture
def session(tmp_path):
    store = Store(tmp_path)
    with closing(store.db):
        run = store.begin(store.thread("work")["id"], "task")
        store.start(run["id"])
        yield Operations(store), run, Workspace(tmp_path / "files", tmp_path)


def invocation(session, tool_name, **args):
    ops, run, workspace = session
    tool = SimpleNamespace(name=tool_name)
    call = {"name": tool_name, "args": args, "id": "call-1", "type": "tool_call"}
    msg = AIMessage(
        content="", response_metadata={"relay_dispatch": "turn-1"}, tool_calls=[call]
    )
    request = SimpleNamespace(tool=tool, tool_call=call, state={"messages": [msg]})
    middleware = ops.middleware(
        run=run, branch=None, workspace=workspace, tools=[tool], fingerprint="v1"
    )
    return middleware, request


@pytest.mark.asyncio
async def test_parallel_duplicate_replays_original_and_checks_permissions(session):
    workspace = session[2]
    middleware, request = invocation(session, "search", topic="books")
    body = b"original"
    workspace.write("result.txt", body)
    ref = {
        "name": "result.txt",
        "size": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
    }

    async def search(_):
        await asyncio.sleep(0)
        return ToolMessage(
            content="see result.txt",
            tool_call_id="call-1",
            additional_kwargs={"relay_offload": ref},
        )

    handler = AsyncMock(side_effect=search)
    first, duplicate = await asyncio.gather(
        middleware.awrap_tool_call(request, handler),
        middleware.awrap_tool_call(request, handler),
    )
    assert first.id and first == duplicate
    workspace.write("result.txt", b"tampered")
    missing = await middleware.awrap_tool_call(request, handler)
    assert missing.status == "error" and missing.id == first.id

    other, altered = invocation(session, "search", topic="new")
    with pytest.raises(RunStop, match="operation_conflict"):
        await other.awrap_tool_call(altered, handler)
    request.tool = None
    denied = await middleware.awrap_tool_call(request, handler)
    assert denied.status == "error" and denied.tool_call_id == "call-1"
    handler.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["write_file", "edit_file"])
@pytest.mark.parametrize("changed", [False, True])
async def test_write_reconciles_after_replace_without_overwriting_later_work(
    session, changed, tool_name
):
    ops, run, workspace = session
    workspace.write("report.txt", b"prior")
    args = {"name": "report.txt", "content": "new"}
    if tool_name == "edit_file":
        args = {"name": "report.txt", "old_string": "prior", "new_string": "new"}
    layer, request = invocation(session, tool_name, **args)

    async def interrupted(_):
        workspace.write("report.txt", b"new")
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await layer.awrap_tool_call(request, interrupted)
    if changed:
        workspace.write("report.txt", b"later")
    restarted = Operations(ops.store)
    layer, request = invocation(
        (restarted, dict(run, attempt=2), workspace), tool_name, **args
    )
    handler = AsyncMock()
    if changed:
        with pytest.raises(RunStop, match="operation_pending"):
            await layer.awrap_tool_call(request, handler)
        assert restarted.pending(run["id"])[0]["reason"] == (
            "version_changed" if tool_name == "write_file" else "version_unknown"
        )
        assert workspace.read("report.txt") == "later"
    else:
        reply = await layer.awrap_tool_call(request, handler)
        assert reply.content == "report.txt" and reply.status == "success"
    handler.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["completed", "not_executed", "abandon"])
async def test_unknown_remote_outcome_requires_explicit_resolution(session, decision):
    ops, run, _ = session
    layer, request = invocation(session, "submit_order", item="sample")
    uncertain = ToolMessage(
        content="timeout",
        tool_call_id="call-1",
        status="error",
        additional_kwargs={"relay_tool_exception": True},
    )
    handler = AsyncMock(return_value=uncertain)
    for _ in range(2):
        with pytest.raises(RunStop, match="operation_pending"):
            await layer.awrap_tool_call(request, handler)
    handler.assert_awaited_once()
    rid = run["id"]
    (pending,) = ops.pending(rid)
    assert "sample" not in str(pending)
    ops.resolve(
        rid, pending["id"], decision, "confirmed" if decision == "completed" else None
    )
    with pytest.raises(Conflict):
        ops.resolve(rid, pending["id"], "not_executed")
    assert not ops.pending(rid)
    handler.return_value = ToolMessage(content="sent", tool_call_id="call-1")
    reply = await layer.awrap_tool_call(request, handler)
    assert reply.tool_call_id == "call-1"
    if decision == "not_executed":
        assert handler.await_count == 2 and reply.content == "sent"
    else:
        handler.assert_awaited_once()
        if decision == "completed":
            assert reply.content == "confirmed"
        else:
            assert reply.status == "error"
