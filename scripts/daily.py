#!/usr/bin/env python3
"""A3 groundwork: дневной дайджест автономного цикла harness.

Скрипт только собирает факты из GitHub и рендерит их в короткий
markdown-дайджест для оператора (никаких решений он не принимает):

- Очередь: открытые issue с меткой ``harness:backlog`` (количество + строка
  на issue «#N title», компактный рендер — до 5 строк);
- Активные: открытые issue с ``harness:task`` или ``harness:continue``
  (issue с обеими метками попадает в список один раз; до 5 строк);
- Провалы: открытые issue с ``harness:failed`` + провалы, закрытые в окне
  (до 5 строк + «…и ещё M»);
- Итоги дня: закрытые issue, закрытые с вчерашнего дня (счётчик + таблица);
- Последние прогоны: workflow runs target-репозитория (в рендере до 5);
- Тестирующий юзер: сводки вердиктов из дневника (счётчик + таблица).

Компактный рендер (гигиена дневника, 2026-12-07): новые лимиты («максимум 5
+ «…и ещё M»») применяются только при отрисовке. Существующие пределы
сборки (titles/runs до 10) сохранены; у очереди отдельно хранится полный count,
поэтому «…и ещё M» согласовано с фактическим количеством.

Согласованность отчётов (P4.3): сборщики «Итогов дня» и «Тестирующего
юзера» отдают полные списки, а рендер показывает верхушку таблицы вместе со
счётчиком и «…и ещё M». Ни закрытая задача, ни провал, ни вердикт не теряются
по дороге, и счётчик никогда не расходится со списком.

Модуль самодостаточен: только stdlib (urllib), без scripts.common.

CLI::

    python scripts/daily.py --issue-repo o/core --target-repo o/sandbox \
        --comment-issue N [--out file.md]

Дайджест печатается в stdout, при ``--out`` дополнительно записывается в
файл, при ``--comment-issue`` публикуется комментарием в указанный issue
репозитория ``--issue-repo``.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

API_URL = "https://api.github.com"
USER_AGENT = "free-autonomy-harness"
API_VERSION = "2022-11-28"
ACCEPT = "application/vnd.github+json"
REQUEST_TIMEOUT = 30

BACKLOG_LABEL = "harness:backlog"
ACTIVE_LABELS = ("harness:task", "harness:continue")
FAILED_LABEL = "harness:failed"
BACKLOG_TITLES_LIMIT = 10
RUNS_LIMIT = 10
# P2.7: «Итоги дня» — закрытые issue за окно (сутки + запас на пропуск cron).
OUTCOMES_LOOKBACK_HOURS = 36
# Сколько строк таблицы «Итоги дня» показывает рендер. Сборщик отдаёт ВСЕ
# закрытые issue окна: иначе счётчик разошёлся бы со списком, а провал
# мог бы молча пропасть из дайджеста (согласованность отчётов, P4.3).
OUTCOMES_LIMIT = 10
OUTCOME_SUMMARY_LIMIT = 160
# Гигиена дневника (2026-12-07, владелец): дайджест должен читаться за 15
# секунд. Компактный рендер: максимум 5 строк на секцию очереди/активных/
# провалов (+ «…и ещё M») и 5 строк таблицы прогонов; новые лимиты — только
# в рендере, прежние пределы сборщиков не меняются.
COMPACT_LIMIT = 5
RUNS_RENDER_LIMIT = 5
# Маркер сводок тестирующего юзера в дневнике (A3).
TEST_USER_MARKER = "<!-- test-user:verdict -->"
# Сколько строк таблицы «Тестирующий юзер» показывает рендер; сборщик
# отдаёт все сводки дневника (иначе часть вердиктов терялась бы по пути).
TEST_USER_LIMIT = 10
# P4.2: fah-connection (Telegram и др.) — внешний репо-лист, куда
# daily шлёт repository_dispatch. Отдельный от core токен обязателен:
# core-scoped GH_TOKEN на внешнем репо отвечает 403.
INTEGRATIONS_DEFAULT_REPO = "free-autonomy-harness/fah-connection"
INTEGRATIONS_EVENT_TYPE = "harness-event"

# A/B-эксперименты (пары памяти) — issue с маркером `<!-- ab-pair:pairN -->`.
# Их ведёт A/B-батч (scripts/ab_batch.py), обычная очередь dispatch такие issue
# не берёт: парковка — harness:dry-run + harness:backlog (+ target:<alias>),
# и НИКОГДА harness:task/harness:continue. Живой баг 2026-12-11: daily
# продвигал A/B-ишью из backlog в task (как любую очередь) — #46/#47/#70
# получили harness:task, а #70 ещё и потерял harness:backlog.
AB_MARKER = "<!-- ab-pair:"
AB_PARK_LABEL = "harness:dry-run"
AB_BACKLOG_LABEL = "harness:backlog"
AB_QUEUE_LABELS = ("harness:task", "harness:continue")
AB_ACTIVE_LABEL = "harness:active"


class GitHubError(RuntimeError):
    """Ошибка GitHub API (статус и URL), безопасная для показа в логах."""


class GitHub:
    """Минимальный клиент GitHub REST API на stdlib urllib.

    Заголовки каждого запроса: Bearer-токен (если есть), Accept
    ``application/vnd.github+json``, User-Agent ``free-autonomy-harness``,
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
        """Один HTTP-запрос; вернуть разобранный JSON (None для пустого тела)."""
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
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                payload = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            raise GitHubError(f"GitHub API {exc.code} for {url}: {detail[:500]}") from exc
        except urllib.error.URLError as exc:
            raise GitHubError(f"network error for {url}: {exc.reason}") from exc
        if not payload:
            return None
        return json.loads(payload)

    # ------------------------------------------------------------------ issues
    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        """Одно issue: GET /repos/{repo}/issues/{number}."""
        return self._request("GET", f"/repos/{repo}/issues/{number}")

    def list_issues(
        self,
        repo: str,
        labels: list[str] | None = None,
        state: str = "open",
        since: str | None = None,
    ) -> list[dict[str, Any]]:
        """Список issue; метки передаются одной строкой через запятую.

        GitHub отдаёт issue, у которых есть ВСЕ перечисленные метки, поэтому
        разнородные группы (task/continue) запрашиваются по одной метке.
        Pull request'ы (тот же эндпоинт) отфильтровываются по ключу pull_request.
        ``since`` (ISO-время) — фильтр GitHub по ``updated_at``; используется
        для «Итогов дня» (P2.7), чтобы не тянуть всю историю закрытых issue.
        """
        params = {"state": state, "per_page": "100"}
        if labels:
            params["labels"] = ",".join(labels)
        if since:
            params["since"] = since
        raw = self._request("GET", f"/repos/{repo}/issues", params=params) or []
        return [item for item in raw if "pull_request" not in item]

    def comment(self, repo: str, number: int, body: str) -> dict[str, Any]:
        """Комментарий в issue: POST /repos/{repo}/issues/{number}/comments."""
        return self._request(
            "POST", f"/repos/{repo}/issues/{number}/comments", data={"body": body}
        )

    def issue_comments(self, repo: str, number: int, per_page: int = 100) -> list[dict[str, Any]]:
        """Комментарии issue: GET /repos/{repo}/issues/{number}/comments.

        Пагинация обязательна: дневник копит сотни записей (дайджесты, вердикты
        тест-юзера, отчёты), а раньше читалась только первая страница — самые
        свежие комментарии молча не попадали в дайджест («итоги дня» и вердикты
        показывали устаревшие данные). Потолок — 10 страниц (1000 комментариев).
        """
        out: list[dict[str, Any]] = []
        per_page = max(1, int(per_page))
        for page in range(1, 11):
            batch = self._request(
                "GET",
                f"/repos/{repo}/issues/{number}/comments",
                params={"per_page": str(per_page), "page": str(page)},
            ) or []
            if not isinstance(batch, list):
                break
            out.extend(item for item in batch if isinstance(item, dict))
            if len(batch) < per_page:
                break
        return out

    # ----------------------------------------------------------------- actions
    def list_workflow_runs(self, repo: str, per_page: int = 30) -> dict[str, Any]:
        """Последние прогоны Actions: GET /repos/{repo}/actions/runs."""
        return self._request(
            "GET",
            f"/repos/{repo}/actions/runs",
            params={"per_page": str(int(per_page))},
        ) or {}

    def dispatch_event(self, repo: str, payload: dict[str, Any]) -> None:
        """repository_dispatch: POST /repos/{repo}/dispatches (204, пустое тело).

        Успех — без исключения; 403/404 и сетевые ошибки поднимаются как
        GitHubError (вызывающий код гасит их fail-soft).
        """
        return self._request("POST", f"/repos/{repo}/dispatches", data=payload)


# Ключи полей в сводке тест-юзера (русские подписи -> технические ключи).
TEST_USER_FIELDS = {
    "Проект": "project",
    "Вердикт": "verdict",
    "Дата": "date",
    "Расхождений": "mismatches",
    "Новых задач": "tasks",
    "Живой URL": "live_url",
    "Ишью": "issue_url",
}


def parse_test_user_fields(body: str) -> dict[str, str]:
    """Разобрать сводку тест-юзера в словарь полей.

    Формат (пишет `work/scripts/test_user.py`):

        <!-- test-user:verdict -->
        - Проект: sandbox
        - Вердикт: done ✅
        - Расхождений: 0

    Неизвестные подписи игнорируются, числа-«слова» остаются строками —
    парсер не должен падать из-за формата.
    """
    fields: dict[str, str] = {}
    for line in body.splitlines():
        text = line.strip()
        if not text.startswith("-"):
            continue
        text = text.lstrip("-").strip()
        if ":" not in text:
            continue
        label, value = text.split(":", 1)
        key = TEST_USER_FIELDS.get(label.strip())
        if key:
            fields[key] = value.strip()
    return fields


def collect_test_user_verdicts(
    gh: GitHub,
    issue_repo: str,
    diary_issue: int | None,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Последние вердикты тестирующего юзера из дневника.

    Тест-юзер пишет в дневник короткую сводку с маркером
    `<!-- test-user:verdict -->` — отсюда дневной дайджест знает, что
    произошло с живыми проектами (A3: интеграция test-user в diary).

    По умолчанию возвращаются ВСЕ сводки: обрезка — дело рендера
    (``TEST_USER_LIMIT``), иначе часть вердиктов терялась бы по пути, а
    счётчик в дайджесте разошёлся бы с хроникой дня. ``limit`` оставлен для
    вызывающих, которым нужен короткий срез.
    """
    if not diary_issue:
        return []
    try:
        comments = gh.issue_comments(issue_repo, int(diary_issue))
    except GitHubError:
        return []
    out: list[dict[str, Any]] = []
    for comment in reversed(comments):
        body = str(comment.get("body") or "")
        if TEST_USER_MARKER not in body:
            continue
        fields = parse_test_user_fields(body)
        out.append({
            "at": str(comment.get("created_at") or ""),
            "url": str(comment.get("html_url") or ""),
            "summary": ", ".join(
                f"{key}={value}" for key, value in fields.items() if value
            ),
            **fields,
        })
        if limit is not None and len(out) >= limit:
            break
    return out


def _summary_from_body(body: str, status: str = "") -> str:
    """Одна строка «что сделано / что упало» из финального комментария.

    Смысл зависит от статуса, иначе легко взять чужой старый комментарий:

    - ``done`` — только P2.6-блок merge-пути («- Задача: …»); иначе пусто
      (рендер покажет заголовок issue); старые технические шапки
      («PR: #12», «Состояние: …», «Ветка: …») сутью не считаются;
    - ``failed`` — текст ошибки из «## Harness: ошибка» (первая строка
      code-блока); иначе пусто по той же причине.
    """
    if status == "done":
        for line in body.splitlines():
            text = line.strip()
            if text.startswith("- Задача:"):
                return text[len("- Задача:"):].strip()
        return ""

    if status == "failed" and "## Harness: ошибка" in body:
        in_code = False
        for line in body.splitlines():
            text = line.strip()
            if text.startswith("```"):
                if in_code:
                    break
                in_code = True
                continue
            if in_code and text:
                return text
    return ""


def _truncate(text: str, limit: int = OUTCOME_SUMMARY_LIMIT) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _outcome_summary(
    gh: GitHub, issue_repo: str, number: int, status: str = ""
) -> str:
    """Сводка закрытого issue; ошибка API не ломает весь дайджест."""
    try:
        comments = gh.issue_comments(issue_repo, int(number))
    except GitHubError:
        return ""
    for comment in reversed(comments):
        summary = _summary_from_body(str(comment.get("body") or ""), status)
        if summary:
            return _truncate(summary)
    return ""


def collect_outcomes(
    gh: GitHub,
    issue_repo: str,
    *,
    since: datetime | None = None,
    summary_limit: int = OUTCOMES_LIMIT,
) -> list[dict[str, Any]]:
    """«Итоги дня»: issue, закрытые за окно, с метками done/failed.

    Окно — ``OUTCOMES_LOOKBACK_HOURS`` (сутки + запас, чтобы пропуск cron не
    терял записи). GitHub фильтрует по ``updated_at`` (``since``), поэтому
    после ответа дополнительно сверяем ``closed_at``. При обеих метках
    приоритет у ``done``. Ошибка API по одной метке не роняет дайджест.

    Возвращаются ВСЕ закрытые issue окна — без тихой обрезки. Обрезка до
    ``OUTCOMES_LIMIT`` делается при отрисовке (и видна в ней: «…и ещё M»):
    иначе счётчик «Всего закрыто» разошёлся бы со списком, а закрытый
    провал мог бы вообще исчезнуть из дайджеста (согласованность, P4.3).
    ``summary_limit`` ограничивает только обогащение сутью («что сделано»):
    это один вызов API на issue.
    """
    since_dt = since or (
        datetime.now(timezone.utc) - timedelta(hours=OUTCOMES_LOOKBACK_HOURS)
    )
    since_iso = since_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    found: dict[int, dict[str, Any]] = {}
    for label, status in (("harness:done", "done"), ("harness:failed", "failed")):
        try:
            issues = gh.list_issues(
                issue_repo, labels=[label], state="closed", since=since_iso
            )
        except GitHubError:
            continue
        for issue in issues or []:
            number = int(issue.get("number") or 0)
            if not number:
                continue
            closed_at = str(issue.get("closed_at") or "")
            if closed_at and closed_at < since_iso:
                continue
            previous = found.get(number)
            if previous and previous.get("status") == "done" and status == "failed":
                continue
            found[number] = {
                "number": number,
                "status": status,
                "title": _title(issue),
                "url": str(issue.get("html_url") or ""),
                "closed_at": closed_at,
            }
    ordered = sorted(
        found.values(), key=lambda item: str(item.get("closed_at") or ""), reverse=True
    )
    for item in ordered[:summary_limit]:
        item["summary"] = _outcome_summary(
            gh, issue_repo, int(item["number"]), str(item.get("status") or "")
        )
    return ordered


def _project_entry(
    alias: str, project: dict[str, Any], run: dict[str, Any] | None
) -> dict[str, Any]:
    if run:
        status = str(run.get("conclusion") or run.get("status") or "—")
        last_run = f"{run.get('name')} #{run.get('id')}"
    else:
        status = "нет прогонов"
        last_run = ""
    return {
        "alias": alias,
        "live_url": str(project.get("live_url") or ""),
        "last_run": last_run,
        "status": status,
    }


def collect_project_status(
    projects: list[dict[str, Any]] | None,
    sources: list[dict[str, Any]],
    runs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Статус живых проектов: alias, live URL, последний прогон, conclusion.

    ``runs`` — уже слитые прогоны (свежие сверху, без обрезки до RUNS_LIMIT),
    поэтому у каждого проекта берётся именно его последний прогон. Если
    манифесты не переданы — список строится из ``run_sources``.
    """
    latest: dict[str, dict[str, Any]] = {}
    for run in runs:
        alias = str(run.get("project") or "")
        if alias and alias not in latest:
            latest[alias] = run

    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for project in projects or []:
        alias = str(project.get("alias") or project.get("repo") or "").strip()
        if not alias or alias in seen:
            continue
        seen.add(alias)
        entries.append(_project_entry(alias, project, latest.get(alias)))
    if projects:
        return entries

    for source in sources:
        alias = str(source.get("alias") or "").strip()
        if not alias or alias in seen:
            continue
        seen.add(alias)
        entries.append(_project_entry(alias, source, latest.get(alias)))
    return entries


def _title(issue: dict[str, Any]) -> str:
    """Безопасно достать заголовок issue (API может вернуть null)."""
    return str(issue.get("title") or "")


# ---------------------------------------------------------------- A/B-пары
def is_ab_experiment(issue: dict[str, Any]) -> bool:
    """A/B-пара памяти: маркер `<!-- ab-pair:... -->` в теле issue."""
    return AB_MARKER in str(issue.get("body") or "")


def issue_label_names(issue: dict[str, Any]) -> set[str]:
    """Имена меток issue (битые записи игнорируются)."""
    return {
        str(item.get("name") or "")
        for item in (issue.get("labels") or [])
        if isinstance(item, dict)
    }


def pick_backlog_candidate(issues: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Самый старый issue backlog, который можно продвинуть в очередь.

    Исключены:
    - A/B-эксперименты (маркер `<!-- ab-pair:pairN -->` в body): у них
      harness:dry-run, обычный dispatch их всё равно пропустит, а метка
      harness:task сломала бы инвариант A/B-issue (создаётся без task —
      scripts/ab_batch.py, --create-issues);
    - любые issue с harness:dry-run (парковка: PR ждёт решения оператора) —
      dispatch их пропускает по dry-run, а promotion снял бы harness:backlog;
    - PR.

    Проверка по метке не зависит от наличия body в ответе списка: issue,
    пришедшая только из GraphQL-ветки list_issues, раньше теряла body — и
    пара (#70, 2026-12-12) попадала в обычную очередь.
    """
    candidates = [
        issue
        for issue in issues
        if "pull_request" not in issue
        and not is_ab_experiment(issue)
        and AB_PARK_LABEL not in issue_label_names(issue)
    ]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda issue: (
            str(issue.get("created_at") or ""),
            int(issue.get("number") or 0),
        ),
    )


def ab_label_plan(issue: dict[str, Any]) -> dict[str, list[str]]:
    """Метки A/B-issue, которые надо добавить/снять (инвариант пары).

    Паркованная пара: harness:dry-run + harness:backlog (+ target:<alias>),
    и НИКОГДА harness:task/harness:continue — иначе обычная очередь подхватит
    пару и сломает A/B-эксперимент. Идёт работа (harness:active) — не трогаем;
    issue без harness:dry-run (``core / resume`` вернул пару в очередь) — тоже.
    """
    labels = issue_label_names(issue)
    if AB_PARK_LABEL not in labels or AB_ACTIVE_LABEL in labels:
        return {"add": [], "remove": []}
    add = [] if AB_BACKLOG_LABEL in labels else [AB_BACKLOG_LABEL]
    remove = [name for name in AB_QUEUE_LABELS if name in labels]
    return {"add": add, "remove": remove}


def collect_digest(
    gh: GitHub,
    issue_repo: str,
    target_repo: str,
    diary_issue: int | None = None,
    run_sources: list[dict[str, Any]] | None = None,
    projects: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Собрать факты для дневного дайджеста (без интерпретации).

    Возвращает словарь вида::

        {
            "issue_repo": "o/core",
            "target_repo": "o/sandbox",
            "backlog": {"count": 3, "titles": ["...", ...],   # titles/items: до 10
                        "items": [{"number": 7, "title": "..."}]},
            "active": ["задача A", "продолжение B"],  # task/continue, без дублей
            "active_issues": [{"number": 4, "title": "задача A"}],
            "failed": ["упавшая C"],
            "failed_issues": [{"number": 5, "title": "упавшая C"}],
            "failed_closed_issues": [{"number": 6, "title": "упавшая D (закрыт)"}],
            "runs": [{"id": ..., "name": ..., "status": ...,
                      "conclusion": ..., "created_at": ...,
                      "project": "sandbox"}, ...],  # до 10
            "outcomes": [{"number": ..., "status": "done|failed",
                          "title": ..., "summary": ..., "closed_at": ...}, ...],
            "projects": [{"alias": ..., "live_url": ..., "last_run": ...,
                          "status": ...}, ...],
            "test_user": [{"project": ..., "verdict": ..., ...}, ...],
        }

    Активные запрашиваются двумя вызовами (по одной метке) и схлопываются
    по номеру issue: иначе issue с метками task+continue дублировалось бы
    в списке. `run_sources` — список ``{"alias": ..., "repo": ...}`` живых
    проектов: прогоны сливаются со всех репозиториев, сортируются по времени
    (свежие сверху) и обрезаются до RUNS_LIMIT. Живой баг мульти-target:
    раньше брали только первый проект из `targets/*.yml` — с появлением
    второй песочницы (`lab`) прогоны sandbox пропадали из дайджеста.
    Без `run_sources` используется один `target_repo` (совместимость,
    project = короткое имя репо). `diary_issue` — issue-дневник со сводками
    тестирующего юзера (A3); отсутствие дневника не ломает дайджест.
    """
    backlog_issues = gh.list_issues(issue_repo, labels=[BACKLOG_LABEL], state="open")
    active_issues: dict[int, str] = {}
    for label in ACTIVE_LABELS:
        for issue in gh.list_issues(issue_repo, labels=[label], state="open"):
            number = int(issue.get("number") or 0)
            if number and number not in active_issues:
                active_issues[number] = _title(issue)
    failed_issues = gh.list_issues(issue_repo, labels=[FAILED_LABEL], state="open")
    # Компактный рендер печатает «#N title»: номера идут рядом с заголовками
    # (titles сохранены для обратной совместимости).
    backlog_items = [
        {"number": int(issue.get("number") or 0), "title": _title(issue)}
        for issue in backlog_issues[:BACKLOG_TITLES_LIMIT]
    ]
    sources = run_sources if run_sources else [
        {"alias": str(target_repo).rsplit("/", 1)[-1], "repo": target_repo},
    ]
    merged_runs: list[dict[str, Any]] = []
    seen_run_ids: set[Any] = set()
    for source in sources:
        alias = str(source.get("alias") or "").strip()
        repo = str(source.get("repo") or "").strip()
        if not repo:
            continue
        payload = gh.list_workflow_runs(repo)
        for run in (payload or {}).get("workflow_runs") or []:
            run_id = run.get("id")
            if run_id in seen_run_ids:
                continue
            seen_run_ids.add(run_id)
            merged_runs.append(
                {
                    "id": run_id,
                    "name": run.get("name"),
                    "status": run.get("status"),
                    "conclusion": run.get("conclusion"),
                    "created_at": run.get("created_at"),
                    "project": alias or repo,
                }
            )
    merged_runs.sort(
        key=lambda run: str(run.get("created_at") or ""), reverse=True
    )
    runs = merged_runs[:RUNS_LIMIT]
    test_user = collect_test_user_verdicts(gh, issue_repo, diary_issue)
    outcomes = collect_outcomes(gh, issue_repo)
    # Провалы, закрытые в окне, — тоже провалы: без них закрытый провал мог
    # бы не попасть в дайджест вовсе (согласованность отчётов, P4.3).
    failed_closed_items = [
        {
            "number": int(item.get("number") or 0),
            "title": f"{_title(item).strip()} (закрыт)".strip(),
        }
        for item in outcomes
        if item.get("status") == "failed"
    ]
    project_status = collect_project_status(projects, sources, merged_runs)
    return {
        "issue_repo": issue_repo,
        "target_repo": target_repo,
        "backlog": {
            "count": len(backlog_issues),
            "titles": [item["title"] for item in backlog_items],
            "items": backlog_items,
        },
        "active": list(active_issues.values()),
        "active_issues": [
            {"number": number, "title": title}
            for number, title in active_issues.items()
        ],
        "failed": [_title(issue) for issue in failed_issues],
        "failed_issues": [
            {"number": int(issue.get("number") or 0), "title": _title(issue)}
            for issue in failed_issues
        ],
        "failed_closed_issues": failed_closed_items,
        "runs": runs,
        "outcomes": outcomes,
        "projects": project_status,
        "test_user": test_user,
    }


def _cell(value: Any) -> str:
    """Значение ячейки markdown-таблицы: None/пустое → «—», '|' экранируем."""
    text = "" if value is None else str(value).strip()
    text = text.replace("|", "\\|")
    return text or "—"


def _issue_lines(
    items: list[Any], *, limit: int = COMPACT_LIMIT, total: int | None = None
) -> list[str]:
    """Компактные строки «#N title»: максимум limit + «…и ещё M».

    items — словари {number, title}; простые строки (старые ручные данные)
    рендерятся как есть. total — полное количество записей (у очереди это
    count, который больше обрезанного списка): «ещё» считается от него,
    иначе скрытых строк никто бы не увидел.
    """
    total = len(items) if total is None else int(total)
    shown = list(items)[:limit]
    lines: list[str] = []
    for item in shown:
        if isinstance(item, dict):
            number = int(item.get("number") or 0)
            title = str(item.get("title") or "").strip()
            lines.append(f"- #{number} {title}" if number else f"- {title}")
        else:
            lines.append(f"- {item}")
    more = total - len(shown)
    if more > 0:
        lines.append(f"- …и ещё {more}")
    return lines


def _recent_outcomes(outcomes: list[dict[str, Any]], *, date_iso: str) -> list[dict[str, Any]]:
    """«Итоги дня» — только issue, закрытые с вчерашнего дня (включительно).

    Сборщик тянет окно 36 ч (запас на пропуск cron), поэтому без фильтра в
    дайджест утренним прогоном попадала бы позавчерашняя дата. Записи без
    closed_at не фильтруются (сборщик их не отдаёт — не наказываем за редкий
    сбой API).
    """
    try:
        today = date.fromisoformat(str(date_iso)[:10])
    except ValueError:
        return list(outcomes)
    min_closed = (today - timedelta(days=1)).isoformat()
    return [
        item for item in outcomes
        if not str(item.get("closed_at") or "")[:10]
        or str(item.get("closed_at"))[:10] >= min_closed
    ]


def render_digest(digest: dict[str, Any], *, date_iso: str) -> str:
    """Собрать markdown дайджеста; пустые секции помечаются «—».

    Компактный рендер (гигиена дневника): очереди/активные/провалы — строка
    на issue «#N title», максимум COMPACT_LIMIT строк + «…и ещё M»;
    «Итоги дня» — только закрытые с вчерашнего дня; «Последние прогоны» —
    максимум RUNS_RENDER_LIMIT строк. date_iso (например ``2026-12-03``)
    подставляется в заголовок и задаёт границу «вчера» для итогов дня.
    """
    lines: list[str] = [f"# Дневной дайджест {date_iso}"]

    backlog = digest.get("backlog") or {}
    backlog_items = list(backlog.get("items") or [])
    if not backlog_items:
        backlog_items = [{"title": str(title)} for title in (backlog.get("titles") or [])]
    count = int(backlog.get("count") or 0)
    lines += ["", "## Очередь"]
    if count or backlog_items:
        total = count or len(backlog_items)
        lines.append(f"Всего в очереди: {total}")
        lines.extend(_issue_lines(backlog_items, total=total))
    else:
        lines.append("—")

    for section, key, items_key, extra_key in (
        ("Активные", "active", "active_issues", ""),
        ("Провалы", "failed", "failed_issues", "failed_closed_issues"),
    ):
        items = list(digest.get(items_key) or [])
        if not items:
            items = [str(item) for item in (digest.get(key) or [])]
        # Провалы, закрытые в окне, — в том же разделе: провал не должен
        # пропасть из дайджеста (согласованность отчётов, P4.3).
        if extra_key:
            items += list(digest.get(extra_key) or [])
        lines += ["", f"## {section}"]
        if items:
            lines.extend(_issue_lines(items))
        else:
            lines.append("—")

    outcomes = _recent_outcomes(digest.get("outcomes") or [], date_iso=date_iso)
    lines += ["", "## Итоги дня"]
    if outcomes:
        total = len(outcomes)
        shown = outcomes[:OUTCOMES_LIMIT]
        lines.append(f"Всего закрыто: {total}")
        lines += [
            "| # | статус | что сделано / что упало | закрыто |",
            "|---|---|---|---|",
        ]
        for item in shown:
            summary = item.get("summary") or item.get("title")
            lines.append(
                f"| {_cell(item.get('number'))} | {_cell(item.get('status'))} "
                f"| {_cell(summary)} | {_cell(item.get('closed_at'))} |"
            )
        more = total - len(shown)
        if more > 0:
            lines.append(f"- …и ещё {more}")
    else:
        lines.append("—")

    runs = (digest.get("runs") or [])[:RUNS_RENDER_LIMIT]
    lines += ["", "## Последние прогоны"]
    if runs:
        lines += [
            "| проект | id | workflow | status | conclusion | created_at |",
            "|---|---|---|---|---|---|",
        ]
        for run in runs:
            lines.append(
                f"| {_cell(run.get('project'))} | {_cell(run.get('id'))} "
                f"| {_cell(run.get('name'))} | {_cell(run.get('status'))} "
                f"| {_cell(run.get('conclusion'))} | {_cell(run.get('created_at'))} |"
            )
    else:
        lines.append("—")

    projects = digest.get("projects") or []
    lines += ["", "## Живые проекты"]
    if projects:
        lines += [
            "| проект | live | последний прогон | статус |",
            "|---|---|---|---|",
        ]
        for item in projects:
            lines.append(
                f"| {_cell(item.get('alias'))} | {_cell(item.get('live_url'))} "
                f"| {_cell(item.get('last_run'))} | {_cell(item.get('status'))} |"
            )
    else:
        lines.append("—")

    verdicts = digest.get("test_user") or []
    lines += ["", "## Тестирующий юзер"]
    if verdicts:
        total = len(verdicts)
        shown = verdicts[:TEST_USER_LIMIT]
        lines.append(f"Всего вердиктов: {total}")
        lines += [
            "| проект | вердикт | расхождений | задач | дата |",
            "|---|---|---|---|---|",
        ]
        for item in shown:
            lines.append(
                f"| {_cell(item.get('project'))} | {_cell(item.get('verdict'))} "
                f"| {_cell(item.get('mismatches'))} | {_cell(item.get('tasks'))} "
                f"| {_cell(item.get('date'))} |"
            )
        more = total - len(shown)
        if more > 0:
            lines.append(f"- …и ещё {more}")
    else:
        lines.append("—")

    return "\n".join(lines) + "\n"


def enumerate_projects(targets_dir: Path) -> list[dict[str, Any]]:
    """Живые проекты из core/targets/*.yml: alias, repo, branch, live_url, founding_issue.

    Источник истины — манифесты; тестирующий юзер получает ровно эти данные.
    Проект без deployment.url в daily не попадает (нечего показывать глазами).
    `branch` — базовая ветка проекта: SPEC.md читается и пишется именно в ней
    (иначе проект на не-`main` ветке получил бы снимок не туда).
    """
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - PyYAML в requirements.txt
        raise GitHubError(f"PyYAML required for targets scan: {exc}") from exc
    projects: list[dict[str, Any]] = []
    for path in sorted(Path(targets_dir).glob("*.yml")):
        try:
            manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise GitHubError(f"cannot parse {path}: {exc}") from exc
        if not isinstance(manifest, dict):
            continue
        if manifest.get("enabled") is False:
            # Архивный проект (sandbox/lab удалены решением владельца) —
            # в прод-цикл не попадает, остаётся как фикстура для тестов.
            continue
        deployment = manifest.get("deployment") or {}
        url = str(deployment.get("url") or "").strip()
        if not url:
            continue
        projects.append(
            {
                "alias": str(manifest.get("alias") or path.stem),
                "repo": str(manifest.get("repo") or ""),
                "branch": str(manifest.get("branch") or "main"),
                "live_url": url,
                "founding_issue": manifest.get("founding_issue"),
            }
        )
    return projects


def integrations_credentials() -> tuple[str, str]:
    """(token, repo) для repository_dispatch в fah-connection (P4.2).

    Токен обязан быть ОТДЕЛЬНЫМ (INTEGRATIONS_GH_TOKEN c actions:write на
    fah-connection): GH_TOKEN в daily выдаётся App-токеном со scope
    только на core-репозиторий, и dispatch во внешний репо отвечал бы 403.
    Правила:
    - INTEGRATIONS_GH_TOKEN задан (даже пустой) — используется как есть;
      workflow всегда передаёт его явно, поэтому пустое значение = осознанный
      «коннектор отключён» (fail-soft skip, БЕЗ fallback на core-токен);
    - INTEGRATIONS_GH_TOKEN не задан (ручные прогоны вне workflow) — fallback
      на GH_TOKEN только при явном INTEGRATIONS_ALLOW_CORE_TOKEN=1: core-scoped
      токен даёт гарантированный 403 на внешнем репо, поэтому молчаливый
      fallback превратил бы каждый прогон в шум.
    INTEGRATIONS_REPO: не задана -> дефолт, пустая (осознанное отключение)
    -> пустая строка (kick_integrations молча пропустит dispatch).
    """
    dedicated = os.environ.get("INTEGRATIONS_GH_TOKEN")
    if dedicated is not None:
        token = dedicated.strip()
    elif os.environ.get("INTEGRATIONS_ALLOW_CORE_TOKEN", "").strip().lower() in (
        "1",
        "true",
        "yes",
    ):
        token = os.environ.get("GH_TOKEN", "").strip()
    else:
        token = ""
    raw_repo = os.environ.get("INTEGRATIONS_REPO")
    repo = INTEGRATIONS_DEFAULT_REPO if raw_repo is None else raw_repo.strip()
    return token, repo


def kick_integrations(event_type: str, title: str, detail: str = "", url: str = "") -> None:
    """P4.2: событие в fah-connection (Telegram и др.), fail-soft.

    repository_dispatch типа `harness-event` с payload {type,title,detail,url}.
    Токен — отдельный INTEGRATIONS_GH_TOKEN (см. integrations_credentials):
    основной GH_TOKEN имеет scope только на core. 403/404 (токен без scope,
    репо нет), сетевые ошибки и пустой INTEGRATIONS_REPO гасятся: ошибка —
    только в лог, дневной цикл не ломается.
    """
    token, repo = integrations_credentials()
    if not token or not repo:
        print("[daily] integrations skipped: нет токена или репо (fail-soft)", file=sys.stderr)
        return
    payload = {
        "event_type": INTEGRATIONS_EVENT_TYPE,
        "client_payload": {"type": event_type, "title": title, "detail": detail, "url": url},
    }
    try:
        GitHub(token=token).dispatch_event(repo, payload)
        print(f"[daily] integrations kicked: {event_type}")
    except Exception as exc:  # noqa: BLE001
        print(f"[daily] integrations dispatch failed (не влияет на цикл): {exc}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """CLI: собрать дайджест, напечатать, записать файл, прокомментировать issue."""
    parser = argparse.ArgumentParser(
        description="Дневной дайджест автономного цикла harness (A3 groundwork)"
    )
    parser.add_argument("--issue-repo", required=True,
                        help="репозиторий с issue (owner/name)")
    parser.add_argument("--target-repo", required=True,
                        help="target-репозиторий, по которому берутся workflow runs (owner/name)")
    parser.add_argument("--comment-issue", type=int, default=None,
                        help="номер issue, в который опубликовать дайджест комментарием")
    parser.add_argument("--diary-issue", type=int, default=None,
                        help="issue-дневник: откуда берутся сводки тестирующего юзера")
    parser.add_argument("--out", type=Path, default=None,
                        help="файл для записи markdown дайджеста")
    parser.add_argument("--list-projects", action="store_true",
                        help="перечислить живые проекты из core/targets (для daily workflow)")
    parser.add_argument("--targets-dir", type=Path, default=None,
                        help="каталог манифестов (по умолчанию core/targets рядом с модулем)")
    args = parser.parse_args(argv)

    if args.list_projects:
        targets_dir = args.targets_dir or (Path(__file__).resolve().parents[1] / "targets")
        print(json.dumps(enumerate_projects(targets_dir), ensure_ascii=False, indent=2))
        return 0

    gh = GitHub()
    digest = collect_digest(
        gh, args.issue_repo, args.target_repo, diary_issue=args.diary_issue
    )
    date_iso = datetime.now(timezone.utc).date().isoformat()
    markdown = render_digest(digest, date_iso=date_iso)

    print(markdown, end="")
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(markdown, encoding="utf-8")
    if args.comment_issue is not None:
        gh.comment(args.issue_repo, args.comment_issue, markdown)
    # P4.2: событие в fah-connection (Telegram и др.), fail-soft.
    kick_integrations(
        "daily_digest",
        f"Дайджест {date_iso}",
        detail=f"проектов: {len(digest.get('projects') or [])}, вердиктов: {len(digest.get('verdicts') or [])}",
        url="",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
