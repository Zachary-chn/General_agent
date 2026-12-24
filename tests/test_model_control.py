from contextlib import asynccontextmanager

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from langchain_core.tools import tool

from harness.control import RunStop, RuntimePolicy, final_answer, repeated_batches
from harness.mcp import ToolView
from harness.models import Offline
from harness.service import open_service
from harness.store import Store
from harness.subagents.ledger import Ledger
from harness.subagents.specs import Registry
from harness.usage import Budget, Scope


@pytest.fixture(autouse=True)
def local(monkeypatch):
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.setenv("MODEL", "offline")


class Counted(Offline):
    def _generate(self, messages, *args, **kwargs):
        result = super()._generate(messages, *args, **kwargs)
        result.generations[0].message.usage_metadata = {
            "input_tokens": 7,
            "output_tokens": 3,
            "total_tokens": 10,
        }
        return result


def test_budget_reservations_settlement_and_reopen(tmp_path):
    store = Store(tmp_path)
    Ledger(store)
    tid = store.thread("usage")["id"]
    rid = store.begin(tid, "hi")["id"]
    store.start(rid)
    scope = Scope(rid, 1)
    policy = RuntimePolicy(token_limit=100)
    budget = Budget(store, policy)
    budget.bind(rid)
    first = budget.reserve(scope, "model", 70)
    with pytest.raises(RunStop, match="token_limit"):
        budget.reserve(scope, "summary", 31)
    assert budget.settle(first, 15)
    assert not budget.settle(first, 80)
    budget.reserve(scope, "summary", 80)
    assert budget.summary(rid)["reserved"] == 80
    store.db.close()
    store = Store(tmp_path)
    try:
        budget = Budget(store, policy)
        summary = budget.summary(rid)
        assert (summary["tokens"], summary["reserved"], summary["unknown_usage"]) == (
            15,
            0,
            1,
        )
        store.begin(tid, "", rid)
        store.start(rid)
        with pytest.raises(RunStop, match="unknown_usage"):
            budget.reserve(Scope(rid, 2), "model", 1)
    finally:
        store.db.close()


@pytest.mark.asyncio
async def test_branch_spending_accounted_once(tmp_path):
    async with open_service(
        tmp_path, Counted(), policy=RuntimePolicy(token_limit=25000)
    ) as s:
        tid = s.store.thread("shared")["id"]
        rid = s.submit(tid, "/parallel /write a A | /write b B")["id"]
        assert (await s.wait(rid))["status"] == "succeeded"
        assert all(c["status"] == "succeeded" for c in s.children(rid))
        assert s.child_usage(rid)["tokens"] == 40
        usage = s.usage(rid)
        assert usage["tokens"] == 60 and usage["calls"] == 6
        assert (
            usage["unknown_usage"]
            == usage["reserved"]
            == usage["background_pending"]
            == 0
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limit,reason,calls", [(1, "token_limit", 0), (20000, "unknown_usage", 1)]
)
async def test_strict_budget_protects_side_effects(tmp_path, limit, reason, calls):
    async with open_service(tmp_path, policy=RuntimePolicy(token_limit=limit)) as s:
        tid = s.store.thread("strict")["id"]
        rid = s.submit(tid, "/write data unsafe")["id"]
        assert (await s.wait(rid))["reason"] == reason
        assert s.usage(rid)["calls"] == calls
        assert not s.workspace(tid).names()


@pytest.mark.asyncio
async def test_opaque_worker_cannot_bypass_strict_budget(tmp_path):
    model = Counted()
    registry = Registry(
        model, compiled={"general": RunnableLambda(lambda _: pytest.fail("executed"))}
    )
    async with open_service(
        tmp_path, model, registry=registry, policy=RuntimePolicy(token_limit=20000)
    ) as s:
        tid = s.store.thread("opaque")["id"]
        rid = s.submit(tid, "/parallel /list")["id"]
        await s.wait(rid)
        (child,) = s.children(rid)
        assert child["reason"] == "unmetered_worker"


def call(ident):
    return {
        "name": "write_file",
        "id": ident,
        "args": {"name": "note", "content": "v1"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message,reason",
    [
        (
            AIMessage(
                content="partial",
                tool_calls=[call("a")],
                response_metadata={"finish_reason": "length"},
            ),
            "model_length",
        ),
        (
            AIMessage(content="", tool_calls=[call("a"), call("a")]),
            "duplicate_tool_call_id",
        ),
        (AIMessage(content="", additional_kwargs={"refusal": "no"}), "refused"),
        (AIMessage(content="  "), "empty_response"),
    ],
)
async def test_invalid_response_never_dispatched(tmp_path, message, reason):
    class Bad(Offline):
        def _generate(self, *args, **kwargs):
            return ChatResult(generations=[ChatGeneration(message=message)])

    async with open_service(tmp_path, Bad()) as s:
        tid = s.store.thread("bad")["id"]
        rid = s.submit(tid, "test")["id"]
        assert (await s.wait(rid))["reason"] == reason
        assert not s.workspace(tid).names()


@pytest.mark.asyncio
async def test_repeated_batch_warn_then_stop(tmp_path):
    class Repeater(Offline):
        def _generate(self, messages, *args, **kwargs):
            return super()._generate([HumanMessage(content="/list")])

    async with open_service(
        tmp_path, Repeater(), policy=RuntimePolicy(loop_warn=2, loop_stop=3)
    ) as s:
        tid = s.store.thread("repeat")["id"]
        rid = s.submit(tid, "loop")["id"]
        assert (await s.wait(rid))["reason"] == "loop_detected"
        assert s.usage(rid)["calls"] == 3
        assert sum(e["kind"] == "loop_warning" for e in s.store.events(rid)) == 1


def test_only_complete_current_turn_is_committable():
    messages = [
        HumanMessage(content="hi", id="run"),
        AIMessage(content="", tool_calls=[call("a")]),
    ]
    with pytest.raises(RunStop, match="checkpoint_mismatch"):
        final_answer(messages, "new")
    with pytest.raises(RunStop, match="unpaired_tool_call"):
        final_answer([*messages, AIMessage(content="oops")], "run")
    messages += [
        ToolMessage(content="v1", tool_call_id="a"),
        AIMessage(content="", tool_calls=[call("b")]),
        ToolMessage(content="v2", tool_call_id="b"),
    ]
    assert repeated_batches(messages) == 1
    assert final_answer([*messages, AIMessage(content="done")], "run") == "done"


@pytest.mark.asyncio
async def test_recover_completed_checkpoint_without_model_replay(tmp_path, monkeypatch):
    async with open_service(tmp_path, Counted(), memory=False) as s:
        original = s.store.finish

        def crash(rid, status, *args, **kwargs):
            if status == "succeeded":
                raise RuntimeError("business commit failed")
            return original(rid, status, *args, **kwargs)

        monkeypatch.setattr(s.store, "finish", crash)
        tid = s.store.thread("recover")["id"]
        rid = s.submit(tid, "/write data v1")["id"]
        assert (await s.wait(rid))["status"] == "failed"
        assert s.usage(rid)["calls"] == 2
    async with open_service(tmp_path, Counted(), memory=False) as s:
        s.workspace(tid).write("data", b"v2")
        s.submit(tid, resume=rid)
        assert (await s.wait(rid))["status"] == "succeeded"
        assert s.workspace(tid).read("data") == "v2"
        assert s.usage(rid)["calls"] == 2


@pytest.mark.asyncio
async def test_unknown_external_write_reconciled_after_restart(tmp_path, monkeypatch):
    sends = []

    @tool
    async def publish() -> str:
        """Publish one report."""
        sends.append("published")
        raise TimeoutError("no receipt")

    @asynccontextmanager
    async def discover(path, emit, **kwargs):
        yield ToolView(tools=[publish], effects={"publish": "external"})

    class Publisher(Offline):
        def _generate(self, messages, *args, **kwargs):
            if isinstance(messages[-1], ToolMessage):
                return super()._generate(messages, *args, **kwargs)
            msg = AIMessage(
                content="", tool_calls=[{"id": "p", "name": "publish", "args": {}}]
            )
            return ChatResult(generations=[ChatGeneration(message=msg)])

    monkeypatch.setattr("harness.runtime.open_tools", discover)
    async with open_service(tmp_path, Publisher()) as s:
        tid = s.store.thread("publish")["id"]
        rid = s.submit(tid, "publish")["id"]
        assert (await s.wait(rid))["reason"] == "operation_pending"
        (operation,) = s.pending_operations(rid)
    async with open_service(tmp_path, Publisher()) as s:
        s.submit(tid, resume=rid)
        assert (await s.wait(rid))["reason"] == "operation_pending"
        s.resolve_operation(rid, operation["id"], "completed", "confirmed")
        s.submit(tid, resume=rid)
        result = await s.wait(rid)
        assert (result["status"], result["result"]) == ("succeeded", "confirmed")
        assert sends == ["published"]
        assert s.usage(rid)["calls"] == 2


@pytest.mark.asyncio
async def test_last_turn_cannot_start_an_unfinishable_write(tmp_path):
    async with open_service(
        tmp_path, Counted(), policy=RuntimePolicy(max_turns=1)
    ) as s:
        tid = s.store.thread("limit")["id"]
        rid = s.submit(tid, "/write note value")["id"]
        assert (await s.wait(rid))["reason"] == "turn_limit"
        assert not s.workspace(tid).names()


@pytest.mark.asyncio
async def test_policy_change_cannot_reset_original_budget(tmp_path):
    async with open_service(
        tmp_path, Counted(), policy=RuntimePolicy(token_limit=1)
    ) as s:
        tid = s.store.thread("budget")["id"]
        rid = s.submit(tid, "/write note value")["id"]
        assert (await s.wait(rid))["reason"] == "token_limit"
    async with open_service(tmp_path, Counted()) as s:
        s.submit(tid, resume=rid)
        assert (await s.wait(rid))["reason"] == "configuration_changed"
        assert s.usage(rid)["token_limit"] == 1
        assert not s.workspace(tid).names()
