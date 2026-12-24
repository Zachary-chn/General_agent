"""One local capacity pool for parent-owned and service-owned work."""

import asyncio
import contextvars
import logging
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass

from .store import Conflict
from .subagents.acceptance import Acceptance
from .subagents.ledger import Ledger
from .subagents.specs import Limits

log = logging.getLogger(__name__)


class QueueFull(Exception):
    pass


class QueueExpired(Exception):
    pass


class Capacity:
    def __init__(self, limits: Limits):
        self.limits = limits
        self.slots = asyncio.BoundedSemaphore(limits.parallel)
        self.count = 0
        self.running = 0

    @asynccontextmanager
    async def slot(self):
        # BoundedSemaphore refunds transferred permits on waiter cancellation.
        if self.count >= self.limits.parallel + self.limits.waiting:
            raise QueueFull
        self.count += 1
        try:
            try:
                async with asyncio.timeout(self.limits.queue_seconds):
                    await self.slots.acquire()
            except TimeoutError as exc:
                raise QueueExpired from exc
            self.running += 1
            try:
                yield
            finally:
                self.running -= 1
                self.slots.release()
        finally:
            self.count -= 1


@dataclass(frozen=True)
class Outcome:
    status: str
    result: str = ""
    reason: str | None = None
    artifacts: tuple[str, ...] = ()
    acceptance: Acceptance | None = None


@dataclass
class Handle:
    row: dict
    worker: asyncio.Task
    done: asyncio.Future


class Scheduler:
    def __init__(self, ledger: Ledger, limits: Limits):
        self.ledger = ledger
        self.limits = limits
        self.capacity = Capacity(limits)
        self.active: dict[str, Handle] = {}
        self.closing = False

    @property
    def count(self):
        return self.capacity.count

    def schedule(self, run: str) -> dict:
        """Run-local dispatches and a point-in-time view of shared capacity."""
        batches = self.ledger.batches(run)
        counts = Counter(t["status"] for batch in batches for t in batch["tasks"])
        used = counts.total() - counts["rejected"]
        remaining = max(0, self.limits.per_run - used)
        return {
            "run": run,
            "batches": batches,
            "counts": dict(counts),
            "used": used,
            "remaining": remaining,
            "next_batch_limit": min(remaining, self.limits.per_message),
            "capacity": {
                "parallel": self.limits.parallel,
                "running": self.capacity.running,
                "waiting": self.capacity.count - self.capacity.running,
                "waiting_limit": self.limits.waiting,
            },
        }

    async def _execute(self, row, work, timeout):
        try:
            async with self.capacity.slot():
                self.ledger.transition(row, "running")
                deadline = asyncio.timeout(timeout)
                try:
                    async with deadline:
                        outcome = await work()
                except TimeoutError:
                    if not deadline.expired():
                        return Outcome("failed", reason="upstream_timeout")
                    return Outcome("timeout", reason="execution_timeout")
                except Exception as exc:
                    # A worker's finally block can replace CancelledError, so
                    # asyncio.timeout may never emit its usual TimeoutError.
                    if not deadline.expired():
                        raise
                    log.warning(
                        "Worker %s raised %s after its execution deadline",
                        row["id"],
                        type(exc).__name__,
                    )
                    return Outcome("timeout", reason="execution_timeout")
                if deadline.expired():
                    return Outcome("timeout", reason="execution_timeout")
                return outcome
        except QueueFull:
            return Outcome("rejected", reason="queue_full")
        except QueueExpired:
            return Outcome("timeout", reason="queue_timeout")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("Worker %s failed", row["id"], exc_info=True)
            return Outcome("failed", reason=type(exc).__name__)

    def _settle(self, handle: Handle):
        # Callback covers cancellation before the coroutine even starts.
        ident = handle.row["id"]
        try:
            row = self.ledger.get(ident)
            if not handle.worker.cancelled():
                outcome = handle.worker.result()
            else:
                outcome = Outcome("cancelled", reason="worker_cancelled")
            if row["status"] == "cancelling":
                outcome = Outcome(
                    "interrupted" if row["reason"] == "shutdown" else "cancelled",
                    reason=row["reason"],
                )
            elif outcome.status == "cancelled":
                self.ledger.transition(handle.row, "cancelling", outcome.reason)
            final = self.ledger.transition(
                handle.row,
                outcome.status,
                outcome.reason,
                result=outcome.result,
                artifacts=outcome.artifacts,
                acceptance=outcome.acceptance,
            )
            handle.done.set_result(final)
        except Exception as exc:
            log.exception("Failed to commit child %s", ident)
            handle.done.set_exception(exc)
        finally:
            self.active.pop(ident, None)

    def _stop(self, handle, reason):
        if handle.worker.done() or handle.worker.cancelling():
            return
        self.ledger.transition(handle.row, "cancelling", reason)
        handle.worker.cancel()

    async def cancel(self, run, ident):
        row = self.ledger.get(ident)
        if row["run"] != run:
            raise KeyError(ident)
        handle = self.active.get(ident)
        if handle is None:
            if row["status"] == "interrupted":
                return self.ledger.transition(row, "cancelled", "user_cancel")
            return row
        self._stop(handle, "user_cancel")
        return await asyncio.shield(handle.done)

    async def wait_child(self, run, ident, timeout=None):
        """Wait for one child. Timeouts and cancelled waiters leave work intact."""
        row = self.ledger.get(ident)
        if row["run"] != run:
            raise KeyError(ident)
        handle = self.active.get(ident)
        if handle is None:
            return row
        done, _ = await asyncio.wait({handle.done}, timeout=timeout)
        return handle.done.result() if done else self.ledger.get(ident)

    async def drain(self, run=None):
        # A normal run only owns foreground workers. Shutdown owns them all.
        handles = [
            h
            for h in self.active.values()
            if run is None or (h.row["run"] == run and not h.row["background"])
        ]
        for h in handles:
            self._stop(h, "shutdown" if self.closing else "parent_cancel")
        if handles:
            await asyncio.gather(*(asyncio.shield(h.done) for h in handles))

    async def run(self, row, owner, work, timeout):
        ident = row["id"]
        if owner:
            if self.closing:
                return self.ledger.transition(row, "interrupted", "shutdown")
            # No implicit graph context or checkpoint namespace inheritance.
            loop = asyncio.get_running_loop()
            worker = loop.create_task(
                self._execute(row, work, timeout),
                name=ident,
                context=contextvars.Context(),
            )
            handle = Handle(row, worker, loop.create_future())
            self.active[ident] = handle
            worker.add_done_callback(lambda _: self._settle(handle))
            if row["background"]:
                # No mandatory waiter consumes the commit exception. _settle logs it.
                handle.done.add_done_callback(
                    lambda f: f.exception() if not f.cancelled() else None
                )
        else:
            handle = self.active.get(ident)
            if not handle:
                if row["status"] in {"queued", "running", "cancelling"}:
                    raise Conflict("Missing owner for active delegation")
                return row
        if row["background"]:
            return self.ledger.get(ident)
        try:
            return await asyncio.shield(handle.done)
        except asyncio.CancelledError:
            if owner:
                self._stop(handle, "shutdown" if self.closing else "parent_cancel")
                while not handle.done.done():
                    try:
                        await asyncio.shield(handle.done)
                    except asyncio.CancelledError:
                        continue
            raise
