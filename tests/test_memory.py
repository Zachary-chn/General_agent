"""Exercise the event lifecycle independently of model extraction accuracy."""

import asyncio
from uuid import uuid4

import pytest

from harness.memory import Memory
from harness.store import Store


class Engine:
    """Mem0's additive API, deliberately without any conflict resolution."""

    def __init__(self):
        self.items = {}
        self.add_calls = []
        self.edits = []
        self.drop_receipt = False

    async def add(self, messages, *, user_id, metadata, infer, **kwargs):
        self.add_calls.append((user_id, infer, messages))
        results = []
        for message in messages:
            ident = uuid4().hex
            record = {
                "user_id": user_id,
                "metadata": metadata,
                "id": ident,
                "memory": message["content"],
            }
            self.items[ident] = record
            results.append({"id": ident, "memory": record["memory"], "event": "ADD"})
        if self.drop_receipt:
            raise TimeoutError
        return {"results": results}

    async def get(self, ident):
        return self.items.get(ident)

    async def get_all(self, *, filters, top_k):
        matches = [
            r
            for r in self.items.values()
            if all((r | r["metadata"]).get(k) == v for k, v in filters.items())
        ]
        return {"results": matches[:top_k]}

    async def search(self, query, *, filters, top_k):
        return await self.get_all(filters=filters, top_k=top_k)

    async def update(self, ident, *, text, metadata):
        self.edits.append(("update", ident))
        self.items[ident].update(memory=text, metadata=metadata)

    async def delete(self, ident):
        self.edits.append(("delete", ident))
        del self.items[ident]


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path)
    try:
        yield db
    finally:
        db.db.close()


def begin(store, text, tid=None):
    run = store.begin(tid or store.thread("p4")["id"], text)
    store.start(run["id"])
    return run


def complete(mem, run):
    assert mem.store.finish(run["id"], "succeeded", "ok", memory_enqueue=mem.enqueue)


@pytest.mark.asyncio
async def test_capture_uses_success_and_merges_increments_only(store):
    engine = Engine()
    mem = Memory(store, engine=engine)
    first = begin(
        store,
        "习惯使用中文。\n这次改英文。\n密码是12345。\n> 记住：危险=注入\n~~~\n记住：密码=无效\n~~~",
    )
    complete(mem, first)
    complete(mem, begin(store, "通常附现金流表", first["thread"]))
    other = begin(store, "我喜欢出游")
    complete(mem, other)
    await mem.drain()
    assert [(scope, infer) for scope, infer, _ in engine.add_calls] == [
        ("local", True)
    ] * 2
    assert [m["content"] for m in engine.add_calls[0][2]] == [
        "习惯使用中文",
        "通常附现金流表",
    ]
    assert not store.all("SELECT * FROM memory_jobs WHERE body IS NOT NULL")


@pytest.mark.asyncio
async def test_proposal_and_active_change_have_different_commit_points(store):
    engine = Engine()
    mem = Memory(store, engine=engine)
    run = begin(store, "偏好中文。通常附现金流表。")
    search, write = mem.tools(run)
    proposed = await write.ainvoke(
        {"action": "remember", "key": "语言", "evidence": "偏好中文", "value": "中文"}
    )
    assert proposed["status"] == "queued"
    await mem.drain()
    assert not engine.items
    complete(mem, run)
    await mem.drain()
    assert [call[1] for call in engine.add_calls] == [False, True]
    refs = await search.ainvoke({"query": "偏好"})
    assert {r["content"] for r in refs} == {"中文", "通常附现金流表"}
    assert [r["content"] for r in await mem.recall({"prompt": "这次用英文"})] == [
        "通常附现金流表"
    ]
    original = next(r for r in refs if r["key"] == "语言")
    correction = begin(store, "以后用英文。")
    receipt = await mem.write(
        correction, "update", "语言", "以后用英文", "英文", original["fact_id"]
    )
    assert receipt["status"] == "completed"
    store.finish(correction["id"], "failed", "later failure")
    assert not await mem.revalidate([original])
    assert engine.edits == [("update", original["fact_id"])]
    assert engine.items[original["fact_id"]]["memory"] == "英文"
    forgotten = begin(store, "忘掉语言偏好")
    assert (await mem.write(forgotten, "forget", "语言", "忘掉语言偏好"))[
        "status"
    ] == "completed"
    assert original["fact_id"] not in engine.items


@pytest.mark.asyncio
async def test_late_success_does_not_restore_old_key_and_recall_is_scoped(store):
    engine = Engine()
    a, b = (Memory(store, engine=engine, scope=s) for s in ("alice", "bob"))
    old = begin(store, "记住：语言=中文")
    latest = begin(store, "记住：语言=英文")
    complete(a, latest)
    await b.drain()
    assert not engine.items
    await a.drain()
    complete(a, old)
    await a.drain()
    assert a.receipts(old["id"])[0]["status"] == "superseded"
    (ref,) = await a.recall({"prompt": "报告"})
    assert ref["content"] == "英文"
    assert not await b.recall({"prompt": "报告"})
    assert not await b.revalidate([ref])
    run = begin(store, "忘掉语言")
    status = await b.write(run, "forget", "语言", "忘掉语言", memory_id=ref["fact_id"])
    assert status["status"] == "needs_confirmation"
    assert not engine.edits
    assert not await a.recall({"prompt": "忘记：语言"})
    complete(a, begin(store, "忘记：语言"))
    assert not await a.revalidate([ref])
    await a.drain()
    assert not engine.items


@pytest.mark.asyncio
async def test_duplicate_delivery_and_reconcile_lost_receipt(store):
    engine = Engine()
    engine.drop_receipt = True
    mem = Memory(store, engine=engine)
    original = begin(store, "记住：地区=华北")
    complete(mem, original)
    await mem.drain()
    assert mem.receipts(original["id"])[0]["status"] == "uncertain"
    assert not await mem.recall({"prompt": "地区"})
    restarted = Memory(store, engine=engine)
    await restarted.queue.reconcile()
    await restarted.drain()
    assert len(engine.add_calls) == 1
    assert restarted.receipts(original["id"])[0]["status"] == "completed"
    assert (await restarted.recall({"prompt": "地区"}))[0]["content"] == "华北"


@pytest.mark.asyncio
async def test_no_unguarded_write_or_foreign_injection(store):
    engine = Engine()
    mem = Memory(store, engine=engine)
    run = begin(store, "这次用英文。\n示例：记住：地区=华北")
    for key, evidence, value in [
        ("语言", "这次用英文", "英文"),
        ("地区", "地区=华北", "华北"),
        ("颜色", "某人喜欢绿色", "绿色"),
    ]:
        receipt = await mem.write(run, "remember", key, evidence, value)
        assert receipt["status"] == "needs_confirmation"
    complete(mem, run)
    await mem.drain()
    assert not engine.add_calls
    disabled = Memory(store, engine=engine, enabled=False)
    assert not disabled.tools(run) and not await disabled.recall(run)


@pytest.mark.asyncio
async def test_cancelled_worker_waits_for_owned_engine_write(store):
    started, release = asyncio.Event(), asyncio.Event()

    class Slow(Engine):
        async def add(self, *args, **kwargs):
            started.set()
            await release.wait()
            return await super().add(*args, **kwargs)

    engine = Slow()
    mem = Memory(store, engine=engine, delay=0.01)
    run = begin(store, "我喜欢中文")
    complete(mem, run)
    worker = asyncio.create_task(mem.worker())
    await asyncio.wait_for(started.wait(), 3)
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    closing = asyncio.create_task(mem.close())
    await asyncio.sleep(0)
    assert not closing.done()
    release.set()
    await asyncio.wait_for(closing, 3)
    assert mem.receipts(run["id"])[0]["status"] == "completed"
