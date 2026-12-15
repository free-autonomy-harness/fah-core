#!/usr/bin/env python3
"""P2.9: проектный отчёт для человека — «что произошло с живыми проектами».

Проблема (формулировка владельца 2026-12-07): коммиты в sandbox/lab есть,
issues закрыты, и непонятно, что вообще произошло. Разрозненные артефакты
(PR в target-репо, merge sha, закрытые issue в core, вердикты тест-юзера на
founding-issue) никто не складывал в одну картинку.

Скрипт собирает по каждому target-проекту и рендерит короткий markdown:

- последний вердикт тестирующего юзера на founding-issue (✅/⚠️ + дата);
- слитые PR (новые сверху): PR → задача (issue из ветки `harness/issue-N`
  или `harness/spec-N`) → merge sha;
- свежие коммиты main (в т.ч. вне PR-мержей — scaffold/bot-коммиты);
- задачи проекта: открытые (очередь) и закрытые (сделано).

Только сбор фактов и рендер — решений скрипт не принимает. Самодостаточен:
только stdlib; GitHub-клиент инжектится (утка, как в `scripts/daily.py`).

CLI::

    python scripts/project_report.py --issue-repo o/core \
        --targets core/targets --out report.md [--comment-issue N]

При ``--comment-issue`` отчёт публикуется комментарием в дневник; при
``--comment-if-changed`` — только если текст изменился относительно последнего
комментария с маркером (сравнение без «плавающей» даты заголовка).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

API_URL = "https://api.github.com"
USER_AGENT = "free-autonomy-harness"
ACCEPT = "application/vnd.github+json"
API_VERSION = "2022-11-28"
REQUEST_TIMEOUT = 30

# Маркер проектного отчёта в дневнике (P2.9): по нему дневной дайджест и
# архиватор (`scripts/diary_archive.py`) опознают однотипные комментарии.
PROJECT_REPORT_MARKER = "<!-- harness-project-report v1 -->"

PRS_LIMIT = 12
COMMITS_LIMIT = 10
# Сколько строк списка показывает отчёт. Списки задач и PR собираются полностью
# (счётчики в отчёте — настоящие числа), а компактный вид даёт рендер:
# верхушка списка + «…и ещё M».
ISSUES_RENDER_LIMIT = 5
# Дневник разрастается: для поиска последнего отчёта первой страницы REST
# недостаточно (GitHub отдаёт комментарии от старых к новым).
MAX_COMMENT_PAGES = 20
# Вердикт тест-юзера: `## ✅ Тестовый пользователь: …` / `## ⚠️ Тестовый
# пользователь: …` на founding-issue (пишет `work / test-user`).
VERDICT_OK = "✅"
VERDICT_WARN = "⚠️"
VERDICT_TITLE = "Тестовый пользователь"
EXCERPT_LIMIT = 220
# Ветка PR → задача (issue в репо задач). Харнес называет ветки так:
#   `harness/issue-<N>` / `harness/issue-<N>-continue` / `harness/issue-<N>-<run_id>`
#   (ветки кода, publish/publish-retry) и `harness/spec-<N>` (ветка SPEC.md).
# Живой баг (2026-12-08): ловили только `harness/spec-N`, поэтому все кодовые
# PR показывались как «без привязанной задачи» (в живом отчёте sandbox#10 —
# задача #13, sandbox#8 — задача #10). Реверт-ветки (`revert-...-harness/...`)
# задачей не считаются — якорь `^harness/`.
BRANCH_ISSUE_RE = re.compile(r"^harness/(?:issue|spec)-(\d+)(?:[-/].*)?$")



class GitHubError(RuntimeError):
    """Ошибка GitHub API (статус и URL), безопасная для показа в логах."""


class GitHub:
    """Минимальный клиент GitHub API (тот же стиль, что в scripts/daily.py)."""

    def __init__(self, token: str | None = None, api: str = API_URL) -> None:
        self.token = token or os.environ.get("GH_TOKEN", "")
        self.api = api.rstrip("/")

    def _request(self, method: str, path: str, data: Any = None) -> Any:
        url = path if path.startswith("http") else self.api + path
        body = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request(url, data=body, method=method)
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", ACCEPT)
        req.add_header("X-GitHub-Api-Version", API_VERSION)
        req.add_header("User-Agent", USER_AGENT)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            raise GitHubError(f"HTTP {exc.code} for {url}: {exc.read()[:200]!r}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise GitHubError(f"network error for {url}: {exc}") from exc

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return self._request("GET", f"/repos/{repo}/issues/{int(number)}") or {}

    def issue_comments(
        self, repo: str, number: int, per_page: int = 100
    ) -> list[dict[str, Any]]:
        """Все комментарии issue: последний отчёт может быть не на 1-й странице."""
        comments: list[dict[str, Any]] = []
        for page in range(1, MAX_COMMENT_PAGES + 1):
            data = self._request(
                "GET",
                f"/repos/{repo}/issues/{int(number)}/comments"
                f"?per_page={int(per_page)}&page={page}",
            )
            if not isinstance(data, list):
                break
            comments.extend(item for item in data if isinstance(item, dict))
            if len(data) < per_page:
                break
        return comments

    def list_pulls(self, repo: str, state: str = "closed", per_page: int = 100) -> list[dict[str, Any]]:
        data = self._request(
            "GET", f"/repos/{repo}/pulls?state={state}&per_page={per_page}&sort=updated&direction=desc"
        )
        return data if isinstance(data, list) else []

    def list_commits(self, repo: str, sha: str = "main", per_page: int = 30) -> list[dict[str, Any]]:
        data = self._request(
            "GET", f"/repos/{repo}/commits?sha={sha}&per_page={per_page}"
        )
        return data if isinstance(data, list) else []

    def list_target_issues(
        self, repo: str, alias: str, per_page: int = 100
    ) -> list[dict[str, Any]]:
        """Все issue проекта (открытые и закрытые) с лейблом target:<alias>."""
        data = self._request(
            "GET",
            f"/repos/{repo}/issues?state=all&labels=target:{alias}"
            f"&per_page={per_page}&sort=created&direction=desc",
        )
        return [
            i for i in data
            if isinstance(i, dict) and not i.get("pull_request")
        ]

    def comment(self, repo: str, number: int, body: str) -> Any:
        """Комментарий в issue: POST /repos/{repo}/issues/{number}/comments."""
        return self._request(
            "POST", f"/repos/{repo}/issues/{int(number)}/comments", {"body": body}
        )


def load_projects(targets_dir: Path) -> list[dict[str, Any]]:
    """Манифесты target-проектов: alias, repo, founding_issue, url (если есть)."""
    try:
        import yaml  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("PyYAML is required for --targets") from exc

    projects: list[dict[str, Any]] = []
    for path in sorted(targets_dir.glob("*.yml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(doc, dict) or not doc.get("repo"):
            continue
        # Архивные target'ы (sandbox/lab) — фикстуры: их репозиториев нет,
        # отчёт не должен ходить в 404 на каждом прогоне.
        if doc.get("enabled") is False:
            continue
        deployment = doc.get("deployment") or {}
        projects.append({
            "alias": str(doc.get("alias") or path.stem),
            "repo": str(doc["repo"]),
            "founding_issue": int(doc.get("founding_issue") or 0),
            "url": str(deployment.get("url") or ""),
        })
    return projects


def _issue_from_head_ref(head_ref: str) -> int:
    """Номер задачи (issue) из имени ветки PR; 0 — ветка не харнесовская."""
    match = BRANCH_ISSUE_RE.match(str(head_ref or ""))
    return int(match.group(1)) if match else 0


def collect_merged_prs(
    gh: Any, target_repo: str, *, limit: int | None = PRS_LIMIT
) -> list[dict[str, Any]]:
    """Слитые PR проекта, новые сверху; issue берём из ветки `harness/...`.

    ``limit=None`` — без обрезки: счётчик «всего слито PR» в отчёте должен
    показывать настоящее число, а не число показанных строк (согласованность
    отчётов, P4.3). Обрезка до ``PRS_LIMIT`` делается при отрисовке, и о ней
    сказано в тексте («…и ещё M»).
    """
    out: list[dict[str, Any]] = []
    for pr in gh.list_pulls(target_repo, state="closed"):
        if not pr.get("merged_at"):
            continue
        out.append({
            "number": int(pr.get("number") or 0),
            "title": str(pr.get("title") or ""),
            "merged_at": str(pr.get("merged_at") or ""),
            "merge_sha": str(pr.get("merge_commit_sha") or ""),
            "url": str(pr.get("html_url") or ""),
            "issue": _issue_from_head_ref((pr.get("head") or {}).get("ref") or ""),
        })
        if limit is not None and len(out) >= limit:
            break
    return out


def collect_recent_commits(
    gh: Any, target_repo: str, *, limit: int = COMMITS_LIMIT
) -> list[dict[str, Any]]:
    """Свежие коммиты main: sha7, дата, автор, первая строка сообщения."""
    out: list[dict[str, Any]] = []
    for commit in gh.list_commits(target_repo):
        info = commit.get("commit") or {}
        message = str(info.get("message") or "").splitlines()
        out.append({
            "sha": str(commit.get("sha") or "")[:7],
            "date": str((info.get("author") or {}).get("date") or ""),
            "author": str(((commit.get("author") or {}).get("login")) or "unknown"),
            "message": (message[0] if message else "")[:120],
        })
        if len(out) >= limit:
            break
    return out


def collect_last_verdict(
    gh: Any, issue_repo: str, founding_issue: int
) -> dict[str, Any] | None:
    """Последний вердикт тест-юзера на founding-issue (✅/⚠️)."""
    if not founding_issue:
        return None
    try:
        comments = gh.issue_comments(issue_repo, int(founding_issue))
    except GitHubError:
        return None
    for comment in reversed(comments):
        body = str(comment.get("body") or "")
        if VERDICT_TITLE not in body:
            continue
        ok = VERDICT_OK in body.splitlines()[0] if body.splitlines() else VERDICT_OK in body
        excerpt = " ".join(body.split())[:EXCERPT_LIMIT]
        return {
            "at": str(comment.get("created_at") or ""),
            "ok": ok,
            "url": str(comment.get("html_url") or ""),
            "excerpt": excerpt,
        }
    return None


def collect_project_activity(
    gh: Any,
    issue_repo: str,
    project: dict[str, Any],
    *,
    commits_limit: int = COMMITS_LIMIT,
) -> dict[str, Any]:
    """Сводка одного проекта: задачи, PR, коммиты, вердикт тест-юзера.

    Списки задач и PR собираются полностью: счётчики отчёта («Закрытые задачи
    (N)», «всего слито PR: N», «в работе задач: N») обязаны совпадать с
    фактическим числом, иначе отчёт противоречит сам себе (P4.3). Компактный
    вид даёт рендер: верхушка списка + «…и ещё M».
    """
    alias = str(project.get("alias") or "")
    repo = str(project.get("repo") or "")
    issues = gh.list_target_issues(issue_repo, alias)
    open_issues = [
        {"number": int(i["number"]), "title": str(i.get("title") or ""),
         "url": str(i.get("html_url") or "")}
        for i in issues if i.get("state") == "open"
    ]
    closed_issues = [
        {"number": int(i["number"]), "title": str(i.get("title") or ""),
         "url": str(i.get("html_url") or ""),
         "closed_at": str(i.get("closed_at") or "")}
        for i in issues if i.get("state") == "closed"
    ]
    titles = {item["number"]: item["title"] for item in open_issues + closed_issues}
    prs = collect_merged_prs(gh, repo, limit=None)
    for pr in prs:
        pr["issue_title"] = titles.get(pr["issue"], "")
    return {
        "alias": alias,
        "repo": repo,
        "url": str(project.get("url") or ""),
        "founding_issue": int(project.get("founding_issue") or 0),
        "verdict": collect_last_verdict(gh, issue_repo, int(project.get("founding_issue") or 0)),
        "open_issues": open_issues,
        "closed_issues": closed_issues,
        "prs": prs,
        "commits": collect_recent_commits(gh, repo, limit=commits_limit),
    }


def build_report(
    gh: Any, issue_repo: str, projects: list[dict[str, Any]], **kwargs: Any
) -> list[dict[str, Any]]:
    return [
        collect_project_activity(gh, issue_repo, project, **kwargs)
        for project in projects
    ]


def _fmt_date(value: str) -> str:
    return (value or "").replace("T", " ")[:16] or "—"


def _closed_issues_line(closed_issues: list[dict[str, Any]]) -> str:
    """Согласованная строка «Закрытые задачи (N): …» с «…и ещё M».

    N — настоящее число закрытых задач проекта, а список урезан до
    ``ISSUES_RENDER_LIMIT`` строк; остаток объявлен явно, чтобы счётчик не
    противоречил списку.
    """
    shown = closed_issues[:ISSUES_RENDER_LIMIT]
    rendered = ", ".join(f"#{i['number']} {i['title']}" for i in shown)
    more = len(closed_issues) - len(shown)
    return (
        f"Закрытые задачи ({len(closed_issues)}): {rendered}"
        + (f" …и ещё {more}" if more > 0 else "")
    )


def render_project(project: dict[str, Any]) -> str:
    alias = project["alias"]
    open_issues = project.get("open_issues") or []
    closed_issues = project.get("closed_issues") or []
    prs = project.get("prs") or []
    verdict = project.get("verdict")

    # Суть одной строкой, человеческим языком.
    summary_parts: list[str] = []
    if prs:
        last = prs[0]
        task = f"#{last['issue']}" if last.get("issue") else "без привязанной задачи"
        summary_parts.append(
            f"всего слито PR: {len(prs)}; последний — #{last['number']} "
            f"({task}, {_fmt_date(last['merged_at'])})"
        )
    else:
        summary_parts.append("PR пока не сливались")
    if verdict:
        mark = "тест-юзер подтвердил результат ✅" if verdict.get("ok") \
            else "тест-юзер нашёл расхождения ⚠️"
        summary_parts.append(f"{mark} ({_fmt_date(verdict.get('at', ''))})")
    if open_issues:
        summary_parts.append(f"в работе задач: {len(open_issues)}")
    else:
        summary_parts.append("в работе задач нет")
    lines = [
        f"### {alias} — {project.get('url') or f'`{project['repo']}`'}",
        f"**Итог:** {'; '.join(summary_parts)}.",
    ]

    if verdict:
        lines.append(f"> {verdict.get('excerpt', '')}")

    if open_issues:
        lines.append("")
        lines.append("Сейчас в работе:")
        for item in open_issues[:ISSUES_RENDER_LIMIT]:
            lines.append(f"- [#{item['number']}]({item['url']}) — {item['title']}")
        if len(open_issues) > ISSUES_RENDER_LIMIT:
            lines.append(
                f"- …и ещё {len(open_issues) - ISSUES_RENDER_LIMIT} (см. репо задач)"
            )

    if prs:
        lines.append("")
        lines.append("Что слито (новые сверху; sha — коммит в проекте):")
        lines.append("| дата | PR | задача | sha |")
        lines.append("|---|---|---|---|")
        for pr in prs[:PRS_LIMIT]:
            issue = pr.get("issue") or 0
            # Вертикальная черта в заголовке issue ломает markdown-таблицу.
            issue_title = str(pr.get("issue_title") or "").replace("|", "\\|")
            pr_title = str(pr.get("title") or "").replace("|", "\\|")
            task = f"#{issue} {issue_title}" if issue else pr_title
            lines.append(
                f"| {_fmt_date(pr['merged_at'])} | [#{pr['number']}]({pr['url']}) "
                f"| {task} | `{(pr['merge_sha'] or '')[:10]}` |"
            )
        more_prs = len(prs) - min(len(prs), PRS_LIMIT)
        if more_prs > 0:
            # Счётчик выше говорит «всего слито PR: N» — показываем, сколько
            # строк не влезло, иначе отчёт противоречит сам себе.
            lines.append(f"- …и ещё {more_prs} PR")
        if closed_issues:
            lines.append("")
            lines.append(_closed_issues_line(closed_issues))
    elif closed_issues:
        # Без PR список закрытых задач всё равно должен быть виден — иначе
        # «закрыто 9», а в отчёте пусто (живой повод от владельца).
        lines.append("")
        lines.append(_closed_issues_line(closed_issues))
    return "\n".join(lines)


def render_report(report: list[dict[str, Any]], *, date_iso: str) -> str:
    lines = [
        PROJECT_REPORT_MARKER,
        "",
        f"# Проектный отчёт — {_fmt_date(date_iso)}",
        "",
        "Собрано скриптом `core/scripts/project_report.py` (P2.9): что слилось "
        "в живые проекты, чем это закончилось по мнению тест-юзера, что в "
        "очереди. Только факты из GitHub.",
    ]
    for project in report:
        lines.append("")
        lines.append(render_project(project))
    return "\n".join(lines) + "\n"


REPORT_TITLE_RE = re.compile(r"^\s*#\s+Проектный отчёт\s+—\s+.*$", re.MULTILINE)


def normalize_report(text: str) -> str:
    """Текст отчёта без «плавающей» даты в заголовке — для сравнения.

    Отчёт собирается раз в сутки: если контент не изменился, единственное
    отличие — дата в заголовке. Без нормализации «постить только при
    изменении» всегда давало бы «изменился» и плодило комментарии.
    """
    return REPORT_TITLE_RE.sub("# Проектный отчёт", str(text or "")).strip()


def find_last_report_comment(comments: list[dict[str, Any]]) -> str | None:
    """Тело последнего комментария с маркером проектного отчёта (или None)."""
    for comment in reversed(comments or []):
        body = str((comment or {}).get("body") or "")
        if PROJECT_REPORT_MARKER in body:
            return body
    return None


def post_report_if_changed(gh: Any, issue_repo: str, issue: int, text: str) -> bool:
    """Постить отчёт в дневник только если он отличается от предыдущего.

    Сравнение — по normalize_report (без даты заголовка). Возвращает True,
    если комментарий опубликован, False — если текст не изменился. Ошибка
    чтения истории пробрасывается: без предыдущего текста нельзя доказать,
    что публикация нужна, а fail-open плодил бы дубли.
    """
    issue = int(issue)
    comments = gh.issue_comments(issue_repo, issue)
    last = find_last_report_comment(comments)
    if last is not None and normalize_report(last) == normalize_report(text):
        return False
    gh.comment(issue_repo, issue, text)
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issue-repo", required=True, help="owner/fah-core")
    parser.add_argument("--targets", type=Path, help="каталог targets/*.yml")
    parser.add_argument("--out", type=Path, help="записать markdown в файл")
    parser.add_argument("--comment-issue", type=int, help="опубликовать отчёт комментарием")
    parser.add_argument(
        "--comment-if-changed", type=int, default=None,
        help="опубликовать отчёт только если он отличается от последнего "
             "комментария с маркером (для daily workflow)",
    )
    parser.add_argument("--json", action="store_true", help="печатать JSON вместо markdown")
    args = parser.parse_args(argv)

    if args.targets:
        projects = load_projects(args.targets)
    else:
        print("error: --targets is required", file=sys.stderr)
        return 1
    if not projects:
        print("error: no target manifests found", file=sys.stderr)
        return 1

    gh = GitHub()
    report = build_report(gh, args.issue_repo, projects)
    if args.json:
        text = json.dumps(report, ensure_ascii=False, indent=1)
    else:
        text = render_report(
            report, date_iso=datetime.now(timezone.utc).isoformat()
        )
    print(text)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    if args.comment_issue:
        gh.comment(args.issue_repo, args.comment_issue, text)
    if args.comment_if_changed:
        posted = post_report_if_changed(gh, args.issue_repo, args.comment_if_changed, text)
        print(
            f"report {'posted' if posted else 'skipped (unchanged)'} "
            f"-> {args.issue_repo}#{args.comment_if_changed}",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except GitHubError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)
