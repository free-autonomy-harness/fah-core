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

import fnmatch
import json
import os
import re
import stat
from pathlib import Path
from typing import Any

# Артефакты агента внешние: только обычный файл без symlink/FIFO и с лимитом
# (read_text следовал symlink и вешал процесс на FIFO).
MAX_JSON_ANY_BYTES = 4 * 1024 * 1024
MAX_PATCH_FILE_BYTES = 16 * 1024 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def _read_regular_bounded(path: Path, max_bytes: int = MAX_JSON_ANY_BYTES) -> bytes:
    """Прочитать обычный файл без symlink/FIFO и не больше max_bytes."""
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise OSError(f"not a regular file: {path}")
    fd = os.open(str(path), os.O_RDONLY | _NOFOLLOW | _NONBLOCK)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise OSError(f"not a regular file: {path}")
        if fst.st_size > max_bytes:
            raise OSError(f"file too large: {fst.st_size} > {max_bytes}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                raise OSError(f"file too large: > {max_bytes}")
        return b"".join(chunks)
    finally:
        os.close(fd)


def load_json_any(path: Path) -> Any:
    """JSON любого типа или None; битый файл — отсутствие evidence, не crash.

    ValueError покрывает JSONDecodeError/UnicodeDecodeError и лимит 4300 цифр
    у int; RecursionError — глубокую вложенность (артефакт агента внешний).
    Symlink/FIFO/каталог и файлы больше 4 МиБ отклоняются до чтения.
    """
    try:
        return json.loads(_read_regular_bounded(Path(path)).decode("utf-8"))
    except (OSError, ValueError, RecursionError):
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


def nested_sources(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Источники + вложенные объекты ``pr``/``pull_request`` на их месте.

    Факты PR (review, diffstat, verify…) producers пишут и рядом с объектом
    PR, и внутри него; разворачивание одного уровня даёт хелперам единый
    плоский список, не теряя приоритет исходных источников.
    """
    result: list[dict[str, Any]] = []
    for source in sources:
        if not isinstance(source, dict):
            continue
        result.append(source)
        for key in ("pr", "pull_request"):
            nested = source.get(key)
            if isinstance(nested, dict):
                result.append(nested)
    return result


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
            try:
                old_left = int(match.group(1)) if match.group(1) is not None else 1
                new_left = int(match.group(2)) if match.group(2) is not None else 1
            except ValueError:
                # Заголовок хунка с >4300 цифрами (patch.diff внешний): это
                # невалидный хунк, строки считаются как вне хунка.
                old_left = new_left = 0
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
        try:
            st = path.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None, None
        try:
            text = _read_regular_bounded(path, MAX_PATCH_FILE_BYTES).decode(
                "utf-8", errors="replace"
            )
        except OSError:
            return None, None
        return parse_patch_text(text)
    partials: list[tuple[float, str, Path]] = []
    for path in run_dir.glob("patch-partial-*.patch"):
        try:
            st = path.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            continue
        partials.append((st.st_mtime, path.name, path))
    partials.sort(key=lambda item: (item[0], item[1]))
    if not partials:
        return None, None
    try:
        text = _read_regular_bounded(partials[-1][2], MAX_PATCH_FILE_BYTES).decode(
            "utf-8", errors="replace"
        )
    except OSError:
        return None, None
    return parse_patch_text(text)


def diff_text_size(text: str) -> int | None:
    """Размер unified diff (insertions+deletions); None — текст не похож на diff.

    Пустая строка — известное 0 (пустой патч), а не отсутствие evidence.
    Подсчёт идёт каноническим ``parse_patch_text``: контентные строки
    ``++ ...``/``-- ...`` не принимаются за заголовки файлов.
    """
    if not text:
        return 0
    if not any(
        line.startswith(("diff --git ", "@@", "--- ", "+++ "))
        for line in text.splitlines()
    ):
        return None
    return parse_patch_text(text)[0]


_PATCH_SIZE_MAX_DEPTH = 64


def _patch_size_value(value: Any, depth: int = 0) -> int | None:
    """Размер патча из числа, diff-текста, списка фрагментов или diffstat-dict.

    Dict: сначала ``total_lines``/``total``/``lines``/``patch_size``, иначе
    ``additions``|``insertions`` + ``deletions`` (оба обязательны). Любой
    нечитаемый фрагмент списка делает весь результат unknown (None), а не
    частичной суммой. Вложенность глубже ``_PATCH_SIZE_MAX_DEPTH`` (внешний
    JSON) → None, а не RecursionError.
    """
    if depth > _PATCH_SIZE_MAX_DEPTH:
        return None
    numeric = int_or_none(value)
    if numeric is not None:
        return numeric
    if isinstance(value, str):
        return diff_text_size(value)
    if isinstance(value, list):
        total = 0
        for item in value:
            size = _patch_size_value(item, depth + 1)
            if size is None:
                return None
            total += size
        return total
    if not isinstance(value, dict):
        return None
    for key in ("total_lines", "total", "lines", "patch_size"):
        if key in value:
            return _patch_size_value(value[key], depth + 1)
    additions = deletions = None
    for key in ("additions", "insertions"):
        if key in value:
            additions = int_or_none(value[key])
            break
    if "deletions" in value:
        deletions = int_or_none(value["deletions"])
    if additions is not None and deletions is not None:
        return additions + deletions
    return None


def patch_size_value(value: Any) -> int | None:
    """Размер патча из числа, diff-текста, списка фрагментов или diffstat-dict."""
    return _patch_size_value(value, 0)


def patch_size_from_sources(sources: list[dict[str, Any]]) -> int | None:
    """Первый известный размер патча из источников.

    Сначала явные ``patch_size``/``diffstat`` (число, diff, список или dict),
    затем текст ``patch``/``diff``. None — ни одного читаемого доказательства.
    """
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("patch_size", "diffstat"):
            if key in source:
                size = patch_size_value(source[key])
                if size is not None:
                    return size
        for key in ("patch", "diff"):
            value = source.get(key)
            if isinstance(value, str):
                size = diff_text_size(value)
                if size is not None:
                    return size
    return None


def _check_ok(check: Any) -> bool:
    """Producer-конвенция verify_pr: ok только явный True (passed — alias).

    Непустой ``error`` при ``ok=True`` тоже провал: проверка оставила ошибку
    в артефакте, и считать её пройденной нельзя (#367).
    """
    if not isinstance(check, dict):
        return False
    error = check.get("error")
    if error is not None and str(error).strip():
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


def _safe_pr_number(digits: str) -> int | None:
    """Номер PR из URL; >4300 цифр (лимит int()) — мусор, а не ValueError."""
    try:
        return int(digits)
    except ValueError:
        return None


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
                    number = _safe_pr_number(match.group(1))
                    if number is not None:
                        return number, True
        for key in ("pr_url", "pull_url", "html_url", "url"):
            url_text = str_or_none(source.get(key))
            if url_text:
                match = _PR_URL_RE.search(url_text)
                if match:
                    number = _safe_pr_number(match.group(1))
                    if number is not None:
                        return number, True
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


def scope_match(path: str, patterns: list[str]) -> bool:
    """Путь в scope: точное имя, glob (fnmatch) или каталог с ``/`` на конце."""
    for pattern in patterns:
        if pattern.endswith("/"):
            if path.startswith(pattern):
                return True
        elif fnmatch.fnmatchcase(path, pattern):
            return True
    return False


def regression_from(patch_files: list[str] | None,
                    scope_files: list[str] | None) -> list[str] | None:
    """Файлы патча вне scope; нужен и scope, и список файлов, иначе None.

    Scope-элемент сравнивается с путём как точное имя, glob (``src/**``)
    или каталог с ``/`` на конце (``tests/``).
    """
    if patch_files is None or scope_files is None:
        return None
    return sorted(
        {path for path in patch_files if not scope_match(path, scope_files)}
    )


def scope_files_from_sources(sources: list[dict[str, Any]]) -> list[str] | None:
    """Явный scope прогона; пустой scope = отсутствие правил (None).

    Читается ``scope_files``/``allowed_files`` источника, затем
    ``task_scope.files``/``allowed_files`` и ``issue.scope_files``/
    ``allowed_files``. Пустой список чаще означает, что правила не извлекли,
    а не запрет всех файлов: иначе любой патч считался бы регрессией.
    """
    for source in sources:
        if not isinstance(source, dict):
            continue
        found = list_from_sources([source], "scope_files", "allowed_files")
        if found:
            return found
        for key in ("task_scope", "issue"):
            nested = source.get(key)
            if isinstance(nested, dict):
                found = list_from_sources(
                    [nested], "files", "allowed_files", "scope_files"
                )
                if found:
                    return found
    return None


def retries_from_sources(sources: list[dict[str, Any]]) -> int | None:
    """Явное число повторов задачи (``retries``/``retry_count``), иначе None."""
    return int_from_sources(sources, "retries", "retry_count")


def retry_reason_from_sources(sources: list[dict[str, Any]]) -> str | None:
    """Причина повтора: явное ``retry_reason`` или последняя в ``attempts``.

    При известном нуле повторов причина не выводится (None): поле в meta
    может остаться от прошлой попытки. Из числа attempts причина не
    угадывается.
    """
    if retries_from_sources(sources) == 0:
        return None
    reason = str_from_sources(sources, "retry_reason")
    if reason is not None:
        return reason
    for source in sources:
        attempts = source.get("attempts") if isinstance(source, dict) else None
        if not isinstance(attempts, list):
            continue
        for attempt in reversed(attempts):
            if isinstance(attempt, dict):
                reason = str_or_none(attempt.get("retry_reason"))
                if reason is not None:
                    return reason
    return None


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


def extract_quality(
    meta: dict[str, Any],
    outcome: dict[str, Any] | None = None,
    dry_run_pr: dict[str, Any] | None = None,
    report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Quality-поля одного прогона из записанных доказательств (#208/#367).

    Приоритет источников: outcomes → dry-run PR → сохранённый ab_report →
    meta; вложенные объекты ``pr``/``pull_request`` разворачиваются.
    None означает отсутствие доказательства: поле не подменяется ложным
    True/False/0. ``valid_pr`` — трёхзначное И существующего PR, непустого
    патча, успешного статуса и прошедшего review.
    """
    sources = nested_sources(
        [source for source in (outcome, dry_run_pr, report, meta)
         if isinstance(source, dict)]
    )
    patch_size = patch_size_from_sources(sources)
    patch_files = list_from_sources(sources, "patch_files", "files")
    pr_number, pr_exists = pr_from_sources(sources)
    status = meta.get("status")
    if status is None:
        status = first_present(sources, "status")
    return {
        "pr": pr_number,
        "valid_pr": compute_valid_pr(
            pr_exists=pr_exists,
            patch_size=patch_size,
            patch_files=patch_files,
            status=status,
            review_passed=review_passed_from_sources(sources),
        ),
        "verify_passed": verify_passed_from_sources(sources),
        "merge_sha": str_from_sources(sources, "merge_sha", "merge_commit_sha"),
        "retries": retries_from_sources(sources),
        "retry_reason": retry_reason_from_sources(sources),
        "regression_files": regression_from(
            patch_files, scope_files_from_sources(sources)
        ),
        "patch_size": patch_size,
        "patch_files": patch_files,
    }
