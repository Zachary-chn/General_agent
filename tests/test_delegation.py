import asyncio
import json
import threading

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable, RunnableLambda

from harness.models import Offline
from harness.service import open_service
from harness.subagents.delegation import normalize
from harness.subagents.specs import Limits, Registry, Role


@pytest.mark.asyncio
async def test_sibling_outputs_never_replace_parent(tmp_path, monkeypatch):
    monkeypatch.delenv("SANDBOX", raising=False)
    async with open_service(tmp_path, Offline()) as s:
        tid = s.store.thread("isolation")["id"]
        ws = s.workspace(tid)
        ws.write("report", b"original")
        rid = s.submit(tid, "/parallel /write report east | /write report west")["id"]
        result = await s.wait(rid)
        assert result["status"] == "succeeded"
        assert ws.read("report") == "original"
        children = s.children(rid)
        assert len(children) == 2
        assert {s.read_output(rid, t["id"], "report") for t in children} == {
            "east",
            "west",
        }
        with pytest.raises(KeyError):
            s.read_output("another-run", children[0]["id"], "report")


def lead_model(assignments):
    class Lead(Offline):
        def _generate(self, messages, *args, **kwargs):
            if isinstance(messages[-1], ToolMessage):
                return super()._generate(messages, *args, **kwargs)
            return ChatResult(
                generations=[
                    ChatGeneration(
                        message=AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "delegate",
                                    "id": f"dispatch-{i}",
                                    "args": args,
                                }
                                for i, args in enumerate(assignments)
                            ],
                        )
                    )
                ]
            )

    return Lead()


@pytest.fixture(autouse=True)
def no_docker(monkeypatch):
    monkeypatch.delenv("SANDBOX", raising=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["lambda", "bound", "default"])
async def test_sync_cancel_keeps_slot_until_thread_returns(tmp_path, kind):
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    calls = []

    def work(state):
        instruction = state["messages"][0].text
        calls.append(instruction)
        if instruction == "first":
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(10):
                raise TimeoutError("worker barrier")
        return {"messages": [AIMessage(content="done")]}

    class SyncWorker(Runnable):
        def invoke(self, input, config=None, **kwargs):
            return work(input)

    model = Offline()
    runnable = RunnableLambda(work)
    if kind == "bound":
        runnable = runnable.with_config(tags=["audit"])
    elif kind == "default":
        runnable = SyncWorker()
    registry = Registry(model, compiled={"general": runnable})
    async with (
        open_service(
            tmp_path, model, registry=registry, limits=Limits(parallel=1, waiting=0)
        ) as s,
        asyncio.timeout(8),
    ):
        first = s.store.thread("one")["id"]
        other = s.store.thread("two")["id"]
        rid = s.submit(first, "/parallel first")["id"]
        try:
            await entered.wait()
            (row,) = s.children(rid)
            cancel = asyncio.create_task(s.cancel_child(rid, row["id"]))
            while s.children(rid)[0]["status"] == "running":
                await asyncio.sleep(0)
            second = s.submit(other, "/parallel second")["id"]
            await s.wait(second)
            assert s.children(second)[0]["reason"] == "queue_full"
            assert s.children(rid)[0]["status"] == "cancelling"
            assert not cancel.done() and s.runtime.scheduler.capacity.running == 1
        finally:
            release.set()
        await cancel
        await s.wait(rid)
        assert s.children(rid)[0]["status"] == "cancelled"
        third = s.submit(other, "/parallel third")["id"]
        await s.wait(third)
        assert calls == ["first", "third"]
        assert s.runtime.scheduler.count == 0


@pytest.mark.asyncio
async def test_cleanup_failure_cannot_replace_timeout(tmp_path, caplog):
    async def work(state):
        try:
            await asyncio.Event().wait()
        finally:
            raise OSError("private cleanup details")

    role = Role(name="general", prompt="test", description="test", timeout=0.2)
    model = Offline()
    registry = Registry(model, [role], compiled={"general": RunnableLambda(work)})
    async with open_service(tmp_path, model, registry=registry) as s:
        tid = s.store.thread("deadline")["id"]
        rid = s.submit(tid, "/parallel wait")["id"]
        await asyncio.wait_for(s.wait(rid), 5)
        (row,) = s.children(rid)
        assert (row["status"], row["reason"]) == ("timeout", "execution_timeout")
        assert "OSError" in caplog.text and "private cleanup details" not in caplog.text
        assert s.runtime.scheduler.count == 0


@pytest.mark.asyncio
async def test_echoed_tool_failure_is_not_successful_evidence(tmp_path):
    async with open_service(tmp_path, Offline()) as s:
        tid = s.store.thread("binary")["id"]
        s.workspace(tid).write("binary", b"\xff")
        rid = s.submit(tid, "/parallel /read binary")["id"]
        run = await s.wait(rid)
        (row,) = s.children(rid)
        assert (row["status"], row["reason"]) == ("failed", "unresolved_tool_error")
        assert json.loads(run["result"])["stop_reason"] == row["reason"]
        events = [e["payload"] for e in s.store.events(rid) if e["kind"] == "tool_end"]
        assert [(e["name"], e["status"]) for e in events] == [
            ("read_file", "error"),
            ("delegate", "error"),
        ]


@pytest.mark.asyncio
async def test_required_outputs_are_per_worker_not_inputs_or_siblings(tmp_path):
    lead = lead_model(
        [
            {
                "instruction": "/read report",
                "files": ["report"],
                "required_outputs": ["report"],
            },
            {
                "instruction": '/write report {"changes":[]}',
                "required_outputs": ["report"],
                "output_checks": [
                    {"name": "report", "kind": "json", "keys": ["changes"]}
                ],
            },
            {"instruction": "/write draft ok", "required_outputs": ["draft", "final"]},
        ]
    )
    async with open_service(tmp_path, lead, registry=Registry(Offline())) as s:
        tid = s.store.thread("delivery")["id"]
        s.workspace(tid).write("report", b"existing")
        rid = s.submit(tid, "deliver")["id"]
        run = await s.wait(rid)
        rows = s.children(rid)
        assert all(r["status"] == "succeeded" and r["reason"] is None for r in rows)
        assert [r["acceptance"]["verdict"] for r in rows] == [
            "failed",
            "passed",
            "failed",
        ]
        assert [r["usable_as_evidence"] for r in rows] == [False, True, False]
        answers = [json.loads(line) for line in run["result"].splitlines()]
        assert [a["missing_outputs"] for a in answers] == [["report"], [], ["final"]]
        assert s.read_output(rid, answers[2]["task"], "draft") == "ok"


@pytest.mark.asyncio
async def test_lead_schedules_independent_work_before_dependent_work(tmp_path):
    from evals.delegation import ScriptedLead, Verifier

    prompts = []

    class Lead(ScriptedLead):
        def _generate(self, messages, *args, **kwargs):
            prompts.append(messages[0].text)
            return super()._generate(messages, *args, **kwargs)

    registry = Registry(
        Offline(),
        compiled={
            "verify": RunnableLambda(
                lambda state: {"messages": [Verifier().invoke(state["messages"])]}
            )
        },
    )
    async with open_service(
        tmp_path,
        Lead(snapshot=True),
        registry=registry,
        limits=Limits(parallel=2, per_run=3),
    ) as s:
        tid = s.store.thread("compare")["id"]
        ws = s.workspace(tid)
        ws.write("east.json", b'{"tea":4}')
        ws.write("west.json", b'{"tea":9}')
        rid = s.submit(tid, "compare")["id"]
        run = await s.wait(rid)
        assert run["status"] == "succeeded"
        assert json.loads(ws.read("delta.json")) == {"tea": 5}
        schedule = s.schedule(rid)
        first, second = schedule["batches"]
        assert len(first["tasks"]) == 2
        assert second["tasks"][0]["depends_on"] == [t["id"] for t in first["tasks"]]
        assert schedule["counts"] == {"succeeded": 3}
        assert schedule["remaining"] == schedule["capacity"]["running"] == 0
        assert "remaining this run: 1" in prompts[1]
        assert "remaining this run: 0" in prompts[-1]
        assert first["tasks"][0]["id"] in prompts[1]
        assert "tea" not in prompts[1]


@pytest.mark.parametrize("error_first", [False, True])
def test_mixed_tool_batch_and_successful_retry(error_first):
    error = ToolMessage(tool_call_id="a", status="error", content="looks good")
    ok = ToolMessage(tool_call_id="b", status="success", content="工具失败")
    batch = [error, ok] if error_first else [ok, error]
    final = AIMessage(content="ok")
    assert normalize({"messages": [*batch, final]}).reason == "unresolved_tool_error"
    structured = {"messages": batch, "structured_response": {"ok": True}}
    assert normalize(structured).reason == "unresolved_tool_error"
    retry = AIMessage(
        content="", tool_calls=[{"name": "read_file", "args": {}, "id": "retry"}]
    )
    recovered = ok.model_copy(update={"tool_call_id": "retry"})
    assert (
        normalize({"messages": [*batch, retry, recovered, final]}).status == "succeeded"
    )
    assert (
        normalize({"messages": [ok, AIMessage(content="工具失败")]}).status
        == "succeeded"
    )


@pytest.mark.asyncio
async def test_impossible_output_requirements_do_not_start_workers(tmp_path):
    lead = lead_model(
        [
            {"instruction": "write", "role": "research", "required_outputs": ["note"]},
            {"instruction": "write", "role": "general", "required_outputs": ["note"]},
            {"instruction": "invalid", "required_outputs": ["../note"]},
        ]
    )
    registry = Registry(
        Offline(),
        compiled={"general": RunnableLambda(lambda state: pytest.fail("started"))},
    )
    async with open_service(tmp_path, lead, registry=registry) as s:
        tid = s.store.thread("readonly")["id"]
        rid = s.submit(tid, "deliver")["id"]
        run = await s.wait(rid)
        rows = s.children(rid)
        assert len(rows) == 2
        assert all(
            r["status"] == "rejected"
            and r["reason"] == "outputs_not_supported"
            and r["started"] is None
            for r in rows
        )
        assert "Invalid assignment" in run["result"]


def test_private_fields_and_nonempty_fallback():
    state = {
        "messages": [AIMessage(content="real"), AIMessage(content="")],
        "private": "redacted",
    }
    assert normalize(state).result == "real"
    assert (
        normalize({**state, "structured_response": {"value": 1}}).result
        == '{"value": 1}'
    )
    assert normalize({"messages": []}).reason == "empty_response"
    assert (
        normalize(
            {"messages": [AIMessage(content="", additional_kwargs={"refusal": "no"})]}
        ).reason
        == "refused"
    )
    with pytest.raises(ValueError):
        Registry(
            Offline(),
            [Role(name="bad", description="bad", prompt="bad", tools=["delegate"])],
        )


@pytest.mark.asyncio
async def test_registry_projection_partial_failure_and_role_limits(tmp_path):
    captured = []

    async def observe(state):
        captured.append(state["messages"][0].text)
        return {
            "structured_response": {"ok": True},
            "messages": [
                AIMessage(
                    content="unused",
                    usage_metadata={
                        "input_tokens": 5,
                        "output_tokens": 1,
                        "total_tokens": 6,
                    },
                )
            ],
        }

    async def fail(state):
        raise RuntimeError("sensitive details")

    model = lead_model(
        [
            {"instruction": "one", "role": "observe"},
            {"instruction": "two", "role": "observe", "context": "snapshot"},
            {"instruction": "three", "role": "broken"},
            {"instruction": "four", "role": "unknown"},
            {"instruction": "five", "role": "observe"},
        ]
    )
    registry = Registry(
        model,
        [
            Role(
                name="observe", prompt="observe", description="observer", snapshot=True
            ),
            Role(name="broken", prompt="broken", description="broken"),
        ],
        compiled={"observe": RunnableLambda(observe), "broken": RunnableLambda(fail)},
    )
    async with open_service(tmp_path, model, registry=registry) as s:
        tid = s.store.thread("t")["id"]
        rid = s.submit(tid, "request-secret")["id"]
        run = await s.wait(rid)
        assert run["status"] == "succeeded" and "sensitive details" not in run["result"]
        assert "one" in captured and any(
            "request-secret" in text and "two" in text for text in captured
        )
        rows = s.children(rid)
        assert [r["reason"] for r in rows] == [
            None,
            None,
            "RuntimeError",
            "unknown_role",
            "message_limit",
        ]
        assert json.loads(rows[0]["result"]) == {"ok": True}
        assert s.child_usage(rid)["tokens"] == 12


@pytest.mark.asyncio
async def test_worker_limits_and_inputs(tmp_path):
    lead = lead_model(
        [
            {"role": "reader", "instruction": "/read allowed", "files": ["allowed"]},
            {"role": "reader", "instruction": "/read hidden"},
            {"role": "reader", "instruction": "x", "context": "snapshot"},
            {"role": "short", "instruction": "/write unexpected no"},
        ]
    )
    registry = Registry(
        Offline(),
        [
            Role(name="reader", description="read", prompt="read"),
            Role(
                name="short",
                description="limited",
                prompt="limited",
                tools=["write_file"],
                max_turns=1,
            ),
        ],
    )
    async with open_service(tmp_path, lead, registry=registry) as s:
        tid = s.store.thread("files")["id"]
        s.workspace(tid).write("hidden", b"private-value")
        s.workspace(tid).write("allowed", b"public-value")
        rid = s.submit(tid, "try")["id"]
        run = await s.wait(rid)
        assert "private-value" not in run["result"] and "public-value" in run["result"]
        a, b, c, d = s.children(rid)
        assert a["result"] == "public-value" and b["result"] != "private-value"
        assert c["reason"] == "snapshot_not_allowed"
        assert d["reason"] == "turn_limit" and not d["artifacts"]


@pytest.mark.asyncio
async def test_direct_child_cancel_keeps_sibling(tmp_path):
    started = asyncio.Event()

    async def hang(state):
        started.set()
        await asyncio.Event().wait()

    async def fast(state):
        return {"messages": [AIMessage(content="success")]}

    model = lead_model(
        [{"role": role, "instruction": "do"} for role in ["slow", "fast"]]
    )
    registry = Registry(
        model,
        [Role(name=r, description=r, prompt=r) for r in ["slow", "fast"]],
        compiled={"slow": RunnableLambda(hang), "fast": RunnableLambda(fast)},
    )
    async with open_service(tmp_path, model, registry=registry) as s:
        tid = s.store.thread("cancel")["id"]
        rid = s.submit(tid, "parallel")["id"]
        async with asyncio.timeout(5):
            await started.wait()
            slow = s.children(rid)[0]
            await s.cancel_child(rid, slow["id"])
            result = await s.wait(rid)
        assert [r["status"] for r in s.children(rid)] == ["cancelled", "succeeded"]
        assert result["status"] == "succeeded" and "success" in result["result"]
        assert not s.runtime.scheduler.active


@pytest.mark.asyncio
async def test_worker_checkpoint_and_parent_rejoin(tmp_path):
    started = asyncio.Event()
    writes = []

    class Paused(Offline):
        async def _agenerate(self, messages, **kwargs):
            if (
                messages[-1].type == "tool"
                and messages[-1].name == "write_file"
                and not started.is_set()
            ):
                started.set()
                await asyncio.Event().wait()
            if messages[-1].type == "human":
                writes.append(messages[-1].text)
            return self._generate(messages)

    lead = lead_model(
        [
            {"instruction": "/write result A"},
            {"instruction": "/read input", "files": ["input"]},
        ]
    )
    registry = Registry(Paused())
    async with open_service(tmp_path, lead, registry=registry) as s:
        tid = s.store.thread("restart")["id"]
        s.workspace(tid).write("input", b"orig")
        rid = s.submit(tid, "do both")["id"]
        async with asyncio.timeout(5):
            await started.wait()
            while not any(c["status"] == "succeeded" for c in s.children(rid)):
                await asyncio.sleep(0.005)
        before = s.children(rid)
        s.workspace(tid).write("input", b"new")
    async with open_service(tmp_path, lead, registry=registry) as s:
        assert s.store.get("runs", rid)["status"] == "interrupted"
        assert [r["status"] for r in s.children(rid)] == ["interrupted", "succeeded"]
        s.submit(tid, resume=rid)
        run = await asyncio.wait_for(s.wait(rid), 5)
        assert run["status"] == "succeeded" and "orig" in run["result"], run
        after = s.children(rid)
        assert [x["id"] for x in before] == [x["id"] for x in after]
        assert [r["attempt"] for r in after] == [2, 1]
        assert all(r["status"] == "succeeded" for r in after)
        assert len(writes) == 2 and any(
            e["kind"] == "child_resume" for e in s.store.events(rid)
        )
        assert s.read_output(rid, after[0]["id"], "result") == "A"
