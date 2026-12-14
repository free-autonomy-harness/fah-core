#!/usr/bin/env python3
"""publish/merge: squash merge и post-merge verify."""
from __future__ import annotations

import shutil
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publish.apply import clone_target  # noqa: E402
from scripts.common import GitHub, GitHubError, HarnessError  # noqa: E402
from verify.run import verify  # noqa: E402


def _already_merged(api: GitHub, repo: str, number: int) -> dict[str, Any] | None:
    """PR уже замержен (merge API выполнился, но retry получил 405/409)."""
    try:
        pr = api.get_pull(repo, number) or {}
    except HarnessError:
        return None
    merged = bool(pr.get("merged")) or bool(pr.get("merged_at"))
    if not merged:
        return None
    sha = str(pr.get("merge_commit_sha") or "")
    return {
        "merged": True,
        "sha": sha,
        "message": "Pull Request already merged",
        "already_merged": True,
    }


def merge_pr(
    api: GitHub,
    repo: str,
    number: int,
    sha: str,
    *,
    title: str | None = None,
    message: str | None = None,
    retries: int = 3,
) -> dict[str, Any]:
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            result = api.merge_pull(repo, number, sha, method="squash", title=title, message=message)
            if result.get("merged"):
                return result
            # Merge мог успеть выполниться до ответа (405 «already merged»
            # приходит как исключение, но бывает и не-merged ответ).
            already = _already_merged(api, repo, number)
            if already is not None:
                return already
            last_error = HarnessError(f"merge not completed: {result}")
        except HarnessError as exc:
            last_error = exc
            # Retry после реально выполненного merge не должен возвращать
            # failed: 405 «Pull Request is not mergeable» значит «уже смержен».
            already = _already_merged(api, repo, number)
            if already is not None:
                return already
        time.sleep(5 * attempt)
    raise HarnessError(f"merge failed after {retries} attempts: {last_error}")


def wait_for_ref(
    api: GitHub,
    repo: str,
    ref: str,
    sha: str,
    *,
    timeout: int = 120,
    poll: int = 5,
) -> bool:
    """Дождаться, пока ветка содержит замерженный коммит.

    Точное равенство tip == sha слишком строгое: после нашего merge в ветку
    мог приехать ещё один merge. Достаточно, чтобы sha был предком tip
    (compare base...head: ahead/identical).
    """
    deadline = time.monotonic() + timeout
    quoted = urllib.parse.quote(ref, safe="")
    while time.monotonic() < deadline:
        try:
            data = api.get(f"/repos/{repo}/git/ref/heads/{quoted}") or {}
            tip = str(data.get("object", {}).get("sha") or "")
            if tip == sha:
                return True
            if tip:
                compare = (
                    api.get(
                        f"/repos/{repo}/compare/{urllib.parse.quote(sha, safe='')}"
                        f"...{quoted}"
                    )
                    or {}
                )
                if str(compare.get("status") or "") in {"ahead", "identical"}:
                    return True
        except GitHubError:
            pass
        time.sleep(poll)
    return False


def verify_ref(
    repo: str,
    ref: str,
    manifest: dict[str, Any],
    token: str,
) -> dict[str, Any]:
    workdir = Path(tempfile.mkdtemp(prefix="fah-verify-"))
    target = workdir / "target"
    try:
        clone_target(repo, ref, target, token)
        return verify(target, manifest)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def post_merge_verify(
    repo: str,
    branch: str,
    manifest: dict[str, Any],
    token: str,
) -> dict[str, Any]:
    return verify_ref(repo, branch, manifest, token)
