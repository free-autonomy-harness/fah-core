#!/usr/bin/env python3
"""Resume: снять HARNESS_PAUSED/dry-run, сбросить failures, вернуть blocked -> task.

Terminal `harness:give-up` resume не обходит: его снимает оператор, после
чего задача возвращается в очередь отдельным task/continue или следующим
запуском resume.

Про `harness:dry-run` (per-issue лейбл A/B-эксперимента): resume снимает его
вместе с failed/blocked и возвращает задачу в обычную очередь — снятие лейбла
оператором вручную делает то же самое (dispatch подхватит задачу по cron или
по следующему событию queue-label).
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    GIVE_UP_LABEL,
    MAX_ITERATIONS,
    GitHub,
    HarnessError,
    env,
    issue_labels,
    live_issue_labels,
    parse_state_comment,
    pending_stage_updates,
    redact_secret_values,
    redact_secrets,
    truthy,
    upsert_progress,
)
from scripts.failures import reset_failures  # noqa: E402


def _redact_text(text: object) -> str:
    """P2 #8: сообщения об ошибках в stderr не должны нести сырые секреты."""
    return redact_secret_values(redact_secrets(str(text)))

# Маркер комментария о лимите итераций: resume не должен писать его повторно.
LIMIT_MARKER = "`core / resume`: лимит итераций"
# Лейблы очереди/эксперимента, которые снимаются при возврате в blocked.
QUEUE_LABELS = (
    "harness:task",
    "harness:continue",
    "harness:dry-run",
    "harness:failed",
)


def _bot_login() -> str:
    return env("HARNESS_BOT_LOGIN") or "free-autonomy-harness-bot[bot]"


def latest_bot_state(comments: list[dict]) -> dict | None:
    """Состояние задавать может только бот — issue публичные."""
    bot = _bot_login()
    for comment in reversed(comments):
        author = str((comment.get("user") or {}).get("login") or "")
        if bot and author != bot:
            continue
        parsed = parse_state_comment(str(comment.get("body") or ""))
        if parsed:
            return parsed
    return None


def leave_blocked(api: GitHub, repo: str, number: int, comments: list[dict]) -> None:
    """Лимит итераций: оставить задачу в harness:blocked, снять очередь/dry-run.

    Иначе resume каждый раз возвращает ту же задачу и снова упирается в лимит.
    Комментарий пишется один раз: повторные resume не спамят issue.
    """
    for label in QUEUE_LABELS:
        api.remove_label(repo, number, label)
    api.add_labels(repo, number, ["harness:blocked"])
    upsert_progress(
        api,
        repo,
        number,
        done={"state": "failed", "detail": "лимит итераций исчерпан"},
    )
    bot = _bot_login()
    already_noted = any(
        LIMIT_MARKER in str(comment.get("body") or "")
        for comment in comments
        if not bot or str((comment.get("user") or {}).get("login") or "") == bot
    )
    if not already_noted:
        api.comment(
            repo,
            number,
            f"{LIMIT_MARKER} ({MAX_ITERATIONS}) уже исчерпан, задача оставлена "
            "в `harness:blocked`. Переформулируйте задачу.",
        )


def _label_names(issue: dict) -> set[str]:
    return {
        str(label.get("name") or "")
        for label in issue.get("labels") or []
        if isinstance(label, dict)
    }


def _resume_blocked_by_give_up(
    api: GitHub, repo: str, number: int, context: str
) -> bool:
    """Terminal guard для resume; ошибка live-read также запрещает requeue."""
    try:
        live = live_issue_labels(api, repo, number)
    except Exception as exc:  # noqa: BLE001 — stale snapshot не разрешает requeue
        print(
            f"[resume] #{number}: cannot verify give-up state ({context}): "
            f"{_redact_text(exc)}; skip",
            file=sys.stderr,
        )
        return True
    return GIVE_UP_LABEL in live


def main() -> int:
    repo = env("GITHUB_REPOSITORY", required=True)
    api = GitHub()
    api.set_variable(repo, "HARNESS_PAUSED", "false")
    api.set_variable(repo, "HARNESS_FAILURES", "0")
    # Возвращаем полностью автономный цикл: без ручного merge после publish.
    api.set_variable(repo, "HARNESS_DRY_RUN", "false")
    print("[resume] pause=false failures=0 dry_run=false")

    # И failed, и blocked, и dry-run возвращаются в очередь: state/plan из
    # issue говорит, продолжать итерацию (harness:continue) или начать задачу
    # заново. harness:dry-run — задачи A/B-эксперимента (PR создан, merge ждал
    # оператора): resume снимает экспериментальный режим целиком
    # (HARNESS_DRY_RUN=false выше), поэтому per-issue лейбл тоже снимаем —
    # иначе dispatch снова пропустит задачу как dry-run.
    targets: dict[int, dict] = {}
    for label_name in (
        "harness:blocked",
        "harness:failed",
        "harness:dry-run",
        GIVE_UP_LABEL,
    ):
        for issue in api.list_issues(repo, labels=label_name):
            targets[int(issue["number"])] = issue
    requeued = False
    for number in sorted(targets):
        issue = targets[number]
        # publish уже работает с этим issue (открытый PR): очередь/resume
        # одновременно с ним гонял бы два процесса по одной задаче.
        if "harness:publish" in _label_names(issue):
            print(f"[resume] #{number}: harness:publish in flight, skip")
            continue
        if GIVE_UP_LABEL in issue_labels(issue):
            # Resume не имеет права обходить terminal give-up. Оператор сначала
            # снимает harness:give-up; только после этого следующий resume
            # (или новый task/continue) возвращает задачу в очередь.
            print(f"[resume] #{number}: give-up, skip")
            continue
        # list_issues — stale snapshot. До мутаций перечитываем live-labels:
        # give-up мог появиться после построения очереди resume.
        if _resume_blocked_by_give_up(api, repo, number, "before state"):
            print(f"[resume] #{number}: give-up or unknown state, skip")
            continue
        comments = api.issue_comments(repo, number)
        state = latest_bot_state(comments)
        try:
            iteration = int(state.get("iteration") or 1) if state else 0
        except (TypeError, ValueError):
            iteration = 0
        if iteration > MAX_ITERATIONS:
            # Give-up мог появиться во время чтения state — поверх terminal
            # лимит-комментарий/progress не записываем.
            if _resume_blocked_by_give_up(api, repo, number, "before iteration limit"):
                print(f"[resume] #{number}: give-up or unknown state, skip")
                continue
            leave_blocked(api, repo, number, comments)
            print(f"[resume] #{number}: iteration limit, blocked")
            continue

        resume_label = (
            "harness:continue"
            if state and not truthy(str(state.get("finished")))
            else "harness:task"
        )
        # Последний live-guard непосредственно перед снятием terminal-лейблов
        # и возвратом task/continue: give-up мог появиться во время чтения state.
        if _resume_blocked_by_give_up(api, repo, number, "before requeue"):
            print(f"[resume] #{number}: give-up or unknown state, skip")
            continue
        # Resume тоже атомарно завершает старое состояние до queue-label.
        # harness:dry-run снимается вместе с failed: иначе задача вернётся
        # в очередь с лейблом эксперимента и dispatch её снова пропустит.
        for label in (
            "harness:blocked",
            "harness:failed",
            "harness:task",
            "harness:continue",
            "harness:dry-run",
        ):
            if label != resume_label:
                api.remove_label(repo, number, label)
        api.add_labels(repo, number, [resume_label])
        # Per-issue счётчик ошибок обнуляем вместе с блокировкой: задача
        # возвращается в очередь как «чистая». Глобальный агрегат сброшен
        # выше (HARNESS_FAILURES=0).
        try:
            reset_failures(api, repo, number)
        except HarnessError as exc:
            print(
                f"[resume] cannot reset failures of #{number}: {_redact_text(exc)}",
                file=sys.stderr,
            )
        # Этапы прошлого прогона сбрасываются общим helper'ом: иначе agent
        # running / verify failed из старой попытки читались как состояние
        # нового прогона.
        updates = pending_stage_updates(keep=("queued", "done"))
        updates["queued"] = {"state": "running", "detail": f"core / resume -> `{resume_label}`"}
        updates["done"] = {"state": "pending"}
        upsert_progress(api, repo, number, **updates)
        requeued = True
        api.comment(
            repo,
            number,
            f"`core / resume`: блокировка снята, задача возвращена в очередь (`{resume_label}`).",
        )
        print(f"[resume] unblocked #{number}")
    if requeued:
        try:
            # label мог уже быть на issue и не дать нового события labeled.
            api.dispatch_workflow(repo, "dispatch.yml", api.default_branch(repo), {})
        except HarnessError as exc:
            print(
                f"[resume] cannot request dispatch: {_redact_text(exc)}",
                file=sys.stderr,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
