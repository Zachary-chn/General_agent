"""Trusted host-side LiteLLM contracts. The Proxy alone selects deployments."""

import asyncio
import os
import re
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

import httpx
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models import BaseChatModel
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .models import make_model

Alias = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")]


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Deployment(_Config):
    protocol: Literal["chat/completions"]
    tool_calling: bool
    max_context_tokens: int = Field(gt=0)
    max_input_tokens: int | None = Field(None, gt=0)
    max_output_tokens: int = Field(gt=0)

    @model_validator(mode="after")
    def limits(self):
        if self.max_output_tokens >= self.max_context_tokens:
            raise ValueError("The output cap must leave space for input")
        return self


class ModelGroup(_Config):
    deployments: list[Deployment] = Field(min_length=1)
    fallbacks: list[Alias] = Field(default_factory=list)


class GatewayConfig(_Config):
    lead: Alias
    summary: Alias | None = None
    groups: dict[Alias, ModelGroup]

    def profiles(self):
        """Conservative intersection, including every reachable fallback."""
        profiles = {}

        def resolve(alias, path=()):
            if alias in profiles:
                return profiles[alias]
            if alias in path:
                raise ValueError(f"Cyclic gateway fallback: {alias}")
            if alias not in self.groups:
                raise ValueError(f"Unknown gateway alias: {alias}")
            group = self.groups[alias]
            targets = [d.model_dump() for d in group.deployments]
            targets.extend(resolve(name, (*path, alias)) for name in group.fallbacks)
            profiles[alias] = {
                "protocol": "chat/completions",
                "tool_calling": all(t["tool_calling"] for t in targets),
                "max_context_tokens": min(t["max_context_tokens"] for t in targets),
                "max_input_tokens": min(
                    t["max_input_tokens"] or t["max_context_tokens"] for t in targets
                ),
                "max_output_tokens": min(t["max_output_tokens"] for t in targets),
            }
            return profiles[alias]

        if "default" in self.groups:
            raise ValueError("default is reserved for the role registry")
        if not resolve(self.lead)["tool_calling"]:
            raise ValueError("Every lead deployment must support tool calling")
        if self.summary is not None:
            resolve(self.summary)
        for alias in self.groups:
            resolve(alias)
        return profiles


def model_alias(model):
    return getattr(model, "model_name", None) or model._llm_type


def model_profile(model):
    """Merge host limits without exposing nonstandard fields to LangChain."""
    metadata = getattr(model, "metadata", None) or {}
    return {
        **(getattr(model, "profile", None) or {}),
        **metadata.get("relay_gateway", {}),
    }


def model_contract(model, summary_model=None, *, tools):
    """Export only static capability fields used by this specific graph."""

    def contract(client):
        profile = model_profile(client)
        return {
            "alias": model_alias(client),
            "provider": client._llm_type,
            "protocol": profile.get("protocol"),
            "tool_calling": profile.get("tool_calling"),
            "max_input_tokens": profile.get("max_input_tokens"),
            "max_context_tokens": profile.get("max_context_tokens"),
            "max_output_tokens": profile.get("max_output_tokens"),
            "max_tokens": getattr(client, "max_tokens", None),
        }

    graph = contract(model)
    if tools and graph["tool_calling"] is False:
        raise ValueError(f"Model does not support tool calling: {graph['alias']}")
    return {
        "model": graph,
        "summary": contract(summary_model if summary_model is not None else model),
    }


@dataclass(frozen=True)
class ModelBundle:
    lead: BaseChatModel
    models: dict[str, BaseChatModel] = field(default_factory=dict)
    summary: BaseChatModel | None = None


# Hooks are attached only to HTTP clients owned by this service. ContextVar
# isolates parallel branches without placing HTTP headers in LangGraph state.
_current = ContextVar("gateway_request", default=None)


@contextmanager
def observe_request(request_id):
    details = {}
    token = _current.set((request_id, details))
    try:
        yield details
    finally:
        _current.reset(token)


async def _correlate(request):
    current = _current.get()
    if current:
        request.headers["x-litellm-call-id"] = current[0]


async def _observe(response):
    current = _current.get()
    if not current:
        return
    ident, details = current
    headers = response.headers
    details["http_status"] = response.status_code
    if "x-litellm-call-id" in headers:
        details["correlated"] = headers["x-litellm-call-id"] == ident
        if not details["correlated"]:
            return
    for key, suffix in (("deployment_id", "model-id"), ("actual_model", "model-name")):
        value = headers.get("x-litellm-" + suffix, "")
        if re.fullmatch(r"[A-Za-z0-9_./:-]{1,160}", value) and value != "None":
            details[key] = value
    for key in ("retries", "fallbacks"):
        value = headers.get("x-litellm-attempted-" + key, "")
        if re.fullmatch(r"[0-9]{1,6}", value):
            details[key] = int(value)


def failure_category(exc, details):
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, ContextOverflowError):
        return "context_overflow"
    status = details.get("http_status") or getattr(exc, "status_code", None)
    if status in (401, 403):
        return "authentication"
    if status == 429:
        return "rate_limit"
    if status in (408, 504) or isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(status, int) and status >= 500:
        return "upstream"
    if isinstance(status, int) and status >= 400:
        return "invalid_request"
    if type(exc).__name__ == "APITimeoutError":
        return "timeout"
    if type(exc).__name__ == "APIConnectionError" or isinstance(
        exc, httpx.NetworkError
    ):
        return "connection"
    return "client"


@asynccontextmanager
async def open_models(model=None):
    """Explicit injection wins. No network client is needed in offline mode."""
    if model is not None:
        yield ModelBundle(model)
        return
    path = os.getenv("GATEWAY_CONFIG")
    if not path and os.getenv("MODEL", "offline") == "offline":
        yield ModelBundle(make_model())
        return
    config = (
        GatewayConfig.model_validate_json(Path(path).read_bytes()) if path else None
    )
    profiles = config.profiles() if config else {}
    hooks = {"request": [_correlate], "response": [_observe]}
    with httpx.Client() as sync_client:
        async with httpx.AsyncClient(event_hooks=hooks) as client:
            if config is None:
                lead = make_model(http_client=sync_client, http_async_client=client)
                yield ModelBundle(lead, {model_alias(lead): lead})
                return
            from langchain_openai import ChatOpenAI

            models = {
                alias: ChatOpenAI(
                    model=alias,
                    base_url=os.getenv("GATEWAY", "http://127.0.0.1:4000/v1"),
                    api_key=os.environ["GATEWAY_KEY"],
                    temperature=0,
                    max_retries=0,
                    max_tokens=profile["max_output_tokens"],
                    timeout=60,
                    profile={
                        key: profile[key]
                        for key in (
                            "tool_calling",
                            "max_input_tokens",
                            "max_output_tokens",
                        )
                    },
                    metadata={
                        "relay_gateway": {
                            "protocol": profile["protocol"],
                            "max_context_tokens": profile["max_context_tokens"],
                        }
                    },
                    use_responses_api=False,
                    stream_usage=False,
                    http_client=sync_client,
                    http_async_client=client,
                )
                for alias, profile in profiles.items()
            }
            yield ModelBundle(models[config.lead], models, models.get(config.summary))
