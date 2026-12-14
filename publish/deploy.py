#!/usr/bin/env python3
"""Post-deploy gate: Actions deployment + external live browser verify."""
from __future__ import annotations

import time
from typing import Any

from scripts.common import GitHub, GitHubError, HarnessError, env, upsert_progress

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


def deployment_workflow_names(deployment: dict[str, Any]) -> tuple[str, ...]:
    """Имена workflow для ожидания deployment.

    Если deploy.yml существует, манифест обязан явно назвать workflow
    (deployment.workflow_name): угадывание по DEFAULT_WORKFLOWS цепляло
    чужой/старый Jekyll run и вело к ложному revert. workflow_names
    (список) остаётся совместимым расширением.
    """
    names = [
        str(name).strip()
        for name in (deployment.get("workflow_names") or [])
        if str(name).strip()
    ]
    single = str(deployment.get("workflow_name") or "").strip()
    if single and single not in names:
        names.append(single)
    return tuple(names)


def deployment_preflight(
    api: GitHub,
    repo: str,
    ref: str,
    manifest: dict[str, Any],
    *,
    verify_repo: str,
    verify_token: str,
) -> None:
    """Конфиг deployment проверить ДО merge: ошибка не должна вести к revert.

    Вызывается publish до merge_pr. Если deploy.yml в проверяемом дереве уже
    есть, а манифест не назвал workflow или нет verify-конфига, это ошибка
    конфигурации оператора, а не повод откатывать корректный merge.
    """
    deployment = manifest.get("deployment")
    if not deployment:
        return
    if not deployment_workflow_present(api, repo, ref):
        # Bootstrap: deploy.yml создаст scaffold после первого merge.
        return
    if not str(deployment.get("workflow_name") or "").strip() and not deployment.get(
        "workflow_names"
    ):
        raise HarnessError(
            "deploy.yml exists but deployment.workflow_name is not configured "
            "in the target manifest"
        )
    if not verify_repo or not verify_token:
        raise HarnessError(
            "deployment requires HARNESS_VERIFY_REPO and verify token"
        )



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
        # Для каждого workflow смотрим ТОЛЬКО последний run на merge SHA:
        # старый failed (первая попытка, потом rerun) не должен валить ожидание.
        latest: dict[str, dict[str, Any]] = {}
        for run in data.get("workflow_runs") or []:
            if str(run.get("head_sha") or "") != merge_sha:
                continue
            name = str(run.get("name") or "").casefold()
            if name not in expected:
                continue
            current = latest.get(name)
            if current is None or _run_key(run) > _run_key(current):
                latest[name] = run
        completed = [
            run for run in latest.values() if run.get("status") == "completed"
        ]
        succeeded = [
            run for run in completed if str(run.get("conclusion") or "") == "success"
        ]
        if succeeded:
            return succeeded[0]
        if completed and len(completed) == len(latest):
            conclusions = ", ".join(
                f"{run.get('name')}={run.get('conclusion') or 'failure'}"
                for run in completed
            )
            raise HarnessError(f"deployment run finished: {conclusions}")
        time.sleep(poll)
    raise HarnessError(f"deployment for merge {merge_sha[:12]} not completed after {timeout}s")


def _run_key(run: dict[str, Any]) -> tuple[str, int]:
    return (str(run.get("created_at") or ""), int(run.get("id") or 0))


def wait_live_status(api: GitHub, repo: str, sha: str, *, timeout: int = 2400, poll: int = 15) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        statuses = api.combined_status(repo, sha).get("statuses") or []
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
    deploy_timeout: int | None = None,
    live_timeout: int | None = None,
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
    # Конфиг-ошибки после merge НЕ ведут к revert корректного merge:
    # preflight в publish ловит их до merge, а здесь страхуемся skipped.
    if not verify_repo or not verify_token:
        result = {
            "state": "skipped",
            "detail": "deployment не проверен: нет HARNESS_VERIFY_REPO/verify token",
            "url": url,
        }
        upsert_progress(core, issue_repo, issue, deploy=result)
        return result
    names = deployment_workflow_names(deployment)
    if not names:
        result = {
            "state": "skipped",
            "detail": "deployment config: workflow_name не задан в манифесте",
            "url": url,
        }
        upsert_progress(core, issue_repo, issue, deploy=result)
        return result
    upsert_progress(
        core, issue_repo, issue,
        deploy={"state": "running", "detail": "ждём deployment merge SHA", "url": url},
    )
    run = wait_for_deployment(
        target_api,
        target_repo,
        merge_sha,
        workflow_names=names,
        timeout=deploy_timeout if deploy_timeout is not None else int(env("DEPLOY_WAIT_SECONDS", "2400")),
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
        timeout=live_timeout if live_timeout is not None else int(env("LIVE_VERIFY_WAIT_SECONDS", "2400")),
    )
    result = {
        "state": "done",
        "detail": "deployment и live browser verify прошли",
        "url": run_url,
    }
    upsert_progress(core, issue_repo, issue, deploy=result)
    return result
