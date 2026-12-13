#!/usr/bin/env python3
"""Deterministic, fail-closed gate for every automatic merge.

The gate is intentionally pure: callers collect evidence for the exact head SHA
and pass it to :func:`premerge_gate`.  Missing or ambiguous evidence blocks the
merge.  ``FORCE_MERGE`` is the only explicit bypass and is reported as forced.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

_TRUE_VALUES = {"1", "true", "yes", "on", "success", "passed", "ok"}
_TEST_NAME_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:test|tests|coverage)(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def _explicit_true(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_VALUES
    return False


def _record_success(record: Any) -> bool:
    """Return whether one check record is an unambiguous successful result."""
    if isinstance(record, bool):
        return record
    if isinstance(record, str):
        return record.strip().lower() in _TRUE_VALUES
    if not isinstance(record, Mapping):
        return False

    # A single check record.  Prefer the most explicit signal and never treat
    # a missing conclusion as success.
    if "ok" in record:
        return _explicit_true(record.get("ok"))
    if "success" in record:
        return _explicit_true(record.get("success"))
    if "conclusion" in record:
        status = str(record.get("status") or "completed").strip().lower()
        conclusion = str(record.get("conclusion") or "").strip().lower()
        return status == "completed" and conclusion == "success"
    if "state" in record:
        return str(record.get("state") or "").strip().lower() == "success"
    if "status" in record:
        status = str(record.get("status") or "").strip().lower()
        conclusion = str(record.get("conclusion") or "").strip().lower()
        return status == "completed" and conclusion == "success"

    # A mapping of check names to states, e.g. {"harness/verify": "success"}.
    if not record:
        return False
    return all(_record_success(value) for value in record.values())


def _collection_success(value: Any) -> tuple[bool, list[str]]:
    """Validate a non-empty collection of successful check records."""
    if isinstance(value, bool):
        return value, ([] if value else ["checks"])
    if isinstance(value, Mapping):
        if not value:
            return False, ["checks"]
        if any(
            key in value
            for key in ("ok", "success", "conclusion", "state", "status")
        ):
            records: Sequence[Any] = [value]
        else:
            records = list(value.values())
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        records = value
    elif isinstance(value, str):
        records = [value]
    else:
        return False, ["checks"]

    if not records:
        return False, ["checks"]
    failed: list[str] = []
    for record in records:
        if not _record_success(record):
            name = ""
            if isinstance(record, Mapping):
                name = str(
                    record.get("name")
                    or record.get("context")
                    or record.get("state")
                    or record.get("conclusion")
                    or ""
                )
            failed.append(name or "unknown")
    return not failed, failed


def premerge_gate(inputs: Mapping[str, Any]) -> tuple[bool, list[str]]:
    """Evaluate merge evidence for one exact head SHA.

    Required inputs:

    ``head_sha``
        Non-empty SHA of the revision being merged.
    ``checks``
        Non-empty check/status evidence; every supplied check must be
        successful.  Missing, pending, failed, or skipped evidence is rejected.
    ``native_tests``
        Non-empty native test/test:coverage evidence; every supplied test must
        have completed successfully.
    ``review_success``
        Explicit successful independent review verdict.
    ``finished``
        Explicit completed/accepted task marker.
    ``force_merge``
        Explicit ``FORCE_MERGE`` bypass.  It is the only bypass and is returned
        in the reasons as a forced merge.

    Returns ``(ok, reasons)``.  ``reasons`` is empty for a normal successful
    gate and explains every failed condition otherwise.
    """
    if not isinstance(inputs, Mapping):
        return False, ["inputs are missing or invalid"]

    if _explicit_true(inputs.get("force_merge")):
        return True, ["forced merge: premerge gate bypassed by FORCE_MERGE"]

    reasons: list[str] = []
    head_sha = str(inputs.get("head_sha") or "").strip()
    if not head_sha:
        reasons.append("head_sha is missing")

    checks_ok, failed_checks = _collection_success(inputs.get("checks"))
    if not checks_ok:
        suffix = f": {', '.join(failed_checks)}" if failed_checks else ""
        reasons.append(f"checks are missing or not successful{suffix}")

    native_ok, failed_native = _collection_success(inputs.get("native_tests"))
    if not native_ok:
        suffix = f": {', '.join(failed_native)}" if failed_native else ""
        reasons.append(f"native_tests are missing or not successful{suffix}")

    if not _explicit_true(inputs.get("review_success")):
        reasons.append("review_success is not true")
    if not _explicit_true(inputs.get("finished")):
        reasons.append("finished is not true")

    return not reasons, reasons


def collect_premerge_inputs(
    api: Any,
    repo: str,
    head_sha: str,
    *,
    finished: bool,
    force_merge: bool,
) -> dict[str, Any]:
    """Collect current-SHA check evidence for :func:`premerge_gate`.

    API failures are represented as missing evidence, so the gate remains
    fail-closed.  An explicit forced merge may still pass because it does not
    depend on this evidence.
    """
    statuses: list[Any] = []
    check_runs: list[Any] = []
    if not force_merge:
        try:
            payload = api.combined_status(repo, head_sha) or {}
            if isinstance(payload, Mapping):
                raw_statuses = payload.get("statuses") or []
                if isinstance(raw_statuses, Sequence) and not isinstance(
                    raw_statuses, (str, bytes)
                ):
                    statuses = list(raw_statuses)
        except Exception:  # noqa: BLE001 — missing evidence must fail closed
            statuses = []
        try:
            raw_runs = api.check_runs(repo, head_sha) or []
            if isinstance(raw_runs, Sequence) and not isinstance(
                raw_runs, (str, bytes)
            ):
                check_runs = list(raw_runs)
        except Exception:  # noqa: BLE001 — missing evidence must fail closed
            check_runs = []

    checks: list[dict[str, Any]] = []
    latest_statuses: dict[str, dict[str, Any]] = {}
    for status in statuses:
        if not isinstance(status, Mapping):
            continue
        name = str(status.get("context") or status.get("name") or "status")
        current = latest_statuses.get(name)
        created = str(status.get("created_at") or "")
        current_created = str((current or {}).get("created_at") or "")
        if current is None or (created and created > current_created):
            latest_statuses[name] = dict(status)
    for name, status in latest_statuses.items():
        state = str(status.get("state") or "").strip().lower()
        checks.append({"name": name, "ok": state == "success", "kind": "status"})

    for run in check_runs:
        if not isinstance(run, Mapping):
            continue
        name = str(run.get("name") or "check")
        run_status = str(run.get("status") or "").strip().lower()
        conclusion = str(run.get("conclusion") or "").strip().lower()
        checks.append(
            {
                "name": name,
                "ok": run_status == "completed" and conclusion == "success",
                "kind": "check",
            }
        )

    native_tests = [
        check
        for check in checks
        if check["kind"] == "check" and _TEST_NAME_RE.search(str(check["name"]))
    ]
    review_success = any(
        str(check["name"]).strip().lower() == "meta-review" and check["ok"]
        for check in checks
    )
    return {
        "head_sha": head_sha,
        "checks": checks,
        "native_tests": native_tests,
        "review_success": review_success,
        "finished": finished,
        "force_merge": force_merge,
    }
