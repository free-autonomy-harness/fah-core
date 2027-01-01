#!/usr/bin/env python3
"""Гигиена дневника (fah-core#15): минимизация старых однотипных комментариев.

Повод (владелец, 2026-12-07): «куча мусора, много текста и таблиц, сути ноль;
почему бы не скрывать прошлые дни или куда-нибудь их сувать». История не
удаляется — старые комментарии дневника минимизируются через GitHub GraphQL
``minimizeComment`` (classifier OUTDATED); любой свёрнутый комментарий
разворачивается одним кликом, поэтому потерь нет.

Что минимизируется (и только это):

- ежедневные дайджесты ``core / daily`` (заголовок «# Дневной дайджест
  YYYY-MM-DD», см. ``scripts/daily.py``): за один день D — все, кроме
  последнего; и любой дайджест дня старше ``--keep-days``;
- отчёты разработки ``<!-- harness-dev-report v1 -->`` и проектные
  ``<!-- harness-project-report v1 -->`` старше ``--keep-days`` (по умолчанию 2).

Что НЕ трогается никогда:

- вердикты тестирующего юзера ``<!-- test-user:verdict -->``;
- state/progress-комментарии (``<!-- harness-state v1 -->``,
  ``<!-- harness-progress v1 -->``); всё неопознанное — тоже не трогается.

fail-soft: ошибка минимизации одного комментария не прерывает проход (ошибка
попадает в итог); итог — в step summary. Запуск — только вручную
(workflow_dispatch инпут ``archive_days`` в daily.yml; пустой инпут = не
архивировать).

Сетевой клиент — stdlib urllib, но redirect/чтение тела защищены так же,
как в общем клиенте: cross-host редирект снимает Authorization
(``scripts.common.CrossHostRedirectHandler``), тело ответа читается с
ограничением ``MAX_RESPONSE_BYTES`` (fail-closed сверх лимита).

CLI::

    python scripts/diary_archive.py --issue-repo o/fah-core --issue 15 \
        [--keep-days 2] [--dry-run] [--out file.md]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import CrossHostRedirectHandler  # noqa: E402

API_URL = "https://api.github.com"
USER_AGENT = "free-autonomy-harness"
ACCEPT = "application/vnd.github+json"
API_VERSION = "2022-11-28"
REQUEST_TIMEOUT = 30
# Предел тела ответа GitHub API: комментарии дневника и GraphQL-ответы — это
# килобайты; 4 МиБ — тот же запас, что MAX_JSON_BYTES у общего read_json.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
# Один opener на процесс: 302 на чужой хост не уносит Bearer-токен.
_HTTP_OPENER = urllib.request.build_opener(CrossHostRedirectHandler())

# Маркеры однотипных комментариев дневника. Источники: дайджест — заголовок
# из ``scripts/daily.py`` (``# Дневной дайджест YYYY-MM-DD``); dev-отчёт пишет
# основная сессия; проектный отчёт — ``scripts/project_report.py``; вердикт
# тест-юзера — ``work/scripts/test_user.py``; state/progress —
# ``scripts/common.py`` (STATE_MARKER/PROGRESS_MARKER). Согласованность
# констант с исходниками страхует тест test_markers_match_sources.
DEV_REPORT_MARKER = "<!-- harness-dev-report v1 -->"
PROJECT_REPORT_MARKER = "<!-- harness-project-report v1 -->"
TEST_USER_MARKER = "<!-- test-user:verdict -->"
STATE_MARKER = "<!-- harness-state v1 -->"
PROGRESS_MARKER = "<!-- harness-progress v1 -->"

# Защищённые комментарии: минимизировать нельзя никогда, даже если внутри
# нашёлся чужой маркер (проверяются первыми в classify_comment).
PROTECTED_MARKERS = (TEST_USER_MARKER, STATE_MARKER, PROGRESS_MARKER)

DIGEST_TITLE_RE = re.compile(
    r"^\s*#\s+Дневной дайджест\s+(\d{4}-\d{2}-\d{2})\s*$", re.MULTILINE
)
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

MINIMIZE_CLASSIFIER = "OUTDATED"
DEFAULT_KEEP_DAYS = 2

MINIMIZE_MUTATION = """
mutation($id: ID!, $classifier: ReportedContentClassifiers!) {
  minimizeComment(input: {subjectId: $id, classifier: $classifier}) {
    minimizedComment { isMinimized minimizedReason }
  }
}
"""

PER_PAGE = 100
MAX_PAGES = 20


class GitHubError(RuntimeError):
    """Ошибка GitHub API (статус и URL), безопасная для показа в логах."""


class GitHub:
    """Минимальный клиент GitHub (REST для чтения, GraphQL для минимизации).

    Стиль тот же, что в ``scripts/daily.py``: stdlib urllib, Bearer-токен,
    ``X-GitHub-Api-Version: 2022-11-28``.
    """

    def __init__(self, token: str | None = None, api: str = API_URL) -> None:
        self.token = (
            token
            or os.environ.get("GH_TOKEN")
            or os.environ.get("GITHUB_TOKEN")
            or ""
        ).strip()
        self.api = api.rstrip("/")

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        data: Any = None,
    ) -> Any:
        url = path if path.startswith("http") else self.api + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {
            "Accept": ACCEPT,
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": API_VERSION,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body = None
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with _HTTP_OPENER.open(request, timeout=REQUEST_TIMEOUT) as response:
                payload = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            try:
                raw_detail = exc.read(MAX_RESPONSE_BYTES + 1)
            except Exception:  # noqa: BLE001 - тело ошибки вспомогательное
                raw_detail = b""
            detail = raw_detail.decode("utf-8", "replace")
            raise GitHubError(f"GitHub API {exc.code} for {url}: {detail[:500]}") from exc
        except urllib.error.URLError as exc:
            raise GitHubError(f"network error for {url}: {exc.reason}") from exc
        if len(payload) > MAX_RESPONSE_BYTES:
            # Ответ больше лимита не разбираем: fail-closed, а не OOM.
            raise GitHubError(
                f"GitHub API response for {url} exceeds "
                f"{MAX_RESPONSE_BYTES} bytes"
            )
        if not payload:
            return None
        return json.loads(payload)

    # ------------------------------------------------------------------ read
    def issue_comments(self, repo: str, number: int) -> list[dict[str, Any]]:
        """Все комментарии issue (REST отдаёт node_id — нужен для минимизации).

        Пагинация вперёд до конца списка (дневник живёт месяцами, старые
        записи — как раз то, что архивируется). Пустые/неч dict-элементы
        отбрасываются.
        """
        out: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            raw = self._request(
                "GET",
                f"/repos/{repo}/issues/{int(number)}/comments",
                params={"per_page": str(PER_PAGE), "page": str(page)},
            ) or []
            batch = [item for item in raw if isinstance(item, dict)]
            out.extend(batch)
            if len(batch) < PER_PAGE:
                break
        return out

    # ---------------------------------------------------------------- graphql
    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        """Один GraphQL-запрос; ошибка поля errors — GitHubError."""
        base = self.api.rstrip("/")
        if base.endswith("/api/v3"):
            url = base[: -len("/api/v3")] + "/api/graphql"
        else:
            url = base + "/graphql"
        payload = self._request(
            "POST", url, data={"query": query, "variables": variables or {}}
        ) or {}
        if payload.get("errors"):
            raise GitHubError(f"GraphQL error: {payload['errors']}")
        return payload.get("data") or {}

    def minimize_comment(
        self, node_id: str, classifier: str = MINIMIZE_CLASSIFIER
    ) -> dict[str, Any]:
        """Свернуть комментарий (GraphQL minimizeComment); вернуть его статус."""
        data = self.graphql(
            MINIMIZE_MUTATION, {"id": node_id, "classifier": classifier}
        )
        return ((data.get("minimizeComment") or {}).get("minimizedComment")) or {}


def classify_comment(body: str) -> tuple[str, str] | None:
    """Опознать однотипный комментарий дневника.

    Возвращает ``(kind, day)``: kind — ``daily`` | ``dev`` | ``project``;
    day — ``YYYY-MM-DD`` (у дайджеста — день из заголовка, у отчётов день
    проставит вызывающий код по created_at). ``None`` — комментарий не опознан
    (вердикты тест-юзера, state/progress и всё прочее) и не трогается никогда:
    защита маркеров проверяется первой.
    """
    text = str(body or "")
    for marker in (TEST_USER_MARKER, STATE_MARKER, PROGRESS_MARKER):
        if marker in text:
            return None
    if DEV_REPORT_MARKER in text:
        return ("dev", "")
    if PROJECT_REPORT_MARKER in text:
        return ("project", "")
    match = DIGEST_TITLE_RE.search(text)
    if match:
        return ("daily", match.group(1))
    return None


def _day_of(comment: dict[str, Any]) -> str:
    """День комментария из created_at (``2026-12-04T…`` → ``2026-12-04``)."""
    day = str(comment.get("created_at") or "")[:10]
    return day if DATE_RE.match(day) else ""


def plan_minimizations(
    comments: list[dict[str, Any]],
    *,
    now: datetime | date,
    keep_days: int = DEFAULT_KEEP_DAYS,
) -> list[dict[str, Any]]:
    """Список комментариев к минимизации (чистая функция, без запросов).

    Правила:

    - дайджесты одного дня D: все, кроме последнего (reason ``same-day``);
    - дайджесты и dev/project-отчёты старше ``keep_days`` дней (reason
      ``old``); у дайджеста день берётся из заголовка, у отчётов — из
      created_at; последний дайджест старого дня тоже минимизируется;
    - защищённые и неопознанные комментарии в план не попадают.

    Каждый комментарий входит в план не более одного раза.
    """
    if int(keep_days) < 0:
        raise ValueError("keep_days must be >= 0")
    today = now.date() if isinstance(now, datetime) else now
    cutoff = (today - timedelta(days=int(keep_days))).isoformat()

    digests_by_day: dict[str, list[dict[str, Any]]] = {}
    reports: list[dict[str, Any]] = []
    for comment in comments:
        kind_day = classify_comment(str(comment.get("body") or ""))
        if not kind_day:
            continue
        kind, day = kind_day
        if kind != "daily":
            day = _day_of(comment)
        if not day:
            continue
        item = {
            "node_id": str(comment.get("node_id") or ""),
            "kind": kind,
            "day": day,
            "created_at": str(comment.get("created_at") or ""),
            "html_url": str(comment.get("html_url") or ""),
            "reason": "",
        }
        if not item["node_id"]:
            continue  # минимизировать без GraphQL node_id нечем
        if kind == "daily":
            digests_by_day.setdefault(day, []).append(item)
        elif day < cutoff:
            item["reason"] = "old"
            reports.append(item)

    planned: list[dict[str, Any]] = []
    for day in sorted(digests_by_day):
        items = sorted(digests_by_day[day], key=lambda item: item["created_at"])
        for item in items[:-1]:
            item["reason"] = "same-day"
            planned.append(item)
        last = items[-1]
        if last["day"] < cutoff:
            last["reason"] = "old"
            planned.append(last)
    planned.extend(reports)
    return planned


def run_archive(
    gh: Any,
    repo: str,
    issue: int,
    *,
    keep_days: int = DEFAULT_KEEP_DAYS,
    now: datetime | date | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Собрать комментарии, спланировать и минимизировать (fail-soft).

    Ошибка GraphQL на одном комментарии попадает в ``errors`` и не прерывает
    остальные; чтение списка комментариев при этом может упасть только целиком
    (GitHubError наружу — шаг workflow должен увидеть сбой).
    """
    now = now or datetime.now(timezone.utc)
    comments = gh.issue_comments(repo, int(issue))
    plan = plan_minimizations(comments, now=now, keep_days=keep_days)
    minimized: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for item in plan:
        if dry_run:
            minimized.append({**item, "dry_run": True})
            continue
        try:
            gh.minimize_comment(item["node_id"], MINIMIZE_CLASSIFIER)
        except GitHubError as exc:
            errors.append({**item, "error": str(exc)})
            continue
        minimized.append(item)
    return {
        "repo": repo,
        "issue": int(issue),
        "keep_days": int(keep_days),
        "classifier": MINIMIZE_CLASSIFIER,
        "dry_run": dry_run,
        "total_comments": len(comments),
        "plan": plan,
        "minimized": minimized,
        "errors": errors,
    }


def _anchor(html_url: str) -> str:
    """Короткая ссылка на комментарий: `[#issuecomment-123](url)`."""
    tail = str(html_url or "").rsplit("/", 1)[-1] or "—"
    return f"[{tail}]({html_url})" if html_url else "—"


_KIND_TITLES = {"daily": "дайджест", "dev": "dev-отчёт", "project": "проект-отчёт"}
_REASON_TITLES = {"same-day": "дубль дня", "old": "старше keep-days"}


def render_summary(result: dict[str, Any]) -> str:
    """Markdown-итог для step summary: что минимизировано и какие ошибки."""
    repo = result.get("repo")
    issue = result.get("issue")
    header = f"## Гигиена дневника {repo}#{issue}"
    if result.get("dry_run"):
        header += " (dry-run — ничего не свёрнуто)"
    plan = list(result.get("plan") or [])
    minimized = list(result.get("minimized") or [])
    errors = list(result.get("errors") or [])
    lines = [
        header,
        "",
        (
            f"Минимизировано {len(minimized)} из {len(plan)} запланированных "
            f"(комментариев в дневнике: {result.get('total_comments')}); "
            f"classifier `{result.get('classifier')}`, keep-days "
            f"= {result.get('keep_days')}."
        ),
    ]
    if not plan:
        lines.append("К минимизации ничего не нашлось — дневник уже чист.")
    if plan:
        lines += [
            "",
            "| тип | день | причина | комментарий |",
            "|---|---|---|---|",
        ]
        for item in plan:
            error = ""
            for failed in errors:
                if failed.get("node_id") == item.get("node_id"):
                    error = f"ОШИБКА: {failed.get('error')}"
                    break
            state = error or ("свёрнуто" if not result.get("dry_run") else "dry-run")
            lines.append(
                f"| {_KIND_TITLES.get(str(item.get('kind')), item.get('kind'))} "
                f"| {item.get('day')} "
                f"| {_REASON_TITLES.get(str(item.get('reason')), item.get('reason'))} "
                f"| {_anchor(str(item.get('html_url')))} — {state} |"
            )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Гигиена дневника: минимизация старых однотипных комментариев"
    )
    parser.add_argument("--issue-repo", required=True,
                        help="репозиторий с issue-дневником (owner/name)")
    parser.add_argument("--issue", type=int, required=True,
                        help="номер issue-дневника")
    parser.add_argument("--keep-days", type=int, default=DEFAULT_KEEP_DAYS,
                        help="комментарии старше стольких дней сворачиваются (по умолчанию 2)")
    parser.add_argument("--dry-run", action="store_true",
                        help="только показать план, ничего не минимизировать")
    parser.add_argument("--out", type=Path, default=None,
                        help="файл для записи итога (по умолчанию stdout)")
    args = parser.parse_args(argv)

    if args.keep_days < 0:
        print("error: --keep-days must be >= 0", file=sys.stderr)
        return 2

    gh = GitHub()
    result = run_archive(
        gh, args.issue_repo, args.issue,
        keep_days=args.keep_days, dry_run=args.dry_run,
    )
    summary = render_summary(result)
    print(summary, end="")
    targets: list[Path] = []
    if args.out is not None:
        targets.append(args.out)
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        targets.append(Path(step_summary))
    for path in targets:
        path.parent.mkdir(parents=True, exist_ok=True)
        prefix = ""
        if path.exists():
            existing = path.read_text(encoding="utf-8")
            if existing and not existing.endswith("\n"):
                prefix = "\n"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(prefix + summary)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except GitHubError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)
