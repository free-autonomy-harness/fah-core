#!/usr/bin/env python3
"""Качество A/B-прогонов: компоненты, потолки (caps) и попарные исходы.

Модуль намеренно чистый: он считает по уже собранным фактам прогона и ничего
не запускает, не пишет на диск и не ходит в сеть.

Компоненты (каждый трансформируется в 0..1 или ``None`` = «неизвестно»):

============  ======  =====================================================
компонент     вес     трансформация
============  ======  =====================================================
verify        3       pass -> 1, fail -> 0, None/unknown -> неизвестно
meta_review   2       approve -> 1, reject -> 0
judge         2       оценка рубрики 0..5 -> /5 (или dict с ``max``)
regression    2       ``0.5 ** (файлов регрессии / REGRESSION_HALF)``
patch         1       ``0.5 ** (строк диффа / PATCH_HALF)``
merged        1       merged -> 1, не merged -> 0
============  ======  =====================================================

``quality_score`` берёт взвешенное среднее по известным компонентам с
перенормировкой весов (неизвестные не тянут оценку вниз и не раздувают её),
затем применяет caps в фиксированном порядке ``CAP_ORDER``. ``merged=true``
инферит ``verify=1`` (merge невозможен без прошедшей проверки), обратное
неверно: явный fail не перетирается.

Попарные исходы (``pair_outcome``/``aggregate_pairs``) сравнивают кандидата
``b`` с базой ``a``: ``delta = b - a``, лучше/хуже только при ``|delta| > EPS``,
``None`` с любой стороны исключает пару. Решение по набору пар принимается
только решающим правилом владельца (``MIN_PAIRS``/``REQUIRED_BETTER``); это
не статистический тест, и p-value здесь не заявляется.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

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

# Решающее правило владельца для набора пар (не статистический тест).
MIN_PAIRS = 3
REQUIRED_BETTER = 2

VERDICT_ALL_FEATURES_BETTER = "all_features_better"
VERDICT_BARE_BETTER = "bare_better"
VERDICT_TIE = "tie"
VERDICT_INCONCLUSIVE = "inconclusive"
DECISIVE_VERDICTS = frozenset(
    {VERDICT_ALL_FEATURES_BETTER, VERDICT_BARE_BETTER}
)

OUTCOME_BETTER = "better"
OUTCOME_WORSE = "worse"
OUTCOME_EQUAL = "equal"
OUTCOME_EXCLUDED = "excluded"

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
    }
)

_VERIFY_PASS = frozenset(
    {"pass", "passed", "success", "succeeded", "ok", "approved", "green", "true", "1", "yes"}
)
_VERIFY_FAIL = frozenset(
    {"fail", "failed", "failure", "reject", "rejected", "error", "red", "false", "0", "no"}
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
def _clamp01(value: Any) -> float | None:
    """Число -> float в 0..1; не число -> None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0.0, min(1.0, float(value)))


def _status_text(value: Any) -> str | None:
    """Нормализованная строка статуса из bool/числа/строки/dict или None."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "pass" if value else "fail"
    if isinstance(value, (int, float)):
        return "pass" if value else "fail"
    if isinstance(value, Mapping):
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
                return _status_text(value[key])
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
    или уже нормализованное ``{"normalized": x}``. Отрицательные и выходящие за
    max значения зажимаются в 0..1, невалидные -> None.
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
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if isinstance(maximum, bool) or not isinstance(maximum, (int, float)) or maximum <= 0:
        return None
    return _clamp01(float(raw) / float(maximum))


def _regression_component(value: Any) -> float | None:
    """Файлы регрессии -> штраф с полураспадом REGRESSION_HALF."""
    if value is None:
        return None
    if isinstance(value, Mapping):
        value = value.get("files", value.get("count"))
        if value is None:
            return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (list, tuple, set, frozenset)):
        count = len(value)
    elif isinstance(value, (int, float)):
        count = max(0, int(value))
    else:
        return None
    return 0.5 ** (count / REGRESSION_HALF)


def _patch_component(value: Any) -> float | None:
    """Размер диффа в строках -> штраф с полураспадом PATCH_HALF."""
    if value is None:
        return None
    if isinstance(value, Mapping):
        if "lines" in value:
            lines = value["lines"]
        else:
            additions = value.get("additions", 0)
            deletions = value.get("deletions", 0)
            if not isinstance(additions, (int, float)) or isinstance(additions, bool):
                return None
            if not isinstance(deletions, (int, float)) or isinstance(deletions, bool):
                return None
            lines = additions + deletions
    else:
        lines = value
    if isinstance(lines, bool) or not isinstance(lines, (int, float)):
        return None
    return 0.5 ** (max(0, int(lines)) / PATCH_HALF)


def _merged_component(value: Any) -> float | None:
    """merged -> 1.0, не merged -> 0.0, неизвестно -> None."""
    if value is None:
        return None
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, Mapping):
        if "merged" in value:
            return _merged_component(value["merged"])
        return _merged_component(_status_text(value))
    if isinstance(value, (int, float)):
        return 1.0 if value else 0.0
    text = str(value).strip().lower()
    if not text or text in _UNKNOWN_WORDS:
        return None
    if text in {"merged", "merge", "true", "yes", "1"}:
        return 1.0
    if text in {"open", "closed", "unmerged", "not_merged", "not-merged", "false", "no", "0"}:
        return 0.0
    return None


def _merged_raw(run: Mapping[str, Any]) -> Any:
    present, value = _first_present(run, ("merged", "is_merged"))
    if present:
        return value
    # merged_at без значения ничего не доказывает: неизвестно, а не 0.
    if run.get("merged_at"):
        return True
    return None


# ------------------------------------------------------------------ scoring
def _cap_triggered(name: str, run: Mapping[str, Any], components: Mapping[str, Any]) -> bool:
    if name == "meta_reject":
        return components.get("meta_review") == 0.0
    if name == "no_valid_pr":
        for key in ("pr_valid", "valid_pr", "has_valid_pr"):
            if key in run:
                return _pass_fail(
                    run[key],
                    pass_words=frozenset({"true", "yes", "1", "valid", "ok"}),
                    fail_words=frozenset({"false", "no", "0", "invalid", "none"}),
                ) == 0.0
        return str(run.get("outcome") or "").strip().lower() in {
            "no_valid_pr",
            "no-valid-pr",
            "no_pr",
            "no-pr",
        }
    if name == "reverted":
        if run.get("reverted") is not None:
            return _merged_component(run.get("reverted")) == 1.0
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
        "patch": _patch_component(
            _value_of(data, ("patch", "patch_stats", "patch_lines"))
        ),
        "merged": merged,
    }
    # Merge невозможен без прошедшей проверки: неизвестный verify инферится.
    if merged == 1.0 and components["verify"] is None:
        components["verify"] = 1.0

    known = {name: value for name, value in components.items() if value is not None}
    if known:
        total_weight = sum(WEIGHTS[name] for name in known)
        score: float | None = (
            sum(WEIGHTS[name] * float(value) for name, value in known.items())
            / total_weight
        )
    else:
        score = None

    caps = [name for name in CAP_ORDER if _cap_triggered(name, data, components)]
    if score is not None:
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
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, Mapping):
        return _score_of(value.get("score"))
    return None


def pair_outcome(a: Any, b: Any) -> dict[str, Any]:
    """Исход одной пары: ``a`` — база, ``b`` — кандидат.

    ``delta = b - a``; better/worse только при ``|delta| > EPS``; если любая
    сторона неизвестна (None) пара исключается (``outcome="excluded"``).
    """
    a_score, b_score = _score_of(a), _score_of(b)
    if a_score is None or b_score is None:
        return {
            "a": a_score,
            "b": b_score,
            "delta": None,
            "outcome": OUTCOME_EXCLUDED,
        }
    # Округление до 9 знаков убирает float-шум на самой границе EPS.
    delta = round(b_score - a_score, 9)
    if delta > EPS:
        outcome = OUTCOME_BETTER
    elif delta < -EPS:
        outcome = OUTCOME_WORSE
    else:
        outcome = OUTCOME_EQUAL
    return {
        "a": a_score,
        "b": b_score,
        "delta": round(delta, 6),
        "outcome": outcome,
    }


def _outcome_of(item: Any) -> str | None:
    if isinstance(item, Mapping):
        outcome = item.get("outcome")
        if isinstance(outcome, str):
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
    """Сводка по парам по решающему правилу владельца (без p-value).

    Правила по валидным (не excluded) парам:

    * валидных < ``MIN_PAIRS`` -> ``inconclusive``;
    * ни одной хуже и лучше >= ``REQUIRED_BETTER`` -> ``all_features_better``;
    * зеркально: ни одной лучше и хуже >= ``REQUIRED_BETTER`` -> ``bare_better``;
    * все равны -> ``tie``;
    * иначе -> ``inconclusive``.

    ``significant`` истинно только для решающих вердиктов: это решение по
    правилу, а не статистическая значимость.
    """
    outcomes = [outcome for outcome in (_outcome_of(p) for p in pairs or []) if outcome]
    valid = [o for o in outcomes if o != OUTCOME_EXCLUDED]
    excluded = len(outcomes) - len(valid)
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
        "excluded": excluded,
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
_REASON_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (RETRY_REASON_CANCELLED, ("cancel",)),
    (RETRY_REASON_AUTH, ("auth", "401", "403", "permission", "forbidden", "token")),
    (RETRY_REASON_SLOT_BUSY, ("slot", "busy", "lease", "concurrency", "capacity")),
    (RETRY_REASON_TIMEOUT, ("timeout", "timed out", "deadline", "time out")),
    (RETRY_REASON_NETWORK, ("network", "connection", "connect", "dns", "socket", "unreachable")),
    (
        RETRY_REASON_PROVIDER_ERROR,
        ("provider", "rate limit", "ratelimit", "429", "500", "502", "503", "504", "overload", "api error"),
    ),
    (RETRY_REASON_MERGE_CONFLICT, ("conflict",)),
    (RETRY_REASON_TESTS_FAILED, ("test", "pytest", "assert")),
    (RETRY_REASON_VERIFY_FAILED, ("verify", "review")),
)


def classify_retry_reason(reason: Any) -> str:
    """Категория причины повтора: провайдер/слот/таймаут/сеть/.../unknown.

    Классификация детерминированная, по подстрокам в нижнем регистре; пустая
    или неизвестная причина -> ``unknown``. Сетевые и провайдерские сбои
    входят в ``RETRYABLE_REASONS``.
    """
    if reason is None:
        return RETRY_REASON_UNKNOWN
    text = str(reason).strip().lower()
    if not text:
        return RETRY_REASON_UNKNOWN
    for category, needles in _REASON_RULES:
        if any(needle in text for needle in needles):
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
    text = _unquote_git_path(raw.strip())
    if not text or text == "/dev/null":
        return None
    if "\t" in text:  # timestamp после пути в plain unified diff
        text = text.split("\t", 1)[0]
    if text.startswith(("a/", "b/")):
        text = text[2:]
    return text or None


def _entry_paths(entry: Mapping[str, Any]) -> tuple[str | None, str | None]:
    return entry.get("old"), entry.get("new")


def parse_patch_stats(diff: str | None) -> dict[str, Any]:
    """Статистика unified diff: additions/deletions/files и regression_files.

    ``regression_files`` — уникальные СТАРЫЕ пути, кроме ``/dev/null``: файлы,
    которые существовали до патча и были изменены/удалены/переименованы-из.
    Новые файлы в регрессию не попадают по определению. Добавления и удаления
    считаются только по строкам содержимого (заголовки ``---``/``+++`` не в счёт).
    """
    lines = str(diff or "").splitlines()
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    in_hunk = False
    additions = 0
    deletions = 0

    def start_entry() -> dict[str, Any]:
        entry: dict[str, Any] = {"old": None, "new": None}
        entries.append(entry)
        return entry

    index = 0
    while index < len(lines):
        line = lines[index]
        next_line = lines[index + 1] if index + 1 < len(lines) else ""
        if line.startswith("diff --git "):
            current = start_entry()
            in_hunk = False
            header = line[len("diff --git ") :]
            match = re.match(r"^a/(.*?) b/(.*)$", header)
            if match:
                current["old"] = _clean_diff_path(match.group(1))
                current["new"] = _clean_diff_path(match.group(2))
        elif line.startswith("@@"):
            in_hunk = True
        elif line.startswith("--- ") and (
            not in_hunk
            or (
                next_line.startswith("+++ ")
                # Внутри хунка заголовок опознаём по a//b//dev/null: строка
                # содержимого «-- x» + «++ y» не должна притвориться парой
                # «--- x»/«+++ y».
                and (
                    line[4:].strip().startswith(("a/", "/dev/null", '"a/'))
                    or next_line[4:].strip().startswith(("b/", "/dev/null", '"b/'))
                )
            )
        ):
            if in_hunk:  # plain unified diff без diff --git: новый файл
                current = start_entry()
                in_hunk = False
            if current is None:
                current = start_entry()
            current["old"] = _clean_diff_path(line[4:])
        elif line.startswith("+++ ") and not in_hunk:
            if current is None:
                current = start_entry()
            current["new"] = _clean_diff_path(line[4:])
        elif line.startswith("rename from ") and not in_hunk:
            if current is None:
                current = start_entry()
            current["old"] = _clean_diff_path(line[len("rename from ") :])
        elif line.startswith("rename to ") and not in_hunk:
            if current is None:
                current = start_entry()
            current["new"] = _clean_diff_path(line[len("rename to ") :])
        elif line.startswith("new file mode") and not in_hunk:
            if current is not None:
                current["old"] = None
        elif line.startswith("deleted file mode") and not in_hunk:
            if current is not None:
                current["new"] = None
        elif in_hunk and line.startswith("+"):
            # Внутри хунка «+++»/«---» — это строки содержимого, а не заголовки.
            additions += 1
        elif in_hunk and line.startswith("-"):
            deletions += 1
        index += 1

    paths: set[str] = set()
    regression: set[str] = set()
    for entry in entries:
        old, new = _entry_paths(entry)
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
