"""Validate the actual graph inputs and pin their static contract to each branch."""

import hashlib
import json
from dataclasses import dataclass, field
from typing import get_args, get_origin, get_type_hints

from langchain.agents.middleware import AgentState
from langchain_core.tools import BaseTool

from .control import RunStop
from .gateway import model_contract
from .operations import tool_effect
from .subagents.specs import Capability, Role

_RESERVED = set(get_args(Capability)) | {
    "delegate",
    "background_task",
    "read_output",
    "memory_search",
    "memory_write",
}


def _json(value):
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _annotation(value):
    """Describe a state annotation without repr addresses of reducers or metadata."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    origin = get_origin(value)
    if origin is not None:
        return [_annotation(origin), *map(_annotation, get_args(value))]
    if hasattr(value, "__qualname__"):
        return f"{value.__module__}.{value.__qualname__}"
    if hasattr(value, "input") and hasattr(value, "output"):
        return [_annotation(type(value)), value.input, value.output]
    return [_annotation(type(value)), getattr(value, "__name__", None)]


def _middleware_contract(middleware):
    # LangChain merges schemas in order and would silently replace earlier fields.
    fields = get_type_hints(AgentState, include_extras=True)
    stack = {}
    for component in middleware:
        if component.name in stack:
            raise ValueError(f"Duplicate middleware: {component.name}")
        if getattr(component, "tools", None):
            # create_agent appends these even when the explicit tool list is empty.
            raise ValueError(f"Unplanned middleware tools: {component.name}")
        stack[component.name] = _annotation(type(component))
        for key, hint in get_type_hints(
            component.state_schema, include_extras=True
        ).items():
            if key in fields and fields[key] != hint:
                raise ValueError(f"Conflicting state field or reducer: {key}")
            fields[key] = hint
    return {
        "middleware": list(stack),
        "implementations": _digest(stack),
        "state": _digest({key: _annotation(hint) for key, hint in fields.items()}),
    }


def _tool_contract(tools, remote, role, remote_effects, origins):
    # Check object identity: a same-named replacement must not inherit provenance.
    remote_ids = {id(tool) for tool in remote}
    if not remote_ids.issubset(map(id, tools)):
        raise ValueError("Remote tool missing from graph")
    if not set(remote_effects).issubset(t.name for t in remote) or set(
        remote_effects.values()
    ) - {"read", "external"}:
        raise ValueError("Invalid remote policy")
    names = set()
    entries = []
    for tool in tools:
        name = tool.name
        if not name or name in names:
            raise ValueError(f"Duplicate or empty tool name: {name}")
        names.add(name)
        is_remote = id(tool) in remote_ids
        if is_remote and name in _RESERVED:
            raise ValueError(f"Reserved remote tool name: {name}")
        if role and name not in (remote_effects if is_remote else role.tools):
            raise ValueError(f"Unauthorized worker tool: {name}")
        effect = remote_effects.get(name, tool_effect(name))
        source = "mcp" if is_remote else "p2" if effect == "p2" else "local"
        schema = tool.tool_call_schema
        if not isinstance(schema, dict):
            schema = schema.model_json_schema()
        entries.append(
            {
                "id": f"{source}/{name}",
                "name": name,
                "source": source,
                **({"origin": origins[name]} if is_remote and name in origins else {}),
                "schema": _digest(schema),
                "effect": effect,
            }
        )
    if role and role.tools - names:
        raise ValueError(f"Missing worker tools: {sorted(role.tools - names)}")
    return entries


@dataclass(frozen=True)
class AssemblyPlan:
    fingerprint: str
    _manifest: str = field(repr=False)
    _tools: tuple[BaseTool, ...] = field(repr=False, compare=False)

    @property
    def tools(self):
        return list(self._tools)

    def as_dict(self):
        return {"fingerprint": self.fingerprint, **json.loads(self._manifest)}


def plan_agent(
    *,
    model,
    role: Role | None,
    tools: list,
    remote: list,
    middleware: list,
    prompt: str,
    policy: dict,
    remote_effects=None,
    origins=None,
    summary_model=None,
) -> AssemblyPlan:
    """Only static instructions and policy belong here, never per-turn injections."""
    identity = getattr(model, "model_name", None) or model._llm_type
    window = (getattr(model, "profile", None) or {}).get("max_input_tokens")
    manifest = {
        "version": 2,
        "role": role.name if role else "lead",
        "revision": role.revision if role else "1",
        "role_digest": _digest(dict(role.model_dump(), tools=sorted(role.tools)))
        if role
        else None,
        "model": identity,
        "gateway": model_contract(model, summary_model, tools=tools),
        "provider": model._llm_type,
        "window": window,
        "window_source": "profile" if window else "unknown",
        "prompt_digest": _digest(prompt),
        "policy_digest": _digest(policy),
        "tools": _tool_contract(
            tools, remote, role, remote_effects or {}, origins or {}
        ),
        **_middleware_contract(middleware),
    }
    return AssemblyPlan(_digest(manifest), _json(manifest), tuple(tools))


def _ensure_plans(db):
    db.execute("""
            CREATE TABLE IF NOT EXISTS assembly_plans(
                run TEXT NOT NULL REFERENCES runs, branch TEXT NOT NULL,
                fingerprint TEXT NOT NULL, manifest TEXT NOT NULL,
                PRIMARY KEY(run, branch))
        """)


def has_plan(store, rid, branch):
    """A cancelled queue entry may have an attempt but no graph or snapshot yet."""
    _ensure_plans(store.db)
    return (
        store.db.execute(
            "SELECT 1 FROM assembly_plans WHERE run=? AND branch=?", (rid, branch or "")
        ).fetchone()
        is not None
    )


def bind_plan(store, run: dict, branch: str | None, plan: AssemblyPlan):
    """Pin once across attempts. A detached worker can bind without a live lead."""
    key = run["id"], branch or ""
    with store.db as db:
        _ensure_plans(db)
        added = db.execute(
            """INSERT INTO assembly_plans(run,branch,fingerprint,manifest)
               VALUES(?,?,?,?) ON CONFLICT(run,branch) DO NOTHING""",
            (*key, plan.fingerprint, _json(plan.as_dict())),
        )
        if added.rowcount:
            return
        previous = db.execute(
            "SELECT fingerprint FROM assembly_plans WHERE run=? AND branch=?", key
        ).fetchone()[0]
        if previous != plan.fingerprint:
            raise RunStop(
                "configuration_changed",
                branch=branch,
                expected=previous,
                actual=plan.fingerprint,
            )
