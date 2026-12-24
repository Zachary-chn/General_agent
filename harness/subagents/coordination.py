"""Lead-only delegation policy. LangGraph owns the fan-out and join."""

from uuid import uuid4

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, SystemMessage

from .workspace import input_versions

ROUTING = """Handle simple requests directly. Delegate independent, specialist or
context-heavy work with bounded goals, explicit files and deliverables.
Workers are isolated. Batch independent tasks. Wait for dependencies, then
pass selected reusable evidence by snapshot or prepare explicit input files.
Use delegate(background=true) for work that may outlive the turn. An ID means
submitted. Use background_task to wait or cancel. Resume only on request.
Check status and acceptance separately. Inspect artifacts via read_output,
omit name to page a truncated answer. Reuse only usable_as_evidence results.
Verify claims, report gaps and deliver final files in the main workspace."""


class Coordinator(AgentMiddleware):
    """Keep model-visible limits and dispatch metadata tied to the current run."""

    def __init__(self, run, scheduler, workspace, registry, thread):
        self.run = run
        self.thread = thread
        self.scheduler = scheduler
        self.workspace = workspace
        self.registry = registry

    def _brief(self, schedule):
        capacity = schedule["capacity"]
        header = (
            f"Delegations remaining this run: {schedule['remaining']}. "
            f"Maximum in your next response: {schedule['next_batch_limit']}. "
            f"Shared parallel slots: {capacity['parallel']}. "
            f"Occupied: {capacity['running']}. Waiting: {capacity['waiting']}."
        )
        recent = self.scheduler.ledger.background_tasks(self.thread, limit=8)
        if recent:
            header += (
                "\nBackground tasks in this conversation (ID, status):\n"
                + "\n".join(f"{t['id']} {t['status']}" for t in recent)
            )
        if not schedule["batches"]:
            return header
        lines = [
            header,
            "Recent batches, newest first. Only IDs marked reusable may be evidence.",
        ]
        budget = 3000
        for n, batch in reversed(list(enumerate(schedule["batches"], start=1))):
            for task in batch["tasks"]:
                # Never promote raw instructions, unknown role names, failure
                # text or worker replies into the model's system message.
                role = (
                    task["role"] if task["role"] in self.registry.entries else "unknown"
                )
                line = f"Batch {n} {task['id']} {role} {task['status']}"
                if task["background"]:
                    line += " background"
                if task["usable_as_evidence"]:
                    line += " reusable"
                if task["depends_on"]:
                    line += " from " + ",".join(task["depends_on"])
                budget -= len(line) + 1
                if budget < 0:
                    return "\n".join([*lines, "Earlier tasks omitted."])
                lines.append(line)
        return "\n".join(lines)

    async def awrap_model_call(self, request, handler):
        schedule = self.scheduler.schedule(self.run)
        brief = self._brief(schedule)
        system = request.system_message or SystemMessage(content="")
        content = system.content
        if isinstance(content, str):
            content += "\n\n" + brief
        else:
            content = [*content, {"type": "text", "text": brief}]
        tools = request.tools
        if not schedule["remaining"]:
            tools = [t for t in tools if getattr(t, "name", None) != "delegate"]
        response = await handler(
            request.override(
                system_message=system.model_copy(update={"content": content}),
                tools=tools,
            )
        )
        for msg in response.result:
            if isinstance(msg, AIMessage) and any(
                c["name"] == "delegate" for c in msg.tool_calls
            ):
                # Stamp the model response before checkpointing and fan-out.
                # Replaying pending tools reuses the original dispatch identity.
                msg.response_metadata.setdefault("relay_dispatch", uuid4().hex)
                msg.response_metadata["relay_inputs"] = input_versions(
                    self.workspace, msg.tool_calls, schedule["next_batch_limit"]
                )
        return response
