"""Contracts for root snapshots, disclosure, and the offline default packages."""

import csv
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from langchain.agents.middleware import ModelRequest

from harness.context import ContextWindow
from harness.models import Offline
from harness.skills import pin_skills, release_skills
from harness.usage import RunStop

BUILTIN = Path(__file__).resolve().parents[1] / "skills"
READ = {"read_file"}
EXEC = {"tools": READ | {"run_skill"}, "images": {"python"}}
CHECK = "/skills/table-check/scripts/check.py"


def package(root, name, body="private-body", description="public", extra=""):
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n{extra}---\n{body}\n",
        encoding="utf-8",
    )
    return folder


def configure(root, **data):
    root.mkdir(exist_ok=True)
    (root / "skills.json").write_text(json.dumps(data), encoding="utf-8")


def test_versioned_read_and_script_reuse_across_branches(tmp_path):
    data, builtin = tmp_path / "data", tmp_path / "builtin"
    folder = package(builtin, "table-check", "old")
    (folder / "scripts").mkdir()
    (folder / "references").mkdir()
    entry = folder / "scripts/check.py"
    ref = folder / "references/format.md"
    entry.write_bytes(b"old script")
    ref.write_bytes(b"old ref")
    first = pin_skills(data, builtin, "v1")
    package(builtin, "table-check", "new")
    entry.write_bytes(b"new script")
    ref.write_bytes(b"new ref")

    recovered = pin_skills(data, builtin, "v1", resume=True)
    latest = pin_skills(data, builtin, "v2")
    assert recovered.digest == first.digest != latest.digest
    for snapshot in (first, recovered):
        worker = snapshot.view(role="worker", **EXEC)
        assert "old" in worker.read("/table-check/SKILL.md")
        assert worker.read("/skills/table-check/references/format.md") == "old ref"
        assert worker.script(CHECK).code == b"old script"
    assert latest.view(**EXEC).script(CHECK).code == b"new script"
    pin_skills(data, builtin, "copy")
    release_skills(data, "v2")
    assert pin_skills(data, builtin, "copy", resume=True).digest == latest.digest
    with pytest.raises(RunStop, match="skill_snapshot_missing"):
        pin_skills(data, builtin, "v2", resume=True)
    with closing(sqlite3.connect(data / "skills.sqlite")) as db, db:
        db.execute("DELETE FROM blobs")
    with pytest.raises(RunStop, match="skill_snapshot_missing"):
        pin_skills(data, builtin, "copy", resume=True)


def test_conflicts_host_override_and_revocation(tmp_path):
    data, project = tmp_path / "data", tmp_path / "project"
    folder = package(project, "table-check", "reviewed project")
    (folder / "scripts").mkdir()
    (folder / "scripts/check.py").write_bytes(b"project entry")
    sources = {"project": str(project)}
    configure(data, sources=sources)
    view = pin_skills(data, BUILTIN, "a").view(**EXEC)
    assert {"skill": "table-check", "reason": "conflict"} in view.diagnostics
    with pytest.raises(ValueError):
        view.read("/table-check/SKILL.md")
    configure(data, sources=sources, overrides={"table-check": "project"})
    view = pin_skills(data, BUILTIN, "b").view(**EXEC)
    assert "reviewed project" in view.read("/table-check/SKILL.md")
    with pytest.raises(ValueError):
        view.script(CHECK)
    configure(data)
    with pytest.raises(RunStop, match="configuration_mismatch"):
        pin_skills(data, BUILTIN, "b", resume=True)


def test_invalid_package_isolated_and_index_pages_recover_full_catalog(tmp_path):
    data, builtin = tmp_path / "data", tmp_path / "builtin"
    package(builtin, "valid", description="A" * 1200)
    package(builtin, "broken", description="[bad")
    package(builtin, "wrong").rename(builtin / "renamed")
    (package(builtin, "no-yaml") / "SKILL.md").write_bytes(b"plain")
    assets = package(builtin, "escaped") / "assets"
    assets.mkdir()
    # Link to a file outside the catalog. Both names of a hard link must be rejected.
    source = tmp_path / "outside"
    source.write_bytes(b"private")
    (assets / "linked").hardlink_to(source)
    for n in range(15):
        package(builtin, f"entry-{n:02}", description="B" * 400)
    view = pin_skills(data, builtin, "r").view(tools=READ)
    assert {d["skill"] for d in view.diagnostics} == {
        "broken",
        "renamed",
        "no-yaml",
        "escaped",
    }
    text = "".join(
        view.read("/skills/index", offset, 300)
        for offset in range(0, len(view.index), 300)
    )
    assert text == view.index
    assert "A" * 1024 in text and "A" * 1025 not in text
    assert text.index("entry-00") < text.index("entry-14") < text.index("valid")
    assert "private-body" not in text

    model = Offline(profile={"max_input_tokens": 4096})
    window = ContextWindow(
        model, output_cap=512, safety_tokens=128, emit=lambda *a: None
    )
    req = ModelRequest(model=model, messages=[])
    sent = view.middleware(window).modify_request(req)
    assert "/skills/index" in sent.system_message.text
    assert "private-body" not in sent.system_message.text
    assert req.system_message is None


def test_tool_mapping_progressive_disclosure_and_disabled_roles(tmp_path):
    snapshot = pin_skills(tmp_path, BUILTIN, "r")
    offline = snapshot.view(tools=READ)
    assert "code-review" in offline.index and "academic-paper-review" in offline.index
    assert "deep-research" not in offline.index and "data-analysis" not in offline.index
    assert "table-check" in offline.index and not offline.has_scripts
    view = snapshot.view(
        tools=READ | {"run_skill", "docs_find", "docs_read"},
        images={"python", "openpyxl"},
        capabilities={"web_search": "docs_find", "web_fetch": "docs_read"},
    )
    assert len(view.index.splitlines()) == 5
    assert "web_search=docs_find" in view.index and "web_fetch=docs_read" in view.index
    assert "XLSX" in view.index and "DuckDB" not in view.index
    assert "quoted multi-line fields" not in view.index
    assert "quoted multi-line fields" in view.read(
        "/skills/table-check/references/format.md"
    )
    assert view.read("/skills/academic-paper-review/references/review.md")
    assert view.read("/skills/data-analysis/references/field-audit.md")
    for name in [
        CHECK,
        "/skills/../table-check/SKILL.md",
        "/table-check/../code-review/SKILL.md",
    ]:
        with pytest.raises(ValueError):
            view.read(name)
    for denied in [
        snapshot.view(role="worker", enabled=False, **EXEC),
        snapshot.view(role="worker", tools=["run_skill"], images=["python"]),
    ]:
        assert not denied.index and not denied.has_scripts
        for name in [
            "/skills/index",
            "/skills/table-check/SKILL.md",
            "/table-check/SKILL.md",
        ]:
            with pytest.raises(ValueError):
                denied.read(name)
        with pytest.raises(ValueError):
            denied.script(CHECK)


def test_host_entries_intersect_declared_tools_role_and_image(tmp_path):
    data, builtin = tmp_path / "data", tmp_path / "builtin"
    folder = package(builtin, "example", extra="allowed-tools: read_file\n")
    (folder / "scripts").mkdir()
    (folder / "scripts/check.py").write_bytes(b"ok")
    (folder / "scripts/other.py").write_bytes(b"no")
    configure(
        data,
        bindings={
            "example": {
                "roles": ["lead"],
                "scripts": {"scripts/check.py": "python"},
                "execution_required": True,
            }
        },
    )
    assert not pin_skills(data, builtin, "r").view(**EXEC).index
    package(builtin, "example", extra="allowed-tools: read_file run_skill\n")
    snapshot = pin_skills(data, builtin, "s")
    assert not snapshot.view(role="worker", **EXEC).index
    assert not snapshot.view(tools=EXEC["tools"]).index
    assert not snapshot.view(tools=READ, images={"python"}).index
    assert (
        snapshot.view(**EXEC).script("/skills/example/scripts/check.py").code == b"ok"
    )
    with pytest.raises(ValueError):
        snapshot.view(**EXEC).script("/skills/example/scripts/other.py")


def execute(tmp_path, path, *args, ok=True):
    result = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(BUILTIN / path), *args],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        encoding="utf-8",
        timeout=10,
    )
    if ok:
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)
    assert result.returncode != 0


def test_default_scripts_and_requested_exports(tmp_path):
    simple = "table-check/scripts/check.py"
    analysis = "data-analysis/scripts/analyze.py"
    (tmp_path / "one.csv").write_text('name,qty\n"two\nlines",0\n', encoding="utf-8")
    assert execute(tmp_path, simple, "one.csv") == {
        "columns": ["name", "qty"],
        "rows": 1,
    }
    a = tmp_path / "a.csv"
    b = tmp_path / "b.csv"
    a.write_bytes(b"id,amount\n01,0\n02,\n03,2.4\n03,3.6\n04,4\n=key,5\n")
    b.write_bytes(b"id,amount\n01,0\n02,0\n03,6\n05,7\n")
    original = a.read_bytes(), b.read_bytes()
    info = execute(tmp_path, analysis, "inspect", a.name, b.name, "--key", "id")[
        "tables"
    ]
    assert info["t1"]["duplicate_keys"] == 1 and info["t1"]["missing"]["amount"] == 1
    by = ["--key", "id", "--value", "amount"]
    groups = execute(tmp_path, analysis, "group", a.name, *by)
    assert groups["preview"][0]["sum"] == "0" and groups["preview"][1]["sum"] is None
    result = execute(
        tmp_path, analysis, "compare", a.name, b.name, *by, "--output", "diff.csv"
    )
    table = result["tables"]["t1"]
    assert table["rows"] == table["grouped_rows"] == 6
    assert table["total"] == table["grouped_total"] == "15.0"
    assert result["anomalies"] == 5 and result["matched_keys"] == 3
    with (tmp_path / "diff.csv").open(encoding="utf-8-sig", newline="") as stream:
        issues = {row["key"]: row["status"] for row in csv.DictReader(stream)}
    assert issues["03"] == "duplicate"
    assert issues["04"] == issues["'=key"] == "left_only"
    assert issues["05"] == "right_only" and "missing_value" in issues["02"]
    execute(tmp_path, analysis, "group", a.name, *by, "--output", a.name, ok=False)
    execute(tmp_path, analysis, "inspect", "../a.csv", ok=False)
    execute(
        tmp_path, analysis, "group", a.name, *by, "--output", "../leak.csv", ok=False
    )
    assert original == (a.read_bytes(), b.read_bytes())
    assert {p.name for p in tmp_path.iterdir()} == {
        "one.csv",
        "a.csv",
        "b.csv",
        "diff.csv",
    }
