"""Role-specific, read-only skill catalog over one verified root-run snapshot."""

from dataclasses import dataclass

from deepagents.backends.state import StateBackend
from deepagents.middleware.skills import SkillsMiddleware, SkillsState
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from .skill_snapshot import (
    SkillSnapshot,
    _metadata,
    digest,
    pin_skills,
    release_skills,
    sha,
)

__all__ = ["SkillScript", "SkillSnapshot", "SkillView", "pin_skills", "release_skills"]


@dataclass(frozen=True)
class SkillScript:
    code: bytes
    image: str
    digest: str


def _canonical(path):
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError("技能路径无效")
    return path if path.startswith("/skills/") else "/skills" + path


class SkillView:
    def __init__(self, snapshot, role, enabled, tools, images, capabilities):
        self._files = {}
        self._scripts = {}
        self._index = {}
        diagnostics = list(snapshot.diagnostics)
        if enabled and "read_file" in tools:
            for name, (source, files) in snapshot.entries.items():
                rule = snapshot.settings.binding(name)
                if rule.roles is not None and role not in rule.roles:
                    diagnostics.append({"skill": name, "reason": "unauthorized_role"})
                    continue
                meta, restricted = _metadata(name, files["SKILL.md"])
                permitted = tools
                if restricted:
                    permitted = tools.intersection(meta["allowed_tools"])
                mapped = {
                    key: capabilities.get(key, key)
                    for key in (*rule.required, *rule.optional)
                    if capabilities.get(key, key) in permitted
                }
                missing = set(rule.required).difference(mapped)
                if missing:
                    diagnostics.append(
                        {
                            "skill": name,
                            "reason": "missing_tools",
                            "missing": sorted(missing),
                        }
                    )
                    continue
                conditions = [
                    key if key == actual else f"{key}={actual}"
                    for key, actual in mapped.items()
                ]
                base = f"/skills/{name}/"
                runnable = []
                for entry, image in rule.scripts.items():
                    if (
                        source != rule.source
                        or "run_skill" not in permitted
                        or image not in images
                        or entry not in files
                    ):
                        diagnostics.append(
                            {
                                "skill": name,
                                "reason": "script_unavailable",
                                "entry": entry,
                            }
                        )
                        continue
                    code = files[entry]
                    self._scripts[base + entry] = SkillScript(code, image, sha(code))
                    runnable.append(entry)
                if rule.execution_required and not runnable:
                    continue
                if runnable:
                    conditions.append("run_skill=" + ",".join(runnable))
                    if name == "data-analysis":
                        conditions.append(
                            "CSV" + (", XLSX" if "openpyxl" in images else "")
                        )
                        if "duckdb" in images:
                            conditions.append("DuckDB")
                elif rule.scripts:
                    conditions.append("仅说明，脚本不可用")
                if restricted:
                    conditions.append("允许工具=" + ", ".join(sorted(permitted)))
                if meta["compatibility"]:
                    conditions.append(meta["compatibility"])
                line = " ".join(meta["description"].split())
                if conditions:
                    line += " (" + " / ".join(conditions) + ")"
                self._index[name] = f"- {name} — {line}"
                for path, content in files.items():
                    if path == "SKILL.md" or path.startswith(
                        ("references/", "assets/")
                    ):
                        self._files[base + path] = content

        self.diagnostics = tuple(diagnostics)
        self.has_scripts = bool(self._scripts)
        self.digest = digest(
            [snapshot.digest, role, enabled, self._index, sorted(self._scripts)]
        )
        self.index = "\n".join(self._index.values())
        if self.index:
            self._files["/skills/index"] = self.index.encode()

    def read(self, name: str, offset=0, length=4000) -> str:
        if (
            type(offset) is not int
            or type(length) is not int
            or offset < 0
            or not 1 <= length <= 8000
        ):
            raise ValueError("分页参数无效")
        data = self._files.get(_canonical(name))
        if data is None or b"\0" in data:
            raise ValueError("技能资源不可用")
        try:
            return data.decode("utf-8-sig")[offset : offset + length]
        except UnicodeDecodeError as exc:
            raise ValueError("只支持 UTF-8 文本资源") from exc

    def script(self, path: str) -> SkillScript:
        if path not in self._scripts:
            raise ValueError("技能入口未授权或执行环境不可用")
        return self._scripts[path]

    def middleware(self, window):
        return _Catalog(self, window)


def _last_read(messages, entries):
    """Only a paired, successful read in this turn can prioritize a skill."""
    reads, latest = {}, None
    for message in messages:
        if isinstance(message, HumanMessage):
            reads, latest = {}, None
        elif isinstance(message, AIMessage):
            reads = {
                call["id"]: call["args"].get("name")
                for call in message.tool_calls
                if call["name"] == "read_file"
            }
        elif isinstance(message, ToolMessage) and message.status == "success":
            path = reads.pop(message.tool_call_id, None)
            if isinstance(path, str) and path.startswith("/"):
                path = _canonical(path)
                name = path.split("/")[2]
                if name in entries and path == f"/skills/{name}/SKILL.md":
                    latest = name
    return latest


class _Prompt(SkillsMiddleware):
    def __init__(self, text):
        super().__init__(
            backend=StateBackend(),
            sources=[],
            system_prompt="{skills_locations}{skills_list}{skills_load_warnings}",
        )
        self.text = text

    def format_skills_list(self, skills):
        return self.text


class _Catalog(AgentMiddleware):
    state_schema = SkillsState

    def __init__(self, view, window):
        self.view = view
        self.window = window

    async def abefore_agent(self, state, runtime):
        # The graph's bound view is authoritative even on replay. No body,
        # resource or injected tool registration belongs in graph state.
        return {
            "skills_metadata": [
                {"name": name, "description": line, "path": f"/skills/{name}/SKILL.md"}
                for name, line in self.view._index.items()
            ],
            "skills_load_errors": [],
        }

    def modify_request(self, request):
        entries = self.view._index
        if not entries:
            return request
        header = 'Skills — read_file(name="/skills/<name>/SKILL.md", offset=0, length=4000)\n'
        fallback = (
            f'{len(entries)} skills, full list via read_file(name="/skills/index", '
            "offset=0, length=4000). Continue by character offset."
        )
        latest = _last_read(request.messages, entries)
        full = header + self.view.index
        short = header + fallback + "\n" + ", ".join(entries)
        if latest:
            short += "\n" + entries[latest]
        free = self.window.available(request)
        allowance = min(1500, free // 4)
        for text in (full, short, header + fallback):
            if len(text) > allowance * 5:
                continue
            candidate = _Prompt(text).modify_request(request)
            if free - self.window.available(candidate) <= allowance:
                return candidate
        # Retain a single discovery path when history is about to be summarized.
        return _Prompt(fallback).modify_request(request)

    async def awrap_model_call(self, request, handler):
        return await handler(self.modify_request(request))
