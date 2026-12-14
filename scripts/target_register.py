#!/usr/bin/env python3
"""Гигиена variable-моста ``HARNESS_TARGET_<ALIAS>`` (target-register, issue #88).

Пока PR регистрации target'а не смержен, ``load_target`` читает манифест из
repo variable-моста. После merge файл ``targets/<alias>.yml`` приоритетнее
(``common.load_target``: файл первичен), поэтому мост становится устаревшим:

- ``cleanup`` — удалить мост одного alias'а после merge его PR регистрации;
- ``reconcile`` — пройти по всем мостам и удалить те, чей alias уже имеет
  файл ``targets/<alias>.yml``.

Fail-closed: мост без файла манифеста (target ещё не мигрирован) не
удаляется, ошибки API только логируются и не ломают регистрацию.

CLI::

    python3 scripts/target_register.py cleanup --repo owner/name --alias foo
    python3 scripts/target_register.py reconcile --repo owner/name [--json]
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    TARGETS_DIR,
    GitHub,
    GitHubError,
    HarnessError,
    target_variable_name,
)

BRIDGE_PREFIX = "HARNESS_TARGET_"


def log(message: str) -> None:
    print(f"target-register: {message}", file=sys.stderr)


def manifest_aliases(targets_dir: str | Path | None = None) -> list[str]:
    """Alias'ы, для которых файл ``targets/<alias>.yml`` уже существует."""
    return sorted(path.stem for path in Path(targets_dir or TARGETS_DIR).glob("*.yml"))


def bridge_variables(variable_names: Iterable[str]) -> list[str]:
    """Только имена мостов ``HARNESS_TARGET_*`` из списка repo variables."""
    return sorted(
        {
            str(name)
            for name in variable_names
            if str(name).startswith(BRIDGE_PREFIX)
        }
    )


def stale_bridge_variables(
    variable_names: Iterable[str], migrated_aliases: Iterable[str]
) -> list[str]:
    """Мосты, чьё имя совпадает с мигрированным alias'ом (без чтения значения).

    Это грубый фильтр по имени; ``reconcile`` дополнительно сверяет alias из
    JSON, чтобы не удалить мост другого alias'а с той же нормализованной
    формой имени (``my-project`` и ``my_project`` → ``MY_PROJECT``).
    """
    migrated = {target_variable_name(alias) for alias in migrated_aliases}
    return [name for name in bridge_variables(variable_names) if name in migrated]


def bridge_alias(raw: str | None) -> str | None:
    """Alias из JSON-значения моста; None, если значение не разобрать."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    alias = data.get("alias")
    return str(alias) if alias else None


def cleanup_bridge(
    api: Any,
    repo: str,
    alias: str,
    *,
    targets_dir: str | Path | None = None,
    force: bool = False,
) -> bool:
    """Удалить мост alias'а; True только при успешном удалении.

    Без ``targets/<alias>.yml`` переменная не трогается (``force`` снимает
    проверку): иначе cleanup мог бы осиротить ещё не мигрированный target.
    Ошибка API логируется и возвращает False, не пробрасываясь.
    """
    name = target_variable_name(alias)
    manifest = Path(targets_dir or TARGETS_DIR) / f"{alias}.yml"
    if not force and not manifest.exists():
        log(f"skip {name}: {manifest} отсутствует, мост ещё нужен")
        return False
    try:
        api.delete_variable(repo, name)
    except (GitHubError, HarnessError) as exc:
        log(f"warning: {name} не удалена в {repo}: {exc}")
        return False
    log(f"{name} удалена в {repo} (манифест уже в main)")
    return True


@dataclass
class ReconcileReport:
    """Итог reconcile: что видели, что удалили и что осталось."""

    aliases: list[str] = field(default_factory=list)
    bridges: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    remaining: list[str] = field(default_factory=list)
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "aliases": self.aliases,
            "bridges": self.bridges,
            "deleted": self.deleted,
            "remaining": self.remaining,
            "error": self.error,
        }


def reconcile(
    api: Any, repo: str, targets_dir: str | Path | None = None
) -> ReconcileReport:
    """Удалить мосты target'ов, у которых уже есть файл манифеста.

    Мост удаляется, только если его JSON называет alias с существующим
    ``targets/<alias>.yml``. Переменные ещё не мигрированных alias'ов, чужие
    alias'ы при коллизии нормализации имени и нечитаемые значения остаются.
    Ошибки API логируются: reconcile никогда не бросает.
    """
    aliases = manifest_aliases(targets_dir)
    migrated = set(aliases)
    report = ReconcileReport(aliases=aliases)
    try:
        variables = api.list_variables(repo)
    except (GitHubError, HarnessError) as exc:
        report.error = str(exc)
        log(f"warning: не удалось прочитать variables в {repo}: {exc}")
        return report
    report.bridges = bridge_variables(variables)
    for name in report.bridges:
        try:
            raw = api.get_variable(repo, name)
        except (GitHubError, HarnessError) as exc:
            log(f"warning: {name}: значение не прочитано ({exc}) — оставляю")
            report.remaining.append(name)
            continue
        alias = bridge_alias(raw)
        if alias is None or alias not in migrated:
            log(f"keep {name}: alias {alias!r} ещё без файла манифеста")
            report.remaining.append(name)
            continue
        try:
            api.delete_variable(repo, name)
        except (GitHubError, HarnessError) as exc:
            log(f"warning: {name} не удалена в {repo}: {exc}")
            report.remaining.append(name)
            continue
        report.deleted.append(name)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    cleanup = sub.add_parser("cleanup", help="удалить мост alias'а после merge")
    cleanup.add_argument("--repo", required=True, help="owner/name репо core")
    cleanup.add_argument("--alias", required=True)
    cleanup.add_argument("--targets-dir", default=str(TARGETS_DIR))
    cleanup.add_argument(
        "--force", action="store_true", help="удалить даже без targets/<alias>.yml"
    )

    rec = sub.add_parser("reconcile", help="удалить устаревшие мосты всех target'ов")
    rec.add_argument("--repo", required=True, help="owner/name репо core")
    rec.add_argument("--targets-dir", default=str(TARGETS_DIR))
    rec.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    api = GitHub()
    if args.command == "cleanup":
        cleanup_bridge(
            api,
            args.repo,
            args.alias,
            targets_dir=args.targets_dir,
            force=args.force,
        )
        return 0
    report = reconcile(api, args.repo, args.targets_dir)
    if args.json:
        print(json.dumps(report.as_dict(), ensure_ascii=False, sort_keys=True))
    else:
        print(
            "target-register reconcile: "
            f"targets={len(report.aliases)} bridges={len(report.bridges)} "
            f"deleted={','.join(report.deleted) or '-'} "
            f"remaining={','.join(report.remaining) or '-'}"
        )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
