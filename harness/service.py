import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from .control import RunStop, RuntimePolicy
from .files import Workspace
from .gateway import open_models
from .mem0_engine import memory_engine
from .memory import Memory
from .runtime import Runtime
from .sandbox import DockerProvider, Pool
from .scheduler import Scheduler
from .store import Conflict, Store
from .subagents.ledger import Ledger
from .subagents.specs import Limits, Registry

PROJECT = Path(__file__).resolve().parent.parent
logger = logging.getLogger(__name__)


class Service:
    def __init__(
        self,
        root,
        store,
        runtime,
        memory=True,
        timeout=180,
        *,
        mem0=None,
        memory_scope="local",
    ):
        self.root = root
        self.store = store
        self.runtime = runtime
        self.memory = Memory(store, engine=mem0, scope=memory_scope, enabled=memory)
        self.enabled = memory
        self.tasks = {}
        self.closing = False
        self.timeout = timeout

    def workspace(self, tid):
        self.store.get("threads", tid)
        return Workspace(self.root / "files" / tid, PROJECT / "skills")

    def children(self, rid):
        self.store.get("runs", rid)
        return self.runtime.scheduler.ledger.children(rid)

    def schedule(self, rid):
        self.store.get("runs", rid)
        return self.runtime.scheduler.schedule(rid)

    def background_tasks(self, tid, limit=20, offset=0):
        self.store.get("threads", tid)
        return self.runtime.scheduler.ledger.background_tasks(tid, limit, offset)

    async def wait_child(self, rid, ident, timeout=None):
        return await self.runtime.scheduler.wait_child(rid, ident, timeout)

    async def resume_background(self, tid, ident):
        if self.closing:
            raise Conflict("Service closing")
        return await self.runtime.resume_background(tid, ident, self.workspace(tid))

    def child_usage(self, rid):
        self.store.get("runs", rid)
        return self.runtime.scheduler.ledger.totals(rid)

    async def cancel_child(self, rid, ident):
        return await self.runtime.scheduler.cancel(rid, ident)

    def read_output(self, rid, ident, name=None, offset=0, length=4000):
        return self.runtime.read_output(rid, ident, name, offset, length)

    def inspect(self, rid):
        run = self.store.get("runs", rid)
        return {**run, "attempts": self.store.attempts(rid)}

    def usage(self, rid):
        self.store.get("runs", rid)
        return self.runtime.budget.summary(rid)

    def model_calls(self, rid):
        """Inspect request-level accounting without returning prompts or credentials."""
        self.store.get("runs", rid)
        return self.runtime.budget.calls(rid)

    def pending_operations(self, rid):
        self.store.get("runs", rid)
        return self.runtime.operations.pending(rid)

    def resolve_operation(self, rid, operation_id, decision, result=None):
        self.store.get("runs", rid)
        return self.runtime.operations.resolve(rid, operation_id, decision, result)

    def submit(
        self,
        tid,
        prompt="",
        resume=None,
        *,
        resume_values: dict[str, object] | None = None,
    ):
        if self.closing or len(self.tasks) >= 16:
            raise Conflict("服务暂不可用或并发已满")
        if resume_values is not None and not resume:
            raise Conflict("中断回答必须指向待恢复的运行")
        answers = dict(resume_values) if resume_values is not None else None
        run = self.store.begin(tid, prompt, resume)
        rid, attempt = run["id"], run["attempt"]
        task = asyncio.create_task(self._drive(run.copy(), answers), name=rid)
        self.tasks[rid] = task

        def release(done):
            # A worker may be cancelled before first dispatch or suppress
            # CancelledError during cleanup. The persisted decision wins both.
            try:
                if done.cancelled():
                    self.store.request_cancel(rid, attempt, "worker_cancel")
                self.store.settle_cancel(rid, attempt)
            finally:
                if self.tasks.get(rid) is done:
                    self.tasks.pop(rid)

        task.add_done_callback(release)
        return run

    async def _drive(self, run, resume_values):
        rid, attempt = run["id"], run["attempt"]

        def emit(kind, **payload):
            payload.setdefault("attempt", attempt)
            self.store.emit(rid, kind, **payload)

        deadline = asyncio.timeout(self.timeout)
        try:
            self.store.start(rid, attempt)
            options = (
                {"resume_values": resume_values} if resume_values is not None else {}
            )
            async with deadline:
                result = await self.runtime.execute(
                    run,
                    self.workspace(run["thread"]),
                    self.memory if self.enabled else None,
                    emit,
                    **options,
                )
            if deadline.expired():
                raise TimeoutError
            committed = self.store.finish(
                rid,
                "succeeded",
                result,
                attempt=attempt,
                memory_enqueue=self.memory.enqueue if self.enabled else None,
            )
            if committed and self.enabled:
                self.memory.ready.set()
        except asyncio.CancelledError:
            raise
        except RunStop as stop:
            self.store.finish(
                rid,
                "interrupted",
                "",
                attempt=attempt,
                reason=stop.reason,
                details=stop.details,
            )
        except Exception as exc:
            logger.exception("Run %s attempt %d failed", rid, attempt)
            reason = "execution_timeout" if deadline.expired() else type(exc).__name__
            self.store.finish(
                rid, "failed", type(exc).__name__, attempt=attempt, reason=reason
            )

    async def cancel(self, rid):
        run = self.store.get("runs", rid)
        task = self.tasks.get(rid)
        if task and not task.done():
            reason = "shutdown" if self.closing else "user_cancel"
            if (
                self.store.request_cancel(rid, run["attempt"], reason)
                and not task.cancelling()
            ):
                task.cancel()
            await asyncio.wait({task})
            self.store.settle_cancel(rid, run["attempt"])
        return self.store.get("runs", rid)

    async def wait(self, rid):
        task = self.tasks.get(rid)
        if task:
            await asyncio.wait({task})
            if not task.cancelled():
                task.result()
        return self.store.get("runs", rid)


@asynccontextmanager
async def open_service(
    root=None,
    model=None,
    memory=True,
    timeout=180,
    pool=None,
    *,
    registry=None,
    limits=None,
    policy: RuntimePolicy | None = None,
    mem0=None,
    mem0_config: dict | None = None,
    memory_scope: str = "local",
):
    if (
        not isinstance(memory_scope, str)
        or not memory_scope
        or memory_scope == "*"
        or any(c.isspace() for c in memory_scope)
    ):
        raise ValueError("A stable nonempty memory_scope is required")
    root = Path(root or os.getenv("DATA", "data")).resolve()
    store = Store(root)
    if pool is None and os.getenv("SANDBOX") == "docker":
        pool = Pool(
            DockerProvider(
                os.getenv("SANDBOX_IMAGE", "python:3.12-slim"),
                os.getenv("POOL_ID", "relay-local"),
            ),
            db=root / "runs.sqlite",
        )
    background = []
    try:
        async with (
            AsyncSqliteSaver.from_conn_string(str(root / "graph.sqlite")) as saver,
            memory_engine(root, memory, mem0, mem0_config) as engine,
            open_models(model) as bundle,
        ):
            registry = registry or Registry.load(
                bundle.lead, root / "roles.json", models=bundle.models
            )
            scheduler = Scheduler(Ledger(store), limits or Limits())
            runtime = Runtime(
                bundle.lead,
                saver,
                scheduler,
                root,
                pool,
                registry,
                policy=policy,
                summary_model=bundle.summary,
            )
            service = Service(
                root,
                store,
                runtime,
                memory,
                timeout,
                mem0=engine,
                memory_scope=memory_scope,
            )
            if pool:
                await pool.open()
                maintainer = asyncio.create_task(pool.maintain())
            if memory:
                background.append(asyncio.create_task(service.memory.worker()))
            try:
                yield service
            finally:
                service.closing = True
                scheduler.closing = True
                await asyncio.gather(
                    *(service.cancel(key) for key in list(service.tasks))
                )
                await scheduler.drain()
                for task in background:
                    task.cancel()
                await asyncio.gather(*background, return_exceptions=True)
                if pool:
                    pool.stop.set()
                    try:
                        await maintainer
                    finally:
                        await pool.close()
                if memory and engine is None:
                    while service.memory.flush():
                        pass
                await service.memory.close()
    finally:
        store.db.close()
