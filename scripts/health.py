#!/usr/bin/env python3
"""core / health: сводка состояния харнеса для Actions summary и логов."""
from __future__ import annotations

import os
import sys
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    GitHub,
    GitHubError,
    HarnessError,
    env,
    issue_labels,
    load_progress,
    load_target,
    parse_state_comment,
    truthy,
    upsert_progress,
)

# P4.3: валидатор «отчёт противоречит сам себе». Импорт fail-soft: если
# модуль не импортируется, health продолжает работать без этой проверки.
try:
    from scripts import progress_check  # noqa: E402
except Exception as _progress_check_error:  # noqa: BLE001 — см. fail-soft выше
    progress_check = None  # type: ignore[assignment]
    print(
        f"[health] progress_check unavailable: {_progress_check_error}",
        file=sys.stderr,
    )


def progress_check_line(
    api: GitHub,
    repo: str,
    issue: dict,
    comments: list[dict],
    bot: str,
) -> str:
    """Fail-soft проверка противоречий отчёта одной issue (P4.3).

    Противоречия публикуются одним комментарием с маркером (anti-spam:
    повторный прогон с тем же телом ничего не пишет). Любая ошибка —
    строка в сводке и stderr, но не падение health.
    """
    if progress_check is None:
        return ""
    number = int(issue["number"])
    try:
        contradictions = progress_check.scan_issue(
            comments, issue_labels(issue), bot=bot
        )
        action = progress_check.sync_comment(
            api,
            repo,
            number,
            contradictions,
            bot=bot,
            # Комментарии уже скачаны health'ом: не делаем второй GET.
            comments=comments,
        )
    except Exception as exc:  # noqa: BLE001 — проверка не роняет health
        print(f"[progress-check] issue #{number}: fail-soft: {exc}", file=sys.stderr)
        return f"- issue #{number}: проверка противоречий недоступна (fail-soft): {exc}"
    if not contradictions:
        return ""
    print(
        f"[progress-check] issue #{number}: {len(contradictions)} contradiction(s): "
        + "; ".join(contradictions),
        file=sys.stderr,
    )
    return f"- issue #{number}: ОТЧЁТ ПРОТИВОРЕЧИТ СЕБЕ: {len(contradictions)} ({action})"


def _parse_timestamp(raw: object) -> datetime | None:
    """ISO-время из API/progress в UTC; naive-значение считается UTC.

    GitHub отдаёт ``...Z``, но progress-поля и старые комментарии могут быть
    без зоны. Раньше вычитание naive из aware падало с TypeError (не
    ValueError) — поэтому ловим оба и возвращаем None для мусора.
    """
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def heartbeat(api: GitHub, repo: str, issues: list[dict]) -> None:
    """Обновить деталь этапа «агент», чтобы сводка не висела без пояснения."""
    bot = env("HARNESS_BOT_LOGIN") or "free-autonomy-harness-bot[bot]"
    now = datetime.now(timezone.utc)
    for issue in issues:
        number = int(issue["number"])
        comments = api.issue_comments(repo, number)
        for comment in comments:
            # Удаляем только legacy ledger-комментарии бота: маркер в теле
            # человеческого комментария (цитата/подделка) не повод удалять
            # чужой текст (fail-closed).
            author = str((comment.get("user") or {}).get("login") or "")
            if author != bot:
                continue
            if "<!-- harness-run-ledger v1 -->" in str(comment.get("body") or ""):
                try:
                    api.delete_comment(repo, int(comment["id"]))
                except HarnessError:
                    pass
        progress = load_progress(comments, bot)
        agent = progress.get("agent") or {}
        if str(agent.get("state")) != "running":
            continue
        # heartbeat сам обновляет issue.updated_at; длительность считаем от
        # фактического dispatch, как и watchdog.
        started = _parse_timestamp(
            progress.get("run_started_at") or issue.get("updated_at")
        )
        minutes = (
            max(0, int((now - started).total_seconds() // 60))
            if started is not None
            else 0
        )
        upsert_progress(
            api,
            repo,
            number,
            # Это обзор, а не признак жизни прогона: heartbeat_at (по нему
            # idle watchdog dispatch решает, что run мёртв) не продлеваем.
            bump_heartbeat=False,
            # Compare-and-set: пока читали комментарии, work/agent мог
            # завершить этап. Не воскрешаем running поверх done/failed.
            expected={"agent": "running"},
            agent={
                "state": "running",
                "detail": f"агент выполняется ~{minutes} мин, ждём work / notify",
                # Не затираем ссылку на work/agent, поставленную воркером.
                "url": str(agent.get("url") or os.environ.get("WORK_RUN_URL") or ""),
            },
        )


# Живой факт 2026-12-11: часовой cron fain пропадает на часы; в 17:30
# прошло 163 мин, но kick не сработал. Порог 90 мин — восстановление в пределах 1.5 ч.
DEFAULT_NEWS_STALE_MINUTES = 90
NEWS_WORKFLOW = "news-update.yml"
NEWS_WORKFLOW_NAME = "Update news"
# Сколько страниц истории news-прогонов читать максимум (100 на страницу).
NEWS_RUNS_MAX_PAGES = 3


def _news_watchdog_enabled() -> bool:
    """Watchdog выключается только явным ``NEWS_WATCHDOG=0``.

    Пустое значение и любые другие значения сохраняют прежнее поведение
    (включено), чтобы оператор мог временно отключить watchdog одной
    переменной, не меняя код или workflow target-репозитория.
    """
    return os.environ.get("NEWS_WATCHDOG", "").strip() != "0"


def _news_stale_minutes() -> int:
    raw = os.environ.get("NEWS_STALE_MINUTES", "").strip()
    if not raw:
        return DEFAULT_NEWS_STALE_MINUTES
    try:
        value = int(raw)
    except ValueError:
        print(
            f"[news-watchdog] invalid NEWS_STALE_MINUTES={raw!r}; "
            f"using {DEFAULT_NEWS_STALE_MINUTES}",
            file=sys.stderr,
        )
        return DEFAULT_NEWS_STALE_MINUTES
    return max(1, value)


def _news_repo_and_branch() -> tuple[str, str]:
    """Resolve fain from the manifest, with explicit env overrides."""
    manifest = load_target("fain")
    repo = os.environ.get("NEWS_REPO", "").strip() or str(manifest["repo"])
    branch = os.environ.get("NEWS_BRANCH", "").strip() or str(manifest["branch"])
    return repo, branch


def _news_workflow_runs(api: GitHub, repo: str, branch: str) -> list[dict]:
    """Return recent ``Update news`` runs of ``branch`` from the Actions API.

    Раньше читалась одна страница общего ``/actions/runs``: при десятках
    workflow свежий news-run мог оказаться за пределами первых 100 записей,
    а успех на другой ветке считался свежим для целевой. Теперь фильтр по
    workflow и ветке делает сам API, а страницы читаются до конца (с
    предохранителем от бесконечной истории).
    """
    runs: list[dict] = []
    quoted_branch = urllib.parse.quote(branch, safe="")
    for page in range(1, NEWS_RUNS_MAX_PAGES + 1):
        path = (
            f"/repos/{repo}/actions/workflows/{NEWS_WORKFLOW}/runs"
            f"?per_page=100&branch={quoted_branch}&page={page}"
        )
        data = api.get(path) or {}
        batch = data.get("workflow_runs", []) if isinstance(data, dict) else []
        runs.extend(run for run in batch if isinstance(run, dict))
        if len(batch) < 100:
            break
    return [
        run
        for run in runs
        if str(run.get("name") or "") == NEWS_WORKFLOW_NAME
        or str(run.get("path") or "").endswith(f"/{NEWS_WORKFLOW}")
    ]


def _run_time(run: dict, *keys: str) -> datetime | None:
    for key in keys:
        parsed = _parse_timestamp(run.get(key))
        if parsed is not None:
            return parsed
    return None


def news_watchdog(
    api: GitHub,
    *,
    now: datetime | None = None,
    stale_minutes: int | None = None,
) -> str | None:
    """Kick a stale fain news update, unless one is already active.

    Returns a human-readable summary line when the watchdog acts or cannot
    inspect fain. ``None`` means that there was nothing to report. GitHub
    permission/not-found errors are deliberately fail-soft: the regular
    health report must still be produced.
    """
    if not _news_watchdog_enabled():
        return None

    try:
        repo, branch = _news_repo_and_branch()
    except HarnessError as exc:
        return f"- news watchdog: warning: cannot resolve fain target: {exc}"

    try:
        runs = _news_workflow_runs(api, repo, branch)
    except GitHubError as exc:
        if exc.status in {403, 404}:
            print(
                f"[news-watchdog] cannot inspect {repo} Actions runs "
                f"(HTTP {exc.status}); fail-soft",
                file=sys.stderr,
            )
            return (
                f"- news watchdog: warning: cannot inspect {repo} Actions runs "
                f"(HTTP {exc.status}); no dispatch"
            )
        raise
    except HarnessError as exc:
        print(
            f"[news-watchdog] cannot inspect {repo} Actions runs: {exc}; fail-soft",
            file=sys.stderr,
        )
        return f"- news watchdog: warning: cannot inspect {repo} Actions runs; no dispatch"

    # status != completed покрывает не только queued/in_progress, но и
    # waiting/requested/pending: любой незавершённый прогон блокирует kick.
    active = [
        run
        for run in runs
        if str(run.get("status") or "").strip().lower() != "completed"
    ]
    if active:
        return "- news watchdog: active news-update run exists; no dispatch"

    successful = [
        run
        for run in runs
        if str(run.get("conclusion") or "").lower() == "success"
    ]
    if not successful:
        # No successful run can be proven fresh. Treat this as stale, but only
        # after the active-run guard above so a queued first run is safe.
        last_success_at = None
    else:
        last_success_at = max(
            (
                parsed
                for run in successful
                if (parsed := _run_time(run, "updated_at", "created_at")) is not None
            ),
            default=None,
        )

    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    limit = stale_minutes if stale_minutes is not None else _news_stale_minutes()
    limit = max(1, int(limit))

    if last_success_at is not None and current - last_success_at <= timedelta(minutes=limit):
        return None

    try:
        api.dispatch_workflow(repo, NEWS_WORKFLOW, branch, {"bootstrap": "off"})
    except GitHubError as exc:
        if exc.status in {403, 404}:
            print(
                f"[news-watchdog] stale news-update in {repo}, but dispatch failed "
                f"(HTTP {exc.status}); fail-soft",
                file=sys.stderr,
            )
            return (
                f"- news watchdog: stale → dispatch failed (HTTP {exc.status}); "
                "no kick"
            )
        raise
    except HarnessError as exc:
        print(
            f"[news-watchdog] stale news-update in {repo}, but dispatch failed: {exc}",
            file=sys.stderr,
        )
        return "- news watchdog: stale → dispatch failed; no kick"

    age = (
        f", last success {int((current - last_success_at).total_seconds() // 60)}m old"
        if last_success_at is not None
        else ", no successful run found"
    )
    message = f"- news watchdog: stale → kicked {NEWS_WORKFLOW} in {repo}{age}"
    print(f"[news-watchdog] stale → kicked {NEWS_WORKFLOW} in {repo}{age}")
    return message


def repair_closed_queue(api: GitHub, repo: str, *, limit: int = 20) -> list[int]:
    """Починить stale queued на недавно закрытых прогонах (ретро-инцидент #180).

    У закрытой issue больше нет agent heartbeat, поэтому обычный repair из
    upsert_progress сам не наступит. Скан ограничен последними done-issue,
    чтобы health не ходил по всей истории репозитория.
    """
    bot = env("HARNESS_BOT_LOGIN") or "free-autonomy-harness-bot[bot]"
    issues = api.list_issues(
        repo,
        labels="harness:done",
        state="all",
        sort="updated",
        direction="desc",
        limit=limit,
    )
    repaired: list[int] = []
    for issue in issues:
        if str(issue.get("state") or "") != "closed":
            continue
        number = int(issue["number"])
        progress = load_progress(api.issue_comments(repo, number), bot)
        queued = progress.get("queued") or {}
        done = progress.get("done") or {}
        stale = (
            str(queued.get("state") or "") == "running"
            and str(queued.get("detail") or "") == "ожидает свободный dispatch"
        )
        finished = str(done.get("state") or "") in {"done", "failed", "skipped", "give-up"}
        if not stale or not finished:
            continue
        upsert_progress(api, repo, number, done=done)
        repaired.append(number)
    return repaired


def main() -> int:
    repo = env("GITHUB_REPOSITORY", required=True)
    api = GitHub()

    paused = truthy(api.get_variable(repo, "HARNESS_PAUSED"))
    failures = api.get_variable(repo, "HARNESS_FAILURES") or "0"
    dry_run = truthy(api.get_variable(repo, "HARNESS_DRY_RUN"))

    labels = {
        "blocked": api.list_issues(repo, labels="harness:blocked"),
        # active может быть уже закрыт (задачу закрыли, лейбл остался) —
        # state/plan-обзор должен видеть и такие issue.
        "active": api.list_issues(repo, labels="harness:active", state="all"),
        "continue": api.list_issues(repo, labels="harness:continue"),
        "task": api.list_issues(repo, labels="harness:task"),
        # dry-run (A/B-эксперимент): dispatch их не запускает, но оператор
        # должен видеть их в обзоре, пока PR ждёт merge-решения.
        "dry-run": api.list_issues(repo, labels="harness:dry-run"),
        # Ниже failed входит в state/plan report: ключ обязан существовать.
        "failed": api.list_issues(repo, labels="harness:failed"),
        # Терминальные/полуручные состояния: publish replay, approve и
        # guard-лейблы ждут человека, но их progress/state тоже должен быть
        # виден в health, а не теряться между группами.
        "publish": api.list_issues(repo, labels="harness:publish"),
        "needs-approval": api.list_issues(repo, labels="harness:needs-approval"),
        "needs-labels": api.list_issues(repo, labels="harness:needs-labels"),
    }

    lines = [
        "# Harness health",
        f"- paused: **{paused}**",
        f"- failures (агрегат с последнего resume): {failures}",
        f"- dry-run: {dry_run}",
    ]
    try:
        watchdog_line = news_watchdog(api)
    except Exception as exc:  # noqa: BLE001 — watchdog не должен ронять health
        print(f"[news-watchdog] fail-soft: {exc}", file=sys.stderr)
        watchdog_line = f"- news watchdog: warning: fail-soft: {exc}"
    if watchdog_line:
        lines.append(watchdog_line)
    for name, issues in labels.items():
        lines.append(f"- {name}: {len(issues)} " + ", ".join(f"#{i['number']}" for i in issues))

    heartbeat(api, repo, labels["active"])
    try:
        repaired_queue = repair_closed_queue(api, repo)
        if repaired_queue:
            lines.append(
                "- progress queue repaired: "
                + ", ".join(f"#{number}" for number in repaired_queue)
            )
    except Exception as exc:  # noqa: BLE001 — ретро-repair не роняет health
        print(f"[health] closed queue repair fail-soft: {exc}", file=sys.stderr)

    bot = env("HARNESS_BOT_LOGIN") or "free-autonomy-harness-bot[bot]"
    # State и план должны быть видны и для активной задачи: в issue #10 их не
    #было именно потому, что state создавался только после успешного publish.
    for group in (
        "active",
        "continue",
        "failed",
        "blocked",
        "dry-run",
        "task",
        "publish",
        "needs-approval",
        "needs-labels",
    ):
        for issue in labels[group]:
            number = int(issue["number"])
            state = None
            # Комментарии скачиваются один раз и для state, и для
            # проверки противоречий ниже — лишних GET нет.
            comments = api.issue_comments(repo, number)
            for comment in reversed(comments):
                author = str((comment.get("user") or {}).get("login") or "")
                if bot and author != bot:
                    continue
                parsed = parse_state_comment(str(comment.get("body") or ""))
                if parsed:
                    state = parsed
                    break
            if state:
                plan = state.get("plan")
                steps = len(plan) if isinstance(plan, list) else 0
                try:
                    state_failures = int(state.get("failures") or 0)
                except (TypeError, ValueError):
                    state_failures = 0
                lines.append(
                    f"- issue #{number}: iteration {state.get('iteration')}, "
                    f"finished={state.get('finished')}, plan_steps={steps}, "
                    f"failures={state_failures}, "
                    f"next={str(state.get('next') or '')[:120]}"
                )
            else:
                lines.append(f"- issue #{number}: state-комментарий отсутствует, план не записан")
            # P4.3: отчёт не должен противоречить сам себе. Fail-soft:
            # противоречия — комментарий в issue и лог, не падение цикла.
            check_line = progress_check_line(api, repo, issue, comments, bot)
            if check_line:
                lines.append(check_line)

    if paused or labels["blocked"]:
        lines.insert(1, "## ALERT: harness остановлен или есть заблокированные задачи")

    print("\n".join(lines))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
