import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage

from harness.artifacts import Artifacts
from harness.files import Workspace
from harness.mcp import discover
from harness.models import Offline
from harness.runtime import Trace
from harness.sandbox import Pool
from harness.service import open_service


@pytest.mark.asyncio
async def test_mcp_stdio(tmp_path):
    cfg = tmp_path / "mcp.json"
    cfg.write_text(
        json.dumps(
            {
                "lab": {
                    "transport": "stdio",
                    "command": sys.executable,
                    "args": [str(Path(__file__).with_name("mcp_fixture.py"))],
                }
            }
        )
    )
    tools = await discover(cfg, lambda *a, **k: None)
    assert len(tools) == 1 and tools[0].name.startswith("lab")
    assert tools[0].args["n"]["type"] == "integer"
    assert "14" in str(await tools[0].ainvoke({"n": 7}))


class Fake:
    def __init__(self):
        self.created = 0
        self.removed = []

    def open(self):
        pass

    def create(self):
        self.created += 1
        return self.created

    def healthy(self, x):
        return x != 1

    def destroy(self, x):
        self.removed.append(x)

    def execute(self, x, files, script, args):
        time.sleep(float(script))
        return x

    def close(self):
        pass


@pytest.mark.asyncio
async def test_dead_and_timed_out_box():
    fake = Fake()
    pool = Pool(fake, 1, 0.03)
    await pool.open()
    assert await pool.run({}, b"0", []) == 2
    with pytest.raises(TimeoutError):
        await pool.run({}, b".1", [])
    task = asyncio.create_task(pool.run({}, b".02", []))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await pool.close()
    assert fake.removed == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_offload(tmp_path):
    ws = Workspace(tmp_path / "files", tmp_path)
    artifacts = Artifacts(tmp_path / "history", run_id="r", readable=True)
    trace = Trace(lambda *args, **kwargs: None, artifacts)

    async def big(_):
        return ToolMessage(content="大" * 9000, tool_call_id="1")

    reply = await trace.awrap_tool_call(
        SimpleNamespace(tool_call={"name": "large", "id": "1"}, state={}), big
    )
    assert not ws.names()
    name = json.loads(reply.text)["name"]
    assert len(reply.text) < 900
    assert json.loads(artifacts.read(name, 8999))["content"] == "大"


@pytest.mark.asyncio
async def test_context_summary(tmp_path, monkeypatch):
    monkeypatch.delenv("SANDBOX", raising=False)
    async with open_service(tmp_path, Offline(profile={"max_input_tokens": 4096})) as s:
        tid = s.store.thread("ctx")["id"]
        for _ in range(7):
            row = await s.wait(s.submit(tid, "x " * 2400)["id"])
            assert row["status"] == "succeeded"
        assert any((tmp_path / "history").rglob("*.md"))
        assert sum(s.usage(run["id"])["summaries"] for run in s.store.history(tid)) > 0
