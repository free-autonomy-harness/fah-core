#!/usr/bin/env python3
"""publish/revert: откат merge commit отдельным PR."""
from __future__ import annotations

import shutil
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publish.apply import clone_target, head_sha, push_branch  # noqa: E402
from publish.merge import merge_pr  # noqa: E402
from publish.pr import (  # noqa: E402
    EXTERNAL_CONTEXT,
    set_status,
    status_marker,
    wait_for_checks,
)
from scripts.common import (  # noqa: E402
    GIVE_UP_LABEL,
    GitHub,
    HarnessError,
    env,
    git,
    truthy,
)
from scripts.premerge_gate import (  # noqa: E402
    REVIEW_MODE_MANUAL_CHANNEL,
    collect_premerge_inputs,
    dispatch_and_wait_meta_review,
    fetch_pull_changed_files,
    gate_block_error,
    gate_verdict,
    premerge_gate,
)
from verify.run import verify as run_verify  # noqa: E402


def give_up_is_active(core: GitHub, repo: str, issue: int) -> bool:
    """Terminal give-up guard: reuse the canonical publish/run semantics.

    Imported lazily because ``publish.run`` imports this module at top level
    (circular import otherwise).  A failed live label read is fail-closed.
    """
    from publish.run import give_up_is_active as run_give_up_is_active

    return run_give_up_is_active(core, repo, issue)

# Видимая пометка обхода gate: попадает в issue (reason отчёта об ошибке) и в
# progress-блок, чтобы FORCE_MERGE-merge не выглядел обычным merge.
FORCED_REVERT_NOTE = (
    "Внимание: merge выполнен с FORCE_MERGE — premerge gate обойдён "
    "(свидетельства были неполными, см. merge commit)."
)


def merge_pr_with_gate(
    api: GitHub,
    repo: str,
    number: int,
    sha: str,
    *,
    core: GitHub | None = None,
    issue_repo: str = "",
    issue_number: int = 0,
    gate_inputs: dict[str, Any],
    title: str | None = None,
    message: str | None = None,
    wait_checks: Callable[[str], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Merge a revert only after the shared deterministic pre-merge gate."""
    forced = truthy(str(gate_inputs.get("force_merge")))
    if not forced and str(gate_inputs.get("head_sha") or "") != sha:
        raise HarnessError(
            "premerge gate blocked revert merge: head_sha does not match merge SHA"
        )

    ok, reasons = premerge_gate(gate_inputs)
    if not ok:
        raise gate_block_error("revert merge", gate_inputs, (ok, list(reasons)))

    # Terminal guard принадлежит самому merge-helper (как в publish/run.py):
    # прямой вызов и FORCE_MERGE тоже обязаны быть fail-closed.
    if core is None or not issue_repo or int(issue_number or 0) <= 0:
        raise HarnessError(
            "revert merge blocked: cannot verify give-up (core issue context missing)"
        )
    if give_up_is_active(core, issue_repo, int(issue_number)):
        raise HarnessError(
            f"issue #{issue_number}: merge blocked by {GIVE_UP_LABEL} "
            "or unavailable live labels"
        )

    if forced:
        marker = "Premerge gate: forced merge (FORCE_MERGE)."
        message = f"{message}\n\n{marker}" if message else marker
    result = merge_pr(
        api, repo, number, sha, title=title, message=message, wait_checks=wait_checks
    )
    if isinstance(result, dict):
        result = {**result, "premerge_gate": gate_verdict(gate_inputs, (ok, list(reasons)))}
    return result


def verify_revert_copy(target: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    """Run the manifest checks on an isolated copy of the exact revert commit."""
    copy = target.parent / "revert-verify-copy"
    shutil.copytree(target, copy)
    try:
        return run_verify(copy, manifest)
    finally:
        shutil.rmtree(copy, ignore_errors=True)


def revert_verify_succeeded(report: dict[str, Any]) -> bool:
    """A revert status is successful only after real checks all passed."""
    if not isinstance(report, dict) or report.get("ok") is not True:
        return False
    checks = report.get("checks")
    if not isinstance(checks, list) or not checks:
        return False
    return all(
        isinstance(check, dict) and check.get("ok") is True
        for check in checks
    )


def revert_verify_description(report: dict[str, Any]) -> str:
    if not isinstance(report, dict):
        return "revert verify failed"
    checks = report.get("checks")
    if not isinstance(checks, list) or not checks:
        return "revert verify has no checks"
    details = ", ".join(
        (
            f"{check.get('name') or 'check'}="
            f"{'ok' if check.get('ok') is True else 'fail'}"
        )
        if isinstance(check, dict)
        else "check=fail"
        for check in checks
    )
    if report.get("ok") is not True:
        return "revert verify failed: " + (details or "no successful report")
    return "revert verify: " + details


def revert_merge(
    api: GitHub,
    repo: str,
    merge_sha: str,
    branch: str,
    token: str,
    manifest: dict[str, Any],
    reason: str,
    run_url: str | None = None,
    *,
    core: GitHub | None = None,
    issue_repo: str = "",
    issue_number: int = 0,
) -> dict[str, Any]:
    if core is None:
        core_token = env("CORE_TOKEN")
        if core_token:
            core = GitHub(core_token)
    if not issue_repo:
        issue_repo = env("ISSUE_REPO")
    workdir = Path(tempfile.mkdtemp(prefix="harness-revert-"))
    target = workdir / "target"
    try:
        clone_target(repo, branch, target, token, depth=0)
        proc = git(target, "revert", "--no-edit", merge_sha, check=False)
        if proc.returncode != 0:
            git(target, "revert", "--abort", check=False)
            proc = git(target, "revert", "-m", "1", "--no-edit", merge_sha, check=False)
        if proc.returncode != 0:
            raise HarnessError(f"git revert failed: {proc.stderr[-4000:]}")

        sha = head_sha(target)

        # ``harness/verify=success`` is evidence, not a decoration.  Run the
        # real manifest checks on the exact revert commit before publishing the
        # status; an empty/failed report must never be turned into success.
        try:
            verify_report = verify_revert_copy(target, manifest)
        except Exception as exc:  # noqa: BLE001 — verification failure blocks merge
            verify_report = {
                "ok": False,
                "checks": [],
                "error": f"{type(exc).__name__}: {str(exc)[:500]}",
            }
        verify_ok = revert_verify_succeeded(verify_report)

        revert_branch = f"harness/revert-{merge_sha[:12]}"
        pushed_sha = push_branch(target, revert_branch, token)
        if isinstance(pushed_sha, str) and pushed_sha and pushed_sha != sha:
            raise HarnessError(
                "revert head changed while publishing; local verify evidence is stale"
            )
        pr = api.create_pull(
            repo,
            f"Revert harness merge {merge_sha[:12]}",
            revert_branch,
            branch,
            f"Автоматический revert.\n\nПричина: {reason}\n\nИсходный merge: {merge_sha}",
        )
        set_status(
            api,
            repo,
            sha,
            "success" if verify_ok else "failure",
            revert_verify_description(verify_report),
            run_url,
        )
        if not verify_ok:
            raise HarnessError(
                "revert verify failed: " + revert_verify_description(verify_report)
            )

        verify_repo = env("VERIFY_REPO") or ""
        verify_token = env("VERIFY_TOKEN") or ""
        external_enabled = bool(
            verify_repo and verify_token and manifest.get("require_external_verify", False)
        )
        external_since = None
        if external_enabled:
            # Revert не имеет artifact: проверяем уже запушенный коммит.
            # Метка снята ДО dispatch: wait_for_checks засчитает только
            # external/verify с created_at строго больше неё.
            try:
                pending = set_status(
                    api,
                    repo,
                    sha,
                    "pending",
                    "external verify dispatched",
                    run_url,
                    context=EXTERNAL_CONTEXT,
                )
            except HarnessError as exc:
                raise HarnessError(
                    f"cannot set {EXTERNAL_CONTEXT}=pending before dispatch: {exc}; "
                    "merge is not allowed without a fresh external check"
                ) from exc
            external_since = status_marker(pending)
            GitHub(verify_token).post(
                f"/repos/{verify_repo}/dispatches",
                {
                    "event_type": "verify-ref",
                    "client_payload": {
                        "mode": "ref",
                        "target": manifest.get("alias") or repo.split("/", 1)[-1],
                        "target_repo": repo,
                        "head_sha": sha,
                    },
                },
            )

        # A direct revert merge needs a fresh independent review on this exact
        # SHA.  Waiting for its terminal verdict happens before gate evidence
        # is collected, so a stale review cannot authorize the merge.
        force_merge = truthy(env("FORCE_MERGE"))
        review_run = None
        review_channel = str(
            manifest.get("alias") or repo.split("/", 1)[-1]
        ).strip().lower()
        if not force_merge:
            review_run = dispatch_and_wait_meta_review(
                api,
                verify_repo,
                verify_token,
                repo,
                int(pr["number"]),
                sha,
                timeout=int(env("META_REVIEW_WAIT_SECONDS", "1800")),
                mode=REVIEW_MODE_MANUAL_CHANNEL,
                channel_id=review_channel,
                issue_repo=issue_repo,
                issue_number=issue_number,
                head_ref=revert_branch,
            )
        ok, message = wait_for_checks(
            api,
            repo,
            sha,
            require_native_ci=bool(manifest.get("require_native_ci", True)),
            require_external=external_enabled,
            external_since=external_since,
            allow_skipped=truthy(env("HARNESS_ALLOW_SKIPPED", "1")),
            pr_number=int(pr["number"]),
            timeout=int(env("REVERT_WAIT_SECONDS", "600")),
        )
        if not ok:
            raise HarnessError(f"revert PR checks failed: {message}")

        def recheck_after_head_change(new_head: str) -> tuple[bool, str]:
            """Gate на новый HEAD: revert-патч не менялся, base мог уехать.

            Как в ``publish/run.py``: на новом SHA заново диспатчится
            свежий meta-review, пересобираются gate inputs и заново
            оценивается premerge gate.  Без этого старый review_run_id и
            старые gate evidence от прежнего SHA авторизовали бы merge
            нового head.
            """
            nonlocal external_since, review_run, gate_inputs
            set_status(
                api, repo, new_head, "success",
                "revert to last known good (base updated)", run_url,
            )
            if external_enabled:
                # Как и в publish/run.py: pending-маркер обновляется ДО
                # dispatch.  Без него wait_for_checks не докажет свежесть
                # external/verify на новом head и гарантированно уйдёт в
                # timeout («cannot be proven fresh: no pending marker»).
                try:
                    pending = set_status(
                        api,
                        repo,
                        new_head,
                        "pending",
                        "external verify dispatched",
                        run_url,
                        context=EXTERNAL_CONTEXT,
                    )
                except HarnessError as exc:
                    raise HarnessError(
                        f"cannot set {EXTERNAL_CONTEXT}=pending before dispatch: {exc}; "
                        "merge is not allowed without a fresh external check"
                    ) from exc
                external_since = status_marker(pending)
                GitHub(verify_token).post(
                    f"/repos/{verify_repo}/dispatches",
                    {
                        "event_type": "verify-ref",
                        "client_payload": {
                            "mode": "ref",
                            "target": manifest.get("alias") or repo.split("/", 1)[-1],
                            "target_repo": repo,
                            "head_sha": new_head,
                        },
                    },
                )
            # Старый review относится к прежнему SHA и не может авторизовать
            # новый head: только свежий независимый ревью ровно этого SHA
            # (как в publish/run.py — до ожидания checks).
            review_run = None
            if not force_merge:
                review_run = dispatch_and_wait_meta_review(
                    api,
                    verify_repo,
                    verify_token,
                    repo,
                    int(pr["number"]),
                    new_head,
                    timeout=int(env("META_REVIEW_WAIT_SECONDS", "1800")),
                    mode=REVIEW_MODE_MANUAL_CHANNEL,
                    channel_id=review_channel,
                    issue_repo=issue_repo,
                    issue_number=issue_number,
                    head_ref=revert_branch,
                )
            ok, reason = wait_for_checks(
                api,
                repo,
                new_head,
                require_native_ci=bool(manifest.get("require_native_ci", True)),
                require_external=external_enabled,
                external_since=external_since,
                allow_skipped=truthy(env("HARNESS_ALLOW_SKIPPED", "1")),
                pr_number=int(pr["number"]),
                timeout=int(env("REVERT_WAIT_SECONDS", "600")),
            )
            if not ok:
                return False, reason
            updated_files = fetch_pull_changed_files(
                api,
                repo,
                int(pr["number"]),
                expected_count=pr.get("changed_files"),
            )
            updated_inputs = collect_premerge_inputs(
                api,
                repo,
                new_head,
                finished=True,
                force_merge=force_merge,
                review_run_id=(review_run or {}).get("id"),
                review_repo=verify_repo,
                require_native_ci=bool(manifest.get("require_native_ci", True)),
                require_external=external_enabled,
                changed_files=updated_files,
                changed_files_complete=True,
                immune_paths=list(manifest.get("immune_paths") or ()),
            )
            gate_ok, reasons = premerge_gate(updated_inputs)
            if not gate_ok:
                raise gate_block_error(
                    "updated-head revert merge", updated_inputs, (gate_ok, list(reasons))
                )
            gate_inputs.clear()
            gate_inputs.update(updated_inputs)
            # Give-up мог появиться, пока шёл recheck; последний контроль
            # перед возвратом True.
            if give_up_is_active(core, issue_repo, issue_number):
                return False, "give-up terminal during revert merge recheck"
            return True, reason

        # Фетч обязателен и при FORCE_MERGE: immune-пути gate проверяет ДО
        # forced-bypass, без полного списка forced revert fail-closed.
        revert_files = fetch_pull_changed_files(
            api,
            repo,
            int(pr["number"]),
            expected_count=pr.get("changed_files"),
        )
        revert_files_complete = True
        gate_inputs = collect_premerge_inputs(
            api,
            repo,
            sha,
            finished=True,
            force_merge=force_merge,
            review_run_id=(review_run or {}).get("id"),
            review_repo=verify_repo,
            require_native_ci=bool(manifest.get("require_native_ci", True)),
            require_external=external_enabled,
            changed_files=revert_files,
            changed_files_complete=revert_files_complete,
            immune_paths=list(manifest.get("immune_paths") or ()),
        )
        result = merge_pr_with_gate(
            api,
            repo,
            int(pr["number"]),
            sha,
            core=core,
            issue_repo=issue_repo,
            issue_number=issue_number,
            gate_inputs=gate_inputs,
            title=f"Revert harness merge {merge_sha[:12]}",
            message=reason,
            wait_checks=recheck_after_head_change,
        )
        # Фактический head, который ушёл в merge (base-update/recheck мог
        # сменить его): вызывающий не должен считать смерженным старый sha.
        merged_head = sha
        if isinstance(result, dict):
            candidate = str(result.get("head") or "").strip()
            if candidate:
                merged_head = candidate
        # Признак обхода gate нужен вызывающему: он обязан показать FORCE_MERGE
        # в отчёте issue/progress, а не молча смержить revert.
        return {
            "pull": pr,
            "merge": result,
            "sha": merged_head,
            "verified_sha": sha,
            "forced": force_merge,
        }
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
