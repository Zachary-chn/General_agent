"""Flat workspace search, local edits and interrupted publication."""

import asyncio
import hashlib
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from harness.file_tools import file_tools
from harness.files import Workspace, bind_edit, prepare_edit
from harness.operations import Operations
from harness.store import Store
from harness.subagents.workspace import TaskSpace
from harness.usage import RunStop


def tools_for(ws):
    return {tool.name: tool for tool in file_tools(ws, None, SimpleNamespace(index=""))}


@pytest.mark.asyncio
async def test_grep_context_across_overlaps_and_files(tmp_path):
    ws = Workspace(tmp_path / "files", tmp_path / "skills")
    ws.write("a.txt", b"zero\r\nA.B\r\naxb\r\na.b\r\nA.B\r\nend")
    ws.write("b.txt", b"start\nA.b")
    ws.write("other.TXT", b"A.B")
    grep = tools_for(ws)["grep"]
    args = {"query": "a.b", "pattern": "*.txt"}
    assert await grep.ainvoke(args) == [{"name": "a.txt", "line": 4, "text": "a.b"}]
    args.update(ignore_case=True, context_lines=1)
    rows = await grep.ainvoke(args)
    assert [(r["name"], r["line"]) for r in rows] == [
        *(("a.txt", i) for i in range(1, 7)),
        ("b.txt", 1),
        ("b.txt", 2),
    ]
    assert [r["is_match"] for r in rows] == [
        False,
        True,
        False,
        True,
        True,
        False,
        False,
        True,
    ]
    assert [r["text"] for r in rows] == [
        "zero",
        "A.B",
        "axb",
        "a.b",
        "A.B",
        "end",
        "start",
        "A.b",
    ]
    assert await grep.ainvoke({**args, "limit": 1}) == rows[:3]
    assert await grep.ainvoke({**args, "limit": 2}) == rows[:4]


@pytest.mark.asyncio
async def test_grep_context_bounds(tmp_path):
    ws = Workspace(tmp_path / "files", tmp_path / "skills")
    ws.write("one", ("界" * 300 + "É\n\n" + "x" * 260 + "\nend\noutside").encode())
    grep = tools_for(ws)["grep"]
    args = {"query": "é", "ignore_case": True}
    rows = await grep.ainvoke({**args, "context_lines": 3})
    assert [r["text"] for r in rows] == ["界" * 239 + "É", "", "x" * 240, "end"]
    for n in (-1, 4):
        with pytest.raises(ValueError, match="context_lines"):
            await grep.ainvoke({**args, "context_lines": n})


@pytest.mark.asyncio
async def test_flat_glob_and_literal_grep(tmp_path):
    ws = Workspace(tmp_path / "files", tmp_path / "skills")
    ws.write("a.txt", ("a1b\r\n" + "长" * 300 + "a.b\r\na.b").encode())
    ws.write("b.txt", b"a.b")
    ws.write("c.bin", b"a.b\xff")
    (ws.root / ".private").write_bytes(b"a.b")
    tools = tools_for(ws)
    assert "/skills/" not in tools["read_file"].description
    assert await tools["list_files"].ainvoke({"pattern": "?.txt"}) == ["a.txt", "b.txt"]
    hits = await tools["grep"].ainvoke({"query": "a.b"})
    assert [(v["name"], v["line"]) for v in hits] == [
        ("a.txt", 2),
        ("a.txt", 3),
        ("b.txt", 1),
    ]
    assert hits[0]["text"].endswith("a.b") and len(hits[0]["text"]) == 240
    assert (
        await tools["grep"].ainvoke({"pattern": "a*", "query": "a.b", "limit": 1})
        == hits[:1]
    )
    with pytest.raises(ValueError):
        await tools["grep"].ainvoke({"query": "a.b", "pattern": "../*"})


@pytest.mark.asyncio
async def test_edit_matches_read_view_and_rechecks_version(tmp_path):
    ws = Workspace(tmp_path / "files", tmp_path)
    original = b"aaa\r\nbefore\r\nafter\r\n"
    ws.write("note", original)
    edit = tools_for(ws)["edit_file"]
    args = {"name": "note", "old_string": "before\nafter", "new_string": "a\nb"}
    for old in ("", "absent", "aa"):
        with pytest.raises(ValueError):
            await edit.ainvoke(dict(args, old_string=old))
        assert ws.path("note").read_bytes() == original
    expected = hashlib.sha256(prepare_edit(ws, **args)).hexdigest()
    ws.write("note", original + b"additional")
    for bound in (None, expected):
        with bind_edit(bound), pytest.raises(ValueError):
            await edit.ainvoke(args)
        assert ws.path("note").read_bytes() == original + b"additional"
    assert await edit.ainvoke(args) == "note"
    assert ws.path("note").read_bytes() == b"aaa\r\na\r\nb\r\nadditional"


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_worker_edit_reconciles_only_its_output(tmp_path, changed):
    ws = Workspace(tmp_path / "files", tmp_path)
    ws.write("private", b"old")
    ws.write("report", b"old")
    published = []
    worker = TaskSpace(
        tmp_path / "worker",
        ws,
        ("report",),
        versions={"report": hashlib.sha256(b"old").hexdigest()},
        resuming=False,
        on_write=published.append,
    )
    tools = tools_for(worker)
    assert await tools["list_files"].ainvoke({}) == ["report"]
    assert await tools["grep"].ainvoke({"query": "old"}) == [
        {"name": "report", "line": 1, "text": "old"}
    ]
    edit = tools["edit_file"]
    call = {
        "name": edit.name,
        "args": {"name": "report", "old_string": "old", "new_string": "old plus"},
        "id": "change",
        "type": "tool_call",
    }
    message = AIMessage(
        content="", response_metadata={"relay_dispatch": "turn"}, tool_calls=[call]
    )
    request = SimpleNamespace(tool=edit, tool_call=call, state={"messages": [message]})

    async def interrupted(request):
        await edit.ainvoke(request.tool_call)
        raise asyncio.CancelledError

    store = Store(tmp_path)
    with closing(store.db):
        run = store.begin(store.thread("work")["id"], "edit")
        store.start(run["id"])
        params = {
            "run": run,
            "branch": "worker",
            "workspace": worker,
            "tools": [edit],
            "fingerprint": "v1",
        }
        first = Operations(store).middleware(**params)
        with pytest.raises(asyncio.CancelledError):
            await first.awrap_tool_call(request, interrupted)
        assert published == [("report",)]
        assert worker.names() == ["report"] and worker.read("report") == "old plus"
        assert ws.read("report") == worker.inputs.read("report") == "old"
        if changed:
            worker.write("report", b"later")
        resumed = Operations(store).middleware(**params)
        retry = AsyncMock()
        if changed:
            with pytest.raises(RunStop, match="operation_pending"):
                await resumed.awrap_tool_call(request, retry)
            assert worker.read("report") == "later"
        else:
            result = await resumed.awrap_tool_call(request, retry)
            assert result.content == "report" and result.status == "success"
            assert worker.read("report") == "old plus"
        retry.assert_not_awaited()
