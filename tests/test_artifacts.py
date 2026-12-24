import json
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from harness.artifacts import HISTORY, RESULTS, Artifacts
from harness.files import MAX_FILE, Workspace
from harness.operations import Operations
from harness.store import Store


def request(name="lookup", *, dispatch="dispatch", count=1):
    calls = [{"name": name, "args": {}, "id": str(i)} for i in range(count)]
    msg = AIMessage(
        content="", tool_calls=calls, response_metadata={"relay_dispatch": dispatch}
    )
    return SimpleNamespace(
        tool_call=calls[0], state={"messages": [msg]}, tool=SimpleNamespace(name=name)
    )


def reply(text):
    return ToolMessage(content=text, tool_call_id="0", name="lookup", id="original")


def test_graph_private_reference_and_unicode_paging(tmp_path):
    root = tmp_path / "history" / "thread" / "worker"
    store = Artifacts(root, run_id="run", readable=True)
    text = "α\r\n🦆中文" * 2000
    original = reply(text)
    first = store.project(original, request())
    note = json.loads(first.content)
    name = note["name"]
    assert name.startswith(RESULTS)
    assert text.startswith(note["head"]) and text.endswith(note["tail"])
    assert first.id == original.id and original.content == text
    assert first == store.project(original, request())
    assert first != store.project(original, request(dispatch="later"))
    assert len(list((root / "large_tool_results").iterdir())) == 2
    reopened = Artifacts(root, run_id="another", readable=True)
    parts = []
    offset = 0
    while offset is not None:
        page = json.loads(reopened.read(name, offset, 1003))
        assert page["offset"] == offset
        assert (page["next_offset"] is None) == page["eof"]
        parts.append(page["content"])
        offset = page["next_offset"]
    assert "".join(parts) == text
    sibling = Artifacts(root.parent / "sibling", run_id="run", readable=True)
    with pytest.raises(ValueError):
        sibling.read(name)
    with pytest.raises(ValueError):
        reopened.read(name, 0, 8001)
    with pytest.raises(ValueError):
        reopened.read(name, -1, 100)
    with pytest.raises(ValueError):
        reopened.read(RESULTS + "../worker" + name)


def test_batch_shares_and_structured_projection(tmp_path):
    store = Artifacts(tmp_path, run_id="run", readable=True)
    text = json.dumps({"values": ["A"] * 800})
    assert store.project(reply(text), request()).content == text
    compact = store.project(reply(text), request(count=2))
    ref = compact.additional_kwargs["relay_offload"]
    assert json.loads(compact.content)["type"] == "json"
    assert len(compact.content) <= 3000
    first = json.loads(store.read(ref["name"]))
    assert not first["eof"] and first["next_offset"] == len(first["content"])
    second = json.loads(store.read(ref["name"], offset=first["next_offset"]))
    assert second["eof"] and second["next_offset"] is None
    assert first["content"] + second["content"] == text
    blocks = [{"type": "text", "text": "大" * 7000}]
    note = json.loads(store.project(reply(blocks), request()).content)
    assert note["type"] == "blocks" and "head" not in note
    page = json.loads(store.read(note["name"], length=8000))
    assert json.loads(page["content"]) == blocks
    for name in (
        "read_output",
        "background_task",
        "delegate",
        "read_file",
        "memory_search",
        "memory_write",
    ):
        msg = reply(text)
        assert store.project(msg, request(name), limit=100) is msg


def test_unavailable_does_not_authorize_a_retry(tmp_path, monkeypatch):
    msg = reply("x" * 7000)
    restricted = Artifacts(tmp_path, run_id="run", readable=False)
    denied = restricted.project(msg, request())
    assert denied.status == "error" and RESULTS not in denied.content
    assert not list(tmp_path.iterdir())
    store = Artifacts(tmp_path, run_id="run", readable=True)
    assert store.project(reply("x" * (MAX_FILE + 1)), request()).status == "error"

    def full(*args):
        raise OSError("disk full")

    monkeypatch.setattr("harness.artifacts.os.replace", full)
    unavailable = store.project(msg, request())
    assert unavailable.status == "error"
    assert "relay_tool_exception" not in unavailable.additional_kwargs
    assert "relay_offload" not in unavailable.additional_kwargs
    assert not list((tmp_path / "large_tool_results").iterdir())


@pytest.mark.asyncio
async def test_history_append_and_retention(tmp_path):
    artifacts = Artifacts(tmp_path, run_id="run", readable=True)
    backend = artifacts.backend
    name = HISTORY + "session_" + "1" * 32 + ".md"
    assert (await backend.awrite(RESULTS + "call", "attempt")).error
    assert (await backend.awrite(HISTORY + "../escape.md", "attempt")).error
    assert not (await backend.awrite(name, "初始\n")).error
    assert (await backend.awrite(name, "different")).error
    assert not (await backend.aedit(name, "初始\n", "初始\n追加")).error
    assert (await backend.aedit(name, "初始\n", "初始\n迟到")).error
    (downloaded,) = await backend.adownload_files([name])
    assert downloaded.content == "初始\n追加".encode()
    assert json.loads(artifacts.read(name, 3))["content"] == "追加"
    item = artifacts.project(reply("A" * 9000), request())
    ref = item.additional_kwargs["relay_offload"]
    assert artifacts.collect(referenced={name, ref["name"]}, before=float("inf")) == []
    assert artifacts.collect(referenced={name}, before=float("inf")) == [ref["name"]]
    with pytest.raises(ValueError):
        artifacts.read(ref["name"])
    assert json.loads(artifacts.read(name))["eof"]


@pytest.mark.asyncio
async def test_sdk_retry_reuses_history_and_does_not_repeat_append(tmp_path):
    def reopen():
        return Artifacts(tmp_path / "lead", run_id="run", readable=True).backend

    history = reopen()
    name = HISTORY + history.session_id + ".md"
    other = Artifacts(tmp_path / "worker", run_id="run", readable=True)
    assert other.backend.session_id != history.session_id
    for timestamp in ("original", "retry"):
        history = reopen()
        assert name == HISTORY + history.session_id + ".md"
        with history.span([reply("first")]):
            write = await history.awrite(
                name, f"## Summarized at {timestamp}\n\nfirst\n\n"
            )
            assert not write.error
    for timestamp in ("original", "retry"):
        history = reopen()
        (before,) = await history.adownload_files([name])
        old = before.content.decode()
        with history.span([reply("next")]):
            edit = await history.aedit(
                name, old, old + f"## Summarized at {timestamp}\n\nnext\n\n"
            )
            assert not edit.error
    (final,) = await history.adownload_files([name])
    assert final.content.count(b"## Summarized at") == 2
    assert b"retry" not in final.content


@pytest.mark.asyncio
async def test_replay_verifies_private_contents_and_skips_live_search(tmp_path):
    store = Store(tmp_path)
    with closing(store.db):
        run = store.begin(store.thread("test")["id"], "test")
        store.start(run["id"])
        workspace = Workspace(tmp_path / "workspace", tmp_path)
        private = Artifacts(tmp_path / "history", run_id=run["id"], readable=True)
        req = request()
        lookup = request("memory_search")
        layer = Operations(store).middleware(
            run=run,
            branch=None,
            workspace=workspace,
            tools=[req.tool, lookup.tool],
            fingerprint="v1",
            artifacts=private,
        )
        projected = private.project(reply("x" * 10000), req)
        handler = AsyncMock(return_value=projected)
        first = await layer.awrap_tool_call(req, handler)
        assert first == await layer.awrap_tool_call(req, handler)
        assert not workspace.names()
        path = tmp_path / "history" / json.loads(first.content)["name"].lstrip("/")
        path.write_bytes(b"x" * 9999 + b"y")
        with pytest.raises(ValueError):
            private.read(json.loads(first.content)["name"])
        missing = await layer.awrap_tool_call(req, handler)
        assert missing.status == "error" and missing.id == first.id
        handler.assert_awaited_once()
        search = AsyncMock(side_effect=[reply("earlier"), reply("new")])
        assert (await layer.awrap_tool_call(lookup, search)).text == "earlier"
        assert (await layer.awrap_tool_call(lookup, search)).text == "new"
