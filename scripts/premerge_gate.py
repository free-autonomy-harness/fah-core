#!/usr/bin/env python3
"""Deterministic, fail-closed gate for every automatic merge.

The gate itself is intentionally pure: callers collect evidence for the exact
head SHA and pass it to :func:`premerge_gate`.  Missing or ambiguous evidence
blocks the merge.  ``FORCE_MERGE`` is the only explicit bypass and is reported
as forced.

Mandatory named channels: a merge is only possible with a successful
``harness/verify`` status on the head SHA and, when the target requires an
independent external check (``require_external``), with ``external/verify``
too.  Native CI (``require_native_ci``) is proven by test/coverage-named
checks of the target repository itself: a check run produced by another
repository's workflow (verifier, mirror, …) is never counted as native CI.

Direct merges additionally use :func:`dispatch_and_wait_meta_review`.  That
helper requests a fresh independent review on the exact head SHA and waits for
its terminal verdict before the caller collects gate evidence.  When
``META_REVIEW_APP_ID`` (or the ``reviewer_app_id`` argument) is configured,
the fresh verdict must also be created by that GitHub App — a matching
``details_url`` alone does not prove reviewer identity.

On a blocked merge the callers raise :class:`HarnessError` built by
:func:`gate_block_error`; the structured verdict (ok/forced/reasons) is
printed to stderr and embedded into the message, so a collapsed run log never
loses it.
"""
from __future__ import annotations

import json
import re
import sys
import time
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from scripts.common import GitHub, HarnessError, env, matches_any

_TRUE_VALUES = {"1", "true", "yes", "on", "success", "passed", "ok"}
_TEST_NAME_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:test|tests|coverage)(?![A-Za-z0-9])",
    re.IGNORECASE,
)

# Mandatory named check channels (single source of truth for publish/pr.py,
# deploy/scaffold.py and every other merge path).
HARNESS_CONTEXT = "harness/verify"
EXTERNAL_CONTEXT = "external/verify"
# Env var with the GitHub App (numeric id or slug) allowed to publish the
# fresh independent review.  Unset keeps the details_url-only check.
REVIEWER_APP_ENV = "META_REVIEW_APP_ID"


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


def _record_name(record: Any) -> str:
    if not isinstance(record, Mapping):
        return ""
    return str(record.get("name") or record.get("context") or "")


def _channel_ok(value: Any, channel: str) -> bool:
    """Named-channel evidence: a successful record with this exact name.

    Supported shapes are the same as for :func:`_collection_success`: a list
    of records, a name→state mapping, or a single record.  A named channel is
    only satisfied by an explicitly successful record with that exact name —
    unrelated successful checks never substitute for it.
    """
    if isinstance(value, Mapping):
        if channel in value:
            return _record_success(value[channel])
        if any(
            key in value
            for key in ("ok", "success", "conclusion", "state", "status")
        ):
            return _record_name(value) == channel and _record_success(value)
        return False
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        for record in value:
            if _record_name(record) == channel and _record_success(record):
                return True
    return False


def check_run_source_repo(run: Any) -> str:
    """Repository that produced a check run (empty when it cannot be proven).

    ``details_url`` of a GitHub Actions check run is
    ``https://github.com/<owner>/<repo>/actions/runs/<id>``; anything else is
    treated as unknown provenance.
    """
    if not isinstance(run, Mapping):
        return ""
    details_url = str(run.get("details_url") or "")
    path = urlsplit(details_url).path.strip("/")
    parts = [part for part in path.split("/") if part]
    if len(parts) >= 4 and parts[2] == "actions" and parts[3] == "runs":
        return f"{parts[0]}/{parts[1]}"
    return ""


def foreign_check_run(run: Any, repo: str) -> bool:
    """A check produced by another repository's workflow is not native CI."""
    source = check_run_source_repo(run)
    return bool(source) and source.casefold() != str(repo or "").casefold()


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
        A successful ``harness/verify`` record is mandatory; when
        ``require_external`` is true, so is ``external/verify``.
    ``native_tests``
        Non-empty native test/test:coverage evidence; every supplied test must
        have completed successfully.  Required unless ``require_native_ci`` is
        explicitly false (targets without native CI, e.g. fresh scaffolds).
    ``review_success``
        Explicit successful independent review verdict.
    ``finished``
        Explicit completed/accepted task marker.
    ``force_merge``
        Explicit ``FORCE_MERGE`` bypass.  It is the only bypass and is returned
        in the reasons as a forced merge.
    ``changed_files`` / ``immune_paths``
        When immune paths are configured, every changed file must avoid them;
        unknown changed files block the merge (fail-closed).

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

    if not _channel_ok(inputs.get("checks"), HARNESS_CONTEXT):
        reasons.append(
            f"required channel {HARNESS_CONTEXT} is missing or not successful"
        )
    if _explicit_true(inputs.get("require_external")) and not _channel_ok(
        inputs.get("checks"), EXTERNAL_CONTEXT
    ):
        reasons.append(
            f"required channel {EXTERNAL_CONTEXT} is missing or not successful"
        )

    if _explicit_true(inputs.get("require_native_ci", True)):
        native_ok, failed_native = _collection_success(inputs.get("native_tests"))
        if not native_ok:
            suffix = f": {', '.join(failed_native)}" if failed_native else ""
            reasons.append(f"native_tests are missing or not successful{suffix}")

    if not _explicit_true(inputs.get("review_success")):
        reasons.append("review_success is not true")
    if not _explicit_true(inputs.get("finished")):
        reasons.append("finished is not true")

    immune_paths = inputs.get("immune_paths")
    if isinstance(immune_paths, str):
        immune_paths = [immune_paths]
    if isinstance(immune_paths, Sequence) and not isinstance(immune_paths, (str, bytes)):
        patterns = [str(path) for path in immune_paths if str(path).strip()]
        if patterns:
            changed = inputs.get("changed_files")
            if changed is None:
                reasons.append(
                    "immune paths are configured but changed files are unknown"
                )
            else:
                if isinstance(changed, str):
                    changed = [changed]
                offenders: list[str] = []
                if isinstance(changed, Sequence) and not isinstance(changed, (str, bytes)):
                    offenders = sorted(
                        {str(path) for path in changed if matches_any(str(path), patterns)}
                    )
                else:
                    reasons.append("changed_files are invalid")
                if offenders:
                    reasons.append("immune paths touched: " + ", ".join(offenders))

    return not reasons, reasons


def gate_verdict(
    gate_inputs: Mapping[str, Any],
    result: tuple[bool, list[str]] | None = None,
) -> dict[str, Any]:
    """Structured merge verdict: ok/forced/reasons/head_sha for reports.

    ``result`` lets a caller pass the already computed :func:`premerge_gate`
    output (important when the gate is mocked in tests); without it the gate
    is evaluated here.
    """
    if result is None:
        result = premerge_gate(gate_inputs)
    ok, reasons = result
    clean = [str(reason) for reason in reasons]
    return {
        "ok": bool(ok),
        "forced": _explicit_true(gate_inputs.get("force_merge")),
        "head_sha": str(gate_inputs.get("head_sha") or ""),
        "reasons": clean,
    }


def gate_block_error(
    where: str,
    gate_inputs: Mapping[str, Any],
    result: tuple[bool, list[str]] | None = None,
) -> HarnessError:
    """Build the fail-closed block error without losing the gate verdict.

    The full structured verdict is printed to stderr and appended to the
    exception message, so run logs and issue reports keep ok/forced/reasons
    even when the traceback is collapsed to one line.
    """
    verdict = gate_verdict(gate_inputs, result)
    payload = json.dumps(verdict, ensure_ascii=False)
    detail = "; ".join(verdict["reasons"]) or "unknown reason"
    message = f"premerge gate blocked {where}: {detail} | premerge_gate={payload}"
    print(message, file=sys.stderr)
    return HarnessError(message)


META_REVIEW_CHECK_NAME = "meta-review"
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _review_run_id(run: Mapping[str, Any]) -> str:
    return str(run.get("id") or "")


def _review_run_sort_key(run: Mapping[str, Any]) -> int:
    try:
        return int(_review_run_id(run) or 0)
    except ValueError:
        return 0


def _review_source_matches(run: Mapping[str, Any], verify_repo: str) -> bool:
    """A fresh verdict must point at the independent verifier workflow."""
    details_url = str(run.get("details_url") or "")
    path = urlsplit(details_url).path.rstrip("/")
    prefix = f"/{verify_repo}/actions/runs/"
    return path.casefold().startswith(prefix.casefold())


def _review_app_matches(run: Mapping[str, Any], reviewer_app: str) -> bool:
    """Whether the check run was created by the configured reviewer app."""
    app = run.get("app")
    if not isinstance(app, Mapping):
        return False
    app_id = str(app.get("id") or "").strip()
    app_slug = str(app.get("slug") or "").strip().casefold()
    wanted = reviewer_app.strip()
    if wanted.isdigit():
        return app_id == wanted or (app_slug == wanted and bool(app_id))
    return app_slug == wanted.casefold()


def dispatch_and_wait_meta_review(
    target_api: Any,
    verify_repo: str,
    verify_token: str,
    repo: str,
    pr_number: int,
    head_sha: str,
    *,
    timeout: int = 1800,
    poll: int = 15,
    reviewer_app_id: str | int | None = None,
) -> dict[str, Any]:
    """Request and wait for a fresh independent review on one exact head SHA.

    The pre-dispatch check-run IDs are excluded from the wait.  Consequently an
    old successful review on the same commit cannot satisfy a newly requested
    review.  The accepted run must be completed with ``success``, name
    ``meta-review``, carry the exact ``head_sha``, and point to a workflow run
    in the verifier repository.  When ``reviewer_app_id`` (or the
    ``META_REVIEW_APP_ID`` env var) is configured, the run must also be created
    by that GitHub App — a forged ``details_url`` alone cannot prove reviewer
    identity.

    Every transport/configuration problem is fail-closed: the function raises
    :class:`HarnessError` and the caller must not merge.
    """
    verify_repo = str(verify_repo or "").strip().rstrip("/")
    verify_token = str(verify_token or "").strip()
    repo = str(repo or "").strip()
    head_sha = str(head_sha or "").strip()
    reviewer_app = str(
        reviewer_app_id if reviewer_app_id is not None else env(REVIEWER_APP_ENV, "")
    ).strip()
    if not _REPO_RE.fullmatch(verify_repo):
        raise HarnessError(
            f"meta-review is not configured: invalid verifier repository {verify_repo!r}"
        )
    if not verify_token:
        raise HarnessError("meta-review is not configured: VERIFY_TOKEN is missing")
    if not _REPO_RE.fullmatch(repo):
        raise HarnessError(f"meta-review target repository is invalid: {repo!r}")
    if not head_sha:
        raise HarnessError("meta-review requires an exact non-empty head SHA")

    try:
        before = target_api.check_runs(repo, head_sha) or []
    except Exception as exc:  # noqa: BLE001 — inability to prove freshness blocks merge
        raise HarnessError(
            f"cannot inspect existing meta-review runs before dispatch: {exc}"
        ) from exc

    previous_ids: set[str] = set()
    for run in before:
        if not isinstance(run, Mapping):
            continue
        if str(run.get("name") or "") != META_REVIEW_CHECK_NAME:
            continue
        run_id = _review_run_id(run)
        if not run_id:
            raise HarnessError(
                "cannot identify an existing meta-review run; fresh-review proof is ambiguous"
            )
        previous_ids.add(run_id)

    verify_api = GitHub(verify_token)
    try:
        verify_api.post(
            f"/repos/{verify_repo}/dispatches",
            {
                "event_type": META_REVIEW_CHECK_NAME,
                "client_payload": {
                    "repo": repo,
                    "pr": int(pr_number),
                    "head_sha": head_sha,
                },
            },
        )
    except Exception as exc:  # noqa: BLE001 — reviewer failure blocks merge
        raise HarnessError(
            f"cannot dispatch meta-review for {repo}#{pr_number} @ {head_sha[:12]}: {exc}"
        ) from exc

    deadline = time.monotonic() + max(0, int(timeout))
    last_reason = "fresh meta-review run was not observed"
    while True:
        try:
            runs = target_api.check_runs(repo, head_sha) or []
        except Exception as exc:  # noqa: BLE001 — transient read failures fail closed
            last_reason = f"cannot read meta-review runs: {exc}"
            runs = []

        fresh: list[Mapping[str, Any]] = []
        for run in runs:
            if not isinstance(run, Mapping):
                continue
            if str(run.get("name") or "") != META_REVIEW_CHECK_NAME:
                continue
            run_id = _review_run_id(run)
            if not run_id or run_id in previous_ids:
                continue
            if str(run.get("head_sha") or "") != head_sha:
                continue
            if not _review_source_matches(run, verify_repo):
                raise HarnessError(
                    "fresh meta-review run is not from the configured verifier repository"
                )
            if reviewer_app and not _review_app_matches(run, reviewer_app):
                raise HarnessError(
                    "fresh meta-review run was not created by the configured "
                    f"reviewer app ({reviewer_app})"
                )
            fresh.append(run)

        if fresh:
            latest = max(fresh, key=_review_run_sort_key)
            run_id = _review_run_id(latest)
            status = str(latest.get("status") or "").strip().lower()
            conclusion = str(latest.get("conclusion") or "").strip().lower()
            if status == "completed":
                if conclusion == "success":
                    return dict(latest)
                raise HarnessError(
                    f"meta-review failed for {repo}#{pr_number} @ {head_sha[:12]} "
                    f"(run {run_id}, conclusion={conclusion or 'none'})"
                )
            last_reason = f"meta-review run {run_id} is not completed (status={status})"

        if time.monotonic() >= deadline:
            raise HarnessError(
                f"timeout waiting for fresh meta-review on {head_sha[:12]}: {last_reason}"
            )
        time.sleep(max(0.2, int(poll)))


def collect_premerge_inputs(
    api: Any,
    repo: str,
    head_sha: str,
    *,
    finished: bool,
    force_merge: bool,
    review_run_id: int | str | None = None,
    require_native_ci: bool = True,
    require_external: bool = False,
    changed_files: Sequence[str] | None = None,
    immune_paths: Sequence[str] = (),
) -> dict[str, Any]:
    """Collect current-SHA check evidence for :func:`premerge_gate`.

    API failures are represented as missing evidence, so the gate remains
    fail-closed.  An explicit forced merge may still pass because it does not
    depend on this evidence.  When ``review_run_id`` is supplied, only that
    exact ``meta-review`` run may satisfy the independent-review signal.

    ``require_native_ci``/``require_external`` come from the target manifest
    and are passed through to the gate.  Native test evidence is built from
    test/coverage-named check runs *of this repository* (a check run published
    by another repository's workflow is never native CI) plus test-like commit
    statuses; the ``harness/verify``/``external/verify``/``meta-review``
    channels are never counted as native tests.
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
        run_id = str(run.get("id") or "")
        run_head = str(run.get("head_sha") or "")
        if run_head and run_head != head_sha:
            continue
        if (
            review_run_id is not None
            and name == META_REVIEW_CHECK_NAME
            and run_id != str(review_run_id)
        ):
            # Only the fresh verdict requested by the caller may satisfy the
            # review gate.  An older run on the same SHA is stale evidence.
            continue
        run_status = str(run.get("status") or "").strip().lower()
        conclusion = str(run.get("conclusion") or "").strip().lower()
        checks.append(
            {
                "name": name,
                "ok": run_status == "completed" and conclusion == "success",
                "kind": "check",
            }
        )

    # Native CI: test/coverage-named evidence of this repository only.  A
    # check run whose details_url points at another repository (verifier,
    # mirror, …) is postоронний and never satisfies the native requirement.
    native_tests: list[dict[str, Any]] = []
    for run in check_runs:
        if not isinstance(run, Mapping):
            continue
        name = str(run.get("name") or "check")
        if name in (HARNESS_CONTEXT, EXTERNAL_CONTEXT, META_REVIEW_CHECK_NAME):
            continue
        if not _TEST_NAME_RE.search(name):
            continue
        run_head = str(run.get("head_sha") or "")
        if run_head and run_head != head_sha:
            continue
        if foreign_check_run(run, repo):
            continue
        run_status = str(run.get("status") or "").strip().lower()
        conclusion = str(run.get("conclusion") or "").strip().lower()
        native_tests.append(
            {
                "name": name,
                "ok": run_status == "completed" and conclusion == "success",
                "kind": "check",
            }
        )
    for name, status in latest_statuses.items():
        if name in (HARNESS_CONTEXT, EXTERNAL_CONTEXT):
            continue
        if not _TEST_NAME_RE.search(name):
            continue
        state = str(status.get("state") or "").strip().lower()
        native_tests.append({"name": name, "ok": state == "success", "kind": "status"})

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
        "require_native_ci": require_native_ci,
        "require_external": require_external,
        "changed_files": list(changed_files) if changed_files is not None else None,
        "immune_paths": list(immune_paths),
    }
