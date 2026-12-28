#!/usr/bin/env python3
"""Dependency gate ``Depends-on``: порядок выполнения issue по телу задачи.

Маркер живёт только в теле issue, отдельными строками::

    Depends-on: #294
    Depends-on: #294, #296
    Depends-on: owner/repo#30

Правила (спека):
  * регистронезависимо; несколько строк складываются; список — AND
    (все зависимости должны быть выполнены);
  * ref внутри fenced-блоков (``` / ~~~) и HTML-комментариев
    (``<!-- ... -->``, в т.ч. многострочных) игнорируется;
  * malformed ref (``294``, ``#0``, ``owner#1``, URL, пустой список
    после маркера) — это invalid, а НЕ «нет зависимости»;
  * зависимость выполнена только когда issue закрыт И несёт лейбл
    ``harness:done``;
  * циклы и self-dependency в транзитивном графе — invalid;
  * ошибка GitHub API — fail-closed: статус ``error``, а не «выполнено»;
  * глубина и размер графа ограничены (``max_depth`` / ``max_nodes``):
    превышение — invalid, графу нельзя расти без bound'а.

Транзитивные зависимости проверяются DFS'ом (нужны для циклов; узел,
который сам неdone, помечается pending независимо от глубины).
``DependencyChecker`` держит per-process (на инстанс) кэш payload'ов:
в dispatch-прогоне десять задач на одну зависимость читают её один раз.
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import GitHubError, HarnessError  # noqa: E402

DEFAULT_MAX_DEPTH = 10
DEFAULT_MAX_NODES = 50

DONE_LABEL = "harness:done"

_MARKER_RE = re.compile(
    r"^\s*(?:[-*+>]\s*)?Depends-on\s*:\s*(.*?)\s*$", re.IGNORECASE
)
_LOCAL_REF_RE = re.compile(r"#(\d+)")
_CROSS_REF_RE = re.compile(
    r"([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)/([A-Za-z0-9._-]+)#(\d+)"
)
_TOKEN_SPLIT_RE = re.compile(r"[\s,]+")


@dataclass(frozen=True)
class DepRef:
    """Одна зависимость: issue ``number`` в репозитории ``repo``."""

    repo: str
    number: int

    def __str__(self) -> str:
        return f"{self.repo}#{self.number}"


@dataclass
class DepParseResult:
    """Итог парсинга тела: валидные refs + malformed токены.

    ``invalid`` непуст ⇔ в теле был маркер с битым ref'ом — это invalid,
    а не отсутствие зависимостей. Итерируемость (``refs, invalid = ...``)
    оставлена для удобной распаковки в вызывающем коде.
    """

    refs: list[DepRef] = field(default_factory=list)
    invalid: list[str] = field(default_factory=list)

    def __iter__(self):  # type: ignore[no-untyped-def]
        yield self.refs
        yield self.invalid

    def __bool__(self) -> bool:
        return bool(self.refs or self.invalid)


@dataclass
class DepStatus:
    """Результат проверки зависимостей одного issue.

    ``state``:
      * ``"ok"`` — зависимостей нет или все выполнены;
      * ``"pending"`` — есть невыполненные (открыты или закрыты без
        ``harness:done``);
      * ``"invalid"`` — malformed ref / self / цикл / PR вместо issue /
        превышен cap глубины или числа узлов: задача невалидна как есть;
      * ``"error"`` — GitHub API не отдал нужные issue (fail-closed).
    Приоритет при нескольких проблемах: invalid > error > pending > ok.
    """

    state: str = "ok"
    refs: list[DepRef] = field(default_factory=list)
    pending: list[DepRef] = field(default_factory=list)
    invalid: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.state == "ok"

    @property
    def satisfied(self) -> bool:
        return self.state == "ok"

    @property
    def blocking(self) -> bool:
        return self.state != "ok"

    def detail(self) -> str:
        """Человекочитаемая одна строка для progress/комментария."""
        parts: list[str] = []
        if self.pending:
            parts.append(
                "ожидаются: " + ", ".join(str(ref) for ref in self.pending)
            )
        if self.invalid:
            parts.append("invalid Depends-on: " + "; ".join(self.invalid))
        if self.errors:
            parts.append("ошибка API: " + "; ".join(self.errors))
        if self.warnings:
            parts.append("предупреждения: " + "; ".join(self.warnings))
        if self.state == "ok":
            return "все зависимости выполнены" if self.refs else "нет Depends-on"
        if not parts:
            return f"Depends-on: {self.state}"
        return "; ".join(parts)

    def __str__(self) -> str:
        return self.detail()


def _visible_lines(body: str) -> list[str]:
    """Строки тела без fenced-блоков и HTML-комментариев.

    Состояние (fence/комментарий) ведётся по строкам построчно: fence
    внутри комментария не открывается, комментарий внутри fence — не
    комментарий (строка и так игнорируется).
    """
    out: list[str] = []
    fence_char: str | None = None
    in_comment = False
    for raw_line in str(body or "").splitlines():
        if fence_char is not None:
            if raw_line.lstrip().startswith(fence_char * 3):
                fence_char = None
            continue
        visible = ""
        pos = 0
        line = raw_line
        while pos < len(line):
            if in_comment:
                end = line.find("-->", pos)
                if end < 0:
                    pos = len(line)
                    break
                in_comment = False
                pos = end + 3
                continue
            start = line.find("<!--", pos)
            if start < 0:
                visible += line[pos:]
                break
            visible += line[pos:start]
            in_comment = True
            pos = start + 4
        stripped = visible.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            fence_char = stripped[0]
            continue
        out.append(visible)
    return out


def _normalize_repo(repo: str) -> str:
    return str(repo or "").strip().strip("/").lower()


def _valid_repo_name(owner: str, name: str) -> bool:
    if not owner or not name or name in {".", ".."}:
        return False
    return True


def _ref_number(raw: str) -> int | None:
    """Номер из ref'а или None, если int его не осилит.

    Тело issue приходит извне, а Python ограничивает перевод строки в int
    (``sys.int_info.default_max_str_digits``, 4300 цифр): огромный номер
    должен стать malformed-токеном (invalid), а не трейсбеком парсера.
    """
    try:
        return int(raw)
    except ValueError:
        return None


def parse_depends_on(body: str | None, default_repo: str) -> DepParseResult:
    """Разобрать маркеры ``Depends-on:`` из тела issue.

    ``default_repo`` — ``owner/repo`` для локальных refs вида ``#N``.
    Возвращает валидные refs (дедупликация с сохранением порядка) и
    список malformed токенов. Маркер с пустым списком — invalid.
    """
    refs: list[DepRef] = []
    seen: set[DepRef] = set()
    invalid: list[str] = []
    default_normalized = _normalize_repo(default_repo)

    for line in _visible_lines(body or ""):
        match = _MARKER_RE.match(line)
        if not match:
            continue
        remainder = match.group(1).strip()
        tokens = [tok for tok in _TOKEN_SPLIT_RE.split(remainder) if tok]
        if not tokens:
            invalid.append("Depends-on: (пустой список)")
            continue
        for token in tokens:
            cleaned = token.strip("`\"'()[]<>")
            local = _LOCAL_REF_RE.fullmatch(cleaned)
            if local:
                number = _ref_number(local.group(1))
                if number is None or number <= 0 or not default_normalized:
                    invalid.append(token)
                    continue
                ref = DepRef(repo=default_normalized, number=number)
                if ref not in seen:
                    seen.add(ref)
                    refs.append(ref)
                continue
            cross = _CROSS_REF_RE.fullmatch(cleaned)
            if cross:
                owner, name, number_raw = cross.group(1), cross.group(2), cross.group(3)
                number = _ref_number(number_raw)
                if number is None or number <= 0 or not _valid_repo_name(owner, name):
                    invalid.append(token)
                    continue
                ref = DepRef(
                    repo=_normalize_repo(f"{owner}/{name}"), number=number
                )
                if ref not in seen:
                    seen.add(ref)
                    refs.append(ref)
                continue
            invalid.append(token)
    return DepParseResult(refs=refs, invalid=invalid)


def _issue_labels(payload: dict[str, Any]) -> set[str]:
    labels: set[str] = set()
    for label in payload.get("labels") or []:
        if isinstance(label, dict):
            name = str(label.get("name") or "")
        else:
            name = str(label or "")
        if name:
            labels.add(name)
    return labels


def _is_done(payload: dict[str, Any]) -> bool:
    """Выполнена только закрытая issue с ``harness:done``."""
    return (
        str(payload.get("state") or "").strip().lower() == "closed"
        and DONE_LABEL in _issue_labels(payload)
    )


class DependencyChecker:
    """DFS-проверка графа ``Depends-on`` с per-process кэшем payload'ов."""

    def __init__(
        self,
        api: Any,
        *,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_nodes: int = DEFAULT_MAX_NODES,
        cache: dict[tuple[str, int], dict[str, Any]] | None = None,
    ) -> None:
        self._api = api
        self.max_depth = max(0, int(max_depth))
        self.max_nodes = max(1, int(max_nodes))
        self._cache: dict[tuple[str, int], dict[str, Any]] = (
            cache if cache is not None else {}
        )

    def clear_cache(self) -> None:
        """Сбросить кэш: следующий ``check`` перечитает issue из API."""
        self._cache.clear()

    def _fetch(self, ref: DepRef) -> dict[str, Any]:
        key = (ref.repo, ref.number)
        if key in self._cache:
            return self._cache[key]
        get_issue = getattr(self._api, "get_issue", None)
        if callable(get_issue):
            payload = get_issue(ref.repo, ref.number)
        else:
            payload = self._api.get(f"/repos/{ref.repo}/issues/{ref.number}")
        if not isinstance(payload, dict):
            raise HarnessError(
                f"unexpected issue payload for {ref}: {type(payload).__name__}"
            )
        self._cache[key] = payload
        return payload

    def check(
        self,
        repo: str,
        number: int,
        body: str | None,
        *,
        tolerate_cross_repo_errors: bool = False,
    ) -> DepStatus:
        """Проверить зависимости issue ``repo#number`` с телом ``body``.

        ``tolerate_cross_repo_errors`` (publish-путь): только 404 по
        зависимости из ДРУГОГО репозитория не блокирует (токен publish
        может не иметь доступа к чужому репо и GitHub маскирует это под
        404; dispatch такую зависимость уже отсеял своим fail-closed).
        Любая другая ошибка кросс-репо (5xx, 403, сеть, неожиданное
        исключение) — fail-closed ``error``: состояние зависимости не
        доказано, merge при недоказанной зависимости запрещён. Pending
        кросс-репо зависимости и ошибки same-repo блокируют как обычно.
        """
        root_repo = _normalize_repo(repo)
        root = DepRef(repo=root_repo, number=int(number))
        parsed = parse_depends_on(body, root_repo)
        status = DepStatus(refs=list(parsed.refs), invalid=list(parsed.invalid))
        if parsed.invalid:
            status.state = "invalid"
            # Malformed ref уже делает задачу невалидной; граф дальше не
            # ходим — но refs выше уже собраны для диагностики.
            return status
        if not parsed.refs:
            return status

        visited: set[DepRef] = set()
        stack: list[DepRef] = [root]
        on_stack: set[DepRef] = {root}

        def visit(ref: DepRef, depth: int) -> None:
            if ref == root:
                msg = f"self-dependency: {ref}"
                if msg not in status.invalid:
                    status.invalid.append(msg)
                return
            if ref in on_stack:
                cycle = " -> ".join(str(item) for item in [*stack, ref])
                msg = f"dependency cycle: {cycle}"
                if msg not in status.invalid:
                    status.invalid.append(msg)
                return
            if depth > self.max_depth:
                msg = (
                    f"превышена глубина Depends-on ({self.max_depth}): {ref}"
                )
                if msg not in status.invalid:
                    status.invalid.append(msg)
                return
            if ref in visited:
                return
            if len(visited) + 1 > self.max_nodes:
                msg = f"превышено число узлов Depends-on ({self.max_nodes})"
                if msg not in status.invalid:
                    status.invalid.append(msg)
                return
            visited.add(ref)
            try:
                payload = self._fetch(ref)
            except (GitHubError, HarnessError, Exception) as exc:  # noqa: BLE001
                # Unexpected-исключения моков/API не должны превращаться
                # в «выполнено»: fail-closed в errors.
                if isinstance(exc, (GitHubError, HarnessError)):
                    text = f"{ref}: {exc}"
                else:
                    text = f"{ref}: {type(exc).__name__}: {exc}"
                if (
                    tolerate_cross_repo_errors
                    and ref.repo != root_repo
                    and isinstance(exc, GitHubError)
                    and getattr(exc, "status", None) == 404
                ):
                    if text not in status.warnings:
                        status.warnings.append(text)
                elif text not in status.errors:
                    status.errors.append(text)
                return
            if isinstance(payload, dict) and payload.get("pull_request"):
                msg = f"{ref}: не issue, а pull request"
                if msg not in status.invalid:
                    status.invalid.append(msg)
                return
            if not _is_done(payload):
                if ref not in status.pending:
                    status.pending.append(ref)
            child_body = str(payload.get("body") or "")
            child_parsed = parse_depends_on(child_body, ref.repo)
            for bad in child_parsed.invalid:
                msg = f"{ref} Depends-on: {bad}"
                if msg not in status.invalid:
                    status.invalid.append(msg)
            stack.append(ref)
            on_stack.add(ref)
            try:
                for child in child_parsed.refs:
                    visit(child, depth + 1)
            finally:
                stack.pop()
                on_stack.discard(ref)

        for direct in parsed.refs:
            visit(direct, 1)

        if status.invalid:
            status.state = "invalid"
        elif status.errors:
            status.state = "error"
        elif status.pending:
            status.state = "pending"
        else:
            status.state = "ok"
        return status

    # Удобные алиасы для вызывающего кода.
    def check_issue(self, issue: dict[str, Any], default_repo: str) -> DepStatus:
        number = int(issue.get("number") or 0)
        return self.check(default_repo, number, str(issue.get("body") or ""))

    evaluate = check
    status_for = check


def dep_status_detail(status: DepStatus, *, limit: int = 250) -> str:
    """Короткая строка статуса для progress (обрезана под поля progress)."""
    text = status.detail()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


__all__ = [
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_NODES",
    "DONE_LABEL",
    "DependencyChecker",
    "DepRef",
    "DepStatus",
    "DepParseResult",
    "parse_depends_on",
    "dep_status_detail",
]
