#!/usr/bin/env python3
"""Guard: статическая проверка патча до PR.

Запускается после `git apply --index` в чистом clone на base SHA.
Проверяет пути, режимы файлов, размеры, labels и kernel-пути.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    HarnessError,
    core_target_repo,
    matches_any,
    matches_any_casefold,
    split_csv,
    write_json,
)


def load_rules(path: Path) -> dict[str, Any]:
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover
        raise HarnessError("PyYAML is required") from exc
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise HarnessError(f"guard rules must be a mapping: {path}")
    return data


# --------------------------------------------------------------- staged diff


def _fsdecode(raw: bytes) -> str:
    """Байты git (-z) → путь без потери не-ASCII."""
    return os.fsdecode(raw)


def _git_bytes(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        check=False,
    )


@dataclass(frozen=True)
class StagedEntry:
    """Одна запись staged diff: путь и режим, который он получает в индексе."""

    path: str
    status: str
    # Режим НОВОЙ стороны записи в индексе; "000000" для удаления. None —
    # старая сторона rename/copy: этого пути в индексе больше нет.
    mode: str | None


def staged_entries(repo: Path) -> tuple[list[StagedEntry], bool]:
    """Записи staged diff из `git diff --cached --raw -z -M`.

    Возвращает (entries, complete). complete=True только если вывод git
    разобран целиком: ненулевой код, обрезанная/битая запись означают
    incomplete (fail-closed), а не «файлов нет». Пути берутся из git как
    есть (-z), поэтому имя файла не работает pathspec-глобом.
    """
    proc = _git_bytes(repo, "diff", "--cached", "--raw", "-z", "-M")
    if proc.returncode != 0:
        return [], False
    chunks = proc.stdout.split(b"\0")
    entries: list[StagedEntry] = []
    complete = True
    i = 0
    while i < len(chunks):
        meta = chunks[i]
        i += 1
        if not meta:
            continue
        if not meta.startswith(b":"):
            complete = False
            break
        fields = meta[1:].split(b" ")
        if len(fields) != 5:
            complete = False
            break
        _old_mode, new_mode, _old_sha, _new_sha, status_raw = fields
        status = status_raw.decode("ascii", "replace")
        if i >= len(chunks):
            complete = False
            break
        path = _fsdecode(chunks[i])
        i += 1
        if not path:
            complete = False
            break
        if status.startswith(("R", "C")):
            if i >= len(chunks):
                complete = False
                break
            other = _fsdecode(chunks[i])
            i += 1
            if not other:
                complete = False
                break
            # Первый путь — сторона-источник (её в индексе уже нет, либо она
            # не менялась при copy): режим не проверяем. Второй путь —
            # результат изменения.
            entries.append(StagedEntry(path=path, status=status, mode=None))
            entries.append(
                StagedEntry(path=other, status=status, mode=new_mode.decode("ascii"))
            )
        else:
            entries.append(
                StagedEntry(path=path, status=status, mode=new_mode.decode("ascii"))
            )
    return entries, complete


def changed_paths(repo: Path) -> list[str]:
    """Все затронутые пути, включая оба конца rename (иначе deny обходится)."""
    entries, _ = staged_entries(repo)
    paths: list[str] = []
    for entry in entries:
        if entry.path not in paths:
            paths.append(entry.path)
    return paths


def file_mode(repo: Path, path: str) -> str | None:
    """Режим единственной записи индекса для точного пути.

    Pathspec `:(literal)` обязателен: без него `x[1]` работает как glob и
    может вернуть режим чужого `x1` (симлинк выглядел бы обычным файлом).
    Ноль или больше одной записи → None: режим неоднозначен.
    """
    proc = _git_bytes(repo, "ls-files", "-s", "-z", "--", f":(literal){path}")
    if proc.returncode != 0:
        return None
    records = [item for item in proc.stdout.split(b"\0") if item]
    if len(records) != 1:
        return None
    meta, sep, name = records[0].partition(b"\t")
    fields = meta.split()
    if not sep or not fields or _fsdecode(name) != path:
        return None
    return fields[0].decode("ascii")


def numstat(repo: Path) -> tuple[dict[str, tuple[int | None, int | None]], int, bool]:
    """Map path -> (added, deleted), сумма строк и complete.

    `-z` обязателен: без него git квотит не-ASCII пути и текстовый файл
    промахивался мимо ключа stats, выглядя бинарным (added/deleted None).
    `--text` обязателен: .gitattributes из проверяемого дерева не должен
    прятать строки от лимита max_lines (бинарность решает содержимое blob).
    """
    proc = _git_bytes(repo, "diff", "--cached", "--numstat", "-z", "--text")
    if proc.returncode != 0:
        return {}, 0, False
    stats: dict[str, tuple[int | None, int | None]] = {}
    total = 0
    complete = True
    chunks = proc.stdout.split(b"\0")
    i = 0
    while i < len(chunks):
        chunk = chunks[i]
        i += 1
        if not chunk:
            continue
        parts = chunk.split(b"\t", 2)
        if len(parts) != 3:
            complete = False
            break
        added, deleted, raw_path = parts
        if raw_path:
            paths = [_fsdecode(raw_path)]
        else:
            # Rename/copy в -z: пустой path, дальше два NUL-токена old, new.
            if i + 1 >= len(chunks):
                complete = False
                break
            paths = [_fsdecode(chunks[i]), _fsdecode(chunks[i + 1])]
            i += 2
        a = int(added) if added.isdigit() else None
        d = int(deleted) if deleted.isdigit() else None
        for path in paths:
            stats[path] = (a, d)
        if a is not None:
            total += a
        if d is not None:
            total += d
    return stats, total, complete


def index_entry(repo: Path, path: str) -> tuple[str, str] | None:
    """(mode, blob-sha) ровно одной записи индекса для точного пути."""
    proc = _git_bytes(repo, "ls-files", "-s", "-z", "--", f":(literal){path}")
    if proc.returncode != 0:
        return None
    records = [item for item in proc.stdout.split(b"\0") if item]
    if len(records) != 1:
        return None
    meta, sep, name = records[0].partition(b"\t")
    fields = meta.split()
    if not sep or len(fields) != 3 or _fsdecode(name) != path:
        return None
    return fields[0].decode("ascii"), fields[1].decode("ascii")


def is_binary_in_index(repo: Path, path: str) -> bool:
    """Бинарность по содержимому blob из индекса (NUL), а не по атрибутам.

    `.gitattributes` из проверяемого дерева не должен решать, что считается
    бинарным: иначе агенту достаточно объявить `*.py binary`, чтобы обойти
    проверку. Удалённый из индекса путь нового содержимого не несёт.
    """
    proc = _git_bytes(repo, "ls-files", "-s", "-z", "--", f":(literal){path}")
    if proc.returncode != 0:
        return True  # не смогли определить → fail closed
    records = [item for item in proc.stdout.split(b"\0") if item]
    if not records:
        return False  # удалён: нового контента в патче нет
    if len(records) != 1:
        return True
    meta, sep, name = records[0].partition(b"\t")
    fields = meta.split()
    if not sep or len(fields) != 3 or _fsdecode(name) != path:
        return True
    mode = fields[0].decode("ascii")
    if mode in {"120000", "160000"}:
        return False  # симлинк/сабмодуль проверяются отдельно
    blob = _git_bytes(repo, "cat-file", "blob", fields[1].decode("ascii"))
    if blob.returncode != 0:
        return True
    return b"\0" in blob.stdout[:8000]


# ------------------------------------------------------------------- патч


def _diff_target_path(header: str) -> str | None:
    """Извлечь путь назначения из заголовка `+++ b/path` unified diff."""
    value = header.rstrip("\r")
    if value == "/dev/null":
        return None
    # Старые unified diff могут дописывать timestamp через tab.
    value = value.split("\t", 1)[0]
    if value.startswith("b/"):
        return value[2:]
    if value.startswith("a/"):
        return value[2:]
    # Необычные пути Git цитирует. Их нельзя надёжно разобрать здесь, поэтому
    # такие строки сканируются без исключения (fail closed).
    return None


_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _hunk_counts(match: re.Match[str]) -> tuple[int, int]:
    old = int(match.group(2)) if match.group(2) is not None else 1
    new = int(match.group(4)) if match.group(4) is not None else 1
    return old, new


def _added_lines_from_diff(diff_text: str) -> list[tuple[str | None, str]]:
    """Добавленные строки unified diff вместе с путём файла-источника.

    Границы hunk считаются по @@-счётчикам, а не по префиксам строк:
    добавленная строка исходника, начинающаяся с `++ `, даёт diff-строку
    `+++ ` и раньше принималась за заголовок `+++ b/file` и отбрасывалась.
    """
    result: list[tuple[str | None, str]] = []
    current_path: str | None = None
    in_hunk = False
    old_left = new_left = 0
    # Только настоящий разделитель строк диффа: splitlines() режет ещё и по
    # \r, \f, \v, \x1c-\x1e, \x85, \u2028/\u2029 из контролируемого автором PR
    # содержимого — hunk-счётчики десинхронизировались, hunk закрывался раньше
    # и последующие added lines не сканировались.
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            in_hunk = False
            current_path = None
            continue
        header = _HUNK_HEADER.match(line)
        if header:
            old_left, new_left = _hunk_counts(header)
            in_hunk = True
            continue
        if in_hunk:
            if line.startswith("\\"):  # \ No newline at end of file
                continue
            if line.startswith("+"):
                result.append((current_path, line[1:]))
                new_left -= 1
            elif line.startswith("-"):
                old_left -= 1
            elif line.startswith(" ") or line == "":
                old_left -= 1
                new_left -= 1
            else:
                # Неожиданная строка внутри hunk: остаёмся в нём (fail closed).
                continue
            if old_left <= 0 and new_left <= 0:
                in_hunk = False
            continue
        if line.startswith("+++ "):
            current_path = _diff_target_path(line[4:])
        elif line == "+++/dev/null":
            current_path = None
    return result


def added_lines_with_paths(patch_path: Path | None) -> list[tuple[str | None, str]]:
    """Добавленные строки патча вместе с путём файла-источника."""
    if not patch_path or not patch_path.exists():
        return []
    return _added_lines_from_diff(
        patch_path.read_text(encoding="utf-8", errors="replace")
    )


def added_lines(patch_path: Path | None) -> list[str]:
    """Строки, добавленные патчем (без заголовков diff)."""
    return [line for _, line in added_lines_with_paths(patch_path)]


def _staged_added_lines_with_paths(
    repo: Path,
) -> list[tuple[str | None, str]] | None:
    """Added lines staged diff с путями; None, если diff получить не удалось.

    `--text` принудительно показывает содержимое файлов, которые
    `.gitattributes` из проверяемого дерева объявил бинарными: иначе текст с
    секретом прятался от скана (M6×gitleaks). Строки реально бинарных blob'ов
    (NUL в индексе) отбрасываются: их и так блокирует deny_binary.

    Без `--binary`: base85-literal бинарного патча — не содержимое файла.
    """
    proc = _git_bytes(repo, "diff", "--cached", "--text")
    if proc.returncode != 0:
        return None
    pairs = _added_lines_from_diff(proc.stdout.decode("utf-8", "replace"))
    binary_cache: dict[str, bool] = {}
    result: list[tuple[str | None, str]] = []
    for path, line in pairs:
        if path is not None:
            if path not in binary_cache:
                binary_cache[path] = is_binary_in_index(repo, path)
            if binary_cache[path]:
                continue
        result.append((path, line))
    return result


def _staged_added_lines(repo: Path) -> list[str] | None:
    """Добавленные строки staged diff; None, если diff получить не удалось."""
    pairs = _staged_added_lines_with_paths(repo)
    return None if pairs is None else [line for _, line in pairs]


def gitleaks(repo: Path, patch_path: Path | None = None) -> list[str]:
    """Gitleaks только по добавленным строкам staged diff PR, не по дереву.

    Whole-tree скан (`--source <весь clone> --no-git`) валит PR за
    предсуществующие фейк-секреты в неизменённых файлах базы (producer
    smoke #238: guard_pass=false из-за фикстур в тестах, которых PR не
    трогал). Сканируем лишь строки, которые PR реально добавляет:
    added lines из `git diff --cached` подаются в
    `gitleaks detect --pipe`. Скан изменённых файлов целиком отвергнут:
    он валит за секрет в context-строке тронутого файла, который PR не
    добавлял, — тот же класс ложных отказов.

    Отсутствие бинаря gitleaks и недоступность патча/диффа для скана —
    это violation (fail-closed), а не тихий пропуск: пропуск делается
    только явным `--no-gitleaks`.

    Бинарные файлы в text-скан не попадают (см. выше), но молча не
    проходят: добавленный/изменённый бинарь в check() отклоняется по
    deny_binary (fail-closed), кроме явных allow-assets ассетов под
    лейблом allow-assets; удалённый бинарь нового содержимого не вносит.
    """
    if not shutil.which("gitleaks"):
        return [
            "gitleaks is not installed: secret scan unavailable (fail-closed; "
            "skip explicitly with --no-gitleaks)"
        ]
    lines = _staged_added_lines(repo)
    if lines is None:
        if patch_path is None or not patch_path.exists():
            return [
                "gitleaks: cannot read staged diff or patch file for scanning "
                "(fail-closed)"
            ]
        try:
            lines = added_lines(patch_path)
        except OSError as exc:
            return [f"gitleaks: cannot read patch file: {exc} (fail-closed)"]
    if not lines:
        return []
    proc = subprocess.run(
        [
            "gitleaks", "detect", "--pipe", "--redact", "--exit-code", "1",
            "--no-banner", "--no-color", "-v",
        ],
        input="\n".join(lines) + "\n",
        text=True,
        capture_output=True,
    )
    if proc.returncode == 0:
        return []
    output = (proc.stdout + "\n" + proc.stderr).strip()
    return [f"gitleaks: {output[-4000:]}"] if output else ["gitleaks: secret detected"]


# ------------------------------------------------------------ kernel/immune


def effective_kernel_paths(
    kernel_paths: Iterable[str], rules: dict[str, Any]
) -> list[str]:
    """Manifest kernel-пути + базовая линия rules.yml (объединение).

    Манифест может расширять защищённый список, но не сужать его: baseline
    живёт в guard/rules.yml, который сам является kernel-путём.
    """
    merged: list[str] = []
    for item in list(kernel_paths) + list(rules.get("kernel_paths", []) or []):
        text = str(item).strip()
        if text and text not in merged:
            merged.append(text)
    return merged


def classify_path(
    path: str, kernel_paths: Iterable[str], immune_paths: Iterable[str]
) -> str:
    """'immune' | 'kernel' | 'normal'. Immune сильнее kernel; оба casefold.

    Единый источник классификации: путь не может быть одновременно
    approval- и immune-путём с разным исходом (M7).
    """
    if matches_any_casefold(path, immune_paths):
        return "immune"
    if matches_any_casefold(path, kernel_paths):
        return "kernel"
    return "normal"


def _is_core_repo(target_repo: str) -> bool:
    """Kernel-гейт по identity репозитория, а не по alias target'а."""
    core = core_target_repo()
    return bool(core) and str(target_repo or "").strip().casefold() == core.casefold()


def check(
    repo: Path,
    *,
    target: str,
    labels: set[str],
    rules: dict[str, Any],
    patch_bytes: int,
    kernel_paths: list[str],
    immune_paths: Iterable[str] | None,
    allow_paths: Iterable[str] = (),
    use_gitleaks: bool = True,
    patch_path: Path | None = None,
    target_repo: str = "",
    changed_files_complete: bool | None = None,
) -> dict[str, Any]:
    violations: list[str] = []
    approval_paths: list[str] = []
    immune_hits: list[str] = []

    entries, entries_complete = staged_entries(repo)
    paths: list[str] = []
    path_modes: dict[str, set[str]] = {}
    for entry in entries:
        if entry.path not in paths:
            paths.append(entry.path)
        if entry.mode is not None:
            path_modes.setdefault(entry.path, set()).add(entry.mode)

    # Доверяем только явному True: список файлов из внешнего источника
    # по умолчанию unknown, а unknown = block (M5).
    if changed_files_complete is not True:
        violations.append(
            "changed files list is incomplete or unverified (fail-closed)"
        )
    if not entries_complete:
        violations.append("staged diff could not be parsed completely (fail-closed)")

    stats, total_lines, numstat_complete = numstat(repo)
    if not numstat_complete:
        violations.append(
            "staged numstat could not be parsed completely (fail-closed)"
        )

    is_core = _is_core_repo(target_repo)
    kernel_list = effective_kernel_paths(kernel_paths, rules)
    if immune_paths is None:
        # Список неизвестен: при известных changed files это block, а не
        # «иммунных путей нет» (M3).
        if paths:
            violations.append("immune paths are unknown (fail-closed)")
        immune_list: list[str] = []
    else:
        immune_list = [str(item) for item in immune_paths]
    if is_core and not kernel_list:
        violations.append("core kernel_paths are missing (fail-closed)")

    deny_paths = list(rules.get("deny_paths", []))
    # Шаблоны env-файлов (.env.example и т.п.) — документация, а не секреты.
    # Исключаем их из deny до проверки; содержимое всё равно сканируется ниже.
    allow_deny_paths = list(rules.get("allow_deny_paths", []))
    protected_tests = list(rules.get("protected_tests", []))
    dependency_files = list(rules.get("dependency_files", []))
    limits = rules.get("limits", {}) or {}

    if not paths:
        violations.append("patch is empty")

    if len(paths) > int(limits.get("max_files", 300)):
        violations.append(f"too many files: {len(paths)} > {limits.get('max_files')}")
    if patch_bytes > int(limits.get("max_patch_bytes", 2 * 1024 * 1024)):
        violations.append(f"patch too large: {patch_bytes} bytes > {limits.get('max_patch_bytes')}")
    if total_lines > int(limits.get("max_lines", 20000)):
        violations.append(f"too many changed lines: {total_lines} > {limits.get('max_lines')}")

    for path in paths:
        # Точечные исключения из манифеста target'а (allow_guard_paths):
        # например, объявленный workflow автообновления ленты. Только точные
        # пути из манифеста, не глобальные шаблоны — проверяет load_target.
        exempt = matches_any(path, allow_deny_paths) or matches_any(
            path, list(allow_paths)
        )
        workflow_path = matches_any(path, [".github/workflows/**"])
        # .github/workflows в target запрещены; в core это kernel-путь.
        if not exempt and matches_any(path, deny_paths):
            if is_core and workflow_path:
                approval_paths.append(path)
            else:
                violations.append(f"denied path: {path}")
        elif is_core and workflow_path:
            approval_paths.append(path)

        if matches_any(path, protected_tests) and "allow-tests" not in labels and not is_core:
            violations.append(f"test file requires label allow-tests: {path}")
        if matches_any(path, dependency_files) and "allow-deps" not in labels:
            violations.append(f"dependency file requires label allow-deps: {path}")

        modes = path_modes.get(path) or set()
        if len(modes) > 1:
            # Один путь с разными режимами в diff: источник режима неоднозначен.
            violations.append(
                f"ambiguous file mode for {path}: {sorted(modes)} (fail-closed)"
            )
        mode = next(iter(modes)) if len(modes) == 1 else None
        if mode == "120000" and rules.get("deny_symlinks", True):
            violations.append(f"symlink denied: {path}")
        if mode == "160000" and rules.get("deny_submodules", True):
            violations.append(f"submodule denied: {path}")

        full = repo / path
        asset = (
            matches_any(path, rules.get("asset_paths", []))
            and "allow-assets" in labels
        )
        # Бинарность — по blob из индекса (NUL), а не по .gitattributes
        # проверяемого дерева (M6). Удалённый из индекса путь не блокируется:
        # cleanup бинарных артефактов остаётся возможным.
        if rules.get("deny_binary", True) and not asset and is_binary_in_index(repo, path):
            violations.append(f"binary file denied: {path}")

        if full.is_file() and not full.is_symlink():
            size = full.stat().st_size
            max_file = int(
                rules.get("max_asset_bytes", 1024 * 1024)
                if asset
                else limits.get("max_file_bytes", 1024 * 1024)
            )
            if rules.get("deny_large_files", True) and size > max_file:
                violations.append(f"file too large: {path} ({size} > {max_file} bytes)")

        kind = classify_path(path, kernel_list, immune_list)
        if kind == "immune":
            immune_hits.append(path)
            violations.append(f"immune path changed: {path}")
        elif kind == "kernel" and is_core:
            approval_paths.append(path)

    patterns = [str(p) for p in rules.get("deny_content_patterns", []) if str(p).strip()]
    content_scan_exclude_paths = list(rules.get("content_scan_exclude_paths", []) or [])
    if patterns:
        # Источник — staged diff с --text (не patch: .gitattributes дерева мог
        # спрятать текст от patch-файла). Патч остаётся fallback'ом.
        source = _staged_added_lines_with_paths(repo)
        if source is None:
            if patch_path is None or not patch_path.exists():
                # Пустой скан вместо проверки недопустим: источник недоступен.
                violations.append("cannot read patch for content scan (fail-closed)")
                source = []
            else:
                source = added_lines_with_paths(patch_path)
        try:
            compiled = [(p, re.compile(p)) for p in patterns]
        except re.error as exc:
            violations.append(f"invalid deny_content_patterns: {exc}")
        else:
            for path, line in source:
                if path is not None and matches_any(path, content_scan_exclude_paths):
                    continue
                for source_pattern, regex in compiled:
                    if regex.search(line):
                        violations.append(f"client-side secret pattern: {source_pattern}")
                        break

    if use_gitleaks and rules.get("secrets", {}).get("gitleaks", True):
        violations.extend(gitleaks(repo, patch_path))

    return {
        "ok": not violations,
        "target": target,
        "target_repo": target_repo,
        "violations": violations,
        "requires_approval": bool(approval_paths),
        "approval_paths": sorted(set(approval_paths)),
        "immune_paths": sorted(set(immune_hits)),
        "files": paths,
        "stats": {
            "files": len(paths),
            "lines": total_lines,
            "patch_bytes": patch_bytes,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="clean clone с применённым патчем")
    parser.add_argument("--patch", required=True, help="файл патча")
    parser.add_argument("--target", required=True, help="alias target-репозитория")
    parser.add_argument("--labels", default="", help="labels issue через запятую")
    parser.add_argument("--rules", default=str(ROOT / "guard" / "rules.yml"))
    parser.add_argument("--report", default="")
    parser.add_argument("--no-gitleaks", action="store_true")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    patch = Path(args.patch).resolve()
    rules = load_rules(Path(args.rules))

    from scripts.common import load_target

    try:
        target_manifest = load_target(args.target)
    except HarnessError as exc:
        # Раньше ошибка молча превращалась в пустой манифест: kernel_paths=[]
        # отключал approval. Теперь это явный отказ.
        print(f"error: cannot load target {args.target!r}: {exc}", file=sys.stderr)
        return 2
    kernel_paths = list(target_manifest.get("kernel_paths", []))
    if args.target == "core" and not kernel_paths:
        print("error: core target has no kernel_paths (fail-closed)", file=sys.stderr)
        return 2

    report = check(
        repo,
        target=args.target,
        labels=set(split_csv(args.labels)),
        rules=rules,
        patch_bytes=patch.stat().st_size if patch.exists() else 0,
        kernel_paths=kernel_paths,
        immune_paths=rules.get("immune_paths"),
        use_gitleaks=not args.no_gitleaks,
        patch_path=patch,
        target_repo=str(target_manifest.get("repo") or ""),
        changed_files_complete=True,
    )
    if args.report:
        write_json(args.report, report)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
