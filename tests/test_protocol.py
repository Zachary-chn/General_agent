import json

import httpx
import pytest
from langchain_openai import ChatOpenAI

from harness.service import open_service


@pytest.mark.asyncio
async def test_openai_protocol_injection_and_accounting(tmp_path, monkeypatch):
    monkeypatch.delenv("SANDBOX", raising=False)
    requests = []

    async def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        first = len(requests) == 1
        reply = {"role": "assistant", "content": "ready"}
        if first:
            reply.update(
                content=None,
                tool_calls=[
                    {
                        "type": "function",
                        "id": "call-1",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps({"name": "hello", "content": "ok"}),
                        },
                    }
                ],
            )
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "created": 1,
                "model": "lead",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": reply,
                        "finish_reason": "tool_calls" if first else "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 3,
                    "completion_tokens": 2,
                    "total_tokens": 5,
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = ChatOpenAI(
            model="lead",
            api_key="sk-local",
            base_url="http://127.0.0.1:4000/v1",
            http_async_client=client,
            max_retries=0,
            profile={"max_input_tokens": 32000},
        )
        async with open_service(tmp_path, model) as s:
            tid = s.store.thread("contract")["id"]
            run = await s.wait(s.submit(tid, "Produce hello")["id"])
            assert run["result"] == "ready"
            assert "table-check" in str(requests[0]["messages"][0])
            names = {tool["function"]["name"] for tool in requests[0]["tools"]}
            assert {"list_files", "grep", "edit_file"} <= names
            assert not {"run_shell", "run_python", "run_skill"} & names
            assert "run_shell" not in str(requests[0]["messages"][0])
            assert "先看输入，再决定怎么算" not in str(requests[0])
            assert "quoted multi-line fields" not in str(requests[0])
            assert requests[1]["messages"][-1]["tool_call_id"] == "call-1"
            assert s.workspace(tid).read("hello") == "ok"
            assert (
                sum(
                    e["payload"]["usage"]["total_tokens"]
                    for e in s.store.events(run["id"])
                    if e["kind"] == "model"
                )
                == 10
            )
