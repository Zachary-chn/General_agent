"""P3 wire projections and the installed Deep Agents summarization chain."""

import json

import pytest
from deepagents.middleware.summarization import DEEPAGENTS_DEFAULT_SUMMARY_PROMPT
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.exceptions import ContextOverflowError
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
    get_buffer_string,
)

from harness.artifacts import Artifacts
from harness.context import ContextWindow, WindowPlan
from harness.models import Offline
from harness.usage import RunStop


def make_window(events, *, readable=True):
    return ContextWindow(
        Offline(profile={"max_input_tokens": 4096}),
        output_cap=2048,
        safety_tokens=128,
        readable=readable,
        emit=lambda kind, **payload: events.append((kind, payload)),
    )


def request(window, messages, **kwargs):
    return ModelRequest(
        model=window.model, messages=messages, state={"messages": messages}, **kwargs
    )


def test_independent_and_shared_limits():
    model = Offline(profile={"max_input_tokens": 32000})
    assert WindowPlan.resolve(model, 4000, 128).available_input == 30400
    assert WindowPlan.resolve(model, 4000, 128, 32000).available_input == 26400
    with pytest.raises(RunStop, match="unknown_context_window"):
        WindowPlan.resolve(Offline(profile={}), 1024, 64)


def test_tool_schema_and_user_goal_are_mandatory():
    events = []
    window = make_window(events)
    goal = HumanMessage(content="Preserve values in cents", id="request")
    initial = request(
        window, [goal], system_message=SystemMessage(content="Never overwrite")
    )
    summarized = initial.override(
        messages=[HumanMessage(content="Summary", id="summary")]
    )
    outgoing = window.prepare(summarized)
    assert outgoing.messages[-1].id == "request"
    assert len(summarized.messages) == 1
    large_tool = {
        "type": "function",
        "function": {"name": "lookup", "description": "X" * 25000},
    }
    with pytest.raises(RunStop, match="context_overflow"):
        window.prepare(initial.override(tools=[large_tool]))
    assert events[-1][1]["tool_tokens"] > 4096


def test_parallel_receipts_shrink_without_persisting_or_breaking_pairs():
    window = make_window([])
    calls = [{"id": str(i), "name": "delegate", "args": {}} for i in range(6)]
    messages = [
        HumanMessage(content="analyze", id="goal"),
        AIMessage(content="", tool_calls=calls),
        *[
            ToolMessage(
                name="delegate",
                tool_call_id=call["id"],
                content=json.dumps(
                    {
                        "task": call["id"],
                        "status": "succeeded",
                        "result": "x" * 4000,
                        "usable_as_evidence": True,
                        "result_truncated": False,
                        "result_length": 4000,
                    }
                ),
            )
            for call in reversed(calls)
        ],
    ]
    projected = window.prepare(request(window, messages))
    for original, short in zip(messages[2:], projected.messages[2:], strict=True):
        assert short.tool_call_id == original.tool_call_id
        data = json.loads(short.text)
        assert data["result_truncated"] and data["usable_as_evidence"]
        assert data["task"] == short.tool_call_id
        assert not json.loads(original.text)["result_truncated"]
    with pytest.raises(RunStop, match="unpaired_tool_call"):
        window.prepare(request(window, messages[:-1]))


@pytest.mark.asyncio
async def test_prior_lookup_hidden_before_summary_without_changing_history():
    window = make_window([])
    old = ToolMessage(name="memory_search", tool_call_id="1", content="old value")
    messages = [
        HumanMessage(content="check"),
        AIMessage(
            content="", tool_calls=[{"name": "memory_search", "id": "1", "args": {}}]
        ),
        old,
        AIMessage(content="done"),
        HumanMessage(content="next"),
    ]

    async def capture(req):
        assert req.messages[2].text == "[expired memory lookup]"
        assert old.text == "old value"
        return ModelResponse(result=[AIMessage(content="ok")])

    await window.awrap_model_call(request(window, messages), capture)


@pytest.mark.asyncio
@pytest.mark.parametrize("readable", [True, False])
async def test_sdk_recovers_once_and_reuses_the_same_archive_span(tmp_path, readable):
    events = []
    window = make_window(events, readable=readable)
    messages = [
        HumanMessage(content="history " * 650, id="h"),
        AIMessage(content="old", id="a"),
        HumanMessage(content="current", id="g"),
    ]
    original = request(window, messages)

    async def summarize(history):
        assert history[0].id == "h"
        return "Earlier analysis"

    async def replay():
        files = Artifacts(tmp_path, run_id="run", readable=readable)
        layer = window.summarization(files.backend, summarize)
        attempts = []

        async def provider(req):
            final = window.prepare(req)
            attempts.append(final)
            if len(attempts) == 1:
                raise ContextOverflowError("too long")
            return ModelResponse(result=[AIMessage(content="done")])

        async def invoke(req):
            return await layer.awrap_model_call(req, provider)

        response = await window.awrap_model_call(original, invoke)
        assert len(attempts) == 2
        assert attempts[-1].messages[-1].id == "g"
        event = response.command.update["_summarization_event"]
        assert event["cutoff_message_id"] == "a"
        assert ("/conversation_history/" in event["summary_message"].text) is readable
        return event["file_path"]

    name = await replay()
    assert name == await replay()
    archive = (tmp_path / name.lstrip("/")).read_text(encoding="utf8")
    assert archive.count("history " * 650) == 1
    sent = [data for kind, data in events if kind == "context_window"]
    assert sent[1]["input_tokens"] < sent[0]["input_tokens"] and sent[1]["retry"]


@pytest.mark.asyncio
async def test_irreducible_overflow_never_resends_unchanged_input(tmp_path):
    window = make_window([])
    layer = window.summarization(
        Artifacts(tmp_path, run_id="r", readable=True).backend, unused_summary
    )
    sends = []

    async def provider(req):
        sends.append(window.prepare(req))
        raise ContextOverflowError("too long")

    async def invoke(req):
        return await layer.awrap_model_call(req, provider)

    with pytest.raises(RunStop, match="context_overflow"):
        await window.awrap_model_call(
            request(window, [HumanMessage(content="hi")]), invoke
        )
    assert len(sends) == 1


async def unused_summary(history):
    pytest.fail("only the current user message was present")


def test_summary_budget_includes_the_prompt_and_serialization():
    window = make_window([])
    history = [HumanMessage(content="begin" + "x" * 40000 + "end")]
    trimmed = window.summary_input(history)
    prompt = DEEPAGENTS_DEFAULT_SUMMARY_PROMPT.format(
        messages=get_buffer_string(trimmed, format="xml")
    )
    window.check_summary([HumanMessage(content=prompt)])
    assert "begin" in prompt and "end" in prompt
    assert len(history[0].text) > 40000
