"""Real client and service, with the HTTP transport replaced before any I/O."""

import json
from pathlib import Path

import httpx
import pytest
from langchain_core.messages import HumanMessage

from harness.context import ContextWindow
from harness.control import ModelControl
from harness.gateway import GatewayConfig, open_models
from harness.service import open_service
from harness.usage import Scope

GATEWAY = Path(__file__).resolve().parents[1] / "gateway"


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.delenv("OPENAI_PROXY", raising=False)
    monkeypatch.setenv("GATEWAY_KEY", "sk-dummy")
    monkeypatch.setenv("GATEWAY", "http://127.0.0.1:4000/v1")
    monkeypatch.setenv("GATEWAY_CONFIG", str(tmp_path / "models.json"))
    config = json.loads((GATEWAY / "models.example.json").read_text())
    config["groups"]["short"] = {
        "deployments": [
            {
                "protocol": "chat/completions",
                "max_context_tokens": 4096,
                "max_output_tokens": 500,
                "tool_calling": False,
            }
        ]
    }
    config["summary"] = "short"
    (tmp_path / "models.json").write_text(json.dumps(config))
    (tmp_path / "roles.json").write_bytes((GATEWAY / "roles.example.json").read_bytes())
    return config


def test_conservative_profiles(gateway):
    config = GatewayConfig.model_validate(gateway)
    profile = config.profiles()["lead"]
    assert profile["max_context_tokens"] == 32000
    assert profile["max_input_tokens"] == 30000
    assert profile["max_output_tokens"] == 2048
    config.groups["reserve"].fallbacks.append("short")
    with pytest.raises(ValueError, match="tool calling"):
        config.profiles()
    config.groups["reserve"].fallbacks.clear()
    config.summary = "unknown"
    with pytest.raises(ValueError, match="Unknown gateway alias"):
        config.profiles()


def reply(request, message):
    return httpx.Response(
        200,
        headers={
            "x-litellm-call-id": request.headers["x-litellm-call-id"],
            "x-litellm-model-name": "openai/mock",
            "x-litellm-model-id": "instance-1",
            "x-litellm-attempted-fallbacks": "1",
            "x-litellm-fallback-errors": "do-not-record",
        },
        json={
            "id": "chatcmpl-test",
            "created": 1,
            "model": "alias",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", **message},
                    "finish_reason": "tool_calls"
                    if "tool_calls" in message
                    else "stop",
                }
            ],
            "usage": {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9},
        },
    )


@pytest.mark.asyncio
async def test_graph_and_role_correlated_once(gateway, tmp_path, monkeypatch):
    sent = []

    async def respond(self, request):
        body = json.loads(request.content)
        sent.append((request.headers["x-litellm-call-id"], body))
        if len(sent) == 1:
            return reply(
                request,
                {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "branch",
                            "type": "function",
                            "function": {
                                "name": "delegate",
                                "arguments": json.dumps(
                                    {"role": "research", "instruction": "check"}
                                ),
                            },
                        }
                    ],
                },
            )
        return reply(request, {"content": "done"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    async with open_service(tmp_path, memory=False) as service:
        tid = service.store.thread("roles")["id"]
        rid = service.submit(tid, "delegate")["id"]
        assert (await service.wait(rid))["result"] == "done"
        calls = service.model_calls(rid)
        assert [c["alias"] for c in calls] == ["lead", "reserve", "lead"]
        assert [c["request_id"] for c in calls] == [key for key, _ in sent]
        assert [c["alias"] for c in calls] == [b["model"] for _, b in sent]
        assert calls[1]["branch"] == service.children(rid)[0]["id"]
        assert sent[-1][1]["messages"][-1]["tool_call_id"] == "branch"
        assert all(
            c["correlated"] and c["actual_model"] == "openai/mock" for c in calls
        )
        assert calls[0]["fallbacks"] == 1 and calls[0]["retries"] is None
        assert "do-not-record" not in str(calls)
        assert service.usage(rid)["tokens"] == 27


@pytest.mark.asyncio
async def test_distinct_summary_window_and_accounting(gateway, tmp_path, monkeypatch):
    bodies = []

    async def respond(self, request):
        bodies.append(json.loads(request.content))
        return reply(request, {"content": "shorter"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    async with open_service(tmp_path, memory=False) as service:
        tid = service.store.thread("summary")["id"]
        rid = service.store.begin(tid, "question")["id"]
        service.store.start(rid)
        runtime = service.runtime
        runtime.budget.bind(rid)

        def emit(kind, **fields):
            service.store.emit(rid, kind, **fields)

        control = ModelControl(
            runtime.budget,
            Scope(rid, 1),
            runtime.model,
            emit,
            summary_model=runtime.summary_model,
        )
        control.window = ContextWindow(
            runtime.model,
            emit=emit,
            output_cap=control.output_cap,
            safety_tokens=128,
            summary_model=control.summary_model,
            summary_output_cap=control.summary_output_cap,
        )
        history = [HumanMessage(content="old text " * 5000)]
        assert (
            await control.summarize(control.window.summary_input(history)) == "shorter"
        )
        (body,) = bodies
        assert body["model"] == "short" and not body.get("tools")
        assert body.get("max_completion_tokens", body.get("max_tokens")) == 500
        (call,) = service.model_calls(rid)
        assert (call["purpose"], call["alias"], call["tokens"]) == (
            "summary",
            "short",
            9,
        )
        assert call["estimate"] <= 4096
        service.store.finish(rid, "succeeded", "done", attempt=1)


@pytest.mark.asyncio
async def test_legacy_alias_does_not_retry_failed_request(
    gateway, tmp_path, monkeypatch
):
    monkeypatch.delenv("GATEWAY_CONFIG")
    monkeypatch.setenv("MODEL", "legacy")
    (tmp_path / "roles.json").write_text(
        json.dumps(
            [
                {
                    "name": "general",
                    "description": "worker",
                    "prompt": "assist",
                }
            ]
        )
    )
    sent = []

    async def respond(self, request):
        sent.append(request.headers["x-litellm-call-id"])
        return httpx.Response(401, json={"error": {"message": "denied"}})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    async with open_service(tmp_path, memory=False) as service:
        tid = service.store.thread("legacy")["id"]
        rid = service.submit(tid, "test")["id"]
        await service.wait(rid)
        (call,) = service.model_calls(rid)
        assert sent == [call["request_id"]]
        assert (call["alias"], call["failure"]) == ("legacy", "authentication")
        assert call["tokens"] is None and service.usage(rid)["unknown_usage"] == 1
    async with open_models() as bundle:
        assert bundle.summary is None
