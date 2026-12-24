"""Trusted host policy and graph-scoped discovery over langchain-mcp-adapters."""

import asyncio
import hashlib
import json
import os
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from langchain_core.tools import BaseTool, StructuredTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools
from pydantic import BaseModel, ConfigDict, Field

from .mcp_calls import MCPNotSent, MCPOutcomeUnknown, bind_tool
from .usage import RunStop

__all__ = ["MCPNotSent", "MCPOutcomeUnknown", "ToolView", "discover", "open_tools"]


class _Policy(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    required: bool = False
    roles: dict[str, list[str]] = {"lead": ["*"]}
    session: Literal["call", "graph"] = "call"
    read_only: list[str] = []
    capabilities: dict[str, str] = {}
    resources: dict[str, list[str]] = {}
    timeout: float = Field(default=15, gt=0)
    discovery_timeout: float = Field(default=10, gt=0)


@dataclass
class ToolView:
    tools: list[BaseTool] = field(default_factory=list)
    effects: dict[str, str] = field(default_factory=dict)
    origins: dict[str, str] = field(default_factory=dict)
    capabilities: dict[str, str] = field(default_factory=dict)
    digest: str = ""


def _digest(data):
    payload = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate MCP config key")
    return result


def _read(path):
    try:
        config = json.loads(path.read_text(encoding="utf8"), object_pairs_hook=_unique)
        if not isinstance(config, dict):
            raise RunStop("mcp_configuration_invalid")
        return config
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise RunStop("mcp_configuration_invalid") from None


def _connection(config):
    transport = config["transport"]
    if transport not in {"stdio", "http", "streamable_http", "streamable-http"}:
        raise ValueError("Unsupported transport")
    # Resolve braced host references before fingerprinting and never emit credentials.
    key = "env" if transport == "stdio" else "headers"
    if config.get(key):
        config = dict(config)
        config[key] = {
            k: re.sub(r"\$\{([^}]+)\}", lambda match: os.environ[match[1]], v)
            for k, v in config[key].items()
        }
    return config


class _Server:
    def __init__(self, name, config, policy, role, resumed):
        self.name = name
        self.policy = policy
        self.allowed = set(policy.roles[role])
        self.resources = sorted(set(policy.resources.get(role, [])))
        self.stateful = policy.session == "graph"
        self.lost = self.stateful and resumed
        self.lock = asyncio.Lock()
        self.ready = asyncio.Event()
        self.stop = asyncio.Event()
        self.owner = None
        self.session = None
        self.error = None
        self.contract = None
        self.client = MultiServerMCPClient({name: config}, tool_name_prefix=True)
        self.identity = _digest([config, policy.model_dump()])

    def _select(self, tools):
        selected = {}
        prefix = self.name + "_"
        for tool in tools:
            raw = tool.name.removeprefix(prefix)
            if "*" not in self.allowed and raw not in self.allowed:
                continue
            if (
                not tool.name.startswith(prefix)
                or not raw
                or raw in selected
                or raw == "@resources/read"
            ):
                raise ValueError("Invalid or duplicate MCP name")
            selected[raw] = tool
        if self.policy.required and (
            not selected or self.allowed - {"*"} - selected.keys()
        ):
            raise ValueError("Required MCP tool missing")
        contract = _digest(
            {
                raw: [tool.name, tool.description, tool.args_schema]
                for raw, tool in selected.items()
            }
        )
        if self.contract is not None and self.contract != contract:
            raise ValueError("MCP contract changed")
        self.contract = contract
        return selected

    async def _list(self, session):
        tools = await load_mcp_tools(
            session, server_name=self.name, tool_name_prefix=True
        )
        return self._select(tools)

    async def _own(self):
        # AnyIO cancel scopes require the very same task on entry and exit.
        try:
            async with asyncio.timeout(self.policy.discovery_timeout) as timer:
                async with self.client.session(self.name) as session:
                    self.selected = await self._list(session)
                    self.session = session
                    timer.reschedule(None)
                    self.ready.set()
                    await self.stop.wait()
        except Exception as exc:  # noqa: BLE001 - isolate SDK/transport failures by server
            self.error = type(exc).__name__
        finally:
            self.lost = True
            self.session = None
            self.ready.set()

    async def load(self):
        if self.stateful and not self.lost:
            self.owner = asyncio.create_task(self._own())
            await self.ready.wait()
            if self.lost:
                raise ConnectionError
        else:
            # On resume only re-check the contract. Never reuse a fresh session
            # as if it still had the original graph's server-side state.
            async with asyncio.timeout(self.policy.discovery_timeout):
                self.selected = self._select(
                    await self.client.get_tools(server_name=self.name)
                )

        bindings = {}
        for raw, definition in sorted(self.selected.items()):
            bindings[raw] = bind_tool(self, definition)
        if self.resources:
            if "read_resource" in self.selected:
                raise ValueError("Resource tool collision")
            definition = StructuredTool(
                name=self.name + "_read_resource",
                description="Read an authorized URI using the original MCP service.",
                args_schema={
                    "type": "object",
                    "required": ["uri"],
                    "additionalProperties": False,
                    "properties": {"uri": {"type": "string", "enum": self.resources}},
                },
            )
            bindings["@resources/read"] = bind_tool(self, definition, resource=True)
        return bindings

    def invalidate(self):
        if self.stateful:
            self.lost = True
            self.stop.set()

    @asynccontextmanager
    async def connection(self):
        if self.stateful:
            async with self.lock:
                if self.lost or self.session is None:
                    raise ConnectionError
                yield self.session
        else:
            async with self.client.session(self.name) as session:
                # Check on this actual connection, including every reconnect,
                # and populate SDK output schemas for tools on later pages.
                await self._list(session)
                yield session


def _combine(groups):
    view = ToolView()
    identity = {}
    for group in groups:
        if not group:
            continue
        server, bindings = group
        identity[server.name] = [server.identity, server.contract]
        for raw, (tool, effect) in bindings.items():
            if tool.name in view.origins:
                raise ValueError(f"Duplicate MCP tool: {tool.name}")
            view.tools.append(tool)
            view.effects[tool.name] = effect
            view.origins[tool.name] = f"{server.name}/{raw}"
        for capability, raw in server.policy.capabilities.items():
            if raw in bindings:
                if capability in view.capabilities:
                    raise ValueError(f"Duplicate MCP capability: {capability}")
                view.capabilities[capability] = bindings[raw][0].name
    view.digest = _digest(identity)
    return view


@asynccontextmanager
async def open_tools(path, emit, *, role=None, resumed=False):
    """Discover a deterministic role-filtered view and own all graph sessions."""
    path = Path(path)
    configs = _read(path)
    policies = _read(path.with_name("mcp_policy.json"))
    principal = "lead" if role is None else getattr(role, "name", role)
    if role is not None and principal == "lead":
        raise RunStop("mcp_configuration_invalid")
    servers = []

    async def load(name):
        started = time.monotonic()
        raw = policies.get(name, {})
        required = isinstance(raw, dict) and raw.get("required", False) is not False
        server = None
        try:
            policy = _Policy.model_validate(raw)
            if not policy.roles.get(principal):
                return None
            if role is not None and "*" in policy.roles[principal]:
                raise ValueError("Worker MCP access requires explicit tool names")
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
                raise ValueError("Invalid MCP server name")
            config = _connection(configs[name])
            server = _Server(name, config, policy, principal, resumed)
            servers.append(server)
            bindings = await server.load()
        except Exception as exc:  # noqa: BLE001 - optional servers may fail independently
            if server:
                server.invalidate()
            emit(
                "mcp",
                server=name,
                error=(server and server.error) or type(exc).__name__,
                ms=round((time.monotonic() - started) * 1000),
            )
            if required:
                return RunStop("mcp_required_unavailable", server=name)
            return None
        meta = {"error": "SessionLost"} if server.lost else {}
        emit(
            "mcp",
            server=name,
            tools=[tool.name for tool, _ in bindings.values()],
            ms=round((time.monotonic() - started) * 1000),
            **meta,
        )
        return server, bindings

    try:
        groups = await asyncio.gather(
            *(load(name) for name in sorted(configs.keys() | policies.keys())),
            return_exceptions=True,
        )
        for group in groups:
            if isinstance(group, BaseException):
                raise group
        yield _combine(groups)
    finally:
        owners = []
        for server in servers:
            if server.owner:
                if not server.ready.is_set():
                    server.owner.cancel()
                server.invalidate()
                owners.append(server.owner)
        if owners:
            await asyncio.gather(*owners, return_exceptions=True)


async def discover(path, emit):
    """Compatibility for callers using only stateless tools."""
    async with open_tools(path, emit) as view:
        return view.tools
