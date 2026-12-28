#!/usr/bin/env python3
"""Per-issue счётчик ошибок (P2.1).

Раньше счётчик ошибок был **глобальной** repo variable `HARNESS_FAILURES`:
одна ошибка в issue A добавляла к общему счётчику и могла заблокировать
совсем другую issue B. Теперь счётчик каждой issue живёт в её же
state-комментарии (`<!-- harness-state v1 -->`, поле `failures`), а глобальная
переменная остаётся агрегатом («сколько всего ошибок с последнего resume») —
только для health и наблюдаемости.

Семантика:
- ошибка публикации -> `failures` этой issue +1;
- `failures >= BLOCK_AFTER` -> `harness:blocked` **на этой issue** (она уходит
  из очереди; остальные issue продолжают работать);
- `failures >= GLOBAL_PAUSE_AFTER` -> глобальная пауза `HARNESS_PAUSED=true`
  (страховка от системной поломки: одна и та же issue падает третий раз);
- успех публикации -> `failures` этой issue = 0.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    DEFAULT_BOT_LOGIN,
    GitHub,
    HarnessError,
    env,
    parse_state_comment,
    redact_text,
    upsert_state,
)

# Имя поля в state-комментарии.
FAILURES_FIELD = "failures"
# Две ошибки подряд в одной issue -> блокируем только её.
BLOCK_AFTER = 2
# Третья ошибка в той же issue -> глобальная пауза (системная поломка).
GLOBAL_PAUSE_AFTER = 3


def bot_login() -> str:
    return env("HARNESS_BOT_LOGIN") or DEFAULT_BOT_LOGIN


def read_state(api: GitHub, repo: str, issue: int) -> dict[str, Any]:
    """State-комментарий бота этой issue (пустой dict, если его нет).

    Только бот может писать состояние: issue публичные, комментарии людей
    не должны влиять на счётчик.

    Ошибка чтения (transient API) — это НЕ «состояния нет»: fail-closed,
    выбрасываем HarnessError, чтобы вызывающий не записал пустой state и не
    затёр iteration/plan/finished.
    """
    bot = bot_login()
    try:
        comments = list(api.issue_comments(repo, issue))
    except Exception as exc:  # noqa: BLE001 - любую ошибку чтения считаем fail-closed
        raise HarnessError(f"cannot read state of #{issue}: {exc}") from exc
    for comment in reversed(comments):
        author = str((comment.get("user") or {}).get("login") or "")
        if bot and author != bot:
            continue
        parsed = parse_state_comment(str(comment.get("body") or ""))
        if parsed:
            return parsed
    return {}


def read_failures(api: GitHub, repo: str, issue: int) -> int:
    """Счётчик ошибок этой issue (0, если счётчика нет)."""
    raw = read_state(api, repo, issue).get(FAILURES_FIELD)
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError, OverflowError):
        # OverflowError — Infinity из json.loads: мусор в счётчике, не сбой.
        return 0


def write_failures(api: GitHub, repo: str, issue: int, value: int) -> int:
    """Записать счётчик в state-комментарий, сохранив остальные поля.

    Состояние агента (план, iteration, finished) не затирается: счётчик —
    дополнительное поле того же канала.

    Запись best-effort: если GitHub не даёт записать комментарий, пайплайн
    публикации не должен падать из-за счётчика (лейбл `harness:blocked`
    остаётся рабочим механизмом блокировки).
    """
    try:
        state = read_state(api, repo, issue)
    except HarnessError as exc:
        # Fail-closed: state не прочитан -> не перезаписываем комментарий,
        # иначе потеряем iteration/plan/finished (остаётся только failures).
        print(
            f"[failures] cannot read state of #{issue}, counter not written: "
            f"{redact_text(exc)}",
            file=sys.stderr,
        )
        return int(value)
    state[FAILURES_FIELD] = int(value)
    try:
        upsert_state(api, repo, issue, state)
    except Exception as exc:  # noqa: BLE001 - счётчик не должен ломать пайплайн
        print(
            f"[failures] cannot persist counter of #{issue}: {redact_text(exc)}",
            file=sys.stderr,
        )
    return int(value)


def increment_failure(api: GitHub, repo: str, issue: int) -> int:
    """Ошибка в этой issue: счётчик +1, вернуть новое значение.

    Ошибка чтения state пробрасывается как HarnessError (fail-closed):
    считать от нуля и перезаписывать state при сбое API нельзя.
    """
    return write_failures(api, repo, issue, read_failures(api, repo, issue) + 1)


def reset_failures(api: GitHub, repo: str, issue: int) -> int:
    """Успех: счётчик этой issue обнулён."""
    return write_failures(api, repo, issue, 0)
