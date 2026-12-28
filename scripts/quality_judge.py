#!/usr/bin/env python3
"""Слепой pairwise-судья для A/B: промпт, строгий разбор и двойной порядок.

Судья сравнивает два патча к одному issue по рубрике correctness/scope/tests
(0..5) и выносит verdict A/B/tie. Сравнение слепое: в промпт не попадают имена
веток, SHA, модели и любые метаданные рук.

Чтобы порядок не влиял на вердикт, пара судится дважды: сначала в
детерминированном порядке sha256 патчей, затем в обратном. Вердикты
маппятся обратно на исходные A/B; согласие порядков и есть
``order_agreement``. Расхождение -> ``tie`` (честное «не определились»).

Вызов модели инжектируется (``llm``) и ограничен бюджетом
``MAX_CALLS``/``MAX_TOKENS``/``MAX_USD``. Любая ошибка LLM, невалидный JSON или
исчерпанный бюджет -> ``None`` (fail-open): судья не блокирует конвейер и не
делает ретрай-цикл.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping
from typing import Any

# Бюджет одного judge_pair: не больше 6 вызовов, 120k токенов и $0.50.
MAX_CALLS = 6
MAX_TOKENS = 120_000
MAX_USD = 0.50

# Ограничения промпта: issue и каждый патч (в символах).
ISSUE_LIMIT = 8000
PATCH_LIMIT = 20000

RUBRIC: tuple[str, ...] = ("correctness", "scope", "tests")
SCORE_MIN = 0
SCORE_MAX = 5
VERDICTS: tuple[str, ...] = ("A", "B", "tie")


# ------------------------------------------------------------------- prompt
def _clip(text: Any, limit: int) -> str:
    """Обрезать до limit символов, оставив маркер с числом выброшенных.

    Результат никогда не длиннее ``limit``: если маркер не помещается,
    отдаётся короткий индикатор; счётчик в маркере считает ровно
    выброшенные символы (``len(value) - keep``), а не ``len(value) - limit``.
    """
    value = "" if text is None else str(text)
    limit = max(0, int(limit))
    if len(value) <= limit:
        return value
    if limit == 0:
        return ""
    keep = limit
    marker = ""
    for _ in range(8):
        marker = f"\n…[обрезано {len(value) - keep} символов]"
        next_keep = max(0, limit - len(marker))
        if next_keep == keep:
            break
        keep = next_keep
    if keep + len(marker) <= limit:
        return value[:keep] + marker
    # Маркер не влезает: keep == 0, значит выброшено всё содержимое.
    compact = f"…[{len(value)}]"
    if len(compact) <= limit:
        return compact
    return "…"[:limit]


def _issue_text(issue: Any) -> str:
    """Текст issue: из dict берём body/text/title, иначе JSON или строку."""
    if isinstance(issue, Mapping):
        for key in ("body", "text", "title"):
            if issue.get(key):
                return str(issue[key])
        return json.dumps(dict(issue), ensure_ascii=False, sort_keys=True)
    return "" if issue is None else str(issue)


def build_prompt(issue: Any, patch_a: Any, patch_b: Any) -> str:
    """Детерминированный слепой промпт pairwise-судьи.

    Issue обрезается до ``ISSUE_LIMIT``, каждый патч — до ``PATCH_LIMIT``
    символов (маркер обрезки входит в лимит). Никаких SHA/веток/моделей.
    """
    issue_text = _clip(_issue_text(issue), ISSUE_LIMIT)
    a_text = _clip(patch_a, PATCH_LIMIT)
    b_text = _clip(patch_b, PATCH_LIMIT)
    return (
        "Ты независимый ревьюер. Сравни два патча, сделанных по одному issue.\n"
        "Сравнение слепое: не угадывай автора, модель или ветку и не отдавай\n"
        "предпочтение из-за порядка A/B. Оценивай только содержимое.\n\n"
        f"<issue>\n{issue_text}\n</issue>\n\n"
        f'<patch label="A">\n{a_text}\n</patch>\n\n'
        f'<patch label="B">\n{b_text}\n</patch>\n\n'
        "Рубрика для каждого патча, каждое 0..5 (5 — лучший результат):\n"
        "- correctness: решает ли патч задачу из issue и не ломает ли поведение;\n"
        "- scope: правка минимальна и по делу, без лишних файлов и рефакторинга;\n"
        "- tests: есть ли проверки на новое поведение и покрыты ли края.\n\n"
        "Верни ТОЛЬКО строгий JSON без текста вокруг:\n"
        '{"verdict": "A" | "B" | "tie",\n'
        ' "scores": {"A": {"correctness": 0-5, "scope": 0-5, "tests": 0-5},\n'
        '            "B": {"correctness": 0-5, "scope": 0-5, "tests": 0-5}},\n'
        ' "reasons": "кратко: почему такой verdict"}\n'
    )


# -------------------------------------------------------------------- parse
def parse_judge(raw: Any) -> dict[str, Any] | None:
    """Строгий разбор ответа судьи; невалид -> None.

    Требуется JSON-объект (или уже разобранный dict) ровно такой формы::

        {"verdict": "A"|"B"|"tie",
         "scores": {"A": {"correctness": 0..5, "scope": 0..5, "tests": 0..5},
                    "B": {...}},
         "reasons": "строка"}

    Оценки — целые в 0..5 (bool/float/строка не принимаются), verdict
    нормализуется по регистру. Лишние ключи игнорируются, но отсутствие или
    неверный тип обязательных полей -> None (без догадок). ``reasons``
    необязателен (по умолчанию пустая строка), но если он есть — только строка.
    """
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        data: Any = raw
    else:
        text = str(raw).strip()
        if not text:
            return None
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return None
    if not isinstance(data, Mapping):
        return None

    verdict_raw = data.get("verdict")
    if not isinstance(verdict_raw, str):
        return None
    verdict_text = verdict_raw.strip()
    if verdict_text.lower() == "tie":
        verdict = "tie"
    elif verdict_text.upper() in ("A", "B"):
        verdict = verdict_text.upper()
    else:
        return None

    scores = data.get("scores")
    if not isinstance(scores, Mapping):
        return None
    parsed_scores: dict[str, dict[str, int]] = {}
    for side in ("A", "B"):
        side_scores = scores.get(side)
        if not isinstance(side_scores, Mapping):
            return None
        parsed_side: dict[str, int] = {}
        for dimension in RUBRIC:
            value = side_scores.get(dimension)
            if isinstance(value, bool) or not isinstance(value, int):
                return None
            if not SCORE_MIN <= value <= SCORE_MAX:
                return None
            parsed_side[dimension] = value
        parsed_scores[side] = parsed_side

    reasons = data.get("reasons", "")
    if reasons is None:
        reasons = ""
    if not isinstance(reasons, str):
        return None
    return {"verdict": verdict, "scores": parsed_scores, "reasons": reasons}


# ----------------------------------------------------------- order handling
def sha256_order(patch_a: Any, patch_b: Any) -> tuple[str, str]:
    """Детерминированный порядок предъявления: меньший sha256 первым.

    Возвращает метки в порядке предъявления, например ``("B", "A")``.
    Равные хэши (одинаковые патчи) -> ``("A", "B")``.
    """
    hash_a = hashlib.sha256(str(patch_a or "").encode("utf-8")).hexdigest()
    hash_b = hashlib.sha256(str(patch_b or "").encode("utf-8")).hexdigest()
    return ("A", "B") if hash_a <= hash_b else ("B", "A")


def _swap_verdict(verdict: str) -> str:
    return {"A": "B", "B": "A"}.get(verdict, verdict)


def _map_result(
    result: Mapping[str, Any] | None, presentation: tuple[str, str]
) -> dict[str, Any] | None:
    """Вердикт и оценки из порядка предъявления обратно в исходные A/B."""
    if not isinstance(result, Mapping):
        return None
    verdict = result.get("verdict")
    if verdict not in VERDICTS:
        return None
    scores = result.get("scores")
    mapped_scores: Any = scores
    if presentation == ("A", "B"):
        mapped_verdict = verdict
    else:
        mapped_verdict = _swap_verdict(verdict)
        if isinstance(scores, Mapping) and "A" in scores and "B" in scores:
            mapped_scores = {"A": scores["B"], "B": scores["A"]}
    return {
        "verdict": mapped_verdict,
        "scores": mapped_scores,
        "reasons": result.get("reasons", ""),
    }


def aggregate_orders(
    patch_a: Any,
    patch_b: Any,
    first: Mapping[str, Any] | None,
    second: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Свести два вердикта (sha256-порядок и обратный) к одному.

    ``first`` — результат в ``sha256_order``, ``second`` — в обратном порядке.
    Оба маппятся обратно на исходные A/B. ``order_agreement`` истинно, только
    если оба порядка дали один и тот же вердикт; тогда он и возвращается,
    иначе честный ``tie``.
    """
    order = sha256_order(patch_a, patch_b)
    reverse = (order[1], order[0])
    mapped_first = _map_result(first, order)
    mapped_second = _map_result(second, reverse)
    agreement = bool(
        mapped_first is not None
        and mapped_second is not None
        and mapped_first["verdict"] == mapped_second["verdict"]
    )
    return {
        "order": list(order),
        "order_agreement": agreement,
        "verdict": mapped_first["verdict"] if agreement else "tie",
        "first": mapped_first,
        "second": mapped_second,
    }


# ------------------------------------------------------------------- budget
class _Budget:
    """Счётчик вызовов/токенов/долларов одного judge_pair."""

    def __init__(self, max_calls: int, max_tokens: int, max_usd: float) -> None:
        self.max_calls = int(max_calls)
        self.max_tokens = int(max_tokens)
        self.max_usd = float(max_usd)
        self.calls = 0
        self.tokens = 0
        self.usd = 0.0

    def can_call(self) -> bool:
        return (
            self.calls < self.max_calls
            and self.tokens < self.max_tokens
            and self.usd < self.max_usd
        )

    def record(self, *, tokens: int, usd: float) -> bool:
        """Учесть вызов; False — бюджет превышен или расход невалиден.

        Нечисловые/неконечные (NaN/Inf) расходы отклоняются до преобразования:
        fail-open контракт судьи не должен превращаться в исключение.
        """
        if isinstance(tokens, bool) or not isinstance(tokens, (int, float)):
            return False
        if isinstance(tokens, float) and not math.isfinite(tokens):
            return False
        if isinstance(usd, bool) or not isinstance(usd, (int, float)):
            return False
        try:
            usd_number = float(usd)
        except (OverflowError, ValueError):
            return False
        if not math.isfinite(usd_number):
            return False
        self.calls += 1
        self.tokens += max(0, int(tokens))
        self.usd += max(0.0, usd_number)
        return (
            self.calls <= self.max_calls
            and self.tokens <= self.max_tokens
            and self.usd <= self.max_usd
        )


# -------------------------------------------------------------- llm plumbing
def _response_text(raw: Any) -> str:
    """Текст ответа LLM из строки или обёртки dict (text/content/choices)."""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, Mapping):
        for key in ("text", "content", "output", "answer"):
            value = raw.get(key)
            if isinstance(value, str):
                return value
        choices = raw.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
            message = choices[0].get("message")
            if isinstance(message, Mapping) and isinstance(message.get("content"), str):
                return message["content"]
            # Legacy completions: choices[0].text без message.
            legacy = choices[0].get("text")
            if isinstance(legacy, str):
                return legacy
    return ""


def _response_usage(raw: Any, prompt: str, text: str) -> tuple[int, float] | None:
    """(токены, доллары) ответа: из usage/cost_usd, иначе оценка по символам.

    Нечисловые значения игнорируются (оценка по символам / $0), а вот
    неконечные числа (NaN/Inf) — невалидный расход: ``None`` (fail-open).
    """
    tokens: Any = None
    usd: Any = None
    if isinstance(raw, Mapping):
        usage = raw.get("usage")
        if isinstance(usage, Mapping):
            tokens = usage.get("total_tokens")
            if tokens is None:
                prompt_tokens = usage.get("prompt_tokens")
                completion_tokens = usage.get("completion_tokens")
                if isinstance(prompt_tokens, (int, float)) and isinstance(
                    completion_tokens, (int, float)
                ):
                    try:
                        tokens = prompt_tokens + completion_tokens
                    except (OverflowError, TypeError, ValueError):
                        # Смесь гигантского int (10**400) и float не
                        # складывается: невалидный расход -> fail-open None.
                        return None
            usd = usage.get("cost_usd")
        if raw.get("cost_usd") is not None:
            usd = raw.get("cost_usd")
        if raw.get("tokens") is not None:
            tokens = raw.get("tokens")
    if isinstance(tokens, bool) or not isinstance(tokens, (int, float)):
        # Грубая оценка: ~4 символа на токен; без прайса стоимость не выдумываем.
        tokens = (len(prompt) + len(text) + 3) // 4
    elif isinstance(tokens, float) and not math.isfinite(tokens):
        return None
    else:
        tokens = max(0, int(tokens))
    if isinstance(usd, bool) or not isinstance(usd, (int, float)):
        usd = 0.0
    else:
        try:
            usd = float(usd)
        except (OverflowError, ValueError):
            return None
        if not math.isfinite(usd):
            return None
        usd = max(0.0, usd)
    return tokens, usd


def judge_pair(
    issue: Any,
    patch_a: Any,
    patch_b: Any,
    *,
    llm: Callable[[str], Any],
    max_calls: int = MAX_CALLS,
    max_tokens: int = MAX_TOKENS,
    max_usd: float = MAX_USD,
) -> dict[str, Any] | None:
    """Слепо отсуждить пару в обоих порядках в рамках бюджета.

    ``llm(prompt)`` может вернуть строку или dict с ``text``/``content``,
    опциональными ``usage``/``cost_usd``. Один вызов на порядок, без ретраев:
    ошибка LLM, невалидный ответ или исчерпанный бюджет -> ``None``
    (fail-open). Успех -> результат ``aggregate_orders``.
    """
    if not callable(llm):
        return None
    order = sha256_order(patch_a, patch_b)
    reverse = (order[1], order[0])
    try:
        budget = _Budget(max_calls, max_tokens, max_usd)
    except (OverflowError, TypeError, ValueError):
        return None
    results: list[dict[str, Any]] = []
    for presentation in (order, reverse):
        if not budget.can_call():
            return None
        if presentation == ("A", "B"):
            prompt = build_prompt(issue, patch_a, patch_b)
        else:
            prompt = build_prompt(issue, patch_b, patch_a)
        try:
            raw = llm(prompt)
        except Exception:  # noqa: BLE001 — fail-open: судья не блокирует конвейер
            return None
        text = _response_text(raw)
        usage = _response_usage(raw, prompt, text)
        if usage is None:
            return None
        tokens, usd = usage
        if not budget.record(tokens=tokens, usd=usd):
            return None
        parsed = parse_judge(text if text else raw)
        if parsed is None:
            return None  # без ретрай-цикла: невалидный ответ не переспрашиваем
        results.append(parsed)
    return aggregate_orders(patch_a, patch_b, results[0], results[1])
