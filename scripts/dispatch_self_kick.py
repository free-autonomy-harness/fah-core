#!/usr/bin/env python3
"""core / health → `core / dispatch`: ограниченный kick вместо голодающего cron.

Проблема (#78): org-wide GitHub cron starvation — расписание `core / dispatch`
(`*/15`) реально отдаётся раз в несколько часов, и очередь `harness:task`
висит часами. Явные kick'и dispatch уже есть в `core / daily` и
`core / publish`, но обе цепочки сами зависят от cron/редких событий, поэтому
нужен ещё один источник пробуждения: успешный прогон `core / health`.

Почему НЕ `workflow_run`-триггер в dispatch.yml:
`core / health` УЖЕ слушает завершение `core / dispatch`
(.github/workflows/health.yml → workflows: ["core / daily", "core / publish",
"core / dispatch"]). Если dispatch.yml начнёт слушать ещё и `core / health`,
получится ВЗАИМНАЯ пара workflow_run: любой завершённый workflow-run (даже
со skipped-job) порождает `workflow_run: completed`, поэтому цепочка
dispatch → health → dispatch → ... бесконечна на уровне событий. Job-level
guard её не останавливает: workflow всё равно завершается и снова будит
соседа. Поэтому health будит dispatch ЯВНО через API — цепочка односторонняя,
а решение (в т.ч. анти-цикл) принимается в Python и тестируется офлайн.

Анти-цикл (детерминированно, без API):
  Если текущий прогон health сам запущен `workflow_run` от `core / dispatch`
  (`github.event.workflow_run.name == "core / dispatch"`), значит dispatch
  только что отработал, и новый kick закрыл бы цикл
  dispatch → health → dispatch. В этом случае скрипт сразу выходит (exit 0)
  и ничего не кикает.

Предохранители:
  1. Анти-цикл выше — по имени workflow-источника (`workflow_run.name`).
  2. Guard от дублей: если прогон `core / dispatch` уже queued/in_progress
     (Actions runs API), kick не отправляется.
  3. Кап по частоте: не чаще одного kick'а за DISPATCH_KICK_MINUTES
     (по умолчанию 15) — считается по последнему завершённому прогону
     dispatch (его `updated_at`).

Fail-soft: любая ошибка API — лог и exit 0; health никогда не падает из-за
кика. Если список прогонов недоступен, kick НЕ отправляется (fail-closed:
лучше пропустить один kick, чем породить каскад прогонов).
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    GitHub,
    GitHubError,
    HarnessError,
    redact_secret_values,
    redact_secrets,
)


def _safe_exc(exc: BaseException) -> str:
    return redact_secret_values(redact_secrets(str(exc)))

DISPATCH_WORKFLOW = "dispatch.yml"
DISPATCH_WORKFLOW_NAME = "core / dispatch"
# Причина kick'а — попадает в inputs `core / dispatch` и виден в UI/lогах.
KICK_REASON = "health-self-kick"
DEFAULT_KICK_MINUTES = 15.0
# Статусы прогона, при которых dispatch ещё «жив» (в т.ч. ждёт concurrency-группу).
ACTIVE_STATUSES = {"queued", "in_progress", "waiting", "pending", "requested"}


def kick_interval_minutes() -> float:
    """Интервал капа по частоте (DISPATCH_KICK_MINUTES)."""
    raw = str(os.environ.get("DISPATCH_KICK_MINUTES") or "").strip()
    if not raw:
        return DEFAULT_KICK_MINUTES
    try:
        value = float(raw)
    except ValueError:
        print(
            f"[dispatch-kick] invalid DISPATCH_KICK_MINUTES={raw!r}; "
            f"using {DEFAULT_KICK_MINUTES}",
            file=sys.stderr,
        )
        return DEFAULT_KICK_MINUTES
    return value if value > 0 else DEFAULT_KICK_MINUTES


def parse_time(raw: object) -> datetime | None:
    """Разбор ISO-таймстампа GitHub (Z → UTC). None — если разобрать нельзя."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def is_dispatch_run(run: dict) -> bool:
    """Прогон относится именно к `core / dispatch`."""
    if not isinstance(run, dict):
        return False
    name = str(run.get("name") or "")
    path = str(run.get("path") or "")
    return name == DISPATCH_WORKFLOW_NAME or path.endswith(f"/{DISPATCH_WORKFLOW}")


def decide(
    *,
    trigger_workflow: str,
    runs: list[dict],
    now: datetime,
    interval_minutes: float,
) -> tuple[bool, str]:
    """Чистое решение о kick'е `core / dispatch`.

    `trigger_workflow` — имя workflow, чьё завершение запустило текущий health
    (`github.event.workflow_run.name`; пусто для schedule/workflow_dispatch).
    `runs` — прогоны `core / dispatch` из Actions API.
    Возвращает (kick?, человекочитаемое пояснение).
    """
    trigger = str(trigger_workflow or "").strip()
    if trigger == DISPATCH_WORKFLOW_NAME:
        return (
            False,
            f"health запущен самим `{DISPATCH_WORKFLOW_NAME}` (workflow_run) — "
            "цепочку dispatch→health→dispatch не продлеваем",
        )

    dispatch_runs = [run for run in (runs or []) if is_dispatch_run(run)]

    active = [
        run
        for run in dispatch_runs
        if str(run.get("status") or "").lower() in ACTIVE_STATUSES
    ]
    if active:
        return (
            False,
            f"активный прогон `{DISPATCH_WORKFLOW_NAME}` уже есть "
            f"({len(active)}) — дубль не кикаем",
        )

    finished: list[datetime] = []
    for run in dispatch_runs:
        if str(run.get("status") or "").lower() != "completed":
            continue
        stamp = parse_time(run.get("updated_at")) or parse_time(run.get("created_at"))
        if stamp is not None:
            finished.append(stamp)
    if finished:
        last = max(finished)
        age_min = (now - last).total_seconds() / 60.0
        if age_min < interval_minutes:
            return (
                False,
                f"последний прогон `{DISPATCH_WORKFLOW_NAME}` завершён "
                f"{age_min:.1f} мин назад (< {interval_minutes:.0f} мин) — "
                "не чаще одного за интервал",
            )

    return True, "kick разрешён"


def list_dispatch_runs(api: GitHub, repo: str) -> list[dict]:
    """Прогоны `core / dispatch` (Actions API). Основной endpoint — по файлу."""
    path = f"/repos/{repo}/actions/workflows/{DISPATCH_WORKFLOW}/runs?per_page=50"
    try:
        data = api.get(path)
    except GitHubError as exc:
        if exc.status != 404:
            raise
        # Файл workflow переименован/удалён — общий список прогонов репо.
        data = api.get(f"/repos/{repo}/actions/runs?per_page=100")
    if not isinstance(data, dict):
        return []
    runs = data.get("workflow_runs")
    if not isinstance(runs, list):
        return []
    return [run for run in runs if isinstance(run, dict) and is_dispatch_run(run)]


def _run() -> int:
    repo = str(os.environ.get("GITHUB_REPOSITORY") or "").strip()
    if not repo:
        print("dispatch-kick: GITHUB_REPOSITORY не задан — пропуск")
        return 0

    trigger_workflow = str(os.environ.get("HEALTH_TRIGGER_WORKFLOW") or "").strip()
    interval = kick_interval_minutes()
    now = datetime.now(timezone.utc)

    try:
        api = GitHub()
    except Exception as exc:  # noqa: BLE001 — fail-soft: health не должен падать
        print(f"dispatch-kick: GitHub-клиент недоступен ({_safe_exc(exc)}) — пропуск")
        return 0

    try:
        runs = list_dispatch_runs(api, repo)
    except (GitHubError, HarnessError) as exc:
        # Fail-closed: без списка прогонов не доказать, что дубля нет.
        print(
            f"dispatch-kick: прогоны `{DISPATCH_WORKFLOW_NAME}` недоступны ({_safe_exc(exc)}) — "
            "kick пропущен (fail-soft)"
        )
        return 0

    kick, why = decide(
        trigger_workflow=trigger_workflow,
        runs=runs,
        now=now,
        interval_minutes=interval,
    )
    print(f"dispatch-kick: {why}")
    if not kick:
        return 0

    ref = str(os.environ.get("GITHUB_REF_NAME") or "main").strip() or "main"
    try:
        api.dispatch_workflow(repo, DISPATCH_WORKFLOW, ref, {"reason": KICK_REASON})
    except (GitHubError, HarnessError) as exc:
        print(
            f"dispatch-kick: dispatch {DISPATCH_WORKFLOW} не принят ({_safe_exc(exc)}) — "
            "fail-soft, очередь подхватят cron/events"
        )
        return 0
    print(f"dispatch-kick: {DISPATCH_WORKFLOW} задиспатчен (ref={ref}, reason={KICK_REASON})")
    return 0


def main() -> int:
    """Тонкая обёртка: kick не должен никогда ронять health-job."""
    try:
        return _run()
    except Exception as exc:  # noqa: BLE001 — fail-soft по построению
        print(f"dispatch-kick: fail-soft: {_safe_exc(exc)}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
