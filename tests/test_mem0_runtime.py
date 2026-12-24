"""Real AsyncMemory, persistence and graph. Only model transports are local doubles."""

import json

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from harness.models import Offline
from harness.service import open_service


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.setenv("MEM0_TELEMETRY", "False")
    monkeypatch.setenv("MEM0_DIR", str(tmp_path / "settings"))
    # No real credentials or external endpoints, even on a developer machine.
    provider = {"api_key": "offline", "openai_base_url": "http://127.0.0.1:1/v1"}
    return {
        "embedder": {"provider": "openai", "config": {**provider, "embedding_dims": 4}},
        "llm": {"provider": "openai", "config": {**provider, "model": "offline"}},
    }


def local_models(service, monkeypatch):
    engine = service.memory.engine
    monkeypatch.setattr(
        engine.embedding_model, "embed", lambda *a, **kw: [1.0, 0.0, 0.0, 0.0]
    )

    def extract(*args, **kwargs):
        # Mem0 2.2.1 additive extraction response contract
        return json.dumps({"memory": [{"text": "用户喜欢现金流量表"}]})

    monkeypatch.setattr(engine.llm, "generate_response", extract)
    return engine


async def turn(service, prompt):
    thread = service.store.thread("memory")["id"]
    rid = service.submit(thread, prompt)["id"]
    result = await service.wait(rid)
    assert result["status"] == "succeeded", result
    await service.memory.drain()
    return result


@pytest.mark.asyncio
async def test_mem0_passive_recall_restart_and_scope(tmp_path, config, monkeypatch):
    async with open_service(
        tmp_path, Offline(), mem0_config=config, memory_scope="A"
    ) as service:
        local_models(service, monkeypatch)
        first = await turn(service, "我做财务分析时喜欢现金流量表。")
        (receipt,) = service.memory.receipts(first["id"])
        assert receipt["status"] == "completed", receipt
        refs = await service.memory.recall({"prompt": "看什么报表"})
        assert [ref["content"] for ref in refs] == ["用户喜欢现金流量表"]
    async with open_service(
        tmp_path, Offline(), mem0_config=config, memory_scope="B"
    ) as service:
        local_models(service, monkeypatch)
        assert await service.memory.recall({"prompt": "看什么报表"}) == []
    async with open_service(
        tmp_path, Offline(), mem0_config=config, memory_scope="A"
    ) as service:
        local_models(service, monkeypatch)
        assert await service.memory.revalidate(refs) == refs


@pytest.mark.asyncio
async def test_mem0_active_write_revision_injection_and_forget(
    tmp_path, config, monkeypatch
):
    class Lead(Offline):
        def _generate(self, messages, *args, **kwargs):
            last = messages[-1]
            if isinstance(last, ToolMessage):
                msg = AIMessage(content=json.loads(last.text)["status"])
            elif last.text.startswith("记住"):
                msg = AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "memory_write",
                            "id": "save",
                            "args": {
                                "action": "remember",
                                "key": "语言",
                                "value": "中文",
                                "evidence": "记住：语言=中文",
                            },
                        }
                    ],
                )
            else:
                return super()._generate(messages, *args, **kwargs)
            return ChatResult(generations=[ChatGeneration(message=msg)])

    async with open_service(tmp_path, Lead(), mem0_config=config) as service:
        local_models(service, monkeypatch)
        result = await turn(service, "记住：语言=中文")
        assert result["result"] == "completed"
        assert len(service.memory.receipts(result["id"])) == 1
        initial = await service.memory.recall({"prompt": "语言"})
        assert initial[0]["content"] == "中文"
        await turn(service, "remember:语言=英文")
        assert not await service.memory.revalidate(initial)
        assert (await turn(service, "/recall 语言"))["result"] == "英文"
        await turn(service, "忘记：语言")
        assert (await turn(service, "/recall 语言"))["result"] == "未找到"
