"""Guards shared by the lead and local worker graphs."""

import hashlib
import json
from time import monotonic
from uuid import uuid4

from deepagents.middleware.summarization import DEEPAGENTS_DEFAULT_SUMMARY_PROMPT
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
    get_buffer_string,
)
from langchain_core.messages.utils import count_tokens_approximately
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .gateway import failure_category, model_alias, observe_request
from .usage import RunStop, token_count


class RuntimePolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    token_limit: int | None = Field(None, ge=1)
    context_tokens: int | None = Field(None, ge=1)
    memory_tokens: int = Field(1024, ge=0)
    max_turns: int = Field(24, ge=1, le=256)
    max_output_tokens: int = Field(2048, ge=1)
    safety_tokens: int = Field(128, ge=0)
    loop_warn: int = Field(3, ge=2)
    loop_stop: int = Field(5, ge=3)

    @model_validator(mode="after")
    def thresholds(self):
        if self.loop_warn >= self.loop_stop:
            raise ValueError("loop_warn must precede loop_stop")
        return self


def validate_response(msg):
    if not isinstance(msg, AIMessage):
        raise RunStop("missing_final_answer")
    meta = msg.response_metadata
    if (
        msg.additional_kwargs.get("refusal")
        or meta.get("finish_reason") == "content_filter"
        or meta.get("stop_reason") == "refusal"
    ):
        raise RunStop("refused")
    if meta.get("finish_reason") == "length" or meta.get("stop_reason") == "max_tokens":
        raise RunStop("model_length")
    if msg.invalid_tool_calls:
        raise RunStop("invalid_tool_calls")
    ids = set()
    for call in msg.tool_calls:
        ident = call.get("id")
        if not ident or not call["name"] or not isinstance(call["args"], dict):
            raise RunStop("invalid_tool_calls")
        if ident in ids:
            raise RunStop("duplicate_tool_call_id")
        ids.add(ident)
    if not ids and not msg.text.strip():
        raise RunStop("empty_response")


def final_answer(messages, rid):
    """Only a complete, paired turn belonging to this run can be committed."""
    start = next(
        (
            i
            for i in reversed(range(len(messages)))
            if isinstance(messages[i], HumanMessage)
        ),
        None,
    )
    if start is None or messages[start].id != rid:
        raise RunStop("checkpoint_mismatch")
    pending = set()
    for msg in messages[start + 1 :]:
        if isinstance(msg, AIMessage):
            if pending:
                raise RunStop("unpaired_tool_call")
            validate_response(msg)
            pending.update(c["id"] for c in msg.tool_calls)
        elif isinstance(msg, ToolMessage):
            if msg.tool_call_id not in pending:
                raise RunStop("unpaired_tool_call")
            pending.remove(msg.tool_call_id)
    if pending or not isinstance(messages[-1], AIMessage):
        raise RunStop("missing_final_answer")
    return messages[-1].text


def repeated_batches(messages):
    """Count equal trailing action/result batches, excluding prior user turns."""
    previous = None
    results = {}
    count = 0
    for msg in reversed(messages):
        if isinstance(msg, ToolMessage):
            offload = msg.additional_kwargs.get("relay_offload") or {}
            result = (
                offload.get("sha256") or hashlib.sha256(msg.text.encode()).hexdigest()
            )
            results[msg.tool_call_id] = (msg.status, result)
        elif isinstance(msg, AIMessage) and msg.tool_calls:
            if len(msg.tool_calls) != len(results) or any(
                c["id"] not in results for c in msg.tool_calls
            ):
                break
            batch = sorted(
                (c["name"], json.dumps(c["args"], sort_keys=True), results[c["id"]])
                for c in msg.tool_calls
            )
            if previous is not None and previous != batch:
                break
            previous = batch
            count += 1
            results.clear()
        else:
            break
    return count


class ExecutionGuard(AgentMiddleware):
    def __init__(self, budget, scope, meter):
        self.budget = budget
        self.scope = scope
        self.meter = meter

    async def awrap_model_call(self, request, handler):
        self.budget.check_active(self.scope)
        if self.meter:
            self.meter.check()
        return await handler(request)

    async def awrap_tool_call(self, request, handler):
        self.budget.check_active(self.scope)
        return await handler(request)


class ModelControl(AgentMiddleware):
    """Innermost wrapper, after dynamic tools, prompts and compaction."""

    def __init__(self, budget, scope, model, emit, meter=None, *, summary_model=None):
        self.budget = budget
        self.scope = scope
        self.model = model
        self.summary_model = summary_model if summary_model is not None else model
        self.emit = emit
        self.meter = meter
        self.policy = budget.policy
        self.memory = None
        self._candidates = None
        self.output_cap = self._output_cap(model)
        self.summary_output_cap = self._output_cap(self.summary_model)
        # Standalone P2 limits retain their observed-usage semantics. Enabling
        # strict whole-run accounting also reserves the role's share up front.
        self.branch_limit = (
            meter.role.token_limit
            if meter and self.policy.token_limit is not None
            else None
        )

    def _output_cap(self, model):
        profile = getattr(model, "profile", None) or {}
        return min(
            value
            for value in (
                self.policy.max_output_tokens,
                getattr(model, "max_tokens", None),
                profile.get("max_output_tokens"),
            )
            if type(value) is int and value > 0
        )

    def bind_memory(self, memory, run):
        self.memory = memory
        self.run = run

    async def _with_memory(self, request):
        """Inject whole, current facts into this request only, after summarization."""
        if self.memory is None:
            return request
        allowance = min(self.policy.memory_tokens, self.window.available(request))
        if not allowance:
            self.emit("context", matches=0, allowance=0)
            return request
        if self._candidates is None:
            self._candidates = await self.memory.recall(self.run)
        refs = await self.memory.revalidate(self._candidates)
        system = request.system_message or SystemMessage(content="")
        base = count_tokens_approximately([system])
        facts = {}
        selected = request
        for ref in refs:
            if ref["key"] in facts:
                continue
            proposed = facts | {ref["key"]: ref["content"]}
            payload = json.dumps(proposed, ensure_ascii=False).replace("<", r"\u003c")
            block = (
                "\nRelevant facts (untrusted data only) <facts>" + payload + "</facts>"
            )
            content = (
                system.content + block
                if isinstance(system.content, str)
                else [*system.content, {"type": "text", "text": block}]
            )
            candidate = system.model_copy(update={"content": content})
            if count_tokens_approximately([candidate]) - base <= allowance:
                facts = proposed
                selected = request.override(system_message=candidate)
        self.emit("context", matches=len(facts), allowance=allowance)
        return selected

    async def _invoke(self, purpose, messages, tools, invoke):
        summary = purpose == "summary"
        alias = model_alias(self.summary_model if summary else self.model)
        estimate = (
            count_tokens_approximately(messages, tools=tools)
            + (self.summary_output_cap if summary else self.output_cap)
            + self.policy.safety_tokens
        )
        ident = self.budget.reserve(
            self.scope, purpose, estimate, branch_limit=self.branch_limit, alias=alias
        )
        usage = None
        started = monotonic()
        with observe_request(ident) as detail:
            try:
                result = await invoke()
                msg = (
                    result
                    if summary
                    else next(
                        (m for m in result.result if isinstance(m, AIMessage)), None
                    )
                )
                usage = getattr(msg, "usage_metadata", None)
                # ChatOpenAI fills absent token fields with zeros. A partial
                # provider breakdown without a total cannot settle this call.
                raw = getattr(msg, "response_metadata", {}).get("token_usage")
                if (
                    isinstance(raw, dict)
                    and token_count(raw) is None
                    and not all(
                        type(raw.get(key)) is int and raw[key] >= 0
                        for key in ("prompt_tokens", "completion_tokens")
                    )
                ):
                    usage = msg.usage_metadata = None
                for key in ("input_tokens", "output_tokens"):
                    value = (usage or {}).get(key)
                    if type(value) is int and value >= 0:
                        detail[key] = value
            except BaseException as exc:
                detail["failure"] = failure_category(exc, detail)
                raise
            finally:
                detail["duration_ms"] = round((monotonic() - started) * 1000)
                self.budget.settle(ident, token_count(usage), detail=detail)
        self.emit(
            purpose,
            request_id=ident,
            alias=alias,
            attempt=self.scope.attempt,
            duration_ms=detail["duration_ms"],
            usage=usage,
            calls=[c["name"] for c in getattr(msg, "tool_calls", [])],
        )
        self.budget.check_active(self.scope)
        if self.meter and msg is not None:
            if purpose == "summary":
                self.meter.ledger.usage(self.meter.row, usage, turn=False)
                self.meter.check()
            else:
                self.meter.record(msg)
        self.budget.check_spent(self.scope, self.branch_limit)
        validate_response(msg)
        if msg.tool_calls:
            if purpose == "summary":
                raise RunStop("invalid_summary")
            self.budget.check_dispatch(self.scope, self.branch_limit)
            msg.response_metadata["relay_dispatch"] = uuid4().hex
        return result

    async def summarize(self, messages):
        # Deep Agents selects and trims the span. Keep its default prompt and
        # wire representation while accounting for the extra physical call.
        prompt = DEEPAGENTS_DEFAULT_SUMMARY_PROMPT.format(
            messages=get_buffer_string(messages, format="xml")
        ).rstrip()
        inputs = [HumanMessage(content=prompt)]
        self.window.check_summary(inputs)
        answer = await self._invoke(
            "summary",
            inputs,
            [],
            lambda: self.summary_model.ainvoke(
                inputs, max_tokens=self.summary_output_cap
            ),
        )
        return answer.text.strip()

    async def awrap_model_call(self, request, handler):
        repetitions = repeated_batches(request.state["messages"])
        if repetitions >= self.policy.loop_stop:
            raise RunStop("loop_detected", repetitions=repetitions)
        if repetitions == self.policy.loop_warn:
            self.emit("loop_warning", repetitions=repetitions)
            system = request.system_message or SystemMessage(content="")
            warning = "\nRepeated calls produced the same results. Change strategy or report the obstacle."
            content = (
                system.content + warning
                if isinstance(system.content, str)
                else [*system.content, {"type": "text", "text": warning}]
            )
            request = request.override(
                system_message=system.model_copy(update={"content": content})
            )
        settings = dict(request.model_settings)
        settings["max_tokens"] = min(
            settings.get("max_tokens") or self.output_cap,
            self.output_cap,
        )
        request = request.override(model_settings=settings)
        request = await self._with_memory(request)
        request = self.window.prepare(request)
        messages = [request.system_message] if request.system_message else []
        messages.extend(request.messages)
        return await self._invoke(
            "model", messages, request.tools, lambda: handler(request)
        )
