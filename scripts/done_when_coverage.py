#!/usr/bin/env python3
"""Сопоставить чек-лист issue «Done when» с выполненными проверками.

Это эвристический coverage-отчёт, а не доказательство выполнения критерия.
Пункт без распознанного вида проверки остаётся непокрытым. Пункт, требующий
production/live, считается частично покрытым, если видовая проверка была, но
отдельной deploy/live-проверки не было: например, локальный browser-smoke не
доказывает доступность страницы в production.

Ручной отчёт агента (transcript/answer/summary) — отдельный источник: пункт,
который агент проверил сам и зафиксировал в отчёте, получает статус
``manual`` («подтверждено отчётом агента») и не остаётся в «непокрытых».
Это не машинная проверка, поэтому подтверждение видно отдельной строкой.

Модуль использует только stdlib и не выполняет сетевых вызовов.
"""
from __future__ import annotations

import argparse
import errno
import json
import re
import sys
from pathlib import Path
from typing import Any

# Предел размера файла с телом issue (--issue-body-file): markdown-тело
# issue — единицы-десятки КБ, 4 МиБ с большим запасом. Выровнено с
# scripts.common.MAX_JSON_BYTES и publish/prepare.MAX_META_BYTES.
MAX_ISSUE_BODY_BYTES = 4 * 1024 * 1024


def _read_issue_body(path: Path) -> str:
    """Прочитать UTF-8 тело issue не больше MAX_ISSUE_BODY_BYTES (stat + cap+1).

    Файл больше лимита не читается целиком: OSError(errno.EFBIG) до open/read
    (вызывающий main маппит OSError в «Ошибка ввода» rc=2). Повторная проверка
    длины ловит гонку роста после stat.
    """
    size = path.stat().st_size
    if size > MAX_ISSUE_BODY_BYTES:
        raise OSError(
            errno.EFBIG,
            f"{path}: file too large ({size} bytes > {MAX_ISSUE_BODY_BYTES}; fail-closed)",
        )
    with path.open("rb") as fh:
        raw = fh.read(MAX_ISSUE_BODY_BYTES + 1)
    if len(raw) > MAX_ISSUE_BODY_BYTES:
        raise OSError(
            errno.EFBIG,
            f"{path}: file too large (> {MAX_ISSUE_BODY_BYTES} bytes; fail-closed)",
        )
    return raw.decode("utf-8")


CHECK_KINDS = (
    "typecheck",
    "unit",
    "build",
    "browser-smoke",
    "coverage",
    "lint",
    "deploy",
)
STATUS_LABELS = {
    "covered": "покрыто",
    "uncovered": "не покрыто",
    "partial": "частично",
    "manual": "подтверждено отчётом агента",
}

_ATX_HEADING_RE = re.compile(r"^[ ]{0,3}#{1,6}[ \t]+(.+?)[ \t]*$")
_DONE_WHEN_TITLE_RE = re.compile(
    r"^done(?:[ \t]+|[-_])[ \t]*when"
    r"(?:[ \t]*(?::|[-–—])[ \t]*.*)?$",
    re.IGNORECASE,
)
# Если секция «Done when» пустая (частая форма issue-шаблона harness), берём
# альтернативные секции с критериями — иначе отчёт был бы пустым именно там,
# где критерии есть, но названы иначе.
_ALT_CRITERIA_TITLE_RE = re.compile(
    r"^(?:критери(?:й|я|и|ев)|acceptance[ \t]+criteria|criteria)\b.*$",
    re.IGNORECASE,
)
_LIST_ITEM_RE = re.compile(
    r"^([ \t]*)(?:[-+*][ \t]+|\d+[.)][ \t]+)(?:\[([ xX])\][ \t]+)?(.*)$"
)
_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")

# Команды имеют приоритет над общими словами: «npm run build» означает build,
# даже если рядом в критерии встретилось другое ключевое слово.
_COMMAND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (kind, re.compile(pattern))
    for kind, pattern in (
        (
            "coverage",
            r"\b(?:npm|pnpm|yarn)\s+run\s+(?:test:coverage|test:cov|coverage)(?![\w:-])",
        ),
        (
            "unit",
            r"\b(?:npm|pnpm|yarn)\s+run\s+(?:test:coverage|test:unit|tests?|unit)(?![\w:-])",
        ),
        ("unit", r"\bnpm\s+test(?![\w:-])"),
        ("coverage", r"(?:--coverage\b|\bcoverage\s+(?:run|report|xml)\b)"),
        (
            "typecheck",
            r"\b(?:npm|pnpm|yarn)\s+run\s+(?:typecheck|type-check|check-types)(?![\w:-])",
        ),
        ("typecheck", r"\b(?:npx\s+(?:--no-install\s+)?)?tsc\b"),
        ("typecheck", r"\b(?:mypy|pyright)\b"),
        (
            "build",
            r"\b(?:npm|pnpm|yarn)\s+run\s+build(?::[\w-]+)?(?![\w-])",
        ),
        ("build", r"\b(?:vite|webpack)\s+build\b|\bmake\s+build\b"),
        (
            "browser-smoke",
            r"\b(?:playwright|cypress)\b|\bbrowser[\s_-]*smoke\b",
        ),
        (
            "browser-smoke",
            r"\b(?:npm|pnpm|yarn)\s+run\s+(?:e2e|test:e2e|browser-smoke)(?![\w:-])",
        ),
        (
            "lint",
            r"\b(?:npm|pnpm|yarn)\s+run\s+lint(?![\w:-])",
        ),
        ("lint", r"\b(?:eslint|stylelint|flake8|pylint|ruff\s+check)\b"),
        (
            "deploy",
            r"\b(?:npm|pnpm|yarn)\s+run\s+deploy(?![\w:-])",
        ),
        ("deploy", r"\b(?:vercel|netlify)\s+deploy\b|\bkubectl\s+apply\b"),
        ("unit", r"\b(?:vitest|jest|pytest)\b|\bpython\d?\s+-m\s+unittest\b"),
        ("unit", r"\b(?:go|cargo)\s+test\b"),
    )
)

_KEYWORD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (kind, re.compile(pattern))
    for kind, pattern in (
        ("browser-smoke", r"\bbrowser(?:[\s_-]*smoke)?\b|\bscreenshots?\b|\bui\b"),
        ("browser-smoke", r"\bpages?\b|\be2e\b|\bplaywright\b|\bcypress\b"),
        ("browser-smoke", r"\bбраузер\w*\b|\bскриншот\w*\b|\bстраниц\w*\b"),
        ("browser-smoke", r"\bинтерфейс\w*\b"),
        ("coverage", r"\bcoverage\b|\bпокрыти\w*\b|\bпокрыт\b"),
        ("typecheck", r"\btype[\s_-]*checks?\b|\btypes?\b|\btypescript\b"),
        ("typecheck", r"\bтипы?\b|\bтипизац\w*\b|\btsc\b"),
        ("lint", r"\blint(?:ing)?\b|\bлинт\w*\b|\beslint\b"),
        ("lint", r"\bстил(?:ь|я|ю|ем|и)\b|\bформатирован\w*\b"),
        ("build", r"\bbuild(?:s|ing)?\b|\bсборк\w*\b|\bсобра\w*\b"),
        ("unit", r"\bunit(?:[\s_-]*tests?)?\b|\btests?(?![\w:-])"),
        ("unit", r"\bтест\w*\b|\bpytest\b|\bunittest\b"),
        ("deploy", r"\bdeploy(?:ment|ed|ing)?\b|\blive\b|\bprod(?:uction)?\b"),
        ("deploy", r"\bдепло\w*\b|\bпродакшн\w*\b|\bпрод(?:е|у|ом)?\b"),
        ("deploy", r"\bдоступ(?:ен|на|но|ны|а|у|ом)?\b"),
    )
)

# Сначала более предметные проверки: «UI-тест» — browser-smoke, а не unit;
# «покрытие unit-тестов» — coverage. Для production UI важен browser-smoke,
# а production-оговорка отдельно переводит результат в partial без deploy.
_KIND_PRIORITY = (
    "browser-smoke",
    "coverage",
    "typecheck",
    "lint",
    "build",
    "unit",
    "deploy",
)
_LIVE_SCOPE_RE = re.compile(
    r"\b(?:in|on|at|to)\s+(?:the\s+)?(?:prod|production|live)\b"
    r"|\b(?:в|во|на)\s+(?:прод(?:е|у|ом|акшн\w*)?|production|live)\b"
    r"|\b(?:production|live)\s+(?:url|site|environment)\b"
    r"|\bжив(?:ой|ом|ая|ую)\s+(?:сайт|url|сред\w*)"
)
# Флаги исключения путей не являются проверкой: `--exclude-dir=coverage`
# в secret-scan не делает команду coverage-проверкой.
_PATH_FLAGS_RE = re.compile(r"--(?:exclude(?:-dir)?|ignore(?:-path)?)=[^\s'\"]+")

# Идентификатор критерия для ручного подтверждения: путь/файл с расширением
# (public/favicon.svg, dist/index.html). Команды (`npm run typecheck`) — это
# зона автоматических проверок: по отчёту агента их не подтверждаем.
_FILE_TOKEN_RE = re.compile(r"(?:[\w.\-]+/)*[\w.\-]+\.[A-Za-z][A-Za-z0-9]{1,9}")
# Отрицание в строке отчёта: «не создан», «missing». Такая строка критерий
# не подтверждает — иначе «не сделано» считалось бы «проверено».
_MANUAL_NEGATION_RE = re.compile(
    r"(?:не\s+(?:создан|создана|сделано|сделан|выполнен|выполнена|проверен|"
    r"проверена|работает|готов|заверш[её]н|добавлен|найден|работал|появил)"
    r"|не\s+удалось|не\s+успел|не\s+заверш|отсутствует|нет\s+файла"
    r"|\bnot\s+(?:created|done|added|implemented|verified|present|found)\b"
    r"|\bmissing\b|\bfailed\b|\btodo\b)",
    re.IGNORECASE,
)
# Чем подтверждён пункт, если его закрыл не автоматический verify, а отчёт агента.
MANUAL_EVIDENCE_LABEL = "отчёт агента (ручная проверка)"


def _normalize(text: str) -> str:
    """Привести текст к виду, удобному для keyword/командных эвристик."""
    return str(text).casefold().replace("ё", "е")


def _is_done_when_title(title: str) -> bool:
    """Распознать Done when, Done-when и варианты с двоеточием/тире."""
    title = re.sub(r"[ \t]+#+[ \t]*$", "", title.strip())
    return bool(_DONE_WHEN_TITLE_RE.fullmatch(title))


def _is_alt_criteria_title(title: str) -> bool:
    """Альтернативная секция с критериями («Критерий готовности» и т.п.)."""
    title = re.sub(r"[ \t]+#+[ \t]*$", "", title.strip())
    return bool(_ALT_CRITERIA_TITLE_RE.fullmatch(title))


def _matching_kinds(text: str, patterns: tuple[tuple[str, re.Pattern[str]], ...]) -> set[str]:
    """Вернуть все виды, для которых сработало хотя бы одно правило."""
    normalized = _normalize(text)
    return {kind for kind, pattern in patterns if pattern.search(normalized)}


def _check_kinds(check: str) -> set[str]:
    """Виды выполненной проверки; unit-coverage закрывает сразу два вида."""
    cleaned = _PATH_FLAGS_RE.sub(" ", str(check))
    return _matching_kinds(cleaned, _COMMAND_PATTERNS) | _matching_kinds(
        cleaned, _KEYWORD_PATTERNS
    )


def _requires_live(item_text: str) -> bool:
    """Явно ли критерий относится к production/live, а не к production build."""
    return bool(_LIVE_SCOPE_RE.search(_normalize(item_text)))


def parse_done_when(issue_body: str) -> list[dict[str, Any]]:
    """Разобрать пункты секции Done when из markdown-тела issue.

    Возвращаются словари ``text`` и ``checked`` (True/False, либо None для
    пункта без checkbox). Вложенные markdown-буллеты — самостоятельные пункты;
    продолжение строки с отступом минимум два пробела присоединяется к последнему
    пункту. Секция заканчивается следующим ATX-заголовком. Отсутствие секции —
    штатный случай, возвращается пустой список.

    Формы пунктов:
    - маркированный список («- [ ]», «- », «* »);
    - нумерованный список («1. », «2) »);
    - **свободный текст** — если в секции нет списка, каждая непустая строка
      считается отдельным критерием. Это форма, которую даёт issue-шаблон
      harness («Done when» — textarea), и без фолбэка отчёт был бы пустым
      именно в самом частом случае.
    """
    items = _section_items(str(issue_body or ""), _is_done_when_title)
    if items:
        return items
    # Секция «Done when» пуста или её нет — берём первую альтернативную
    # секцию с критериями («Критерий готовности», «Acceptance criteria»).
    return _section_items(str(issue_body or ""), _is_alt_criteria_title)


def _section_items(
    body: str,
    title_match: Any,
) -> list[dict[str, Any]]:
    """Вытащить пункты одной секции markdown по предикату заголовка."""
    items: list[dict[str, Any]] = []
    plain_lines: list[str] = []
    active = False
    current: dict[str, Any] | None = None
    fence: tuple[str, int] | None = None

    for line in body.splitlines():
        fence_match = _FENCE_RE.match(line)
        if fence is not None:
            if fence_match:
                marker = fence_match.group(1)
                if (
                    marker[0] == fence[0]
                    and len(marker) >= fence[1]
                    and not fence_match.group(2).strip()
                ):
                    fence = None
            continue
        if fence_match:
            marker = fence_match.group(1)
            fence = (marker[0], len(marker))
            continue

        heading = _ATX_HEADING_RE.match(line)
        if heading:
            if active:
                break
            if title_match(heading.group(1)):
                active = True
                current = None
            continue
        if not active:
            # Допускаем секцию без markdown-#, например «Done when:».
            if title_match(line.strip()):
                active = True
                current = None
            continue

        item_match = _LIST_ITEM_RE.match(line)
        if item_match:
            text = item_match.group(3).strip()
            if not text:
                current = None
                continue
            checkbox = item_match.group(2)
            current = {
                "text": text,
                "checked": None if checkbox is None else checkbox.casefold() == "x",
            }
            items.append(current)
            continue

        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" \t"))
        if current is not None and len(line[:indent].expandtabs(4)) >= 2:
            continuation = line.strip()
            if continuation:
                current["text"] = f"{current['text']} {continuation}"
            continue
        current = None
        text = line.strip()
        # Служебные строки (горизонтальная линия, HTML-комментарий) — не критерии.
        if text in {"-", "--", "---", "***", "___"} or text.startswith("<!--"):
            continue
        plain_lines.append(text)

    if not items and plain_lines:
        # Свободный текст в секции — каждая непустая строка считается
        # критерием (форма issue-шаблона harness).
        items = [{"text": text, "checked": None} for text in plain_lines]

    return items


def match_check(item_text: str) -> str | None:
    """Определить наиболее подходящий вид проверки по тексту критерия.

    Явная команда имеет приоритет над ключевыми словами. Если правило не
    сработало, возвращается None: неизвестный критерий нельзя считать покрытым
    случайной проверкой.
    """
    kinds = _matching_kinds(item_text, _COMMAND_PATTERNS)
    if not kinds:
        kinds = _matching_kinds(item_text, _KEYWORD_PATTERNS)
    return next((kind for kind in _KIND_PRIORITY if kind in kinds), None)


def check_covers(check_kind: str, item_text: str) -> bool:
    """Проверить, относится ли выполненная проверка к виду критерия.

    ``check_kind`` может быть как каноническим именем (``build``), так и именем
    стадии/командой (``node-app:unit-coverage``, ``npm run build``). Историческое
    имя ``node-vite:unit-coverage`` распознаётся так же.
    """
    expected = match_check(item_text)
    return expected is not None and expected in _check_kinds(check_kind)


def _normalize_signature(token: str) -> str:
    """Нормализовать идентификатор критерия для поиска в отчёте агента."""
    return re.sub(r"\s+", " ", _normalize(str(token).strip().strip(".,;:")))


def _normalize_line(line: str) -> str:
    """Нормализовать строку отчёта для поиска идентификатора критерия."""
    return re.sub(r"\s+", " ", _normalize(str(line)))


def manual_signatures(item_text: str) -> list[str]:
    """Идентификаторы критерия (пути/файлы), по которым его опознаёт отчёт.

    Только файлы с расширением: критерий без конкретного файла («описание
    релиза обновлено») отчётом агента не подтверждается — эвристика должна
    быть консервативной.
    """
    signatures: list[str] = []
    for token in _FILE_TOKEN_RE.findall(str(item_text or "")):
        normalized = _normalize_signature(token)
        if normalized and normalized not in signatures:
            signatures.append(normalized)
    return signatures


def manual_evidence_covers(item_text: str, evidence: str) -> bool:
    """Подтверждает ли ручной отчёт агента этот критерий.

    Критерий подтверждён, если все его идентификаторы (пути/файлы) встречаются
    в отчёте хотя бы в одной строке и ни одна строка с идентификатором не
    содержит отрицания («не создан», «missing»): иначе «не сделано» считалось
    бы «проверено». Пустой отчёт или критерий без идентификаторов не
    подтверждают ничего.
    """
    signatures = manual_signatures(item_text)
    if not signatures:
        return False
    lines = [str(line) for line in str(evidence or "").splitlines()]
    for signature in signatures:
        hits = [line for line in lines if signature in _normalize_line(line)]
        if not hits:
            return False
        if any(_MANUAL_NEGATION_RE.search(line) for line in hits):
            return False
    return True


def _manual_evidence_text(manual_evidence: str | list[str] | None) -> str:
    """Свести ручной evidence агента (строка или список строк) в один текст."""
    if manual_evidence is None:
        return ""
    parts = (
        [manual_evidence]
        if isinstance(manual_evidence, str)
        else [str(part) for part in manual_evidence]
    )
    return "\n".join(part for part in parts if str(part).strip())


def build_coverage(
    items: list[dict],
    performed_checks: list[str],
    manual_evidence: str | list[str] | None = None,
) -> dict:
    """Построить coverage-отчёт по пунктам и фактически выполненным проверкам.

    ``covered_by`` содержит исходные строки проверок. Правило partial намеренно
    простое: для критерия с явным «в/на production/live» нужна ещё и проверка
    вида deploy. Одного локального browser-smoke/build недостаточно; при её
    наличии статус partial, а при наличии deploy — covered.

    ``manual_evidence`` — текст ручного отчёта агента (transcript/answer/
    summary). Пункт, который агент проверил сам и зафиксировал в отчёте,
    получает статус ``manual`` («подтверждено отчётом агента»): это не
    машинная проверка, поэтому подтверждение видно отдельно, но пункт не
    остаётся в «непокрытых».
    """
    performed = [str(check).strip() for check in performed_checks if str(check).strip()]
    deploy_checks = [check for check in performed if "deploy" in _check_kinds(check)]
    manual_text = _manual_evidence_text(manual_evidence)
    report_items: list[dict[str, Any]] = []
    summary = {"total": 0, "covered": 0, "uncovered": 0, "partial": 0, "manual": 0}

    for item in items:
        text = str(item.get("text") or "").strip()
        kind = match_check(text)
        covered_by = [check for check in performed if check_covers(check, text)]
        status = "covered" if covered_by else "uncovered"
        if covered_by and kind != "deploy" and _requires_live(text):
            if deploy_checks:
                covered_by.extend(check for check in deploy_checks if check not in covered_by)
            else:
                status = "partial"
        manual = False
        if (
            status == "uncovered"
            and manual_text
            and manual_evidence_covers(text, manual_text)
        ):
            covered_by = [MANUAL_EVIDENCE_LABEL]
            status = "manual"
            manual = True
        report_items.append(
            {
                "text": text,
                "kind": kind,
                "covered_by": covered_by,
                "status": status,
                "manual": manual,
            }
        )
        summary[status] += 1

    summary["total"] = len(report_items)
    return {
        "items": report_items,
        "summary": summary,
        "performed_checks": performed,
    }


def _cell(value: Any) -> str:
    """Экранировать значение для одной markdown-ячейки."""
    return str(value).replace("|", r"\|").replace("\r", " ").replace("\n", "<br>")


def render_coverage(coverage: dict) -> str:
    """Отрисовать таблицу покрытия и отдельный ручной чек-лист пробелов."""
    items = list(coverage.get("items") or [])
    lines = [
        "| Пункт Done when | Вид проверки | Чем покрыто | Статус |",
        "|---|---|---|---|",
    ]
    for item in items:
        covered_by = ", ".join(f"`{_cell(check)}`" for check in item.get("covered_by") or [])
        lines.append(
            f"| {_cell(item.get('text') or '')} "
            f"| {_cell(item.get('kind') or 'не определён')} "
            f"| {covered_by or '—'} "
            f"| {STATUS_LABELS.get(str(item.get('status')), 'не покрыто')} |"
        )

    lines += ["", "## Непокрыто (требует ручной отметки)", ""]
    manual = [
        item for item in items if str(item.get("status")) not in ("covered", "manual")
    ]
    if manual:
        for item in manual:
            status = str(item.get("status"))
            label = STATUS_LABELS.get(status, "не покрыто")
            if status == "partial" and _requires_live(str(item.get("text") or "")):
                label += " (нет deploy/live-проверки)"
            lines.append(f"- [ ] {_cell(item.get('text') or '')} — **{label}**")
    elif items:
        confirmed = [item for item in items if str(item.get("status")) == "manual"]
        if confirmed:
            lines.append("Нет — все пункты покрыты (часть подтверждена отчётом агента).")
        else:
            lines.append("Нет — все пункты покрыты.")
    else:
        lines.append("Нет пунктов для сопоставления.")

    confirmed = [item for item in items if str(item.get("status")) == "manual"]
    if confirmed:
        lines += ["", "## Подтверждено отчётом агента", ""]
        for item in confirmed:
            lines.append(
                f"- [x] {_cell(item.get('text') or '')} — "
                f"**{STATUS_LABELS['manual']}**"
            )

    if not items:
        lines += ["", "Секция `Done when` не найдена или в ней нет пунктов."]
    return "\n".join(lines) + "\n"


def coverage_comment_body(
    issue_body: str,
    performed_checks: list[str],
    manual_evidence: str | list[str] | None = None,
) -> str:
    """Вернуть готовый markdown-блок для существующего комментария issue/PR."""
    coverage = build_coverage(
        parse_done_when(issue_body), performed_checks, manual_evidence=manual_evidence
    )
    return "## Покрытие Done when\n\n" + render_coverage(coverage)


def main(argv: list[str] | None = None) -> int:
    """CLI: 0 — всё покрыто, 1 — есть пробелы, 2 — ошибка ввода/вывода."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issue-body-file", type=Path, help="файл с markdown-телом issue")
    parser.add_argument("--issue-body", help="markdown-тело issue строкой")
    parser.add_argument("--checks", default="", help="выполненные проверки через запятую")
    parser.add_argument("--out", type=Path, help="записать markdown-отчёт в файл")
    parser.add_argument("--json", action="store_true", help="вывести JSON вместо markdown")
    args = parser.parse_args(argv)

    if args.issue_body is None and args.issue_body_file is None:
        print("Ошибка ввода: укажите --issue-body или --issue-body-file.", file=sys.stderr)
        return 2
    if args.issue_body is not None and args.issue_body_file is not None:
        print("Ошибка ввода: используйте только один источник тела issue.", file=sys.stderr)
        return 2
    try:
        body = (
            _read_issue_body(args.issue_body_file)
            if args.issue_body_file is not None
            else str(args.issue_body)
        )
    except OSError as exc:
        print(f"Ошибка ввода: не удалось прочитать тело issue: {exc}", file=sys.stderr)
        return 2

    checks = [check.strip() for check in args.checks.split(",") if check.strip()]
    coverage = build_coverage(parse_done_when(body), checks)
    markdown = render_coverage(coverage)
    if args.out:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(markdown, encoding="utf-8")
        except OSError as exc:
            print(f"Ошибка вывода: не удалось записать {args.out}: {exc}", file=sys.stderr)
            return 2

    if args.json:
        print(json.dumps(coverage, ensure_ascii=False, indent=2))
    else:
        print(markdown, end="")

    summary = coverage["summary"]
    problems = summary["uncovered"] + summary["partial"]
    manual_note = (
        f", подтверждено агентом {summary['manual']}" if summary.get("manual") else ""
    )
    if problems:
        print(
            f"Done when: покрыто {summary['covered']}, не покрыто {summary['uncovered']}, "
            f"частично {summary['partial']}{manual_note}; требуется ручная отметка.",
            file=sys.stderr,
        )
        return 1
    if summary["total"]:
        print(
            f"Done when: все {summary['total']} пунктов покрыты{manual_note}.",
            file=sys.stderr,
        )
    else:
        print("Done when: пункты не найдены; сопоставлять нечего.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
