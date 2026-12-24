"""Send MCP requests with a conservative write boundary and durable text results."""

import asyncio
import json

import anyio
import httpx
from jsonschema.exceptions import ValidationError
from jsonschema.validators import validator_for
from langchain_core.tools import StructuredTool, ToolException
from mcp import types
from mcp.shared.exceptions import McpError
from pydantic import AnyUrl
from referencing import Registry
from referencing.exceptions import Unresolvable


class MCPOutcomeUnknown(Exception):
    """The SDK accepted a possibly effectful call, but there is no usable receipt."""


class MCPNotSent(asyncio.CancelledError):
    """Cancellation before entering the SDK's tools/call."""


def _json(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _duplicate(text, structured):
    if structured == {"result": text}:
        return True
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return False
    # FastMCP wraps scalar outputs in a single 'result' field.
    return parsed == structured or structured == {"result": parsed}


def _project(result):
    """Keep data in message content. URL-bearing blocks must never trigger fetches."""
    if isinstance(result, types.ReadResourceResult):
        return _json(
            [
                r.model_dump(mode="json", include={"uri", "mimeType", "text", "blob"})
                for r in result.contents
            ]
        )
    structured = result.structuredContent
    blocks = []
    for block in result.content:
        if isinstance(block, types.TextContent):
            if structured is None or not _duplicate(block.text, structured):
                blocks.append(block.text)
        elif isinstance(block, types.ResourceLink):
            blocks.append(
                {"uri": str(block.uri), "name": block.name, "mimeType": block.mimeType}
            )
        elif isinstance(block, types.EmbeddedResource):
            blocks.append(
                block.resource.model_dump(
                    mode="json", include={"uri", "mimeType", "text", "blob"}
                )
            )
        else:
            blocks.append(
                block.model_dump(mode="json", include={"type", "mimeType", "data"})
            )
    if structured is not None:
        return _json(
            {"structuredContent": structured, **({"content": blocks} if blocks else {})}
        )
    if len(blocks) == 1 and isinstance(blocks[0], str):
        return blocks[0]
    return _json(blocks)


def _disconnected(exc):
    if isinstance(exc, BaseExceptionGroup):
        return any(_disconnected(item) for item in exc.exceptions)
    if isinstance(exc, McpError):
        return exc.error.code in (types.CONNECTION_CLOSED, 408)
    return isinstance(
        exc,
        (
            OSError,
            EOFError,
            httpx.TransportError,
            anyio.EndOfStream,
            anyio.BrokenResourceError,
            anyio.ClosedResourceError,
        ),
    )


class _Tool(StructuredTool):
    # The standard implementation consumes 'config' and 'run_manager' as Python
    # parameters. Both are valid properties in a remote JSON Schema.
    async def _arun(self, /, **kwargs):
        return await self.coroutine(**kwargs)


def bind_tool(server, definition, *, resource=False):
    schema = definition.args_schema
    validator_type = validator_for(schema)
    validator_type.check_schema(schema)
    validator = validator_type(schema, registry=Registry())
    raw = definition.name.removeprefix(server.name + "_")
    read = resource or raw in server.policy.read_only

    async def call(**arguments):
        try:
            validator.validate(arguments)
            _json(arguments).encode()
            uri = AnyUrl(arguments["uri"]) if resource else None
        except (
            ValueError,
            TypeError,
            KeyError,
            ValidationError,
            Unresolvable,
            RecursionError,
        ):
            raise ToolException("MCP 参数错误，请按工具定义提供参数。") from None

        for attempt in range(2):
            sent = False
            result = None
            try:
                async with asyncio.timeout(server.policy.timeout):
                    async with server.connection() as session:
                        sent = True
                        try:
                            if resource:
                                result = await session.read_resource(uri)
                            else:
                                result = await session.call_tool(raw, arguments)
                        except McpError as exc:
                            if exc.error.code not in (
                                types.INVALID_PARAMS,
                                types.METHOD_NOT_FOUND,
                            ):
                                raise
                            result = types.CallToolResult(
                                isError=True,
                                content=[
                                    types.TextContent(
                                        type="text", text="MCP 请求被拒绝。"
                                    )
                                ],
                            )
                if result is None:
                    # Some SDK contexts can suppress a disconnect.
                    raise ConnectionError
            except asyncio.CancelledError:
                if not sent:
                    raise MCPNotSent from None
                server.invalidate()
                raise
            except Exception as exc:  # noqa: BLE001 - all transport failures need a send decision
                if sent:
                    server.invalidate()
                if result is not None:
                    # A confirmed response survives failure during context teardown.
                    break
                if read and not server.stateful and attempt == 0 and _disconnected(exc):
                    continue
                if not sent:
                    if server.lost:
                        raise ToolException(
                            "MCP 会话已丢失，请在新任务中重建。"
                        ) from None
                    raise ToolException(
                        "MCP 请求未发送，连接不可用或契约已变更。"
                    ) from None
                if read:
                    reason = "会话已丢失" if server.stateful else "读取失败"
                    raise ToolException("MCP " + reason + "。") from None
                raise MCPOutcomeUnknown from None
            break

        try:
            content = _project(result)
            content.encode()
        except (ValueError, TypeError, AttributeError, RecursionError):
            if read or getattr(result, "isError", False):
                raise ToolException("MCP 结果解码失败。") from None
            raise MCPOutcomeUnknown from None
        if getattr(result, "isError", False):
            raise ToolException(content or "MCP 工具返回错误。")
        return content

    tool = _Tool(
        name=definition.name,
        description=definition.description,
        args_schema=schema,
        coroutine=call,
        handle_tool_error=True,
    )
    return tool, "read" if read else "external"
