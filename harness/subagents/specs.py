from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.runnables import Runnable, RunnableBinding, RunnableLambda
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..files import safe

Capability = Literal[
    "read_file",
    "list_files",
    "grep",
    "write_file",
    "edit_file",
    "run_python",
    "run_skill",
    "run_shell",
]
EXECUTION_TOOLS = frozenset({"run_python", "run_skill", "run_shell"})


def execution_issue(tools, pool):
    """An explicitly configured worker must have its requested execution surface."""
    if not tools.intersection(EXECUTION_TOOLS):
        return None
    if pool is None:
        return "sandbox_unavailable"
    if "run_shell" in tools and "sh" not in pool.capabilities:
        return "shell_unavailable"
    if "run_python" in tools and "python" not in pool.capabilities:
        return "python_unavailable"
    return None


class Role(BaseModel):
    """Only trusted application code/configuration can grant capabilities."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)
    name: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    description: str = Field(min_length=1, max_length=500)
    prompt: str = Field(min_length=1, max_length=4000)
    model: str = "default"
    tools: frozenset[Capability] = frozenset({"read_file", "list_files"})
    skills: bool = False
    snapshot: bool = False
    max_turns: int = Field(default=8, ge=1, le=64)
    token_limit: int | None = Field(default=None, ge=1)
    timeout: float = Field(default=75, gt=0, le=600)
    revision: str = "1"


class OutputCheck(BaseModel):
    """One public requirement on a worker-owned output."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str
    kind: Literal["exists", "non_empty", "json"]
    keys: tuple[Annotated[str, Field(min_length=1, max_length=80)], ...] = Field(
        default=(), max_length=16, description="Required top-level keys for JSON only."
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, value):
        return safe(value)

    @model_validator(mode="after")
    def check_keys(self):
        if self.keys and self.kind != "json":
            raise ValueError("Only JSON checks support keys")
        if len(set(self.keys)) != len(self.keys):
            raise ValueError("Duplicate required key")
        return self


class Assignment(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    background: bool = False
    instruction: str = Field(min_length=1, max_length=8000)
    role: str = "general"
    files: tuple[str, ...] = Field(default=(), max_length=64)
    required_outputs: tuple[str, ...] = Field(default=(), max_length=8)
    output_checks: tuple[OutputCheck, ...] = Field(default=(), max_length=8)
    context: Literal["isolated", "snapshot"] = "isolated"
    evidence: tuple[str, ...] = Field(default=(), max_length=4)

    @field_validator("files", "required_outputs")
    @classmethod
    def validate_names(cls, names):
        return tuple(dict.fromkeys(safe(name) for name in names))

    @field_validator("instruction")
    @classmethod
    def nonblank(cls, text):
        if not text.strip():
            raise ValueError("Empty assignment")
        return text

    @model_validator(mode="after")
    def validate_checks(self):
        names = {check.name for check in self.output_checks}
        if len(names) != len(self.output_checks):
            raise ValueError("Use a single check per output")
        if len(names.union(self.required_outputs)) > 8:
            raise ValueError("At most eight required outputs")
        return self

    @property
    def checks(self) -> tuple[OutputCheck, ...]:
        # A stronger check on a named required output implies existence.
        by_name = {
            name: OutputCheck(name=name, kind="exists")
            for name in self.required_outputs
        }
        by_name.update((check.name, check) for check in self.output_checks)
        return tuple(by_name.values())


class Limits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)
    parallel: int = Field(default=3, ge=1)
    waiting: int = Field(default=9, ge=0)
    per_message: int = Field(default=4, ge=1)
    per_run: int = Field(default=10, ge=1)
    queue_seconds: float = Field(default=12, gt=0)


@dataclass(frozen=True)
class Binding:
    role: Role
    model: BaseChatModel
    # A precompiled agent is trusted code and may have external side effects.
    runnable: Runnable | None = None

    @property
    def uses_sync_fallback(self) -> bool:
        """LangChain runs these two ainvoke implementations in a thread."""
        worker = self.runnable
        # with_config / bind delegate directly. Keep the original wrapper
        # for execution so its metadata and bound arguments are applied.
        while (
            isinstance(worker, RunnableBinding)
            and type(worker).ainvoke is RunnableBinding.ainvoke
        ):
            worker = worker.bound
        return worker is not None and (
            type(worker).ainvoke is Runnable.ainvoke
            or (
                isinstance(worker, RunnableLambda)
                and type(worker).ainvoke is RunnableLambda.ainvoke
                and not hasattr(worker, "afunc")
            )
        )


DEFAULT_ROLES = (
    Role(
        name="general",
        description="Independent analysis and writing files",
        prompt="Complete the assigned change or analysis. Verify your deliverables against the requested criteria and identify gaps.",
        tools={"read_file", "list_files", "grep", "write_file", "edit_file"},
        snapshot=True,
    ),
    Role(
        name="research",
        description="Read-only evidence extraction",
        prompt="Trace claims to passages in available sources. Cite locations, separate inference from observation and identify conflicting or missing evidence.",
        tools={"read_file", "list_files", "grep"},
    ),
    Role(
        name="verify",
        description="Read-only verification against explicit criteria",
        prompt="Test each stated criterion against available evidence. Distinguish failures from unverifiable claims and give concrete discrepancies.",
        tools={"read_file", "list_files", "grep"},
        snapshot=True,
    ),
)


class Registry:
    def __init__(
        self,
        default: BaseChatModel,
        roles: Iterable[Role] = DEFAULT_ROLES,
        *,
        models: Mapping[str, BaseChatModel] | None = None,
        compiled: Mapping[str, Runnable] | None = None,
    ):
        entries = {}
        models = {"default": default, **(models or {})}
        for role in roles:
            if role.name == "lead":
                raise ValueError("Worker cannot use the reserved lead role")
            if role.name in entries or role.model not in models:
                raise ValueError(
                    f"Duplicate role or unknown model: {role.name}/{role.model}"
                )
            if role.name in (compiled or {}) and role.token_limit is not None:
                raise ValueError("Opaque workers must enforce their own token budgets")
            if "run_skill" in role.tools and not role.skills:
                raise ValueError("run_skill requires skills access")
            if "grep" in role.tools and "read_file" not in role.tools:
                raise ValueError("grep requires read_file")
            if (
                "edit_file" in role.tools
                and not {"read_file", "write_file"} <= role.tools
            ):
                raise ValueError("edit_file requires read_file and write_file")
            entries[role.name] = Binding(
                role, models[role.model], (compiled or {}).get(role.name)
            )
        if not entries or set(compiled or {}) - entries.keys():
            raise ValueError("Empty registry or missing role for compiled worker")
        self.entries = MappingProxyType(entries)

    @classmethod
    def load(cls, default, path: Path, **overrides):
        from pydantic import TypeAdapter

        roles = (
            TypeAdapter(list[Role]).validate_json(path.read_bytes())
            if path.exists()
            else DEFAULT_ROLES
        )
        return cls(default, roles, **overrides)

    def describe(self, pool=None):
        return "\n".join(
            f"{name}: {b.role.description}; tools={','.join(sorted(b.role.tools)) if b.runnable is None else 'managed by worker'}; snapshot={b.role.snapshot}"
            for name, b in self.entries.items()
            if not execution_issue(b.role.tools, pool)
        )
