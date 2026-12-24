"""Root graph, workers, and restart boundaries for P5/P6. No host job execution."""

import asyncio
import hashlib
import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from harness.execution import Journal
from harness.models import Offline
from harness.sandbox import JobResult
from harness.service import open_service
from harness.store import Conflict
from harness.subagents.specs import Registry, Role
from harness.usage import RunStop


class ControlledPool:
    image = "offline-test"
    capabilities = frozenset({"python"})
    timeout = 10

    def __init__(self, hook=None):
        self.calls = []
        self.hook = hook

    async def open(self):
        self.stop = asyncio.Event()

    async def maintain(self):
        await self.stop.wait()

    async def close(self):
        assert self.stop.is_set()

    async def run(self, files, script, args, *, outputs, operation_id, requirements):
        self.calls.append((files, script, args, operation_id, requirements))
        if self.hook:
            return self.hook()
        return JobResult(
            0,
            stdout="ok",
            stderr="details",
            outputs={name: b"result-" + name.encode() for name in outputs},
        )


def python_job(*outputs, inputs=()):
    return "/python-json " + json.dumps(
        {"code": "print(42)", "inputs": inputs, "outputs": outputs}
    )


@pytest.mark.asyncio
async def test_registered_scripts_and_explicit_transfer(tmp_path):
    pool = ControlledPool()
    async with open_service(tmp_path, Offline(), memory=False, pool=pool) as s:
        tid = s.store.thread("analysis")["id"]
        ws = s.workspace(tid)
        ws.write("a.csv", b"n\n1\n")
        ws.write("b.csv", b"n\n2\n")
        ws.write("private.txt", b"not selected")
        check = "/skill /skills/table-check/scripts/check.py a.csv"
        first = await s.wait(s.submit(tid, check)["id"])
        assert json.loads(first["result"])["stdout"] == "ok"
        assert pool.calls[0][0] == {"a.csv": b"n\n1\n"}
        assert pool.calls[0][2] == ["a.csv"]
        command = "/skill-json " + json.dumps(
            {
                "path": "/skills/data-analysis/scripts/analyze.py",
                "args": [
                    "compare",
                    "a.csv",
                    "b.csv",
                    "--key",
                    "n",
                    "--value",
                    "n",
                    "--output",
                    "differences.csv",
                ],
                "inputs": ["a.csv", "b.csv"],
                "outputs": ["differences.csv"],
            }
        )
        run = await s.wait(s.submit(tid, command)["id"])
        receipt = json.loads(run["result"])
        assert receipt["stderr"] == "details"
        assert set(receipt["published"]) == {"differences.csv"}
        assert ws.read("differences.csv") == "result-differences.csv"
        files, script, _, operation, requirements = pool.calls[1]
        assert set(files) == {"a.csv", "b.csv"} and requirements == ("python",)
        row = s.store.all("SELECT * FROM sandbox_jobs WHERE operation=?", operation)[0]
        assert (
            json.loads(row["manifest"])["script"] == hashlib.sha256(script).hexdigest()
        )
        for bad in (
            "/skill /skills/table-check/scripts/other.py a.csv",
            python_job("../bad"),
            python_job("a.csv", inputs=["a.csv"]),
            python_job("A", "a"),
            python_job(inputs=["missing"]),
        ):
            failed = await s.wait(s.submit(tid, bad)["id"])
            assert "工具失败" in failed["result"]
        assert len(pool.calls) == 2
        await s.wait(s.submit(tid, "/python print(1)")["id"])
        assert pool.calls[-1][0] == {}


@pytest.mark.asyncio
async def test_export_validates_batch_and_rechecks_target_after_execution(tmp_path):
    pool = ControlledPool(lambda: JobResult(0, outputs={"a": b"only"}))
    async with open_service(tmp_path, Offline(), pool=pool, memory=False) as s:
        tid = s.store.thread("versions")["id"]
        ws = s.workspace(tid)
        failed = await s.wait(s.submit(tid, python_job("a", "b"))["id"])
        assert json.loads(failed["result"])["error"] and not ws.names()
        ws.write("b", b"before")

        def race():
            ws.write("b", b"user edit")
            return JobResult(0, outputs={"a": b"one", "b": b"two"})

        pool.hook = race
        rid = s.submit(tid, python_job("a", "b"))["id"]
        assert (await s.wait(rid))["reason"] == "operation_pending"
        (op,) = s.pending_operations(rid)
        assert op["reason"] == "publication_conflict"
        assert op["published"] == {"a": hashlib.sha256(b"one").hexdigest()}
        assert ws.read("b") == "user edit"
        with pytest.raises(Conflict):
            s.resolve_operation(rid, op["id"], "not_executed")
        s.resolve_operation(rid, op["id"], "abandon")
        s.submit(tid, resume=rid)
        assert (await s.wait(rid))["status"] == "succeeded"
        assert len(pool.calls) == 2


@pytest.mark.asyncio
async def test_recover_staged_batch_without_second_container(tmp_path, monkeypatch):
    pool = ControlledPool()
    original = Journal.publish

    def power_loss(self, operation, workspace, check):
        workspace.write("a", b"result-a")
        raise RunStop("simulated_shutdown")

    async with open_service(tmp_path, Offline(), memory=False, pool=pool) as s:
        tid = s.store.thread("restart")["id"]
        monkeypatch.setattr(Journal, "publish", power_loss)
        rid = s.submit(tid, python_job("a", "b"))["id"]
        assert (await s.wait(rid))["reason"] == "simulated_shutdown"
        assert s.workspace(tid).names() == ["a"]
    monkeypatch.setattr(Journal, "publish", original)
    async with open_service(tmp_path, Offline(), memory=False, pool=pool) as s:
        s.submit(tid, resume=rid)
        run = await s.wait(rid)
        assert set(json.loads(run["result"])["published"]) == {"a", "b"}
        assert len(pool.calls) == 1 and s.workspace(tid).read("b") == "result-b"
        assert not s.store.all("SELECT * FROM sandbox_exports WHERE staged IS NOT NULL")


class Assign(Offline):
    def _generate(self, messages, *args, **kwargs):
        latest = next(m for m in reversed(messages) if isinstance(m, HumanMessage))
        if latest.text == "assign" and not isinstance(messages[-1], ToolMessage):
            calls = [
                {
                    "id": f"branch-{i}",
                    "name": "delegate",
                    "args": {
                        "role": role,
                        "instruction": python_job("out", inputs=[name]),
                        "files": [name],
                        "required_outputs": ["out"] if role == "writer" else [],
                    },
                }
                for i, (role, name) in enumerate(
                    [("writer", "a"), ("writer", "b"), ("reader", "b")]
                )
            ]
            return ChatResult(
                generations=[
                    ChatGeneration(message=AIMessage(content="", tool_calls=calls))
                ]
            )
        return super()._generate(messages, *args, **kwargs)


@pytest.mark.asyncio
async def test_worker_publication_uses_task_space_and_file_permissions(tmp_path):
    model = Assign()
    pool = ControlledPool()
    roles = [
        Role(
            name="writer",
            prompt="write",
            description="write",
            tools={"read_file", "write_file", "run_python"},
        ),
        Role(
            name="reader",
            prompt="read",
            description="read",
            tools={"read_file", "run_python"},
        ),
    ]
    async with open_service(
        tmp_path, model, memory=False, pool=pool, registry=Registry(model, roles)
    ) as s:
        tid = s.store.thread("branches")["id"]
        ws = s.workspace(tid)
        ws.write("a", b"first")
        ws.write("b", b"second")
        rid = s.submit(tid, "assign")["id"]
        assert (await s.wait(rid))["status"] == "succeeded"
        assert sorted((c[0] for c in pool.calls), key=lambda v: list(v)) == [
            {"a": b"first"},
            {"b": b"second"},
        ]
        children = s.children(rid)
        assert len(children) == 3
        for row in children:
            if row["role"] == "writer":
                assert "out" in row["artifacts"]
                assert s.read_output(rid, row["id"], "out") == "result-out"
            else:
                assert not row["artifacts"] and "无权导出" in row["result"]
        assert ws.names() == ["a", "b"]
