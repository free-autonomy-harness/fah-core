#!/usr/bin/env python3
"""Guard: статическая проверка патча до PR.

Запускается после `git apply --index` в чистом clone на base SHA.
Проверяет пути, режимы файлов, размеры, labels и kernel-пути.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    HarnessError,
    MAX_CONFIG_BYTES,
    _read_nofollow_bytes,
    git,
    is_kernel_path,
    matches_any,
    read_json,
    split_csv,
    write_json,
)

MAX_PATCH_BYTES = 16 * 1024 * 1024

# Allowlist expression'ов ${{ secrets.* }} лежит в корне репозитория с кодом
# guard'а (trusted main в verify, checkout fah-core в publish), а не в
# сканируемом target-клоне: патч target'а не должен уметь менять конфиг скана.
GITLEAKS_CONFIG = ROOT / ".gitleaks.toml"


def load_rules(path: Path) -> dict[str, Any]:
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover
        raise HarnessError("PyYAML is required") from exc
    try:
        raw = _read_nofollow_bytes(path, MAX_CONFIG_BYTES)
        data = yaml.safe_load(raw.decode("utf-8")) or {}
    except (OSError, UnicodeDecodeError, ValueError, RecursionError, yaml.YAMLError) as exc:
        raise HarnessError(f"cannot load guard rules {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise HarnessError(f"guard rules must be a mapping: {path}")
    return data


def changed_paths(repo: Path) -> list[str]:
    """Все затронутые пути, включая оба конца rename (иначе deny обходится)."""
    proc = git(repo, "diff", "--cached", "--name-status", "-z")
    parts = [p for p in proc.stdout.split("\0")]
    paths: list[str] = []
    i = 0
    while i < len(parts):
        status = parts[i]
        i += 1
        if not status:
            continue
        if status.startswith(("R", "C")):
            if i + 1 < len(parts):
                paths.extend([parts[i], parts[i + 1]])
                i += 2
        elif i < len(parts):
            paths.append(parts[i])
            i += 1
    return [p for p in paths if p]


def file_mode(repo: Path, path: str) -> str | None:
    proc = git(repo, "ls-files", "-s", "--", path, check=False)
    line = proc.stdout.strip()
    if not line:
        return None
    return line.split()[0]


def rename_paths(path: str) -> list[str]:
    """Развернуть git-нотацию rename (`old => new`, `d/{a => b}/f`) в пути."""
    if " => " not in path:
        return [path]
    if "{" in path and "}" in path:
        prefix, rest = path.split("{", 1)
        inside, suffix = rest.split("}", 1)
        old, new = inside.split(" => ", 1)
        return [prefix + old + suffix, prefix + new + suffix]
    old, new = path.split(" => ", 1)
    return [old, new]


def numstat(repo: Path) -> tuple[dict[str, tuple[int | None, int | None]], int]:
    """Вернуть map path -> (added, deleted) и суммарное число строк."""
    proc = git(repo, "diff", "--cached", "--numstat")
    stats: dict[str, tuple[int | None, int | None]] = {}
    total = 0
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        added, deleted, path = parts[0], parts[1], "\t".join(parts[2:])
        a = int(added) if added.isdigit() else None
        d = int(deleted) if deleted.isdigit() else None
        for candidate in rename_paths(path):
            stats[candidate] = (a, d)
        if a is not None:
            total += a
        if d is not None:
            total += d
    return stats, total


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


def _added_lines_from_diff(diff_text: str) -> list[tuple[str | None, str]]:
    """Добавленные строки unified diff вместе с путём файла-источника."""
    result: list[tuple[str | None, str]] = []
    current_path: str | None = None
    in_hunk = False
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            current_path = None
            in_hunk = False
            continue
        # `+++ b/file` — заголовок только до первого hunk. Внутри hunk такая
        # строка уже является добавленным содержимым исходника.
        if not in_hunk and line.startswith("+++ "):
            current_path = _diff_target_path(line[4:])
            continue
        if line.startswith("@@"):
            in_hunk = True
            continue
        # Заголовки diff — `+++ b/file` / `+++/dev/null`; добавленная строка
        # исходника, начинающаяся с `++`, даёт diff-строку `+++...` без пробела.
        if line.startswith("+") and not (
            line.startswith("+++ ") or line == "+++/dev/null"
        ):
            result.append((current_path, line[1:]))
    return result


def added_lines_with_paths(patch_path: Path | None) -> list[tuple[str | None, str]]:
    """Добавленные строки патча вместе с путём файла-источника."""
    if not patch_path or not patch_path.exists():
        return []
    try:
        raw = _read_nofollow_bytes(patch_path, MAX_PATCH_BYTES)
    except (OSError, ValueError) as exc:
        raise HarnessError(f"cannot read patch {patch_path}: {exc}") from exc
    return _added_lines_from_diff(raw.decode("utf-8", errors="replace"))


def added_lines(patch_path: Path | None) -> list[str]:
    """Строки, добавленные патчем (без заголовков diff)."""
    return [line for _, line in added_lines_with_paths(patch_path)]


def _staged_added_lines(repo: Path) -> list[str] | None:
    """Добавленные строки staged diff; None, если diff получить не удалось.

    Без `--binary`: у бинарных файлов текстовых added lines нет, а
    base85-literal бинарного патча — не содержимое файла.
    """
    proc = subprocess.run(
        ["git", "-C", str(repo), "diff", "--cached"],
        text=True,
        errors="replace",
        capture_output=True,
    )
    if proc.returncode != 0:
        return None
    return [line for _, line in _added_lines_from_diff(proc.stdout or "")]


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

    Бинарные файлы в text-скан не попадают (см. выше), но молча не
    проходят: добавленный/изменённый бинарь в check() отклоняется по
    deny_binary (fail-closed), кроме явных allow-assets ассетов под
    лейблом allow-assets; удалённый бинарь нового содержимого не вносит.
    """
    if not shutil.which("gitleaks"):
        return []
    lines = _staged_added_lines(repo)
    if lines is None:
        # Staged diff недоступен — fallback на переданный патч, а не пропуск.
        lines = added_lines(patch_path)
    if not lines:
        return []
    cmd = [
        "gitleaks", "detect", "--pipe", "--redact", "--exit-code", "1",
        "--no-banner", "--no-color", "-v",
    ]
    # Явный --config: allowlist expression'ов не зависит от cwd/окружения.
    # Если файла нет (старый checkout), поведение прежнее — default rules,
    # но потеря allowlist'а видна в stderr, а не молчит.
    if GITLEAKS_CONFIG.is_file():
        cmd.extend(["--config", str(GITLEAKS_CONFIG)])
    else:
        print(
            f"guard: {GITLEAKS_CONFIG} is missing; gitleaks runs with default rules",
            file=sys.stderr,
        )
    proc = subprocess.run(
        cmd,
        input="\n".join(lines) + "\n",
        text=True,
        capture_output=True,
    )
    if proc.returncode == 0:
        return []
    output = (proc.stdout + "\n" + proc.stderr).strip()
    return [f"gitleaks: {output[-4000:]}"] if output else ["gitleaks: secret detected"]


def check(
    repo: Path,
    *,
    target: str,
    labels: set[str],
    rules: dict[str, Any],
    patch_bytes: int,
    kernel_paths: list[str],
    allow_paths: Iterable[str] = (),
    use_gitleaks: bool = True,
    patch_path: Path | None = None,
) -> dict[str, Any]:
    violations: list[str] = []
    approval_paths: list[str] = []
    paths = changed_paths(repo)
    stats, total_lines = numstat(repo)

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
        # .github/workflows в target запрещены; в core это kernel-путь.
        if target != "core" and not exempt and matches_any(path, deny_paths):
            violations.append(f"denied path: {path}")
        elif target == "core" and matches_any(path, [".github/workflows/**"]):
            approval_paths.append(path)
        elif not exempt and matches_any(path, [p for p in deny_paths if p != ".github/workflows/**"]):
            violations.append(f"denied path: {path}")

        if matches_any(path, protected_tests) and "allow-tests" not in labels and target != "core":
            violations.append(f"test file requires label allow-tests: {path}")
        if matches_any(path, dependency_files) and "allow-deps" not in labels:
            violations.append(f"dependency file requires label allow-deps: {path}")

        mode = file_mode(repo, path)
        if mode == "120000" and rules.get("deny_symlinks", True):
            violations.append(f"symlink denied: {path}")
        if mode == "160000" and rules.get("deny_submodules", True):
            violations.append(f"submodule denied: {path}")

        full = repo / path
        asset = (
            matches_any(path, rules.get("asset_paths", []))
            and "allow-assets" in labels
        )
        added, deleted = stats.get(path, (None, None))
        # Удалённый бинарный файл не несёт контента в патч: удалять .pyc и
        # прочие артефакты можно. Блокируем только бинарь, который остаётся
        # в дереве (добавлен/изменён); иначе cleanup бинарных артефактов был
        # бы невозможен (живой факт 2026-12-11, integrations#62).
        if (
            rules.get("deny_binary", True)
            and (added is None or deleted is None)
            and not asset
            and full.is_file()
        ):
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

        if target == "core" and is_kernel_path(path, kernel_paths):
            approval_paths.append(path)

    patterns = [str(p) for p in rules.get("deny_content_patterns", []) if str(p).strip()]
    content_scan_exclude_paths = list(rules.get("content_scan_exclude_paths", []) or [])
    if patterns and patch_path:
        try:
            compiled = [(p, re.compile(p)) for p in patterns]
        except re.error as exc:
            violations.append(f"invalid deny_content_patterns: {exc}")
        else:
            for path, line in added_lines_with_paths(patch_path):
                if path is not None and matches_any(path, content_scan_exclude_paths):
                    continue
                for source, regex in compiled:
                    if regex.search(line):
                        violations.append(f"client-side secret pattern: {source}")
                        break

    if use_gitleaks and rules.get("secrets", {}).get("gitleaks", True):
        violations.extend(gitleaks(repo, patch_path))

    return {
        "ok": not violations,
        "target": target,
        "violations": violations,
        "requires_approval": bool(approval_paths),
        "approval_paths": sorted(set(approval_paths)),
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

    target_manifest: dict[str, Any] = {}
    try:
        from scripts.common import load_target

        target_manifest = load_target(args.target)
    except HarnessError:
        target_manifest = {}

    report = check(
        repo,
        target=args.target,
        labels=set(split_csv(args.labels)),
        rules=rules,
        patch_bytes=patch.stat().st_size if patch.exists() else 0,
        kernel_paths=list(target_manifest.get("kernel_paths", [])),
        use_gitleaks=not args.no_gitleaks,
        patch_path=patch,
    )
    if args.report:
        write_json(args.report, report)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
