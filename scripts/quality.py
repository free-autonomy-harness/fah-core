#!/usr/bin/env python3
"""Качество A/B-прогонов: компоненты, потолки (caps) и попарные исходы.

Модуль намеренно чистый: он считает по уже собранным фактам прогона и ничего
не запускает, не пишет на диск и не ходит в сеть.

Компоненты (каждый трансформируется в 0..1 или ``None`` = «неизвестно»):

============  ======  ====================================================
компонент     вес     трансформация
============  ======  ====================================================
verify        3       pass -> 1, fail -> 0, None -> неизвестно
meta_review   2       approve -> 1, reject -> 0
judge         2       оценка рубрики 0..5 -> /5 (или dict с ``max``)
regression    2       ``0.5 ** (файлов регрессии / REGRESSION_HALF)``
patch         1       ``0.5 ** (строк диффа / PATCH_HALF)``
merged        1       merged -> 1, не merged -> 0
============  ======  ====================================================

``quality_score`` берёт взвешенное среднее по известным компонентам с
перенормировкой весов (неизвестные не тянут оценку вниз и не раздувают её),
затем применяет caps в фиксированном порядке ``CAP_ORDER``. ``merged=true``
инферит ``verify=1`` (merge невозможен без прошедшей проверки), обратное
неверно: явный fail не перетирается.

Попарные исходы (``pair_outcome``/``aggregate_pairs``) сравнивают кандидата
``b`` с базой ``a``: ``delta = b - a``, лучше/хуже только при
``|delta| > EPS``, ``None`` с любой стороны исключает пару. Решение по набору
пар принимается только решающим правилом (``MIN_PAIRS``/``REQUIRED_BETTER``);
это не статистический тест, и p-value здесь не заявляется.
"""
from __future__ import annotations

import math
import re
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# Единый источник парсинга unified diff — канонический парсер ab_quality
# (#302, T30): грамматика хунков ``_HUNK_RE`` импортируется, а не дублируется.
# ``parse_patch_stats`` ниже достраивает поверх той же грамматики то, чего у
# общего парсера нет: раздельные additions/deletions, старые пути регрессий,
# renames, binary-записи и git-кавычки. Сам ab_quality не правится.
from scripts.ab_quality import _HUNK_RE  # noqa: E402

# Веса компонентов. Сумма = 11, поэтому взвешенное среднее всегда в 0..1.
WEIGHTS: dict[str, int] = {
    "verify": 3,
    "meta_review": 2,
    "judge": 2,
    "regression": 2,
    "patch": 1,
    "merged": 1,
}
COMPONENTS: tuple[str, ...] = tuple(WEIGHTS)

# Порог «практически равно» для попарных дельт.
EPS = 0.05

# Потолки качества: cap применяется только как верхняя граница.
CAP_META_REJECT = 0.40
CAP_NO_VALID_PR = 0.50
CAP_REVERTED = 0.20
CAP_ORDER: tuple[str, ...] = ("meta_reject", "no_valid_pr", "reverted")
CAPS: dict[str, float] = {
    "meta_reject": CAP_META_REJECT,
    "no_valid_pr": CAP_NO_VALID_PR,
    "reverted": CAP_REVERTED,
}

# Полураспад штрафа: 3 файла регрессии -> 0.5, 500 строк диффа -> 0.5.
REGRESSION_HALF = 3
PATCH_HALF = 500

# Решающее правило для набора пар (не статистический тест).
MIN_PAIRS = 3
REQUIRED_BETTER = 2

VERDICT_ALL_FEATURES_BETTER = "all_features_better"
VERDICT_BARE_BETTER = "bare_better"
VERDICT_TIE = "tie"
VERDICT_INCONCLUSIVE = "inconclusive"
DECISIVE_VERDICTS = frozenset({VERDICT_ALL_FEATURES_BETTER, VERDICT_BARE_BETTER})

OUTCOME_BETTER = "better"
OUTCOME_WORSE = "worse"
OUTCOME_EQUAL = "equal"
OUTCOME_EXCLUDED = "excluded"
_OUTCOMES = frozenset({OUTCOME_BETTER, OUTCOME_WORSE, OUTCOME_EQUAL, OUTCOME_EXCLUDED})

_UNKNOWN_WORDS = frozenset(
    {
        "",
        "none",
        "null",
        "unknown",
        "n/a",
        "na",
        "pending",
        "queued",
        "skipped",
        "not_run",
        "not-run",
        "missing",
        "in_progress",
        "running",
        "completed",
    }
)

_VERIFY_PASS = frozenset(
    {"pass", "passed", "success", "succeeded", "ok", "approved", "green", "true", "1", "yes"}
)
_VERIFY_FAIL = frozenset(
    {
        "fail",
        "failed",
        "failure",
        "reject",
        "rejected",
        "error",
        "red",
        "false",
        "0",
        "no",
        "cancelled",
        "canceled",
    }
)

_META_PASS = frozenset({"approve", "approved", "lgtm", "pass", "passed", "ok", "green"})
_META_FAIL = frozenset(
    {
        "reject",
        "rejected",
        "changes_requested",
        "changes-requested",
        "request_changes",
        "request-changes",
        "fail",
        "failed",
        "error",
        "red",
    }
)


# ------------------------------------------------------------------ helpers
def _finite_float(value: Any) -> float | None:
    """Конечное число -> float; bool/не число/NaN/Inf/переполнение -> None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _clamp01(value: Any) -> float | None:
    """Конечное число -> float в 0..1; не число/NaN/Inf -> None."""
    number = _finite_float(value)
    if number is None:
        return None
    return max(0.0, min(1.0, number))


def _status_text(value: Any) -> str | None:
    """Нормализованная строка статуса из bool/числа/строки/dict или None."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "pass" if value else "fail"
    if isinstance(value, (int, float)):
        number = _finite_float(value)
        if number is None:
            return None
        return "pass" if number else "fail"
    if isinstance(value, Mapping):
        # Идём по ключам до первого содержательного значения: у check-run
        # ``{"status": "completed", "conclusion": "success"}`` решает
        # conclusion, а сам status "completed" исхода не несёт.
        for key in (
            "status",
            "state",
            "conclusion",
            "result",
            "verdict",
            "passed",
            "success",
            "ok",
        ):
            if key in value:
                text = _status_text(value[key])
                if text is not None and text not in _UNKNOWN_WORDS:
                    return text
        return None
    text = str(value).strip().lower()
    return text or None


def _pass_fail(
    value: Any,
    *,
    pass_words: frozenset[str],
    fail_words: frozenset[str],
) -> float | None:
    """Единая трансформация статусов: 1.0/0.0/None (неизвестно)."""
    text = _status_text(value)
    if text is None or text in _UNKNOWN_WORDS:
        return None
    if text in fail_words:
        return 0.0
    if text in pass_words:
        return 1.0
    if text.startswith(("pass", "success", "approv", "ok", "green", "true")):
        return 1.0
    if text.startswith(("fail", "reject", "error", "red", "false", "cancel")):
        return 0.0
    return None


def _truth(value: Any) -> bool | None:
    """Тройственное значение: True/False/None (неизвестно).

    Для dict идём по ключам до первого распознанного значения: check-run
    ``{"status": "completed", "conclusion": "success"}`` -> True, а
    ``status="completed"`` без conclusion остаётся неизвестным.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        number = _finite_float(value)
        if number is None:
            return None
        return number != 0
    if isinstance(value, Mapping):
        for key in ("value", "status", "state", "conclusion", "result", "merged"):
            if key in value:
                result = _truth(value[key])
                if result is not None:
                    return result
        return None
    text = str(value).strip().lower()
    if text in {
        "true",
        "yes",
        "1",
        "on",
        "success",
        "succeeded",
        "passed",
        "pass",
        "ok",
        "approved",
        "green",
    }:
        return True
    if text in {
        "false",
        "no",
        "0",
        "off",
        "failure",
        "failed",
        "fail",
        "error",
        "rejected",
        "cancelled",
        "canceled",
    }:
        return False
    return None


def _first_present(run: Mapping[str, Any], keys: Iterable[str]) -> tuple[bool, Any]:
    """(наличие ключа, значение) по первому присутствующему имени."""
    for key in keys:
        if key in run:
            return True, run[key]
    return False, None


def _value_of(run: Mapping[str, Any], keys: Iterable[str]) -> Any:
    """Первое не-None значение среди ключей (None = «неизвестно» по умолчанию)."""
    for key in keys:
        if key in run and run[key] is not None:
            return run[key]
    return None


# --------------------------------------------------------------- components
def _verify_component(run: Mapping[str, Any]) -> float | None:
    present, value = _first_present(run, ("verify", "verify_status", "verified"))
    if not present:
        return None
    return _pass_fail(value, pass_words=_VERIFY_PASS, fail_words=_VERIFY_FAIL)


def _meta_review_component(run: Mapping[str, Any]) -> float | None:
    present, value = _first_present(
        run, ("meta_review", "meta_review_verdict", "review_verdict", "review")
    )
    if not present:
        return None
    return _pass_fail(value, pass_words=_META_PASS, fail_words=_META_FAIL)


def _judge_component(value: Any) -> float | None:
    """Оценка судьи 0..5 по рубрике -> 0..1.

    Принимает число (рубрика 0..5 по умолчанию), dict ``{"score": x, "max": m}``
    или уже нормализованное ``{"normalized": x}``. Значения вне диапазона
    зажимаются в 0..1, невалидные -> None.
    """
    if value is None:
        return None
    if isinstance(value, Mapping):
        if "normalized" in value:
            return _clamp01(value["normalized"])
        if "score" in value:
            raw, maximum = value["score"], value.get("max", 5)
        elif "mean" in value:
            raw, maximum = value["mean"], value.get("max", 5)
        else:
            return None
    else:
        raw, maximum = value, 5
    raw_number = _finite_float(raw)
    max_number = _finite_float(maximum)
    if raw_number is None or max_number is None or max_number <= 0:
        return None
    return _clamp01(raw_number / max_number)


def _count_of(value: Any) -> int | None:
    """Неотрицательное целое из числа/списка/dict ``{"files"|"count": ...}``."""
    if isinstance(value, Mapping):
        value = value.get("files", value.get("count"))
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (list, tuple, set, frozenset)):
        return len(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return max(0, int(value))
    if isinstance(value, int):
        return max(0, value)
    return None


def _regression_component(value: Any) -> float | None:
    """Файлы регрессии -> штраф с полураспадом REGRESSION_HALF."""
    count = _count_of(value)
    if count is None:
        return None
    try:
        exponent = count / REGRESSION_HALF
    except OverflowError:
        return 0.0  # астрономическое число файлов: штраф под нулём
    return 0.5**exponent


def _patch_component(value: Any) -> float | None:
    """Размер диффа в строках -> штраф с полураспадом PATCH_HALF."""
    if isinstance(value, Mapping):
        if "lines" in value:
            value = value["lines"]
        else:
            additions, deletions = value.get("additions"), value.get("deletions")
            if (
                isinstance(additions, bool)
                or not isinstance(additions, int)
                or isinstance(deletions, bool)
                or not isinstance(deletions, int)
            ):
                return None
            value = additions + deletions
    lines = _count_of(value)
    if lines is None:
        return None
    try:
        exponent = lines / PATCH_HALF
    except OverflowError:
        return 0.0  # астрономический дифф: штраф под нулём
    return 0.5**exponent


def _merged_component(value: Any) -> float | None:
    """merged -> 1.0, не merged -> 0.0, неизвестно -> None.

    Для dict решают только ``merged``/``merged_at``: ``state="closed"`` сам по
    себе не значит «не смержен» (закрытый PR мог быть смержен).
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, Mapping):
        if "merged" in value:
            return _merged_component(value["merged"])
        if value.get("merged_at"):
            return 1.0
        return None
    if isinstance(value, (int, float)):
        number = _finite_float(value)
        if number is None:
            return None
        return 1.0 if number else 0.0
    text = str(value).strip().lower()
    if not text or text in _UNKNOWN_WORDS:
        return None
    if text in {"merged", "merge", "true", "yes", "1"}:
        return 1.0
    if text in {
        "open",
        "unmerged",
        "not_merged",
        "not-merged",
        "false",
        "no",
        "0",
    }:
        return 0.0
    return None


def _merged_raw(run: Mapping[str, Any]) -> Any:
    present, value = _first_present(run, ("merged", "is_merged"))
    if present:
        return value
    # merged_at без значения ничего не доказывает: неизвестно, а не 0.
    return True if run.get("merged_at") else None


# ------------------------------------------------------------------ scoring
def _cap_triggered(name: str, run: Mapping[str, Any], components: Mapping[str, Any]) -> bool:
    """Сработал ли cap: только по фактам прогона, а не по догадкам."""
    if name == "meta_reject":
        return components.get("meta_review") == 0.0
    if name == "no_valid_pr":
        for key in ("pr_valid", "valid_pr", "has_valid_pr"):
            if key in run:
                return _truth(run[key]) is False
        return str(run.get("outcome") or "").strip().lower() in {
            "no_valid_pr",
            "no-valid-pr",
            "no_pr",
            "no-pr",
        }
    if name == "reverted":
        if run.get("reverted") is not None:
            return _truth(run.get("reverted")) is True
        return str(run.get("outcome") or run.get("status") or "").strip().lower() in {
            "reverted",
            "revert",
        }
    return False


def quality_score(run: Mapping[str, Any] | None) -> dict[str, Any]:
    """Качество одного прогона: 0..1 (или None), компоненты и применённые caps.

    Возвращает::

        {"score": float | None,
         "components": {имя: float | None},
         "caps": ["meta_reject", ...],   # сработавшие, в порядке CAP_ORDER
         "cap": float | None}           # самый строгий из сработавших
    """
    data: Mapping[str, Any] = run if isinstance(run, Mapping) else {}
    merged = _merged_component(_merged_raw(data))
    components: dict[str, float | None] = {
        "verify": _verify_component(data),
        "meta_review": _meta_review_component(data),
        "judge": _judge_component(_value_of(data, ("judge", "judge_score"))),
        "regression": _regression_component(
            _value_of(data, ("regression", "regression_files", "regressions"))
        ),
        "patch": _patch_component(_value_of(data, ("patch", "patch_stats", "patch_lines"))),
        "merged": merged,
    }
    # Merge невозможен без прошедшей проверки: неизвестный verify инферится.
    if merged == 1.0 and components["verify"] is None:
        components["verify"] = 1.0

    known = {name: value for name, value in components.items() if value is not None}
    score: float | None = None
    if known:
        total_weight = sum(WEIGHTS[name] for name in known)
        score = sum(WEIGHTS[name] * float(value) for name, value in known.items()) / total_weight

    caps = [name for name in CAP_ORDER if _cap_triggered(name, data, components)]
    if score is not None:
        # caps идут по порядку и только опускают оценку (min), не поднимают.
        for name in caps:
            score = min(score, CAPS[name])
        score = round(score, 6)

    return {
        "score": score,
        "components": components,
        "caps": caps,
        "cap": min((CAPS[name] for name in caps), default=None),
    }


# ------------------------------------------------------------- pair outcomes
def _score_of(value: Any) -> float | None:
    """Достать 0..1 оценку из числа, результата quality_score или None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _finite_float(value)
    if isinstance(value, Mapping):
        return _score_of(value.get("score"))
    return None


def pair_outcome(a: Any, b: Any) -> dict[str, Any]:
    """Исход одной пары: ``a`` — база, ``b`` — кандидат.

    ``delta = b - a``; better/worse только при ``|delta| > EPS``; если любая
    сторона неизвестна (None), пара исключается (``outcome="excluded"``).
    """
    a_score, b_score = _score_of(a), _score_of(b)
    if a_score is None or b_score is None:
        return {"a": a_score, "b": b_score, "delta": None, "outcome": OUTCOME_EXCLUDED}
    # Округление до 9 знаков убирает float-шум на самой границе EPS.
    delta = round(b_score - a_score, 9)
    if delta > EPS:
        outcome = OUTCOME_BETTER
    elif delta < -EPS:
        outcome = OUTCOME_WORSE
    else:
        outcome = OUTCOME_EQUAL
    return {"a": a_score, "b": b_score, "delta": round(delta, 6), "outcome": outcome}


def _outcome_of(item: Any) -> str | None:
    """Нормализованный исход пары из dict/пары значений; None — не распознан."""
    if isinstance(item, Mapping):
        outcome = item.get("outcome")
        if isinstance(outcome, str) and outcome in _OUTCOMES:
            return outcome
        if "a" in item and "b" in item:
            return pair_outcome(item["a"], item["b"])["outcome"]
        if "baseline" in item and "candidate" in item:
            return pair_outcome(item["baseline"], item["candidate"])["outcome"]
        return None
    if isinstance(item, (tuple, list)) and len(item) == 2:
        return pair_outcome(item[0], item[1])["outcome"]
    return None


def aggregate_pairs(pairs: Iterable[Any] | None) -> dict[str, Any]:
    """Сводка по парам по решающему правилу (без p-value).

    Правила по валидным (не excluded) парам:

    * валидных < ``MIN_PAIRS`` -> ``inconclusive``;
    * ни одной хуже и лучше >= ``REQUIRED_BETTER`` -> ``all_features_better``;
    * зеркально: ни одной лучше и хуже >= ``REQUIRED_BETTER`` -> ``bare_better``;
    * все валидные равны -> ``tie``;
    * иначе -> ``inconclusive``.

    ``excluded`` считает всё, что не попало в валидные: явный исход
    ``excluded`` и нераспознанные элементы пар (молча их не выбрасываем).
    ``significant`` истинно только для решающих вердиктов: это решение по
    правилу, а не статистическая значимость.
    """
    items = list(pairs or [])
    outcomes = [_outcome_of(item) for item in items]
    recognized = [outcome for outcome in outcomes if outcome is not None]
    valid = [outcome for outcome in recognized if outcome != OUTCOME_EXCLUDED]
    better = valid.count(OUTCOME_BETTER)
    worse = valid.count(OUTCOME_WORSE)
    equal = valid.count(OUTCOME_EQUAL)

    if len(valid) < MIN_PAIRS:
        verdict = VERDICT_INCONCLUSIVE
    elif worse == 0 and better >= REQUIRED_BETTER:
        verdict = VERDICT_ALL_FEATURES_BETTER
    elif better == 0 and worse >= REQUIRED_BETTER:
        verdict = VERDICT_BARE_BETTER
    elif valid and equal == len(valid):
        verdict = VERDICT_TIE
    else:
        verdict = VERDICT_INCONCLUSIVE

    return {
        "pairs": len(valid),
        "excluded": len(items) - len(valid),
        "better": better,
        "worse": worse,
        "equal": equal,
        "verdict": verdict,
        "significant": verdict in DECISIVE_VERDICTS,
    }


# ------------------------------------------------------------ retry reasons
RETRY_REASON_PROVIDER_ERROR = "provider_error"
RETRY_REASON_SLOT_BUSY = "slot_busy"
RETRY_REASON_TIMEOUT = "timeout"
RETRY_REASON_NETWORK = "network"
RETRY_REASON_AUTH = "auth"
RETRY_REASON_MERGE_CONFLICT = "merge_conflict"
RETRY_REASON_TESTS_FAILED = "tests_failed"
RETRY_REASON_VERIFY_FAILED = "verify_failed"
RETRY_REASON_CANCELLED = "cancelled"
RETRY_REASON_UNKNOWN = "unknown"

# Инфраструктурные причины: повтор осмыслен без изменения кода.
RETRYABLE_REASONS = frozenset(
    {
        RETRY_REASON_PROVIDER_ERROR,
        RETRY_REASON_SLOT_BUSY,
        RETRY_REASON_TIMEOUT,
        RETRY_REASON_NETWORK,
    }
)

# Порядок важен: более специфичные причины проверяются раньше общих.
# Шаблоны регистронезависимы: "auth" ловит unauthorized/authentication, а
# короткие общие слова вроде test/verify ограничены границей слова, чтобы
# "latest attempt" не считался провалом тестов.
_REASON_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (RETRY_REASON_CANCELLED, re.compile(r"cancel")),
    (RETRY_REASON_AUTH, re.compile(r"auth|\b40[13]\b|permission|forbidden|token")),
    (RETRY_REASON_SLOT_BUSY, re.compile(r"slot|busy|lease|concurrency|capacity")),
    (RETRY_REASON_TIMEOUT, re.compile(r"timeout|timed out|deadline|time out")),
    (RETRY_REASON_NETWORK, re.compile(r"network|connect|dns|socket|unreachable")),
    (
        RETRY_REASON_PROVIDER_ERROR,
        re.compile(r"provider|rate limit|ratelimit|\b(?:429|500|502|503|504)\b|overload|api error"),
    ),
    (RETRY_REASON_MERGE_CONFLICT, re.compile(r"conflict")),
    (RETRY_REASON_TESTS_FAILED, re.compile(r"\b(?:tests?|pytest)\b|assert")),
    (RETRY_REASON_VERIFY_FAILED, re.compile(r"\bverify\b|\breview\b")),
)


def classify_retry_reason(reason: Any) -> str:
    """Категория причины повтора: провайдер/слот/таймаут/сеть/.../unknown.

    Классификация детерминированная, по шаблонам в нижнем регистре; пустая
    или неизвестная причина -> ``unknown``. Сетевые и провайдерские сбои
    входят в ``RETRYABLE_REASONS``.

    Порядок правил фиксирован и решает неоднозначные тексты: более
    специфичные причины проверяются раньше общих, поэтому ``pytest timeout``
    -> ``timeout`` (таймаут раньше тестов), а ``verify assertion failed`` ->
    ``tests_failed`` (assert относится к тестам раньше, чем verify).
    """
    if reason is None:
        return RETRY_REASON_UNKNOWN
    text = str(reason).strip().lower()
    if not text:
        return RETRY_REASON_UNKNOWN
    for category, pattern in _REASON_RULES:
        if pattern.search(text):
            return category
    return RETRY_REASON_UNKNOWN


def is_retryable(reason: Any) -> bool:
    """Повтор осмыслен без правки кода (инфраструктурная причина)."""
    return classify_retry_reason(reason) in RETRYABLE_REASONS


# ------------------------------------------------------------- patch stats


def _unquote_git_path(text: str) -> str:
    """Раскодировать C-кавычки git (``"a/\\321\\204"``) в обычный путь."""
    if len(text) < 2 or not (text.startswith('"') and text.endswith('"')):
        return text
    inner = text[1:-1]
    out = bytearray()
    index = 0
    escapes = {
        "a": 0x07,
        "b": 0x08,
        "t": 0x09,
        "n": 0x0A,
        "v": 0x0B,
        "f": 0x0C,
        "r": 0x0D,
        '"': 0x22,
        "\\": 0x5C,
    }
    while index < len(inner):
        char = inner[index]
        if char == "\\" and index + 1 < len(inner):
            nxt = inner[index + 1]
            if nxt in escapes:
                out.append(escapes[nxt])
                index += 2
                continue
            octal = inner[index + 1 : index + 4]
            if len(octal) == 3 and all(c in "01234567" for c in octal):
                out.append(int(octal, 8))
                index += 4
                continue
            out.extend(nxt.encode("utf-8"))
            index += 2
            continue
        out.extend(char.encode("utf-8"))
        index += 1
    return out.decode("utf-8", "replace")


def _clean_diff_path(raw: str) -> str | None:
    """Путь из ``---``/``+++``/rename-строки; ``/dev/null`` -> None."""
    text = raw.strip()
    if not text:
        return None
    if text.startswith('"'):
        text = _unquote_git_path(text)
    elif "\t" in text:  # timestamp после пути в plain unified diff
        text = text.split("\t", 1)[0]
    if text == "/dev/null":
        return None
    if text.startswith(("a/", "b/")):
        text = text[2:]
    return text or None


def _hunk_counts(line: str) -> tuple[int, int] | None:
    """(строк старой стороны, строк новой стороны) из заголовка ``@@``."""
    match = _HUNK_RE.match(line)
    if not match:
        return None
    try:
        old = int(match.group(1)) if match.group(1) is not None else 1
        new = int(match.group(2)) if match.group(2) is not None else 1
    except ValueError:
        # Заголовок с >4300 цифр (внешний diff): невалидный хунк → None.
        return None
    return old, new


def parse_patch_stats(diff: str | None) -> dict[str, Any]:
    """Статистика unified diff: additions/deletions/files и regression_files.

    ``regression_files`` — уникальные СТАРЫЕ пути, кроме ``/dev/null``: файлы,
    которые существовали до патча и были изменены/удалены/переименованы-из.
    Новые файлы в регрессию не попадают по определению. Добавления и удаления
    считаются только по строкам содержимого (заголовки ``---``/``+++`` не в
    счёт), границы хунков берутся из счётчиков заголовка ``@@``.
    """
    lines = str(diff or "").splitlines()
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    old_left = new_left = 0
    in_binary = False
    additions = deletions = 0

    def start_entry(*, git: bool = False) -> dict[str, Any]:
        nonlocal current
        current = {"old": None, "new": None, "git": git, "header": False}
        entries.append(current)
        return current

    for line in lines:
        if in_binary:
            if line.startswith("diff --git "):
                in_binary = False
            else:
                continue
        if old_left > 0 or new_left > 0:
            # Внутри хунка первая колонка однозначна: заголовки уже позади.
            if line.startswith("\\"):
                continue  # "\ No newline at end of file" не строка содержимого
            if line.startswith("+"):
                additions += 1
                new_left -= 1
                continue
            if line.startswith("-"):
                deletions += 1
                old_left -= 1
                continue
            if line.startswith(" ") or line == "":
                old_left -= 1  # контекст (пустая строка тоже)
                new_left -= 1
                continue
            # Хунк оборвался раньше счётчиков: дальше разбираем как заголовки.
            old_left = new_left = 0
        if line.startswith("diff --git "):
            start_entry(git=True)
        elif line.startswith("@@"):
            counts = _hunk_counts(line)
            if counts is not None:
                old_left, new_left = counts
        elif line.startswith("--- "):
            # Новый файл начинает только plain unified diff; внутри git-записи
            # ---/+++ лишь уточняют пути уже начатой записи (в т.ч. после rename).
            # Признак «заголовки уже были» обязателен: у удалённого файла
            # (+++ /dev/null) новый путь None, и проверка по new перезаписала бы
            # старый путь следующего --- (files/regression_files занижались).
            if current is None or (not current["git"] and current["header"]):
                start_entry()
            current["old"] = _clean_diff_path(line[4:])
            current["header"] = True
        elif line.startswith("+++ "):
            if current is None:
                start_entry()
            current["new"] = _clean_diff_path(line[4:])
            current["header"] = True
        elif line.startswith("rename from "):
            if current is None:
                start_entry()
            current["old"] = _clean_diff_path(line[len("rename from ") :])
        elif line.startswith("rename to "):
            if current is None:
                start_entry()
            current["new"] = _clean_diff_path(line[len("rename to ") :])
        elif line.startswith("new file mode"):
            if current is not None:
                current["old"] = None
        elif line.startswith("deleted file mode"):
            if current is not None:
                current["new"] = None
        elif line.startswith("GIT binary patch"):
            in_binary = True
        elif line.startswith("Binary files ") and line.endswith(" differ"):
            body = line[len("Binary files ") : -len(" differ")]
            old_raw, _, new_raw = body.partition(" and ")
            if current is None:
                start_entry()
            current["old"] = _clean_diff_path(old_raw)
            current["new"] = _clean_diff_path(new_raw)
            current["header"] = True

    paths: set[str] = set()
    regression: set[str] = set()
    for entry in entries:
        old, new = entry["old"], entry["new"]
        if old:
            regression.add(old)
            paths.add(old)
        if new:
            paths.add(new)

    return {
        "additions": additions,
        "deletions": deletions,
        "files": len(entries),
        "paths": sorted(paths),
        "regression_files": sorted(regression),
    }
