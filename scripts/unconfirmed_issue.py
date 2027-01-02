#!/usr/bin/env python3
"""Unconfirmed-issue для merge/infra-сбоев: классификация и подготовка (U1).

Модуль **чистый**: он не делает HTTP-запросов и не пишет в GitHub. Snap
подключается снаружи callable'ом — каноном ``scripts.decision_model.decide``
(см. :func:`canonical_snap_decide`); при отсутствии или ошибке Snap работает
детерминированный fallback по явным маркерам. Создание issue, лейблы и
triage-переходы ``confirmed``/``dropped`` — это wiring срезов U2-U5, не здесь.

Контракт сигнала merge-сбоя (mapping, все поля необязательные кроме класса)::

    {
      "pr": "owner/repo#123" | 123 | {"repo": "owner/repo", "number": 123},
      "head_sha": "<exact head sha>",
      "error_class": "retryable" | "infra" | "content" | "owner",
      "check_title": "...",        # заголовок check-run
      "check_summary": "...",      # summary/лог check-run (маскируется)
      "run_id": "123456",
      "details_url": "https://github.com/.../actions/runs/123456",
      "native_ci": "pass",         # что уже проверено (необязательно)
      "meta_review": "approve",    # что уже проверено (необязательно)
      "secrets": ["..."],         # значения, которые нужно вымаскировать
    }

Публичный контракт модуля:

* :func:`classify_merge_failure` — класс сбоя с явной меткой источника;
* :func:`build_marker` / :func:`build_issue_title` / :func:`build_issue_body` —
  стабильный маркер дедупа и маскированное тело issue;
* :func:`plan_unconfirmed_action` — create/noop/escalate/retry по сигналам.

Дедуп: один issue на (PR, exact head, класс ошибки). Маркер::

    <!-- unconfirmed:owner/repo#123:<head>:infra -->
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    redact,
    redact_secret_values,
    redact_secrets,
    truncate,
)

# Классы merge-сбоя. Порядок фиксирован: он же порядок choice-опций Snap.
ERROR_CLASSES = ("retryable", "infra", "content", "owner")
DEFAULT_CAP = 3

# Лейблы/маркеры жизненного цикла unconfirmed-issue (используются wiring'ом U2-U5).
UNCONFIRMED_LABEL = "unconfirmed"
CONFIRMED_LABEL = "confirmed"
DROPPED_LABEL = "harness:unconfirmed-dropped"
# Ярлык самого PR, пока unconfirmed issue не разобран (план 1.2): ставится
# при создании issue, снимается при drop. Имя переопределяется конфигом
# (fah.config.yml: unconfirmed.labels.pr_unconfirmed) и env.
PR_UNCONFIRMED_LABEL = "harness:unconfirmed"
ENV_PR_UNCONFIRMED_LABEL = "HARNESS_UNCONFIRMED_PR_LABEL"

def resolve_pr_unconfirmed_label(
    config: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Имя ярлыка PR для unconfirmed-issue: env -> конфиг -> константа.

    Приоритет: непустой env ``HARNESS_UNCONFIRMED_PR_LABEL`` -> секция
    ``unconfirmed.labels.pr_unconfirmed`` из fah.config.yml -> дефолт
    :data:`PR_UNCONFIRMED_LABEL`. Чистая функция без сети; мусорные значения
    (не строки/пустые) игнорируются и дают следующий уровень.
    """
    env_map = os.environ if environ is None else environ
    env_value = str(env_map.get(ENV_PR_UNCONFIRMED_LABEL) or "").strip()
    if env_value:
        return env_value
    cfg = config if isinstance(config, Mapping) else {}
    section = cfg.get("unconfirmed")
    labels = section.get("labels") if isinstance(section, Mapping) else None
    if isinstance(labels, Mapping):
        configured = labels.get("pr_unconfirmed")
        if isinstance(configured, str) and configured.strip():
            return configured.strip()
    return PR_UNCONFIRMED_LABEL


MARKER_OPEN = "<!-- unconfirmed:"
MARKER_CLOSE = " -->"
# Внутри маркера нет пробелов: один токен `ref:head:class`.
MARKER_RE = re.compile(r"<!--\s*unconfirmed:([^\s<>]+)\s*-->")

SNAP_QUESTION = "merge_failure_class"

CHECK_TITLE_LIMIT = 200
CHECK_SUMMARY_LIMIT = 3000
BODY_LIMIT = 12000


# --------------------------------------------------------------------- result
class Classification(str):
    """Класс merge-сбоя (строка) + метка источника решения.

    Это ``str``-подкласс: ``classify_merge_failure(...) == "infra"`` работает
    и для wiring'а, который ждёт обычную строку. ``source`` явно показывает
    деградацию (``"snap"`` или ``"fallback"``), ``detail`` — почему.
    """

    source: str
    detail: str

    def __new__(
        cls, error_class: str, source: str = "fallback", detail: str = ""
    ) -> "Classification":
        obj = super().__new__(cls, str(error_class))
        obj.source = str(source)
        obj.detail = str(detail)
        return obj

    def as_dict(self) -> dict[str, str]:
        return {"error_class": str(self), "source": self.source, "detail": self.detail}


@dataclass(frozen=True)
class PlannedAction:
    """Одно решение по сигналу: create/noop/escalate/retry без побочных эффектов."""

    action: str
    error_class: str
    marker: str = ""
    pr: str = ""
    reason: str = ""


# -------------------------------------------------------------------- masking
def _clip(text: str, limit: int) -> str:
    """Жёсткий лимит без исключений: длинный хвост заменяется многоточием."""
    limit = max(1, int(limit))
    text = str(text)
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _neutralize(text: str) -> str:
    """Не дать чужому HTML-комментарию спрятать текст или сымитировать маркер дедупа.

    Применяется ко ВСЕМ свободным текстовым полям (summary, title, run id,
    details URL, «что проверено»): маркер ищется по всему телу issue, поэтому
    недостаточно нейтрализовать один summary.
    """
    return str(text).replace("<!--", "&lt;!--").replace("-->", "--&gt;")


def _mask_text(
    value: Any,
    extra_secrets: Iterable[str] = (),
    limit: int = CHECK_SUMMARY_LIMIT,
) -> str:
    """Текст из недоверенного источника: маскировать секреты, нейтрализовать HTML и обрезать.

    Используются существующие хелперы core: ``redact_secrets`` (значения
    env-переменных с секретными именами), ``redact_secret_values``
    (паттерны токенов) и ``redact`` для явных значений из сигнала.
    """
    if value is None:
        return ""
    text = str(value).replace("\x00", "")
    text = redact_secrets(text)
    text = redact_secret_values(text)
    secrets = [str(item) for item in extra_secrets if item]
    if secrets:
        text = redact(text, secrets)
    return _clip(_neutralize(text.strip()), limit)


def _quote(text: str) -> str:
    if not text:
        return ""
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


# --------------------------------------------------------------------- marker
def _pr_ref(pr: Any) -> str:
    """Стабильная ссылка PR: ``owner/repo#123`` (число без repo -> ``#123``)."""
    if isinstance(pr, Mapping):
        repo = str(pr.get("repo") or pr.get("repository") or "").strip()
        number = pr.get("number", pr.get("pr"))
        if repo and number is not None:
            return _clean_ref(f"{repo}#{number}")
        pr = repo or number or ""
    text = str(pr or "").strip()
    match = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", text)
    if match:
        text = f"{match.group(1)}#{match.group(2)}"
    else:
        match = re.fullmatch(r"([^/\s]+/[^/\s]+)[\s/]+(\d+)", text)
        if match:
            text = f"{match.group(1)}#{match.group(2)}"
        elif text.isdigit():
            text = f"#{text}"
    return _clean_ref(text)


def _clean_ref(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._/#-]+", "_", str(text or "")).strip("_")
    return _clip(cleaned or "unknown", 120)


def _head_ref(head_sha: Any) -> str:
    """Hex-нормализация head: мусор не ломает маркер и не вставляет ``-->``."""
    text = re.sub(r"[^0-9a-z]+", "", str(head_sha or "").strip().lower())
    return _clip(text or "unknown", 40)


def _class_ref(error_class: Any) -> str:
    text = str(error_class or "").strip().lower()
    return text if text in ERROR_CLASSES else "unknown"


def build_marker(pr: Any, head_sha: Any, error_class: Any) -> str:
    """Стабильный маркер дедупа ``<!-- unconfirmed:owner/repo#pr:head:class -->``."""
    return (
        f"{MARKER_OPEN}{_pr_ref(pr)}:{_head_ref(head_sha)}:"
        f"{_class_ref(error_class)}{MARKER_CLOSE}"
    )


def _canonical_marker(marker: Any, signal: Mapping[str, Any] | None = None) -> str:
    """Привести маркер к канону; мусор пересобрать из сигнала (не инжектить HTML)."""
    text = str(marker or "").strip()
    match = MARKER_RE.fullmatch(text)
    if match:
        return f"{MARKER_OPEN}{match.group(1)}{MARKER_CLOSE}"
    if signal:
        return _signal_marker(signal)
    return build_marker("", "", "")


# ----------------------------------------------------------------- snap layer
def snap_questions() -> list[dict[str, Any]]:
    """Канонический choice-вопрос Snap для классификации merge-сбоя."""
    return [
        {
            "name": SNAP_QUESTION,
            "type": "choice",
            "instructions": (
                "Классифицируй сбой merge-контура. retryable = временный сбой, "
                "повтор merger'а без правок; infra = инфраструктура/мердж-система "
                "(pause, dispatch error, unknown channel, workflow error, timeout); "
                "content = нужны правки PR/кода/ревью (native fail, cached reject, "
                "конфликт); owner = нужно действие владельца (permission, owner-only, "
                "секрет/токен)."
            ),
            "criteria": list(ERROR_CLASSES),
        }
    ]


def canonical_snap_decide() -> Callable[..., Any]:
    """Штатный Snap-callable для wiring'а — канон ``decision_model.decide``.

    Импорт ленивый: модуль сам не ходит в сеть; HTTP делает decision_model
    только когда wiring реально вызовет возвращённый callable.
    """
    from scripts.decision_model import decide

    return decide


def _class_choice(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    choice = value.strip().lower()
    return choice if choice in ERROR_CLASSES else None


def _snap_choice(answers: Any) -> str | None:
    """Достать класс из ответа Snap, не доверяя форме ответа."""
    answer = answers
    if isinstance(answer, Mapping) and SNAP_QUESTION in answer:
        answer = answer[SNAP_QUESTION]
    if isinstance(answer, Classification):
        # Даже у Classification значение валидируется: "banana" не должен
        # доезжать до маркера/лейбла как валидный класс с source="snap".
        return _class_choice(str(answer))
    if isinstance(answer, str):
        return _class_choice(answer)
    if isinstance(answer, Mapping):
        for key in ("choice", "error_class", "class", "label", "value"):
            choice = _class_choice(answer.get(key))
            if choice:
                return choice
        probabilities = answer.get("probabilities")
        if isinstance(probabilities, Mapping):
            numeric: list[tuple[float, str]] = []
            for option, probability in probabilities.items():
                try:
                    numeric.append((float(probability), str(option)))
                except (TypeError, ValueError):
                    continue
            if numeric:
                numeric.sort(reverse=True)
                return _class_choice(numeric[0][1])
    return None


def _snap_error(exc: BaseException) -> str:
    """Безопасное описание отказа Snap: тип + маскированное сообщение."""
    message = _mask_text(str(exc), limit=200)
    return "snap unavailable: " + type(exc).__name__ + (f": {message}" if message else "")


def _classify_with_snap(
    text: str, snap_decide: Callable[..., Any]
) -> tuple[Classification | None, str]:
    state = {"merger_failure": _mask_text(text)}
    try:
        answers = snap_decide(state, snap_questions())
    except Exception as exc:  # noqa: BLE001 - Snap advisory; fallback детерминирован
        return None, _snap_error(exc)
    choice = _snap_choice(answers)
    if choice is None:
        return None, "snap returned no usable choice"
    return Classification(choice, "snap", f"snap question {SNAP_QUESTION}"), ""


# --------------------------------------------------------------- fallback rules
# Порядок правил фиксирован и документирует приоритет:
# 1) pause объясняет и 403, и «dispatch failed» -> инфраструктура;
# 2) явные исходы гейта (native/cached reject/verdict) -> content, даже если в
#    тексте упавшего теста мелькнуло permission/timeout;
# 3) owner-only/права -> owner (это не лечится повтором);
# 4) unavailable после лимита/429 и явная временность -> retryable (после
#    owner: «temporary permission» остаётся owner);
# 5) остальная инфраструктура, включая голый 403;
# 6) нет явного маркера -> infra (безопасный дефолт, явно помеченный fallback).
_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("infra", "pause", re.compile(r"harness[_ -]?paused|\bpaus(?:e|ed|ing)\b", re.I)),
    ("content", "cached reject", re.compile(r"cached[\s_-]*reject", re.I)),
    (
        "content",
        "native fail",
        re.compile(
            r"\bnative\b.{0,120}\b(?:fail(?:ed|ure)?|red|reject(?:ed)?)\b"
            r"|\b(?:fail(?:ed|ure)?|red)\b.{0,120}\bnative\b",
            re.I,
        ),
    ),
    (
        "content",
        "verdict reject",
        re.compile(
            r"\bverdict\s*[:=]?\s*[`'\"]?reject|\bmeta[- ]review\b.{0,120}\breject",
            re.I,
        ),
    ),
    ("content", "merge conflict", re.compile(r"\bmerge conflict\b|\bconflict\b", re.I)),
    (
        "owner",
        "owner-only",
        re.compile(
            r"\bowner[ -]only\b|\brequires? (?:the )?owner\b"
            r"|\bowner (?:action|approval|merge) required\b",
            re.I,
        ),
    ),
    (
        "owner",
        "app permission",
        re.compile(
            r"resource not accessible by (?:integration|app)"
            r"|not accessible by integration|\bapp (?:is )?not installed\b",
            re.I,
        ),
    ),
    (
        "retryable",
        "unavailable after limit",
        re.compile(
            r"\bunavailable\b.{0,120}\b(?:after|limit|attempts?|retries?|exhaust\w*)\b"
            r"|\b(?:after|limit|attempts?|retries?|exhaust\w*)\b.{0,120}\bunavailable\b",
            re.I,
        ),
    ),
    (
        "retryable",
        "rate limit",
        re.compile(r"\brate[\s_-]?limit|\b429\b|\btoo many requests\b", re.I),
    ),
    (
        "owner",
        "permission denied",
        re.compile(
            r"\bpermission(?:s)? denied\b|\bnot permitted\b"
            r"|\binsufficient permission|\bpermission\b",
            re.I,
        ),
    ),
    (
        "owner",
        "bad credentials",
        re.compile(
            r"\bbad credentials\b|\b401\b|\bunauthorized\b"
            r"|\btoken (?:expired|invalid|missing)\b",
            re.I,
        ),
    ),
    (
        "owner",
        "owner/admin required",
        re.compile(
            r"\badmin(?:istrator)? (?:required|only)\b|\bmissing secret\b"
            r"|\bsecret\b.{0,60}\bnot (?:set|configured)\b",
            re.I,
        ),
    ),
    (
        "retryable",
        "transient",
        re.compile(r"\btransient\b|\btemporar(?:y|ily)\b|\btry again\b", re.I),
    ),
    (
        "infra",
        "dispatch error",
        re.compile(
            r"\bdispatch\b.{0,80}\b(?:error|fail(?:ed|ure)?)\b"
            r"|\b(?:error|fail(?:ed|ure)?)\b.{0,80}\bdispatch\b",
            re.I,
        ),
    ),
    (
        "infra",
        "unknown channel",
        re.compile(
            r"\bunknown channel\b|\bchannel\b.{0,60}\b(?:not found|missing|unknown)\b"
            r"|\bno such channel\b|\bnot (?:in|part of).{0,40}\bpolicy\b",
            re.I,
        ),
    ),
    (
        "infra",
        "workflow error",
        re.compile(
            r"\bworkflow\b.{0,80}\b(?:error|fail(?:ed|ure)?|cancel(?:led|ed)?)\b"
            r"|\b(?:error|fail(?:ed|ure)?)\b.{0,80}\bworkflow\b",
            re.I,
        ),
    ),
    (
        "infra",
        "timeout",
        re.compile(r"\btime(?:d)?[ -]?out\b|\btimeout\b|\bdeadline exceeded\b", re.I),
    ),
    (
        "infra",
        "http 5xx",
        re.compile(
            r"\b(?:http|status|api|error|code)\b.{0,24}\b5\d\d\b"
            r"|\b5\d\d\b.{0,24}\b(?:error|status|api|unavailable|server)\b",
            re.I,
        ),
    ),
    (
        "infra",
        "network",
        re.compile(
            r"\bnetwork\b|\bconnection (?:error|refused|reset)\b|\bdns\b"
            r"|\bsocket\b|\bunreachable\b",
            re.I,
        ),
    ),
    ("infra", "http 403", re.compile(r"\b403\b|\bforbidden\b", re.I)),
    ("infra", "unavailable", re.compile(r"\bunavailable\b", re.I)),
    ("infra", "generic error", re.compile(r"\berror\b|\bfail(?:ed|ure)?\b", re.I)),
)


def _classify_fallback(text: str) -> Classification:
    normalized = " ".join(str(text or "").split())
    if not normalized:
        return Classification("infra", "fallback", "empty reason: infra (safe default)")
    for error_class, label, pattern in _RULES:
        if pattern.search(normalized):
            return Classification(error_class, "fallback", f"matched {label!r}")
    return Classification(
        "infra", "fallback", "no explicit marker: infra (safe default)"
    )


def classify_merge_failure(
    reason_text: Any, snap_decide: Callable[..., Any] | None = None
) -> Classification:
    """Класс merge-сбоя: Snap, если он дан и ответил, иначе детерминированный fallback.

    ``snap_decide`` — канон ``decision_model.decide`` (см.
    :func:`canonical_snap_decide`). ``None`` означает «Snap недоступен»: модуль
    не пытается сам сконфигурировать или вызвать сетевой клиент. Любое
    исключение/мусорный ответ Snap деградирует в fallback с явной меткой
    ``source == "fallback"``; неоднозначный текст -> ``infra`` (безопасно).
    """
    text = "" if reason_text is None else str(reason_text)
    snap_note = ""
    if snap_decide is not None:
        snap, snap_note = _classify_with_snap(text, snap_decide)
        if snap is not None:
            return snap
    fallback = _classify_fallback(text)
    if snap_note:
        return Classification(
            fallback, "fallback", f"{fallback.detail}; {snap_note}"
        )
    return fallback


# --------------------------------------------------------------------- signal
def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _iter_items(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, Mapping):
        return [value]
    if isinstance(value, (str, bytes)):
        return []
    try:
        return list(value)
    except TypeError:
        return []


def _first_text(signal: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = signal.get(key)
        if value is None or isinstance(value, (Mapping, list, tuple, set)):
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _signal_pr(signal: Mapping[str, Any]) -> Any:
    value = signal.get("pr")
    if value not in (None, "", {}):
        return value
    repo = signal.get("repo") or signal.get("repository")
    number = signal.get("pr_number", signal.get("number"))
    if repo and number is not None:
        return {"repo": repo, "number": number}
    return value if value is not None else ""


def _signal_head(signal: Mapping[str, Any]) -> Any:
    for key in ("head_sha", "head", "sha"):
        value = signal.get(key)
        if value:
            return value
    return ""


def _signal_class(signal: Mapping[str, Any]) -> str:
    raw = signal.get("error_class")
    if raw is None:
        raw = signal.get("class")
    if raw is None:
        raw = signal.get("classification")
    if isinstance(raw, Mapping):
        raw = raw.get("error_class") or raw.get("class")
    text = str(raw or "").strip().lower()
    return text if text in ERROR_CLASSES else ""


def _signal_classification(signal: Mapping[str, Any]) -> Classification:
    raw = signal.get("classification")
    if isinstance(raw, Classification):
        return raw
    if isinstance(raw, Mapping):
        error_class = str(raw.get("error_class") or raw.get("class") or "").strip().lower()
        if error_class in ERROR_CLASSES:
            return Classification(
                error_class,
                str(raw.get("source") or "fallback"),
                str(raw.get("detail") or ""),
            )
    error_class = _signal_class(signal)
    if error_class:
        return Classification(
            error_class,
            str(signal.get("class_source") or signal.get("source") or "fallback"),
        )
    return Classification("infra", "fallback", "missing class: infra (safe default)")


def _signal_marker(signal: Mapping[str, Any]) -> str:
    explicit = str(signal.get("marker") or "").strip()
    match = MARKER_RE.fullmatch(explicit)
    if match:
        return f"{MARKER_OPEN}{match.group(1)}{MARKER_CLOSE}"
    return build_marker(_signal_pr(signal), _signal_head(signal), _signal_class(signal))


def _signal_secrets(signal: Mapping[str, Any]) -> list[str]:
    raw = signal.get("secrets")
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, (set, frozenset)):
        # Множество неупорядочено: сортируем, чтобы маскирование было детерминированным.
        return sorted(str(item) for item in raw if item)
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw if item]
    return []


# ------------------------------------------------------------------ issue text
def _cell(text: str) -> str:
    """Значение для markdown-таблицы: без переводов строк и «|»."""
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


def build_issue_title(signal: Any) -> str:
    """Заголовок unconfirmed-issue из сигнала (маскированный и ограниченный)."""
    data = _mapping(signal)
    classification = _signal_classification(data)
    ref = _pr_ref(_signal_pr(data))
    head = _head_ref(_signal_head(data))[:8]
    check = _mask_text(
        _first_text(data, "check_title", "check_name", "title"),
        _signal_secrets(data),
        120,
    )
    title = f"unconfirmed: merge {classification} failure {ref} @ {head}"
    if check:
        title += f" -- {check}"
    return _clip(title, 200)


def _checked_lines(signal: Mapping[str, Any], secrets: Iterable[str]) -> list[str]:
    lines: list[str] = []
    native = _first_text(signal, "native_ci", "native_status", "native")
    lines.append(
        "- Native CI на exact head: "
        + (
            _mask_text(native, secrets, 120)
            if native
            else "неизвестно из сигнала — triage перепроверяет"
        )
    )
    review = _first_text(signal, "meta_review", "review", "review_status")
    lines.append(
        "- Meta-review: "
        + (
            _mask_text(review, secrets, 120)
            if review
            else "неизвестно из сигнала — triage перепроверяет"
        )
    )
    checked = signal.get("checked")
    if checked is None:
        checked = signal.get("checks")
    if isinstance(checked, Mapping):
        for key, value in checked.items():
            lines.append(
                f"- {_mask_text(key, secrets, 80)}: {_mask_text(value, secrets, 160)}"
            )
    elif isinstance(checked, (list, tuple)):
        for item in checked[:20]:
            text = _mask_text(item, secrets, 200)
            if text:
                lines.append(f"- {text}")
    return lines


def _triage_lines(error_class: str) -> list[str]:
    if error_class == "content":
        return [
            "- Issue не нужен: content-сбой идёт no-issue путём T127 "
            "(правка кода/PR, новый head, полный гейт).",
            "- Если классификация ошибочна и это инфраструктура — переклассифицировать "
            "в infra и оформить unconfirmed issue.",
        ]
    if error_class == "owner":
        return [
            "- Issue не нужен: эскалировать владельцу (permission/owner-only/секрет).",
            "- Указать exact head, PR и какое право/секрет отсутствуют; значения "
            "секретов не печатать.",
        ]
    if error_class == "retryable":
        return [
            "- Повторить merger на том же exact head (без правок кода).",
            "- Если повтор снова unavailable после лимита — переклассифицировать "
            "в infra и оформить unconfirmed issue.",
        ]
    return [
        "- Re-GET PR: если head изменился — переоцени здоровье ЖИВОГО head "
        "(сам сдвиг head не подтверждает сбой: здоровый живой head → сигнал "
        "устарел, закрыть not planned с `harness:unconfirmed-dropped`; "
        "падающий живой head → подтвердить сбой; неполные данные → keep).",
        "- Открыть merger run/details и найти причину: pause, dispatch error, "
        "unknown channel, workflow error, timeout.",
        "- Если head тот же и причина инфраструктурная — перезапустить merger "
        "(dispatch) и проверить повтор.",
        "- Если воспроизводится — снять `unconfirmed`, поставить `confirmed` и "
        "обычные labels: issue идёт штатным циклом.",
        "- Если не воспроизводится — закрыть not planned + "
        "`harness:unconfirmed-dropped`.",
    ]


def build_issue_body(signal: Any, marker: Any) -> str:
    """Маскированное тело unconfirmed-issue без побочных эффектов.

    Все текстовые поля сигнала проходят redaction core-хелперами и лимиты;
    чужой HTML-комментарий из summary нейтрализуется, чтобы не подделать
    маркер дедупа. Факты (PR, exact head, run id/details, класс), блок «что
    проверено» и инструкции triage-агенту включены всегда.
    """
    data = _mapping(signal)
    classification = _signal_classification(data)
    secrets = _signal_secrets(data)
    ref = _pr_ref(_signal_pr(data))
    head = _head_ref(_signal_head(data))
    canonical = _canonical_marker(marker, data)

    title = _mask_text(
        _first_text(data, "check_title", "check_name", "title"),
        secrets,
        CHECK_TITLE_LIMIT,
    )
    summary = _mask_text(
        _first_text(
            data,
            "check_summary",
            "summary",
            "reason_text",
            "reason",
            "detail",
            "message",
        ),
        secrets,
        CHECK_SUMMARY_LIMIT,
    )
    run_id = _mask_text(
        _first_text(data, "run_id", "run", "workflow_run_id"), secrets, 80
    )
    details = _mask_text(
        _first_text(data, "details_url", "run_url", "html_url", "url"), secrets, 500
    )
    class_source = _mask_text(classification.source, secrets, 40)

    lines = [
        canonical,
        "",
        f"## Unconfirmed merge failure: {ref}",
        "",
        "| fact | value |",
        "| --- | --- |",
        f"| PR | `{_cell(ref)}` |",
        f"| Exact head | `{_cell(head)}` |",
        f"| Error class | `{_cell(classification)}` ({_cell(class_source)}) |",
    ]
    if run_id:
        lines.append(f"| Merger run id | `{_cell(run_id)}` |")
    if details:
        lines.append(f"| Details | {_cell(details)} |")
    lines += [
        "",
        "### Check-run summary",
        "",
        f"**Title:** {_neutralize(title) or '_нет в сигнале_'}",
        "",
        _quote(_neutralize(summary) or "_summary не передан в сигнале_"),
        "",
        "### Что проверено",
        "",
        *_checked_lines(data, secrets),
        "",
        "### Что делать triage-агенту",
        "",
        *_triage_lines(str(classification)),
        "",
        "### Безопасность",
        "",
        "Тело собрано из check-run summary после redaction (`redact_secrets` + "
        "`redact_secret_values` + явные секреты сигнала); значения секретов не "
        "печатаются. Дедуп: один issue на (PR, exact head, класс ошибки).",
    ]
    return truncate("\n".join(lines), BODY_LIMIT)


# --------------------------------------------------------------------- planning
def _cap(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return DEFAULT_CAP


def _issue_body(issue: Any) -> str:
    if isinstance(issue, Mapping):
        return str(issue.get("body") or "")
    return str(getattr(issue, "body", "") or "")


def _issue_state(issue: Any) -> str:
    if isinstance(issue, Mapping):
        raw = issue.get("state")
    else:
        raw = getattr(issue, "state", None)
    return str(raw or "open").strip().lower()


def _issue_labels(issue: Any) -> set[str]:
    """Имена лейблов issue в нижнем регистре (dict-форма GitHub и строки)."""
    raw = (
        issue.get("labels")
        if isinstance(issue, Mapping)
        else getattr(issue, "labels", None)
    )
    names: set[str] = set()
    for item in raw or ():
        if isinstance(item, Mapping):
            name = str(item.get("name") or "")
        else:
            name = str(item or "")
        name = name.strip().lower()
        if name:
            names.add(name)
    return names


def _existing_usage(existing_issues: Any) -> tuple[set[str], int]:
    """Маркеры открытых issue и число занятых слотов cap'а.

    ``existing_issues`` должен быть набором открытых unconfirmed-issue. Слот
    cap'а занимает только реально unconfirmed issue: есть лейбл
    ``unconfirmed`` (и нет ``confirmed``) или наш маркер в теле. Issue без них
    (обычная задача, уже подтверждённая, чужой issue) игнорируется -- иначе
    любой открытый issue репозитория съедал бы cap.

    Закрытые issue не блокируют новый сигнал (повтор после ``not planned``
    должен уметь создать новое issue). Маркеры подтверждённых, но ещё
    открытых issue участвуют в дедупе: второй issue на тот же
    (PR, exact head, класс) не создаём.
    """
    markers: set[str] = set()
    used = 0
    for issue in _iter_items(existing_issues):
        if not isinstance(issue, Mapping) and not hasattr(issue, "body"):
            continue
        if _issue_state(issue) == "closed":
            continue
        body_markers = {
            f"{MARKER_OPEN}{inner}{MARKER_CLOSE}"
            for inner in MARKER_RE.findall(_issue_body(issue))
        }
        markers |= body_markers
        labels = _issue_labels(issue)
        if CONFIRMED_LABEL in labels:
            continue
        if UNCONFIRMED_LABEL in labels or body_markers:
            used += 1
    return markers, used


def plan_unconfirmed_action(
    signals: Any, existing_issues: Any = (), cap: Any = DEFAULT_CAP
) -> list[PlannedAction]:
    """Решения по сигналам: create/noop/escalate/retry (без GitHub-мутаций).

    * ``content`` -> noop (no-issue путь T127);
    * ``owner`` -> escalate (issue не создаётся);
    * ``retryable`` -> retry-маркер без issue;
    * ``infra`` -> create, если маркера нет среди открытых issue и cap не
      исчерпан, иначе noop.

    ``cap`` считает только открытые unconfirmed-issue: лейбл ``unconfirmed``
    без ``confirmed`` или наш маркер в теле; остальные переданные issue
    игнорируются. Результат детерминирован: сигналы обрабатываются в порядке
    маркера, а не порядка входа. Мусорный сигнал -> noop, не исключение.
    """
    seen, used = _existing_usage(existing_issues)
    limit = _cap(cap)
    entries: list[tuple[str, int, str | None, str, str]] = []
    for index, signal in enumerate(_iter_items(signals)):
        if not isinstance(signal, Mapping):
            entries.append(
                (
                    build_marker("", "", ""),
                    index,
                    None,
                    "unknown",
                    "invalid signal: not a mapping",
                )
            )
            continue
        error_class = _signal_class(signal) or None
        entries.append(
            (
                _signal_marker(signal),
                index,
                error_class,
                _pr_ref(_signal_pr(signal)),
                "" if error_class else "invalid signal: unknown error class",
            )
        )
    entries.sort(key=lambda item: (item[0], item[1]))

    actions: list[PlannedAction] = []
    for marker, _index, error_class, pr, problem in entries:
        if error_class is None:
            actions.append(PlannedAction("noop", "infra", marker, pr, problem))
            continue
        if error_class == "content":
            actions.append(
                PlannedAction(
                    "noop",
                    error_class,
                    marker,
                    pr,
                    "content: no-issue fix path (T127)",
                )
            )
            continue
        if error_class == "owner":
            actions.append(
                PlannedAction(
                    "escalate",
                    error_class,
                    marker,
                    pr,
                    "owner-only: escalate without issue",
                )
            )
            continue
        if error_class == "retryable":
            actions.append(
                PlannedAction(
                    "retry",
                    error_class,
                    marker,
                    pr,
                    "retry merger on the same exact head",
                )
            )
            continue
        if marker in seen:
            actions.append(
                PlannedAction("noop", error_class, marker, pr, "duplicate marker")
            )
        elif used >= limit:
            actions.append(
                PlannedAction(
                    "noop", error_class, marker, pr, f"cap {limit} reached"
                )
            )
        else:
            seen.add(marker)
            used += 1
            actions.append(
                PlannedAction(
                    "create", error_class, marker, pr, "new infra marker within cap"
                )
            )
    return actions
