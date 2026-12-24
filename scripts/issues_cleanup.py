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
``harness:needs-approval``/``harness:keep``), терминальные ``harness:give-up``
(safe exit #200: их снимает только оператор) и молодые ишью (моложе порога
возраста).
Каждое правило можно выключить флагом. ``--dry-run`` печатает план без
изменений. Секретов нет: только номера ишью и публичные заголовки.
"""
from __future__ import annotations

import argparse
import json
import math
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
    canonical_repo,
    redact_obj,
)

ACTIVE_LABELS = {
    "harness:active",
    "harness:continue",
    "harness:blocked",
    "harness:needs-approval",
}
KEEP_LABELS = {
    "harness-diary",
    "harness:keep",
    "harness:task",
    # Запаркованный publish ждёт Depends-on: закрывать его за давностью
    # нельзя — resume_publish повторит publish, когда зависимости выполнены.
    "harness:publish",
    # Терминальный give-up (safe exit #200): cleanup не закрывает, снимает
    # только оператор.
    GIVE_UP_LABEL,
} | ACTIVE_LABELS
# Лейблы, защищающие ишью там, где harness:task не защищает (A/B-эксперимент,
# дубликат, пере-проверка перед закрытием): active-работа, явный keep, дневник.
PROTECTED_LABELS = KEEP_LABELS - {"harness:task"}
# Дубликат можно закрыть даже у task-ишью (это и есть работа), но нельзя
# трогать ишью в активной работе, заблокированное, ожидающее approval или
# явно защищённое harness:keep.
DUPLICATE_KEEP_LABELS = PROTECTED_LABELS
ARCHIVE_LABEL = "harness:archive"
AB_MARKER = "<!-- ab-pair:"


def _validate_thresholds(
    *,
    ab_age_hours: float,
    failed_age_days: float,
    dry_age_days: float,
) -> None:
    """Пороги возраста не бывают отрицательными/NaN: иначе правило сработает
    немедленно и закроет свежие ишью."""
    for name, value in (
        ("ab_age_hours", ab_age_hours),
        ("failed_age_days", failed_age_days),
        ("dry_age_days", dry_age_days),
    ):
        number = float(value)
        if not math.isfinite(number) or number < 0:
            raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")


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
        # Bootstrap может висеть как обычная task-ишью или как project-umbrella
        # (harness:project): оба варианта означают, что репо уже в работе.
        if not ({"harness:task", "harness:project"} & labels):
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
        if labels & PROTECTED_LABELS:
            # Ишью в работе/под защитой не закрываем, даже если bootstrap жив:
            # publish ждёт Depends-on, дневник и keep не трогаются, give-up
            # терминален (снят выше).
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
        if _issue_labels(issue) & DUPLICATE_KEEP_LABELS:
            # Активная/заблокированная/защищённая harness:keep ишью не может
            # быть закрыта как дубль, даже если title+body совпали.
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
    _validate_thresholds(
        ab_age_hours=ab_age_hours,
        failed_age_days=failed_age_days,
        dry_age_days=dry_age_days,
    )
    if existing_repos is not None and not existing_repos:
        # Пустой реестр target'ов означает «не знаем, какие репо существуют»,
        # а не «все репо удалены»: иначе cleanup закрыл бы живые задачи.
        existing_repos = None
    plan: list[tuple[int, str, str]] = []
    seen: set[int] = set()

    def add(entry: tuple[int, str, str]) -> None:
        """Одна issue попадает в план не больше одного раза."""
        if entry[0] in seen:
            return
        seen.add(entry[0])
        plan.append(entry)

    for entry in plan_autocreated_done(issues):
        add(entry)
    for entry in plan_duplicates(issues):
        add(entry)
    for issue in issues:
        number = int(issue["number"])
        if number in seen:
            continue
        labels = _issue_labels(issue)
        if GIVE_UP_LABEL in labels:
            # Терминальный safe exit (#200) — раньше любых правил (orphan/A/B/
            # failed/dry): cleanup никогда не закрывает give-up issue.
            continue
        age_h = _age_hours(issue, now)
        active = bool(ACTIVE_LABELS & labels)
        # Target-репо удалено — ишью невыполнимо. Но правило НЕ срабатывает
        # раньше active/KEEP: ишью в работе (active/continue/blocked/approval)
        # или защищённое harness:keep не закрываем.
        # Важно: это правило ТОЛЬКО для A/B-экспериментов. Новые target'ы
        # легитимно существуют до merge register-PR (variable-мост), и их
        # манифеста ещё нет в core/targets/*.yml — иначе cleanup закроет их
        # реальные bootstrap-задачи как «удалённое target-репо».
        if (
            is_experiment(issue)
            and existing_repos is not None
            and not active
            and "harness:keep" not in labels
            and is_experiment_orphan(issue, existing_repos)
        ):
            add((number, "target-репо удалено (решение владельца) — задача невыполнима", ARCHIVE_LABEL))
            continue
        # Эксперименты A/B проверяются ПЕРВЫМИ: их ишью бывают и с
        # harness:task/dry-run/continue — после прогона это всё равно хлам.
        # Непрогнанные пары (harness:backlog без dry-run/failed) НЕ трогаем —
        # они должны успеть запуститься (решение владельца 2026-12-08).
        if is_experiment(issue):
            # Эксперимент — временное ишью. Архивируем по возрасту, если оно
            # не в активной работе и не защищено KEEP. Resume сбрасывает
            # dry-run/failed лейблы и обновляет updated_at — поэтому возраст
            # эксперимента считаем от created_at, а не от последней активности.
            created = str(issue.get("created_at") or "")
            age_created = (now - _parse_time(created)).total_seconds() / 3600.0 if created else age_h
            # Архивируем только ПРОГНАННЫЕ эксперименты: dry-run/backlog ставится
            # и при ПОДГОТОВКЕ пары, поэтому сам по себе не доказывает прогон.
            # Признак завершённой работы — опубликованный agent summary. Без него
            # pair17+ могут быть ошибочно архивированы до первого запуска.
            ran = "<!-- harness-summary" in str(issue.get("body") or "")
            # harness:keep/дневник сильнее возраста: явный KEEP защищает даже
            # A/B-эксперимент. harness:task сюда не входит намеренно: пары
            # живут как task-ишью и после прогона всё равно архивируются.
            protected = bool(labels & PROTECTED_LABELS)
            if not protected and age_created >= ab_age_hours and ran:
                add((number, "A/B-эксперимент: данные пары собраны, ишью больше не нужно", ARCHIVE_LABEL))
            continue
        if labels & KEEP_LABELS:
            # harness:continue здесь тоже защищает: failed+continue не закрываем.
            continue
        if close_failed and "harness:failed" in labels and age_h >= failed_age_days * 24:
            add((number, "задача упала и неактивна дольше порога; вернуть: /harness retry", ARCHIVE_LABEL))
            continue
        if close_dry and "harness:dry-run" in labels and age_h >= dry_age_days * 24:
            add((number, "dry-run прогон завершён, PR остаётся в target; ишью закрыто за давностью", ARCHIVE_LABEL))
    return plan


def is_experiment_orphan(issue: dict[str, Any], existing_repos: set[str]) -> bool:
    """Ишью, чьё target-репо удалено (решение владельца: sandbox/lab стёрты)."""
    for label in issue.get("labels", []):
        name = str(label.get("name") or "")
        if name.startswith("target:"):
            alias = name[len("target:"):]
            if alias and alias not in existing_repos:
                return True
    return False


def _known_target_aliases() -> set[str]:
    """Aliases из core/targets/*.yml; пусто = реестр неизвестен, не «всё удалено»."""
    return {path.stem for path in (ROOT / "targets").glob("*.yml")}


def _closure_comment(reason: str) -> str:
    """Комментарий к закрытию: причина + подсказка, как вернуть работу."""
    if reason.startswith("A/B-эксперимент"):
        hint = "Данные эксперимента живут в отчёте A/B и дневнике #15; ишью больше не нужно."
    elif "target-репо удалено" in reason:
        hint = "Target-репозиторий удалён; если работа нужна снова, заведи задачу на живой target."
    elif "упала" in reason:
        hint = "Вернуть задачу в работу: `/harness retry` (или снять `harness:failed`)."
    elif "dry-run" in reason:
        hint = "PR остаётся в target-репозитории; ишью закрыто только как след dry-run прогона."
    elif "дубликат" in reason:
        hint = "Работа продолжается в старшей ишью; эту можно не дублировать."
    elif "репозиторий" in reason and "создан" in reason:
        hint = "Создание репо завершено; актуальная работа идёт в bootstrap-ишью."
    else:
        hint = "Вернуть задачу в работу: снять лейблы и поставить `harness:task`."
    return (
        "Гигиена ишью (issues-cleanup): закрыто автоматически.\n\n"
        f"Причина: {reason}\n\n{hint}"
    )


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
    _validate_thresholds(
        ab_age_hours=ab_age_hours,
        failed_age_days=failed_age_days,
        dry_age_days=dry_age_days,
    )
    # limit="all": гигиена обязана видеть все открытые ишью, а не первые 100.
    issues = gh.list_issues(repo, state="open", limit="all")
    if existing_repos is None:
        # Целевые репо: aliases из core/targets/*.yml. Пустой реестр означает
        # «неизвестно», поэтому orphan-правило выключается, а не закрывает всё.
        existing_repos = _known_target_aliases() or None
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
    closed: list[int] = []
    skipped: list[int] = []
    if not dry_run:
        for number, reason, label in plan:
            # Между планированием и закрытием ишью могли закрыть, переоткрыть
            # в работу или отредактировать: состояние пере-проверяем по API.
            try:
                current = gh.get(f"/repos/{repo}/issues/{number}")
            except HarnessError:
                skipped.append(number)
                continue
            if not isinstance(current, dict) or str(current.get("state") or "").lower() != "open":
                skipped.append(number)
                continue
            # ... и лейблы: ишью могли переоткрыть в работу или защитить KEEP
            # уже после планирования. harness:task не блокирует: дубликаты
            # task-ишью закрывать можно (это и есть работа). harness:give-up
            # терминален (#200) и входит в PROTECTED_LABELS — закрытие
            # пропускается, снимает его только оператор.
            if _issue_labels(current) & PROTECTED_LABELS:
                skipped.append(number)
                continue
            # Сбой одного комментария не должен обрывать закрытие остальных.
            try:
                gh.post(
                    f"/repos/{repo}/issues/{number}/comments",
                    {"body": _closure_comment(reason)},
                )
            except HarnessError:
                skipped.append(number)
                continue
            try:
                gh.post(f"/repos/{repo}/issues/{number}/labels", {"labels": [label]})
            except HarnessError:
                pass  # лейбл может не существовать — закрытие важнее
            payload: dict[str, Any] = {"state": "closed"}
            if label == ARCHIVE_LABEL:
                # Архив = работа не выполнена, а закрыта как неактуальная.
                payload["state_reason"] = "not_planned"
            gh.patch(f"/repos/{repo}/issues/{number}", payload)
            closed.append(number)
    return {
        "repo": repo,
        "dry_run": dry_run,
        "planned": redact_obj([{"number": n, "reason": r} for n, r, _ in plan]),
        "closed": closed,
        "skipped": skipped,
    }


def _threshold(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"не число: {value!r}") from exc
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError(
            f"порог должен быть конечным и неотрицательным: {value!r}"
        )
    return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=canonical_repo("core"))
    parser.add_argument("--ab-age-hours", type=_threshold, default=24.0)
    parser.add_argument("--failed-age-days", type=_threshold, default=3.0)
    parser.add_argument("--dry-age-days", type=_threshold, default=3.0)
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
