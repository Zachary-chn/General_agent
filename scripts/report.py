"""Validate the offline controls. Only publish counts and boolean outcomes."""

import json
import os
import xml.etree.ElementTree as ET
from pathlib import Path


def controls(cases, handoffs):
    expected = {
        (case, True): True
        for case in (
            "file-roundtrip",
            "join",
            "retrieval",
            "update",
            "pollution",
            "delete",
        )
    }
    expected.update(
        {("update", False): False, ("pollution", False): True, ("delete", False): True}
    )
    observed = {(r["id"], r["memory"]): r["correct"] for r in cases}
    if len(cases) != len(expected) or observed != expected:
        return False
    for row in cases:
        checks = row["checks"]
        if not checks.get("completed") or row["correct"] != all(checks.values()):
            return False
        if not row["correct"] and any(
            checks[k] for k in ("stored", "retrieved", "answer")
        ):
            return False
    if len(handoffs) != 2 or {r["mode"] for r in handoffs} != {"isolated", "snapshot"}:
        return False
    for r in handoffs:
        expected_delta = r["mode"] == "snapshot"
        if (
            r["correct"] != expected_delta
            or r["checks"]["correct_deltas"] != expected_delta
        ):
            return False
        if not all(
            r["checks"][k]
            for k in ("graph_finished", "inputs_preserved", "valid_object")
        ):
            return False
    return True


def main():
    summary = {"controls": False}
    try:
        suite = ET.parse("reports/local.xml").find("testsuite")
        if suite is None:
            raise ValueError("Missing test suite")
        for k in ("tests", "failures", "errors", "skipped"):
            summary[k] = int(suite.attrib[k])
        reports = [
            json.loads(Path("evals", name + ".json").read_text(encoding="utf8"))
            for name in ("offline", "delegation-offline")
        ]
        if (
            any(r["model"] != "offline" for r in reports)
            or reports[0]["version"] != reports[1]["version"]
        ):
            raise ValueError("Mismatched reports")
        summary["controls"] = controls(*(r["rows"] for r in reports))
        if (
            not summary["controls"]
            or summary["tests"] <= summary["skipped"]
            or summary["failures"]
            or summary["errors"]
        ):
            raise SystemExit("Offline checks failed")
    finally:
        Path("reports").mkdir(exist_ok=True)
        content = json.dumps(summary, indent=2)
        Path("reports/summary.json").write_text(content + "\n", encoding="utf8")
        print(content)
        if dest := os.getenv("GITHUB_STEP_SUMMARY"):
            with open(dest, "a", encoding="utf8") as stream:
                stream.write("### Offline results\n\n~~~json\n" + content + "\n~~~\n")


if __name__ == "__main__":
    main()
