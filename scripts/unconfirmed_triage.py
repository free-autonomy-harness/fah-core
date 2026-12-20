#!/usr/bin/env python3
"""Triage-переходы unconfirmed-issue: confirm/drop/keep/escalate (U4).

Модуль **чистый**: без сети, без GitHub-мутаций и без чтения состояния из
API. Он только решает, что делать с issue в состоянии ``unconfirmed``, и
готовит детерминированный переход (лейблы + маскированный комментарий).
Реальное применение (add/remove labels, close, comment) -- wiring срезов
U5+, не здесь.

Контракт ``issue_state`` (mapping; лишние поля игнорируются)::

    {
      "labels": ["unconfirmed", "target:core"] | [{"name": "unconfirmed"}],
      "state": "open" | "closed",      # необязательно, по умолчанию open
      "error_class": "infra",         # необязательно, класс из U1
    }

Контракт ``verification`` (mapping)::

    {
      "reproduced": True | False,      # строго bool
      "evidence": "лог/чек/шаги",      # свободный текст, маскируется
      "has_merge_access": True | False, # строго bool
    }

Действия:

* ``confirm`` -- снять ``unconfirmed``, поставить ``confirmed`` и обычные
  labels (``harness:task``): только при ``has_merge_access is True`` и
  ``reproduced is True``;
* ``drop`` -- закрыть как ``not planned`` и поставить
  ``harness:unconfirmed-dropped``: проблема не воспроизвелась;
* ``keep`` -- оставить ``unconfirmed`` без мутаций: проверка неполная
  (``reproduced``/``has_merge_access`` не булевы);
* ``escalate`` -- не трогать лейблы, пинг владельца/мерджера: нет
  merge-доступа (``has_merge_access is False``) или класс ошибки ``owner``;
* ``noop`` -- issue не в ``unconfirmed``, уже закрыт или состояние не
  разобрать.

Приоритет правил фиксирован: closed/не-unconfirmed -> noop; ``owner`` ->
escalate; нет merge-доступа -> escalate; дальше reproduced: True ->
confirm, False -> drop, не bool -> keep. Без доступа к merge-системе
мутаций нет даже при ``reproduced is False``.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from scripts.common import redact, redact_secret_values, redact_secrets

__all__ = [
    "CONFIRMED_LABEL",
    "DROP_CLOSE_REASON",
    "DROPPED_LABEL",
    "EVIDENCE_LIMIT",
    "NORMAL_LABELS",
    "OWNER_CLASS",
    "TRIAGE_ACTIONS",
    "UNCONFIRMED_LABEL",
    "build_triage_comment",
    "decide_triage",
    "label_transition",
]

# Лейблы жизненного цикла unconfirmed-issue (те же значения, что в U1).
UNCONFIRMED_LABEL = "unconfirmed"
CONFIRMED_LABEL = "confirmed"
DROPPED_LABEL = "harness:unconfirmed-dropped"
# "Обычные labels" подтверждённого issue: очередь штатного implement-цикла.
NORMAL_LABELS = ("harness:task",)
# Причина закрытия для drop: значение GitHub REST state_reason
# (в UI GitHub оно отображается как "Not planned").
DROP_CLOSE_REASON = "not_planned"

TRIAGE_ACTIONS = ("confirm", "drop", "keep", "escalate", "noop")
OWNER_CLASS = "owner"

# Бюджет evidence в комментарии: длинный лог не раздувает issue.
EVIDENCE_LIMIT = 2000

_ACTION_TITLES = {
    "confirm": "unconfirmed → confirmed",
    "drop": "unconfirmed → dropped",
    "keep": "unconfirmed остаётся",
    "escalate": "unconfirmed: эскалация",
    "noop": "no-op",
}

_ACTION_BODIES = {
    "confirm": (
        "Проблема воспроизведена, merge-доступ есть: снимаю `unconfirmed`, "
        "ставлю `confirmed` и обычные labels (`harness:task`) — issue идёт "
        "штатным циклом."
    ),
    "drop": (
        "Проблема не воспроизводится: закрываю как `not planned` и ставлю "
        "`harness:unconfirmed-dropped`."
    ),
    "keep": (
        "Проверка не дала однозначного результата: `unconfirmed` оставляю, "
        "лейблы не меняю. Нужны данные о воспроизведении или merge-доступе."
    ),
    "escalate": (
        "Нет merge-доступа или класс ошибки `owner`: лейблы не трогаю, "
        "нужен пинг владельца/мерджера."
    ),
    "noop": "Issue не в состоянии `unconfirmed` (или уже закрыт): ничего не меняю.",
}


def _action(value: Any) -> str:
    """Каноническое действие; мусор не бросает исключение."""
    text = str(value or "").strip().lower()
    return text if text in TRIAGE_ACTIONS else ""


def _normalize_labels(raw: Any) -> list[str] | None:
    """Лейблы в стабильный список без дублей; None -- вход не разобрать.

    Принимаются строки и GitHub-формы ``{"name": ...}``. Строка/число вместо
    списка, нестроковый элемент или отсутствие ``name`` -> None: вызывающий
    код в этом случае не делает мутаций.
    """
    if raw is None:
        return []
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Iterable):
        return None
    items: Iterable[Any] = raw
    if isinstance(raw, (set, frozenset)):
        items = sorted(raw, key=str)
    out: list[str] = []
    for item in items:
        name = item.get("name") if isinstance(item, Mapping) else item
        if not isinstance(name, str):
            return None
        name = name.strip()
        if name and name not in out:
            out.append(name)
    return out


def _labels(issue_state: Any) -> list[str] | None:
    if not isinstance(issue_state, Mapping):
        return None
    return _normalize_labels(issue_state.get("labels"))


def _closed(issue_state: Mapping[str, Any]) -> bool:
    state = issue_state.get("state")
    return isinstance(state, str) and state.strip().lower() == "closed"


def _error_class(issue_state: Mapping[str, Any]) -> str:
    raw = issue_state.get("error_class") or issue_state.get("class")
    return str(raw or "").strip().lower()


def _as_bool(value: Any) -> bool | None:
    """Строго bool: строки/числа -- неизвестно (None), а не догадка."""
    return value if isinstance(value, bool) else None


def decide_triage(issue_state: Any, verification: Any) -> str:
    """Решение по unconfirmed-issue: confirm/drop/keep/escalate/noop.

    Чистая функция: не мутирует входы и ничего не пишет. Порядок правил
    описан в docstring модуля; мусорные входы дают безопасный noop/keep без
    исключений.
    """
    labels = _labels(issue_state)
    if labels is None or UNCONFIRMED_LABEL not in labels:
        return "noop"
    if _closed(issue_state):
        return "noop"
    if _error_class(issue_state) == OWNER_CLASS:
        return "escalate"
    verify = verification if isinstance(verification, Mapping) else {}
    access = _as_bool(verify.get("has_merge_access"))
    if access is False:
        return "escalate"
    if access is not True:
        return "keep"
    reproduced = _as_bool(verify.get("reproduced"))
    if reproduced is True:
        return "confirm"
    if reproduced is False:
        return "drop"
    return "keep"


def label_transition(current_labels: Any, action: Any) -> tuple[list[str], list[str]]:
    """Детерминированный переход лейблов ``(add, remove)`` для действия.

    * confirm: add ``confirmed`` + обычные labels, remove ``unconfirmed``;
    * drop: add ``harness:unconfirmed-dropped``, remove ``unconfirmed`` и
      ``confirmed``;
    * keep/escalate/noop/мусор: ``([], [])`` -- без мутаций.

    ``confirmed`` и ``unconfirmed`` взаимоисключающие: после confirm в
    remove есть только ``unconfirmed``, после drop удаляются оба. Дубли во
    входе схлопываются, порядок результата фиксирован и не зависит от входа.
    """
    current = _normalize_labels(current_labels)
    if current is None:
        return [], []
    act = _action(action)
    if act == "confirm":
        add = [CONFIRMED_LABEL, *NORMAL_LABELS]
        remove = [UNCONFIRMED_LABEL]
    elif act == "drop":
        add = [DROPPED_LABEL]
        remove = [UNCONFIRMED_LABEL, CONFIRMED_LABEL]
    else:
        return [], []
    present = set(current)
    add = [label for label in dict.fromkeys(add) if label not in present]
    remove = [label for label in dict.fromkeys(remove) if label in present]
    return add, remove


def _mask(value: Any, secrets: Any = (), limit: int = EVIDENCE_LIMIT) -> str:
    """Недоверенный текст: маскировать секреты и обрезать без исключений.

    Маскирование best-effort, а не гарантия: покрываются значения env с
    секретными именами, известные паттерны токенов и явные значения из
    ``secrets`` (список или одна строка). Неизвестный секрет без паттерна
    здесь не распознать -- поэтому evidence и не должен содержать секретов.
    """
    if value is None:
        return ""
    text = str(value).replace("\x00", "")
    text = redact_secrets(text)
    text = redact_secret_values(text)
    extra: list[str] = []
    if isinstance(secrets, str):
        extra = [secrets] if secrets else []
    elif isinstance(secrets, Iterable) and not isinstance(secrets, bytes):
        extra = [str(item) for item in secrets if item]
    if extra:
        text = redact(text, extra)
    text = text.strip()
    limit = max(1, int(limit))
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def _quote(text: str) -> str:
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


def build_triage_comment(action: Any, verification: Any) -> str:
    """Маскированный детерминированный комментарий для действия.

    Evidence из verification проходит redaction (env-секреты, паттерны
    токенов, явные ``verification["secrets"]``) и обрезается до
    :data:`EVIDENCE_LIMIT`. Одинаковые входы всегда дают один и тот же текст;
    неизвестное действие сводится к безопасному no-op.
    """
    verify = verification if isinstance(verification, Mapping) else {}
    act = _action(action)
    if act:
        title = _ACTION_TITLES[act]
        body = _ACTION_BODIES[act]
    else:
        title = _ACTION_TITLES["noop"]
        shown = _mask(action, limit=80)
        body = f"Неизвестное действие `{shown or '?'}`: ничего не меняю."
    if act == "keep":
        details: list[str] = []
        if _as_bool(verify.get("has_merge_access")) is None:
            details.append("`has_merge_access` не передан булевым")
        if _as_bool(verify.get("reproduced")) is None:
            details.append("`reproduced` не передан булевым")
        if details:
            body = f"{body} Причина: {', '.join(details)}."
    lines = [f"**Triage `unconfirmed`: {title}**", "", body]
    if act and act != "noop":
        evidence = _mask(verify.get("evidence"), verify.get("secrets"))
        if evidence:
            lines.extend(["", "Evidence:", _quote(evidence)])
    return "\n".join(lines)
