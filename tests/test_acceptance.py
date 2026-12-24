import pytest

from harness.files import Workspace
from harness.subagents.acceptance import evaluate
from harness.subagents.specs import Assignment, OutputCheck


def test_requirements_merge_by_name_and_report_each_output(tmp_path):
    files = Workspace(tmp_path, tmp_path)
    files.write("report.json", b'{"changes": []}')
    files.write("empty", b"")
    assignment = Assignment(
        instruction="deliver",
        required_outputs=["report.json", "empty", "absent"],
        output_checks=[{"name": "report.json", "kind": "json", "keys": ["changes"]}],
    )
    report = evaluate(assignment.checks, files, tuple(files.names()))
    assert report["verdict"] == "failed"
    assert [
        (item["name"], item["kind"], item["reason"]) for item in report["checks"]
    ] == [
        ("report.json", "json", None),
        ("empty", "exists", None),
        ("absent", "exists", "missing_required_output"),
    ]
    check = OutputCheck(name="empty", kind="non_empty")
    assert evaluate((check,), files, ("empty",))["checks"][0]["reason"] == "empty_file"


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (b'{"changes": null}', None),
        (b'{"other": 4}', "missing_keys"),
        (b'{"changes": NaN}', "invalid_json"),
        (b"[]", "expected_object"),
    ],
)
def test_json_syntax_and_public_structure_only(tmp_path, body, reason):
    files = Workspace(tmp_path, tmp_path)
    files.write("report", body)
    check = OutputCheck(name="report", kind="json", keys=["changes"])
    report = evaluate((check,), files, ("report",))
    assert report["verdict"] == ("passed" if reason is None else "failed")
    assert report["checks"][0]["reason"] == reason


def test_unreadable_output_is_unverified(tmp_path, monkeypatch):
    files = Workspace(tmp_path, tmp_path)

    def deny(name):
        raise PermissionError("private diagnostic")

    monkeypatch.setattr(files, "path", deny)
    check = OutputCheck(name="report", kind="json")
    report = evaluate((check,), files, ("report",))
    assert report["verdict"] == "unverified"
    assert "private diagnostic" not in str(report)


def test_output_contract_validation():
    with pytest.raises(ValueError):
        OutputCheck(name="../outside", kind="json")
    with pytest.raises(ValueError):
        OutputCheck(name="note", kind="non_empty", keys=["changes"])
    with pytest.raises(ValueError):
        Assignment(
            instruction="write",
            required_outputs=[str(i) for i in range(8)],
            output_checks=[{"name": "extra", "kind": "exists"}],
        )
