"""P4.3: согласованность отчётности — один набор данных, три отчёта.

Хроника дня (`scripts/chronicle.py`), дневной дайджест (`scripts/daily.py`)
и проектный отчёт (`scripts/project_report.py`) читают одни и те же issue,
комментарии, события и PR, но каждый собирает факты своим способом. Класс
расхождений «отчёт противоречит сам себе» (владелец, 2026-12-07: «создано 6,
закрыто 9, а в списке 5») закрывается регрессией на ОДНОМ наборе данных:

- закрытые задачи дня одинаковы в хронике, в дайджесте и в отчёте;
- вердикты тестирующего юзера одинаковы в хронике и в дайджесте;
- провалы не теряются ни в одном отчёте;
- агрегатные счётчики не противоречат спискам, а обрезка списка видна в тексте.

Фикстура намеренно больше внутренних лимитов отчётов (10 закрытых issue в
дайджесте, 10 вердиктов, 12 PR, 30 issue на проект) — иначе расхождение не
проявится: тихая обрезка видна только на больших объёмах.
"""
from __future__ import annotations

import sys
import urllib.parse
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import chronicle, daily, project_report  # noqa: E402

DAY = "2026-12-08"
PREV_DAY = "2026-12-07"
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
ISSUE_REPO = "o/core"
DIARY_ISSUE = 15

TARGETS = [
    {
        "alias": "sandbox",
        "repo": "o/sandbox",
        "live_url": "https://example.test/sandbox/",
        "founding_issue": 13,
    },
    {
        "alias": "lab",
        "repo": "o/lab",
        "live_url": "https://example.test/lab/",
        "founding_issue": 16,
    },
]

PROJECTS = [
    {
        "alias": "sandbox",
        "repo": "o/sandbox",
        "founding_issue": 13,
        "url": "https://example.test/sandbox/",
    },
    {
        "alias": "lab",
        "repo": "o/lab",
        "founding_issue": 16,
        "url": "https://example.test/lab/",
    },
]

# Закрытые задачи дня: 13 штук у sandbox (больше OUTCOMES_LIMIT=10) + одна
# у lab. Номер 130 — с обеими метками сразу (падала и закрылась): приоритет
# у `harness:done` должен быть одинаковым во всех отчётах.
DONE_SANDBOX = list(range(101, 114))
DONE_BOTH_LABELS = 130
DONE_LAB = 301
# Закрытые задачи прошлого дня: в отчёте проекта они тоже считаются, но в
# хронике дня — нет (разные границы, а не расхождение).
DONE_PREVIOUS_DAY = list(range(201, 222))
FAILED_OPEN = 140
FAILED_CLOSED = 302
ACTIVE = [150, 151]
BACKLOG = [160, 161]

VERDICT_COUNT = 12


def labels_of(issue: dict[str, Any]) -> set[str]:
    return {str(item.get("name") or "") for item in issue.get("labels", [])}


def make_issue(
    number: int,
    title: str,
    labels: list[str],
    *,
    state: str = "open",
    created_at: str = "2026-12-07T08:00:00Z",
    updated_at: str = "2026-12-08T10:00:00Z",
    closed_at: str = "",
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "state": state,
        "labels": [{"name": name} for name in labels],
        "html_url": f"https://github.com/{ISSUE_REPO}/issues/{number}",
        "created_at": created_at,
        "updated_at": updated_at,
        "closed_at": closed_at,
    }


def merge_body(title: str, pr_url: str, sha: str) -> str:
    return (
        "## Harness: готово\n\n"
        "### Сделано\n\n"
        f"- Задача: {title}\n"
        f"- PR: {pr_url} (`{sha}`)\n\n"
        "### Проверено\n\n"
        "- Verify: build=ok\n\n"
        "### Осталось\n\n"
        "- —\n"
    )


def fail_body() -> str:
    return "## Harness: ошибка\n\n```\nRuntimeError: agent timeout\n```\n"


def diary_note(alias: str, verdict: str, mismatches: str, tasks: str, at: str) -> dict[str, Any]:
    return {
        "created_at": at,
        "html_url": f"https://github.com/{ISSUE_REPO}/issues/{DIARY_ISSUE}#c-{alias}-{at}",
        "body": (
            "<!-- test-user:verdict -->\n\n"
            f"- Проект: {alias}\n"
            f"- Вердикт: {verdict}\n"
            f"- Дата: {DAY}\n"
            f"- Расхождений: {mismatches}\n"
            f"- Новых задач: {tasks}\n"
            "- Живой URL: https://example.test/\n"
            f"- Ишью: https://github.com/{ISSUE_REPO}/issues/13\n"
        ),
    }


class Fixture:
    """Один набор данных для всех трёх отчётов."""

    def __init__(self) -> None:
        self.issues: list[dict[str, Any]] = []
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.events: dict[int, list[dict[str, Any]]] = {}
        self.pulls: list[dict[str, Any]] = []
        self.commits: list[dict[str, Any]] = []
        self._build()

    def _build(self) -> None:
        # Закрытые задачи дня у sandbox.
        for number in DONE_SANDBOX:
            title = f"Задача sandbox {number}"
            pr_url = f"https://github.com/o/sandbox/pull/{number}"
            sha = f"{number:040x}"
            self.issues.append(make_issue(
                number, title, ["target:sandbox", "harness:done"],
                state="closed", created_at="2026-12-07T08:00:00Z",
                updated_at=f"{DAY}T10:00:00Z", closed_at=f"{DAY}T10:00:00Z",
            ))
            self.comments[number] = [{
                "body": merge_body(title, pr_url, sha),
                "created_at": f"{DAY}T10:01:00Z",
            }]
            self.events[number] = [
                {"event": "labeled", "created_at": f"{DAY}T09:00:00Z",
                 "label": {"name": "harness:active"}},
                {"event": "closed", "created_at": f"{DAY}T10:00:00Z"},
            ]
        # Задача с обеими метками: падала и закрылась успехом.
        title = "Задача с обеими метками"
        self.issues.append(make_issue(
            DONE_BOTH_LABELS, title,
            ["target:sandbox", "harness:done", "harness:failed"],
            state="closed", created_at="2026-12-07T08:00:00Z",
            updated_at=f"{DAY}T09:00:00Z", closed_at=f"{DAY}T09:00:00Z",
        ))
        self.comments[DONE_BOTH_LABELS] = [{
            "body": merge_body(title, "https://github.com/o/sandbox/pull/130", "c" * 40),
            "created_at": f"{DAY}T09:01:00Z",
        }]
        # Закрытая задача дня у lab.
        self.issues.append(make_issue(
            DONE_LAB, "Задача lab", ["target:lab", "harness:done"],
            state="closed", created_at="2026-12-07T08:00:00Z",
            updated_at=f"{DAY}T10:00:00Z", closed_at=f"{DAY}T10:00:00Z",
        ))
        self.comments[DONE_LAB] = [{
            "body": merge_body("Задача lab", "https://github.com/o/lab/pull/1", "d" * 40),
            "created_at": f"{DAY}T10:01:00Z",
        }]
        self.events[DONE_LAB] = [
            {"event": "closed", "created_at": f"{DAY}T10:00:00Z"},
        ]
        # Закрытые задачи прошлого дня (в отчёте проекта — в счётчике).
        for number in DONE_PREVIOUS_DAY:
            self.issues.append(make_issue(
                number, f"Вчерашняя задача {number}",
                ["target:sandbox", "harness:done"],
                state="closed", created_at="2026-12-06T08:00:00Z",
                updated_at=f"{PREV_DAY}T10:00:00Z", closed_at=f"{PREV_DAY}T10:00:00Z",
            ))
            self.events[number] = [
                {"event": "closed", "created_at": f"{PREV_DAY}T10:00:00Z"},
            ]
        # Открытый провал: в хронике дня и в «Провалах» дайджеста.
        self.issues.append(make_issue(
            FAILED_OPEN, "Упавшая задача", ["target:sandbox", "harness:failed"],
            created_at="2026-12-06T08:00:00Z", updated_at=f"{DAY}T08:00:00Z",
        ))
        self.comments[FAILED_OPEN] = [{
            "body": fail_body(), "created_at": f"{DAY}T08:01:00Z",
        }]
        self.events[FAILED_OPEN] = [
            {"event": "labeled", "created_at": f"{DAY}T08:00:00Z",
             "label": {"name": "harness:failed"}},
        ]
        # Закрытый провал: в хронике дня, в «Итогах дня» и в «Провалах».
        self.issues.append(make_issue(
            FAILED_CLOSED, "Упавшая и закрытая", ["target:lab", "harness:failed"],
            state="closed", created_at="2026-12-06T08:00:00Z",
            updated_at=f"{DAY}T08:00:00Z", closed_at=f"{DAY}T08:00:00Z",
        ))
        self.comments[FAILED_CLOSED] = [{
            "body": fail_body(), "created_at": f"{DAY}T08:01:00Z",
        }]
        self.events[FAILED_CLOSED] = [
            {"event": "labeled", "created_at": f"{DAY}T08:00:00Z",
             "label": {"name": "harness:failed"}},
            {"event": "closed", "created_at": f"{DAY}T08:00:00Z"},
        ]
        # Активные задачи.
        for number in ACTIVE:
            self.issues.append(make_issue(
                number, f"Активная задача {number}",
                ["target:sandbox", "harness:task" if number == ACTIVE[0] else "harness:continue"],
                created_at=f"{DAY}T07:00:00Z", updated_at=f"{DAY}T07:00:00Z",
            ))
            self.events[number] = [
                {"event": "labeled", "created_at": f"{DAY}T08:00:00Z",
                 "label": {"name": "harness:active"}},
            ]
        # Очередь.
        for number in BACKLOG:
            self.issues.append(make_issue(
                number, f"Задача в очереди {number}", ["target:lab", "harness:backlog"],
                created_at=f"{PREV_DAY}T07:00:00Z", updated_at=f"{PREV_DAY}T07:00:00Z",
            ))
        # PR: 14 у sandbox (больше PRS_LIMIT=12) и один у lab.
        for index, number in enumerate(DONE_SANDBOX + [DONE_BOTH_LABELS], start=1):
            self.pulls.append({
                "repo": "o/sandbox",
                "number": index,
                "title": f"PR sandbox {index}",
                "state": "closed",
                "merged_at": f"{DAY}T{14 - index:02d}:00:00Z",
                "merge_commit_sha": f"{number:040x}",
                "html_url": f"https://github.com/o/sandbox/pull/{index}",
                "head": {"ref": f"harness/issue-{number}"},
            })
        self.pulls.append({
            "repo": "o/lab",
            "number": 1,
            "title": "PR lab 1",
            "state": "closed",
            "merged_at": f"{DAY}T10:00:00Z",
            "merge_commit_sha": "e" * 40,
            "html_url": "https://github.com/o/lab/pull/1",
            "head": {"ref": f"harness/issue-{DONE_LAB}"},
        })
        self.commits.append({
            "repo": "o/sandbox",
            "sha": "abcdef1234567890",
            "commit": {"message": "fix: base path", "author": {"date": f"{DAY}T12:00:00Z"}},
            "author": {"login": "harness-bot"},
        })
        # Вердикты тестирующего юзера: 12 сводок дня (больше TEST_USER_LIMIT).
        notes = []
        for index in range(VERDICT_COUNT):
            alias = "sandbox" if index % 2 == 0 else "lab"
            notes.append(diary_note(
                alias,
                "done ✅" if alias == "sandbox" else "gaps ⚠️",
                "0" if alias == "sandbox" else "1",
                "2" if alias == "sandbox" else "1",
                f"{DAY}T09:{index:02d}:00Z",
            ))
        self.comments[DIARY_ISSUE] = notes
        # Вердикты на founding-issue — их читает проектный отчёт.
        self.comments[13] = [{
            "created_at": f"{DAY}T09:00:00Z",
            "html_url": "u13",
            "user": {"login": "free-autonomy-harness-bot[bot]"},
            "body": "## ✅ Тестовый пользователь: результат соответствует изначальному ишью",
        }]
        self.comments[16] = [{
            "created_at": f"{DAY}T09:00:00Z",
            "html_url": "u16",
            "user": {"login": "free-autonomy-harness-bot[bot]"},
            "body": "## ⚠️ Тестовый пользователь: у изначального ишью остались пробелы",
        }]


class FakeGitHub:
    """Один клиент на три API: хроника (`get`), дайджест, проектный отчёт."""

    def __init__(self, fixture: Fixture) -> None:
        self.fixture = fixture

    # --- хроника: сырой REST
    def get(self, path: str, **kwargs: Any) -> Any:
        if "/issues?" in path:
            query = urllib.parse.parse_qs(path.split("?", 1)[1])
            label = (query.get("labels") or [""])[0]
            state = (query.get("state") or ["all"])[0]
            since = (query.get("since") or [""])[0]
            return [
                issue for issue in self.fixture.issues
                if (not label or label in labels_of(issue))
                and (state == "all" or issue.get("state") == state)
                and (not since or str(issue.get("updated_at") or "") >= since)
            ]
        if "/events" in path:
            number = int(path.split("/issues/", 1)[1].split("/", 1)[0])
            return list(self.fixture.events.get(number, []))
        return []

    # --- общий API комментариев
    def issue_comments(self, repo: str, number: int, per_page: int = 100):
        return list(self.fixture.comments.get(int(number), []))

    # --- дневной дайджест
    def list_issues(
        self,
        repo: str,
        labels: Any = None,
        state: str = "open",
        since: str | None = None,
        limit: int = 100,
        **kwargs: Any,
    ):
        wanted = {labels} if isinstance(labels, str) else set(labels or ())
        out = []
        for issue in self.fixture.issues:
            have = labels_of(issue)
            if wanted and not wanted <= have:
                continue
            if state != "all" and issue.get("state") != state:
                continue
            if since and str(issue.get("updated_at") or "") < since:
                continue
            out.append(issue)
        return out[:limit]

    def list_workflow_runs(self, repo: str, per_page: int = 30):
        return {"total_count": 0, "workflow_runs": []}

    # --- проектный отчёт
    def list_pulls(self, repo: str, state: str = "closed", per_page: int = 100):
        return [
            pull for pull in self.fixture.pulls
            if pull.get("repo") == repo and pull.get("state") == state
        ]

    def list_commits(self, repo: str, sha: str = "main", per_page: int = 30):
        return [commit for commit in self.fixture.commits if commit.get("repo") == repo]

    def list_target_issues(self, repo: str, alias: str, per_page: int = 100):
        return [
            issue for issue in self.fixture.issues
            if f"target:{alias}" in labels_of(issue)
        ]


class FrozenDatetime(datetime):
    """Замороженное «сейчас» — окно дайджеста не должно зависеть от стены."""

    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        return NOW if tz else NOW.replace(tzinfo=None)


class ReportConsistencyTest(unittest.TestCase):
    """Один набор данных → три отчёта → ни одного противоречия."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture = Fixture()
        cls.gh = FakeGitHub(cls.fixture)
        cls.facts = chronicle.collect_day_facts(
            cls.gh,
            issue_repo=ISSUE_REPO,
            diary_issue=DIARY_ISSUE,
            day=DAY,
            targets=TARGETS,
        )
        with mock.patch.object(daily, "datetime", FrozenDatetime):
            cls.digest = daily.collect_digest(
                cls.gh,
                ISSUE_REPO,
                "o/sandbox",
                diary_issue=DIARY_ISSUE,
                run_sources=[
                    {"alias": target["alias"], "repo": target["repo"]}
                    for target in TARGETS
                ],
                projects=PROJECTS,
            )
        cls.digest_text = daily.render_digest(cls.digest, date_iso=DAY)
        cls.report = project_report.build_report(cls.gh, ISSUE_REPO, PROJECTS)
        cls.report_text = project_report.render_report(cls.report, date_iso=DAY)
        cls.day_text = chronicle.render_day_markdown(cls.facts)

    # --- помощники по фактам
    def chronicle_closed(self) -> set[int]:
        """Задачи дня со статусом «закрыта» (по хронике)."""
        return {
            int(task["number"])
            for group in self.facts["repos"]
            for task in group["tasks"]
            if task.get("status") == "закрыта"
        }

    def chronicle_failures(self) -> set[int]:
        return {
            int(failure["number"])
            for group in self.facts["repos"]
            for failure in group["failures"]
        }

    def chronicle_closed_failures(self) -> set[int]:
        return {
            int(failure["number"])
            for group in self.facts["repos"]
            for failure in group["failures"]
            if str(failure.get("closed_at") or "")[:10] == DAY
        }

    def digest_outcomes(self, status: str) -> set[int]:
        """Исходы дайджеста, закрытые именно в этот день."""
        return {
            int(item["number"])
            for item in self.digest["outcomes"]
            if item.get("status") == status
            and str(item.get("closed_at") or "")[:10] == DAY
        }

    def report_closed(self, day: str | None = None) -> set[int]:
        return {
            int(issue["number"])
            for project in self.report
            for issue in project["closed_issues"]
            if day is None or str(issue.get("closed_at") or "")[:10] == day
        }

    def report_open(self) -> set[int]:
        return {
            int(issue["number"])
            for project in self.report
            for issue in project["open_issues"]
        }

    # --- тесты
    def test_closed_tasks_agree_in_all_three_reports(self) -> None:
        """Закрытые задачи дня: хроника == дайджест == проектный отчёт."""
        chronicle_closed = self.chronicle_closed()
        self.assertEqual(
            chronicle_closed,
            set(DONE_SANDBOX) | {DONE_BOTH_LABELS, DONE_LAB},
        )
        self.assertEqual(chronicle_closed, self.digest_outcomes("done"))
        # В отчёте проекта закрыты и успешные задачи, и провалы.
        self.assertEqual(
            self.report_closed(DAY),
            chronicle_closed | self.chronicle_closed_failures(),
        )
        # Прошлый день — в отчёте проекта есть, в хронике дня нет: это разные
        # границы, а не расхождение.
        self.assertTrue(set(DONE_PREVIOUS_DAY) <= self.report_closed())
        self.assertFalse(set(DONE_PREVIOUS_DAY) & chronicle_closed)

    def test_failures_are_not_lost(self) -> None:
        """Провал виден в хронике, в дайджесте и не исчезает из отчёта."""
        failures = self.chronicle_failures()
        self.assertEqual(failures, {FAILED_OPEN, FAILED_CLOSED})

        digest_failures = {
            int(item["number"]) for item in self.digest["failed_issues"]
        } | {
            int(item["number"]) for item in self.digest["failed_closed_issues"]
        }
        self.assertEqual(failures, digest_failures)
        self.assertEqual(self.digest_outcomes("failed"), {FAILED_CLOSED})

        # Провал виден в тексте дайджеста (а не только в счётчике) и в файле дня.
        self.assertIn(f"#{FAILED_OPEN}", self.digest_text)
        self.assertIn(f"#{FAILED_CLOSED}", self.digest_text)
        self.assertIn(f"#### #{FAILED_OPEN}", self.day_text)
        self.assertIn(f"#### #{FAILED_CLOSED}", self.day_text)

    def test_test_user_verdicts_match(self) -> None:
        """Вердикты тест-юзера дня в хронике и в дайджесте — одни и те же."""
        chronicle_verdicts = sorted(
            (
                verdict.get("project"),
                verdict.get("verdict"),
                verdict.get("mismatches"),
                verdict.get("tasks"),
            )
            for group in self.facts["repos"]
            for verdict in group["verdicts"]
        )
        digest_verdicts = sorted(
            (
                verdict.get("project"),
                verdict.get("verdict"),
                verdict.get("mismatches"),
                verdict.get("tasks"),
            )
            for verdict in self.digest["test_user"]
            if str(verdict.get("date") or "") == DAY
        )
        self.assertEqual(len(chronicle_verdicts), VERDICT_COUNT)
        self.assertEqual(chronicle_verdicts, digest_verdicts)

    def test_project_report_keeps_test_user_verdict(self) -> None:
        """Проектный отчёт не теряет вердикт тест-юзера на founding-issue."""
        verdicts = {project["alias"]: project["verdict"] for project in self.report}
        self.assertTrue(verdicts["sandbox"]["ok"])
        self.assertFalse(verdicts["lab"]["ok"])

    def test_digest_counters_match_lists(self) -> None:
        """Счётчик дайджеста равен списку, обрезка — видна в тексте."""
        outcomes = self.digest["outcomes"]
        self.assertEqual(len(outcomes), 37)
        self.assertIn(f"Всего закрыто: {len(outcomes)}", self.digest_text)
        self.assertIn(f"Всего вердиктов: {VERDICT_COUNT}", self.digest_text)

        outcomes_section = self.digest_text.split("## Итоги дня", 1)[1].split(
            "## Последние прогоны", 1
        )[0]
        rows = [
            line for line in outcomes_section.splitlines()
            if line.startswith("| ")
        ][1:]
        self.assertEqual(len(rows), daily.OUTCOMES_LIMIT)
        self.assertIn(f"- …и ещё {len(outcomes) - daily.OUTCOMES_LIMIT}", self.digest_text)

        verdicts_section = self.digest_text.split("## Тестирующий юзер", 1)[1]
        rows = [
            line for line in verdicts_section.splitlines()
            if line.startswith("| ")
        ][1:]
        self.assertEqual(len(rows), daily.TEST_USER_LIMIT)
        self.assertIn(
            f"- …и ещё {VERDICT_COUNT - daily.TEST_USER_LIMIT}", self.digest_text
        )

    def test_project_report_counters_match_lists(self) -> None:
        """Счётчики отчёта — настоящие числа, а не число показанных строк."""
        sandbox = next(project for project in self.report if project["alias"] == "sandbox")
        lab = next(project for project in self.report if project["alias"] == "lab")

        # 35 закрытых задач — больше старого лимита ISSUES_LIMIT=30.
        self.assertEqual(len(sandbox["closed_issues"]), 35)
        self.assertIn("Закрытые задачи (35):", self.report_text)
        self.assertIn("…и ещё 30", self.report_text)
        # 14 слитых PR — больше PRS_LIMIT=12.
        self.assertEqual(len(sandbox["prs"]), 14)
        self.assertIn("всего слито PR: 14", self.report_text)
        self.assertIn("…и ещё 2 PR", self.report_text)
        # Открытые задачи проекта.
        self.assertEqual(len(sandbox["open_issues"]), 3)
        self.assertIn("в работе задач: 3", self.report_text)
        self.assertEqual(self.report_open(), {FAILED_OPEN, *ACTIVE, *BACKLOG})
        # Второй проект: своя арифметика, свои числа.
        self.assertEqual(len(lab["closed_issues"]), 2)
        self.assertIn("Закрытые задачи (2):", self.report_text)
        self.assertIn("всего слито PR: 1", self.report_text)
        self.assertIn("в работе задач: 2", self.report_text)

    def test_all_reports_see_same_active_and_backlog(self) -> None:
        """Активные и очередь — те же issue, что и в хронике дня."""
        digest_active = {int(item["number"]) for item in self.digest["active_issues"]}
        self.assertEqual(digest_active, set(ACTIVE))
        digest_backlog = {int(item["number"]) for item in self.digest["backlog"]["items"]}
        self.assertEqual(digest_backlog, set(BACKLOG))
        self.assertEqual(self.digest["backlog"]["count"], len(BACKLOG))
        self.assertIn(f"Всего в очереди: {len(BACKLOG)}", self.digest_text)


if __name__ == "__main__":
    unittest.main()
