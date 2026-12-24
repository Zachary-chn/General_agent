import asyncio

import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

from harness.files import Workspace
from harness.models import Offline
from harness.service import open_service
from harness.subagents.delegation import normalize
from harness.subagents.specs import Registry, Role
from harness.subagents.workspace import TaskSpace, input_versions


def test_length_preserves_partial_answer_without_claiming_success():
    message = AIMessage(
        content="partial", response_metadata={"finish_reason": "length"}
    )
    outcome = normalize({"messages": [message]})
    assert (outcome.status, outcome.reason, outcome.result) == (
        "failed",
        "model_length",
        "partial",
    )


@pytest.mark.asyncio
async def test_timeout_after_file_commit_preserves_artifact(tmp_path, monkeypatch):
    monkeypatch.delenv("SANDBOX", raising=False)

    class Stalled(Offline):
        async def _agenerate(self, messages, **kwargs):
            if messages[-1].type == "tool":
                await asyncio.Event().wait()
            return self._generate(messages)

    role = Role(
        name="general",
        prompt="write",
        description="write",
        tools=["write_file"],
        timeout=1,
    )
    async with open_service(
        tmp_path, Offline(), registry=Registry(Stalled(), [role])
    ) as s:
        tid = s.store.thread("partial")["id"]
        rid = s.submit(tid, "/parallel /write partial.txt retained")["id"]
        run = await asyncio.wait_for(s.wait(rid), 5)
        (child,) = s.children(rid)
        assert child["status"] == "timeout" and child["reason"] == "execution_timeout"
        assert "partial.txt" in run["result"]
        assert s.read_output(rid, child["id"], "partial.txt") == "retained"
        assert s.workspace(tid).names() == []


def test_changed_input_does_not_silently_cross_dispatch(tmp_path):
    ws = Workspace(tmp_path / "thread", tmp_path)
    ws.write("report", b"version 1")
    versions = input_versions(
        ws, [{"name": "delegate", "args": {"files": ["report"]}}], 1
    )
    space = TaskSpace(
        tmp_path / "A", ws, ("report",), resuming=False, versions=versions
    )
    ws.write("report", b"version 2")
    assert space.read("report") == "version 1"
    with pytest.raises(ValueError, match="changed"):
        TaskSpace(tmp_path / "B", ws, ("report",), resuming=False, versions=versions)
    with pytest.raises(ValueError):
        space.read("../secret")


@pytest.mark.asyncio
async def test_unverified_effects_are_not_replayed(tmp_path, monkeypatch):
    monkeypatch.delenv("SANDBOX", raising=False)
    ran = asyncio.Event()
    calls = []

    async def opaque(state):
        calls.append("irreversible")
        ran.set()
        await asyncio.Event().wait()

    model = Offline()
    registry = Registry(model, compiled={"general": RunnableLambda(opaque)})
    async with open_service(tmp_path, model, registry=registry) as s:
        tid = s.store.thread("block")["id"]
        rid = s.submit(tid, "/parallel work")["id"]
        await asyncio.wait_for(ran.wait(), 4)
    async with open_service(tmp_path, model, registry=registry) as s:
        s.submit(tid, resume=rid)
        run = await asyncio.wait_for(s.wait(rid), 4)
        (task,) = s.children(rid)
        assert (
            task["status"] == "blocked" and task["reason"] == "unverified_side_effects"
        )
        assert "unverified_side_effects" in run["result"]
        assert calls == ["irreversible"]


@pytest.mark.asyncio
async def test_parent_cancel_drains_both_branches(tmp_path, monkeypatch):
    monkeypatch.delenv("SANDBOX", raising=False)
    ready = asyncio.Event()
    entered = []
    exited = []

    async def work(state):
        task = state["messages"][0].text
        entered.append(task)
        if len(entered) == 2:
            ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            exited.append(task)

    model = Offline()
    registry = Registry(model, compiled={"general": RunnableLambda(work)})
    async with open_service(tmp_path, model, registry=registry) as s:
        tid = s.store.thread("cancel")["id"]
        rid = s.submit(tid, "/parallel first | second")["id"]
        async with asyncio.timeout(5):
            await ready.wait()
            await s.cancel(rid)
        assert sorted(exited) == ["first", "second"]
        assert all(c["status"] == "cancelled" for c in s.children(rid))
        assert not s.runtime.scheduler.active and s.runtime.scheduler.count == 0


@pytest.mark.asyncio
async def test_missing_usage_fails_closed_under_explicit_budget(tmp_path, monkeypatch):
    monkeypatch.delenv("SANDBOX", raising=False)
    model = Offline()
    registry = Registry(
        model,
        [
            Role(
                name="general",
                prompt="test",
                description="test",
                token_limit=80,
                tools=["write_file"],
            )
        ],
    )
    async with open_service(tmp_path, model, registry=registry) as s:
        tid = s.store.thread("budget")["id"]
        rid = s.submit(tid, "/parallel /write note abc")["id"]
        await s.wait(rid)
        (task,) = s.children(rid)
        assert task["reason"] == "unknown_usage"
        assert not task["artifacts"] and task["unknown_usage"] == 1
