#!/usr/bin/env python3
"""Triage-переходы unconfirmed-issue: confirm/drop/keep/escalate (U4-U5).

Модуль **чистый**: без сети, без GitHub-мутаций и без чтения состояния из
API. Он решает, что делать с issue в состоянии ``unconfirmed``, и готовит
детерминированный переход: лейблы, закрытие и аудит-комментарий.
:func:`plan_transition` (U5) собирает исполнимый план, идемпотентный и
fail-closed; реальное применение (add/remove labels, close, comment) по
прежнему делает wiring, а не этот модуль.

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
      "pr_merge_state": "merged",      # необязательно (см. ниже)
    }

Необязательное поле ``pr_merge_state`` заполняет детерминированная
самопроверка (``unconfirmed_wiring.self_check``) для НЕ-open PR и
противоречивых payload'ов:

* ``merged`` -- PR смержен (``state=closed``, ``merged=true``/``merged_at``):
  проблема снята, drop не делает redispatch (возвращать в merge-гейт нечего);
* ``closed_unmerged`` -- PR закрыт без merge (``merged=false``): нельзя
  утверждать, что PR здоров -> keep;
* ``closed_unknown`` -- PR не open, merge-статус неясен -> keep;
* ``inconsistent`` -- ``state=open`` при признаке merge -> keep.

Для открытых PR поле отсутствует (решение по head/mergeable/statuses).
Неизвестные значения ``pr_merge_state`` игнорируются (fail-closed: drop
делает redispatch как раньше, а review-панель не может подтвердить/сбросить
issue по нераспознанному состоянию).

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
escalate; нет merge-доступа -> escalate; дальше ``pr_merge_state``:
``merged`` -> drop, ``closed_unmerged``/``closed_unknown``/``inconsistent``
-> keep; иначе reproduced: True -> confirm, False -> drop, не bool -> keep.
Без доступа к merge-системе мутаций нет даже при ``reproduced is False``.
Критично: не-open PR (closed/merged) никогда не даёт ``reproduced=True`` —
только merged -> False (drop), closed без merge/неясный -> None (keep);
confirm возможен только для открытого PR с подтверждённым сбоем.

U5 (``plan_transition``) добавляет строгие guard'ы поверх решения U4:
неожиданное состояние (нет точного маркера ``unconfirmed``, уже
``confirmed``/``harness:unconfirmed-dropped``, closed, мусорные labels) ->
noop без мутаций; класс ``content`` -> noop (unconfirmed issue для него по
контракту не существует), ``owner`` -> escalate без лейблов. План
идемпотентен: после применения confirm/drop повторный вызов даёт noop.
Физического удаления issue нет -- GitHub API не умеет delete issue.

Reconcile уже подтверждённых issue (``plan_confirmed_drop``): если issue
получило ``confirmed`` (по ошибке/до фикса) и его PR детерминированно
смержен (``pr_merge_state == "merged"``), отдельный идемпотентный переход
закрывает issue как ``not planned``, ставит ``harness:unconfirmed-dropped``,
снимает ``confirmed`` и обычные labels (``harness:task``), без redispatch.
Любое иное состояние (не merged, есть ``unconfirmed``/dropped, closed,
content/owner) -> noop без мутаций.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from scripts.common import redact, redact_secret_values, redact_secrets

__all__ = [
    "CONFIRMED_LABEL",
    "DROP_CLOSE_REASON",
    "DROPPED_LABEL",
    "EVIDENCE_LIMIT",
    "NORMAL_LABELS",
    "OWNER_CLASS",
    "PR_MERGE_CLOSED_UNKNOWN",
    "PR_MERGE_CLOSED_UNMERGED",
    "PR_MERGE_INCONSISTENT",
    "PR_MERGE_MERGED",
    "PR_MERGE_STATES",
    "TRIAGE_ACTIONS",
    "TransitionPlan",
    "UNCONFIRMED_LABEL",
    "build_triage_comment",
    "decide_triage",
    "label_transition",
    "plan_confirmed_drop",
    "plan_transition",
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

# Значения необязательного verification["pr_merge_state"] (см. docstring):
# заполняет unconfirmed_wiring.self_check для не-open PR и противоречивых
# payload'ов; неизвестные значения сводятся к поведению по умолчанию.
PR_MERGE_MERGED = "merged"
PR_MERGE_CLOSED_UNMERGED = "closed_unmerged"
PR_MERGE_CLOSED_UNKNOWN = "closed_unknown"
PR_MERGE_INCONSISTENT = "inconsistent"
PR_MERGE_STATES = (
    PR_MERGE_MERGED,
    PR_MERGE_CLOSED_UNMERGED,
    PR_MERGE_CLOSED_UNKNOWN,
    PR_MERGE_INCONSISTENT,
)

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
    # Детерминированное состояние PR (заполняет self_check) сильнее
    # reproduced: смерженный PR -- проблема снята (drop), закрытый без
    # merge/неясный/противоречивый -- keep (confirm невозможен).
    merge_state = str(verify.get("pr_merge_state") or "").strip().lower()
    if merge_state == PR_MERGE_MERGED:
        return "drop"
    if merge_state in (
        PR_MERGE_CLOSED_UNMERGED,
        PR_MERGE_CLOSED_UNKNOWN,
        PR_MERGE_INCONSISTENT,
    ):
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


# ---------------------------------------------------------- transition plan (U5)
@dataclass(frozen=True)
class TransitionPlan:
    """Исполнимый переход unconfirmed-issue: лейблы, закрытие, аудит.

    ``mutates`` показывает, есть ли побочные эффекты (лейблы/закрытие):
    комментарий -- только аудит и мутацией не считается. План идемпотентен:
    после применения confirm/drop повторный :func:`plan_transition` на новом
    состоянии возвращает noop без мутаций.

    ``redispatch`` -- нужен ли signal возврата PR в merge-гейт (только
    drop). Для уже смерженного PR (``verification["pr_merge_state"] ==
    "merged"``) ``False``: возвращать в merge-гейт нечего. Для
    noop/keep/escalate/confirm всегда ``False``.
    """

    action: str
    add_labels: tuple[str, ...] = ()
    remove_labels: tuple[str, ...] = ()
    close: bool = False
    close_reason: str = ""
    comment: str = ""
    reason: str = ""
    redispatch: bool = False

    @property
    def mutates(self) -> bool:
        return bool(self.add_labels or self.remove_labels or self.close)


def _masked_reason(verification: Any, limit: int = 500) -> str:
    """Свободная причина из verification: маскирована и обрезана."""
    if not isinstance(verification, Mapping):
        return ""
    return _mask(verification.get("reason"), verification.get("secrets"), limit)


def _plan_comment(action: str, reason: str, verification: Any) -> str:
    """Аудит-комментарий: для noop -- причина guard'а, иначе штатный текст + reason."""
    if action == "noop":
        return f"**Triage `unconfirmed`: no-op**\n\n{reason}. Ничего не меняю."
    comment = build_triage_comment(action, verification)
    if reason:
        comment += f"\n\nReason: {reason}"
    return comment


def _noop(reason: str, verification: Any = None) -> TransitionPlan:
    return TransitionPlan(
        "noop",
        comment=_plan_comment("noop", reason, verification),
        reason=reason,
    )


def plan_confirmed_drop(issue_state: Any, verification: Any) -> TransitionPlan:
    """Reconcile уже подтверждённого issue, чей PR смержен (fail-closed).

    Типовой случай: issue получило ``confirmed`` по ошибочному confirm (PR
    уже был смержен), после чего штатный прогон упал и issue зависло open с
    ``confirmed`` + ``harness:failed``. Штатный triage его не видит (лейбла
    ``unconfirmed`` уже нет), поэтому нужен отдельный идемпотентный переход:
    только ``confirmed``-issue на open issue без ``unconfirmed`` и только при
    детерминированном факте ``pr_merge_state == "merged"``. Любое иное
    состояние (closed_unmerged/closed_unknown/inconsistent/открытый PR,
    мусорные labels, closed issue, уже dropped) -> noop без мутаций.
    """
    labels = _labels(issue_state)
    if labels is None:
        return _noop("состояние issue не разобрать (fail-closed)", verification)
    if CONFIRMED_LABEL not in labels:
        return _noop("нет лейбла `confirmed` -- reconcile не требуется", verification)
    if UNCONFIRMED_LABEL in labels:
        return _noop(
            "issue ещё в `unconfirmed` -- решение за triage ревьюера", verification
        )
    if DROPPED_LABEL in labels:
        return _noop(
            "issue уже `harness:unconfirmed-dropped` -- повторный переход запрещён",
            verification,
        )
    if _closed(issue_state):
        return _noop("issue уже закрыт -- переход не нужен", verification)
    if _error_class(issue_state) in ("content", OWNER_CLASS):
        return _noop(
            "класс `content`/`owner`: reconcile confirmed не применяется",
            verification,
        )
    verify = verification if isinstance(verification, Mapping) else {}
    merge_state = str(verify.get("pr_merge_state") or "").strip().lower()
    if merge_state != PR_MERGE_MERGED:
        # Только детерминированный факт merged: closed без merge/неясный
        # статус/открытый PR не дают права закрывать confirmed-issue.
        return _noop("PR не подтверждён как merged -- confirmed не трогаю", verification)
    reason = "confirmed-issue: PR смержен, проблема снята merge'ом (reconcile)"
    masked = _masked_reason(verification)
    if masked:
        reason = f"{reason} ({masked})"
    present = set(labels)
    add = [DROPPED_LABEL] if DROPPED_LABEL not in present else []
    remove_candidates = (CONFIRMED_LABEL, *NORMAL_LABELS)
    remove = [label for label in dict.fromkeys(remove_candidates) if label in present]
    return TransitionPlan(
        "drop",
        tuple(add),
        tuple(remove),
        close=True,
        close_reason=DROP_CLOSE_REASON,
        comment=_plan_comment("drop", reason, verification),
        reason=reason,
        redispatch=False,
    )


def plan_transition(issue_state: Any, verification: Any) -> TransitionPlan:
    """Полный переход unconfirmed-issue: confirm/drop/keep/escalate/noop.

    Fail-closed: мусорное состояние, отсутствие точного маркера
    ``unconfirmed``, уже ``confirmed``/``harness:unconfirmed-dropped`` или
    закрытый issue дают noop без мутаций -- чужой issue без маркера не
    трогается. Класс ``content`` не переводится (для него unconfirmed issue
    по контракту не существует), ``owner`` эскалируется без изменения
    лейблов. Confirm снимает ``unconfirmed`` и ставит ``confirmed`` +
    обычные labels; drop закрывает как ``not planned`` с маркером
    ``harness:unconfirmed-dropped``. Физического удаления issue нет:
    GitHub API не умеет delete issue.
    """
    labels = _labels(issue_state)
    if labels is None:
        return _noop("состояние issue не разобрать (fail-closed)", verification)
    if UNCONFIRMED_LABEL not in labels:
        return _noop("нет точного маркера `unconfirmed` -- issue не трогаю", verification)
    if _closed(issue_state):
        return _noop("issue уже закрыт -- переход не нужен", verification)
    if CONFIRMED_LABEL in labels:
        return _noop("issue уже `confirmed` -- повторный переход запрещён", verification)
    if DROPPED_LABEL in labels:
        return _noop(
            "issue уже `harness:unconfirmed-dropped` -- повторный переход запрещён",
            verification,
        )
    error_class = _error_class(issue_state)
    if error_class == "content":
        return _noop(
            "класс `content`: unconfirmed issue не создаётся (no-issue путь T127)",
            verification,
        )

    action = decide_triage(issue_state, verification)
    if action == "confirm":
        reason = "merge-доступ есть, проблема воспроизведена"
    elif action == "drop":
        reason = "merge-доступ есть, проблема не воспроизводится"
    elif action == "escalate":
        reason = (
            "класс ошибки `owner`: нужен владелец"
            if error_class == OWNER_CLASS
            else "нет merge-доступа: эскалация без мутаций"
        )
    elif action == "keep":
        reason = "проверка неполная: `reproduced`/`has_merge_access` не булевы"
    else:  # decide_triage не должен давать noop после guard'ов, но не доверяем
        return _noop("неожиданное состояние -- fail-closed", verification)
    masked = _masked_reason(verification)
    if masked:
        reason = f"{reason} ({masked})"

    verify = verification if isinstance(verification, Mapping) else {}
    merge_state = str(verify.get("pr_merge_state") or "").strip().lower()
    pr_merged = merge_state == PR_MERGE_MERGED
    add, remove = label_transition(labels, action)
    close = action == "drop"
    return TransitionPlan(
        action,
        tuple(add),
        tuple(remove),
        close=close,
        close_reason=DROP_CLOSE_REASON if close else "",
        comment=_plan_comment(action, reason, verification),
        reason=reason,
        redispatch=close and not pr_merged,
    )
