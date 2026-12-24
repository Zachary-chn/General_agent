"""One event-loop owner for all lease state. Blocking provider calls run off-loop."""

import asyncio
import hashlib
import logging
import sqlite3
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol
from uuid import uuid4

import portalocker

from .files import MAX_FILE, safe
from .sandbox_docker import (
    MAX_FILES,
    MAX_TOTAL,
    CreationUnknown,
    DockerProvider,
    Interpreter,
    JobResult,
    OutcomeUnknown,
    SandboxError,
    check_interpreter,
)

__all__ = [
    "MAX_FILES",
    "MAX_TOTAL",
    "CreationUnknown",
    "DockerProvider",
    "Interpreter",
    "JobResult",
    "OutcomeUnknown",
    "Pool",
    "Provider",
    "SandboxError",
]

log = logging.getLogger(__name__)


class Provider(Protocol):
    def open(self): ...
    def close(self): ...
    def create_lease(self, labels): ...
    def start(self, box): ...
    def inventory(self): ...
    def healthy(self, box): ...
    def execute(
        self,
        box,
        files,
        script,
        args,
        *,
        outputs=(),
        interpreter: Interpreter = "python",
    ): ...
    def destroy(self, box): ...


def _id(box):
    return str(getattr(box, "id", box))


@dataclass
class _Lease:
    generation: int
    lease_id: str
    owner: str
    box_id: str = ""
    box: object = None
    state: str = "creating"
    idle_since: float = 0

    def labels(self, pool):
        return {
            "relay.pool": pool,
            "relay.owner": self.owner,
            "relay.lease": self.lease_id,
            "relay.generation": str(self.generation),
        }


def _check_files(files, outputs=()):
    if len(files) > MAX_FILES or len(outputs) > MAX_FILES:
        raise ValueError("沙盒文件数过多")
    names = set()
    for name in (*files, *outputs):
        if not isinstance(name, str) or len(safe(name).encode()) > 255:
            raise ValueError("文件名无效")
        if name.casefold() in names:
            raise ValueError("沙盒文件重名")
        names.add(name.casefold())
    if any(not isinstance(b, bytes) or len(b) > MAX_FILE for b in files.values()):
        raise ValueError("沙盒单文件无效或超过限额")
    if sum(map(len, files.values())) > MAX_TOTAL:
        raise ValueError("沙盒文件总量超过限额")


async def _drain(task):
    """Finish ownership transfer even if a second cancellation arrives."""
    waiter = asyncio.gather(task, return_exceptions=True)
    while not waiter.done():
        try:
            await asyncio.shield(waiter)
        except asyncio.CancelledError:
            continue


class Pool:
    def __init__(
        self,
        provider: Provider,
        size=2,
        timeout=16,
        *,
        db=None,
        queue_timeout=20,
        idle_ttl=600,
        interval=5,
    ):
        if size < 1 or min(timeout, queue_timeout, idle_ttl, interval) <= 0:
            raise ValueError("沙盒容量与超时必须为正")
        self.provider = provider
        self.size, self.timeout = size, timeout
        self.queue_timeout, self.idle_ttl, self.interval = (
            queue_timeout,
            idle_ttl,
            interval,
        )
        self.owner = uuid4().hex
        self.instance = getattr(provider, "instance", self.owner)
        self._db_path = db or ":memory:"
        self._db = self._lock = None
        self._slots: dict[int, _Lease] = {}
        self._unknown = 0
        self._wake = asyncio.Event()
        self.stop = asyncio.Event()
        self.running = {}
        self._opening = self._shutdown = None
        self._started = self._ready = self.closing = False
        # A saturated SDK executor must never prevent terminating a running box.
        self._reaper = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="sandbox-stop"
        )

    @property
    def image(self):
        return getattr(self.provider, "image", type(self.provider).__name__)

    @property
    def capabilities(self):
        return frozenset(getattr(self.provider, "capabilities", ("python",)))

    @property
    def occupied(self):
        return len(self._slots) + self._unknown

    def _reserve(self):
        if self.occupied >= self.size or self.closing:
            raise SandboxError("沙盒无可用容量")
        lease_id = uuid4().hex
        with self._db:
            cursor = self._db.execute(
                """INSERT INTO sandbox_leases(pool,owner,lease_id,state,updated)
                   VALUES(?,?,?,'creating',?)""",
                (self.instance, self.owner, lease_id, time.time()),
            )
        lease = _Lease(cursor.lastrowid, lease_id, self.owner)
        self._slots[lease.generation] = lease
        return lease

    def _state(self, lease, state, operation_id=None):
        with self._db:
            cursor = self._db.execute(
                """UPDATE sandbox_leases SET state=?,box_id=?,updated=?,
                      operation_id=coalesce(?,operation_id)
                    WHERE generation=? AND lease_id=? AND owner=? AND pool=?
                      AND (box_id='' OR box_id=?)""",
                (
                    state,
                    lease.box_id,
                    time.time(),
                    operation_id,
                    lease.generation,
                    lease.lease_id,
                    lease.owner,
                    self.instance,
                    lease.box_id,
                ),
            )
            if not cursor.rowcount:
                raise SandboxError("租约身份不匹配")
        lease.state = state

    async def _recover(self):
        if not hasattr(self.provider, "inventory"):
            return
        boxes = await asyncio.to_thread(self.provider.inventory)
        indexed = {_id(box): box for box in boxes}
        rows = self._db.execute(
            """SELECT generation,lease_id,owner,box_id FROM sandbox_leases
               WHERE pool=? AND state!='released'""",
            (self.instance,),
        ).fetchall()
        for row in rows:
            lease = _Lease(*row)
            box = indexed.get(lease.box_id)
            if box is None:
                self._state(lease, "released")
                continue
            labels = lease.labels(self.instance)
            if not all(box.labels.get(k) == v for k, v in labels.items()):
                self._state(lease, "unknown")
                continue
            lease.box = indexed.pop(lease.box_id)
            self._slots[lease.generation] = lease
            await self._retire(lease)
        self._unknown = len(indexed)
        if indexed:
            log.warning("保留归属不明的沙盒实例 %s", sorted(indexed))

    async def _open(self):
        digest = hashlib.sha256(self.instance.encode()).hexdigest()
        path = Path(tempfile.gettempdir()) / f"relay-pool-{digest}.lock"
        lock = portalocker.Lock(path, timeout=0)
        try:
            lock.acquire()
        except portalocker.exceptions.LockException:
            raise SandboxError("沙盒池已被占用") from None
        self._lock = lock
        self._db = sqlite3.connect(self._db_path, timeout=3)
        self._db.execute("""
            CREATE TABLE IF NOT EXISTS sandbox_leases(
                generation INTEGER PRIMARY KEY AUTOINCREMENT, pool TEXT NOT NULL,
                owner TEXT NOT NULL, lease_id TEXT UNIQUE NOT NULL, box_id TEXT DEFAULT '',
                operation_id TEXT, state TEXT NOT NULL, updated REAL NOT NULL)
        """)
        self._started = True
        await asyncio.to_thread(self.provider.open)
        await self._recover()
        if self.occupied >= self.size:
            raise SandboxError("沙盒容量被待核对实例占用")
        while self.occupied < self.size and not self.closing:
            await self._warm()
        self._ready = not self.closing

    async def open(self):
        if self._opening or self.closing:
            raise SandboxError("沙盒已启动或关闭")
        self._opening = asyncio.create_task(self._open())
        try:
            await asyncio.shield(self._opening)
        except BaseException as exc:
            await self.close()
            if isinstance(exc, Exception) and not isinstance(exc, SandboxError):
                raise SandboxError(
                    "沙盒不可用，请检查本地镜像、Docker 及运行库"
                ) from None
            raise

    async def _create(self, lease, cancelled=None):
        if hasattr(self.provider, "create_lease"):
            try:
                lease.box = await asyncio.to_thread(
                    self.provider.create_lease, lease.labels(self.instance)
                )
            except CreationUnknown:
                # No exact ID to destroy. Keep the reservation until restart
                # and inventory reconciliation, even if a caller retries.
                self._state(lease, "unknown")
                log.warning("沙盒创建结果待核对 lease=%s", lease.lease_id)
                raise
        else:  # Legacy in-memory providers without labels.
            lease.box = await asyncio.to_thread(self.provider.create)
        lease.box_id = _id(lease.box)
        self._state(lease, "starting")
        if self.closing or (cancelled and cancelled.is_set()):
            return
        if hasattr(self.provider, "start"):
            await asyncio.to_thread(self.provider.start, lease.box)

    async def _warm(self):
        lease = self._reserve()
        try:
            await self._create(lease)
            lease.idle_since = time.monotonic()
            self._state(lease, "idle")
            self._wake.set()
        except BaseException:
            await self._retire(lease)
            raise

    async def _retire(self, lease, job=None):
        if (
            self._slots.get(lease.generation) is not lease
            or lease.state in ("destroying", "unknown")
            or (lease.box is not None and _id(lease.box) != lease.box_id)
        ):
            return False
        try:
            self._state(lease, "destroying")
        except sqlite3.Error:
            # A journal outage must not leave an untrusted job running.
            lease.state = "destroying"
            log.warning("沙盒清理进度写入失败 lease=%s", lease.lease_id)
        released = False
        try:
            if lease.box is not None:
                loop = asyncio.get_running_loop()
                confirmed = await loop.run_in_executor(
                    self._reaper, self.provider.destroy, lease.box
                )
                if confirmed is False:
                    raise SandboxError("销毁结果待核对")
            released = True
        except Exception:  # noqa: BLE001 - no provider failure can prove release
            log.warning("沙盒销毁待核对 lease=%s", lease.lease_id)
        finally:
            if job is not None:
                await _drain(job)
            try:
                self._state(lease, "released" if released else "quarantined")
            except sqlite3.Error:
                lease.state = "quarantined"
                released = False
                log.warning("沙盒回收结果写入失败 lease=%s", lease.lease_id)
            if released:
                del self._slots[lease.generation]
                self._wake.set()
        return released

    async def _take(self, cancelled, operation_id):
        # No await between inspecting capacity and claiming it.
        async with asyncio.timeout(self.queue_timeout):
            while not self.closing and not cancelled.is_set():
                for lease in self._slots.values():
                    if lease.state == "idle":
                        self._state(lease, "checking", operation_id)
                        return lease
                if self.occupied < self.size:
                    lease = self._reserve()
                    self._state(lease, "creating", operation_id)
                    return lease
                self._wake.clear()
                await self._wake.wait()
        raise asyncio.CancelledError

    async def _run(
        self, cancelled, operation_id, files, script, args, outputs, interpreter
    ):
        for attempt in range(2):
            lease = await self._take(cancelled, operation_id)
            job = watcher = None
            try:
                if lease.box is None:
                    await self._create(lease, cancelled)
                if cancelled.is_set():
                    raise asyncio.CancelledError
                try:
                    healthy = await asyncio.to_thread(self.provider.healthy, lease.box)
                except Exception:  # noqa: BLE001 - fail closed for every provider
                    healthy = False
                if cancelled.is_set():
                    raise asyncio.CancelledError
                if not healthy:
                    if attempt:
                        raise SandboxError("沙盒探活失败")
                    continue
                self._state(lease, "running")
                kwargs = {"outputs": outputs} if outputs else {}
                # Python-only providers predate the interpreter keyword.
                if interpreter != "python":
                    kwargs["interpreter"] = interpreter
                job = asyncio.create_task(
                    asyncio.to_thread(
                        self.provider.execute, lease.box, files, script, args, **kwargs
                    )
                )
                watcher = asyncio.create_task(cancelled.wait())
                await asyncio.wait(
                    (job, watcher),
                    timeout=self.timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if cancelled.is_set():
                    raise asyncio.CancelledError
                if not job.done():
                    raise TimeoutError("沙盒作业超时")
                result = job.result()
            finally:
                if watcher:
                    watcher.cancel()
                released = await self._retire(lease, job)
            if cancelled.is_set():
                raise asyncio.CancelledError
            if isinstance(result, JobResult):
                if type(result.exit_code) is not int:
                    raise OutcomeUnknown("未确认沙盒命令退出状态")
                if result.error or result.exit_code:
                    result = replace(result, outputs={})
                elif set(result.outputs) != set(outputs):
                    result = replace(result, outputs={}, error="导出清单不匹配")
                _check_files(result.outputs)
                return replace(result, released=released, lease_id=lease.lease_id)
            if interpreter == "sh":
                raise OutcomeUnknown("缺少 Shell 执行回执")
            if outputs:
                raise SandboxError("执行环境不支持导出")
            return result  # Compatibility with the original test provider.

    async def _track(self, fn, *args):
        cancelled = asyncio.Event()
        task = asyncio.create_task(fn(cancelled, *args))
        self.running[task] = cancelled
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled.set()
            self._wake.set()
            await _drain(task)
            raise
        finally:
            self.running.pop(task, None)

    async def run(
        self,
        files,
        script,
        args,
        *,
        outputs=(),
        operation_id="",
        requirements=(),
        interpreter: Interpreter = "python",
    ):
        if not self._ready or self.closing:
            raise SandboxError("沙盒不可用")
        if not isinstance(script, bytes) or len(script) > MAX_FILE:
            raise ValueError("脚本无效或超过限额")
        if not isinstance(args, (list, tuple)) or not isinstance(
            outputs, (list, tuple)
        ):
            raise TypeError("参数和输出必须是列表")
        if (
            len(args) > 128
            or any(not isinstance(x, str) or "\0" in x for x in args)
            or sum(len(x.encode()) for x in args) > 65_536
        ):
            raise ValueError("沙盒参数无效或过长")
        files, args, outputs = dict(files), list(args), tuple(outputs)
        _check_files(files, outputs)
        check_interpreter(interpreter, script, args, self.capabilities)
        missing = set(requirements) - self.capabilities
        if missing:
            raise SandboxError("镜像缺少依赖 " + ", ".join(sorted(missing)))
        try:
            return await self._track(
                self._run, operation_id, files, script, args, outputs, interpreter
            )
        except (SandboxError, TimeoutError):
            raise
        except Exception:  # noqa: BLE001 - keep provider details off the tool channel
            raise SandboxError("沙盒执行失败") from None

    async def _service(self, cancelled):
        for lease in list(self._slots.values()):
            if self.closing or cancelled.is_set():
                return
            if lease.state == "quarantined" or (
                lease.state == "idle"
                and time.monotonic() - lease.idle_since >= self.idle_ttl
            ):
                await self._retire(lease)
        if not self.closing and not cancelled.is_set() and self.occupied < self.size:
            await self._warm()

    async def maintain(self):
        while self._ready and not self.stop.is_set():
            try:
                await asyncio.wait_for(self.stop.wait(), self.interval)
                return
            except TimeoutError:
                pass
            if self.closing:
                return
            try:
                await self._track(self._service)
            except Exception:  # noqa: BLE001 - one failed refill must not stop reconciliation
                log.warning("沙盒补位失败")

    async def _close(self):
        if self._opening:
            await _drain(self._opening)
        try:
            await asyncio.gather(*self.running, return_exceptions=True)
            for lease in list(self._slots.values()):
                await self._retire(lease)
        finally:
            try:
                if self._started:
                    await asyncio.to_thread(self.provider.close)
            finally:
                self._reaper.shutdown()
                if self._db is not None:
                    self._db.close()
                if self._lock is not None:
                    self._lock.release()

    async def close(self):
        if self._shutdown is None:
            self.closing = True
            self.stop.set()
            self._wake.set()
            for cancelled in self.running.values():
                cancelled.set()
            self._shutdown = asyncio.create_task(self._close())
        try:
            await asyncio.shield(self._shutdown)
        except asyncio.CancelledError:
            await _drain(self._shutdown)
            raise
