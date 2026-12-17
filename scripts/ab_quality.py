"""Quality-хелперы A/B (#208/#301): детерминированные эвристики из артефактов.

Вынесено из бывшего ``scripts/ab_report.py`` (удалён из core в #280,
leaf-живёт в fah-shell): чистые stdlib-хелперы без сети и без импортов
скриптов харнеса, которыми пользуется core-ный ``scripts/ab_batch.py``
(сбор quality-метрик ноги) и которые leaf-отчёт подхватит при переносе.

Трёхзначная логика: известное значение или None (unknown). Отсутствие
данных никогда не подменяется ложным True/False/0/"" — иначе агрегаты
по качеству показывали бы выводы, которых в артефактах нет.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


def load_json_any(path: Path) -> Any:
    """JSON любого типа или None; битый файл — отсутствие evidence, не crash."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


# ------------------------------------------------------------------ quality
# Трёхзначная логика: известное значение / None (unknown). Отсутствие данных
# никогда не подменяется ложным True/False/0/"" — иначе агрегаты по качеству
# показывали бы выводы, которых в артефактах нет (#208).

COST_UNKNOWN = "unknown"


def bool_or_none(value: Any) -> bool | None:
    """Явный bool или int 1/0, иначе None."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def int_or_none(value: Any) -> int | None:
    """Целое число (или цифровой JSON-текст/целочисленный float), иначе None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        result = value
    elif isinstance(value, float) and float(value).is_integer():
        result = int(value)
    elif isinstance(value, str):
        try:
            result = int(value.strip())
        except ValueError:
            return None
    else:
        return None
    return result if result >= 0 else None


def seed_or_none(value: Any) -> int | None:
    """Seed пина A/B: целое число (0 валиден), иначе None (unknown/отсутствует).

    bool не seed (True == 1 молча): отбрасывается. Отрицательные значения
    допускаются — plumbing не сужает пины сверх формата int.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and float(value).is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def str_or_none(value: Any) -> str | None:
    """Непустая строка, иначе None."""
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def first_present(sources: list[dict[str, Any]], *keys: str) -> Any:
    """Первое не-None значение по приоритету источников, затем ключей."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source and source[key] is not None:
                return source[key]
    return None


def bool_from_sources(sources: list[dict[str, Any]], *keys: str) -> bool | None:
    """Первый известный bool по источникам; мусорные значения пропускаются."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source:
                value = bool_or_none(source[key])
                if value is not None:
                    return value
    return None


def int_from_sources(sources: list[dict[str, Any]], *keys: str) -> int | None:
    """Первый известный int по источникам; мусорные значения пропускаются."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source:
                value = int_or_none(source[key])
                if value is not None:
                    return value
    return None


def seed_from_sources(sources: list[dict[str, Any]], *keys: str) -> int | None:
    """Первый валидный seed по источникам; мусорные значения пропускаются."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source:
                value = seed_or_none(source[key])
                if value is not None:
                    return value
    return None


def str_from_sources(sources: list[dict[str, Any]], *keys: str) -> str | None:
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source:
                value = str_or_none(source[key])
                if value is not None:
                    return value
    return None


def file_list_or_none(value: Any) -> list[str] | None:
    """Список путей строкой или dict{path|file}; пустой список — известное []."""
    if not isinstance(value, list):
        return None
    out: list[str] = []
    for item in value:
        if isinstance(item, dict):
            item = item.get("path") or item.get("file")
        path = str_or_none(item)
        if path and path not in out:
            out.append(path)
    if value and not out:
        return None  # непустой, но ни одного читаемого пути — unknown, не []
    return out


def list_from_sources(
    sources: list[dict[str, Any]], *keys: str
) -> list[str] | None:
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source:
                result = file_list_or_none(source[key])
                if result is not None:
                    return result
    return None


_HUNK_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def parse_patch_text(text: str) -> tuple[int, list[str]]:
    """(patch_size, patch_files) из unified diff.

    patch_size — insertions+deletions (строки +/- без +++/--- заголовков);
    patch_files — пути из `diff --git`/`+++ b/...` в порядке появления.

    Строки ханка считаются по счётчикам `@@ -n,m +n,m @@`: контентная строка,
    текст которой начинается с `++ `/`-- `, выглядит как `+++ `/`--- ` и не
    должна приниматься за заголовок файла.
    """
    size = 0
    files: list[str] = []
    seen: set[str] = set()

    def _add_file(raw: str) -> None:
        path = raw.strip().split("\t")[0].strip()
        if path.startswith("b/"):
            path = path[2:]
        if path and path != "/dev/null" and path not in seen:
            seen.add(path)
            files.append(path)

    old_left = new_left = 0
    for line in str(text or "").splitlines():
        if line.startswith("diff --git "):
            old_left = new_left = 0
            parts = line.split()
            if parts:
                _add_file(parts[-1])
            continue
        match = _HUNK_RE.match(line)
        if match:
            old_left = int(match.group(1)) if match.group(1) is not None else 1
            new_left = int(match.group(2)) if match.group(2) is not None else 1
            continue
        if old_left > 0 or new_left > 0:
            if line.startswith("\\"):  # "\ No newline at end of file"
                continue
            if line.startswith("-"):
                size += 1
                old_left = max(0, old_left - 1)
            elif line.startswith("+"):
                size += 1
                new_left = max(0, new_left - 1)
            else:  # контекст (включая пустую строку без ведущего пробела)
                old_left = max(0, old_left - 1)
                new_left = max(0, new_left - 1)
            continue
        if line.startswith("+++ "):
            _add_file(line[4:])
            continue
        if line.startswith("--- "):
            continue
        if line.startswith("+") or line.startswith("-"):
            size += 1
    return size, files


def patch_stats_from_dir(run_dir: Path) -> tuple[int | None, list[str] | None]:
    """(patch_size, patch_files) из patch.diff/patch прогона.

    Если полного патча нет, берётся самый свежий `patch-partial-*.patch`
    (частичные патчи упавших маршрутов — снимки workspace против base, поэтому
    последний по mtime/имени самый полный). (None, None) — файлов патча нет;
    пустой файл — известное (0, []), как в load_patch.
    """
    run_dir = Path(run_dir)
    for name in ("patch.diff", "patch"):
        path = run_dir / name
        if path.is_file():
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None, None
            return parse_patch_text(text)
    partials = sorted(
        (path for path in run_dir.glob("patch-partial-*.patch") if path.is_file()),
        key=lambda path: (path.stat().st_mtime, path.name),
    )
    if not partials:
        return None, None
    try:
        text = partials[-1].read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None
    return parse_patch_text(text)


def _check_ok(check: Any) -> bool:
    """Producer-конвенция verify_pr: ok только явный True (passed — alias)."""
    if not isinstance(check, dict):
        return False
    if "ok" in check:
        return check.get("ok") is True
    if "passed" in check:
        return check.get("passed") is True
    return False


def _checks_from_verify_value(value: Any) -> list[Any] | None:
    if isinstance(value, list) and value:
        return value
    if isinstance(value, dict):
        checks = value.get("checks")
        if isinstance(checks, list) and checks:
            return checks
    return None


def verify_passed_from_sources(sources: list[dict[str, Any]]) -> bool | None:
    """Все checks в последнем непустом verify-срезе — True; пусто — None.

    Ищет verify-срезы (`verify_checks`/`verify_report`/`verify`/`checks`)
    по источникам в порядке приоритета, внутри источника — попытки meta в
    обратном порядке (поздняя попытка замещает раннюю). Явный
    `verify_passed` — fallback только когда чеков нет нигде.
    """
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("verify_checks", "verify_report", "verify", "checks"):
            checks = _checks_from_verify_value(source.get(key))
            if checks:
                return all(_check_ok(check) for check in checks)
        attempts = source.get("attempts")
        if isinstance(attempts, list):
            for attempt in reversed(attempts):
                if not isinstance(attempt, dict):
                    continue
                for key in ("verify_checks", "verify_report", "verify", "checks"):
                    checks = _checks_from_verify_value(attempt.get(key))
                    if checks:
                        return all(_check_ok(check) for check in checks)
    return bool_from_sources(sources, "verify_passed")


_REVIEW_PASS = {"PASS", "PASSED", "APPROVE", "APPROVED", "OK", "SUCCESS"}
_REVIEW_FAIL = {"FAIL", "FAILED", "REJECT", "REJECTED", "PENDING"}


def _review_word(value: Any) -> bool | None:
    """Вердикт из bool/слова/первой строки текста; иное слово — unknown."""
    if isinstance(value, bool):
        return value
    word = str_or_none(value)
    if word is None:
        return None
    tokens = word.upper().split()
    head = tokens[0].strip(":.,;!-") if tokens else ""
    if head in _REVIEW_PASS:
        return True
    if head in _REVIEW_FAIL:
        return False
    return None


def _review_passed_value(value: Any) -> bool | None:
    """Вердикт review-значения: строка/bool или dict субагента run_chain.

    Dict субагента: ``{"status": "completed"|"failed", "result": "PASS ...",
    "error": ...}``; явный ``review_passed``/``verdict`` важнее текста.
    """
    if isinstance(value, dict):
        if "review_passed" in value:
            passed = bool_or_none(value["review_passed"])
            if passed is not None:
                return passed
        for key in ("verdict", "review_verdict", "result"):
            if key in value:
                passed = _review_word(value[key])
                if passed is not None:
                    return passed
        status = str_or_none(value.get("status"))
        if status is not None and status.lower() != "completed":
            # Ревью упало/timed out, не вынеся вердикт: гейт не пройден.
            return False
        return None
    return _review_word(value)


def review_passed_from_sources(sources: list[dict[str, Any]]) -> bool | None:
    """Review PASS по явным полям источников и attempts[].review; иначе unknown.

    Агент пишет вердикт в ``meta["attempts"][-1]["review"]`` (dict субагента),
    поэтому после flat-полей источника attempts просматриваются в обратном
    порядке (поздняя попытка замещает раннюю) — как у verify.
    """
    for source in sources:
        if not isinstance(source, dict):
            continue
        if "review_passed" in source:
            value = bool_or_none(source["review_passed"])
            if value is not None:
                return value
        for key in ("review", "review_verdict", "verdict"):
            if key not in source:
                continue
            value = _review_passed_value(source[key])
            if value is not None:
                return value
        attempts = source.get("attempts")
        if isinstance(attempts, list):
            for attempt in reversed(attempts):
                if not isinstance(attempt, dict) or "review" not in attempt:
                    continue
                value = _review_passed_value(attempt["review"])
                if value is not None:
                    return value
    return None


_PR_URL_RE = re.compile(r"/pull/(\d+)(?:[/?#].*)?$")


def pr_from_sources(
    sources: list[dict[str, Any]],
) -> tuple[int | None, bool | None]:
    """(номер PR, существует ли PR): (None, None) — неизвестно нигде."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("pr", "pr_number"):
            if key not in source or source[key] is None:
                continue
            value = source[key]
            if isinstance(value, bool):
                return None, value
            if isinstance(value, dict):
                value = value.get("number")
            number = int_or_none(value)
            if number is not None:
                return (number if number > 0 else None), number > 0
            url_text = str_or_none(value)
            if url_text:
                match = _PR_URL_RE.search(url_text)
                if match:
                    return int(match.group(1)), True
        for key in ("pr_url", "pull_url", "url"):
            url_text = str_or_none(source.get(key))
            if url_text:
                match = _PR_URL_RE.search(url_text)
                if match:
                    return int(match.group(1)), True
    return None, None


def _and3(*components: bool | None) -> bool | None:
    """Трёхзначное И: False гасит всё, True требует всех компонентов."""
    result: bool | None = True
    for component in components:
        if component is False:
            return False
        if component is None:
            result = None
    return result


def compute_valid_pr(
    *,
    pr_exists: bool | None,
    patch_size: int | None,
    patch_files: list[str] | None,
    status: Any,
    review_passed: bool | None,
) -> bool | None:
    """valid_pr по определению #208; None — хотя бы один компонент неизвестен
    и ни один не False."""
    if patch_files:
        patch_component: bool | None = True
    elif patch_size is not None:
        patch_component = patch_size > 0
    elif patch_files is not None:
        patch_component = False
    else:
        patch_component = None
    status_component: bool | None
    if status is None:
        status_component = None
    else:
        status_component = str(status).strip().lower() == "success"
    return _and3(pr_exists, patch_component, status_component, review_passed)


def regression_from(patch_files: list[str] | None,
                    scope_files: list[str] | None) -> list[str] | None:
    """Файлы патча вне scope; нужен и scope, и список файлов, иначе None."""
    if patch_files is None or scope_files is None:
        return None
    scope = set(scope_files)
    return sorted({path for path in patch_files if path not in scope})


_ENTRY_KEYS = (
    "pr", "pr_number", "pr_url", "valid_pr", "verify_passed", "merge_sha",
    "merge_commit_sha", "merged", "review", "review_passed", "patch_size",
    "patch_files", "files", "scope_files", "retries", "retry_reason", "seed",
)


def _entry_from_loaded(data: Any, run_name: str) -> dict[str, Any]:
    """Запись прогона из загруженного ab_report/dry_run_prs JSON любой формы."""
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and str(item.get("run") or "") == run_name:
                return item
        if len(data) == 1 and isinstance(data[0], dict):
            return data[0]
        return {}
    if isinstance(data, dict):
        rows = data.get("rows")
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and str(row.get("run") or "") == run_name:
                    return row
            return {}
        candidate = data.get(run_name)
        if isinstance(candidate, dict):
            return candidate
        if str(data.get("run") or run_name) == run_name and any(
            key in data for key in _ENTRY_KEYS
        ):
            return data
    return {}


def load_dry_run_entries(artifact_dir: Path) -> dict[str, dict[str, Any]]:
    """Общий dry_run_prs.json в каталоге артефактов.

    Формы: run -> запись или список записей с полем `run`.
    """
    for candidate in (artifact_dir / "dry_run_prs.json",):
        if not candidate.is_file():
            continue
        data = load_json_any(candidate)
        entries: dict[str, dict[str, Any]] = {}
        if isinstance(data, dict):
            mapping = {str(k): v for k, v in data.items() if isinstance(v, dict)}
            if mapping and len(mapping) == len(data):
                entries = mapping
            elif isinstance(data.get("run"), str) and any(
                key in data for key in _ENTRY_KEYS
            ):
                entries[str(data["run"])] = data
        elif isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and str_or_none(item.get("run")):
                    entries[str(item["run"])] = item
        return entries
    return {}
