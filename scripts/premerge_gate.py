#!/usr/bin/env python3
"""Deterministic, fail-closed gate for every automatic merge.

The gate itself is intentionally pure: callers collect evidence for the exact
head SHA and pass it to :func:`premerge_gate`.  Missing or ambiguous evidence
blocks the merge.  ``FORCE_MERGE`` is the only explicit bypass for evidence
checks and is reported as forced — but it never bypasses configured immune
paths: a complete changed-file list with no offenders is required before the
forced return, and incomplete evidence blocks even a forced merge.

Call-site coverage (every automatic merge path through this gate):
``publish/run.py`` direct merge, ``publish/revert.py`` revert merge,
``deploy/scaffold.py`` scaffold merge (``harness/verify`` attested only after
external verify + fresh meta-review pass), and ``scripts/chronicle.py``
``sync --merge`` (pinned merge only after the gate; without gate evidence it
fails closed and the PR stays open — chronicle has no native CI and no
``harness/verify`` producer yet, so its auto-merge blocks by design).

Mandatory named channels: a merge is only possible with a successful
``harness/verify`` status on the head SHA and, when the target requires an
independent external check (``require_external``), with ``external/verify``
too.  Native CI (``require_native_ci``) is proven by test/coverage-named
checks of the target repository itself: a check run produced by another
repository's workflow (verifier, mirror, …) is never counted as native CI.

Direct merges additionally use :func:`dispatch_and_wait_meta_review`.  That
helper requests a fresh independent review on the exact head SHA and waits for
its terminal verdict before the caller collects gate evidence.  The reviewer
identity is mandatory: ``META_REVIEW_APP_ID`` must be a positive numeric App
id and the verdict's ``app.id`` must match it exactly.  Slugs are never used
as identity and a missing ``app`` field is never accepted.

The request has two explicit contracts.  ``legacy`` keeps compatibility with
the deployed reviewer, which selects its kernel mode from a
``harness/issue-<n>`` branch and reads the issue from the PR repository.
``manual-channel`` is used for scaffold/chronicle/revert branches and for
issues in another repository; it carries a strict channel id and the exact
cross-repository issue coordinates.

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

from scripts.common import (
    GitHub,
    HarnessError,
    env,
    matches_any,
    redact_secret_values,
    redact_secrets,
)
from scripts.review_stream_dispatch import (
    select_review_stream,
    stream_payload_fields,
)


def _redact_text(text: Any) -> str:
    """P2 #9: динамические части ошибок/ревью не должны нести сырые секреты."""
    return redact_secret_values(redact_secrets(str(text)))

_TRUE_VALUES = {"1", "true", "yes", "on", "success", "passed", "ok"}
_TEST_NAME_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:test|tests|coverage)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_EXACT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_NUMERIC_APP_ID_RE = re.compile(r"^[1-9][0-9]*$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_MANUAL_CHANNEL_ID_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?$"
)
# Meta-review unavailable spellings: the deployed fah-verify writes
# ``meta-review: reviewer unavailable`` as the title and ``Verdict:
# `unavailable` `` as the summary; older runs used ``verdict=unavailable`` or
# ``verdict: unavailable``.  Markdown emphasis is stripped before matching.
_MARKDOWN_EMPHASIS = str.maketrans("", "", "`*_")
_REVIEW_UNAVAILABLE_RE = re.compile(
    r"reviewer\s+unavailable|verdict\s*[:=]?\s*unavailable"
)

# Mandatory named check channels (single source of truth for publish/pr.py,
# deploy/scaffold.py and every other merge path).
HARNESS_CONTEXT = "harness/verify"
EXTERNAL_CONTEXT = "external/verify"
META_REVIEW_CHECK_NAME = "meta-review"

# App identities.  The reviewer id is mandatory for every fresh review.
# Harness channel ids and native-CI ids are separate allowlists so a control
# plane App cannot masquerade as the target repository's native CI.
REVIEWER_APP_ENV = "META_REVIEW_APP_ID"
HARNESS_APP_ENV = "HARNESS_APP_ID"
NATIVE_CI_APP_IDS_ENV = "NATIVE_CI_APP_IDS"
DEFAULT_NATIVE_CI_APP_IDS = "15368"  # GitHub Actions app

# Commit statuses expose a creator login, but no App id.  Named channels are
# accepted only from the trusted harness bot; native test statuses only from
# the explicitly trusted native status creators.
STATUS_CREATOR_ENV = "HARNESS_STATUS_CREATOR"
NATIVE_STATUS_CREATORS_ENV = "HARNESS_NATIVE_STATUS_CREATORS"
DEFAULT_STATUS_CREATOR = "free-autonomy-harness-bot[bot]"
DEFAULT_NATIVE_STATUS_CREATORS = "github-actions[bot]"

# Reviewer request contracts.  ``legacy`` intentionally has no ``mode`` field
# in the repository_dispatch payload: that is the shape understood by the
# already deployed verifier.  The newer verifier treats an empty mode as
# ``auto``.  ``manual-channel`` is an explicit opt-in contract.
REVIEW_MODE_LEGACY = "legacy"
REVIEW_MODE_MANUAL_CHANNEL = "manual-channel"

# Ограниченный повтор чтения PR при расхождении exact-head перед диспатчем
# ревью: GitHub API может отдавать старый head SHA сразу после push ветки
# (read-after-write lag). Повторяем только mismatch при open PR и совпавшем
# head ref; closed/branch_mismatch/api_error/malformed — сразу fail-closed.
# Мусор/пусто/отрицательное в env -> дефолт (fail-closed от tight-loop).
STALE_HEAD_RETRIES_ENV = "HARNESS_PREMERGE_STALE_HEAD_RETRIES"
STALE_HEAD_RETRY_DELAY_ENV = "HARNESS_PREMERGE_STALE_HEAD_RETRY_DELAY_SECONDS"
DEFAULT_STALE_HEAD_RETRIES = 2
MAX_STALE_HEAD_RETRIES = 10
DEFAULT_STALE_HEAD_RETRY_DELAY_SECONDS = 0.5
MIN_STALE_HEAD_RETRY_DELAY_SECONDS = 0.05
MAX_STALE_HEAD_RETRY_DELAY_SECONDS = 5.0


def _env_int_bounded(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = str(env(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = int(raw, 10)
    except ValueError:
        return default
    if value < minimum or value > maximum:
        return default
    return value


def _env_float_bounded(
    name: str, default: float, *, minimum: float, maximum: float
) -> float:
    raw = str(env(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    # NaN/Inf отвергаем: только конечное значение в [minimum, maximum].
    if value != value or value in (float("inf"), float("-inf")):
        return default
    if value < minimum or value > maximum:
        return default
    return value


def _stale_head_retry_config() -> tuple[int, float]:
    retries = _env_int_bounded(
        STALE_HEAD_RETRIES_ENV,
        DEFAULT_STALE_HEAD_RETRIES,
        minimum=0,
        maximum=MAX_STALE_HEAD_RETRIES,
    )
    delay = _env_float_bounded(
        STALE_HEAD_RETRY_DELAY_ENV,
        DEFAULT_STALE_HEAD_RETRY_DELAY_SECONDS,
        minimum=MIN_STALE_HEAD_RETRY_DELAY_SECONDS,
        maximum=MAX_STALE_HEAD_RETRY_DELAY_SECONDS,
    )
    return retries, delay


class ReviewerUnavailableError(HarnessError):
    """No trustworthy verdict was produced; this is not a task rejection."""


def _head_sync_error(message: str, *, classification: str, head: str = "") -> HarnessError:
    # Local import avoids the module-level cycle: publish.pr imports gate
    # constants and evidence helpers, while the gate raises the publisher's
    # common transient exception for its exact-SHA pre-dispatch guard.
    from publish.pr import HeadSyncError

    return HeadSyncError(message, classification=classification, head=head)


def _review_output_text(run: Mapping[str, Any]) -> str:
    output = run.get("output")
    fields: list[str] = []
    if isinstance(output, Mapping):
        fields.extend(str(output.get(key) or "") for key in ("title", "summary", "text"))
    fields.extend(str(run.get(key) or "") for key in ("conclusion", "description"))
    # Недоверенный вывод ревьюера: редактим ДО обрезки [:800] и до вставки в
    # HarnessError/ReviewerUnavailableError, чтобы секрет не утёк в сообщении.
    return _redact_text("\n".join(fields).strip())


def _review_unavailable_text(text: str) -> bool:
    """Whether review output reports an unavailable reviewer.

    This is a transient infrastructure outcome, never a task rejection.  The
    markdown emphasis the verifier emits around the verdict is stripped first,
    so ``Verdict: `unavailable` `` and ``meta-review: reviewer unavailable``
    classify exactly like the legacy ``verdict=unavailable`` spellings.
    """
    normalized = str(text or "").casefold().translate(_MARKDOWN_EMPHASIS)
    return bool(_REVIEW_UNAVAILABLE_RE.search(normalized))


def select_review_mode(
    *,
    issue_repo: str,
    target_repo: str,
    branch: str,
    issue_number: int,
) -> str:
    """Choose the reviewer contract for one PR/issue relationship.

    The deployed reviewer supports the legacy kernel contract only for a local
    issue on an exact ``harness/issue-<n>`` branch.  Every other case (leaf,
    scaffold, chronicle, revert, or a cross-repository issue) must use the
    explicit manual-channel contract.
    """
    try:
        issue = int(issue_number)
    except (TypeError, ValueError):
        return REVIEW_MODE_MANUAL_CHANNEL
    if (
        str(issue_repo or "").casefold() == str(target_repo or "").casefold()
        and str(branch or "") == f"harness/issue-{issue}"
    ):
        return REVIEW_MODE_LEGACY
    return REVIEW_MODE_MANUAL_CHANNEL


def numeric_app_id(value: Any, label: str = "GitHub App id") -> str:
    """Return a positive numeric App id or fail closed.

    GitHub App slugs are intentionally unsupported: a slug can be renamed and
    is not the immutable identity exposed as ``app.id`` on check runs.
    """
    raw = str(value or "").strip()
    if not _NUMERIC_APP_ID_RE.fullmatch(raw):
        raise HarnessError(
            f"{label} must be a positive numeric app.id (slug is forbidden), got {raw!r}"
        )
    return raw


def _creator_set(value: Any, default: str) -> set[str]:
    raw = str(value or "").strip() or default
    return {
        item.strip().casefold()
        for item in raw.split(",")
        if item.strip()
    }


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


def _positive_int_segment(value: str) -> bool:
    # Length cap keeps int() away from absurd digit strings; real GitHub
    # run/job ids fit easily (and leading zeros remain accepted).
    return (
        bool(re.fullmatch(r"[0-9]+", value or ""))
        and len(value) <= 19
        and int(value) > 0
    )


def check_run_source_repo(run: Any) -> str:
    """Repository that produced a check run (empty when it cannot be proven).

    Only a strict GitHub Actions URL is accepted:
    ``https://github.com/<owner>/<repo>/actions/runs/<numeric-id>`` with
    optional tails ``/job/<numeric-id>`` and/or ``/attempts/<n>`` (in either
    order, each at most once — real check-run ``details_url`` values point
    at a job, e.g. ``.../actions/runs/123/job/456``).  A missing or malformed
    URL has unknown provenance and cannot satisfy a native gate.
    """
    if not isinstance(run, Mapping):
        return ""
    details_url = str(run.get("details_url") or "").strip()
    try:
        parsed = urlsplit(details_url)
    except ValueError:
        return ""
    if parsed.scheme.casefold() != "https" or parsed.netloc.casefold() != "github.com":
        return ""
    if parsed.query or parsed.fragment:
        return ""
    if not parsed.path.startswith("/"):
        return ""
    parts = parsed.path.strip("/").split("/") if parsed.path.strip("/") else []
    if len(parts) < 5 or any(not part for part in parts):
        return ""
    owner, repo, actions, runs, run_id = parts[:5]
    if actions.casefold() != "actions" or runs.casefold() != "runs":
        return ""
    if not _REPO_RE.fullmatch(f"{owner}/{repo}"):
        return ""
    if not _positive_int_segment(run_id):
        return ""
    seen_job = False
    seen_attempts = False
    index = 5
    while index < len(parts):
        tail = parts[index].casefold()
        if index + 1 >= len(parts) or not _positive_int_segment(parts[index + 1]):
            return ""
        if tail == "job" and not seen_job:
            seen_job = True
        elif tail == "attempts" and not seen_attempts:
            seen_attempts = True
        else:
            return ""
        index += 2
    return f"{owner}/{repo}"


def foreign_check_run(run: Any, repo: str) -> bool:
    """A check with missing or foreign source provenance is not native CI."""
    source = check_run_source_repo(run)
    return source.casefold() != str(repo or "").casefold()


def is_native_test_name(name: str) -> bool:
    """Whether a check/status name denotes a native test or coverage check."""
    return bool(_TEST_NAME_RE.search(str(name or "")))


def check_run_app_id(run: Any) -> str:
    """Numeric ``app.id`` of a check run (empty when it cannot be proven)."""
    if not isinstance(run, Mapping):
        return ""
    app = run.get("app")
    if not isinstance(app, Mapping):
        return ""
    try:
        return numeric_app_id(app.get("id"), "check run app.id")
    except HarnessError:
        return ""


def status_creator_login(status: Any) -> str:
    """Creator login attached to a commit status."""
    if not isinstance(status, Mapping):
        return ""
    creator = status.get("creator")
    if not isinstance(creator, Mapping):
        return ""
    return str(creator.get("login") or "").strip()


def _trusted_status(
    status: Any,
    repo: str,
    head_sha: str,
    allowed_creators: set[str],
) -> bool:
    """Whether a commit status is trusted evidence for the exact SHA.

    Statuses are collected from the SHA-bound ``GET /commits/{sha}/statuses``
    endpoint, so binding to ``head_sha`` is guaranteed by the endpoint and a
    per-status ``sha`` is *not* required (the real payload carries none).
    If a payload nevertheless carries a ``sha`` field it must not contradict
    the endpoint binding.  A trusted ``creator.login`` is always required:
    the combined-status payload has no creator and can never satisfy this.
    """
    if not isinstance(status, Mapping):
        return False
    if not str(head_sha or "").strip():
        return False
    status_sha = str(status.get("sha") or "").strip()
    if status_sha and status_sha != str(head_sha).strip():
        return False
    creator = status_creator_login(status)
    if not creator or creator.casefold() not in allowed_creators:
        return False
    return bool(str(repo or "").strip())


def _trusted_check_run(
    run: Any,
    repo: str,
    head_sha: str,
    allowed_app_ids: set[str],
) -> bool:
    """Whether a check run is bound to the exact SHA, source repo and App id."""
    if not isinstance(run, Mapping):
        return False
    if str(run.get("head_sha") or "").strip() != head_sha:
        return False
    if check_run_source_repo(run).casefold() != str(repo or "").casefold():
        return False
    app_id = check_run_app_id(run)
    return bool(app_id and app_id in allowed_app_ids)


def _status_record(
    status: Mapping[str, Any], repo: str, head_sha: str = ""
) -> dict[str, Any]:
    name = str(status.get("context") or status.get("name") or "").strip()
    state = str(status.get("state") or "").strip().lower()
    return {
        "name": name,
        "state": state,
        "ok": state == "success",
        "kind": "status",
        "creator": status_creator_login(status),
        "source_repo": str(repo or ""),
        # Real /statuses entries carry no per-status sha; the SHA-bound
        # endpoint (see fetch_commit_statuses) supplies the binding.
        "head_sha": str(status.get("sha") or head_sha or ""),
        "trusted": True,
    }


def _check_record(run: Mapping[str, Any], repo: str) -> dict[str, Any]:
    status = str(run.get("status") or "").strip().lower()
    conclusion = str(run.get("conclusion") or "").strip().lower()
    return {
        "name": str(run.get("name") or "").strip(),
        "id": str(run.get("id") or "").strip(),
        "status": status,
        "conclusion": conclusion,
        "ok": status == "completed" and conclusion == "success",
        "kind": "check",
        "app_id": check_run_app_id(run),
        "source_repo": check_run_source_repo(run),
        "head_sha": str(run.get("head_sha") or ""),
        "trusted": True,
    }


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


def _immune_reasons(inputs: Mapping[str, Any]) -> list[str]:
    """Immune-path blockers, evaluated BEFORE any FORCE_MERGE bypass.

    When immune paths are configured the caller must supply a complete
    changed-file list with no offenders; unknown/incomplete files fail
    closed — including for forced merges. A forced merge must never be able
    to touch control-plane paths (e.g. ``manage-settings/``, ``verify/``)
    just because evidence collection was skipped.
    """
    reasons: list[str] = []
    immune_paths = inputs.get("immune_paths")
    if isinstance(immune_paths, str):
        immune_paths = [immune_paths]
    if not (
        isinstance(immune_paths, Sequence)
        and not isinstance(immune_paths, (str, bytes))
    ):
        return reasons
    patterns = [str(path) for path in immune_paths if str(path).strip()]
    if not patterns:
        return reasons
    changed = inputs.get("changed_files")
    complete = inputs.get("changed_files_complete")
    if complete is False or changed is None:
        reasons.append("immune paths are configured but changed files are unknown")
        return reasons
    if isinstance(changed, str):
        changed = [changed]
    if not isinstance(changed, Sequence) or isinstance(changed, (str, bytes)):
        reasons.append("changed_files are invalid")
        return reasons
    paths = [str(path) for path in changed]
    if not paths or any(not path.strip() for path in paths):
        reasons.append("changed_files are invalid")
        return reasons
    if len(set(paths)) != len(paths):
        reasons.append("changed_files are invalid or contain duplicates")
        return reasons
    offenders = sorted({path for path in paths if matches_any(path, patterns)})
    if offenders:
        reasons.append("immune paths touched: " + ", ".join(offenders))
    return reasons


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
        Explicit ``FORCE_MERGE`` bypass for evidence checks.  It is NOT a
        bypass for immune paths: when immune paths are configured, a
        complete changed-file list with no offenders is still required
        (evaluated before the forced return) and incomplete evidence blocks
        even a forced merge.
    ``changed_files`` / ``immune_paths``
        When immune paths are configured, every changed file must avoid them;
        unknown changed files block the merge (fail-closed, forced included).

    Returns ``(ok, reasons)``.  ``reasons`` is empty for a normal successful
    gate and explains every failed condition otherwise.
    """
    if not isinstance(inputs, Mapping):
        return False, ["inputs are missing or invalid"]

    # Immune paths are checked BEFORE the forced bypass: FORCE_MERGE waives
    # evidence checks, never control-plane path protection.
    immune_reasons = _immune_reasons(inputs)
    if _explicit_true(inputs.get("force_merge")):
        if immune_reasons:
            return False, immune_reasons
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

    reasons.extend(immune_reasons)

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
    message = _redact_text(
        f"premerge gate blocked {where}: {detail} | premerge_gate={payload}"
    )
    print(message, file=sys.stderr)
    return HarnessError(message)


def _review_run_id(run: Mapping[str, Any]) -> str:
    return str(run.get("id") or "")


def _review_run_sort_key(run: Mapping[str, Any]) -> int:
    try:
        return int(_review_run_id(run) or 0)
    except ValueError:
        return 0


def _review_source_matches(run: Mapping[str, Any], verify_repo: str) -> bool:
    """A fresh verdict must point at the independent verifier workflow."""
    return check_run_source_repo(run).casefold() == str(verify_repo or "").casefold()


def _review_app_matches(run: Mapping[str, Any], reviewer_app: str) -> bool:
    """Whether the check run was created by the configured numeric reviewer App."""
    if not isinstance(run, Mapping):
        return False
    app = run.get("app")
    if not isinstance(app, Mapping):
        return False
    try:
        actual = numeric_app_id(app.get("id"), "review check run app.id")
        wanted = numeric_app_id(reviewer_app, "META_REVIEW_APP_ID")
    except HarnessError:
        return False
    return actual == wanted


def _validate_review_context(
    *,
    mode: str,
    repo: str,
    pr_number: int,
    head_sha: str,
    channel_id: str,
    issue_repo: str,
    issue_number: int,
    head_ref: str,
) -> tuple[str, str, int]:
    """Validate one explicit reviewer request contract."""
    if mode not in (REVIEW_MODE_LEGACY, REVIEW_MODE_MANUAL_CHANNEL):
        raise HarnessError(f"unsupported meta-review mode {mode!r}")
    if not _REPO_RE.fullmatch(repo):
        raise HarnessError(f"meta-review target repository is invalid: {repo!r}")
    if int(pr_number) <= 0:
        raise HarnessError("meta-review requires a positive PR number")
    if not _EXACT_SHA_RE.fullmatch(head_sha):
        raise HarnessError(
            "meta-review requires an exact 40-character lowercase head SHA"
        )

    issue_repo = str(issue_repo or "").strip().rstrip("/")
    try:
        issue_number = int(issue_number or 0)
    except (TypeError, ValueError) as exc:
        raise HarnessError("meta-review issue number must be numeric") from exc
    if bool(issue_repo) != bool(issue_number):
        raise HarnessError(
            "meta-review issue context requires both issue_repo and issue_number"
        )
    if issue_repo and not _REPO_RE.fullmatch(issue_repo):
        raise HarnessError(
            f"meta-review issue repository must be owner/name, got {issue_repo!r}"
        )
    if issue_number < 0:
        raise HarnessError("meta-review issue number must be positive")

    if mode == REVIEW_MODE_LEGACY:
        if not issue_repo or issue_number <= 0:
            raise HarnessError(
                "legacy meta-review requires an explicit issue repo and number"
            )
        if issue_repo.casefold() != repo.casefold():
            raise HarnessError(
                "legacy meta-review only supports an issue in the target repository; "
                "use manual-channel for a cross-repository issue"
            )
        if head_ref != f"harness/issue-{issue_number}":
            raise HarnessError(
                "legacy meta-review requires an exact harness/issue-<number> branch, "
                f"got {head_ref!r}"
            )
        channel_id = ""
    else:
        if not _MANUAL_CHANNEL_ID_RE.fullmatch(str(channel_id or "")):
            raise HarnessError(
                "manual-channel meta-review requires a strict lowercase channel_id"
            )
    return mode, issue_repo, issue_number


def _validated_stream_selection(
    value: Any,
) -> tuple[int | None, list[int] | None, str | None]:
    """Validate the stream selection returned by the dispatcher.

    Stream selection is an optimisation, not a gate, so a malformed result
    must never leak a traceback or a partially wrong payload: anything that is
    not the documented ``(stream, busy, fallbacks)`` shape is rejected here and
    the caller turns it into a fail-closed reviewer-unavailable verdict.
    """
    if not isinstance(value, tuple) or len(value) != 3:
        raise ValueError(f"expected a 3-tuple, got {value!r}")
    stream, busy, fallbacks = value
    if stream is not None and (
        isinstance(stream, bool) or not isinstance(stream, int) or stream < 1
    ):
        raise ValueError(f"invalid stream {stream!r}")
    if busy is not None and (
        not isinstance(busy, list)
        or any(
            isinstance(sid, bool) or not isinstance(sid, int) or sid < 1
            for sid in busy
        )
    ):
        raise ValueError(f"invalid busy stream list {busy!r}")
    if fallbacks is not None and not isinstance(fallbacks, str):
        raise ValueError(f"invalid fallback streams {fallbacks!r}")
    return stream, busy, fallbacks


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
    mode: str = REVIEW_MODE_LEGACY,
    channel_id: str = "",
    issue_repo: str = "",
    issue_number: int = 0,
    head_ref: str = "",
) -> dict[str, Any]:
    """Request and wait for a fresh independent review on one exact head SHA.

    The pre-dispatch check-run IDs are excluded from the wait.  Consequently an
    old successful review on the same commit cannot satisfy a newly requested
    review.  The accepted run must be completed with ``success``, name
    ``meta-review``, carry the exact ``head_sha``, point to a workflow run in
    the verifier repository and have the mandatory numeric reviewer App id.

    ``legacy`` is compatible with the deployed reviewer: it requires an issue
    in the PR repository and a ``harness/issue-<n>`` branch.  ``manual-channel``
    is the explicit contract for scaffold/chronicle/revert and cross-repository
    issues; it carries a strict channel id and optional paired issue context.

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
    reviewer_app = numeric_app_id(reviewer_app, "META_REVIEW_APP_ID")
    mode, issue_repo, issue_number = _validate_review_context(
        mode=str(mode or "").strip().lower(),
        repo=repo,
        pr_number=int(pr_number),
        head_sha=head_sha,
        channel_id=str(channel_id or "").strip(),
        issue_repo=issue_repo,
        issue_number=issue_number,
        head_ref=str(head_ref or "").strip(),
    )

    # Refuse to spend a reviewer run on a payload already contradicted by the
    # PR.  Legacy lightweight test doubles expose only check_runs; the real
    # GitHub client always implements get_pull and therefore always takes this
    # fail-closed path.
    get_pull = getattr(target_api, "get_pull", None)
    if callable(get_pull):
        stale_retries, stale_delay = _stale_head_retry_config()
        total_attempts = stale_retries + 1
        actual_head = ""
        fresh_pr: Any = None
        for attempt in range(1, total_attempts + 1):
            try:
                fresh_pr = get_pull(repo, int(pr_number))
            except Exception as exc:  # noqa: BLE001 — no fresh PR proof, no dispatch
                raise _head_sync_error(
                    _redact_text(
                        f"cannot re-read PR {repo}#{pr_number} before meta-review: {exc}"
                    ),
                    classification="api_error",
                    head=head_sha,
                ) from exc
            if not isinstance(fresh_pr, Mapping):
                raise _head_sync_error(
                    f"malformed PR payload before meta-review for {repo}#{pr_number}",
                    classification="api_error",
                    head=head_sha,
                )
            state = str(fresh_pr.get("state") or "open").strip().lower()
            actual_ref = str((fresh_pr.get("head") or {}).get("ref") or "")
            actual_head = str((fresh_pr.get("head") or {}).get("sha") or "")
            if state != "open":
                raise _head_sync_error(
                    f"PR {repo}#{pr_number} is {state}; meta-review dispatch blocked",
                    classification="pr_closed",
                    head=head_sha,
                )
            if head_ref and actual_ref and actual_ref != head_ref:
                raise _head_sync_error(
                    f"PR {repo}#{pr_number} head ref mismatch: {actual_ref} != {head_ref}",
                    classification="branch_mismatch",
                    head=head_sha,
                )
            if actual_head == head_sha:
                break
            if attempt < total_attempts:
                # Backoff with cap: первая пауза stale_delay, далее x2.
                wait = min(
                    stale_delay * (2 ** (attempt - 1)),
                    MAX_STALE_HEAD_RETRY_DELAY_SECONDS,
                )
                time.sleep(wait)
                continue
            raise _head_sync_error(
                f"PR {repo}#{pr_number} pre-dispatch head mismatch after "
                f"{attempt} attempts: payload={head_sha} api={actual_head}; "
                f"reviewer was not dispatched",
                classification="stale_api",
                head=head_sha,
            )

    try:
        before = target_api.check_runs(repo, head_sha) or []
    except Exception as exc:  # noqa: BLE001 — inability to prove freshness is transient
        raise ReviewerUnavailableError(
            _redact_text(
                f"cannot inspect existing meta-review runs before dispatch: {exc}"
            )
        ) from exc

    previous_ids: set[str] = set()
    for run in before:
        if not isinstance(run, Mapping):
            continue
        if str(run.get("name") or "") != META_REVIEW_CHECK_NAME:
            continue
        run_id = _review_run_id(run)
        if not run_id.isdigit() or int(run_id) <= 0:
            raise HarnessError(
                "cannot identify an existing meta-review run; fresh-review proof is ambiguous"
            )
        previous_ids.add(run_id)

    client_payload: dict[str, Any] = {
        "repo": repo,
        "pr": int(pr_number),
        "head_sha": head_sha,
    }
    if mode == REVIEW_MODE_MANUAL_CHANNEL:
        client_payload.update(
            {
                "mode": REVIEW_MODE_MANUAL_CHANNEL,
                "channel_id": channel_id,
            }
        )
        if issue_repo:
            client_payload["issue_repo"] = issue_repo
            client_payload["issue_number"] = issue_number
    else:
        # The deployed reviewer ignores these fields, but carrying the exact
        # coordinates makes the legacy contract explicit and prevents a
        # cross-repository issue from being silently treated as local.
        client_payload["issue_repo"] = issue_repo
        client_payload["issue_number"] = issue_number

    verify_api = GitHub(verify_token)
    # Выбор потока ревью (схема владельца 2026-12-17): свободный поток с
    # наименьшим номером по live active meta-review runs. Сбой API —
    # dispatch без stream-полей (ревьюер выберет поток сам); на гейт это
    # не влияет.
    try:
        selection = select_review_stream(verify_api, verify_repo)
    except Exception as exc:  # noqa: BLE001 — unavailable reviewer is not a task reject
        raise ReviewerUnavailableError(
            _redact_text(
                f"cannot select meta-review stream for {repo}#{pr_number} @ "
                f"{head_sha[:12]}: {exc}"
            )
        ) from exc
    try:
        stream, assumed_active, fallback_streams = _validated_stream_selection(
            selection
        )
    except ValueError as exc:
        raise ReviewerUnavailableError(
            _redact_text(
                f"meta-review stream selection returned malformed data for "
                f"{repo}#{pr_number} @ {head_sha[:12]}: {exc}"
            )
        ) from exc
    client_payload.update(
        stream_payload_fields(stream, assumed_active, fallback_streams)
    )
    if stream is None:
        if assumed_active is None:
            print(
                "meta-review stream selection failed (verify API unavailable) "
                f"for {repo}#{pr_number}; dispatching without stream",
                file=sys.stderr,
            )
        else:
            print(
                f"meta-review streams exhausted (busy={assumed_active}) "
                f"for {repo}#{pr_number}; dispatching without stream",
                file=sys.stderr,
            )
    try:
        verify_api.post(
            f"/repos/{verify_repo}/dispatches",
            {
                "event_type": META_REVIEW_CHECK_NAME,
                "client_payload": client_payload,
            },
        )
    except Exception as exc:  # noqa: BLE001 — unavailable reviewer is not a task reject
        raise ReviewerUnavailableError(
            _redact_text(
                f"cannot dispatch meta-review for {repo}#{pr_number} @ "
                f"{head_sha[:12]}: {exc}"
            )
        ) from exc

    deadline = time.monotonic() + max(0, int(timeout))
    last_reason = "fresh meta-review run was not observed"
    while True:
        try:
            runs = target_api.check_runs(repo, head_sha) or []
        except Exception as exc:  # noqa: BLE001 — transient read failures fail closed
            last_reason = _redact_text(f"cannot read meta-review runs: {exc}")
            runs = []

        fresh: list[Mapping[str, Any]] = []
        for run in runs:
            if not isinstance(run, Mapping):
                continue
            if str(run.get("name") or "") != META_REVIEW_CHECK_NAME:
                continue
            run_id = _review_run_id(run)
            if not run_id.isdigit() or int(run_id) <= 0:
                raise HarnessError("fresh meta-review run has no valid numeric id")
            if run_id in previous_ids:
                continue
            if str(run.get("head_sha") or "") != head_sha:
                raise HarnessError(
                    "fresh meta-review run has no matching exact head SHA"
                )
            if not _review_source_matches(run, verify_repo):
                raise HarnessError(
                    "fresh meta-review run is not from the configured verifier repository "
                    "or has no valid details_url"
                )
            if not _review_app_matches(run, reviewer_app):
                raise HarnessError(
                    "fresh meta-review run was not created by the configured "
                    f"numeric reviewer app ({reviewer_app})"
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
                review_text = _review_output_text(latest)
                lowered = review_text.casefold()
                if "head sha mismatch" in lowered or "head_sha mismatch" in lowered:
                    raise _head_sync_error(
                        f"meta-review observed a transient head mismatch for "
                        f"{repo}#{pr_number} @ {head_sha}: {review_text[:800]}",
                        classification="stale_api",
                        head=head_sha,
                    )
                if _review_unavailable_text(review_text):
                    raise ReviewerUnavailableError(
                        f"meta-review unavailable for {repo}#{pr_number} @ "
                        f"{head_sha[:12]} (run {run_id}): {review_text[:800]}"
                    )
                # A substantive reject on the exact SHA follows the existing
                # cached-reject policy: no implicit retry is performed here.
                raise HarnessError(
                    f"meta-review failed for {repo}#{pr_number} @ {head_sha[:12]} "
                    f"(run {run_id}, conclusion={conclusion or 'none'})"
                )
            last_reason = f"meta-review run {run_id} is not completed (status={status})"

        if time.monotonic() >= deadline:
            raise ReviewerUnavailableError(
                f"timeout waiting for fresh meta-review on {head_sha[:12]}: {last_reason}"
            )
        time.sleep(max(0.2, int(poll)))


def fetch_commit_statuses(api: Any, repo: str, head_sha: str) -> list[Any]:
    """Creator-bearing statuses for one exact SHA, as a plain list.

    Preferred source is ``api.commit_statuses(repo, head_sha)`` — the real
    client backs it with ``GET /repos/{repo}/commits/{sha}/statuses``, whose
    entries carry ``creator.login`` and are bound to the SHA by the endpoint.
    ``list_statuses``/``statuses`` spellings are accepted for test doubles.

    ``combined_status`` is only a fallback for API objects without the list
    method (legacy test doubles): its real payload has neither per-status
    ``sha`` nor ``creator``, so :func:`_trusted_status` still fails closed
    on it.  A ``Mock``-style unconfigured list method (non-sequence result)
    likewise falls back instead of masquerading as evidence.
    """
    for method_name in ("commit_statuses", "list_statuses", "statuses"):
        method = getattr(api, method_name, None)
        if not callable(method):
            continue
        result = method(repo, head_sha)
        if isinstance(result, Mapping):
            raw = result.get("statuses") or []
            if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
                return list(raw)
            continue
        if isinstance(result, Sequence) and not isinstance(result, (str, bytes)):
            return list(result)
        # Unconfigured mock / malformed shape: fall through to combined.
        continue
    payload = api.combined_status(repo, head_sha) or {}
    if isinstance(payload, Mapping):
        raw_statuses = payload.get("statuses") or []
        if isinstance(raw_statuses, Sequence) and not isinstance(
            raw_statuses, (str, bytes)
        ):
            return list(raw_statuses)
    return []


def _latest_statuses(statuses: Sequence[Any]) -> dict[str, dict[str, Any]]:
    """Latest status per context, regardless of creator."""
    latest: dict[str, dict[str, Any]] = {}
    for status in statuses:
        if not isinstance(status, Mapping):
            continue
        name = str(status.get("context") or status.get("name") or "").strip()
        if not name:
            continue
        current = latest.get(name)
        stamp = str(
            status.get("updated_at")
            or status.get("created_at")
            or ""
        )
        current_stamp = str(
            (current or {}).get("updated_at")
            or (current or {}).get("created_at")
            or ""
        )
        if current is None or (stamp and stamp >= current_stamp):
            latest[name] = dict(status)
    return latest


def _app_id_set(value: Any, default: str = "") -> set[str]:
    """Parse a comma-separated numeric App-id allowlist."""
    raw = str(value or "").strip() or default
    out: set[str] = set()
    for item in raw.split(","):
        candidate = item.strip()
        if not candidate:
            continue
        out.add(numeric_app_id(candidate, "GitHub App id"))
    return out


def _trusted_review_evidence(
    check_runs: Sequence[Any],
    *,
    review_run_id: int | str | None,
    review_repo: str,
    head_sha: str,
    reviewer_app_id: str,
) -> dict[str, Any] | None:
    """Return the exact fresh reviewer run if every identity field matches."""
    if review_run_id is None:
        return None
    wanted = str(review_run_id).strip()
    try:
        reviewer_app = numeric_app_id(reviewer_app_id, "META_REVIEW_APP_ID")
    except HarnessError:
        return None
    for run in check_runs:
        if not isinstance(run, Mapping):
            continue
        if _review_run_id(run) != wanted:
            continue
        if str(run.get("name") or "") != META_REVIEW_CHECK_NAME:
            continue
        if str(run.get("head_sha") or "") != head_sha:
            continue
        if not _review_source_matches(run, review_repo):
            continue
        if not _review_app_matches(run, reviewer_app):
            continue
        record = _check_record(run, review_repo)
        record["source_repo"] = str(review_repo or "")
        return record
    return None


def collect_premerge_inputs(
    api: Any,
    repo: str,
    head_sha: str,
    *,
    finished: bool,
    force_merge: bool,
    review_run_id: int | str | None = None,
    review_repo: str = "",
    reviewer_app_id: str | int | None = None,
    require_native_ci: bool = True,
    require_external: bool = False,
    changed_files: Sequence[str] | None = None,
    changed_files_complete: bool | None = None,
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
            # Creator-bearing statuses from the SHA-bound list endpoint;
            # the combined payload has no creator and could never pass.
            statuses = fetch_commit_statuses(api, repo, head_sha)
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

    reviewer_app = str(
        reviewer_app_id
        if reviewer_app_id is not None
        else env(REVIEWER_APP_ENV, "")
    ).strip()
    if reviewer_app:
        reviewer_app = numeric_app_id(reviewer_app, "META_REVIEW_APP_ID")
    # Named-channel check runs and native CI come from different Apps.  Never
    # reuse the reviewer identity as an implicit harness-channel identity: the
    # workflow must configure HARNESS_APP_ID explicitly.
    harness_apps = _app_id_set(env(HARNESS_APP_ENV, ""))
    native_apps = _app_id_set(
        env(NATIVE_CI_APP_IDS_ENV, ""), DEFAULT_NATIVE_CI_APP_IDS
    )
    channel_creators = _creator_set(
        env(STATUS_CREATOR_ENV, "") or env("HARNESS_BOT_LOGIN", ""),
        DEFAULT_STATUS_CREATOR,
    )
    native_creators = _creator_set(
        env(NATIVE_STATUS_CREATORS_ENV, ""),
        DEFAULT_NATIVE_STATUS_CREATORS,
    )

    latest = _latest_statuses(statuses)
    checks: list[dict[str, Any]] = []
    native_tests: list[dict[str, Any]] = []
    for name, status in latest.items():
        creator = status_creator_login(status)
        creator_key = creator.casefold()
        if name in (HARNESS_CONTEXT, EXTERNAL_CONTEXT):
            if creator_key in channel_creators and _trusted_status(
                status, repo, head_sha, channel_creators
            ):
                checks.append(_status_record(status, repo, head_sha))
        if (
            is_native_test_name(name)
            and creator_key in native_creators
            and _trusted_status(status, repo, head_sha, native_creators)
        ):
            record = _status_record(status, repo, head_sha)
            checks.append(record)
            native_tests.append(record)

    for run in check_runs:
        if not isinstance(run, Mapping):
            continue
        name = str(run.get("name") or "").strip()
        if name == META_REVIEW_CHECK_NAME:
            continue
        if name in (HARNESS_CONTEXT, EXTERNAL_CONTEXT):
            # A native Actions workflow in the target must not be able to
            # impersonate the harness channel merely by choosing its name.
            if _trusted_check_run(run, repo, head_sha, harness_apps):
                checks.append(_check_record(run, repo))
            continue
        if _trusted_check_run(run, repo, head_sha, native_apps):
            conclusion = str(run.get("conclusion") or "").strip().lower()
            # Optional target jobs (register/reconcile/cleanup in
            # target-register.yml and the like) are ``skipped`` when their
            # ``if:`` does not match; a skipped optional job is not a merge
            # requirement.  Test/coverage-named native checks stay mandatory
            # even when skipped (as do the named channels above), and every
            # other conclusion (failure/cancelled/timed_out/...) still blocks.
            if conclusion == "skipped" and not is_native_test_name(name):
                continue
            record = _check_record(run, repo)
            checks.append(record)
            if is_native_test_name(name):
                native_tests.append(record)

    review_record = _trusted_review_evidence(
        check_runs,
        review_run_id=review_run_id,
        review_repo=review_repo or env("VERIFY_REPO", ""),
        head_sha=head_sha,
        reviewer_app_id=reviewer_app,
    )
    if review_record is not None:
        checks.append(review_record)

    review_success = bool(
        review_record
        and review_record.get("ok") is True
        and str(review_record.get("name") or "").strip().lower()
        == META_REVIEW_CHECK_NAME
    )
    complete = (
        bool(changed_files_complete)
        if changed_files_complete is not None
        else changed_files is not None
    )
    return {
        "repo": repo,
        "head_sha": head_sha,
        "checks": checks,
        "native_tests": native_tests,
        "review_success": review_success,
        "finished": finished,
        "force_merge": force_merge,
        "require_native_ci": require_native_ci,
        "require_external": require_external,
        "changed_files": list(changed_files) if changed_files is not None else None,
        "changed_files_complete": complete,
        "immune_paths": list(immune_paths),
    }


def fetch_pull_changed_files(
    api: Any,
    repo: str,
    pr_number: int,
    *,
    max_pages: int = 100,
    expected_count: int | None = None,
) -> list[str]:
    """Return a complete, validated PR file list or fail closed.

    The GitHub client paginates ``pulls/<n>/files``.  Any API error, malformed
    page, empty list or duplicate filename is an error: an unknown file set can
    never be used to prove that immune paths were untouched.
    """
    if not _REPO_RE.fullmatch(str(repo or "")):
        raise HarnessError(f"invalid repository for PR files: {repo!r}")
    if int(pr_number) <= 0:
        raise HarnessError("invalid PR number for changed files")
    if expected_count is not None:
        if isinstance(expected_count, bool) or not isinstance(expected_count, int):
            raise HarnessError(
                f"GitHub returned an invalid changed-file count for {repo}#{pr_number}"
            )
        if expected_count < 0:
            raise HarnessError(
                f"GitHub returned an invalid changed-file count for {repo}#{pr_number}"
            )
    if not hasattr(api, "pull_files"):
        raise HarnessError("GitHub client cannot enumerate PR files")
    try:
        raw = api.pull_files(str(repo), int(pr_number), max_pages=max_pages)
    except HarnessError:
        raise
    except Exception as exc:  # noqa: BLE001 — API failure must not become []
        raise HarnessError(
            _redact_text(
                f"cannot enumerate changed files for {repo}#{pr_number}: {exc}"
            )
        ) from exc
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise HarnessError(
            f"GitHub returned an invalid changed-files payload for {repo}#{pr_number}"
        )
    files: list[str] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise HarnessError(
                f"GitHub returned a malformed changed-files entry for {repo}#{pr_number}"
            )
        filename = str(item.get("filename") or "").strip()
        if not filename:
            raise HarnessError(
                f"GitHub returned a changed file without filename for {repo}#{pr_number}"
            )
        files.append(filename)
    if not files:
        raise HarnessError(f"PR {repo}#{pr_number} has no provable changed files")
    if len(set(files)) != len(files):
        raise HarnessError(f"PR {repo}#{pr_number} changed-file list contains duplicates")
    if expected_count is not None and len(files) != expected_count:
        raise HarnessError(
            f"PR {repo}#{pr_number} changed-file list is incomplete: "
            f"expected {expected_count}, got {len(files)}"
        )
    return files
