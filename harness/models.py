import json
import os
from uuid import uuid4

from langchain_core.language_models import BaseChatModel, ModelProfile
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

_JSON_TOOLS = {
    "/python-json": "run_python",
    "/skill-json": "run_skill",
    "/shell-json": "run_shell",
    "/grep-json": "grep",
    "/edit-json": "edit_file",
}


class Offline(BaseChatModel):
    """Small command interpreter for deterministic, network-free integration runs."""

    profile: ModelProfile | None = Field(
        default_factory=lambda: {"max_input_tokens": 32000}, exclude=True
    )

    @property
    def _llm_type(self):
        return "offline-commands"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        human = next(
            (
                i
                for i in reversed(range(len(messages)))
                if isinstance(messages[i], HumanMessage)
            ),
            None,
        )
        text = messages[human].text.strip() if human is not None else ""
        outputs = [
            m for m in messages[(human or 0) + 1 :] if isinstance(m, ToolMessage)
        ]
        calls = []

        def call(tool_name, **args):
            calls.append({"name": tool_name, "args": args, "id": uuid4().hex})

        answer = ""
        command, _, arg = text.partition(" ")
        if command == "/parallel" and not any(o.name == "delegate" for o in outputs):
            tasks = [task.strip() for task in arg.split("|")[:6]]
            if "/list" in tasks and not outputs:
                call("list_files")
            else:
                for task in tasks:
                    op, _, params = task.partition(" ")
                    files = []
                    if op == "/list" and outputs and outputs[0].text:
                        files = json.loads(outputs[0].text)
                    elif op in ("/read", "/copy", "/lookup") and params:
                        files = [params.split()[0]]
                    call("delegate", instruction=task, files=files)
        elif outputs:
            if command == "/lookup":
                if len(outputs) == 1:
                    call("read_file", name=outputs[0].text.partition("=")[2].strip())
                else:
                    answer = outputs[-1].text.split()[-1]
            elif (
                command == "/copy"
                and outputs[-1].name == "read_file"
                and outputs[-1].status == "success"
            ):
                if len(outputs[-1].text) == 4000 and len(outputs) < 6:
                    call("read_file", name=arg.split()[0], offset=4000 * len(outputs))
                elif len(outputs[-1].text) == 4000:
                    answer = "离线复制仅支持少于 24000 字符的文本，未写入。"
                else:
                    call(
                        "write_file",
                        name=arg.split()[1],
                        content="".join(m.text for m in outputs),
                    )
            else:
                answer = "\n".join(m.text for m in outputs) or "完成"
        elif command == "/list":
            call("list_files", **({"pattern": arg} if arg else {}))
        elif command == "/grep" and arg:
            call("grep", query=arg)
        elif command == "/copy" and len(arg.split()) != 2:
            answer = "用法 /copy 源文件 目标文件"
        elif command in ("/read", "/copy", "/lookup") and arg:
            call("read_file", name=arg.split()[0])
        elif command == "/write" and " " in arg:
            name, content = arg.split(" ", 1)
            call("write_file", name=name, content=content)
        elif command in _JSON_TOOLS:
            try:
                payload = json.loads(arg)
                if not isinstance(payload, dict) or "tool_name" in payload:
                    raise ValueError
            except ValueError:
                answer = "请提供工具参数 JSON 对象。"
            else:
                call(_JSON_TOOLS[command], **payload)
        elif command == "/shell" and arg:
            call("run_shell", command=arg)
        elif command == "/python":
            call("run_python", code=arg)
        elif command == "/skill" and arg:
            path, *argv = arg.split()
            call("run_skill", path=path, args=argv)
        elif command == "/recall":
            data = messages[0].text.partition("<facts>")[2].partition("</facts>")[0]
            answer = json.loads(data or "{}").get(arg, "未找到")
        elif text.startswith(("记住", "忘记", "remember", "forget")):
            answer = "已提交记忆处理。"
        else:
            answer = "离线模式支持 /list、/read 文件、/write 文件 内容、/copy 源 目标、/parallel /list | /read 文件 和 /recall 键。"
        return ChatResult(
            generations=[
                ChatGeneration(message=AIMessage(content=answer, tool_calls=calls))
            ]
        )


def make_model(*, http_client=None, http_async_client=None):
    window = int(os.getenv("CONTEXT_TOKENS", "32000"))
    if window < 4096:
        raise ValueError("CONTEXT_TOKENS must be >=4096")
    profile = {"max_input_tokens": window}
    if os.getenv("MODEL", "offline") == "offline":
        return Offline(profile=profile)
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(
        model=os.environ["MODEL"],
        base_url=os.getenv("GATEWAY", "http://127.0.0.1:4000/v1"),
        api_key=os.environ["GATEWAY_KEY"],
        temperature=0,
        max_retries=0,
        timeout=60,
        http_client=http_client,
        http_async_client=http_async_client,
        use_responses_api=False,
        stream_usage=False,
        profile=profile,
    )
