#!/usr/bin/env python3
"""Миграция sub-issues: привязать существующие target-issues к родителю проекта.

Дизайн — `docs/plan/SUBISSUES_DESIGN.md` (внутренний, не публикуется).
Один родитель на target = `founding_issue` из `core/targets/<alias>.yml`
(консоль #48, fain #25). Родитель — umbrella (`harness:project`), не задача.

Идемпотентность: issue с маркером `Родитель: ` в body, A/B-пары
(`<!-- ab-pair:`) и сам родитель пропускаются. Повторный прогон — no-op.
По умолчанию **dry-run** (только отчёт, без мутаций); `--apply` — реальная
линковка: native sub_issue + маркер в body + label на родителе.

Порядок мутаций — сначала native-связь, потом маркер: сбой между шагами не
оставляет issue «с маркером, но без связи»; дубль-POST страхует pre-check
через list_sub_issues (422 «already a sub-issue» не возникает). Обратный
случай (маркер есть, связь потерялась — например, от предыдущей версии
скрипта) чинится relink-путём. Fail-soft: ошибка одного issue или одного
target логируется, миграция продолжается.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import subissues  # noqa: E402
from scripts.common import (  # noqa: E402
    AB_PAIR_MARK,
    PARENT_MARK,
    PROJECT_LABEL,
    GitHub,
    TARGETS_DIR,
    issue_labels,
    load_target,
)

PROJECT_LABEL_COLOR = "fbca04"
PROJECT_LABEL_DESCRIPTION = "umbrella-ишью проекта (родитель sub-issues)"


def project_parents(aliases: list[str] | None = None) -> dict[str, int]:
    """alias -> founding_issue из targets/*.yml (архивные enabled: false — пропуск)."""
    parents: dict[str, int] = {}
    for path in sorted(TARGETS_DIR.glob("*.yml")):
        alias = path.stem
        if aliases and alias not in aliases:
            continue
        try:
            manifest = load_target(alias)
        except Exception:  # noqa: BLE001 — битый манифест не роняет миграцию
            continue
        if manifest.get("enabled") is False:
            continue
        founding = manifest.get("founding_issue")
        if founding:
            parents[alias] = int(founding)
    return parents


def should_attach(issue: dict[str, Any], alias: str, parent_number: int) -> str:
    """Причина: 'attach' или 'skipped_*'. Не мутирует."""
    number = int(issue["number"])
    if number == parent_number:
        return "skipped_parent"
    body = str(issue.get("body") or "")
    if PARENT_MARK in body:
        return "skipped_marker"
    if AB_PAIR_MARK in body:
        return "skipped_ab_pair"
    if f"target:{alias}" not in issue_labels(issue):
        return "skipped_no_target_label"
    return "attach"


def _full_issue(api: GitHub, core_repo: str, issue: dict[str, Any]) -> dict[str, Any]:
    """Полный issue: GraphQL-добор в list_issues не отдаёт ни body, ни id.

    Без body should_attach не увидит маркер/ab-pair, а PATCH по пустому
    body стёр бы содержимое issue; без id невозможен add_sub_issue.
    """
    if "body" in issue and "id" in issue:
        return issue
    return api.get_issue(core_repo, int(issue["number"]))


def _child_numbers(sub: subissues.GitHub, core_repo: str, parent_number: int) -> set[int]:
    """Номера уже привязанных детей родителя (для pre-check и relink)."""
    children = sub.list_sub_issues(core_repo, parent_number)
    return {int(child.get("number") or 0) for child in children if isinstance(child, dict)}


def attach_one(
    api: GitHub,
    sub: subissues.GitHub,
    core_repo: str,
    issue: dict[str, Any],
    alias: str,
    parent_number: int,
    apply: bool,
    *,
    linked: set[int] | None = None,
) -> str:
    """Линковка одного issue. Возвращает 'attached'/'would_attach'.

    `linked` — кэш номеров уже привязанных детей (None — не проверять).
    """
    number = int(issue["number"])
    parent_ref = f"{core_repo}#{parent_number}"
    if not apply:
        return "would_attach"
    # 1. Native sub-issue ПЕРЕД маркером: сбой между шагами оставит issue
    #    без маркера (ретрай чистый), а не «с маркером, но без связи».
    if linked is None or number not in linked:
        sub.add_sub_issue(core_repo, parent_number, int(issue["id"]))
    # 2. Маркер в body (по нему работают promote_subissues и audit_autonomy).
    body = str(issue.get("body") or "")
    api.patch(
        f"/repos/{core_repo}/issues/{number}",
        {"body": f"{body}\n\n{PARENT_MARK}{parent_ref}\n"},
    )
    # 3. Родитель — umbrella: label + живой, пока есть открытые дети.
    api.ensure_label(core_repo, PROJECT_LABEL, PROJECT_LABEL_COLOR, PROJECT_LABEL_DESCRIPTION)
    api.add_labels(core_repo, parent_number, [PROJECT_LABEL])
    parent = api.get_issue(core_repo, parent_number)
    if str(parent.get("state") or "").lower() == "closed" and issue.get("state") == "open":
        api.patch(f"/repos/{core_repo}/issues/{parent_number}", {"state": "open"})
    return "attached"


def _relink(
    sub: subissues.GitHub, core_repo: str, issue: dict[str, Any], parent_number: int, apply: bool
) -> str:
    """Довязать native-связь, если маркер уже стоит, а sub-issue потерялся."""
    if not apply:
        return "would_relink"
    sub.add_sub_issue(core_repo, parent_number, int(issue["id"]))
    return "relinked"


def migrate(
    api: GitHub,
    sub: subissues.GitHub,
    core_repo: str,
    apply: bool = False,
    aliases: list[str] | None = None,
    include_closed: bool = False,
) -> list[dict[str, Any]]:
    """Основной цикл: для каждого target с founding_issue привязать issues.

    Возвращает отчёт по каждому issue: number/alias/action.
    """
    report: list[dict[str, Any]] = []
    for alias, parent_number in project_parents(aliases).items():
        state = "all" if include_closed else "open"
        try:
            issues = api.list_issues(core_repo, labels=f"target:{alias}", state=state)
        except Exception as exc:  # noqa: BLE001 — fail-soft по дизайну
            report.append(
                {
                    "number": parent_number,
                    "alias": alias,
                    "action": f"error: list_issues: {str(exc)[:100]}",
                }
            )
            continue
        # Native-дети родителя читаются один раз на target: pre-check перед
        # POST (нет дублей) и relink для частично привязанных. Если список
        # недоступен — работаем без pre-check: дубль поймает 422 (fail-soft).
        try:
            linked: set[int] | None = _child_numbers(sub, core_repo, parent_number)
        except Exception:  # noqa: BLE001 — pre-check не обязателен для POST
            linked = None
        for issue in issues:
            number = int(issue["number"])
            try:
                issue = _full_issue(api, core_repo, issue)
                verdict = should_attach(issue, alias, parent_number)
                if verdict == "attach":
                    action = attach_one(
                        api, sub, core_repo, issue, alias, parent_number, apply,
                        linked=linked,
                    )
                    if action == "attached" and linked is not None:
                        linked.add(number)
                elif verdict == "skipped_marker" and (
                    linked is None or number not in linked
                ):
                    # Маркер есть, native-связи нет: частичный сбой
                    # прошлого прогона — довязываем (или показываем план).
                    action = _relink(sub, core_repo, issue, parent_number, apply)
                    if action == "relinked" and linked is not None:
                        linked.add(number)
                else:
                    action = verdict
            except Exception as exc:  # noqa: BLE001 — fail-soft по дизайну
                action = f"error: {str(exc)[:120]}"
            report.append({"number": number, "alias": alias, "action": action})
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default="free-autonomy-harness/harness-core")
    parser.add_argument("--alias", action="append", help="только этот target (можно несколько)")
    parser.add_argument("--apply", action="store_true", help="реальная линковка (иначе dry-run)")
    parser.add_argument("--include-closed", action="store_true", help="и закрытые issues (для полноты дерева)")
    args = parser.parse_args()
    api = GitHub()
    sub = subissues.GitHub()
    report = migrate(
        api,
        sub,
        args.repo,
        apply=args.apply,
        aliases=args.alias,
        include_closed=args.include_closed,
    )
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"[{mode}] {len(report)} issue(s)")
    for row in report:
        print(f"  #{row['number']} [{row['alias']}] {row['action']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
