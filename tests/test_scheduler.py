import asyncio

import pytest

from harness.scheduler import Capacity, Outcome, Scheduler
from harness.store import Conflict, Store
from harness.subagents.ledger import Dispatch, Ledger
from harness.subagents.specs import Limits


@pytest.fixture
def root(tmp_path):
    store = Store(tmp_path)
    tid = store.thread("s")["id"]
    run = store.begin(tid, "s")["id"]
    store.start(run)
    try:
        yield Ledger(store), run
    finally:
        store.db.close()


def claim(root, call="a", msg="one", ordinal=0, attempt=1, version="v1"):
    ledger, run = root
    return ledger.register(
        Dispatch(run, attempt, msg, call, ordinal),
        {"role": "general", "instruction": call},
        version,
        per_message=2,
        per_run=3,
    )


def test_identity_terminal_state_and_limits(root):
    ledger, run = root
    a, owned = claim(root)
    assert owned and claim(root) == (a, False)
    ledger.transition(a, "running")
    ledger.usage(a, {"total_tokens": 12})
    ledger.transition(a, "succeeded", result="ok")
    with pytest.raises(Conflict):
        ledger.transition(a, "running")
    assert claim(root)[0]["result"] == "ok"
    assert claim(root, "b", ordinal=1)[1]
    assert claim(root, "c", ordinal=2)[0]["reason"] == "message_limit"
    other, _ = claim(root, msg="two")
    assert other["id"] != a["id"]
    assert claim(root, "b", msg="two", ordinal=1)[0]["reason"] == "run_limit"
    assert ledger.totals(run)["tokens"] == 12


def test_stale_attempt_cannot_commit(root):
    ledger, run = root
    old, _ = claim(root)
    ledger.transition(old, "running")
    ledger.transition(old, "interrupted")
    ledger.store.finish(run, "interrupted", "")
    tid = ledger.store.get("runs", run)["thread"]
    ledger.store.begin(tid, "", run)
    ledger.store.start(run)
    new, owned = claim(root, attempt=2)
    assert owned and new["id"] == old["id"]
    ledger.transition(new, "running")
    with pytest.raises(Conflict):
        ledger.transition(old, "succeeded")
    ledger.transition(new, "interrupted")
    assert claim(root, attempt=2, version="v2")[0]["status"] == "blocked"


@pytest.mark.asyncio
async def test_cancel_at_permit_transfer():
    cap = Capacity(Limits(parallel=1, waiting=1))
    queued = asyncio.Event()

    async def wait():
        queued.set()
        async with cap.slot():
            pytest.fail("cancelled waiter entered")

    async with cap.slot():
        task = asyncio.create_task(wait())
        await queued.wait()
        assert cap.count == 2
    # Release just woke the queue head, before the awakened task runs.
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cap.running == cap.count == 0
    async with asyncio.timeout(1), cap.slot():
        assert cap.running == 1


@pytest.mark.asyncio
async def test_cancel_waits_for_cleanup_and_is_idempotent(root):
    ledger, run = root
    scheduler = Scheduler(ledger, Limits(parallel=1))
    entered, cleaning, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def worker():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await finish.wait()

    row, owned = claim(root)
    future = asyncio.create_task(scheduler.run(row, owned, worker, 5))
    async with asyncio.timeout(3):
        await entered.wait()
        waiter = asyncio.create_task(scheduler.cancel(run, row["id"]))
        await cleaning.wait()
        again = asyncio.create_task(scheduler.cancel(run, row["id"]))
        await asyncio.sleep(0)
        assert not waiter.done() and scheduler.capacity.running == 1
        assert ledger.get(row["id"])["status"] == "cancelling"
        finish.set()
        results = await asyncio.gather(future, waiter, again)
        assert {r["status"] for r in results} == {"cancelled"}
        assert not scheduler.active and scheduler.count == 0
        assert (
            sum(e["payload"]["status"] == "cancelled" for e in ledger.store.events(run))
            == 1
        )


@pytest.mark.asyncio
async def test_saturation_duplicate_and_timeout_types(root):
    ledger, run = root
    scheduler = Scheduler(ledger, Limits(parallel=1, waiting=1, queue_seconds=0.05))
    entered = asyncio.Event()

    async def worker():
        entered.set()
        await asyncio.Event().wait()

    first = asyncio.create_task(scheduler.run(*claim(root), worker, 5))
    async with asyncio.timeout(3):
        await entered.wait()
        duplicate = asyncio.create_task(scheduler.run(*claim(root), worker, 5))
        queued = asyncio.create_task(
            scheduler.run(*claim(root, "b", ordinal=1), worker, 2)
        )
        while scheduler.count != 2:
            await asyncio.sleep(0)
        overflow = await scheduler.run(*claim(root, msg="two"), worker, 1)
        assert overflow["reason"] == "queue_full"
        assert (await queued)["reason"] == "queue_timeout"
        await scheduler.drain(run)
        assert (await first) == (await duplicate)
        assert (await scheduler.run(*claim(root, msg="three"), worker, 0.02))[
            "reason"
        ] == "execution_timeout"
        assert scheduler.count == 0


@pytest.mark.asyncio
async def test_inner_timeout_does_not_consume_outer_deadline(root):
    async def worker():
        raise TimeoutError("provider")

    scheduler = Scheduler(root[0], Limits())
    result = await scheduler.run(*claim(root), worker, 5)
    assert (result["status"], result["reason"]) == ("failed", "upstream_timeout")


@pytest.mark.asyncio
async def test_durable_outcome_reused_after_restart(tmp_path):
    store = Store(tmp_path)
    tid = store.thread("replay")["id"]
    rid = store.begin(tid, "test")["id"]
    store.start(rid)
    ledger = Ledger(store)
    a, _ = claim((ledger, rid))
    b, _ = claim((ledger, rid), "b", ordinal=1)
    for row in [a, b]:
        ledger.transition(row, "running")
    ledger.transition(a, "succeeded", result="committed")
    store.db.close()

    store = Store(tmp_path)
    try:
        ledger = Ledger(store)
        assert ledger.get(b["id"])["status"] == "interrupted"
        store.begin(tid, "", rid)
        store.start(rid)
        scheduler = Scheduler(ledger, Limits())
        calls = []

        async def work():
            calls.append(1)
            return Outcome("succeeded", "new")

        first = await scheduler.run(*claim((ledger, rid), attempt=2), work, 1)
        second = await scheduler.run(
            *claim((ledger, rid), "b", ordinal=1, attempt=2), work, 1
        )
        assert [first["result"], second["result"]] == ["committed", "new"]
        assert len(calls) == 1 and second["id"] == b["id"]
    finally:
        store.db.close()
