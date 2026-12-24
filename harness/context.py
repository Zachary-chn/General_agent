"""Model-facing context for one graph. SDK events remain the history cursor."""

import json
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field

from deepagents.middleware.summarization import (
    DEEPAGENTS_DEFAULT_SUMMARY_PROMPT,
    SummarizationMiddleware,
)
from langchain.agents.middleware import AgentMiddleware
from langchain_core.exceptions import ContextOverflowError
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    ToolMessage,
    get_buffer_string,
)
from langchain_core.messages.utils import count_tokens_approximately as count
from langgraph.errors import GraphBubbleUp

from .gateway import model_profile
from .usage import RunStop


@dataclass(frozen=True)
class WindowPlan:
    """Independent input limits and shared input/output limits coexist."""

    input_limit: int | None
    shared_limit: int | None
    output_cap: int
    margin: int
    available_input: int

    @classmethod
    def resolve(cls, model, output_cap, safety_tokens, context_tokens=None):
        profile = model_profile(model)
        independent = profile.get("max_input_tokens")
        if type(independent) is not int or independent <= 0:
            independent = None
        shared = min(
            (
                n
                for n in (context_tokens, profile.get("max_context_tokens"))
                if type(n) is int and n > 0
            ),
            default=None,
        )
        if independent is None and shared is None:
            raise RunStop("unknown_context_window")
        # Reserve output only on a shared limit. Apply the safety margin once.
        bounds = []
        if independent is not None:
            bounds.append((independent, independent))
        if shared is not None:
            bounds.append((shared - output_cap, shared))
        limit, window = min(
            bounds, key=lambda pair: pair[0] - max(safety_tokens, (pair[1] + 19) // 20)
        )
        margin = max(safety_tokens, (window + 19) // 20)
        return cls(independent, shared, output_cap, margin, max(0, limit - margin))


@dataclass
class _Turn:
    sent: list[int] = field(default_factory=list)


def _pair_check(messages):
    pending = set()
    for message in messages:
        if isinstance(message, ToolMessage):
            if message.tool_call_id not in pending:
                raise RunStop("unpaired_tool_call")
            pending.remove(message.tool_call_id)
        elif pending:
            raise RunStop("unpaired_tool_call")
        elif isinstance(message, AIMessage):
            pending = {call["id"] for call in message.tool_calls}
            if len(pending) != len(message.tool_calls):
                raise RunStop("duplicate_tool_call_id")
    if pending:
        raise RunStop("unpaired_tool_call")


def _goal(request):
    return next(
        (m for m in reversed(request.state["messages"]) if isinstance(m, HumanMessage)),
        None,
    )


def _expire_lookups(messages):
    return [
        m.model_copy(
            update={
                "content": "[expired memory lookup]",
                "artifact": None,
                "additional_kwargs": {},
            }
        )
        if isinstance(m, ToolMessage) and m.name == "memory_search"
        else m
        for m in messages
    ]


def _with_goal(request):
    # The SDK may summarize the current user request while retaining its last
    # tool batch. Restore the exact current instruction on the wire only.
    goal = _goal(request)
    messages = request.messages
    if goal is None or any(
        m is goal or (goal.id and m.id == goal.id) for m in messages
    ):
        return request
    # The SDK's summary, when present, is the first HumanMessage.
    index = int(bool(messages) and isinstance(messages[0], HumanMessage))
    return request.override(messages=[*messages[:index], goal, *messages[index:]])


def _json(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def _preview(msg, call, chars):
    """Produce a shorter, recoverable projection. Never mutate checkpoint data."""
    if (
        msg.status == "error"
        or not isinstance(msg.content, str)
        or len(msg.content) <= chars
    ):
        return msg
    text = msg.content
    name = call["name"]
    args = call["args"]
    ref = msg.additional_kwargs.get("relay_offload")
    if ref:
        data = {
            "name": ref["name"],
            "size": ref["size"],
            "chars": ref.get("chars"),
            "read_with": "read_file",
            "truncated": True,
        }
    elif name in {"delegate", "background_task"}:
        data = _json(text)
        if not isinstance(data, dict) or not isinstance(data.get("result"), str):
            return msg
        data["result"] = data["result"][:chars]
        data["result_truncated"] = True
    elif name in {"read_file", "read_output"}:
        data = (
            _json(text)
            if name == "read_file"
            and str(args.get("name")).startswith(
                ("/large_tool_results/", "/conversation_history/")
            )
            else None
        )
        offset = args.get("offset", 0)
        if not isinstance(offset, int):
            return msg
        if (
            isinstance(data, dict)
            and isinstance(data.get("content"), str)
            and data.get("name") == args.get("name")
            and "next_offset" in data
        ):
            data["content"] = data["content"][:chars]
            data.update(next_offset=offset + len(data["content"]), eof=False)
        else:
            # Avoid interpreting user-supplied JSON as a trusted file handle.
            data = {key: args[key] for key in ("task_id", "name") if key in args}
            data.update(
                content=text[:chars],
                offset=offset,
                next_offset=offset + chars,
                eof=False,
                read_with=name,
            )
    else:
        return msg
    content = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if len(content) >= len(text):
        return msg
    return msg.model_copy(update={"content": content})


def _tokens(request):
    messages = request.messages
    if request.system_message is not None:
        messages = [request.system_message, *messages]
    return count(messages, tools=request.tools)


def _reduce_tail(request, budget):
    """The last parallel batch shares the remainder of this request's budget."""
    messages = request.messages
    start = len(messages)
    while start and isinstance(messages[start - 1], ToolMessage):
        start -= 1
    if not start or start == len(messages) or _tokens(request) <= budget:
        return request
    calls = {c["id"]: c for c in messages[start - 1].tool_calls}
    prefix = messages[:start]
    remaining = budget - _tokens(request.override(messages=prefix))
    share = max(32, 3 * remaining // (len(messages) - start))
    for chars in (share, 32):
        tail = [_preview(m, calls[m.tool_call_id], chars) for m in messages[start:]]
        projected = request.override(messages=[*prefix, *tail])
        if _tokens(projected) <= budget:
            break
    return projected


class _SummaryUnavailable(Exception):
    pass


class _RollingSummary(SummarizationMiddleware):
    """Deep Agents 0.7.49 owns session IDs, archive writes, cutoff and retry."""

    def __init__(self, window, backend, summarizer):
        self.window = window
        self.generate = summarizer
        limit = window.plan.available_input
        super().__init__(
            model=window.model,
            backend=backend,
            trigger=("tokens", max(1, limit * 9 // 10)),
            keep=("tokens", max(1, limit // 10)),
            trim_tokens_to_summarize=None,
            truncate_args_settings={
                "trigger": ("tokens", max(1, limit * 4 // 5)),
                "keep": ("tokens", max(1, limit // 5)),
            },
            summarizer=self._summarize,
        )

    async def _summarize(self, history):
        try:
            return await self.generate(self.window.summary_input(history))
        except (RunStop, GraphBubbleUp):
            raise
        except Exception as exc:
            raise _SummaryUnavailable from exc

    def _build_new_messages_with_path(self, summary, file_path):
        self.window.emit("context_summary", archived=file_path is not None)
        return super()._build_new_messages_with_path(
            summary, file_path if self.window.readable else None
        )

    def _resolve_session_id(self, state):
        session, create = super()._resolve_session_id(state)
        if create:
            return self._backend.session_id, True
        return session, False

    async def _aoffload_to_backend(
        self, backend, messages, session_id, *, create=False
    ):
        # Use a stable archive identity even if the SDK saved a section and
        # died before LangGraph committed its summary event.
        with backend.span(messages):
            return await super()._aoffload_to_backend(
                backend, messages, session_id, create=create
            )

    def _partition_messages(self, conversation_messages, cutoff_index):
        history, tail = super()._partition_messages(conversation_messages, cutoff_index)
        # A lookup from the current turn can become history before the next
        # user message. Exclude it from both the archive and the summary.
        return _expire_lookups(history), tail

    async def awrap_model_call(self, request, handler):
        # The upstream tail clip writes to /large_tool_results/. Our archive
        # backend rejects those writes; local references are owned by Trace.
        try:
            return await super().awrap_model_call(request, handler)
        except _SummaryUnavailable as exc:
            turn = self.window._turn.get()
            original = request.override(messages=self._get_effective_messages(request))
            if (turn and turn.sent) or _tokens(
                _with_goal(original)
            ) > self.window.plan.available_input:
                raise RunStop("summary_unavailable") from exc
            self.window.emit("context_degraded", reason="summary_unavailable")
            return await handler(original)


class ContextWindow(AgentMiddleware):
    """Outer gate for the SDK plus final validation inside P1's model hook."""

    def __init__(
        self,
        model,
        *,
        output_cap,
        safety_tokens,
        emit,
        context_tokens=None,
        readable=True,
        summary_model=None,
        summary_output_cap=None,
    ):
        self.model = model
        self.emit = emit
        self.readable = readable
        self.plan = WindowPlan.resolve(model, output_cap, safety_tokens, context_tokens)
        self.summary_plan = WindowPlan.resolve(
            summary_model if summary_model is not None else model,
            summary_output_cap if summary_output_cap is not None else output_cap,
            safety_tokens,
            context_tokens,
        )
        self._turn = ContextVar("window_turn", default=None)

    def summarization(self, backend, summarizer):
        return _RollingSummary(self, backend, summarizer)

    async def awrap_model_call(self, request, handler):
        token = self._turn.set(_Turn())
        try:
            messages = request.messages
            _pair_check(messages)
            latest = next(
                (
                    i
                    for i in range(len(messages) - 1, -1, -1)
                    if isinstance(messages[i], HumanMessage)
                ),
                len(messages),
            )
            goal = _goal(request)
            essential = request.override(messages=[goal] if goal else [])
            if _tokens(essential) > self.plan.available_input:
                self.prepare(essential)

            # Compress the active tool batch only if it cannot fit even
            # without old history. The SDK handles older messages itself.
            projected = [*_expire_lookups(messages[:latest]), *messages[latest:]]
            if messages and isinstance(messages[-1], ToolMessage):
                start = len(messages) - 1
                while isinstance(messages[start], ToolMessage):
                    start -= 1
                batch = request.override(
                    messages=[*essential.messages, *messages[start:]]
                )
                reduced = _reduce_tail(batch, self.plan.available_input)
                projected[start:] = reduced.messages[len(essential.messages) :]
            return await handler(request.override(messages=projected))
        except ContextOverflowError as exc:
            raise RunStop("context_overflow", **asdict(self.plan)) from exc
        finally:
            self._turn.reset(token)

    def available(self, request):
        """Optional memory budget after reserving mandatory content."""
        return max(0, self.plan.available_input - _tokens(_with_goal(request)))

    def prepare(self, request):
        request = _with_goal(request)
        _pair_check(request.messages)
        turn = self._turn.get()
        limit = self.plan.available_input
        if turn and turn.sent:
            limit = min(limit, turn.sent[-1] - 1)
        request = _reduce_tail(request, limit)
        total = _tokens(request)
        info = dict(
            asdict(self.plan),
            input_tokens=total,
            system_tokens=count([request.system_message])
            if request.system_message
            else 0,
            tool_tokens=count([], tools=request.tools),
            message_tokens=count(request.messages),
            estimator="approximate",
            retry=bool(turn and turn.sent),
        )
        self.emit("context_window", **info)
        if total > limit or (turn and len(turn.sent) >= 2):
            raise RunStop("context_overflow", **info)
        if turn:
            turn.sent.append(total)
        return request

    def check_summary(self, inputs):
        total = count(inputs)
        self.emit("summary_window", input_tokens=total, **asdict(self.summary_plan))
        if total > self.summary_plan.available_input:
            raise RunStop(
                "summary_overflow", input_tokens=total, **asdict(self.summary_plan)
            )

    def summary_input(self, history):
        # P1 renders the default prompt with XML. Size the formatted request
        # rather than counting just message bodies and missing the template.
        def fits(messages):
            text = get_buffer_string(messages, format="xml")
            prompt = DEEPAGENTS_DEFAULT_SUMMARY_PROMPT.format(messages=text).rstrip()
            return (
                count([HumanMessage(content=prompt)])
                <= self.summary_plan.available_input
            )

        if fits(history):
            return history
        # As in LangChain's overflow recovery, preserve both ends. This is
        # quoted data in a single human prompt, never a partial tool protocol.
        text = get_buffer_string(history, format="xml")
        left, right = 0, min(len(text) // 2, self.summary_plan.available_input * 2)
        kept = None
        while left <= right:
            half = (left + right) // 2
            candidate = [
                HumanMessage(
                    content=text[:half]
                    + "\n[history omitted]\n"
                    + text[len(text) - half :]
                )
            ]
            if fits(candidate):
                kept = candidate
                left = half + 1
            else:
                right = half - 1
        if kept is None:
            raise RunStop("summary_overflow", **asdict(self.summary_plan))
        self.emit("summary_trimmed", history_messages=len(history))
        return kept
