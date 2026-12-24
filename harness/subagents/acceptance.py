"""Deterministic, task-local delivery checks. No model or database access."""

import json
import logging
from typing import Literal, TypedDict

from ..files import MAX_FILE, Workspace
from .specs import OutputCheck

log = logging.getLogger(__name__)


class Finding(TypedDict):
    name: str
    kind: str
    status: Literal["passed", "failed", "unverified"]
    reason: str | None
    missing_keys: list[str]


class Acceptance(TypedDict):
    verdict: Literal["passed", "failed", "unverified", "not_run", "not_requested"]
    checks: list[Finding]


def _finding(check, status, reason=None, missing=()) -> Finding:
    return Finding(
        name=check.name,
        kind=check.kind,
        status=status,
        reason=reason,
        missing_keys=list(missing),
    )


def _invalid_constant(value):
    raise ValueError("Non-standard JSON constant")


def _check_file(check: OutputCheck, outputs: Workspace) -> Finding:
    path = outputs.path(check.name)
    if check.kind == "exists":
        if path.is_file():
            return _finding(check, "passed")
        return _finding(check, "failed", "missing_required_output")
    if check.kind == "non_empty":
        if path.stat().st_size == 0:
            return _finding(check, "failed", "empty_file")
        return _finding(check, "passed")

    # Never parse a prefix as a complete document. Numeric values are not
    # interpreted here; this check is limited to syntax and object keys.
    with path.open("rb") as source:
        raw = source.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE:
        return _finding(check, "unverified", "size_limit")
    try:
        doc = json.loads(
            raw.decode("utf-8"),
            parse_constant=_invalid_constant,
            parse_int=str,
            parse_float=str,
        )
    except ValueError:
        return _finding(check, "failed", "invalid_json")
    except RecursionError:
        return _finding(check, "unverified", "parser_limit")
    if check.keys:
        if not isinstance(doc, dict):
            return _finding(check, "failed", "expected_object")
        missing = [name for name in check.keys if name not in doc]
        if missing:
            return _finding(check, "failed", "missing_keys", missing)
    return _finding(check, "passed")


def _summarize(findings: list[Finding]) -> Acceptance:
    statuses = {item["status"] for item in findings}
    if not statuses:
        return Acceptance(verdict="not_requested", checks=[])
    if "failed" in statuses:
        return Acceptance(verdict="failed", checks=findings)
    if "unverified" in statuses:
        return Acceptance(verdict="unverified", checks=findings)
    return Acceptance(verdict="passed", checks=findings)


def evaluate(
    checks: tuple[OutputCheck, ...], outputs: Workspace, artifacts: tuple[str, ...]
) -> Acceptance:
    """Only consider names published by this worker, never the merged input view."""
    findings = []
    for check in checks:
        if check.name not in artifacts:
            findings.append(_finding(check, "failed", "missing_required_output"))
            continue
        try:
            # A plain Workspace confines reads to outputs; TaskSpace.path can
            # fall back to an identically named input.
            finding = _check_file(check, outputs)
        except FileNotFoundError:
            finding = _finding(check, "failed", "missing_required_output")
        except (OSError, ValueError):
            finding = _finding(check, "unverified", "output_unreadable")
        # Isolate checker faults from the completed worker and its other files.
        # Log only the class because parser errors can include the payload.
        except Exception as exc:  # noqa: BLE001
            log.warning("Output check unavailable (%s)", type(exc).__name__)
            finding = _finding(check, "unverified", "checker_error")
        findings.append(finding)
    return _summarize(findings)


def recorded_acceptance(row: dict) -> Acceptance:
    """Decode immutable facts, including the older existence-only contract."""
    if row["acceptance"] is not None:
        return json.loads(row["acceptance"])
    request = row["request"]
    required = request.get("required_outputs", ())
    if not required and not request.get("output_checks"):
        return Acceptance(verdict="not_requested", checks=[])
    if not request.get("output_checks") and (
        row["status"] == "succeeded" or row["reason"] == "missing_required_output"
    ):
        # Before independent verdicts, the artifact list was the entire check.
        checks = (OutputCheck(name=name, kind="exists") for name in required)
        return _summarize(
            [
                _finding(check, "passed")
                if check.name in row["artifacts"]
                else _finding(check, "failed", "missing_required_output")
                for check in checks
            ]
        )
    return Acceptance(verdict="not_run", checks=[])
