#!/usr/bin/env python3
"""core / health self-kick: ограниченный «следующий прогон» против cron-starvation.

GitHub реально отдаёт `*/10` cron 1–2 раза в сутки (факт 2026-12-11),
поэтому health не может жить только по расписанию. Вместо этого health
делает ОГРАНИЧЕННЫЙ self-kick: после успешного прогона диспатчит сам себя
с input `reason=stale-watchdog`, не чаще чем раз в HEALTH_KICK_MINUTES
(по умолчанию 30).

Анти-цикл (обязательные предохранители):
  1. Прогон, запущенный самим kick'ом (reason == stale-watchdog), kick
     НЕ делает никогда — цепочка длиннее одного звена невозможна.
  2. Watermark-репозиторная переменная `last_health_run_id`: id прогона,
     по итогам которого ушёл последний kick. Если он младше интервала —
     kick не отправляется («не более одного за интервал», даже при потоке
     реальных событий).
  3. `if: always()` в workflow не используется: kick-шаг идёт только после
     успешного health-прогона и целиком fail-soft (любая ошибка API —
     лог и выход 0, job не падает).

Порядок операций — watermark ставится ДО dispatch: если dispatch не принят,
мы теряем один kick (cron/events остаются страховкой), но инвариант
«не более одного kick за интервал» не нарушается никогда.

Fail-soft: 403/404/сеть при чтении watermark или прогона — kick пропускается,
health живёт по cron/workflow_run/workflow_dispatch. set_variable падает —
kick не отправляется (иначе следующий же прогон сделал бы второй).
"""
from __future__ import annotations

import math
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

WATERMARK_VAR = "last_health_run_id"
STALE_REASON = "stale-watchdog"
HEALTH_WORKFLOW = "health.yml"
DEFAULT_KICK_MINUTES = 30.0
# Верхняя граница интервала: self-kick — предохранитель против cron-starvation.
# Абсурдно большой интервал (как и inf) отключает kick навсегда, поэтому
# ограничиваем сутками (как и нечисловое значение — fail-safe, не fail-open).
MAX_KICK_MINUTES = 24.0 * 60.0


def _sanitize_interval_minutes(value: float) -> float:
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_KICK_MINUTES
    return min(value, MAX_KICK_MINUTES)


def kick_interval_minutes() -> float:
    raw = str(os.environ.get("HEALTH_KICK_MINUTES") or "").strip()
    if not raw:
        return DEFAULT_KICK_MINUTES
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_KICK_MINUTES
    return _sanitize_interval_minutes(value)


def parse_created_at(raw: object) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def should_kick(
    *,
    reason: str,
    last_kick_created_at: datetime | None,
    now: datetime,
    interval_minutes: float,
) -> tuple[bool, str]:
    """Чистое решение о kick. Возвращает (kick?, человекочитаемое пояснение)."""
    interval_minutes = _sanitize_interval_minutes(interval_minutes)
    if str(reason or "").strip() == STALE_REASON:
        return (
            False,
            f"reason={STALE_REASON}: этот прогон сам запущен kick'ом — цепочку не продлеваем",
        )
    if last_kick_created_at is not None:
        age_min = (now - last_kick_created_at).total_seconds() / 60.0
        if age_min < interval_minutes:
            return (
                False,
                f"последний kick {age_min:.1f} мин назад (< {interval_minutes:.0f} мин) — "
                "не более одного за интервал",
            )
    return True, "kick разрешён"


def main() -> int:
    reason = os.environ.get("HEALTH_REASON", "")
    repo = str(os.environ.get("GITHUB_REPOSITORY") or "").strip()
    if not repo:
        print("self-kick: GITHUB_REPOSITORY не задан — пропуск")
        return 0
    run_id = str(os.environ.get("GITHUB_RUN_ID") or "").strip()
    interval = kick_interval_minutes()
    now = datetime.now(timezone.utc)
    try:
        api = GitHub()
    except Exception as exc:  # noqa: BLE001 — fail-soft: health не должен падать из-за kick
        print(f"self-kick: GitHub-клиент недоступен ({_safe_exc(exc)}) — пропуск")
        return 0

    # Watermark: id последнего прогона, по итогам которого ушёл kick.
    last_kick_created_at = None
    try:
        raw = api.get_variable(repo, WATERMARK_VAR)
    except (GitHubError, HarnessError) as exc:
        # 403/404/сеть — не пинаем, health живёт по cron/events.
        print(
            f"self-kick: watermark {WATERMARK_VAR!r} недоступен ({_safe_exc(exc)}) — kick пропущен (fail-soft)"
        )
        return 0
    if raw is not None and str(raw).strip():
        try:
            watermark_run_id = int(str(raw).strip())
        except ValueError:
            print(f"self-kick: watermark {raw!r} не число — считаем отсутствующим")
        else:
            try:
                run = api.get_workflow_run(repo, watermark_run_id)
            except (GitHubError, HarnessError) as exc:
                # Прогон мог быть удалён/протух (404) или API недоступен (403/5xx).
                # Kick не делаем: лучше пропустить, чем словить каскад.
                print(
                    f"self-kick: watermark-прогон {watermark_run_id} недоступен "
                    f"({_safe_exc(exc)}) — kick пропущен (fail-soft)"
                )
                return 0
            created = parse_created_at(run.get("created_at") if isinstance(run, dict) else None)
            if created is None:
                print("self-kick: у watermark-прогона нет created_at — считаем отсутствующим")
            else:
                last_kick_created_at = created

    kick, why = should_kick(
        reason=reason,
        last_kick_created_at=last_kick_created_at,
        now=now,
        interval_minutes=interval,
    )
    print(f"self-kick: {why}")
    if not kick:
        return 0

    # Сначала watermark, потом dispatch: инвариант «≤1 kick за интервал» важнее
    # доставки одного kick. Если set_variable упал — kick не отправляем.
    try:
        api.set_variable(repo, WATERMARK_VAR, run_id or "0")
    except (GitHubError, HarnessError) as exc:
        print(f"self-kick: watermark не записан ({_safe_exc(exc)}) — kick не отправлен (fail-soft)")
        return 0

    ref = str(os.environ.get("GITHUB_REF_NAME") or "main").strip() or "main"
    try:
        api.dispatch_workflow(repo, HEALTH_WORKFLOW, ref, {"reason": STALE_REASON})
    except (GitHubError, HarnessError) as exc:
        print(
            f"self-kick: dispatch {HEALTH_WORKFLOW} не принят ({_safe_exc(exc)}) — fail-soft, watermark оставлен"
        )
        return 0
    print(
        f"self-kick: {HEALTH_WORKFLOW} задиспатчен с reason={STALE_REASON} "
        f"(watermark {WATERMARK_VAR}={run_id or '0'})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
