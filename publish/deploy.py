#!/usr/bin/env python3
"""Post-deploy gate: Actions deployment + external live browser verify.

Границы ответственности (разбор code review 2026-12-14):

- ``wait_for_deployment`` ищет именно deployment-run на merge SHA: runs
  читаются постранично, фильтруются по ветке, именам workflow (включая
  ``deployment.workflow_name``), событиям push/dispatch/workflow_run/dynamic и
  environment. ``skipped``/``cancelled``/``stale`` не считаются провалом.
- Таймаут ожидания (``DeploymentTimeout``) НЕ является доказательством сбоя:
  publish не откатывает по нему merge, а эскалирует задачу. Revert разрешён
  только при подтверждённом failure (``DeploymentError``).
- Ошибки учёта внутри gate (progress, кривые env-числа) не выходят наружу
  как сбой деплоя: они логируются, gate продолжает работу.
"""
from __future__ import annotations

import base64
import re
import sys
import time
from datetime import datetime
from typing import Any, Iterable

from scripts.common import (
    GitHub,
    GitHubError,
    HarnessError,
    env,
    upsert_progress,
    utcnow,
)
from scripts.premerge_gate import (
    DEFAULT_STATUS_CREATOR,
    STATUS_CREATOR_ENV,
    _creator_set,
    _trusted_status,
    fetch_commit_statuses,
)

EXTERNAL_CONTEXT = "external/verify"
DEFAULT_WORKFLOWS = ("pages build and deployment", "Deploy to GitHub Pages")
# Путь, который пишет доверенный core / scaffold. Если его нет в дереве
# merge-коммита, деплоить ещё нечего: первый merge bootstrap-задачи идёт
# раньше scaffold (scaffold требует package.json из этого же merge).
DEPLOY_WORKFLOW_PATH = ".github/workflows/deploy.yml"
# События, которыми GitHub запускает deployment-workflow: обычный push,
# ручной dispatch, цепочка workflow_run и служебный dynamic от Pages.
DEPLOY_EVENTS = (
    "push",
    "workflow_dispatch",
    "workflow_run",
    "deployment",
    "dynamic",
    "page_build",
)
# Только подтверждённый failure разрешает revert. skipped/cancelled/stale/
# neutral/timed_out доказательством сбоя деплоя не являются.
FATAL_CONCLUSIONS = {"failure"}

RUNS_PER_PAGE = 100
MAX_RUN_PAGES = 20

# Бюджеты ожиданий. publish-job ограничен 90 минутами
# (.github/workflows/publish.yml: timeout-minutes), а раньше только ожидания
# могли занять 40+40+40 минут и job убивался ДО завершения gate.
PUBLISH_JOB_TIMEOUT_SECONDS = 90 * 60
DEFAULT_VERIFY_WAIT = 1200
DEFAULT_DEPLOY_WAIT = 900
DEFAULT_LIVE_WAIT = 600
DEFAULT_GATE_BUDGET = 1200
DEFAULT_MERGE_REF_WAIT = 120
DEFAULT_REVERT_WAIT = 600
# Доля общего бюджета gate, которую может занять ожидание deployment-run:
# остальное резервируется под live-проверку.
DEPLOY_BUDGET_SHARE = (2, 3)


class DeploymentError(HarnessError):
    """Подтверждённый сбой деплоя/live-проверки: только он разрешает revert."""


class DeploymentTimeout(HarnessError):
    """Деплой не подтвердился за бюджет: это не доказательство сбоя, revert запрещён."""


class DeploymentBookkeepingError(HarnessError):
    """Сбой учёта/конфигурации gate: merge и деплой не трогаем."""


def wait_budget(name: str, default: int) -> int:
    """Положительный int из env; мусор/0/минус → default.

    ``int(env(...))`` бросал ValueError уже ПОСЛЕ merge: publish ловил его
    общим except и откатывал здоровый merge. Кривое число в переменной —
    опечатка оператора, а не сбой деплоя, поэтому здесь всегда int.
    """
    raw = str(env(name, str(default)) or "").strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def publish_wait_budgets() -> dict[str, int]:
    """Все бюджеты publish-сессии; gate уже включает deploy+live."""
    return {
        "verify": wait_budget("VERIFY_WAIT_SECONDS", DEFAULT_VERIFY_WAIT),
        "gate": wait_budget("DEPLOY_GATE_BUDGET_SECONDS", DEFAULT_GATE_BUDGET),
        "deploy": wait_budget("DEPLOY_WAIT_SECONDS", DEFAULT_DEPLOY_WAIT),
        "live": wait_budget("LIVE_VERIFY_WAIT_SECONDS", DEFAULT_LIVE_WAIT),
        "merge_ref": wait_budget("MERGE_REF_WAIT_SECONDS", DEFAULT_MERGE_REF_WAIT),
        "revert": wait_budget("REVERT_WAIT_SECONDS", DEFAULT_REVERT_WAIT),
    }


def total_wait_budget() -> int:
    """Сумма ожиданий publish (gate не суммируется с deploy/live дважды)."""
    budgets = publish_wait_budgets()
    return (
        budgets["verify"]
        + budgets["gate"]
        + budgets["merge_ref"]
        + budgets["revert"]
    )


def _log(message: str) -> None:
    print(f"[deploy] {message}", file=sys.stderr, flush=True)


def _progress(core: GitHub, repo: str, issue: int, **updates: Any) -> None:
    """Обновить progress, не превращая сбой учёта в сбой деплоя."""
    try:
        upsert_progress(core, repo, issue, **updates)
    except Exception as exc:  # noqa: BLE001 — учёт не должен ронять gate
        _log(f"cannot update progress: {exc}")


def normalize_workflow_names(value: Any) -> tuple[str, ...]:
    """``workflow_names``: list[str]; одиночная строка нормализуется в список."""
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise DeploymentBookkeepingError(
            "deployment.workflow_names must be a list of strings "
            f"(got {type(value).__name__})"
        )
    names: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise DeploymentBookkeepingError(
                "deployment.workflow_names entries must be non-empty strings "
                f"(got {item!r})"
            )
        names.append(item.strip())
    return tuple(names)


def expected_workflow_names(deployment: dict[str, Any]) -> tuple[str, ...]:
    """Имена deployment-workflow: manifest-список + workflow_name scaffold'а."""
    names = normalize_workflow_names(deployment.get("workflow_names"))
    if not names:
        names = DEFAULT_WORKFLOWS
    extra = normalize_workflow_names(deployment.get("workflow_name"))
    unique: list[str] = []
    for name in (*names, *extra):
        if name.casefold() not in {item.casefold() for item in unique}:
            unique.append(name)
    return tuple(unique)


def _contents_text(api: GitHub, repo: str, path: str, ref: str) -> str | None:
    try:
        data = api.get(f"/repos/{repo}/contents/{path}?ref={ref}")
    except GitHubError:
        return None
    if not isinstance(data, dict) or not data.get("content"):
        return None
    try:
        raw = base64.b64decode(str(data["content"]))
    except (TypeError, ValueError):
        return None
    return raw.decode("utf-8", "replace")


WORKFLOW_NAME_RE = re.compile(r"^name:\s*['\"]?([^'\"#\n]+)", re.MULTILINE)


def deployment_workflow_present(
    api: GitHub,
    repo: str,
    ref: str,
    *,
    workflow_names: Iterable[str] = (),
    bootstrap: bool | None = None,
) -> bool:
    """Есть ли deploy-workflow в дереве merge-SHA.

    404 contents неоднозначен: файла нет / ref не виден / токену не хватает
    прав. Поэтому при 404 проверяем доступ к repo и к ref, и только затем
    ищем workflow по имени среди ``.github/workflows``. Явный
    ``deployment.bootstrap`` (bool) снимает неоднозначность без догадок:
    True → деплоить нечего (первый merge раньше scaffold), False → gate идёт.
    """
    if bootstrap is not None:
        return not bool(bootstrap)
    try:
        api.get(f"/repos/{repo}/contents/{DEPLOY_WORKFLOW_PATH}?ref={ref}")
        return True
    except GitHubError as exc:
        if exc.status != 404:
            raise DeploymentBookkeepingError(
                f"cannot read {DEPLOY_WORKFLOW_PATH} in {repo}@{ref[:12]}: {exc}"
            ) from exc
    # 404: отделяем «файла нет» от «ref/права не видны».
    try:
        api.get_repo(repo)
    except GitHubError as exc:
        raise DeploymentBookkeepingError(
            f"cannot determine deploy workflow for {repo}@{ref[:12]}: "
            f"repo is not accessible ({exc.status})"
        ) from exc
    try:
        api.get(f"/repos/{repo}/commits/{ref}")
    except GitHubError as exc:
        raise DeploymentBookkeepingError(
            f"cannot determine deploy workflow for {repo}@{ref[:12]}: "
            f"merge ref is not visible ({exc.status})"
        ) from exc
    expected = {name.casefold() for name in normalize_workflow_names(workflow_names)}
    if not expected:
        return False
    try:
        entries = api.get(f"/repos/{repo}/contents/.github/workflows?ref={ref}")
    except GitHubError as exc:
        if exc.status == 404:
            return False
        raise DeploymentBookkeepingError(
            f"cannot list .github/workflows in {repo}@{ref[:12]}: {exc}"
        ) from exc
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or entry.get("type") not in (None, "file"):
            continue
        path = str(entry.get("path") or "")
        if not path.endswith((".yml", ".yaml")):
            continue
        text = _contents_text(api, repo, path, ref)
        if not text:
            continue
        for match in WORKFLOW_NAME_RE.finditer(text):
            if match.group(1).strip().casefold() in expected:
                return True
    return False


def list_deployment_runs(api: GitHub, repo: str) -> list[dict[str, Any]]:
    """Все runs репозитория постранично, без серверного event-фильтра.

    Старый код читал только первую страницу с ``event=push``: deploy на
    второй странице (или dispatch/workflow_run) не находился, gate уходил в
    ложный таймаут, и publish откатывал здоровый merge.
    """
    runs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in range(1, MAX_RUN_PAGES + 1):
        data = api.get(
            f"/repos/{repo}/actions/runs?per_page={RUNS_PER_PAGE}&page={page}"
        ) or {}
        batch = data.get("workflow_runs") if isinstance(data, dict) else None
        if not isinstance(batch, list) or not batch:
            break
        fresh = 0
        for run in batch:
            if not isinstance(run, dict):
                continue
            key = str(run.get("id") or id(run))
            if key in seen:
                continue
            seen.add(key)
            runs.append(run)
            fresh += 1
        if len(batch) < RUNS_PER_PAGE or not fresh:
            break
    return runs


def deployment_environments(
    api: GitHub, repo: str, sha: str
) -> set[str] | None:
    """Environment'ы deployment-записей на SHA; None — API не дал данных."""
    try:
        data = api.get(f"/repos/{repo}/deployments?sha={sha}&per_page=100")
    except (HarnessError, KeyError, TypeError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    return {
        str(item.get("environment") or "")
        for item in data
        if isinstance(item, dict) and item.get("environment")
    }


def match_deployment_run(
    run: dict[str, Any],
    merge_sha: str,
    expected_names: set[str],
    *,
    branch: str | None = None,
    environment: str | None = None,
    environments: set[str] | None = None,
    events: set[str] | None = None,
) -> bool:
    """Тот ли это deployment-run: SHA, ветка, имя, событие, environment."""
    if str(run.get("head_sha") or "").casefold() != merge_sha.casefold():
        return False
    if branch and str(run.get("head_branch") or "") != branch:
        return False
    if str(run.get("name") or "").casefold() not in expected_names:
        return False
    event = str(run.get("event") or "").casefold()
    if events and event and event not in events:
        return False
    run_environment = str(
        run.get("environment") or run.get("environment_name") or ""
    )
    if environment:
        if run_environment:
            if run_environment.casefold() != environment.casefold():
                return False
        elif environments:
            if environment.casefold() not in {
                item.casefold() for item in environments
            }:
                return False
    return True


def wait_for_deployment(
    api: GitHub,
    repo: str,
    merge_sha: str,
    *,
    workflow_names: Iterable[str] = DEFAULT_WORKFLOWS,
    branch: str | None = None,
    environment: str | None = None,
    events: Iterable[str] = DEPLOY_EVENTS,
    timeout: int = DEFAULT_DEPLOY_WAIT,
    poll: int = 15,
) -> dict[str, Any]:
    """Дождаться именно deployment на merge SHA, не старого Jekyll run.

    ``DeploymentError`` — только подтверждённый failure. Таймаут бросает
    ``DeploymentTimeout``: вызывающий код НЕ должен откатывать merge.
    """
    expected = {
        name.casefold() for name in normalize_workflow_names(workflow_names)
    }
    if not expected:
        expected = {name.casefold() for name in DEFAULT_WORKFLOWS}
    allowed_events = {str(event).casefold() for event in events}
    deadline = time.monotonic() + max(0, int(timeout))
    environments: set[str] | None = None
    environments_checked = False
    last_seen = "подходящих runs нет"
    while time.monotonic() < deadline:
        if environment and not environments_checked:
            environments = deployment_environments(api, repo, merge_sha)
            environments_checked = True
        matches = [
            run
            for run in list_deployment_runs(api, repo)
            if match_deployment_run(
                run,
                merge_sha,
                expected,
                branch=branch,
                environment=environment,
                environments=environments,
                events=allowed_events,
            )
        ]
        for run in matches:
            if str(run.get("status") or "") != "completed":
                last_seen = f"run {run.get('id')}: {run.get('status') or 'unknown'}"
                continue
            if str(run.get("conclusion") or "").casefold() == "success":
                return run
        fatal = [
            run
            for run in matches
            if str(run.get("status") or "") == "completed"
            and str(run.get("conclusion") or "").casefold() in FATAL_CONCLUSIONS
        ]
        if fatal:
            run = fatal[0]
            raise DeploymentError(
                f"deployment run {run.get('id')} finished: "
                f"{run.get('conclusion') or 'failure'}"
            )
        if matches:
            last_seen = ", ".join(
                f"run {run.get('id')}: {run.get('conclusion') or run.get('status')}"
                for run in matches[:3]
            )
        time.sleep(max(0, poll))
    raise DeploymentTimeout(
        f"deployment for merge {merge_sha[:12]} not confirmed after {timeout}s "
        f"({last_seen}); merge НЕ откатывается"
    )


def _parse_timestamp(value: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _is_fresh(created_at: str, since: str) -> bool:
    """Статус создан после dispatch? Без since фильтра нет."""
    if not since:
        return True
    created = _parse_timestamp(created_at)
    floor = _parse_timestamp(since)
    if created is None:
        return False
    if floor is None:
        return True
    if created.tzinfo is None:
        created = created.replace(tzinfo=floor.tzinfo)
    if floor.tzinfo is None:
        floor = floor.replace(tzinfo=created.tzinfo)
    return created >= floor


def _trusted_live_url(status_url: str, expected_prefix: str) -> bool:
    """target_url статуса live-проверки привязан к trusted verify-репо?

    Пустой/чужой URL не принимается (fail closed): иначе кто угодно с правом
    писать commit status на merge SHA мог бы выдать success без live-прогона.
    Допускается точное совпадение с префиксом или вложенный путь под ним
    (``.../actions/runs/<id>``), но не ``.../actions-evil``.
    """
    status_url = str(status_url or "").strip()
    expected = str(expected_prefix or "").strip().rstrip("/")
    if not status_url or not expected:
        return False
    return status_url == expected or status_url.startswith(expected + "/")


def wait_live_status(
    api: GitHub,
    repo: str,
    sha: str,
    *,
    since: str = "",
    target_url: str = "",
    timeout: int = DEFAULT_LIVE_WAIT,
    poll: int = 15,
) -> dict[str, Any]:
    """Дождаться СВЕЖЕГО external/verify на merge SHA после dispatch.

    ``combined_status`` отдаёт и старые статусы того же SHA (retry publish):
    success прошлого прогона принимался мгновенно, хотя live-проверка ещё не
    отработала. Фильтруем по ``created_at >= since`` (момент dispatch),
    сверяем sha combined-ответа и ``target_url`` статуса. ``target_url``
    обязателен и должен лежать под trusted-префиксом verify-репо
    (``https://github.com/<verify_repo>/actions``): пустой/чужой URL —
    fail closed, статус игнорируется (ни success, ни failure от него не
    принимаются).
    """
    if not str(target_url or "").strip():
        raise DeploymentTimeout(
            "live verify target_url is not configured; refusing untrusted "
            "external/verify statuses (merge НЕ откатывается)"
        )
    # Creator allowlist тот же, что у publish/pr.py и premerge_gate:
    # HARNESS_STATUS_CREATOR / HARNESS_BOT_LOGIN или дефолтный harness-бот.
    allowed_creators = _creator_set(
        env(STATUS_CREATOR_ENV, "") or env("HARNESS_BOT_LOGIN", ""),
        DEFAULT_STATUS_CREATOR,
    )
    deadline = time.monotonic() + max(0, int(timeout))
    while time.monotonic() < deadline:
        # Только SHA-bound list endpoint (creator-bearing): combined-статус
        # не несёт creator'а и доверенным evidence быть не может. Combined
        # читаем лишь как defense-in-depth: если он вернул sha, это обязан
        # быть exact merge SHA (чужой head — отказ, статусы не принимаются).
        statuses = fetch_commit_statuses(api, repo, sha)
        data = api.combined_status(repo, sha) or {}
        api_sha = str(data.get("sha") or "") if isinstance(data, dict) else ""
        if api_sha and api_sha.casefold() != sha.casefold():
            time.sleep(max(0, poll))
            continue
        for item in statuses:
            if not isinstance(item, dict):
                continue
            if item.get("context") != EXTERNAL_CONTEXT:
                continue
            # Creator + exact SHA: status обязан быть от доверенного бота и,
            # если несёт sha, совпадать с merge SHA (endpoint уже привязан).
            if not _trusted_status(item, repo, sha, allowed_creators):
                continue
            if not _is_fresh(str(item.get("created_at") or ""), since):
                continue
            status_url = str(item.get("target_url") or "")
            if not _trusted_live_url(status_url, target_url):
                continue
            state = str(item.get("state") or "")
            if state == "success":
                return item
            if state in {"failure", "error"}:
                raise DeploymentError(
                    f"live verify failed: {item.get('description') or state}"
                )
        time.sleep(max(0, poll))
    raise DeploymentTimeout(
        f"live verify did not report after {timeout}s "
        f"(since {since or 'start'}); merge НЕ откатывается"
    )


def _pending_since(target_api: GitHub, target_repo: str, merge_sha: str,
                   run_url: str) -> str:
    """Серверный created_at pending-статуса: точка отсчёта свежести.

    Локальные часы runner'а могут расходиться с GitHub, поэтому опорой
    служит timestamp самого GitHub. Если поставить pending не удалось,
    остаётся локальное время (риск ложного таймаута, но не ложного success).
    """
    try:
        pending = target_api.create_status(
            target_repo,
            merge_sha,
            EXTERNAL_CONTEXT,
            "pending",
            "verify-live dispatched",
            run_url or None,
        )
    except Exception as exc:  # noqa: BLE001 — точка отсчёта не должна ронять gate
        _log(f"cannot set pending external/verify: {exc}")
        return utcnow()
    data = pending if isinstance(pending, dict) else {}
    return str(data.get("created_at") or "") or utcnow()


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

    Таймаут ожидания бросает ``DeploymentTimeout`` (merge не откатывается),
    подтверждённый сбой деплоя/live — ``DeploymentError`` (revert разрешён).
    """
    deployment = manifest.get("deployment")
    if not deployment:
        result = {"state": "skipped", "detail": "deployment не настроен"}
        _progress(core, issue_repo, issue, deploy=result)
        return result
    if not isinstance(deployment, dict):
        raise DeploymentBookkeepingError("deployment must be a mapping")
    if not verify_repo or not verify_token:
        raise DeploymentBookkeepingError(
            "deployment requires HARNESS_VERIFY_REPO and verify token"
        )
    url = str(deployment.get("url") or "")
    names = expected_workflow_names(deployment)
    bootstrap = deployment.get("bootstrap")
    if not deployment_workflow_present(
        target_api,
        target_repo,
        merge_sha,
        workflow_names=names,
        bootstrap=bool(bootstrap) if bootstrap is not None else None,
    ):
        # Bootstrap: сайт/Pages-workflow создаёт отдельный доверенный
        # core / scaffold уже после первого merge. Ждать deployment на merge
        # SHA бессмысленно — такого workflow ещё нет, а revert откатил бы
        # корректный код. Явно фиксируем пропуск в прогрессе.
        result = {
            "state": "skipped",
            "detail": "deploy workflow ещё не создан (нужен core / scaffold)",
            "url": url,
        }
        _progress(core, issue_repo, issue, deploy=result)
        return result

    gate_budget = wait_budget("DEPLOY_GATE_BUDGET_SECONDS", DEFAULT_GATE_BUDGET)
    deploy_timeout = min(
        wait_budget("DEPLOY_WAIT_SECONDS", DEFAULT_DEPLOY_WAIT),
        max(1, gate_budget * DEPLOY_BUDGET_SHARE[0] // DEPLOY_BUDGET_SHARE[1]),
    )
    started = time.monotonic()
    _progress(
        core, issue_repo, issue,
        deploy={"state": "running", "detail": "ждём deployment merge SHA", "url": url},
    )
    run = wait_for_deployment(
        target_api,
        target_repo,
        merge_sha,
        workflow_names=names,
        branch=str(manifest.get("branch") or "") or None,
        environment=str(deployment.get("environment") or "github-pages"),
        timeout=deploy_timeout,
    )
    run_url = str(run.get("html_url") or url)
    _progress(
        core, issue_repo, issue,
        deploy={
            "state": "running",
            "detail": "deployment готов; запущен live browser verify",
            "url": run_url,
        },
    )
    since = _pending_since(target_api, target_repo, merge_sha, run_url)
    GitHub(verify_token).post(
        f"/repos/{verify_repo}/dispatches",
        {
            "event_type": "verify-live",
            "client_payload": {
                "mode": "ref",
                "target": manifest.get("alias") or target_repo.split("/", 1)[-1],
                "target_repo": target_repo,
                "head_sha": merge_sha,
                "live_url": url,
            },
        },
    )
    remaining = gate_budget - int(time.monotonic() - started)
    live_timeout = min(
        wait_budget("LIVE_VERIFY_WAIT_SECONDS", DEFAULT_LIVE_WAIT),
        max(1, remaining),
    )
    server = env("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    wait_live_status(
        target_api,
        target_repo,
        merge_sha,
        since=since,
        target_url=f"{server}/{verify_repo}/actions" if verify_repo else "",
        timeout=live_timeout,
    )
    result = {
        "state": "done",
        "detail": "deployment и live browser verify прошли",
        "url": run_url,
    }
    _progress(core, issue_repo, issue, deploy=result)
    return result
