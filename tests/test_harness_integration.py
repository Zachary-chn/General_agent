"""Exercise the graph and durable services. Only the model and container are scripted."""

import asyncio
import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from harness.models import Offline
from harness.sandbox import JobResult, OutcomeUnknown
from harness.service import open_service
from harness.subagents.specs import Registry, Role


class ShellPool:
    image = "controlled"
    capabilities = frozenset({"python", "sh"})
    timeout = 10

    def __init__(self, *, interrupted=False):
        self.interrupted = interrupted
        self.calls = []

    async def open(self):
        self.stop = asyncio.Event()

    async def maintain(self):
        await self.stop.wait()

    async def close(self):
        assert self.stop.is_set()

    async def run(
        self, files, script, args, *, interpreter, outputs, operation_id, requirements
    ):
        self.calls.append((files, script, interpreter, outputs, requirements))
        if self.interrupted:
            raise OutcomeUnknown("no exit status")
        # Mirror the fixture command without spawning a host process.
        diff = sorted(
            set(files["b.csv"].splitlines()) - set(files["a.csv"].splitlines())
        )
        return JobResult(
            0, stdout="audit " * 1400, outputs={"diff.csv": b"\n".join(diff)}
        )


def reply(text="", *, tool=None, **args):
    calls = [{"name": tool, "args": args, "id": "invoke-" + tool}] if tool else []
    return ChatResult(
        generations=[ChatGeneration(message=AIMessage(content=text, tool_calls=calls))]
    )


@pytest.mark.asyncio
async def test_selected_files_to_private_evidence_and_targeted_report(tmp_path):
    seen = {"lead": [], "worker": []}
    command = "grep -Fvx -f a.csv b.csv > diff.csv"

    class Script(Offline):
        def _generate(self, messages, *args, **kwargs):
            lead = (
                next(m for m in reversed(messages) if isinstance(m, HumanMessage)).text
                == "compare"
            )
            history = seen["lead" if lead else "worker"]
            history.append((messages[0].text, messages[-1].text))
            last = messages[-1] if isinstance(messages[-1], ToolMessage) else None
            if not lead:
                if not last:
                    return reply(
                        tool="run_shell",
                        command=command,
                        inputs=["a.csv", "b.csv"],
                        outputs=["diff.csv"],
                    )
                if last.name == "run_shell":
                    return reply(
                        tool="read_file", name=json.loads(last.text)["name"], length=200
                    )
                return reply("See diff.csv")
            if not last:
                return reply(tool="read_file", name="/skills/data-analysis/SKILL.md")
            if last.name == "read_file":
                return reply(
                    tool="grep",
                    query="tbd",
                    pattern="*.md",
                    ignore_case=True,
                    context_lines=1,
                )
            if last.name == "grep":
                return reply(
                    tool="delegate",
                    role="operator",
                    instruction="Find new rows",
                    files=["a.csv", "b.csv"],
                    required_outputs=["diff.csv"],
                )
            if last.name == "delegate":
                return reply(
                    tool="read_output",
                    task_id=json.loads(last.text)["task"],
                    name="diff.csv",
                )
            if last.name == "read_output":
                return reply(
                    tool="edit_file",
                    name="report.md",
                    old_string="TBD",
                    new_string=last.text.strip(),
                )
            return reply("report.md")

    model = Script()
    role = Role(
        name="operator",
        description="Compare files",
        prompt="Report new rows.",
        tools={"read_file", "write_file", "run_shell"},
    )
    pool = ShellPool()
    async with open_service(
        tmp_path, model, memory=False, pool=pool, registry=Registry(model, [role])
    ) as service:
        tid = service.store.thread("lists")["id"]
        ws = service.workspace(tid)
        inputs = {"a.csv": b"A\n", "b.csv": b"A\nB\n"}
        for name, data in inputs.items():
            ws.write(name, data)
        ws.write("private.txt", b"not selected")
        ws.write("report.md", b"New: TBD\nUnverified externally.")
        rid = service.submit(tid, "compare")["id"]
        result = await service.wait(rid)
        assert result["status"] == "succeeded", result
        assert pool.calls == [(inputs, command.encode(), "sh", ("diff.csv",), ("sh",))]
        (child,) = service.children(rid)
        assert child["usable_as_evidence"] and "diff.csv" in child["artifacts"]
        assert "diff.csv" not in ws.names()
        assert ws.read("report.md") == "New: B\nUnverified externally."
        assert any(row["branch"] == child["id"] for row in service.model_calls(rid))

    lead, worker = seen["lead"], seen["worker"]
    assert "data-analysis" in lead[0][0] and "deep-research" not in lead[0][0]
    assert "先看输入，再决定怎么算" not in lead[0][0]
    assert "先看输入，再决定怎么算" in lead[1][1]
    assert json.loads(lead[2][1]) == [
        {"name": "report.md", "line": 1, "text": "New: TBD", "is_match": True},
        {
            "name": "report.md",
            "line": 2,
            "text": "Unverified externally.",
            "is_match": False,
        },
    ]
    assert "run_shell" in worker[0][0]
    assert not any(
        name in worker[0][0]
        for name in ("edit_file", "run_skill", "<delegation>", "data-analysis")
    )
    assert json.loads(worker[1][1])["name"].startswith("/large_tool_results/")
    page = json.loads(worker[2][1])
    assert "audit" in page["content"] and page["next_offset"] == 200


@pytest.mark.asyncio
async def test_unconfirmed_shell_is_not_sent_again_after_restart(tmp_path):
    pool = ShellPool(interrupted=True)
    async with open_service(tmp_path, Offline(), memory=False, pool=pool) as service:
        tid = service.store.thread("unknown")["id"]
        rid = service.submit(tid, "/shell echo check")["id"]
        assert (await service.wait(rid))["reason"] == "operation_pending"
    async with open_service(tmp_path, Offline(), memory=False, pool=pool) as service:
        (op,) = service.pending_operations(rid)
        assert op["reason"] == "sandbox_outcome_unknown"
        service.resolve_operation(rid, op["id"], "abandon")
        service.submit(tid, resume=rid)
        assert (await service.wait(rid))["status"] == "succeeded"
        assert len(pool.calls) == 1
