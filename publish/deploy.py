#!/usr/bin/env python3
"""Post-deploy gate: Actions deployment + external live browser verify."""
from __future__ import annotations

import time
from typing import Any

from scripts.common import GitHub, GitHubError, HarnessError, env, upsert_progress
from scripts.premerge_gate import fetch_commit_statuses

EXTERNAL_CONTEXT = "external/verify"
DEFAULT_WORKFLOWS = ("pages build and deployment", "Deploy to GitHub Pages")
# Путь, который пишет доверенный core / scaffold. Если его нет в дереве
# merge-коммита, деплоить ещё нечего: первый merge bootstrap-задачи идёт
# раньше scaffold (scaffold требует package.json из этого же merge).
DEPLOY_WORKFLOW_PATH = ".github/workflows/deploy.yml"


def deployment_workflow_present(api: GitHub, repo: str, ref: str) -> bool:
    try:
        api.get(f"/repos/{repo}/contents/{DEPLOY_WORKFLOW_PATH}?ref={ref}")
        return True
    except GitHubError as exc:
        if exc.status == 404:
            return False
        raise



def wait_for_deployment(
    api: GitHub,
    repo: str,
    merge_sha: str,
    *,
    workflow_names: tuple[str, ...] = DEFAULT_WORKFLOWS,
    timeout: int = 2400,
    poll: int = 15,
) -> dict[str, Any]:
    """Дождаться именно deployment на merge SHA, не старого Jekyll run."""
    deadline = time.monotonic() + timeout
    expected = {name.casefold() for name in workflow_names}
    while time.monotonic() < deadline:
        data = api.get(f"/repos/{repo}/actions/runs?event=push&per_page=100") or {}
        for run in data.get("workflow_runs") or []:
            if str(run.get("head_sha") or "") != merge_sha:
                continue
            if str(run.get("name") or "").casefold() not in expected:
                continue
            conclusion = str(run.get("conclusion") or "")
            if run.get("status") == "completed":
                if conclusion == "success":
                    return run
                raise HarnessError(f"deployment run {run.get('id')} finished: {conclusion or 'failure'}")
        time.sleep(poll)
    raise HarnessError(f"deployment for merge {merge_sha[:12]} not completed after {timeout}s")


def wait_live_status(api: GitHub, repo: str, sha: str, *, timeout: int = 2400, poll: int = 15) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        # Same SHA-bound list source as the trusted paths (combined_status
        # remains available for legacy doubles via the helper's fallback).
        statuses = fetch_commit_statuses(api, repo, sha)
        external = next((item for item in statuses if item.get("context") == EXTERNAL_CONTEXT), None)
        if external:
            if external.get("state") == "success":
                return
            if external.get("state") in {"failure", "error"}:
                raise HarnessError(
                    f"live verify failed: {external.get('description') or external.get('state')}"
                )
        time.sleep(poll)
    raise HarnessError(f"live verify did not report after {timeout}s")


def run_deployment_gate(
    *,
    target_api: GitHub,
    target_repo: str,
    merge_sha: str,
    manifest: dict[str, Any],
    verify_repo: str,
    verify_token: str,
    core: GitHub,
    issue_repo: str,
    issue: int,
) -> dict[str, Any]:
    """Прогнать post-deploy gate и вернуть факт деплоя для финального итога.

    Возвращаемый словарь (``state``/``detail``/``url``) — тот же, что уходит
    в progress-комментарий (P2.6): publish использует его в финальном блоке
    «Проверено», не делая повторных сетевых вызовов.
    """
    deployment = manifest.get("deployment")
    if not deployment:
        result = {"state": "skipped", "detail": "deployment не настроен"}
        upsert_progress(core, issue_repo, issue, deploy=result)
        return result
    if not verify_repo or not verify_token:
        raise HarnessError("deployment requires HARNESS_VERIFY_REPO and verify token")
    url = str(deployment["url"])
    if not deployment_workflow_present(target_api, target_repo, merge_sha):
        # Bootstrap: сайт/Pages-workflow создаёт отдельный доверенный
        # core / scaffold уже после первого merge. Ждать deployment на merge
        # SHA бессмысленно — такого workflow ещё нет, а revert откатил бы
        # корректный код. Явно фиксируем пропуск в прогрессе.
        result = {
            "state": "skipped",
            "detail": "deploy workflow ещё не создан (нужен core / scaffold)",
            "url": url,
        }
        upsert_progress(core, issue_repo, issue, deploy=result)
        return result
    names_raw = deployment.get("workflow_names") or DEFAULT_WORKFLOWS
    names = tuple(str(name) for name in names_raw)
    upsert_progress(
        core, issue_repo, issue,
        deploy={"state": "running", "detail": "ждём deployment merge SHA", "url": url},
    )
    run = wait_for_deployment(
        target_api,
        target_repo,
        merge_sha,
        workflow_names=names,
        timeout=int(env("DEPLOY_WAIT_SECONDS", "2400")),
    )
    run_url = str(run.get("html_url") or url)
    upsert_progress(
        core, issue_repo, issue,
        deploy={"state": "running", "detail": "deployment готов; запущен live browser verify", "url": run_url},
    )
    GitHub(verify_token).post(
        f"/repos/{verify_repo}/dispatches",
        {
            "event_type": "verify-live",
            "client_payload": {
                "mode": "ref",
                "target": manifest["alias"],
                "target_repo": target_repo,
                "head_sha": merge_sha,
                "live_url": url,
            },
        },
    )
    wait_live_status(
        target_api,
        target_repo,
        merge_sha,
        timeout=int(env("LIVE_VERIFY_WAIT_SECONDS", "2400")),
    )
    result = {
        "state": "done",
        "detail": "deployment и live browser verify прошли",
        "url": run_url,
    }
    upsert_progress(core, issue_repo, issue, deploy=result)
    return result
