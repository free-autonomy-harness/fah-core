#!/usr/bin/env python3
"""Issue-watcher: периодический обход issue core-репозитория
(delete/resurrect/leave).

Слой автоматизирует края жизненного цикла issue (владелец, 29.12): триггер
примерно через сутки после открытия, если задача не завершена; все пороги,
лейблы и лимиты — декларативно в ``fah.config.yml`` (секция ``issue_watcher``)
+ env-оверрайды ``HARNESS_ISSUE_WATCHER_*`` (литералов в коде нет).

Правила (чистая функция ``decide``):

* RESURRECT open (stuck): issue open, возраст >= ``min_age_days``, есть
  противоречивый терминальный лейбл (``blocked``/``failed``/``archive``/
  ``done`` на OPEN issue), активности (комментарии/обновление issue) не было
  ``activity_window_days``. Снять терминальные лейблы, обеспечить
  queue-лейбл (``harness:task``), аудит-комментарий с маркером.
* RESURRECT closed (failed): issue closed с лейблом ``failed`` (и БЕЗ
  ``done``: failed != done), закрыто не раньше ``min_age_days`` назад,
  число прошлых resurrect-маркеров < ``max_resurrect_attempts``. Reopen,
  снять failed/archive/done/queue-терминальные, добавить queue-лейбл,
  аудит-комментарий.
* попытки на пределе -> ``leave`` + один эскалационный комментарий
  (маркер escalate; повторно не комментируется).
* DELETE (close): (a) точные дубликаты заголовков (нормализация: lower,
  схлопнутые пробелы, срез пунктуации по краям) среди open issue — закрыть
  НОВЕЙШИЙ дубликат ``not_planned`` с комментарием-ссылкой на старейший
  (консервативно: только точное совпадение, минимум 2 в группе);
  (b) open, возраст >= ``stale_days``, ноль комментариев, нет ``target:*`` и
  active-лейблов -> close ``not_planned`` с комментарием.
* LEAVE: всё остальное (umbrella ``harness:project``, active, свежие,
  closed done без failed, unknown).

Идемпотентность: маркер ``<!-- issue-watcher v1 -->`` (префикс из конфига)
ищется в комментариях ДО мутаций; уже обработанные (с маркером) не
мутируются повторно. Ошибка API по одному issue -> skip, цикл продолжается.
``--dry-run`` печатает план без единой мутации.

Конфиг (``fah.config.yml``, секция ``issue_watcher``) + env
``HARNESS_ISSUE_WATCHER_*``. Мусор в секции/env -> fail-closed disabled +
redacted warning, ноль вызовов GitHub. Секретов в конфиге нет.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    GitHub,
    GitHubError,
    HarnessError,
    env,
    load_fah_config,
    redact,
    redact_secret_values,
    redact_secrets,
)

__all__ = [
    "CycleReport",
    "Decision",
    "IssueWatcherConfig",
    "Outcome",
    "apply_decision",
    "decide",
    "load_config",
    "main",
    "normalize_title",
    "run_cycle",
]

# --------------------------------------------------------------------- env
ENV_PREFIX = "HARNESS_ISSUE_WATCHER_"
ENV_ENABLED = ENV_PREFIX + "ENABLED"
ENV_MIN_AGE_DAYS = ENV_PREFIX + "MIN_AGE_DAYS"
ENV_STALE_DAYS = ENV_PREFIX + "STALE_DAYS"
ENV_ACTIVITY_WINDOW_DAYS = ENV_PREFIX + "ACTIVITY_WINDOW_DAYS"
ENV_MAX_RESURRECT_ATTEMPTS = ENV_PREFIX + "MAX_RESURRECT_ATTEMPTS"
ENV_MAX_ISSUES_PER_RUN = ENV_PREFIX + "MAX_ISSUES_PER_RUN"
ENV_MAX_PAGES = ENV_PREFIX + "MAX_PAGES"
ENV_REQUEST_TIMEOUT = ENV_PREFIX + "REQUEST_TIMEOUT"
ENV_CLOSED_WINDOW_DAYS = ENV_PREFIX + "CLOSED_WINDOW_DAYS"
ENV_DRY_RUN_ONLY = ENV_PREFIX + "DRY_RUN_ONLY"
ENV_LABEL_TERMINAL = ENV_PREFIX + "LABEL_TERMINAL"
ENV_LABEL_FAILED = ENV_PREFIX + "LABEL_FAILED"
ENV_LABEL_DONE = ENV_PREFIX + "LABEL_DONE"
ENV_LABEL_RESURRECT = ENV_PREFIX + "LABEL_RESURRECT"
ENV_LABEL_QUEUE = ENV_PREFIX + "LABEL_QUEUE"
ENV_LABEL_ACTIVE = ENV_PREFIX + "LABEL_ACTIVE"
ENV_LABEL_UMBRELLA = ENV_PREFIX + "LABEL_UMBRELLA"
ENV_LABEL_ACTIVE_PROGRESS = ENV_PREFIX + "LABEL_ACTIVE_PROGRESS"
ENV_TARGET_LABEL_PREFIX = ENV_PREFIX + "TARGET_LABEL_PREFIX"
ENV_MARKER_PREFIX = ENV_PREFIX + "MARKER_PREFIX"
ENV_CLOSE_REASON = ENV_PREFIX + "CLOSE_REASON"
ENV_ALLOW_DUPLICATES = ENV_PREFIX + "ALLOW_DUPLICATES"
ENV_ALLOW_STALE_CLOSE = ENV_PREFIX + "ALLOW_STALE_CLOSE"

# Fallback'и только для отсутствующей секции; рабочие значения — в
# fah.config.yml (issue_watcher:). Никаких «магических» порогов в логике.
DEFAULT_ENABLED = True
DEFAULT_MIN_AGE_DAYS = 1
DEFAULT_STALE_DAYS = 90
DEFAULT_ACTIVITY_WINDOW_DAYS = 1
DEFAULT_MAX_RESURRECT_ATTEMPTS = 3
DEFAULT_MAX_ISSUES_PER_RUN = 50
DEFAULT_MAX_PAGES = 5
DEFAULT_REQUEST_TIMEOUT = 30
DEFAULT_CLOSED_WINDOW_DAYS = 30
DEFAULT_LABELS_TERMINAL = (
    "harness:blocked",
    "harness:failed",
    "harness:archive",
    "harness:done",
)
DEFAULT_LABELS_FAILED = ("harness:failed",)
DEFAULT_LABELS_DONE = ("harness:done",)
DEFAULT_LABELS_RESURRECT = (
    "harness:failed",
    "harness:archive",
    "harness:blocked",
    "harness:done",
)
DEFAULT_LABEL_QUEUE = "harness:task"
DEFAULT_LABEL_ACTIVE = "harness:active"
DEFAULT_LABEL_UMBRELLA = "harness:project"
DEFAULT_LABEL_ACTIVE_PROGRESS = ("harness:active", "harness:continue")
DEFAULT_TARGET_LABEL_PREFIX = "target:"
DEFAULT_MARKER_PREFIX = "<!-- issue-watcher v1 -->"
DEFAULT_CLOSE_REASON = "not_planned"
DEFAULT_ALLOW_DUPLICATES = True
DEFAULT_ALLOW_STALE_CLOSE = True

_TRUE_WORDS = frozenset({"1", "true", "yes", "on"})
_FALSE_WORDS = frozenset({"0", "false", "no", "off"})
_PUNCT = " \t\r\n.,:;!?-—–_/|()[]{}<>#"


def _log(message: str) -> None:
    print(message, flush=True)


def _warn(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _mask_text(
    value: Any, limit: int = 240, *, api: Any = None
) -> str:
    """Свободный текст -> безопасная короткая строка (как unconfirmed_wiring)."""
    if value is None:
        return ""
    text = str(value).replace("\x00", "")
    text = redact_secrets(text)
    text = redact_secret_values(text)
    secrets: list[str] = []
    for candidate in (
        os.environ.get("GH_TOKEN"),
        os.environ.get("GITHUB_TOKEN"),
        getattr(api, "token", None) if api is not None else None,
    ):
        if isinstance(candidate, str) and len(candidate) >= 4:
            secrets.append(candidate)
    if secrets:
        text = redact(text, secrets)
    if len(text) > limit:
        text = text[: max(0, limit - 1)] + "…"
    return text


# --------------------------------------------------------------------- config
@dataclass(frozen=True)
class IssueWatcherConfig:
    """Декларативная конфигурация issue_watcher (fah.config.yml + env)."""

    enabled: bool = DEFAULT_ENABLED
    min_age_days: int = DEFAULT_MIN_AGE_DAYS
    stale_days: int = DEFAULT_STALE_DAYS
    activity_window_days: int = DEFAULT_ACTIVITY_WINDOW_DAYS
    max_resurrect_attempts: int = DEFAULT_MAX_RESURRECT_ATTEMPTS
    max_issues_per_run: int = DEFAULT_MAX_ISSUES_PER_RUN
    max_pages: int = DEFAULT_MAX_PAGES
    request_timeout: int = DEFAULT_REQUEST_TIMEOUT
    closed_window_days: int = DEFAULT_CLOSED_WINDOW_DAYS
    label_terminal: tuple[str, ...] = DEFAULT_LABELS_TERMINAL
    label_failed: tuple[str, ...] = DEFAULT_LABELS_FAILED
    label_done: tuple[str, ...] = DEFAULT_LABELS_DONE
    label_resurrect: tuple[str, ...] = DEFAULT_LABELS_RESURRECT
    label_queue: str = DEFAULT_LABEL_QUEUE
    label_active: str = DEFAULT_LABEL_ACTIVE
    label_umbrella: str = DEFAULT_LABEL_UMBRELLA
    label_active_progress: tuple[str, ...] = DEFAULT_LABEL_ACTIVE_PROGRESS
    target_label_prefix: str = DEFAULT_TARGET_LABEL_PREFIX
    marker_prefix: str = DEFAULT_MARKER_PREFIX
    close_reason: str = DEFAULT_CLOSE_REASON
    allow_duplicates: bool = DEFAULT_ALLOW_DUPLICATES
    allow_stale_close: bool = DEFAULT_ALLOW_STALE_CLOSE
    error: str = ""


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _env_text(environ: Mapping[str, str], name: str) -> str:
    return str(environ.get(name) or "").strip()


def _strict_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE_WORDS:
            return True
        if text in _FALSE_WORDS:
            return False
    return None


def _strict_int(value: Any, *, minimum: int = 0) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= minimum else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = int(text, 10)
        except ValueError:
            return None
        return number if number >= minimum else None
    return None


def _text_list(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",")]
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        items = [str(item).strip() for item in value if str(item).strip()]
    else:
        return ()
    out: list[str] = []
    for item in items:
        if item and item not in out:
            out.append(item)
    return tuple(out)


def _strict_list(value: Any) -> tuple[str, ...] | None:
    """Список/CSV непустых строк; иной тип/пустой -> None (мусор)."""
    if isinstance(value, str):
        return _text_list(value) or None
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        items = _text_list(value)
        return items or None
    return None


def load_config(
    config: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> IssueWatcherConfig:
    """Собрать ``IssueWatcherConfig`` из fah.config.yml + env.

    Fail-closed: любой мусор в секции ``issue_watcher`` или в валидном
    непустом env-оверрайде -> ``enabled=False`` + redacted ``error``,
    вызывающий код не делает ни одного вызова GitHub. Явный
    ``enabled: false`` (конфиг/env) — штатное выключенное состояние без
    ошибки. Пустой env-оверрайд (``vars.X || ''`` из workflow) не
    перекрывает конфиг.
    """
    env_map: Mapping[str, str] = os.environ if environ is None else environ
    cfg = load_fah_config() if config is None else config

    def fail(reason: str) -> IssueWatcherConfig:
        return IssueWatcherConfig(
            enabled=False, error=_mask_text(reason, 240)
        )

    if cfg is None:
        cfg = {}
    if not isinstance(cfg, Mapping):
        return fail("конфиг не mapping — disabled (fail-closed)")
    section = cfg.get("issue_watcher")
    if section is None:
        # Отсутствие секции: дефолты (enabled=True по решению владельца —
        # watcher должен работать из коробки), но всё настраиваемо.
        section = {}
    if not isinstance(section, Mapping):
        return fail("issue_watcher не mapping — disabled (fail-closed)")

    raw_labels = section.get("labels")
    if raw_labels is not None and not isinstance(raw_labels, Mapping):
        return fail("issue_watcher.labels не mapping — disabled (fail-closed)")
    labels: Mapping[str, Any] = raw_labels if isinstance(raw_labels, Mapping) else {}

    # enabled
    env_enabled = _env_text(env_map, ENV_ENABLED)
    raw_enabled: Any = env_enabled if env_enabled else section.get(
        "enabled", DEFAULT_ENABLED
    )
    enabled = _strict_bool(raw_enabled)
    if enabled is None:
        return fail("issue_watcher.enabled не bool — disabled (fail-closed)")
    if not enabled:
        return IssueWatcherConfig(enabled=False)

    def setting_int(
        env_name: str,
        key: str,
        default: int,
        *,
        minimum: int = 0,
    ) -> tuple[int | None, str]:
        raw_env = _env_text(env_map, env_name)
        raw: Any = raw_env if raw_env else section.get(key, default)
        parsed = _strict_int(raw, minimum=minimum)
        if parsed is None:
            return None, f"issue_watcher.{key}/{env_name}: не целое >= {minimum}"
        return parsed, ""

    min_age_days, err = setting_int(ENV_MIN_AGE_DAYS, "min_age_days", DEFAULT_MIN_AGE_DAYS)
    if err:
        return fail(err + " — disabled (fail-closed)")
    stale_days, err = setting_int(
        ENV_STALE_DAYS, "stale_days", DEFAULT_STALE_DAYS, minimum=1
    )
    if err:
        return fail(err + " — disabled (fail-closed)")
    activity_window_days, err = setting_int(
        ENV_ACTIVITY_WINDOW_DAYS, "activity_window_days", DEFAULT_ACTIVITY_WINDOW_DAYS
    )
    if err:
        return fail(err + " — disabled (fail-closed)")
    max_resurrect_attempts, err = setting_int(
        ENV_MAX_RESURRECT_ATTEMPTS,
        "max_resurrect_attempts",
        DEFAULT_MAX_RESURRECT_ATTEMPTS,
        minimum=1,
    )
    if err:
        return fail(err + " — disabled (fail-closed)")
    max_issues_per_run, err = setting_int(
        ENV_MAX_ISSUES_PER_RUN, "max_issues_per_run", DEFAULT_MAX_ISSUES_PER_RUN, minimum=1
    )
    if err:
        return fail(err + " — disabled (fail-closed)")
    max_pages, err = setting_int(ENV_MAX_PAGES, "max_pages", DEFAULT_MAX_PAGES, minimum=1)
    if err:
        return fail(err + " — disabled (fail-closed)")
    request_timeout, err = setting_int(
        ENV_REQUEST_TIMEOUT, "request_timeout", DEFAULT_REQUEST_TIMEOUT, minimum=1
    )
    if err:
        return fail(err + " — disabled (fail-closed)")
    closed_window_days, err = setting_int(
        ENV_CLOSED_WINDOW_DAYS, "closed_window_days", DEFAULT_CLOSED_WINDOW_DAYS, minimum=1
    )
    if err:
        return fail(err + " — disabled (fail-closed)")
    assert None not in (
        min_age_days, stale_days, activity_window_days, max_resurrect_attempts,
        max_issues_per_run, max_pages, request_timeout, closed_window_days,
    )

    def setting_bool(
        env_name: str, key: str, default: bool
    ) -> tuple[bool | None, str]:
        raw_env = _env_text(env_map, env_name)
        raw: Any = raw_env if raw_env else section.get(key, default)
        parsed = _strict_bool(raw)
        if parsed is None:
            return None, f"issue_watcher.{key}/{env_name}: не bool"
        return parsed, ""

    allow_duplicates, err = setting_bool(ENV_ALLOW_DUPLICATES, "allow_duplicates", DEFAULT_ALLOW_DUPLICATES)
    if err:
        return fail(err + " — disabled (fail-closed)")
    allow_stale_close, err = setting_bool(
        ENV_ALLOW_STALE_CLOSE, "allow_stale_close", DEFAULT_ALLOW_STALE_CLOSE
    )
    if err:
        return fail(err + " — disabled (fail-closed)")

    def setting_list(
        env_name: str, key: str, default: tuple[str, ...], *, minimum_len: int = 1
    ) -> tuple[tuple[str, ...] | None, str]:
        raw_env = _env_text(env_map, env_name)
        raw: Any = raw_env if raw_env else labels.get(key)
        if raw is None:
            raw = section.get(key)
        if raw is None:
            parsed: tuple[str, ...] | None = default
        else:
            parsed = _strict_list(raw)
            if parsed is None or len(parsed) < minimum_len:
                return None, f"issue_watcher.labels.{key}/{env_name}: не список строк"
        return parsed, ""

    label_terminal, err = setting_list(
        ENV_LABEL_TERMINAL, "terminal", DEFAULT_LABELS_TERMINAL
    )
    if err:
        return fail(err + " — disabled (fail-closed)")
    label_failed, err = setting_list(ENV_LABEL_FAILED, "failed", DEFAULT_LABELS_FAILED)
    if err:
        return fail(err + " — disabled (fail-closed)")
    label_done, err = setting_list(ENV_LABEL_DONE, "done", DEFAULT_LABELS_DONE)
    if err:
        return fail(err + " — disabled (fail-closed)")
    label_resurrect, err = setting_list(
        ENV_LABEL_RESURRECT, "resurrect_remove", DEFAULT_LABELS_RESURRECT
    )
    if err:
        return fail(err + " — disabled (fail-closed)")
    label_active_progress, err = setting_list(
        ENV_LABEL_ACTIVE_PROGRESS, "active_progress", DEFAULT_LABEL_ACTIVE_PROGRESS
    )
    if err:
        return fail(err + " — disabled (fail-closed)")

    def setting_text(env_name: str, key: str, default: str) -> tuple[str, str]:
        raw = _env_text(env_map, env_name)
        if not raw:
            value = labels.get(key)
            if value is None:
                value = section.get(key)
            if value is None:
                return default, ""
            if not isinstance(value, str):
                return "", f"issue_watcher.{key}/{env_name}: не строка"
            raw = value.strip()
            if not raw:
                return "", f"issue_watcher.{key}/{env_name}: пусто"
        return raw, ""

    label_queue, err = setting_text(ENV_LABEL_QUEUE, "queue", DEFAULT_LABEL_QUEUE)
    if err:
        return fail(err + " — disabled (fail-closed)")
    label_active, err = setting_text(
        ENV_LABEL_ACTIVE, "active", DEFAULT_LABEL_ACTIVE
    )
    if err:
        return fail(err + " — disabled (fail-closed)")
    label_umbrella, err = setting_text(
        ENV_LABEL_UMBRELLA, "umbrella", DEFAULT_LABEL_UMBRELLA
    )
    if err:
        return fail(err + " — disabled (fail-closed)")
    target_label_prefix, err = setting_text(
        ENV_TARGET_LABEL_PREFIX, "target_prefix", DEFAULT_TARGET_LABEL_PREFIX
    )
    if err:
        return fail(err + " — disabled (fail-closed)")
    marker_prefix, err = setting_text(
        ENV_MARKER_PREFIX, "marker_prefix", DEFAULT_MARKER_PREFIX
    )
    if err:
        return fail(err + " — disabled (fail-closed)")
    close_reason, err = setting_text(
        ENV_CLOSE_REASON, "close_reason", DEFAULT_CLOSE_REASON
    )
    if err:
        return fail(err + " — disabled (fail-closed)")

    assert label_terminal is not None and label_failed is not None
    assert label_done is not None and label_resurrect is not None
    assert label_active_progress is not None
    assert allow_duplicates is not None and allow_stale_close is not None

    return IssueWatcherConfig(
        enabled=True,
        min_age_days=min_age_days,
        stale_days=stale_days,
        activity_window_days=activity_window_days,
        max_resurrect_attempts=max_resurrect_attempts,
        max_issues_per_run=max_issues_per_run,
        max_pages=max_pages,
        request_timeout=request_timeout,
        closed_window_days=closed_window_days,
        label_terminal=label_terminal,
        label_failed=label_failed,
        label_done=label_done,
        label_resurrect=label_resurrect,
        label_queue=label_queue,
        label_active=label_active,
        label_umbrella=label_umbrella,
        label_active_progress=label_active_progress,
        target_label_prefix=target_label_prefix,
        marker_prefix=marker_prefix,
        close_reason=close_reason,
        allow_duplicates=allow_duplicates,
        allow_stale_close=allow_stale_close,
    )


# --------------------------------------------------------------------- helpers
def _parse_ts(value: Any) -> datetime | None:
    """ISO-время GitHub -> aware UTC datetime; мусор/пусто -> None."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _labels(raw: Any) -> list[str]:
    out: list[str] = []
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return out
    for item in raw:
        name = item.get("name") if isinstance(item, Mapping) else item
        if isinstance(name, str):
            name = name.strip()
            if name and name not in out:
                out.append(name)
    return out


def normalize_title(title: Any) -> str:
    """Нормализация заголовка для консервативного поиска дублей."""
    text = " ".join(str(title or "").lower().split())
    return text.strip(_PUNCT)


@dataclass
class IssueState:
    """Нормализованное состояние issue для чистой ``decide``."""

    number: int
    title: str = ""
    state: str = "open"
    labels: tuple[str, ...] = ()
    created_at: str = ""
    updated_at: str = ""
    closed_at: str = ""
    comments_count: int = 0
    last_activity_at: str = ""
    watcher_markers: int = 0
    escalate_marked: bool = False
    is_duplicate_of: int | None = None


@dataclass
class Decision:
    action: str = "leave"
    reason: str = ""
    code: str = ""
    remove_labels: tuple[str, ...] = ()
    add_labels: tuple[str, ...] = ()
    close: bool = False
    reopen: bool = False
    comment: str = ""
    comment_kind: str = ""  # "resurrect" | "escalate" | "delete"
    count_attempt: bool = False


def build_comment(
    kind: str, cfg: IssueWatcherConfig, *, reason: str = "", duplicate_of: int | None = None
) -> str:
    """Текст комментария с маркером из конфига (kind в маркере)."""
    marker = f"{cfg.marker_prefix} {kind}"
    if kind == "resurrect-open":
        body = (
            f"{marker}\n\n"
            "## Issue watcher: возврат в очередь\n\n"
            f"Причина: {reason}.\n"
            f"Сняты терминальные лейблы, выставлен `{cfg.label_queue}`. "
            "Задача возвращена в работу."
        )
    elif kind == "resurrect-closed":
        body = (
            f"{marker}\n\n"
            "## Issue watcher: переоткрытие проваленной задачи\n\n"
            f"Причина: {reason}.\n"
            f"Сняты: {', '.join('`' + l + '`' for l in cfg.label_resurrect)}; "
            f"выставлен `{cfg.label_queue}`."
        )
    elif kind == "escalate":
        body = (
            f"{marker}\n\n"
            "## Issue watcher: нужен оператор\n\n"
            f"Причина: {reason}.\n"
            f"Лимит попыток возврата (`max_resurrect_attempts`) исчерпан — "
            "автоматический возврат остановлен, требуется ручное решение."
        )
    elif kind == "delete-duplicate":
        link = f"#{duplicate_of}" if duplicate_of else "старейшее issue"
        body = (
            f"{marker}\n\n"
            "## Issue watcher: дубликат закрыт\n\n"
            f"Причина: {reason}.\n"
            f"Исходное issue: {link}."
        )
    elif kind == "delete-stale":
        body = (
            f"{marker}\n\n"
            "## Issue watcher: закрыто как устаревшее\n\n"
            f"Причина: {reason}.\n"
            "Нет комментариев и активности;issue закрыто как `not_planned`."
        )
    else:
        body = f"{marker}\n\n## Issue watcher\n\n{reason}"
    return body


# --------------------------------------------------------------------- decide
def decide(
    issue_state: IssueState | Mapping[str, Any],
    now: datetime,
    cfg: IssueWatcherConfig,
) -> Decision:
    """Чистое решение по одному issue: delete / resurrect / leave.

    ``now`` — aware UTC datetime. ``issue_state`` — ``IssueState`` или
    mapping с теми же полями (created_at/updated_at/closed_at/
    last_activity_at в ISO, ``watcher_markers`` — число прошлых
    resurrect-маркеров, ``escalate_marked`` — был ли escalate-комментарий,
    ``is_duplicate_of`` — номер старейшего issue при точном дубле).
    """
    if isinstance(issue_state, Mapping):
        st = IssueState(
            number=int(issue_state.get("number") or 0),
            title=str(issue_state.get("title") or ""),
            state=str(issue_state.get("state") or "open").strip().lower(),
            labels=tuple(_labels(issue_state.get("labels"))),
            created_at=str(issue_state.get("created_at") or ""),
            updated_at=str(issue_state.get("updated_at") or ""),
            closed_at=str(issue_state.get("closed_at") or ""),
            comments_count=int(issue_state.get("comments_count") or 0),
            last_activity_at=str(issue_state.get("last_activity_at") or ""),
            watcher_markers=int(issue_state.get("watcher_markers") or 0),
            escalate_marked=bool(issue_state.get("escalate_marked")),
            is_duplicate_of=issue_state.get("is_duplicate_of"),
        )
    else:
        st = issue_state

    labels = set(st.labels)

    def leave(reason: str, code: str = "leave") -> Decision:
        return Decision("leave", reason, code)

    # Умбрелла проекта — вне очереди и вне watcher'а.
    if cfg.label_umbrella in labels:
        return leave("umbrella issue", "umbrella")

    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)

    created = _parse_ts(st.created_at)
    closed = _parse_ts(st.closed_at)
    updated = _parse_ts(st.updated_at)

    # --- active progress: issue уже в работе (лейблы из конфига)
    if cfg.label_active in labels:
        return leave("active label present", "active")
    if any(label in labels for label in cfg.label_active_progress):
        return leave("active progress label present", "active-progress")

    min_age = timedelta(days=cfg.min_age_days)
    stale = timedelta(days=cfg.stale_days)
    activity_window = timedelta(days=cfg.activity_window_days)

    if st.state == "open":
        # Свежие issue не трогаем вообще (триггер ~1 день после открытия).
        age = (now - created) if created is not None else None
        if age is None:
            # Без даты создания fail-closed: считаем слишком молодым.
            return leave("missing created_at", "no-created-at")
        if age < min_age:
            return leave("too young", "too-young")

        # --- DELETE (a): точный дубликат (новейший в группе)
        if cfg.allow_duplicates and st.is_duplicate_of is not None:
            return Decision(
                action="delete",
                reason=f"exact duplicate of #{st.is_duplicate_of}",
                code="duplicate",
                close=True,
                comment=build_comment(
                    "delete-duplicate",
                    cfg,
                    reason="точное совпадение нормализованного заголовка",
                    duplicate_of=int(st.is_duplicate_of),
                ),
                comment_kind="delete-duplicate",
            )

        terminal_on_open = [label for label in cfg.label_terminal if label in labels]
        # --- RESURRECT (open, stuck)
        if terminal_on_open:
            # Не трогаем, если была активность в окне.
            last_activity = max(
                [ts for ts in (created, updated, _parse_ts(st.last_activity_at)) if ts is not None],
                default=None,
            )
            if last_activity is not None and (now - last_activity) < activity_window:
                return leave("recent activity within window", "recent-activity")

            if st.watcher_markers >= cfg.max_resurrect_attempts:
                if st.escalate_marked:
                    return leave("resurrect attempts capped; escalated", "attempts-capped")
                return Decision(
                    action="leave",
                    reason="resurrect attempts capped; escalate",
                    code="attempts-capped-escalate",
                    comment=build_comment(
                        "escalate",
                        cfg,
                        reason=(
                            f"issue #{st.number}: попыток возврата "
                            f"{st.watcher_markers} >= {cfg.max_resurrect_attempts}"
                        ),
                    ),
                    comment_kind="escalate",
                )

            remove: list[str] = []
            for label in cfg.label_terminal:
                if label in labels and label not in remove:
                    remove.append(label)
            add: list[str] = []
            if cfg.label_queue not in labels:
                add.append(cfg.label_queue)
            reason = (
                f"open issue с терминальным лейблом "
                f"({', '.join(terminal_on_open)}) без активности "
                f"{cfg.activity_window_days} дн."
            )
            return Decision(
                action="resurrect",
                reason=reason,
                code="resurrect-open",
                remove_labels=tuple(remove),
                add_labels=tuple(add),
                comment=build_comment("resurrect-open", cfg, reason=reason),
                comment_kind="resurrect-open",
                count_attempt=True,
            )

        # --- DELETE (b): stale, zero comments, no target/active labels
        if cfg.allow_stale_close and age >= stale:
            has_target = any(
                label.startswith(cfg.target_label_prefix) for label in labels
            )
            if (
                st.comments_count == 0
                and not has_target
                and cfg.label_active not in labels
                and not any(label in labels for label in cfg.label_active_progress)
                and cfg.label_umbrella not in labels
            ):
                reason = (
                    f"open issue старше {cfg.stale_days} дн. без комментариев, "
                    f"{cfg.target_label_prefix}- и active-лейблов"
                )
                return Decision(
                    action="delete",
                    reason=reason,
                    code="stale",
                    close=True,
                    comment=build_comment("delete-stale", cfg, reason=reason),
                    comment_kind="delete-stale",
                )

        return leave("no rule matched", "no-rule")

    if st.state == "closed":
        has_failed = any(label in labels for label in cfg.label_failed)
        has_done = any(label in labels for label in cfg.label_done)
        # failed != done: закрытая done (даже с failed рядом) — не провал.
        if not has_failed or has_done:
            return leave("closed without failed (or done)", "closed-not-failed")
        closed_at = closed or updated
        if closed_at is None:
            return leave("missing closed_at", "no-closed-at")
        closed_age = now - closed_at
        if closed_age < min_age:
            return leave("closed too recently", "closed-too-young")
        if st.watcher_markers >= cfg.max_resurrect_attempts:
            if st.escalate_marked:
                return leave("resurrect attempts capped; escalated", "attempts-capped")
            return Decision(
                action="leave",
                reason="resurrect attempts capped; escalate",
                code="attempts-capped-escalate",
                comment=build_comment(
                    "escalate",
                    cfg,
                    reason=(
                        f"issue #{st.number}: попыток возврата "
                        f"{st.watcher_markers} >= {cfg.max_resurrect_attempts}"
                    ),
                ),
                comment_kind="escalate",
            )
        remove = [label for label in cfg.label_resurrect if label in labels]
        add = [] if cfg.label_queue in labels else [cfg.label_queue]
        reason = (
            f"closed issue с лейблом {', '.join(l for l in cfg.label_failed if l in labels)} "
            f"закрыто {closed_age.days} дн. назад без done"
        )
        return Decision(
            action="resurrect",
            reason=reason,
            code="resurrect-closed",
            remove_labels=tuple(remove),
            add_labels=tuple(add),
            reopen=True,
            comment=build_comment("resurrect-closed", cfg, reason=reason),
            comment_kind="resurrect-closed",
            count_attempt=True,
        )

    return leave("unknown state", "unknown-state")


# --------------------------------------------------------------------- API
@dataclass
class Outcome:
    issue: int
    action: str = "leave"
    reason: str = ""
    code: str = ""
    mutated: bool = False
    commented: bool = False
    error: str = ""


@dataclass
class CycleReport:
    scanned: int = 0
    outcomes: list[Outcome] = field(default_factory=list)
    fatal_error: str = ""
    disabled: bool = False
    dry_run: bool = False
    config_error: str = ""

    def counts(self) -> dict[str, int]:
        counts = {"resurrected": 0, "deleted": 0, "left": 0, "errors": 0}
        for outcome in self.outcomes:
            if outcome.error:
                counts["errors"] += 1
            if outcome.action == "resurrect" and (outcome.mutated or self.dry_run):
                counts["resurrected"] += 1
            elif outcome.action == "delete" and (outcome.mutated or self.dry_run):
                counts["deleted"] += 1
            else:
                counts["left"] += 1
        return counts

    @property
    def exit_code(self) -> int:
        if self.fatal_error or self.config_error:
            return 1
        return 1 if any(outcome.error for outcome in self.outcomes) else 0


def _safe_error(exc: BaseException, api: Any = None) -> str:
    status = getattr(exc, "status", None)
    prefix = f"HTTP {status}: " if status else ""
    return _mask_text(
        f"{prefix}{type(exc).__name__}: {str(exc) or ''}", 240, api=api
    )


def _api_get(api: Any, path: str, timeout: int) -> Any:
    try:
        return api.get(path, timeout=timeout)
    except TypeError:
        return api.get(path)


def _list_issues_paged(
    api: Any,
    repo: str,
    *,
    state: str,
    cfg: IssueWatcherConfig,
    max_issues: int,
    sort: str = "created",
    direction: str = "asc",
) -> list[dict[str, Any]]:
    """Ограниченный list issue (open или closed) с пагинацией до max_pages.

    open — старейшие первыми (``created/asc``), closed — свежие первыми
    (``updated/desc``), чтобы окно ``closed_window_days`` не терялось за
    сотнями старых закрытых issue.
    """
    out: list[dict[str, Any]] = []
    page = 1
    while page <= cfg.max_pages and len(out) < max_issues:
        path = (
            f"/repos/{repo}/issues?state={state}&sort={sort}&direction={direction}"
            f"&per_page=100&page={page}"
        )
        batch = _api_get(api, path, cfg.request_timeout)
        if batch is None:
            break
        if not isinstance(batch, list):
            raise HarnessError(f"list issues вернул не список ({type(batch).__name__})")
        for item in batch:
            if not isinstance(item, Mapping):
                continue
            if item.get("pull_request"):
                continue
            out.append(dict(item))
            if len(out) >= max_issues:
                break
        if len(batch) < 100:
            break
        page += 1
    return out


def _comment_body(item: Any) -> str:
    if isinstance(item, Mapping):
        return str(item.get("body") or "")
    return str(getattr(item, "body", "") or "")


def _comment_ts(item: Any) -> datetime | None:
    if isinstance(item, Mapping):
        return _parse_ts(item.get("updated_at") or item.get("created_at"))
    return None


def _read_comments(api: Any, repo: str, number: int, cfg: IssueWatcherConfig) -> list[Any]:
    reader = getattr(api, "issue_comments", None)
    if callable(reader):
        comments = reader(repo, number)
    else:
        comments = _api_get(
            api, f"/repos/{repo}/issues/{number}/comments?per_page=100", cfg.request_timeout
        )
    if comments is None:
        return []
    if not isinstance(comments, list):
        raise HarnessError(f"comments #{number}: не список")
    return comments


def _marker_kind(body: str, cfg: IssueWatcherConfig) -> str:
    prefix = cfg.marker_prefix
    if not prefix or prefix not in body:
        return ""
    idx = body.find(prefix)
    tail = body[idx + len(prefix):].strip()
    token = tail.split(None, 1)[0] if tail else ""
    if token.startswith("resurrect"):
        return "resurrect"
    if token.startswith("escalate"):
        return "escalate"
    if token.startswith("delete"):
        return "delete"
    # Голый маркер без kind считаем resurrect-маркером (совместимость).
    return "resurrect"


def _enrich(
    issue: Mapping[str, Any], comments: list[Any], cfg: IssueWatcherConfig, now: datetime
) -> IssueState:
    number = int(issue.get("number") or 0)
    watcher_markers = 0
    escalate_marked = False
    last_activity: datetime | None = None
    for item in comments:
        body = _comment_body(item)
        kind = _marker_kind(body, cfg)
        if kind == "resurrect":
            watcher_markers += 1
        elif kind == "escalate":
            escalate_marked = True
        ts = _comment_ts(item)
        if kind != "escalate" and ts is not None:
            if last_activity is None or ts > last_activity:
                last_activity = ts
    raw_comments = issue.get("comments")
    comments_count = len(comments)
    if isinstance(raw_comments, int) and not isinstance(raw_comments, bool):
        comments_count = max(comments_count, raw_comments)
    updated = _parse_ts(issue.get("updated_at"))
    if updated is not None and (last_activity is None or updated > last_activity):
        last_activity = updated
    return IssueState(
        number=number,
        title=str(issue.get("title") or ""),
        state=str(issue.get("state") or "open").strip().lower(),
        labels=tuple(_labels(issue.get("labels"))),
        created_at=str(issue.get("created_at") or ""),
        updated_at=str(issue.get("updated_at") or ""),
        closed_at=str(issue.get("closed_at") or ""),
        comments_count=comments_count,
        last_activity_at=last_activity.isoformat() if last_activity else "",
        watcher_markers=watcher_markers,
        escalate_marked=escalate_marked,
    )


def _ensure_label(api: Any, repo: str, name: str) -> None:
    ensure = getattr(api, "ensure_label", None)
    if callable(ensure):
        ensure(repo, name)


def _apply_labels(
    api: Any, repo: str, number: int, current: Sequence[str], add: Sequence[str], remove: Sequence[str]
) -> bool:
    """PATCH issue labels (атомарный набор), фолбэк — add/remove."""
    result = [label for label in current if label not in set(remove)]
    for label in add:
        if label not in result:
            result.append(label)
    if result == list(current):
        return False
    update = getattr(api, "update_issue", None)
    if callable(update):
        update(repo, number, labels=result)
        return True
    if add and hasattr(api, "add_labels"):
        api.add_labels(repo, number, list(add))
    for label in remove:
        if hasattr(api, "remove_label"):
            api.remove_label(repo, number, label)
    return True


def apply_decision(
    api: Any, repo: str, issue: Mapping[str, Any], decision: Decision, cfg: IssueWatcherConfig
) -> Outcome:
    """Применить ``Decision`` к issue. Ошибки пробрасываются вызывающему."""
    number = int(issue["number"])
    if decision.action == "leave":
        if decision.comment:
            api.comment(repo, number, decision.comment)
            return Outcome(
                number, "leave", decision.reason, decision.code,
                mutated=False, commented=True,
            )
        return Outcome(number, "leave", decision.reason, decision.code)

    current = _labels(issue.get("labels"))
    for label in decision.add_labels:
        _ensure_label(api, repo, label)
    mutated = False
    if decision.action == "resurrect":
        result = [label for label in current if label not in set(decision.remove_labels)]
        for label in decision.add_labels:
            if label not in result:
                result.append(label)
        update = getattr(api, "update_issue", None)
        if decision.reopen:
            fields: dict[str, Any] = {"state": "open"}
            if result != current:
                fields["labels"] = result
            if callable(update):
                update(repo, number, **fields)
            else:
                api.patch(f"/repos/{repo}/issues/{number}", fields)
            mutated = True
        else:
            mutated = _apply_labels(
                api, repo, number, current, decision.add_labels, decision.remove_labels
            )
        if decision.comment:
            api.comment(repo, number, decision.comment)
        return Outcome(
            number, "resurrect", decision.reason, decision.code,
            mutated=mutated, commented=bool(decision.comment),
        )

    if decision.action == "delete":
        if decision.comment:
            api.comment(repo, number, decision.comment)
        if decision.close:
            update = getattr(api, "update_issue", None)
            if callable(update):
                update(repo, number, state="closed", state_reason=cfg.close_reason)
            else:
                api.patch(
                    f"/repos/{repo}/issues/{number}",
                    {"state": "closed", "state_reason": cfg.close_reason},
                )
            mutated = True
        return Outcome(
            number, "delete", decision.reason, decision.code,
            mutated=mutated, commented=bool(decision.comment),
        )

    return Outcome(number, "leave", "неизвестное действие — fail-closed", "unknown-action")


def _duplicate_map(open_issues: Sequence[Mapping[str, Any]]) -> dict[int, int]:
    """Точные дубликаты среди open: number -> номер старейшего issue.

    Консервативно: только точное совпадение ``normalize_title`` (непустой
    заголовок), группа должна содержать >= 2 open issue. Старейшее — по
    ``created_at`` (ISO), затем по номеру.
    """
    groups: dict[str, list[tuple[str, int]]] = {}
    for issue in open_issues:
        try:
            number = int(issue.get("number") or 0)
        except (TypeError, ValueError):
            continue
        if number <= 0:
            continue
        norm = normalize_title(issue.get("title"))
        if not norm:
            continue
        groups.setdefault(norm, []).append(
            (str(issue.get("created_at") or ""), number)
        )
    result: dict[int, int] = {}
    for items in groups.values():
        if len(items) < 2:
            continue
        items.sort(key=lambda pair: (pair[0], pair[1]))
        oldest = items[0][1]
        for _, number in items[1:]:
            result[number] = oldest
    return result


def process_issue(
    api: Any,
    repo: str,
    issue: Mapping[str, Any],
    cfg: IssueWatcherConfig,
    now: datetime,
    *,
    duplicate_of: int | None = None,
) -> Outcome:
    """Обработать одно issue: комментарии -> decide -> marker dedup -> apply."""
    try:
        number = int(issue.get("number"))  # type: ignore[arg-type]
        if isinstance(issue.get("number"), bool) or number <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return Outcome(0, "leave", "invalid issue number", "invalid", error="invalid issue number")
    decision: Decision | None = None
    try:
        comments = _read_comments(api, repo, number, cfg)
        state = _enrich(issue, comments, cfg, now)
        if duplicate_of is not None:
            state.is_duplicate_of = duplicate_of
        decision = decide(state, now, cfg)
        if decision.action == "leave" and not decision.comment:
            _log(
                f"issue-watcher: issue #{number} leave: {decision.reason}"
            )
            return Outcome(number, "leave", decision.reason, decision.code)
        # Idempotency: маркер этого же типа решения уже есть -> не мутируем.
        if decision.comment_kind:
            if _has_recent_marker(comments, cfg, decision.comment_kind):
                _log(
                    f"issue-watcher: issue #{number} leave: marker already present "
                    f"({decision.comment_kind})"
                )
                return Outcome(
                    number, "leave", "marker already present", "marker-dedup"
                )
        outcome = apply_decision(api, repo, issue, decision, cfg)
    except Exception as exc:  # noqa: BLE001 — ошибка одного issue не роняет цикл
        safe = _safe_error(exc, api)
        action = decision.action if decision is not None else "plan"
        _log(f"issue-watcher: issue #{number} {action} failed: {safe}")
        return Outcome(number, "leave", "api error", "error", error=safe)
    _log(
        f"issue-watcher: issue #{number} action={outcome.action} "
        f"code={outcome.code} mutated={outcome.mutated} commented={outcome.commented}"
    )
    return outcome


def _has_recent_marker(
    comments: Sequence[Any], cfg: IssueWatcherConfig, kind: str
) -> bool:
    """Есть ли уже комментарий с маркером этого kind (идемпотентность).

    Формат маркера в теле: ``<marker_prefix> <kind>`` (kind — один из
    resurrect-open / resurrect-closed / escalate / delete-duplicate /
    delete-stale), поэтому сравнение точное по токену после префикса.
    """
    token = f"{cfg.marker_prefix} {kind}"
    for item in comments:
        body = _comment_body(item)
        if cfg.marker_prefix and token in body:
            return True
    return False


def run_cycle(
    api: Any,
    repo: str,
    cfg: IssueWatcherConfig,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> CycleReport:
    """Один прогон watcher'а: open (+recently closed) -> решения -> мутации."""
    report = CycleReport(dry_run=dry_run)
    if cfg.error:
        report.config_error = cfg.error
        return report
    if not cfg.enabled:
        report.disabled = True
        return report
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    try:
        open_issues = _list_issues_paged(
            api, repo, state="open", cfg=cfg, max_issues=cfg.max_issues_per_run
        )
    except Exception as exc:  # noqa: BLE001
        report.fatal_error = _safe_error(exc, api)
        _log(f"issue-watcher: open issues не прочитаны: {report.fatal_error}")
        return report

    closed_cutoff = current - timedelta(days=cfg.closed_window_days)
    closed_issues: list[dict[str, Any]] = []
    try:
        raw_closed = _list_issues_paged(
            api,
            repo,
            state="closed",
            cfg=cfg,
            max_issues=cfg.max_issues_per_run,
            sort="updated",
            direction="desc",
        )
        for item in raw_closed:
            closed_at = _parse_ts(item.get("closed_at"))
            if closed_at is not None and closed_at >= closed_cutoff:
                closed_issues.append(item)
    except Exception as exc:  # noqa: BLE001 — closed-часть best-effort
        _log(f"issue-watcher: closed issues не прочитаны: {_safe_error(exc, api)}")

    duplicates = _duplicate_map(open_issues)
    seen: set[int] = set()
    outcomes: list[Outcome] = []
    for issue in open_issues + closed_issues:
        try:
            number = int(issue.get("number") or 0)
        except (TypeError, ValueError):
            continue
        if number <= 0 or number in seen:
            continue
        seen.add(number)
        dup_of = (
            duplicates.get(number)
            if str(issue.get("state") or "open").strip().lower() == "open"
            else None
        )
        if dry_run:
            outcome = _plan_issue(api, repo, issue, cfg, current, duplicate_of=dup_of)
        else:
            outcome = process_issue(
                api, repo, issue, cfg, current, duplicate_of=dup_of
            )
        outcomes.append(outcome)
    report.outcomes = outcomes
    report.scanned = len(outcomes)
    counts = report.counts()
    _log(
        f"issue-watcher: scanned={report.scanned} dry_run={dry_run} "
        f"resurrected={counts['resurrected']} deleted={counts['deleted']} "
        f"left={counts['left']} errors={counts['errors']}"
    )
    return report


def _plan_issue(
    api: Any,
    repo: str,
    issue: Mapping[str, Any],
    cfg: IssueWatcherConfig,
    now: datetime,
    *,
    duplicate_of: int | None = None,
) -> Outcome:
    """Dry-run: посчитать решение и распечатать план, ноль мутаций."""
    try:
        number = int(issue.get("number"))
    except (TypeError, ValueError):
        return Outcome(0, "leave", "invalid issue number", "invalid", error="invalid issue number")
    try:
        comments = _read_comments(api, repo, number, cfg)
        state = _enrich(issue, comments, cfg, now)
        if duplicate_of is not None:
            state.is_duplicate_of = duplicate_of
        decision = decide(state, now, cfg)
        if decision.action == "leave" and not decision.comment:
            return Outcome(number, "leave", decision.reason, decision.code)
        if decision.comment_kind and _has_recent_marker(comments, cfg, decision.comment_kind):
            return Outcome(number, "leave", "marker already present", "marker-dedup")
        _log(
            f"issue-watcher: DRY-RUN issue #{number} plan={decision.action} "
            f"code={decision.code} reason={decision.reason!r} "
            f"add={list(decision.add_labels)} remove={list(decision.remove_labels)} "
            f"reopen={decision.reopen} close={decision.close} "
            f"comment={decision.comment_kind or '-'}"
        )
        return Outcome(
            number,
            decision.action,
            decision.reason,
            decision.code,
            mutated=False,
            commented=False,
        )
    except Exception as exc:  # noqa: BLE001
        safe = _safe_error(exc, api)
        _log(f"issue-watcher: DRY-RUN issue #{number} error: {safe}")
        return Outcome(number, "leave", "api error", "error", error=safe)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="напечатать план без единой мутации GitHub",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        cfg = load_config()
        if cfg.error:
            _warn(f"issue-watcher: disabled (fail-closed): {_mask_text(cfg.error, 240)}")
            return 1
        if not cfg.enabled:
            _log("issue-watcher: disabled (issue_watcher.enabled=false)")
            return 0
        repo = env("GITHUB_REPOSITORY", required=True)
        api = GitHub()
        report = run_cycle(api, repo, cfg, dry_run=args.dry_run)
    except HarnessError as exc:
        _warn(f"issue-watcher: failed ({_mask_text(str(exc))})")
        return 1
    counts = report.counts()
    _log(
        f"issue-watcher: summary resurrected={counts['resurrected']} "
        f"deleted={counts['deleted']} left={counts['left']} errors={counts['errors']}"
    )
    return report.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
