import asyncio
import sqlite3
from contextlib import asynccontextmanager, closing

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.types import interrupt

from harness.mcp import ToolView
from harness.models import Offline
from harness.service import Service, open_service
from harness.store import Conflict, Store


@pytest.fixture
def store(tmp_path):
    instance = Store(tmp_path)
    with closing(instance.db):
        yield instance


def test_only_current_attempt_can_finish_or_enqueue_memory(store):
    tid = store.thread("t")["id"]
    rid = store.begin(tid, "memo")["id"]
    store.start(rid, 1)
    assert store.finish(rid, "interrupted", "", attempt=1, reason="process_exit")
    store.begin(tid, "", resume=rid)
    store.start(rid, 2)
    with pytest.raises(Conflict):
        store.assert_active(rid, 1)
    assert not store.finish(rid, "succeeded", "stale", True, attempt=1)
    assert not store.request_cancel(rid, 1, "user_cancel")
    store.assert_active(rid, 2)
    assert store.finish(rid, "succeeded", "actual", True, attempt=2)
    assert not store.finish(rid, "failed", "late", attempt=2)
    assert store.all("SELECT run,text FROM pending") == [{"run": rid, "text": "memo"}]
    first, second = store.attempts(rid)
    assert (first["status"], first["reason"]) == ("interrupted", "process_exit")
    assert (second["status"], second["result"]) == ("succeeded", "actual")


def test_memory_enqueue_failure_rolls_back_success(store):
    tid = store.thread("t")["id"]
    rid = store.begin(tid, "memo")["id"]
    store.start(rid, 1)
    store.db.execute(
        """CREATE TRIGGER reject_pending BEFORE INSERT ON pending
           BEGIN SELECT RAISE(ABORT, 'pending unavailable'); END"""
    )
    with pytest.raises(sqlite3.IntegrityError, match="pending unavailable"):
        store.finish(rid, "succeeded", "result", True, attempt=1)
    store.assert_active(rid, 1)
    assert store.attempts(rid)[0]["status"] == "running"
    assert store.events(rid)[-1]["payload"]["status"] == "running"


@pytest.mark.asyncio
async def test_cancellation_keeps_thread_until_worker_exits(tmp_path, store):
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Worker:
        async def execute(self, *args):
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cleaning.set()
                await release.wait()
            return "late"

    service = Service(tmp_path, store, Worker(), memory=False)
    tid = store.thread("t")["id"]
    rid = service.submit(tid, "memo")["id"]
    async with asyncio.timeout(3):
        await entered.wait()
        cancellation = asyncio.create_task(service.cancel(rid))
        try:
            await cleaning.wait()
            assert service.inspect(rid)["status"] == "cancelling"
            with pytest.raises(Conflict):
                service.submit(tid, "new")
        finally:
            release.set()
        run = await cancellation
    assert (run["status"], run["result"], run["reason"]) == (
        "cancelled",
        "",
        "user_cancel",
    )


def test_restart_keeps_winning_cancel_reason(tmp_path):
    store = Store(tmp_path)
    with closing(store.db):
        user = store.begin(store.thread("user")["id"], "a")["id"]
        shutdown = store.begin(store.thread("shutdown")["id"], "b")["id"]
        assert store.request_cancel(user, 1, "user_cancel")
        assert not store.request_cancel(user, 1, "shutdown")
        assert store.request_cancel(shutdown, 1, "shutdown")

    reopened = Store(tmp_path)
    with closing(reopened.db):
        assert reopened.get("runs", user)["status"] == "cancelled"
        assert reopened.get("runs", shutdown)["status"] == "interrupted"
        assert reopened.attempts(shutdown)[0]["reason"] == "shutdown"


@pytest.mark.asyncio
async def test_checkpoint_interrupt_requires_matching_answer(tmp_path, monkeypatch):
    @tool
    async def ask_user() -> str:
        """Ask the user to select a destination."""
        return interrupt("Destination?")

    @asynccontextmanager
    async def discover(path, emit, **kwargs):
        yield ToolView(tools=[ask_user], effects={"ask_user": "external"})

    class AskOnce(Offline):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            if any(isinstance(msg, ToolMessage) for msg in messages):
                return super()._generate(messages, stop, run_manager, **kwargs)
            request = AIMessage(
                content="",
                tool_calls=[{"name": "ask_user", "args": {}, "id": "ask-destination"}],
            )
            return ChatResult(generations=[ChatGeneration(message=request)])

    monkeypatch.setattr("harness.runtime.open_tools", discover)
    monkeypatch.delenv("SANDBOX", raising=False)
    model = AskOnce(profile={"max_input_tokens": 32000})
    async with open_service(tmp_path, model=model, memory=False) as service:
        tid = service.store.thread("trip")["id"]
        rid = service.submit(tid, "Select a destination.")["id"]
        first = await service.wait(rid)
        assert (first["status"], first["reason"]) == ("interrupted", "awaiting_input")
        (question_id,) = first["details"]["interrupt_ids"]

    async with open_service(tmp_path, model=model, memory=False) as service:
        service.submit(tid, resume=rid, resume_values={"wrong-id": "Paris"})
        second = await service.wait(rid)
        assert (second["status"], second["reason"]) == ("interrupted", "awaiting_input")
        assert second["details"]["interrupt_ids"] == [question_id]

        service.submit(tid, resume=rid, resume_values={question_id: "Beijing"})
        third = await service.wait(rid)
        assert (third["status"], third["result"]) == ("succeeded", "Beijing")
        assert [row["status"] for row in service.inspect(rid)["attempts"]] == [
            "interrupted",
            "interrupted",
            "succeeded",
        ]
