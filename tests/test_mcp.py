import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_mcp_adapters.client import MultiServerMCPClient
from mcp import types

from harness.artifacts import Artifacts
from harness.mcp import MCPNotSent, open_tools
from harness.models import Offline
from harness.service import open_service
from harness.skills import pin_skills
from harness.usage import RunStop


def configure(root, **policy):
    path = root / "mcp.json"
    path.write_text(
        json.dumps(
            {
                "lab": {
                    "transport": "stdio",
                    "command": sys.executable,
                    "args": [str(Path(__file__).with_name("mcp_peer.py")), str(root)],
                },
                "broken": {"transport": "unsupported", "command": "hidden-value"},
            }
        )
    )
    path.with_name("mcp_policy.json").write_text(json.dumps({"lab": policy}))
    return path


def emit(*args, **kwargs):
    pass


@pytest.mark.asyncio
async def test_tavily_example_optional_role_and_discovery(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    path = root / "examples" / "tavily" / "mcp.json"
    snapshot = pin_skills(tmp_path, root / "skills", "web")
    catalog = [
        types.Tool(
            name="tavily_search",
            inputSchema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        ),
        types.Tool(name="tavily_crawl", inputSchema={"type": "object"}),
    ]
    calls, connections, events = [], [], []

    async def list_tools(cursor=None):
        return types.ListToolsResult(tools=catalog)

    async def call_tool(name, args):
        calls.append((name, args))
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="page")]
        )

    async def initialize():
        pass

    @asynccontextmanager
    async def session(connection, **kwargs):
        connections.append(connection)
        yield SimpleNamespace(
            initialize=initialize, list_tools=list_tools, call_tool=call_tool
        )

    monkeypatch.setattr("langchain_mcp_adapters.tools.create_session", session)
    monkeypatch.setattr("langchain_mcp_adapters.client.create_session", session)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)

    def log(kind, **payload):
        events.append(payload)

    async with open_tools(path, log) as offline:
        assert not offline.tools and not offline.capabilities
    monkeypatch.setenv("TAVILY_API_KEY", "fixture-value")
    async with open_tools(path, log, role="research") as worker:
        assert not worker.tools
    assert not connections

    def skills(view):
        return snapshot.view(
            tools={"read_file", *view.effects}, capabilities=view.capabilities
        ).index

    async with open_tools(path, log) as search:
        assert search.capabilities == {"web_search": "web_tavily_search"}
        assert "deep-research" not in skills(search)
        assert await search.tools[0].ainvoke({"query": "public"}) == "page"
    catalog.append(
        types.Tool(
            name="tavily_extract",
            inputSchema={
                "type": "object",
                "properties": {"urls": {"type": "array", "items": {"type": "string"}}},
                "required": ["urls"],
            },
        )
    )
    async with open_tools(path, log) as full:
        assert full.effects == {
            "web_tavily_search": "read",
            "web_tavily_extract": "read",
        }
        assert full.capabilities == {
            "web_search": "web_tavily_search",
            "web_fetch": "web_tavily_extract",
        }
        assert "deep-research" in skills(full)
        extract = next(
            t for t in full.tools if t.name == full.capabilities["web_fetch"]
        )
        args = {"urls": ["https://example.org/"]}
        assert await extract.ainvoke(args) == "page"
    assert calls == [("tavily_search", {"query": "public"}), ("tavily_extract", args)]
    assert connections[0]["headers"] == {"Authorization": "Bearer fixture-value"}
    assert "fixture-value" not in str(events)


async def invoke(view, name, **args):
    tool = next(tool for tool in view.tools if tool.name == "lab_" + name)
    return await tool.ainvoke(
        {"name": tool.name, "type": "tool_call", "id": "t1", "args": args}
    )


@pytest.mark.asyncio
async def test_pagination_roles_content_and_authorized_read(tmp_path):
    path = configure(
        tmp_path,
        roles={"lead": ["*"], "research": ["lookup"]},
        read_only=["lookup"],
        capabilities={"data_dictionary": "lookup", "web_fetch": "missing"},
        resources={"lead": ["file:///note"]},
        session="graph",
    )
    events = []
    async with open_tools(path, lambda *a, **k: events.append(k)) as lead:
        assert lead.effects["lab_lookup"] == "read"
        assert lead.effects["lab_commit"] == "external"
        assert lead.origins["lab_lookup"] == "lab/lookup"
        assert lead.capabilities == {"data_dictionary": "lab_lookup"}
        assert any(e.get("server") == "broken" and e.get("error") for e in events)
        assert "hidden-value" not in str(events)
        invalid = await invoke(lead, "lookup", n="bad")
        assert invalid.status == "error" and invalid.tool_call_id == "t1"
        assert not (tmp_path / "lookup").exists()
        rejected = await invoke(lead, "fail")
        assert (rejected.status, rejected.text, rejected.tool_call_id) == (
            "error",
            "declined",
            "t1",
        )
        first = await invoke(lead, "lookup", n=2)
        assert first.artifact is None
        assert json.loads(first.text) == {
            "structuredContent": {"n": 2, "count": 1},
            "content": [
                {"name": "note", "uri": "file:///note", "mimeType": "text/plain"}
            ],
        }
        denied = await invoke(lead, "read_resource", uri="file:///other")
        assert denied.status == "error" and not (tmp_path / "resources").exists()
        allowed = await invoke(lead, "read_resource", uri="file:///note")
        assert json.loads(allowed.text)[0]["text"] == "permitted"

        async with open_tools(
            path, emit, role=SimpleNamespace(name="research")
        ) as worker:
            assert worker.effects == {"lab_lookup": "read"}
            other = await invoke(worker, "lookup", n=2)
            assert json.loads(other.text)["structuredContent"]["count"] == 1
        second = await invoke(lead, "lookup", n=2)
        assert json.loads(second.text)["structuredContent"]["count"] == 2

    async with open_tools(path, emit, role="verify") as denied:
        assert not denied.tools and not denied.capabilities
    async with open_tools(path, emit, resumed=True) as recovered:
        assert recovered.digest == lead.digest
        lost = await invoke(recovered, "lookup", n=3)
        assert lost.status == "error" and "会话已丢失" in lost.text


@pytest.mark.asyncio
async def test_graph_owner_closes_on_cancel(tmp_path):
    path = configure(tmp_path, session="graph")
    ready = asyncio.Event()

    async def graph():
        async with open_tools(path, emit) as view:
            await invoke(view, "lookup", n=1)
            ready.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(graph())
    try:
        await asyncio.wait_for(ready.wait(), timeout=15)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert (tmp_path / "closed").read_text() == (tmp_path / "lookup").read_text()


@pytest.mark.asyncio
async def test_cancel_before_session_is_not_a_send(tmp_path, monkeypatch):
    path = configure(tmp_path)
    started = asyncio.Event()

    @asynccontextmanager
    async def blocked(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()
        yield

    async with open_tools(path, emit) as view:
        monkeypatch.setattr(MultiServerMCPClient, "session", blocked)
        task = asyncio.create_task(invoke(view, "commit"))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(MCPNotSent):
            await task
        assert not (tmp_path / "commit").exists()


@pytest.mark.asyncio
async def test_graph_session_loss_never_reconnects(tmp_path):
    path = configure(tmp_path, session="graph", read_only=["lookup"])
    (tmp_path / "disconnect").touch()
    async with open_tools(path, emit) as view:
        for _ in range(2):
            result = await invoke(view, "lookup", n=3)
            assert result.status == "error" and "会话已丢失" in result.text
        assert len((tmp_path / "lookup").read_text().splitlines()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", [False, True])
async def test_retry_read_checks_new_contract(tmp_path, drift):
    path = configure(tmp_path, read_only=["lookup"])
    (tmp_path / "disconnect").touch()
    if drift:
        (tmp_path / "drift").touch()
    async with open_tools(path, emit) as view:
        result = await invoke(view, "lookup", n=2)
        assert result.status == ("error" if drift else "success")
        assert len((tmp_path / "lookup").read_text().splitlines()) == (
            1 if drift else 2
        )


@pytest.mark.asyncio
async def test_required_and_name_collisions(tmp_path):
    path = configure(tmp_path, required=True, roles={"lead": ["missing"]})
    with pytest.raises(RunStop, match="mcp_required_unavailable"):
        async with open_tools(path, emit):
            pytest.fail("missing required tool")
    path = configure(tmp_path, resources={"lead": ["file:///note"]})
    config = json.loads(path.read_text())
    config["lab_read"] = config["lab"]
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="Duplicate MCP tool"):
        async with open_tools(path, emit):
            pytest.fail("lab_read + resource collides with lab + read_resource")
    # Filter before checking conflicts.
    policy = {
        "lab": {"resources": {"lead": ["file:///note"]}},
        "lab_read": {"roles": {"lead": ["lookup"]}},
    }
    path.with_name("mcp_policy.json").write_text(json.dumps(policy))
    async with open_tools(path, emit) as view:
        assert view.origins["lab_read_resource"] == "lab/@resources/read"
        assert view.origins["lab_read_lookup"] == "lab_read/lookup"


class _Ask(Offline):
    target: str

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if any(isinstance(msg, ToolMessage) for msg in messages):
            return super()._generate(messages, stop, run_manager, **kwargs)
        call = {"name": self.target, "args": {}, "id": "dispatch"}
        request = AIMessage(content="", tool_calls=[call])
        return ChatResult(generations=[ChatGeneration(message=request)])


@pytest.mark.asyncio
async def test_lost_write_ack_requires_reconciliation_even_after_restart(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("SANDBOX", raising=False)
    configure(tmp_path)
    model = _Ask(target="lab_commit")
    async with open_service(tmp_path, model=model, memory=False) as service:
        tid = service.store.thread("test")["id"]
        rid = service.submit(tid, "submit")["id"]
        first = await service.wait(rid)
        assert first["reason"] == "operation_pending"
    async with open_service(tmp_path, model=model, memory=False) as service:
        service.submit(tid, resume=rid)
        assert (await service.wait(rid))["reason"] == "operation_pending"
        (op,) = service.pending_operations(rid)
        service.resolve_operation(rid, op["id"], "completed", "confirmed")
        service.submit(tid, resume=rid)
        assert (await service.wait(rid))["result"] == "confirmed"
        assert len((tmp_path / "commit").read_text().splitlines()) == 1


@pytest.mark.asyncio
async def test_large_structured_content_survives_receipt(tmp_path, monkeypatch):
    monkeypatch.delenv("SANDBOX", raising=False)
    configure(tmp_path, read_only=["large"])
    async with open_service(
        tmp_path, model=_Ask(target="lab_large"), memory=False
    ) as service:
        tid = service.store.thread("test")["id"]
        rid = service.submit(tid, "large")["id"]
        row = await service.wait(rid)
        assert row["status"] == "succeeded"
        (op,) = service.store.all(
            "SELECT effect,result FROM tool_operations WHERE run=?", rid
        )
        assert op["effect"] == "read"
        message = ToolMessage.model_validate_json(op["result"])
        ref = message.additional_kwargs["relay_offload"]
        assert json.loads(row["result"])["name"] == ref["name"]
        artifacts = Artifacts(
            tmp_path / "history" / tid / "lead", run_id=rid, readable=True
        )
        first = json.loads(artifacts.read(ref["name"], length=8000))
        rest = json.loads(artifacts.read(ref["name"], first["next_offset"]))
        assert rest["eof"]
        data = json.loads(first["content"] + rest["content"])
        assert data["structuredContent"]["data"] == "q" * 9000
