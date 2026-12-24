"""Root-run skill snapshots. Only trusted host directories participate in discovery."""

import hashlib
import json
import sqlite3
import stat
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

import yaml
from deepagents.middleware.skills import (
    _FRONTMATTER_PATTERN,
    _parse_skill_metadata,
    _validate_skill_name,
)
from pydantic import BaseModel, ConfigDict

from .files import MAX_FILE, safe
from .usage import RunStop


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    source: str = "builtin"
    roles: tuple[str, ...] | None = None
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    scripts: dict[str, str] = {}
    execution_required: bool = False


_DEFAULTS = {
    "academic-paper-review": Binding(
        optional=("web_search", "web_fetch", "read_pdf", "write_file")
    ),
    "table-check": Binding(scripts={"scripts/check.py": "python"}),
    "data-analysis": Binding(
        scripts={"scripts/analyze.py": "python"},
        optional=("data_dictionary", "write_file"),
        execution_required=True,
    ),
    "deep-research": Binding(
        required=("web_search", "web_fetch"),
        optional=("browser", "delegate", "write_file"),
    ),
}


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    sources: dict[str, Path] = {}
    overrides: dict[str, str] = {}
    bindings: dict[str, Binding] = {}

    def binding(self, name):
        return self.bindings.get(name, _DEFAULTS.get(name, Binding()))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def digest(value):
    return sha(_encode(value))


def _settings(root, builtin):
    path = root / "skills.json"
    settings = (
        Settings.model_validate_json(path.read_bytes()) if path.exists() else Settings()
    )
    roots = {"builtin": builtin}
    for source, folder in settings.sources.items():
        if safe(source) == "builtin" or not folder.is_absolute():
            raise ValueError("Invalid skill source")
        roots[source] = folder
    for folder in roots.values():
        if folder.resolve().is_relative_to(root.resolve()):
            raise ValueError("Skill sources must be outside the runtime data directory")
    if not set(settings.overrides.values()) <= roots.keys():
        raise ValueError("Unknown skill override source")
    for policy in settings.bindings.values():
        if policy.source not in roots:
            raise ValueError("Unknown skill binding source")
        for entry in policy.scripts:
            if not entry.startswith("scripts/") or not entry.endswith(".py"):
                raise ValueError("Expected a relative skill script entry")
            for part in entry.split("/"):
                safe(part)
    policy = settings.model_dump(mode="json")
    policy["defaults"] = {key: rule.model_dump() for key, rule in _DEFAULTS.items()}
    policy["builtin"] = str(builtin.absolute())
    return settings, roots, digest(policy)


def _metadata(name, body):
    text = body.decode("utf-8-sig")
    match = _FRONTMATTER_PATTERN.match(text)
    if not match:
        raise ValueError("invalid_frontmatter")
    fields = yaml.safe_load(match.group(1))
    if (
        not isinstance(fields, dict)
        or not isinstance(fields.get("name"), str)
        or not isinstance(fields.get("description"), str)
        or not text[match.end() :].strip()
    ):
        raise ValueError("invalid_frontmatter")
    if not _validate_skill_name(fields["name"], name)[0]:
        raise ValueError("invalid_name")
    allowed = fields.get("allowed-tools")
    if "allowed-tools" in fields and not (
        isinstance(allowed, str)
        or isinstance(allowed, list)
        and all(isinstance(item, str) for item in allowed)
    ):
        raise ValueError("invalid_allowed_tools")
    meta = _parse_skill_metadata(text, f"/skills/{name}/SKILL.md", name)
    if not meta:
        raise ValueError("invalid_frontmatter")
    return meta, "allowed-tools" in fields


def _regular(path, root):
    info = path.lstat()
    if (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or not path.resolve().is_relative_to(root)
    ):
        raise ValueError("unsafe_link")
    if stat.S_ISDIR(info.st_mode):
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("unsafe_file")
    return True


def _capture(folder, root):
    files = {}
    total = 0
    if _regular(folder, root):
        raise ValueError("invalid_directory")

    def visit(directory, depth):
        nonlocal total
        if depth > 12:
            raise ValueError("too_deep")
        for path in sorted(directory.iterdir()):
            if path.name == "__pycache__":
                continue
            ordinary = _regular(path, root)
            if depth == 0 and path.name not in {
                "SKILL.md",
                "references",
                "assets",
                "scripts",
            }:
                continue
            safe(path.name)
            if not ordinary:
                if path.name == "SKILL.md":
                    raise ValueError("invalid_file")
                visit(path, depth + 1)
                continue
            rel = path.relative_to(folder).as_posix()
            if depth == 0 and rel != "SKILL.md":
                raise ValueError("invalid_directory")
            with path.open("rb") as stream:
                data = stream.read(MAX_FILE + 1)
            total += len(data)
            if len(data) > MAX_FILE or total > 8_000_000 or len(files) >= 256:
                raise ValueError("too_large")
            if rel.startswith("scripts/"):
                if not rel.endswith(".py"):
                    raise ValueError("invalid_script")
                data.decode("utf-8")
            files[rel] = data

    visit(folder, 0)
    if "SKILL.md" not in files:
        raise ValueError("missing_skill_file")
    _metadata(folder.name, files["SKILL.md"])
    return files


def _discover(settings, roots):
    entries, diagnostics, blobs = {}, [], {}
    candidates = {}
    for source, root in sorted(roots.items()):
        try:
            base = root.resolve()
            if _regular(root, base):
                raise ValueError("invalid_directory")
            for folder in sorted(root.iterdir()):
                if folder.is_dir() or folder.is_symlink():
                    candidates.setdefault(folder.name, {})[source] = folder
        except (ValueError, OSError, RuntimeError):
            diagnostics.append({"source": source, "reason": "unavailable_source"})

    for name, locations in sorted(candidates.items()):
        source = settings.overrides.get(name)
        if source is None and len(locations) == 1:
            source = next(iter(locations))
        if source not in locations:
            reason = "conflict" if source is None else "missing_override"
            diagnostics.append({"skill": name, "reason": reason})
            continue
        try:
            files = _capture(locations[source], roots[source].resolve())
        except (ValueError, OSError, yaml.YAMLError, RuntimeError, TypeError) as exc:
            reason = "invalid_skill"
            if (
                type(exc) is ValueError
                and str(exc).isascii()
                and str(exc).isidentifier()
            ):
                reason = str(exc)
            diagnostics.append({"skill": name, "source": source, "reason": reason})
            continue
        refs = {path: sha(data) for path, data in files.items()}
        blobs.update({refs[path]: data for path, data in files.items()})
        entries[name] = {"source": source, "files": refs}
    return entries, diagnostics, blobs


@dataclass(frozen=True)
class SkillSnapshot:
    digest: str
    settings: Settings
    entries: dict
    diagnostics: tuple

    def view(self, *, tools, role="lead", enabled=True, images=(), capabilities=None):
        from .skills import SkillView

        return SkillView(
            self, role, enabled, set(tools), set(images), capabilities or {}
        )


def _database(root):
    root.mkdir(exist_ok=True, parents=True)
    return sqlite3.connect(root / "skills.sqlite")


def pin_skills(
    root: Path, builtin: Path, run_id: str, *, resume=False
) -> SkillSnapshot:
    """Create once, or verify and reopen an existing immutable manifest."""
    try:
        settings, roots, policy = _settings(root, builtin)
    except (ValueError, OSError, RuntimeError) as exc:
        raise RunStop("configuration_mismatch", component="skills") from exc

    with closing(_database(root)) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS manifests (
                run TEXT PRIMARY KEY, digest TEXT NOT NULL, data BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS blobs (digest TEXT PRIMARY KEY, data BLOB NOT NULL);
        """)
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT digest,data FROM manifests WHERE run=?", (run_id,)
        ).fetchone()
        if row is None:
            if resume:
                raise RunStop("skill_snapshot_missing")
            entries, diagnostics, blobs = _discover(settings, roots)
            data = _encode(
                {"entries": entries, "policy": policy, "diagnostics": diagnostics}
            )
            row = sha(data), data
            db.executemany("INSERT OR IGNORE INTO blobs VALUES (?,?)", blobs.items())
            db.execute("INSERT INTO manifests VALUES (?,?,?)", (run_id, *row))

        version, data = row
        if sha(data) != version:
            raise RunStop("skill_snapshot_missing")
        saved = json.loads(data)
        if saved["policy"] != policy:
            raise RunStop("configuration_mismatch", component="skills")
        packages = {}
        for name, item in saved["entries"].items():
            files = {}
            for path, key in item["files"].items():
                result = db.execute(
                    "SELECT data FROM blobs WHERE digest=?", (key,)
                ).fetchone()
                if not result or sha(result[0]) != key:
                    raise RunStop("skill_snapshot_missing")
                files[path] = result[0]
            packages[name] = item["source"], MappingProxyType(files)
        return SkillSnapshot(
            version, settings, MappingProxyType(packages), tuple(saved["diagnostics"])
        )


def release_skills(root: Path, run_id: str):
    """Only call after the entire root run and its background branches are retired."""
    with closing(_database(root)) as db, db:
        db.execute("DELETE FROM manifests WHERE run=?", (run_id,))
        db.execute("""
            DELETE FROM blobs WHERE digest NOT IN (
                SELECT file.value FROM manifests,
                    json_each(CAST(manifests.data AS TEXT), '$.entries') AS skill,
                    json_each(skill.value, '$.files') AS file
            )
        """)
