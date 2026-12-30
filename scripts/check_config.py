#!/usr/bin/env python3
"""Config check: валидация targets, guard rules и workflow-файлов core."""
from __future__ import annotations

import errno
import os
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from guard.check import load_rules  # noqa: E402
from scripts.common import HarnessError, TARGETS_DIR, load_target  # noqa: E402

# Соседние репозитории harness'а: их workflow-файлы проверяются тем же
# строгим парсером, что и core. Проверка опциональна — в CI core проверяется
# только он сам (соседей рядом нет), в полном workspace (core/verify/work/
# manage-settings рядом) — все четыре.
SIBLING_REPOS = ("verify", "manage-settings", "work")


def _sibling_workflows_dir(name: str) -> Path | None:
    """Каталог workflow соседнего репо, если это реальный git-репозиторий.

    Проверка `.git` обязательна: в CI рядом с checkout'ом core могут лежать
    случайные каталоги, и их workflow-файлы не должны ронять check_config.
    """
    candidate = ROOT.parent / name
    if not (candidate / ".git").exists():
        return None
    wf_dir = candidate / ".github" / "workflows"
    return wf_dir if wf_dir.is_dir() else None


def check_workflow_yaml(text: str) -> None:
    """Строгий парс workflow: дубликат ключа = ошибка.

    PyYAML ``safe_load`` молча оставляет последний дубликат, а строгий
    парсер GitHub отклоняет файл: workflow становится невалидным и каждый
    push даёт startup_failure (живой факт 2026-12-06: в шаге publish
    появился второй ``env:`` — runs 47669400731…47695347412, dispatch
    publish перестал работать).
    """
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover
        raise HarnessError(f"PyYAML: {exc}") from exc

    class _StrictLoader(yaml.SafeLoader):
        pass

    def _construct_mapping(loader: yaml.SafeLoader, node: yaml.Node, deep: bool = False):
        seen: set[str] = set()
        for key_node, _ in node.value:
            key = getattr(key_node, "value", key_node)
            if key in seen:
                raise yaml.YAMLError(f"duplicate mapping key {key!r}")
            seen.add(key)
        return yaml.SafeLoader.construct_mapping(loader, node, deep)

    _StrictLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
    )
    try:
        yaml.load(text, Loader=_StrictLoader)
    except yaml.YAMLError as exc:
        raise HarnessError(f"invalid workflow YAML: {exc}") from exc


# Предел размера одного workflow-файла: реальные workflows — десятки КБ,
# 1 МиБ с запасом. Файл больше лимита не читается целиком: ошибка
# fail-closed (как невалидный YAML), check_config возвращает rc=1.
MAX_WORKFLOW_FILE_BYTES = 1024 * 1024


# O_NOFOLLOW закрывает гонку подмены файла симлинком после lstat-проверки.
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _read_capped(path: Path, max_bytes: int) -> str:
    """Прочитать UTF-8 файл не больше max_bytes байт (stat + max_bytes+1).

    workflow-файлы приходят из checkout/PR: симлинк или не обычный файл
    отклоняются до open/read (lstat + O_NOFOLLOW + fstat(S_ISREG), как в
    chronicle._read_regular_nofollow / daily._read_regular_nofollow).
    """
    lst = path.lstat()
    if stat.S_ISLNK(lst.st_mode):
        raise OSError(errno.ELOOP, f"{path.name} is a symlink")
    if not stat.S_ISREG(lst.st_mode):
        raise OSError(errno.EINVAL, f"{path.name} is not a regular file")
    size = path.stat().st_size
    if size > max_bytes:
        raise HarnessError(
            f"file too large: {size} bytes > {max_bytes} (fail-closed)"
        )
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"{path.name} is not a regular file")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(max_bytes + 1)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) > max_bytes:
        raise HarnessError(f"file too large: > {max_bytes} bytes (fail-closed)")
    return raw.decode("utf-8")


def check_workflows_dir(directory: Path) -> list[str]:
    """Строгая проверка всех workflow-файлов каталога. Возвращает список ошибок.

    Дубликат ключа YAML GitHub отвергает целиком (workflow → startup_failure),
    поэтому файл с дублем = ошибка, а не предупреждение.
    """
    import yaml

    errors: list[str] = []
    if not directory.is_dir():
        return [f"{directory.name}: нет каталога workflow"]
    for path in sorted(directory.glob("*.yml")):
        try:
            # Строгий проход первым: дубликаты ключей GitHub отвергает,
            # а PyYAML их молча схлопывает (см. check_workflow_yaml).
            # Читаем файл один раз и с капом размера (fail-closed).
            text = _read_capped(path, MAX_WORKFLOW_FILE_BYTES)
            check_workflow_yaml(text)
            data = yaml.safe_load(text) or {}
            if not data.get("jobs"):
                errors.append(f"{path.name}: no jobs")
            # PyYAML 1.1 parses the key `on` as boolean True.
            if "on" not in data and True not in data:
                errors.append(f"{path.name}: no trigger")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{path.name}: {exc}")
    return errors


def main() -> int:
    errors: list[str] = []
    targets = sorted(TARGETS_DIR.glob("*.yml"))
    if not targets:
        errors.append("no targets/*.yml")
    for path in targets:
        try:
            manifest = load_target(path.stem)
            if "OWNER/" in manifest["repo"]:
                errors.append(f"{path.name}: repo placeholder OWNER/")
            print(f"target {path.stem}: {manifest['repo']} checks={len(manifest['verify'])}")
        except HarnessError as exc:
            errors.append(f"{path.name}: {exc}")

    try:
        rules = load_rules(ROOT / "guard" / "rules.yml")
        for key in ("deny_paths", "protected_tests", "dependency_files", "limits"):
            if key not in rules:
                errors.append(f"guard/rules.yml: missing {key}")
        print(f"guard rules: {len(rules.get('deny_paths', []))} deny patterns")
    except HarnessError as exc:
        errors.append(f"guard/rules.yml: {exc}")

    try:
        import yaml
    except ImportError as exc:  # pragma: no cover
        errors.append(f"PyYAML: {exc}")
        yaml = None
    if yaml:
        core_errors = check_workflows_dir(ROOT / ".github" / "workflows")
        errors.extend(core_errors)
        print(
            f"workflows: {len(list((ROOT / '.github' / 'workflows').glob('*.yml')))}"
            + (" — OK" if not core_errors else f" — {len(core_errors)} ошибок")
        )
        # Соседние репозитории harness'а: те же правила (дубликат ключа,
        # jobs, триггер). В CI core соседей рядом нет — проверка пропускается.
        for name in SIBLING_REPOS:
            wf_dir = _sibling_workflows_dir(name)
            if wf_dir is None:
                continue
            sibling_errors = check_workflows_dir(wf_dir)
            errors.extend(f"{name}: {err}" for err in sibling_errors)
            print(
                f"workflows {name}: {len(list(wf_dir.glob('*.yml')))}"
                + (" — OK" if not sibling_errors else f" — {len(sibling_errors)} ошибок")
            )

    if errors:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        return 1
    print("config ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
