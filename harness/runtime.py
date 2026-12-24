import asyncio
import logging
import time
from contextlib import asynccontextmanager

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.errors import GraphBubbleUp, GraphRecursionError
from langgraph.types import Command

from .artifacts import Artifacts
from .assembly import bind_plan, has_plan, plan_agent
from .context import ContextWindow
from .control import ExecutionGuard, ModelControl, RunStop, RuntimePolicy, final_answer
from .execution import Execution
from .file_tools import file_tools
from .mcp import open_tools
from .operations import Operations
from .prompts import system_prompt, with_checks
from .skills import pin_skills
from .subagents.coordination import Coordinator
from .subagents.delegation import Delegator
from .subagents.specs import EXECUTION_TOOLS
from .subagents.workspace import read_artifact
from .usage import Budget, Scope


class Trace(AgentMiddleware):
    def __init__(self, emit, artifacts, limit=6000):
        self.emit = emit
        self.artifacts = artifacts
        self.limit = limit

    async def awrap_tool_call(self, request, handler):
        call = request.tool_call
        started = time.monotonic()
        meta = {"name": call["name"], "call": call["id"]}
        self.emit("tool_start", **meta)
        try:
            managed = call["name"] == "delegate" or call["name"] in EXECUTION_TOOLS
            async with asyncio.timeout(None if managed else 40):
                result = await handler(request)
            if isinstance(result, ToolMessage):
                result = self.artifacts.project(result, request, limit=self.limit)
                if ref := result.additional_kwargs.get("relay_offload"):
                    self.emit("offload", file=ref["name"], size=ref["size"])
        except (GraphBubbleUp, RunStop):
            raise
        except asyncio.CancelledError:
            self.emit("tool_end", **meta, status="cancelled")
            raise
        except Exception as exc:
            logging.getLogger(__name__).debug(
                "Tool call %s failed", call["id"], exc_info=True
            )
            detail = (
                str(exc)[:160]
                if isinstance(exc, ValueError)
                and call["name"]
                in {
                    "list_files",
                    "read_file",
                    "write_file",
                    "grep",
                    "edit_file",
                    *EXECUTION_TOOLS,
                }
                else type(exc).__name__
            )
            result = ToolMessage(
                content="工具失败 " + detail,
                status="error",
                additional_kwargs={"relay_tool_exception": True},
                tool_call_id=call["id"],
                name=call["name"],
            )
        self.emit(
            "tool_end",
            **meta,
            status=getattr(result, "status", "success"),
            ms=round((time.monotonic() - started) * 1000),
        )
        return result


class Runtime:
    def __init__(
        self,
        model,
        saver,
        scheduler,
        root,
        pool,
        registry,
        *,
        policy=None,
        summary_model=None,
    ):
        self.summary_model = summary_model
        self.model = model
        self.saver = saver
        self.scheduler = scheduler
        self.root = root
        self.pool = pool
        self.registry = registry
        self.policy = policy or RuntimePolicy()
        self.store = scheduler.ledger.store
        self.budget = Budget(self.store, self.policy)
        self.operations = Operations(self.store)

    def read_output(self, rid, ident, name, offset, length):
        return read_artifact(
            self.root, self.scheduler.ledger, rid, ident, name, offset, length
        )

    async def execute(self, run, ws, memory, emit, *, resume_values=None):
        try:
            return await self._execute(run, ws, memory, emit, resume_values)
        except GraphRecursionError as exc:
            raise RunStop("recursion_limit") from exc
        finally:
            await self.scheduler.drain(run["id"])

    async def resume_background(self, tid, ident, ws):
        ledger = self.scheduler.ledger
        row = ledger.background(tid, ident)
        original = ledger.store.get("runs", row["run"])
        self.budget.bind(original["id"])

        def emit(kind, **payload):
            ledger.store.emit(row["run"], kind, **payload)

        _, delegator = self._assembly(original, ws, None, emit)
        return await delegator.resume(row)

    def _assembly(self, run, ws, memory, emit):
        tid = run["thread"]
        rid = run["id"]

        @asynccontextmanager
        async def build(
            child=None, space=ws, binding=None, meter=None, output_checks=()
        ):
            def log(kind, **data):
                emit(kind, **({"branch": child} if child else {}), **data)

            role = binding.role if binding else None
            attempt = meter.row["attempt"] if meter else run["attempt"]
            resumed = attempt > 1 and has_plan(self.store, rid, child)
            snapshot = await asyncio.to_thread(
                pin_skills, self.root, ws.skills, rid, resume=bool(child or resumed)
            )
            async with open_tools(
                self.root / "mcp.json", log, role=role, resumed=resumed
            ) as remote:
                self.budget.check_active(Scope(rid, attempt, child or ""))
                yield compile_graph(
                    child, space, binding, meter, output_checks, log, snapshot, remote
                )

        def compile_graph(
            child, space, binding, meter, output_checks, log, snapshot, remote
        ):
            role = binding.role if binding else None
            model = binding.model if binding else self.model
            history = self.root / "history" / tid / (child or "lead")
            history.mkdir(parents=True, exist_ok=True)
            scope = Scope(
                rid, meter.row["attempt"] if meter else run["attempt"], child or ""
            )
            readable = role is None or "read_file" in role.tools
            artifacts = Artifacts(history, run_id=rid, readable=readable)
            control = ModelControl(
                self.budget, scope, model, log, meter, summary_model=self.summary_model
            )
            window = ContextWindow(
                model,
                summary_model=control.summary_model,
                summary_output_cap=control.summary_output_cap,
                output_cap=control.output_cap,
                safety_tokens=self.policy.safety_tokens,
                context_tokens=self.policy.context_tokens,
                readable=readable,
                emit=log,
            )
            control.window = window
            middleware = []
            enabled = role is None or role.skills
            local = {"list_files", "read_file", "write_file", "grep", "edit_file"}
            if self.pool:
                local.add("run_skill")
                if "python" in self.pool.capabilities:
                    local.add("run_python")
                if "sh" in self.pool.capabilities:
                    local.add("run_shell")
            if role:
                local.intersection_update(role.tools)
            else:
                local.update({"delegate", "background_task", "read_output"})
                if memory is not None and memory.engine is not None:
                    local.update({"memory_search", "memory_write"})
            skills = snapshot.view(
                role=role.name if role else "lead",
                enabled=enabled,
                tools=local.union(t.name for t in remote.tools),
                images=self.pool.capabilities if self.pool else (),
                capabilities=remote.capabilities,
            )
            if enabled:
                for diagnostic in skills.diagnostics:
                    log("skill_diagnostic", **diagnostic)
                middleware.append(skills.middleware(window))
            if not skills.has_scripts:
                if role and "run_skill" in local:
                    raise RunStop("skill_entry_unavailable", branch=child)
                local.discard("run_skill")
            tools = file_tools(space, artifacts, skills)
            if self.pool:
                execution = Execution(
                    self.operations.jobs,
                    self.pool,
                    space,
                    skills,
                    scope,
                    self.budget.check_active,
                    local,
                )
                tools.extend(execution.tools())
            tools = [t for t in tools if t.name in local]
            tools.extend(remote.tools)
            if not role:
                middleware.append(
                    Coordinator(rid, self.scheduler, ws, self.registry, tid)
                )
                tools.extend(delegator.tools())
                if memory is not None:
                    control.bind_memory(memory, run)
                    tools.extend(memory.tools(run))
            static_prompt = system_prompt(
                role=role,
                tools=tools,
                capabilities=remote.capabilities,
                skills=bool(skills.index),
                workers=self.registry.describe(self.pool) if not role else "",
                explicit_memory=role is None
                and memory is not None
                and memory.engine is None,
            )
            operations = self.operations.middleware(
                run=run,
                branch=child,
                workspace=space,
                tools=tools,
                fingerprint="",
                artifacts=artifacts,
                skills=skills,
                effects=remote.effects,
            )
            middleware = [
                ExecutionGuard(self.budget, scope, meter),
                operations,
                Trace(log, artifacts),
                *middleware,
                window,
                window.summarization(artifacts.backend, control.summarize),
                control,
            ]
            policy = self.policy.model_dump()
            policy["effective_output_cap"] = control.output_cap
            policy["mcp"] = remote.digest
            policy["skills"] = skills.digest
            if self.pool and local.intersection(EXECUTION_TOOLS):
                policy["sandbox"] = (self.pool.image, sorted(self.pool.capabilities))
            if not child:
                policy["memory_scope"] = memory.scope if memory is not None else None
            plan = plan_agent(
                model=model,
                summary_model=self.summary_model,
                role=role,
                tools=tools,
                remote=remote.tools,
                remote_effects=remote.effects,
                origins=remote.origins,
                middleware=middleware,
                prompt=static_prompt,
                policy=policy,
            )
            bind_plan(self.store, run, child, plan)
            operations.fingerprint = plan.fingerprint
            log(
                "assembly",
                fingerprint=plan.fingerprint,
                tools=[t.name for t in plan.tools],
            )
            return create_agent(
                model,
                tools=plan.tools,
                system_prompt=with_checks(static_prompt, output_checks),
                middleware=middleware,
                checkpointer=self.saver,
                name="worker" if child else "lead",
            )

        delegator = Delegator(
            run,
            ws,
            self.scheduler,
            self.registry,
            self.root,
            build,
            emit,
            self.pool,
            budget=self.budget,
            resume_background=self.resume_background,
        )
        return build, delegator

    async def _execute(self, run, ws, memory, emit, resume_values):
        self.budget.bind(run["id"])
        build, _ = self._assembly(run, ws, memory, emit)
        async with build() as graph:
            return await self._invoke_graph(graph, run, emit, resume_values)

    async def _invoke_graph(self, graph, run, emit, resume_values):
        tid = run["thread"]
        rid = run["id"]
        config = {
            "configurable": {"thread_id": tid},
            "recursion_limit": 8 * self.policy.max_turns + 12,
            "metadata": {"run": rid},
        }
        inputs = {
            "messages": [HumanMessage(content=run["prompt"], id=rid)],
            "skills_metadata": None,
        }
        state = await graph.aget_state(config)
        checkpoint_run = (state.metadata or {}).get("run")
        if run["attempt"] > 1 and checkpoint_run == rid:
            if state.interrupts:
                ids = [i.id for i in state.interrupts]
                if not isinstance(resume_values, dict) or set(resume_values) != set(
                    ids
                ):
                    raise RunStop("awaiting_input", interrupt_ids=ids)
                inputs = Command(resume=resume_values)
            elif resume_values is not None:
                raise RunStop("unexpected_resume_values")
            else:
                inputs = None
            if not state.next:
                return final_answer(state.values.get("messages", []), rid)
            emit("resume", nodes=list(state.next))
        elif resume_values is not None:
            raise RunStop("unexpected_resume_values")
        elif any(m.id == rid for m in state.values.get("messages", [])):
            raise RunStop("checkpoint_mismatch")
        elif state.next:
            # A previous abandoned turn can contain unanswered tool calls.

            messages = state.values.get("messages", [])
            last = next(
                (m for m in reversed(messages) if isinstance(m, AIMessage)), None
            )
            answered = set()
            for m in reversed(messages):
                if m is last:
                    break
                if isinstance(m, ToolMessage):
                    answered.add(m.tool_call_id)
            if last:
                inputs["messages"][:0] = [
                    ToolMessage(
                        content="Interrupted", tool_call_id=c["id"], status="error"
                    )
                    for c in last.tool_calls
                    if c["id"] not in answered
                ]
        await graph.ainvoke(inputs, config=config, durability="sync")
        state = await graph.aget_state(config)
        if (state.metadata or {}).get("run") != rid:
            raise RunStop("checkpoint_mismatch")
        if state.interrupts:
            raise RunStop(
                "awaiting_input", interrupt_ids=[i.id for i in state.interrupts]
            )
        if state.next:
            raise RunStop("unfinished_graph", nodes=list(state.next))
        return final_answer(state.values.get("messages", []), rid)
