#!/usr/bin/env python3
"""Гигиена ишью fah-core (решение владельца 2026-12-08: «это не проект,
а свалка»).

Харнес сам закрывает хлам по правилам (каждое закрытие — с комментарием
«почему»), ничего не удаляя:

- **эксперименты A/B** — тело содержит маркер ``<!-- ab-pair:...>``: данные
  пары живут в отчёте ``ab_report``/архиве, ишью после прогона больше не
  нужно → закрыть с лейблом ``harness:archive`` (старше ``--ab-age-hours``);
- **упавшие задачи** — лейбл ``harness:failed`` без активности дольше
  ``--failed-age-days``: закрыть (вернуть можно командой ``/harness retry``);
- **сухие прогоны** — лейбл ``harness:dry-run`` без ``harness:continue``
  дольше ``--dry-age-days``: PR остаётся в target, ишью закрывается;

Никогда не трогаются: дневник (``harness-diary``), активные
(``harness:active``/``harness:task``/``harness:continue``/``harness:blocked``/
``harness:needs-approval``), терминальные ``harness:give-up`` (safe exit #200:
их снимает только оператор) и молодые ишью (моложе порога возраста).
Каждое правило можно выключить флагом. ``--dry-run`` печатает план без
изменений. Секретов нет: только номера ишью и публичные заголовки.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    GIVE_UP_LABEL,
    GitHub,
    HarnessError,
    live_issue_labels,
    redact_obj,
)

KEEP_LABELS = {
    "harness-diary",
    "harness:active",
    "harness:task",
    "harness:continue",
    "harness:blocked",
    "harness:needs-approval",
    GIVE_UP_LABEL,
}
ARCHIVE_LABEL = "harness:archive"
AB_MARKER = "<!-- ab-pair:"


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)


def _age_hours(issue: dict[str, Any], now: datetime) -> float:
    stamp = str(issue.get("updated_at") or issue.get("created_at") or "")
    if not stamp:
        return 0.0
    return (now - _parse_time(stamp)).total_seconds() / 3600.0


def is_experiment(issue: dict[str, Any]) -> bool:
    return AB_MARKER in str(issue.get("body") or "")


def _issue_labels(issue: dict[str, Any]) -> set[str]:
    return {str(label.get("name") or "") for label in issue.get("labels", [])}


def plan_autocreated_done(
    issues: list[dict[str, Any]],
) -> list[tuple[int, str, str]]:
    """«Создать репо X» закрыто, когда репо создано и есть живой bootstrap.

    Репо-ишу — это короткая команда на создание, а не работа: его время
    завершается после репо/target-register, а актуальной задачей остаётся
    bootstrap. Признак: `harness:autocreated` + `target:<alias>` и открытая
    bootstrap-issue с title `[{alias}] Bootstrap ...` по тому же target.
    """
    bootstrap_aliases: set[str] = set()
    for issue in issues:
        labels = _issue_labels(issue)
        if GIVE_UP_LABEL in labels:
            # Терминальный give-up cleanup не закрывает и не использует как
            # «живой bootstrap» для закрытия чужого issue.
            continue
        title = str(issue.get("title") or "")
        if "harness:task" not in labels:
            continue
        for label in labels:
            if not label.startswith("target:"):
                continue
            alias = label.removeprefix("target:")
            if alias and title.startswith(f"[{alias}] Bootstrap "):
                bootstrap_aliases.add(alias)
    plan: list[tuple[int, str, str]] = []
    for issue in issues:
        labels = _issue_labels(issue)
        if GIVE_UP_LABEL in labels:
            continue
        if "harness:autocreated" not in labels:
            continue
        aliases = [label.removeprefix("target:") for label in labels if label.startswith("target:")]
        if len(aliases) != 1 or aliases[0] not in bootstrap_aliases:
            continue
        plan.append(
            (
                int(issue["number"]),
                f"репозиторий `{aliases[0]}` создан; актуальная работа — bootstrap-issue по target:{aliases[0]}",
                ARCHIVE_LABEL,
            )
        )
    return plan


def plan_duplicates(
    issues: list[dict[str, Any]],
) -> list[tuple[int, str, str]]:
    """Одинаковые не-A/B bootstrap/task-ишу: старшая остаётся, младшие закрываются.

    Группа строится по точному title+body, чтобы не задеть разные задачи у
    одного target. Явно исключены A/B-пары: у них бывают одинаковые title и
    близкие тела, но это две разные ноги эксперимента. Повторный success
    repo-new не должен добавлять новую задачу (фикс в repo_new) — это
    правило чинит уже существующие дубли.
    """
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for issue in issues:
        if GIVE_UP_LABEL in _issue_labels(issue):
            continue
        if is_experiment(issue):
            continue
        if int(issue.get("number") or 0) <= 0:
            continue
        key = (str(issue.get("title") or ""), str(issue.get("body") or ""))
        groups.setdefault(key, []).append(issue)
    plan: list[tuple[int, str, str]] = []
    for members in groups.values():
        if len(members) < 2:
            continue
        ordered = sorted(
            members,
            key=lambda item: (
                str(item.get("created_at") or ""),
                int(item.get("number") or 0),
            ),
        )
        canonical = ordered[0]
        for duplicate in ordered[1:]:
            plan.append(
                (
                    int(duplicate["number"]),
                    f"точный дубликат #{canonical['number']} "
                    f"(тот же title+body, target: {str(canonical.get('title') or '').split('] ', 1)[0]})",
                    ARCHIVE_LABEL,
                )
            )
    return plan


def plan_closures(
    issues: list[dict[str, Any]],
    *,
    now: datetime,
    ab_age_hours: float,
    failed_age_days: float,
    dry_age_days: float,
    close_failed: bool = True,
    close_dry: bool = True,
    existing_repos: set[str] | None = None,
) -> list[tuple[int, str, str]]:
    """Вернуть [(number, reason, label_to_add)] — план закрытия, без изменений."""
    plan: list[tuple[int, str, str]] = []
    finished = {number for number, _reason, _label in plan_autocreated_done(issues)}
    plan.extend(plan_autocreated_done(issues))
    duplicate_numbers = {number for number, _reason, _label in plan_duplicates(issues)}
    plan.extend(plan_duplicates(issues))
    for issue in issues:
        number = int(issue["number"])
        if number in duplicate_numbers or number in finished:
            continue
        labels = {str(label.get("name") or "") for label in issue.get("labels", [])}
        number = int(issue["number"])
        if GIVE_UP_LABEL in labels:
            # Терминальный safe exit (#200) — раньше любых правил (orphan/A/B/
            # failed/dry): cleanup никогда не закрывает give-up issue.
            continue
        if number in duplicate_numbers:
            continue
        age_h = _age_hours(issue, now)
        # Target-репо удалено — ишью невыполнимо, закрываем независимо от лейблов.
        # Важно: это правило ТОЛЬКО для A/B-экспериментов. Новые target'ы
        # легитимно существуют до merge register-PR (variable-мост), и их
        # манифеста ещё нет в core/targets/*.yml — иначе cleanup закроет их
        # реальные bootstrap-задачи как «удалённое target-репо».
        if (
            is_experiment(issue)
            and existing_repos is not None
            and is_experiment_orphan(issue, existing_repos)
        ):
            plan.append((number, "target-репо удалено (решение владельца) — задача невыполнима", ARCHIVE_LABEL))
            continue
        # Эксперименты A/B проверяются ПЕРВЫМИ: их ишью бывают и с
        # harness:task/dry-run/continue — после прогона это всё равно хлам.
        # Непрогнанные пары (harness:backlog без dry-run/failed) НЕ трогаем —
        # они должны успеть запуститься (решение владельца 2026-12-08).
        if is_experiment(issue):
            # Эксперимент — временное ишью. Архивируем по возрасту, если оно
            # не в активной работе (active/continue). Resume сбрасывает
            # dry-run/failed лейблы и обновляет updated_at — поэтому возраст
            # эксперимента считаем от created_at, а не от последней активности.
            active = bool({"harness:active", "harness:continue"} & labels)
            created = str(issue.get("created_at") or "")
            age_created = (now - _parse_time(created)).total_seconds() / 3600.0 if created else age_h
            # Архивируем только ПРОГНАННЫЕ эксперименты: dry-run/backlog ставится
            # и при ПОДГОТОВКЕ пары, поэтому сам по себе не доказывает прогон.
            # Признак завершённой работы — опубликованный agent summary. Без него
            # pair17+ могут быть ошибочно архивированы до первого запуска.
            ran = "<!-- harness-summary" in str(issue.get("body") or "")
            if not active and age_created >= ab_age_hours and ran:
                plan.append((number, "A/B-эксперимент: данные пары собраны, ишью больше не нужно", ARCHIVE_LABEL))
            continue
        if labels & KEEP_LABELS - {"harness:continue"}:
            continue
        if close_failed and "harness:failed" in labels and age_h >= failed_age_days * 24:
            plan.append((number, "задача упала и неактивна дольше порога; вернуть: /harness retry", ARCHIVE_LABEL))
            continue
        if close_dry and "harness:dry-run" in labels and "harness:continue" not in labels and age_h >= dry_age_days * 24:
            plan.append((number, "dry-run прогон завершён, PR остаётся в target; ишью закрыто за давностью", ARCHIVE_LABEL))
    return plan


def is_experiment(issue: dict[str, Any]) -> bool:
    return AB_MARKER in str(issue.get("body") or "")


def is_experiment_orphan(issue: dict[str, Any], existing_repos: set[str]) -> bool:
    """Ишью, чьё target-репо удалено (решение владельца: sandbox/lab стёрты)."""
    for label in issue.get("labels", []):
        name = str(label.get("name") or "")
        if name.startswith("target:"):
            alias = name[len("target:"):]
            if alias and alias not in existing_repos:
                return True
    return False


def run_cleanup(
    gh: GitHub,
    repo: str,
    *,
    now: datetime,
    ab_age_hours: float,
    failed_age_days: float,
    dry_age_days: float,
    dry_run: bool = False,
    close_failed: bool = True,
    close_dry: bool = True,
    existing_repos: set[str] | None = None,
) -> dict[str, Any]:
    issues = gh.list_issues(repo, state="open", limit=100)
    if existing_repos is None:
        # Целевые репо, которые существуют: aliases из core/targets/*.yml
        targets_dir = ROOT / "targets"
        existing_repos = {path.stem for path in targets_dir.glob("*.yml")}
    plan = plan_closures(
        issues,
        now=now,
        ab_age_hours=ab_age_hours,
        failed_age_days=failed_age_days,
        dry_age_days=dry_age_days,
        close_failed=close_failed,
        close_dry=close_dry,
        existing_repos=existing_repos,
    )
    closed = []
    if not dry_run:
        for number, reason, label in plan:
            # План построен по snapshot list_issues: give-up мог появиться
            # между планом и закрытием. Перечитываем live-labels и в сомнении
            # (ошибка чтения / give-up) закрытие пропускаем — fail-closed,
            # следующий прогон перепроверит.
            try:
                live = live_issue_labels(gh, repo, number)
            except Exception as exc:  # noqa: BLE001
                print(
                    f"issues-cleanup: #{number} live labels unavailable ({exc}); skip",
                    file=sys.stderr,
                )
                continue
            if GIVE_UP_LABEL in live:
                print(
                    f"issues-cleanup: #{number} harness:give-up terminal; skip",
                    file=sys.stderr,
                )
                continue
            comment = (
                f"Гигиена ишью (issues-cleanup): закрыто автоматически.\n\n"
                f"Причина: {reason}\n\n"
                f"Данные эксперимента живут в отчёте A/B и дневнике #15; "
                f"вернуть задачу в работу: снять лейблы и поставить `harness:task` "
                f"(или комментарий `/harness retry` для упавшей)."
            )
            gh.post(f"/repos/{repo}/issues/{number}/comments", {"body": comment})
            try:
                gh.post(f"/repos/{repo}/issues/{number}/labels", {"labels": [label]})
            except HarnessError:
                pass  # лейбл может не существовать — закрытие важнее
            gh.patch(f"/repos/{repo}/issues/{number}", {"state": "closed"})
            closed.append(number)
    return {
        "repo": repo,
        "dry_run": dry_run,
        "planned": redact_obj([{"number": n, "reason": r} for n, r, _ in plan]),
        "closed": closed,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default="free-autonomy-harness/fah-core")
    parser.add_argument("--ab-age-hours", type=float, default=24.0)
    parser.add_argument("--failed-age-days", type=float, default=3.0)
    parser.add_argument("--dry-age-days", type=float, default=3.0)
    parser.add_argument("--no-failed", action="store_true", help="не закрывать упавшие")
    parser.add_argument("--no-dry", action="store_true", help="не закрывать сухие прогоны")
    parser.add_argument("--dry-run", action="store_true", help="только план, без изменений")
    args = parser.parse_args(argv)

    gh = GitHub()
    result = run_cleanup(
        gh,
        args.repo,
        now=datetime.now(timezone.utc),
        ab_age_hours=args.ab_age_hours,
        failed_age_days=args.failed_age_days,
        dry_age_days=args.dry_age_days,
        dry_run=args.dry_run,
        close_failed=not args.no_failed,
        close_dry=not args.no_dry,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
