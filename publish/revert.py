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

from publish.apply import clone_target, push_branch  # noqa: E402
from publish.merge import merge_pr  # noqa: E402
from publish.pr import set_status, wait_for_checks  # noqa: E402
from scripts.common import GitHub, HarnessError, env, git  # noqa: E402


def _find_revert_pr(
    api: GitHub, repo: str, base: str, head: str
) -> dict[str, Any] | None:
    """Открытый PR revert-ветки (повтор после сбоя не создаёт дубль)."""
    for pr in api.list_pulls(repo, state="open", base=base):
        if str((pr.get("head") or {}).get("ref") or "") == head:
            return pr
    return None


def _ensure_revert_pr(
    api: GitHub,
    repo: str,
    base: str,
    revert_branch: str,
    *,
    title: str,
    body: str,
) -> dict[str, Any]:
    """PR для revert-ветки: переиспользовать открытый или создать.

    После неудачной попытки (упавшие checks, ошибка merge) остаются ветка и
    PR. Повторный revert не должен падать на «PR already exists»/non-fast-forward:
    ветка harness/* обновляется, существующий PR продолжается, а осиротевшая
    ветка без PR удаляется перед новой попыткой.
    """
    existing = _find_revert_pr(api, repo, base, revert_branch)
    if existing is not None:
        return existing
    try:
        return api.create_pull(repo, title, revert_branch, base, body)
    except HarnessError:
        existing = _find_revert_pr(api, repo, base, revert_branch)
        if existing is not None:
            return existing
        # Ветка осталась от прошлой попытки, PR по ней закрыт: пересоздаём
        # ветку с нуля (harness/* — разрешённая к переписыванию).
        try:
            api.delete_branch(repo, revert_branch)
        except HarnessError:
            pass
        raise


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

        revert_branch = f"harness/revert-{merge_sha[:12]}"
        # harness/* можно переписывать: повторный revert после сбоя
        # обновляет ту же ветку, а не падает non-fast-forward. Возвращённый
        # HEAD — фактический tip ветки (reconcile мог его сдвинуть).
        sha = push_branch(target, revert_branch, token, force=True)
        title = f"Revert harness merge {merge_sha[:12]}"
        body = f"Автоматический revert.\n\nПричина: {reason}\n\nИсходный merge: {merge_sha}"
        pr = _ensure_revert_pr(
            api, repo, branch, revert_branch, title=title, body=body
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
        result = merge_pr(
            api,
            repo,
            int(pr["number"]),
            sha,
            title=f"Revert harness merge {merge_sha[:12]}",
            message=reason,
        )
        return {"pull": pr, "merge": result, "sha": sha}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
