"""Offline lead and workers, real tool dispatch, scheduler and graph checkpoints."""

import asyncio
import json
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from harness.models import Offline
from harness.service import open_service
from harness.subagents.specs import Limits, Registry


class Lead(Offline):
    def _generate(self, messages, *args, **kwargs):
        last = messages[-1]
        if isinstance(last, ToolMessage):
            reply = AIMessage(content=last.text)
        else:
            call = json.loads(last.text)
            reply = AIMessage(content="", tool_calls=[{"id": uuid4().hex, **call}])
        return ChatResult(generations=[ChatGeneration(message=reply)])


async def turn(service, tid, name, **args):
    prompt = json.dumps({"name": name, "args": args})
    rid = service.submit(tid, prompt)["id"]
    run = await asyncio.wait_for(service.wait(rid), 5)
    assert run["status"] == "succeeded", run
    return rid, run["result"]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("SANDBOX", raising=False)


@pytest.mark.asyncio
async def test_background_overlap_wait_and_queued_snapshot(tmp_path):
    started, release = asyncio.Event(), asyncio.Event()

    class Worker(Offline):
        async def _agenerate(self, messages, **kwargs):
            if messages[-1].text == "long":
                started.set()
                await release.wait()
                return ChatResult(
                    generations=[
                        ChatGeneration(message=AIMessage(content="a" * 5000 + "end"))
                    ]
                )
            return self._generate(messages)

    async with open_service(
        tmp_path, Lead(), registry=Registry(Worker()), limits=Limits(parallel=1)
    ) as s:
        tid = s.store.thread("parallel")["id"]
        rid, response = await turn(
            s, tid, "delegate", instruction="long", background=True
        )
        task = json.loads(response)["task"]
        await asyncio.wait_for(started.wait(), 3)
        assert (await s.wait_child(rid, task, timeout=0))["status"] == "running"
        assert s.usage(rid)["background_pending"] == s.usage(rid)["in_flight"] == 1
        s.workspace(tid).write("input", b"original")
        other, receipt = await turn(
            s,
            tid,
            "delegate",
            instruction="/read input",
            files=["input"],
            background=True,
        )
        queued = json.loads(receipt)["task"]
        s.workspace(tid).write("input", b"changed")
        assert len(s.background_tasks(tid)) == 2
        assert s.schedule(other)["capacity"]["waiting"] == 1
        release.set()
        _, result = await turn(s, tid, "background_task", action="wait", task_id=task)
        report = json.loads(result)
        assert report["status"] == "succeeded" and report["result_truncated"]
        assert s.usage(rid)["background_pending"] == s.usage(rid)["in_flight"] == 0
        assert s.usage(rid)["calls"] == s.usage(rid)["unknown_usage"] == 3
        _, tail = await turn(s, tid, "read_output", task_id=task, offset=5000)
        assert tail == "end"
        assert (await s.wait_child(other, queued, 3))["result"] == "original"
        stranger = s.store.thread("other")["id"]
        assert not s.background_tasks(stranger)
        _, denied = await turn(s, stranger, "read_output", task_id=task, offset=5000)
        assert denied != "end" and "KeyError" in denied


@pytest.mark.asyncio
async def test_cancel_from_later_turn(tmp_path):
    class Worker(Offline):
        async def _agenerate(self, messages, **kwargs):
            await asyncio.Event().wait()

    async with open_service(tmp_path, Lead(), registry=Registry(Worker())) as s:
        tid = s.store.thread("cancel")["id"]
        rid, receipt = await turn(
            s, tid, "delegate", instruction="slow", background=True
        )
        task = json.loads(receipt)["task"]
        _, result = await turn(s, tid, "background_task", action="cancel", task_id=task)
        assert json.loads(result)["status"] == "cancelled"
        assert s.store.get("runs", rid)["status"] == "succeeded"
        assert s.runtime.scheduler.count == 0


@pytest.mark.asyncio
async def test_resume_after_service_restart_without_reopening_parent(tmp_path):
    written = asyncio.Event()

    class Worker(Offline):
        async def _agenerate(self, messages, **kwargs):
            if messages[-1].type == "tool" and not written.is_set():
                written.set()
                await asyncio.Event().wait()
            return self._generate(messages)

    registry = Registry(Worker())
    async with open_service(tmp_path, Lead(), registry=registry) as s:
        tid = s.store.thread("recovery")["id"]
        rid, receipt = await turn(
            s, tid, "delegate", instruction="/write note saved", background=True
        )
        task = json.loads(receipt)["task"]
        await asyncio.wait_for(written.wait(), 3)
    async with open_service(tmp_path, Lead(), registry=registry) as s:
        assert s.background_tasks(tid)[0]["status"] == "interrupted"
        await s.resume_background(tid, task)
        row = await s.wait_child(rid, task, 5)
        assert (row["status"], row["attempt"]) == ("succeeded", 2)
        assert s.read_output(rid, task, "note") == "saved"
        calls = [
            e
            for e in s.store.events(rid)
            if e["kind"] == "tool_start" and e["payload"]["name"] == "write_file"
        ]
        assert len(calls) == 1
        assert s.store.get("runs", rid)["attempt"] == 1
