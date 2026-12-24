import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from harness.api import app
from harness.models import Offline
from harness.scheduler import Capacity, QueueExpired, QueueFull
from harness.service import open_service
from harness.store import Conflict, Store
from harness.subagents.specs import Limits


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA", str(tmp_path))
    monkeypatch.setenv("MODEL", "offline")
    monkeypatch.delenv("SANDBOX", raising=False)


async def send(s, tid, text):
    run = await s.wait(s.submit(tid, text)["id"])
    assert run["status"] == "succeeded", run
    return run


@pytest.mark.asyncio
async def test_workers_and_skills(tmp_path):
    async with open_service(tmp_path) as s:
        tid = s.store.thread("first")["id"]
        await send(s, tid, "/write a.txt 自测")
        run = await send(s, tid, "/parallel /read a.txt | /list")
        assert "自测" in run["result"] and "a.txt" in run["result"], run
        trace = s.store.events(run["id"])
        assert (
            len(
                {
                    e["payload"]["child"]
                    for e in trace
                    if e["kind"] == "child" and e["payload"]["status"] == "succeeded"
                }
            )
            == 2
        )
        assert (
            "table-check"
            in (await send(s, tid, "/read /skills/table-check/SKILL.md"))["result"]
        )
        assert not s.workspace(s.store.thread("second")["id"]).names()


@pytest.mark.asyncio
async def test_memory(tmp_path):
    async with open_service(tmp_path) as s:
        tid = s.store.thread("first")["id"]
        await send(s, tid, "记住：语言=中文\n记住：密码=12345")
        await send(s, tid, "记住：语言=法文")
        await asyncio.sleep(0.5)
        assert s.memory.search("语言 密码") == {"语言": "法文"}
    async with open_service(tmp_path) as s:
        other = s.store.thread("second")["id"]
        assert (await send(s, other, "/recall 语言"))["result"] == "法文"
        await send(s, other, "忘记：语言")
        s.memory.flush()
        assert not s.memory.search("语言")


@pytest.mark.asyncio
async def test_checkpoint_retry(tmp_path):
    class Failing(Offline):
        def _generate(self, messages, *args, **kwargs):
            if messages[-1].type == "tool":
                raise RuntimeError("simulated failure after write")
            return super()._generate(messages, *args, **kwargs)

    async with open_service(tmp_path, Failing()) as s:
        tid = s.store.thread("x")["id"]
        rid = s.submit(tid, "/write data.txt first")["id"]
        assert (await s.wait(rid))["status"] == "failed"
        assert s.workspace(tid).read("data.txt") == "first"
        s.workspace(tid).write("data.txt", b"new")
    async with open_service(tmp_path) as s:
        s.submit(tid, resume=rid)
        run = await s.wait(rid)
        assert run["status"] == "succeeded"
        assert s.workspace(tid).read("data.txt") == "new"
        assert any(e["kind"] == "resume" for e in s.store.events(rid))
        with pytest.raises(Conflict):
            s.submit(tid, resume=rid)


@pytest.mark.asyncio
async def test_cancel_race(tmp_path):
    async with open_service(tmp_path) as s:
        tid = s.store.thread("first")["id"]
        rid = s.submit(tid, "/list")["id"]
        with pytest.raises(Conflict):
            s.submit(tid, "/list")
        assert (await s.cancel(rid))["status"] == "cancelled"
        s.submit(tid, resume=rid)
        assert (await s.wait(rid))["status"] == "succeeded"


@pytest.mark.asyncio
async def test_capacity():
    sched = Capacity(Limits(parallel=1, waiting=1, queue_seconds=0.02))
    started = asyncio.Event()

    async def slow():
        async with sched.slot():
            started.set()
            await asyncio.Event().wait()

    one = asyncio.create_task(slow())
    await started.wait()
    two = asyncio.create_task(slow())
    await asyncio.sleep(0)
    with pytest.raises(QueueFull):
        await slow()
    with pytest.raises(QueueExpired):
        await two
    one.cancel()
    await asyncio.gather(one, return_exceptions=True)
    assert sched.count == 0 and not sched.slots.locked()


def test_http_sse_and_files():
    with TestClient(app) as c:
        tid = c.post("/threads", json={"title": "hi"}).json()["id"]
        path = f"/threads/{tid}"
        for name in ["../bad", "NUL", "a:b"]:
            assert (
                c.post(path + "/files", files={"file": (name, b"1")}).status_code == 400
            )
        assert c.post(path + "/files", files={"file": ("note", b"content")}).is_success
        run = c.post(path + "/runs", json={"prompt": "/read note"}).json()
        url = "/runs/" + run["id"] + "/events"
        events = [
            json.loads(line[6:])
            for line in c.get(url).text.splitlines()
            if line.startswith('data: {"seq"')
        ]
        assert events[-1]["payload"]["result"] == "content"
        chunk = c.get(url, headers={"Last-Event-ID": str(events[-2]["seq"])}).text
        assert chunk.count("id: ") == 1
        assert c.get(path + "/files/note").content == b"content"


@pytest.mark.asyncio
async def test_restart_and_paged_copy(tmp_path):
    db = Store(tmp_path)
    tid = db.thread("restart")["id"]
    rid = db.begin(tid, "/copy in.txt out.txt")["id"]
    db.start(rid)
    db.db.close()
    async with open_service(tmp_path) as s:
        assert s.store.get("runs", rid)["status"] == "interrupted"
        source = "α" * 4050 + "end"
        s.workspace(tid).write("in.txt", source.encode())
        s.submit(tid, resume=rid)
        assert (await s.wait(rid))["status"] == "succeeded"
        assert s.workspace(tid).read("out.txt", 4000) == "α" * 50 + "end"
