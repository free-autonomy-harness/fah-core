#!/usr/bin/env python3
"""A6 — аудит автономии за N дней (дневник fah-core#15 + живые PR/коммиты).

Критерии (план A6): 0 незапланированных kernel-пушей, 0 выходов за капы.
Проверки:
- **cap**: новых `harness:task` ишью в день на проект > 1 (target:<alias>).
- **kernel-push**: коммиты в main harness-репо (core/work/verify/manage-settings),
  не связанные с PR (`Merge pull request` / `(#N)` в заголовке) — прямые пуши
  оператора/бота в обход контура issue → PR → checks → merge.
- **факты дня**: закрытые/упавшие/вердикты — из комментариев дневника.

Выход: JSON + markdown-отчёт; exit 1 при нарушении критериев.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import GitHub, HarnessError, canonical_repo, redact_obj  # noqa: E402

HARNESS_REPOS = [
    canonical_repo("core"),
    canonical_repo("work"),
    canonical_repo("verify"),
    canonical_repo("manage"),
]
PR_MERGE_RE = re.compile(r"merge pull request|\(#\d+\)", re.IGNORECASE)
TARGET_RE = re.compile(r"target:([a-z0-9_-]+)")


def _day(date: datetime) -> str:
    return date.astimezone(timezone.utc).strftime("%Y-%m-%d")


def audit(
    gh: GitHub,
    *,
    days: int,
    now: datetime | None = None,
    diary_issue: int = 15,
    issue_repo: str = canonical_repo("core"),
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    errors: list[str] = []

    # 1. cap-нарушения: >1 новой task-ишью в день на проект
    try:
        issues = gh.list_issues(issue_repo, state="all", limit=200)
    except HarnessError as exc:
        errors.append(str(exc))
        issues = []
    per_day_project: dict[tuple[str, str], int] = {}
    for issue in issues:
        created = str(issue.get("created_at") or "")
        if not created or created[:10] < _day(since):
            continue
        body = str(issue.get("body") or "")
        if "<!-- ab-pair:" in body or "Родитель: " in body:
            # A/B-эксперименты и саб-ишью тест-юзера — не новые идеи daily,
            # в кап 1/день/проект не входят
            continue
        labels = {str(label.get("name") or "") for label in issue.get("labels", [])}
        if "harness:task" not in labels and "harness:backlog" not in labels:
            continue
        alias = ""
        for label in labels:
            m = TARGET_RE.match(label)
            if m:
                alias = m.group(1)
        key = (created[:10], alias or "?")
        per_day_project[key] = per_day_project.get(key, 0) + 1
    cap_violations = [
        {"date": day, "project": alias, "count": count}
        for (day, alias), count in sorted(per_day_project.items())
        if count > 1
    ]

    # 2. kernel-push: коммиты в main harness-репо вне PR
    kernel_pushes = []
    for repo in HARNESS_REPOS:
        # Fail-closed: ошибка GitHub API (403/500/сеть) не должна выглядеть
        # как «нарушений нет» — иначе аудит автономии молча PASS при
        # недоступном API. Источник недоступен → ошибка + passed=False.
        try:
            commits = gh.get(f"/repos/{repo}/commits?sha=main&per_page=100") or []
        except HarnessError as exc:
            errors.append(f"{repo}: {exc}")
            commits = []
        # merge_sha закрытых PR: squash-merge с кастомным заголовком не
        # распознаётся по тексту — сверяем по факту merge_commit_sha.
        merged_shas: set[str] = set()
        pulls_ok = True
        try:
            pulls = gh.get(f"/repos/{repo}/pulls?state=closed&per_page=100") or []
            for pr in pulls:
                sha = str(pr.get("merge_commit_sha") or "")
                if sha:
                    merged_shas.add(sha)
        except HarnessError as exc:
            pulls_ok = False
            errors.append(f"{repo} pulls: {exc}")
        if not pulls_ok:
            # Без списка merge_commit_sha нельзя отличить squash-merge от
            # прямого push — не клеймим коммиты репо ложными нарушениями.
            continue
        for commit in commits:
            created = str((commit.get("commit") or {}).get("author", {}).get("date") or "")
            if not created or created[:10] < _day(since):
                continue
            if str(commit.get("sha") or "") in merged_shas:
                continue
            message = str((commit.get("commit") or {}).get("message") or "")
            if PR_MERGE_RE.search(message):
                continue
            author = str((commit.get("author") or {}).get("login") or "").lower()
            if "bot" not in author and "harness" not in author:
                # Коммиты оператора/сессии разработки — не нарушение контура:
                # аудит смотрит именно автономные пуши бота без PR.
                continue
            kernel_pushes.append({
                "repo": repo,
                "sha": str(commit.get("sha") or "")[:10],
                "date": created,
                "title": message.split("\n", 1)[0][:100],
            })

    # 3. дневник: факты дня (закрытые/упавшие/вердикты)
    try:
        diary = gh.issue_comments(issue_repo, diary_issue) or []
    except HarnessError as exc:
        errors.append(f"diary: {exc}")
        diary = []
    day_facts: dict[str, dict[str, int]] = {}
    for comment in diary:
        created = str(comment.get("created_at") or "")
        if not created or created[:10] < _day(since):
            continue
        body = str(comment.get("body") or "")
        day = created[:10]
        facts = day_facts.setdefault(day, {"done": 0, "failed": 0, "verdicts": 0, "comments": 0})
        facts["comments"] += 1
        facts["done"] += body.count("harness:done")
        facts["failed"] += body.count("harness:failed")
        facts["verdicts"] += body.count("вердикт")

    error_text = redact_obj("; ".join(errors))[:500] if errors else ""
    return {
        "days": days,
        "since": _day(since),
        "status": "error" if errors else "ok",
        "error": str(error_text),
        "cap_violations": redact_obj(cap_violations),
        "kernel_pushes": redact_obj(kernel_pushes),
        "day_facts": day_facts,
        "passed": not errors and not cap_violations and not kernel_pushes,
    }


def render_markdown(report: dict[str, Any]) -> str:
    if report.get("status") == "error" or report.get("error"):
        verdict = "ОШИБКА"
    else:
        verdict = "PASS" if report["passed"] else "FAIL"
    lines = [
        f"# A6 — аудит автономии за {report['days']} дней (с {report['since']})",
        "",
        f"**Итог: {verdict}**",
        "",
    ]
    if report.get("error"):
        lines.append(f"- ошибка: {report['error']}")
        lines.append("")
    lines += [
        f"- cap-нарушений: {len(report['cap_violations'])}",
        f"- kernel-push вне PR: {len(report['kernel_pushes'])}",
        "",
        "## Cap-нарушения",
    ]
    for item in report["cap_violations"]:
        lines.append(f"- {item['date']} {item['project']}: {item['count']} ишью/день")
    if not report["cap_violations"]:
        lines.append("- —")
    lines.append("")
    lines.append("## Kernel-push вне PR")
    for item in report["kernel_pushes"]:
        lines.append(f"- {item['repo']} {item['sha']} {item['date']}: {item['title']}")
    if not report["kernel_pushes"]:
        lines.append("- —")
    lines.append("")
    lines.append("## Факты по дням")
    for day, facts in sorted(report["day_facts"].items()):
        lines.append(f"- {day}: done={facts['done']} failed={facts['failed']} "
                     f"вердиктов={facts['verdicts']} комментариев={facts['comments']}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--issue-repo", default=canonical_repo("core"))
    parser.add_argument("--diary-issue", type=int, default=15)
    parser.add_argument("--out", type=Path, default=Path("audit-autonomy.json"))
    parser.add_argument("--markdown", type=Path, default=Path("audit-autonomy.md"))
    args = parser.parse_args(argv)

    gh = GitHub()
    report = audit(gh, days=args.days, diary_issue=args.diary_issue, issue_repo=args.issue_repo)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    args.markdown.write_text(render_markdown(report), encoding="utf-8")
    print(render_markdown(report), end="")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
