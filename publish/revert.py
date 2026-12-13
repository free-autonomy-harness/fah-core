#!/usr/bin/env python3
"""publish/revert: откат merge commit отдельным PR."""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publish.apply import clone_target, head_sha, push_branch  # noqa: E402
from publish.merge import merge_pr  # noqa: E402
from publish.pr import set_status, wait_for_checks  # noqa: E402
from scripts.common import GitHub, HarnessError, env, git, truthy  # noqa: E402
from scripts.premerge_gate import collect_premerge_inputs, premerge_gate  # noqa: E402


def merge_pr_with_gate(
    api: GitHub,
    repo: str,
    number: int,
    sha: str,
    *,
    gate_inputs: dict[str, Any],
    title: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    """Merge a revert only after the shared deterministic pre-merge gate."""
    forced = truthy(str(gate_inputs.get("force_merge")))
    if not forced and str(gate_inputs.get("head_sha") or "") != sha:
        raise HarnessError(
            "premerge gate blocked revert merge: head_sha does not match merge SHA"
        )

    ok, reasons = premerge_gate(gate_inputs)
    if not ok:
        detail = (
            reasons
            if isinstance(reasons, str)
            else "; ".join(str(reason) for reason in reasons)
        ) or "unknown reason"
        raise HarnessError(f"premerge gate blocked revert merge: {detail}")

    if forced:
        marker = "Premerge gate: forced merge (FORCE_MERGE)."
        message = f"{message}\n\n{marker}" if message else marker
    return merge_pr(api, repo, number, sha, title=title, message=message)


def revert_merge(
    api: GitHub,
    repo: str,
    merge_sha: str,
    branch: str,
    token: str,
    manifest: dict[str, Any],
    reason: str,
    run_url: str | None = None,
) -> dict[str, Any]:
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
        revert_branch = f"harness/revert-{merge_sha[:12]}"
        push_branch(target, revert_branch, token)
        pr = api.create_pull(
            repo,
            f"Revert harness merge {merge_sha[:12]}",
            revert_branch,
            branch,
            f"Автоматический revert.\n\nПричина: {reason}\n\nИсходный merge: {merge_sha}",
        )
        set_status(api, repo, sha, "success", "revert to last known good", run_url)

        verify_repo = env("VERIFY_REPO") or ""
        verify_token = env("VERIFY_TOKEN") or ""
        external_enabled = bool(
            verify_repo and verify_token and manifest.get("require_external_verify", False)
        )
        if external_enabled:
            # Revert не имеет artifact: проверяем уже запушенный коммит.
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
        ok, message = wait_for_checks(
            api,
            repo,
            sha,
            require_native_ci=bool(manifest.get("require_native_ci", True)),
            require_external=external_enabled,
            timeout=int(env("REVERT_WAIT_SECONDS", "600")),
        )
        if not ok:
            raise HarnessError(f"revert PR checks failed: {message}")
        gate_inputs = collect_premerge_inputs(
            api,
            repo,
            sha,
            finished=True,
            force_merge=truthy(env("FORCE_MERGE")),
        )
        result = merge_pr_with_gate(
            api,
            repo,
            int(pr["number"]),
            sha,
            gate_inputs=gate_inputs,
            title=f"Revert harness merge {merge_sha[:12]}",
            message=reason,
        )
        return {"pull": pr, "merge": result, "sha": sha}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
