from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import daily  # noqa: E402
from scripts.daily import (  # noqa: E402
    COMPACT_LIMIT,
    RUNS_LIMIT,
    RUNS_RENDER_LIMIT,
    collect_digest,
    render_digest,
)
import yaml  # noqa: E402


def make_issue(number: int, title: str, label_names: list[str], *, state: str = "open") -> dict:
    """Fixture-issue в форме, близкой к ответу GitHub API."""
    return {
        "number": number,
        "title": title,
        "state": state,
        "labels": [{"name": name} for name in label_names],
    }


class PaginationTest(unittest.TestCase):
    """issue_comments обязан тянуть все страницы, а не только первую."""

    def test_issue_comments_paginates_until_short_page(self) -> None:
        from scripts.daily import GitHub as DailyGitHub

        gh = DailyGitHub(token="t")
        calls: list[str] = []

        def fake_request(method, path, *, params=None, data=None):
            page = int((params or {})["page"])
            calls.append(f"page={page}")
            if page == 1:
                return [{"id": i, "body": f"c{i}"} for i in range(100)]
            if page == 2:
                return [{"id": 100 + i, "body": f"c{100 + i}"} for i in range(23)]
            raise AssertionError(f"unexpected page {page}")

        with mock.patch.object(gh, "_request", side_effect=fake_request):
            comments = gh.issue_comments("o/core", 15)
        self.assertEqual(len(comments), 123)
        self.assertEqual(calls, ["page=1", "page=2"])


class MockGitHub:
    """Фейковый GitHub с AND-семантикой меток, как у реального API.

    По сети ничего не ходит: list_issues фильтрует fixture-ишью,
    list_workflow_runs отдаёт fixture-прогоны, comment только запоминает.
    """

    def __init__(
        self,
        issues: list[dict],
        runs: list[dict] | None = None,
        comments: list[dict] | None = None,
        runs_by_repo: dict[str, list[dict]] | None = None,
        comments_by_issue: dict[int, list[dict]] | None = None,
        comments_error: bool = False,
    ) -> None:
        self.issues = issues
        self.runs = runs or []
        self.runs_by_repo = runs_by_repo or {}
        self.comments = comments or []
        self.comments_by_issue = comments_by_issue or {}
        self.comments_error = comments_error
        self.posted: list[tuple[str, int, str]] = []

    def list_issues(self, repo, labels=None, state="open", since=None):
        wanted = set(labels or ())
        return [
            issue
            for issue in self.issues
            if (state == "all" or issue.get("state") == state)
            and wanted <= {label["name"] for label in issue.get("labels", [])}
        ]

    def list_workflow_runs(self, repo, per_page=30):
        runs = self.runs_by_repo.get(repo, self.runs)
        return {"total_count": len(runs), "workflow_runs": runs[:per_page]}

    def issue_comments(self, repo, number, per_page=100):
        if self.comments_error:
            raise daily.GitHubError("comments unavailable")
        if self.comments_by_issue:
            return list(self.comments_by_issue.get(number, []))
        return list(self.comments)

    def comment(self, repo, number, body):
        self.posted.append((repo, number, body))
        return {"id": 1, "html_url": f"https://github.com/{repo}/issues/{number}"}


DIARY_COMMENT = {
    "created_at": "2026-12-04T07:00:00Z",
    "html_url": "https://github.com/o/core/issues/15#issuecomment-1",
    "body": (
        "<!-- test-user:verdict -->\n"
        "\n"
        "- Проект: sandbox\n"
        "- Вердикт: done ✅\n"
        "- Дата: 2026-12-04\n"
        "- Расхождений: 0\n"
        "- Новых задач: 0\n"
        "- Живой URL: https://example.test/\n"
        "- Ишью: https://github.com/o/core/issues/13\n"
    ),
}


FIXTURE_ISSUES = [
    make_issue(1, "Починить guard", ["harness:backlog", "target:sandbox"]),
    make_issue(2, "Добавить тесты дайджеста", ["harness:backlog"]),
    # Issue с обеими активными метками: в дайджесте должен быть ровно один раз.
    make_issue(3, "Задача с двумя метками", ["harness:task", "harness:continue"]),
    make_issue(4, "Продолжить итерацию", ["harness:continue"]),
    make_issue(5, "Упавший прогон", ["harness:failed"]),
    make_issue(6, "Посторонний вопрос", ["question"]),
    make_issue(7, "Закрытая задача из очереди", ["harness:backlog"], state="closed"),
]

FIXTURE_RUNS = [
    {"id": 1001, "name": "daily", "status": "completed", "conclusion": "success",
     "created_at": "2026-12-03T09:00:00Z"},
    {"id": 1002, "name": "work", "status": "in_progress", "conclusion": None,
     "created_at": "2026-12-03T09:05:00Z"},
]


def all_titles(digest: dict) -> list[str]:
    return digest["backlog"]["titles"] + digest["active"] + digest["failed"]


class CollectDigestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.gh = MockGitHub(list(FIXTURE_ISSUES), list(FIXTURE_RUNS))
        self.digest = collect_digest(self.gh, "o/core", "o/sandbox")

    def test_backlog_count_and_titles(self) -> None:
        self.assertEqual(self.digest["backlog"]["count"], 2)
        self.assertEqual(
            self.digest["backlog"]["titles"],
            ["Починить guard", "Добавить тесты дайджеста"],
        )

    def test_active_groups_task_and_continue_without_duplicates(self) -> None:
        # issue #3 носит обе метки и попадает в список ровно один раз.
        self.assertEqual(
            self.digest["active"],
            ["Задача с двумя метками", "Продолжить итерацию"],
        )

    def test_failed_titles(self) -> None:
        self.assertEqual(self.digest["failed"], ["Упавший прогон"])

    def test_issue_without_needed_labels_excluded(self) -> None:
        self.assertNotIn("Посторонний вопрос", all_titles(self.digest))

    def test_closed_issue_excluded(self) -> None:
        self.assertNotIn("Закрытая задача из очереди", all_titles(self.digest))

    def test_runs_shape(self) -> None:
        self.assertEqual(len(self.digest["runs"]), 2)
        self.assertEqual(
            set(self.digest["runs"][0]),
            {"id", "name", "status", "conclusion", "created_at", "project"},
        )
        # Свежие сверху: 1002 (09:05) раньше 1001 (09:00).
        self.assertEqual(self.digest["runs"][0]["name"], "work")
        self.assertIsNone(self.digest["runs"][0]["conclusion"])
        # Обратная совместимость: без run_sources проект — короткое имя репо.
        self.assertEqual(self.digest["runs"][0]["project"], "sandbox")

    def test_backlog_titles_capped_but_count_total(self) -> None:
        issues = [
            make_issue(100 + i, f"Задача {i}", ["harness:backlog"]) for i in range(12)
        ]
        digest = collect_digest(MockGitHub(issues), "o/core", "o/sandbox")
        self.assertEqual(digest["backlog"]["count"], 12)
        self.assertEqual(len(digest["backlog"]["titles"]), 10)

    def test_runs_capped_at_ten(self) -> None:
        runs = [
            {"id": i, "name": "daily", "status": "completed", "conclusion": "success",
             "created_at": "2026-12-03T00:00:00Z"}
            for i in range(RUNS_LIMIT + 2)
        ]
        digest = collect_digest(MockGitHub([], runs), "o/core", "o/sandbox")
        self.assertEqual(len(digest["runs"]), RUNS_LIMIT)

    def test_runs_merge_all_projects_newest_first(self) -> None:
        """Живой баг мульти-target: прогоны со всех проектов, а не projects[0]."""
        gh = MockGitHub(
            [],
            runs_by_repo={
                "o/harness-lab": [
                    {"id": 2001, "name": "Deploy", "status": "completed",
                     "conclusion": "success", "created_at": "2026-12-04T18:00:00Z"},
                ],
                "o/harness-sandbox": [
                    {"id": 1002, "name": "Deploy", "status": "completed",
                     "conclusion": "success", "created_at": "2026-12-03T21:06:46Z"},
                    {"id": 1001, "name": "pages", "status": "completed",
                     "conclusion": "failure", "created_at": "2026-12-02T20:58:25Z"},
                ],
            },
        )
        digest = collect_digest(
            gh, "o/core", "o/harness-lab",
            run_sources=[
                {"alias": "lab", "repo": "o/harness-lab"},
                {"alias": "sandbox", "repo": "o/harness-sandbox"},
            ],
        )
        self.assertEqual([run["id"] for run in digest["runs"]], [2001, 1002, 1001])
        self.assertEqual(
            [run["project"] for run in digest["runs"]], ["lab", "sandbox", "sandbox"]
        )
        # Дедуп по id: один и тот же id в двух источниках не задваивается.
        gh_dup = MockGitHub(
            [],
            runs_by_repo={
                "o/harness-lab": [dict(FIXTURE_RUNS[0])],
                "o/harness-sandbox": [dict(FIXTURE_RUNS[0])],
            },
        )
        digest_dup = collect_digest(
            gh_dup, "o/core", "o/harness-lab",
            run_sources=[
                {"alias": "lab", "repo": "o/harness-lab"},
                {"alias": "sandbox", "repo": "o/harness-sandbox"},
            ],
        )
        self.assertEqual(len(digest_dup["runs"]), 1)


class RenderDigestTest(unittest.TestCase):
    def test_renders_header_sections_and_date(self) -> None:
        digest = collect_digest(
            MockGitHub(list(FIXTURE_ISSUES), list(FIXTURE_RUNS)), "o/core", "o/sandbox"
        )
        text = render_digest(digest, date_iso="2026-12-03")
        self.assertTrue(text.startswith("# Дневной дайджест 2026-12-03"))
        for section in ("## Очередь", "## Активные", "## Провалы", "## Последние прогоны"):
            self.assertIn(section, text)
        # Компактный рендер: строка на issue «#N title».
        self.assertIn("- #1 Починить guard", text)
        self.assertIn("- #3 Задача с двумя метками", text)
        self.assertIn("- #4 Продолжить итерацию", text)
        self.assertIn("- #5 Упавший прогон", text)
        # Issue с двумя метками не дублируется и в отрисовке.
        self.assertEqual(text.count("Задача с двумя метками"), 1)
        self.assertIn(
            "| sandbox | 1001 | daily | completed | success | 2026-12-03T09:00:00Z |",
            text,
        )
        # conclusion=None у идущего прогона не роняет таблицу.
        self.assertIn(
            "| sandbox | 1002 | work | in_progress | — | 2026-12-03T09:05:00Z |", text
        )

    def test_empty_digest_sections_show_dash(self) -> None:
        text = render_digest(
            {"backlog": {"count": 0, "titles": []}, "active": [], "failed": [], "runs": []},
            date_iso="2026-12-03",
        )
        self.assertTrue(text.startswith("# Дневной дайджест 2026-12-03"))
        sections = {
            part.split("\n", 1)[0]: part.split("\n", 1)[1]
            for part in text.split("\n## ")[1:]
        }
        # 7 классических секций — у каждой пустой «—».
        for name in (
            "Очередь", "Активные", "Провалы", "Итоги дня",
            "Последние прогоны", "Живые проекты", "Тестирующий юзер",
        ):
            self.assertIn("—", sections[name], name)
        # Стоимость без источника — честное «н/д», не ноль и не «—».
        self.assertIn("н/д", sections["Стоимость"])
        # Канарейка без данных — явные нули, а не «всё ок».
        self.assertIn(
            "новых задач 0, закрыто 0", sections["Канареечный вопрос недели"]
        )

    def test_backlog_count_rendered(self) -> None:
        digest = collect_digest(
            MockGitHub([make_issue(9, "Одна в очереди", ["harness:backlog"])]),
            "o/core",
            "o/sandbox",
        )
        text = render_digest(digest, date_iso="2026-12-03")
        self.assertIn("Всего в очереди: 1", text)
        self.assertIn("- #9 Одна в очереди", text)

    def test_collect_carries_issue_numbers_for_compact_render(self) -> None:
        """Компактный рендер печатает «#N title»: номера должны быть в данных."""
        digest = collect_digest(
            MockGitHub(list(FIXTURE_ISSUES), list(FIXTURE_RUNS)), "o/core", "o/sandbox"
        )
        self.assertEqual(
            digest["backlog"]["items"],
            [{"number": 1, "title": "Починить guard"},
             {"number": 2, "title": "Добавить тесты дайджеста"}],
        )
        self.assertEqual(
            digest["active_issues"],
            [{"number": 3, "title": "Задача с двумя метками"},
             {"number": 4, "title": "Продолжить итерацию"}],
        )
        self.assertEqual(
            digest["failed_issues"], [{"number": 5, "title": "Упавший прогон"}]
        )


class CompactRenderTest(unittest.TestCase):
    """Гигиена дневника (2026-12-07): лимиты только в рендере + «…и ещё M»."""

    def test_queue_capped_at_five_with_more_line(self) -> None:
        issues = [
            make_issue(100 + i, f"Задача {i}", ["harness:backlog"]) for i in range(12)
        ]
        digest = collect_digest(MockGitHub(issues), "o/core", "o/sandbox")
        text = render_digest(digest, date_iso="2026-12-07")
        self.assertIn("Всего в очереди: 12", text)
        self.assertIn("- #100 Задача 0", text)
        self.assertIn("- #104 Задача 4", text)
        self.assertNotIn("- #105", text)  # шестая строка уже за лимитом
        self.assertIn("- …и ещё 7", text)
        # Сбор не урезан: в данных по-прежнему до 10 titles.
        self.assertEqual(len(digest["backlog"]["titles"]), 10)

    def test_active_and_failed_capped_with_more_line(self) -> None:
        issues = (
            [make_issue(30 + i, f"Активная {i}", ["harness:task"]) for i in range(7)]
            + [make_issue(40 + i, f"Упавшая {i}", ["harness:failed"]) for i in range(6)]
        )
        digest = collect_digest(MockGitHub(issues), "o/core", "o/sandbox")
        text = render_digest(digest, date_iso="2026-12-07")
        self.assertIn("- #30 Активная 0", text)
        self.assertIn("- #34 Активная 4", text)
        self.assertNotIn("- #35", text)
        self.assertIn("- …и ещё 2", text)
        self.assertIn("- #40 Упавшая 0", text)
        self.assertIn("- #44 Упавшая 4", text)
        self.assertNotIn("- #45 Упавшая 5", text)
        self.assertIn("- …и ещё 1", text)

    def test_runs_table_capped_at_five_rows(self) -> None:
        runs = [
            {"id": i, "name": "daily", "status": "completed", "conclusion": "success",
             "created_at": f"2026-12-03T00:{i:02d}:00Z"}
            for i in range(RUNS_LIMIT + 2)
        ]
        digest = collect_digest(MockGitHub([], runs), "o/core", "o/sandbox")
        self.assertEqual(len(digest["runs"]), RUNS_LIMIT)  # сбор не урезан
        text = render_digest(digest, date_iso="2026-12-07")
        runs_section = text.split("## Последние прогоны", 1)[1].split(
            "## Живые проекты", 1
        )[0]
        self.assertEqual(runs_section.count("| sandbox | "), RUNS_RENDER_LIMIT)
        self.assertIn("| sandbox | 11 |", text)
        self.assertIn("| sandbox | 7 |", text)
        self.assertNotIn("| sandbox | 6 |", text)  # показаны 5 свежих: 11…7

    def test_outcomes_only_since_yesterday(self) -> None:
        digest = {"outcomes": [
            {"number": 21, "status": "done", "title": "Сегодня", "summary": "",
             "closed_at": "2026-12-07T10:00:00Z"},
            {"number": 22, "status": "done", "title": "Вчера", "summary": "",
             "closed_at": "2026-12-06T10:00:00Z"},
            {"number": 23, "status": "done", "title": "Позавчера", "summary": "",
             "closed_at": "2026-12-05T10:00:00Z"},
        ]}
        text = render_digest(digest, date_iso="2026-12-07")
        self.assertIn("| 21 |", text)
        self.assertIn("| 22 |", text)
        self.assertNotIn("| 23 |", text)

    def test_outcomes_without_closed_at_are_kept(self) -> None:
        digest = {"outcomes": [
            {"number": 24, "status": "done", "title": "Без даты", "summary": "",
             "closed_at": ""},
        ]}
        text = render_digest(digest, date_iso="2026-12-07")
        self.assertIn("| 24 |", text)

    def test_plain_string_items_still_render(self) -> None:
        """Обратная совместимость: данные со строками без номеров не падают."""
        text = render_digest(
            {"backlog": {"count": 1, "titles": ["Старый формат"]},
             "active": ["Старое активное"], "failed": [], "runs": []},
            date_iso="2026-12-07",
        )
        self.assertIn("- Старый формат", text)
        self.assertIn("- Старое активное", text)


class TestUserVerdictsTest(unittest.TestCase):
    """A3: интеграция test-user в дневник — сводки видны в дайджесте."""

    def test_parses_fields_from_marker_comment(self) -> None:
        fields = daily.parse_test_user_fields(DIARY_COMMENT["body"])
        self.assertEqual(fields["project"], "sandbox")
        self.assertEqual(fields["verdict"], "done ✅")
        self.assertEqual(fields["date"], "2026-12-04")
        self.assertEqual(fields["mismatches"], "0")
        self.assertEqual(fields["tasks"], "0")

    def test_unknown_labels_are_ignored(self) -> None:
        fields = daily.parse_test_user_fields(
            "<!-- test-user:verdict -->\n- Чужое поле: x\n- Проект: demo\n"
        )
        self.assertEqual(fields, {"project": "demo"})

    def test_collect_reads_verdicts_from_diary(self) -> None:
        gh = MockGitHub([], comments=[DIARY_COMMENT])
        verdicts = daily.collect_test_user_verdicts(gh, "o/core", 15)
        self.assertEqual(len(verdicts), 1)
        self.assertEqual(verdicts[0]["project"], "sandbox")
        self.assertEqual(verdicts[0]["verdict"], "done ✅")

    def test_collect_without_diary_issue_returns_empty(self) -> None:
        gh = MockGitHub([], comments=[DIARY_COMMENT])
        self.assertEqual(daily.collect_test_user_verdicts(gh, "o/core", None), [])
        self.assertEqual(daily.collect_test_user_verdicts(gh, "o/core", 0), [])

    def test_collect_ignores_comments_without_marker(self) -> None:
        gh = MockGitHub([], comments=[{"body": "обычный комментарий", "created_at": "x"}])
        self.assertEqual(daily.collect_test_user_verdicts(gh, "o/core", 15), [])

    def test_digest_contains_test_user_section(self) -> None:
        gh = MockGitHub(list(FIXTURE_ISSUES), list(FIXTURE_RUNS), comments=[DIARY_COMMENT])
        digest = collect_digest(gh, "o/core", "o/sandbox", diary_issue=15)
        text = render_digest(digest, date_iso="2026-12-04")
        self.assertIn("## Тестирующий юзер", text)
        self.assertIn("| sandbox | done ✅ | 0 | 0 | 2026-12-04 |", text)

    def test_digest_without_verdicts_shows_dash(self) -> None:
        gh = MockGitHub(list(FIXTURE_ISSUES), list(FIXTURE_RUNS))
        digest = collect_digest(gh, "o/core", "o/sandbox", diary_issue=15)
        text = render_digest(digest, date_iso="2026-12-04")
        self.assertIn("## Тестирующий юзер", text)
        self.assertIn("\n—\n", text)


DONE_ISSUE = {
    "number": 21,
    "title": "Починить external verify",
    "state": "closed",
    "closed_at": "2026-12-05T10:00:00Z",
    "html_url": "https://github.com/o/core/issues/21",
    "labels": [{"name": "harness:done"}],
}
FAILED_ISSUE = {
    "number": 22,
    "title": "Упавшая задача",
    "state": "closed",
    "closed_at": "2026-12-05T12:00:00Z",
    "html_url": "https://github.com/o/core/issues/22",
    "labels": [{"name": "harness:failed"}],
}
OLD_ISSUE = {
    "number": 23,
    "title": "Старое закрытие",
    "state": "closed",
    "closed_at": "2026-01-01T00:00:00Z",
    "html_url": "https://github.com/o/core/issues/23",
    "labels": [{"name": "harness:done"}],
}
OUTCOME_COMMENTS = {
    21: [{
        "body": (
            "## Harness: готово\n\n### Сделано\n\n"
            "- Задача: Починить external verify\n- PR: https://example.invalid/pr/2\n"
        )
    }],
    22: [{"body": "## Harness: ошибка\n\n```\nall routes failed\n```\n"}],
}


class OutcomesTest(unittest.TestCase):
    """P2.7: «Итоги дня» — что закрылось и чем закончилось."""

    def setUp(self) -> None:
        self.since = datetime(2026, 12, 4, tzinfo=timezone.utc)
        self.gh = MockGitHub(
            [DONE_ISSUE, FAILED_ISSUE, OLD_ISSUE],
            comments_by_issue=OUTCOME_COMMENTS,
        )

    def test_collects_recent_done_and_failed_with_summary(self) -> None:
        outcomes = daily.collect_outcomes(self.gh, "o/core", since=self.since)
        self.assertEqual([item["number"] for item in outcomes], [22, 21])
        by_number = {item["number"]: item for item in outcomes}
        self.assertEqual(by_number[21]["status"], "done")
        self.assertEqual(by_number[22]["status"], "failed")
        self.assertEqual(by_number[21]["summary"], "Починить external verify")
        self.assertEqual(by_number[22]["summary"], "all routes failed")

    def test_old_closed_issue_is_outside_window(self) -> None:
        outcomes = daily.collect_outcomes(self.gh, "o/core", since=self.since)
        self.assertNotIn(23, [item["number"] for item in outcomes])

    def test_done_wins_when_issue_has_both_labels(self) -> None:
        both = dict(DONE_ISSUE)
        both["number"] = 24
        both["labels"] = [{"name": "harness:done"}, {"name": "harness:failed"}]
        gh = MockGitHub([both], comments_by_issue={24: []})
        outcomes = daily.collect_outcomes(gh, "o/core", since=self.since)
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0]["status"], "done")

    def test_technical_only_comment_falls_back_to_title(self) -> None:
        """Старый финал без P2.6: «- PR: #12» — не суть, показываем заголовок.

        Живой дефект первого прогона P2.7: core#16 в «Итогах дня» выглядел
        как «PR: #12».
        """
        gh = MockGitHub(
            [DONE_ISSUE],
            comments_by_issue={21: [{
                "body": "## Harness: готово\n\n- PR: #12\n- Маршрут: `kimi`\n"
                        "- Файлы: a.py\n- Verify: build=ok\n"
                        "- Состояние: **слит автоматически** ✅\n"
            }]},
        )
        outcomes = daily.collect_outcomes(gh, "o/core", since=self.since)
        self.assertEqual(outcomes[0]["summary"], "")

    def test_any_free_line_from_technical_header_is_not_a_summary(self) -> None:
        """Любая строка старой техшапки — не суть: «Ветка: …», «Патч: …».

        Живые примеры третьего прогона: «Состояние: слит автоматически»,
        «Ветка: `harness/spec-16`». Рендер берёт заголовок issue.
        """
        gh = MockGitHub(
            [DONE_ISSUE],
            comments_by_issue={21: [{
                "body": "## Harness: готово\n\n- Ветка: `harness/spec-16`\n"
                        "- Патч: 3 файла\n"
            }]},
        )
        outcomes = daily.collect_outcomes(gh, "o/core", since=self.since)
        self.assertEqual(outcomes[0]["summary"], "")

    def test_done_issue_does_not_borrow_old_failure_reason(self) -> None:
        """У done-issue мог быть старый «## Harness: ошибка» — не берём его.

        Живой пример: core#16 в итоге done, но в истории есть
        «HarnessError: merge failed after 3 attempts…»; в «Итогах дня»
        должно быть название задачи, а не старая ошибка.
        """
        gh = MockGitHub(
            [DONE_ISSUE],
            comments_by_issue={21: [{
                "body": "## Harness: ошибка\n\n```\nHarnessError: merge failed\n```\n"
            }]},
        )
        outcomes = daily.collect_outcomes(gh, "o/core", since=self.since)
        self.assertEqual(outcomes[0]["summary"], "")

    def test_failed_issue_uses_error_text(self) -> None:
        gh = MockGitHub(
            [FAILED_ISSUE],
            comments_by_issue={22: [{
                "body": "## Harness: ошибка\n\n```\nall routes failed\n```\n"
            }]},
        )
        outcomes = daily.collect_outcomes(gh, "o/core", since=self.since)
        self.assertEqual(outcomes[0]["summary"], "all routes failed")

    def test_comments_api_error_is_fail_soft(self) -> None:
        gh = MockGitHub([DONE_ISSUE], comments_error=True)
        outcomes = daily.collect_outcomes(gh, "o/core", since=self.since)
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0]["summary"], "")

    def test_render_outcomes_uses_title_when_summary_missing(self) -> None:
        digest = {"outcomes": [{
            "number": 21, "status": "done", "title": "Починить verify",
            "summary": "", "closed_at": "2026-12-05T10:00:00Z",
        }]}
        text = render_digest(digest, date_iso="2026-12-05")
        self.assertIn("## Итоги дня", text)
        self.assertIn("| 21 | done | Починить verify |", text)


class ProjectStatusTest(unittest.TestCase):
    """P2.7: «Живые проекты» — last run + live URL по каждому target."""

    def test_last_run_per_project_and_missing_project(self) -> None:
        gh = MockGitHub(
            [],
            runs_by_repo={
                "o/harness-lab": [
                    {"id": 1, "name": "agent", "status": "completed",
                     "conclusion": "failure", "created_at": "2026-12-05T09:00:00Z"},
                    {"id": 2, "name": "agent", "status": "completed",
                     "conclusion": "success", "created_at": "2026-12-05T11:00:00Z"},
                ],
                "o/harness-sandbox": [
                    {"id": 3, "name": "deploy", "status": "in_progress",
                     "conclusion": None, "created_at": "2026-12-05T10:00:00Z"},
                ],
            },
        )
        digest = collect_digest(
            gh, "o/core", "o/harness-sandbox",
            run_sources=[
                {"alias": "lab", "repo": "o/harness-lab"},
                {"alias": "sandbox", "repo": "o/harness-sandbox"},
            ],
            projects=[
                {"alias": "lab", "repo": "o/harness-lab",
                 "live_url": "https://o.github.io/harness-lab/"},
                {"alias": "sandbox", "repo": "o/harness-sandbox",
                 "live_url": "https://o.github.io/harness-sandbox/"},
                {"alias": "empty", "repo": "o/empty"},
            ],
        )
        statuses = {item["alias"]: item for item in digest["projects"]}
        self.assertEqual(statuses["lab"]["status"], "success")
        self.assertEqual(statuses["lab"]["last_run"], "agent #2")
        self.assertEqual(statuses["sandbox"]["status"], "in_progress")
        self.assertEqual(statuses["empty"]["status"], "нет прогонов")
        text = render_digest(digest, date_iso="2026-12-05")
        self.assertIn("## Живые проекты", text)
        self.assertIn("https://o.github.io/harness-lab/", text)
        self.assertIn("| empty | — | — | нет прогонов |", text)

    def test_without_projects_uses_run_sources(self) -> None:
        digest = collect_digest(
            MockGitHub([], runs_by_repo={"o/r": [
                {"id": 9, "name": "agent", "status": "completed",
                 "conclusion": "success", "created_at": "2026-12-05T09:00:00Z"},
            ]}),
            "o/core", "o/r",
            run_sources=[{"alias": "r", "repo": "o/r"}],
        )
        self.assertEqual(digest["projects"][0]["alias"], "r")
        self.assertEqual(digest["projects"][0]["status"], "success")


class EnumerateProjectsTest(unittest.TestCase):
    """Манифест — источник истины: базовая ветка проекта едет в SPEC-шаг.

    SPEC.md читается и пишется в базовой ветке проекта; если daily не
    передаёт её из манифеста, test-user работает с веткой `main` по умолчанию
    (у projects с другой базой ветки снимок ушёл бы не туда).
    """

    def _manifest(self, root: Path, body: str) -> None:
        (root / "sandbox.yml").write_text(body, encoding="utf-8")

    def test_branch_is_carried_from_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._manifest(root, (
                "alias: sandbox\nrepo: o/sandbox\nbranch: release\n"
                "founding_issue: 13\n"
                "deployment:\n  url: https://live\n"
            ))
            projects = daily.enumerate_projects(root)
            self.assertEqual(len(projects), 1)
            self.assertEqual(projects[0]["branch"], "release")
            self.assertEqual(projects[0]["founding_issue"], 13)

    def test_default_branch_is_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._manifest(root, (
                "alias: sandbox\nrepo: o/sandbox\nfounding_issue: 13\n"
                "deployment:\n  url: https://live\n"
            ))
            projects = daily.enumerate_projects(root)
            self.assertEqual(projects[0]["branch"], "main")


class CliTest(unittest.TestCase):
    def test_cli_prints_writes_file_and_comments_issue(self) -> None:
        gh = MockGitHub(list(FIXTURE_ISSUES), list(FIXTURE_RUNS))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "digest.md"
            buf = io.StringIO()
            with mock.patch.object(daily, "GitHub", return_value=gh), \
                    contextlib.redirect_stdout(buf):
                code = daily.main([
                    "--issue-repo", "o/core",
                    "--target-repo", "o/sandbox",
                    "--comment-issue", "42",
                    "--out", str(out),
                ])
            self.assertEqual(code, 0)
            text = out.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("# Дневной дайджест "))
            self.assertIn("## Очередь", text)
            self.assertEqual(buf.getvalue(), text)  # напечатано ровно то же
            self.assertEqual(len(gh.posted), 1)
            repo, number, body = gh.posted[0]
            self.assertEqual((repo, number), ("o/core", 42))
            self.assertEqual(body, text)

    def test_cli_without_optional_flags_does_not_write_or_comment(self) -> None:
        gh = MockGitHub(list(FIXTURE_ISSUES), list(FIXTURE_RUNS))
        buf = io.StringIO()
        with mock.patch.object(daily, "GitHub", return_value=gh), \
                contextlib.redirect_stdout(buf):
            code = daily.main(["--issue-repo", "o/core", "--target-repo", "o/sandbox"])
        self.assertEqual(code, 0)
        self.assertIn("# Дневной дайджест ", buf.getvalue())
        self.assertEqual(gh.posted, [])


class AbExperimentHygieneTest(unittest.TestCase):
    """A/B-пары памяти не попадают в обычную очередь (2026-12-11: #46/#47/#70).

    Daily продвигал A/B-ишью из backlog в task: пара получала harness:task
    (обычная очередь её не берёт) и теряла harness:backlog.
    """

    @staticmethod
    def ab_issue(number: int, labels: list[str], *, created: str = "2026-12-01T00:00:00Z") -> dict:
        issue = make_issue(number, f"A/B pair {number}", labels)
        issue["body"] = "## Задача\n\nтекст\n\n<!-- ab-pair:pair17 -->"
        issue["created_at"] = created
        return issue

    def test_ab_experiment_detected_by_marker(self) -> None:
        self.assertTrue(daily.is_ab_experiment(self.ab_issue(1, [])))
        self.assertFalse(daily.is_ab_experiment(make_issue(2, "обычная", [])))

    def test_backlog_candidate_skips_ab_experiments(self) -> None:
        ab = self.ab_issue(1, ["harness:backlog"], created="2026-12-01T00:00:00Z")
        normal = make_issue(2, "обычная задача", ["harness:backlog"])
        normal["created_at"] = "2026-12-05T00:00:00Z"
        pr = make_issue(3, "PR", ["harness:backlog"])
        pr["pull_request"] = {"url": "https://example.invalid/pr/1"}
        pr["created_at"] = "2026-12-02T00:00:00Z"
        self.assertEqual(daily.pick_backlog_candidate([ab, normal, pr])["number"], 2)

    def test_backlog_candidate_skips_parked_dry_run_without_body(self) -> None:
        """Паркованная issue без body (GraphQL-ветка list_issues) не продвигается.

        Живой баг 2026-12-12: #70 получил harness:task шагом «promote backlog»,
        потому что в ответе GraphQL не было body — маркер пары не читался.
        """
        parked = make_issue(70, "pair12 baseline", ["harness:backlog", "harness:dry-run"])
        parked.pop("body", None)
        parked["created_at"] = "2026-12-01T00:00:00Z"
        normal = make_issue(2, "обычная задача", ["harness:backlog"])
        normal["created_at"] = "2026-12-05T00:00:00Z"
        self.assertEqual(daily.pick_backlog_candidate([parked, normal])["number"], 2)

    def test_backlog_candidate_none_when_only_ab_experiments(self) -> None:
        ab = self.ab_issue(1, ["harness:backlog"])
        self.assertIsNone(daily.pick_backlog_candidate([ab]))

    def test_ab_label_plan_removes_queue_labels_and_restores_backlog(self) -> None:
        issue = self.ab_issue(46, ["harness:task", "harness:failed", "harness:dry-run", "target:fain"])
        self.assertEqual(
            daily.ab_label_plan(issue),
            {"add": ["harness:backlog"], "remove": ["harness:task"]},
        )

    def test_ab_label_plan_noop_for_correct_pair(self) -> None:
        issue = self.ab_issue(71, ["harness:dry-run", "harness:backlog", "target:fain"])
        self.assertEqual(daily.ab_label_plan(issue), {"add": [], "remove": []})

    def test_ab_label_plan_noop_while_active(self) -> None:
        issue = self.ab_issue(72, ["harness:active", "harness:dry-run", "harness:task"])
        self.assertEqual(daily.ab_label_plan(issue), {"add": [], "remove": []})

    def test_ab_label_plan_noop_without_dry_run(self) -> None:
        """`core / resume` вернул пару в очередь — метки не трогаем."""
        issue = self.ab_issue(73, ["harness:task", "harness:backlog"])
        self.assertEqual(daily.ab_label_plan(issue), {"add": [], "remove": []})


def make_usage_zip(files: dict[str, dict | str]) -> bytes:
    """Zip с usage*.json — то, что отдаёт скачивание артефакта прогона.

    Строковый payload пишется как есть: так тест кладёт в JSON литерал
    длиннее int→str лимита (json.dumps на нём сам падает).
    """
    import io
    import zipfile as zf

    buffer = io.BytesIO()
    with zf.ZipFile(buffer, "w") as archive:
        for name, payload in files.items():
            text = payload if isinstance(payload, str) else json.dumps(payload)
            archive.writestr(name, text)
    return buffer.getvalue()


def make_corrupt_deflate_zip() -> bytes:
    """Zip, у которого испорчен deflate-поток члена: extractall → zlib.error."""
    import struct
    import zipfile as zf

    buffer = io.BytesIO()
    with zf.ZipFile(buffer, "w", compression=zf.ZIP_DEFLATED) as archive:
        archive.writestr("usage-1.json", json.dumps(USAGE_RICH))
    raw = bytearray(buffer.getvalue())
    # Локальный заголовок: 30 байт + имя + extra; дальше сжатые данные.
    *_, name_len, extra_len = struct.unpack("<IHHHHHIIIHH", raw[:30])
    data_start = 30 + name_len + extra_len
    raw[data_start:data_start + 4] = b"\xff\xff\xff\xff"  # reserved deflate block
    return bytes(raw)


def make_encrypted_flag_zip() -> bytes:
    """Zip с флагом шифрования в central directory: extractall → RuntimeError."""
    import zipfile as zf

    buffer = io.BytesIO()
    with zf.ZipFile(buffer, "w") as archive:
        archive.writestr("usage-1.json", json.dumps(USAGE_RICH))
    raw = bytearray(buffer.getvalue())
    pos = raw.index(b"PK\x01\x02")  # central directory header
    raw[pos + 8] |= 0x1  # general purpose flag: bit 0 = encrypted
    return bytes(raw)


class CostGitHub:
    """Фейк для collect_cost: прогоны, артефакты, zip-скачивание."""

    def __init__(
        self,
        runs: list[dict] | None = None,
        artifacts_by_run: dict[int, list[dict]] | None = None,
        zips_by_artifact: dict[int, bytes] | None = None,
        artifacts_error: bool = False,
    ) -> None:
        self.runs = runs or []
        self.artifacts_by_run = artifacts_by_run or {}
        self.zips_by_artifact = zips_by_artifact or {}
        self.artifacts_error = artifacts_error
        self.downloaded: list[int] = []

    def list_workflow_runs(self, repo, per_page=30):
        return {"total_count": len(self.runs), "workflow_runs": self.runs[:per_page]}

    def list_run_artifacts(self, repo, run_id):
        if self.artifacts_error:
            raise daily.GitHubError("GitHub API 403 for artifacts")
        return list(self.artifacts_by_run.get(int(run_id), []))

    def download_artifact(self, repo, artifact_id, dest):
        payload = self.zips_by_artifact.get(int(artifact_id))
        if payload is None:
            raise daily.GitHubError("GitHub API 404 for artifact zip")
        self.downloaded.append(int(artifact_id))
        from pathlib import Path as _Path

        dest = _Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
        return dest


FROZEN_NOW = datetime(2026, 12, 8, 6, 0, tzinfo=timezone.utc)
RUN_TODAY = {
    "id": 501, "name": "test-user", "status": "completed",
    "conclusion": "success", "created_at": "2026-12-08T05:00:00Z",
}
RUN_YESTERDAY = {
    "id": 502, "name": "agent", "status": "completed",
    "conclusion": "success", "created_at": "2026-12-07T23:00:00Z",
}
RUN_LAST_WEEK = {
    "id": 503, "name": "agent", "status": "completed",
    "conclusion": "success", "created_at": "2026-12-01T10:00:00Z",
}
USAGE_RICH = {"api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
              "estimated_cost": 0.25}
USAGE_POOR = {"api_calls": 1, "input_tokens": 10, "output_tokens": 5}


class _FrozenDatetime(datetime):
    """Замороженное «сейчас» для collect_digest (окно канарейки)."""

    @classmethod
    def now(cls, tz=None):
        return FROZEN_NOW if tz else FROZEN_NOW.replace(tzinfo=None)


class CollectCostTest(unittest.TestCase):
    """A3+: стоимость дня из usage-артефактов прогонов work-репо."""

    def cost_gh(self, runs, artifacts=None, zips=None, **kwargs) -> CostGitHub:
        return CostGitHub(
            runs, artifacts or {}, zips or {}, **kwargs
        )

    def test_aggregates_usage_artifacts_in_window(self) -> None:
        gh = self.cost_gh(
            [RUN_TODAY, RUN_YESTERDAY, RUN_LAST_WEEK],
            artifacts={
                501: [{"id": 11, "name": "harness-output", "expired": False}],
                502: [{"id": 12, "name": "harness-output", "expired": False}],
            },
            zips={
                11: make_usage_zip({"usage-1.json": USAGE_RICH}),
                12: make_usage_zip({"usage-1.json": USAGE_RICH}),
            },
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["status"], "ok")
        # Прогон прошлой недели за окном — не сканируется.
        self.assertEqual(cost["runs_in_window"], 2)
        self.assertEqual(cost["runs_scanned"], 2)
        self.assertEqual([row["run_id"] for row in cost["rows"]], [501, 502])
        self.assertEqual(cost["api_calls"], 6)
        self.assertEqual(cost["input_tokens"], 2000)
        self.assertEqual(cost["output_tokens"], 400)
        self.assertEqual(cost["estimated_cost_usd"], 0.5)
        self.assertEqual(cost["cost_unknown_count"], 0)

    def test_unknown_cost_is_not_zero(self) -> None:
        """usage без цены: сумма — None (н/д), а не ложный 0."""
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_POOR})},
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["status"], "ok")
        self.assertIsNone(cost["estimated_cost_usd"])
        self.assertEqual(cost["cost_unknown_count"], 1)
        self.assertEqual(cost["api_calls"], 1)

    def test_mixed_cost_totals_lower_bound(self) -> None:
        gh = self.cost_gh(
            [RUN_TODAY, RUN_YESTERDAY],
            artifacts={
                501: [{"id": 11, "name": "harness-output"}],
                502: [{"id": 12, "name": "harness-output"}],
            },
            zips={
                11: make_usage_zip({"usage-1.json": USAGE_RICH}),
                12: make_usage_zip({"usage-1.json": USAGE_POOR}),
            },
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["estimated_cost_usd"], 0.25)
        self.assertEqual(cost["cost_unknown_count"], 1)

    def test_known_cost_but_none_total_is_unknown(self) -> None:
        """aggregate вернул None (переполнение): не маскируем нулём.

        Строка прогона знает цену, но итог агрегата — None: прогон не
        считается «известным», cost_unknown инкрементируется.
        """
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        report = {
            "rows": [{
                "file": "usage-1.json", "route": "test",
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": 0.25, "cost_missing": False,
            }],
            "totals": {
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": None, "cost_unknown_count": 0,
            },
        }
        with mock.patch.object(daily, "usage_aggregate", return_value=report):
            cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["status"], "ok")
        self.assertIsNone(cost["estimated_cost_usd"])
        self.assertEqual(cost["cost_unknown_count"], 1)
        self.assertIsNone(cost["rows"][0]["estimated_cost_usd"])

    def test_overflowing_aggregate_total_is_unknown(self) -> None:
        """Реальный aggregate: 1e308 + 1e308 = inf → unknown, не «$inf»."""
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({
                "usage-1.json": {"api_calls": 1, "estimated_cost_usd": 1e308},
                "usage-2.json": {"api_calls": 1, "estimated_cost_usd": 1e308},
            })},
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["status"], "ok")
        self.assertIsNone(cost["estimated_cost_usd"])
        self.assertEqual(cost["cost_unknown_count"], 1)
        self.assertIsNone(cost["rows"][0]["estimated_cost_usd"])
        text = render_digest({"cost": cost}, date_iso="2026-12-08")
        # Ни строка прогона, ни итог не показывают «$0.0000»/«$inf».
        self.assertIn("| н/д |", text)
        self.assertIn("Всего: н/д", text)
        self.assertNotIn("$0.0000", text)
        self.assertNotIn("$inf", text)

    def test_nan_total_is_unknown(self) -> None:
        """NaN-итог агрегата — тот же класс, что inf: не known."""
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        report = {
            "rows": [{
                "file": "usage-1.json", "route": "test",
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": 0.25, "cost_missing": False,
            }],
            "totals": {
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": float("nan"), "cost_unknown_count": 0,
            },
        }
        with mock.patch.object(daily, "usage_aggregate", return_value=report):
            cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertIsNone(cost["estimated_cost_usd"])
        self.assertEqual(cost["cost_unknown_count"], 1)
        self.assertIsNone(cost["rows"][0]["estimated_cost_usd"])

    def test_cross_run_sum_overflow_is_unknown(self) -> None:
        """Сумма конечных итогов прогонов тоже может переполниться."""
        gh = self.cost_gh(
            [RUN_TODAY, RUN_YESTERDAY],
            artifacts={
                501: [{"id": 11, "name": "harness-output"}],
                502: [{"id": 12, "name": "harness-output"}],
            },
            zips={
                11: make_usage_zip({"usage-1.json": {"estimated_cost_usd": 1e308}}),
                12: make_usage_zip({"usage-1.json": {"estimated_cost_usd": 1e308}}),
            },
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertIsNone(cost["estimated_cost_usd"])
        # F2: переполнение суммы — тоже «неизвестно», а не 0.
        self.assertGreaterEqual(cost["cost_unknown_count"], 1)
        text = render_digest({"cost": cost}, date_iso="2026-12-08")
        self.assertIn("Всего: н/д (сумма цен переполнена)", text)
        self.assertNotIn("цена в usage-артефактах отсутствует", text)

    def test_bad_run_ids_are_skipped_not_raised(self) -> None:
        """Мусорный id: fail-soft skip, без ValueError/TypeError и усечения."""
        for bad in ("abc", "\ud800", [1], {"x": 1}, 1.5, True, "9" * 5000):
            with self.subTest(run_id=bad):
                gh = self.cost_gh(
                    [dict(RUN_TODAY, id=bad)],
                    artifacts={1: [{"id": 11, "name": "harness-output"}]},
                    zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
                )
                cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
                self.assertEqual(cost["rows"], [])
                self.assertEqual(gh.downloaded, [])

    def test_overlong_run_id_is_skipped_before_str(self) -> None:
        """F1/F3: id длиннее 20 цифр не доходит до f-string (int→str limit)."""
        for bad in (10 ** 5000, -(10 ** 5000), "9" * 21, "9" * 4300):
            key = int(bad) if isinstance(bad, str) else bad
            size = len(bad) if isinstance(bad, str) else bad.bit_length()
            with self.subTest(kind=type(bad).__name__, size=size):
                gh = self.cost_gh(
                    [dict(RUN_TODAY, id=bad)],
                    # Артефакт есть: без отсечения id дошёл бы до
                    # f"cost-{run_id}-" и упал на лимите цифр int→str.
                    artifacts={key: [{"id": 11, "name": "harness-output"}]},
                    zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
                )
                cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
                self.assertEqual(cost["rows"], [])
                self.assertEqual(cost["errors"], [])
                self.assertEqual(gh.downloaded, [])

    def test_run_id_at_digit_cap_is_accepted(self) -> None:
        """20 цифр — ещё id; отсекаем строго длиннее."""
        run_id = int("9" * 20)
        gh = self.cost_gh(
            [dict(RUN_TODAY, id=run_id)],
            artifacts={run_id: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual([row["run_id"] for row in cost["rows"]], [run_id])

    def test_long_run_id_never_reaches_error_text(self) -> None:
        """F3: ~4.3 КБ цифр id не попадают в errors (id отсечён заранее)."""
        gh = self.cost_gh([dict(RUN_TODAY, id="9" * 4300)], artifacts_error=True)
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["errors"], [])

    def test_non_finite_totals_are_normalized(self) -> None:
        """F4: nan/inf в totals → счётчики 0, без ValueError/OverflowError."""
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        report = {
            "rows": [{
                "file": "usage-1.json", "route": "test",
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": 0.25, "cost_missing": False,
            }],
            "totals": {
                "api_calls": float("nan"), "input_tokens": float("inf"),
                "output_tokens": float("-inf"),
                "estimated_cost_usd": 0.25,
                "cost_unknown_count": float("inf"),
            },
        }
        with mock.patch.object(daily, "usage_aggregate", return_value=report):
            cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["api_calls"], 0)
        self.assertEqual(cost["input_tokens"], 0)
        self.assertEqual(cost["output_tokens"], 0)
        self.assertEqual(cost["cost_unknown_count"], 0)
        self.assertEqual(cost["estimated_cost_usd"], 0.25)

    def test_huge_totals_are_capped_and_json_safe(self) -> None:
        """F5: 10**5000 в totals: кап, рендер и allow_nan=False без исключений."""
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        huge = 10 ** 5000
        report = {
            "rows": [{
                "file": "usage-1.json", "route": "test",
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": 0.25, "cost_missing": False,
            }],
            "totals": {
                "api_calls": huge, "input_tokens": huge,
                "output_tokens": -huge, "estimated_cost_usd": 0.25,
                "cost_unknown_count": huge,
            },
        }
        with mock.patch.object(daily, "usage_aggregate", return_value=report):
            cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        # Кап и отсечка минуса: огромный int не доходит до int→str.
        self.assertEqual(cost["api_calls"], daily.COUNT_MAX)
        self.assertEqual(cost["input_tokens"], daily.COUNT_MAX)
        self.assertEqual(cost["output_tokens"], 0)
        self.assertEqual(cost["cost_unknown_count"], daily.COUNT_MAX)
        text = render_digest({"cost": cost}, date_iso="2026-12-08")
        self.assertIn("## Стоимость", text)
        # Рендер и сериализация не бросают ValueError на лимите цифр.
        json.dumps(cost, allow_nan=False)

    def test_real_usage_json_huge_int_is_fail_soft(self) -> None:
        """F5: реальный usage-json с гигантским числом не роняет collect_cost.

        400-значный int: json.loads ок, но float(huge) в _int_field бросает
        OverflowError; 5001-значный литерал падает уже в json.loads
        (int→str лимит, ValueError). Оба ловятся как ошибка прогона.
        """
        cases = {
            "float-overflow": {"api_calls": int("9" * 400)},
            "json-int-limit": '{"api_calls": ' + "9" * 5001 + "}",
        }
        for label, payload in cases.items():
            with self.subTest(case=label):
                gh = self.cost_gh(
                    [RUN_TODAY],
                    artifacts={501: [{"id": 11, "name": "harness-output"}]},
                    zips={11: make_usage_zip({"usage-1.json": payload})},
                )
                cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
                self.assertEqual(cost["status"], "error")
                self.assertEqual(cost["rows"], [])
                self.assertTrue(cost["errors"])
                text = render_digest({"cost": cost}, date_iso="2026-12-08")
                self.assertIn("н/д", text)
                json.dumps(cost, allow_nan=False)

    def test_negative_cost_is_unknown(self) -> None:
        """F6: отрицательная цена — не known: н/д, а не $-1.0000."""
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({
                "usage-1.json": {"api_calls": 1, "estimated_cost_usd": -1},
            })},
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertIsNone(cost["estimated_cost_usd"])
        self.assertIsNone(cost["rows"][0]["estimated_cost_usd"])
        self.assertEqual(cost["cost_unknown_count"], 1)
        text = render_digest({"cost": cost}, date_iso="2026-12-08")
        self.assertNotIn("$-1", text)
        json.dumps(cost, allow_nan=False)

    def test_negative_unknown_count_is_zero(self) -> None:
        """F6: cost_unknown_count=-1 не доходит до рендера как «ещё прогоны»."""
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        report = {
            "rows": [{
                "file": "usage-1.json", "route": "test",
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": 0.25, "cost_missing": False,
            }],
            "totals": {
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": 0.25, "cost_unknown_count": -1,
            },
        }
        with mock.patch.object(daily, "usage_aggregate", return_value=report):
            cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["cost_unknown_count"], 0)
        text = render_digest({"cost": cost}, date_iso="2026-12-08")
        self.assertNotIn("нижняя граница", text)
        json.dumps(cost, allow_nan=False)

    def test_broken_zip_member_is_run_error_not_crash(self) -> None:
        """NIT: битый deflate/зашифрованный член zip → ошибка прогона, не падение."""
        cases = {
            "corrupt-deflate": make_corrupt_deflate_zip(),
            "encrypted-flag": make_encrypted_flag_zip(),
        }
        for label, payload in cases.items():
            with self.subTest(case=label):
                gh = self.cost_gh(
                    [RUN_TODAY],
                    artifacts={501: [{"id": 11, "name": "harness-output"}]},
                    zips={11: payload},
                )
                cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
                self.assertEqual(cost["status"], "error")
                self.assertEqual(cost["rows"], [])
                self.assertTrue(cost["errors"])
                text = render_digest({"cost": cost}, date_iso="2026-12-08")
                self.assertIn("н/д", text)
                json.dumps(cost, allow_nan=False)

    def test_non_positive_run_id_is_skipped(self) -> None:
        """NIT: 0/отрицательный id не id прогона: skip без скачивания."""
        for bad in (0, -5):
            with self.subTest(run_id=bad):
                gh = self.cost_gh(
                    [dict(RUN_TODAY, id=bad)],
                    artifacts={bad: [{"id": 11, "name": "harness-output"}]},
                    zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
                )
                cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
                self.assertEqual(cost["rows"], [])
                self.assertEqual(gh.downloaded, [])

    def test_zero_string_run_id_is_not_an_id(self) -> None:
        """NIT: "0"/"00" — тот же не-id, что int 0, а не прогон 0."""
        for bad in ("0", "00"):
            with self.subTest(run_id=bad):
                gh = self.cost_gh(
                    [dict(RUN_TODAY, id=bad)],
                    artifacts={0: [{"id": 11, "name": "harness-output"}]},
                    zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
                )
                cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
                self.assertEqual(cost["rows"], [])
                self.assertEqual(gh.downloaded, [])

    def test_digit_string_run_id_is_accepted(self) -> None:
        gh = self.cost_gh(
            [dict(RUN_TODAY, id="501")],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual([row["run_id"] for row in cost["rows"]], [501])

    def test_run_without_usage_artifact_is_skipped(self) -> None:
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 13, "name": "site-package", "expired": False}]},
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["status"], "no-data")
        self.assertEqual(cost["rows"], [])
        self.assertEqual(gh.downloaded, [])

    def test_expired_artifact_ignored_but_usage_named_taken(self) -> None:
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [
                {"id": 14, "name": "harness-output", "expired": True},
                {"id": 15, "name": "usage-report", "expired": False},
            ]},
            zips={15: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["status"], "ok")
        self.assertEqual(gh.downloaded, [15])

    def test_artifact_api_error_is_fail_soft(self) -> None:
        gh = self.cost_gh([RUN_TODAY], artifacts_error=True)
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["status"], "error")
        self.assertEqual(cost["rows"], [])
        self.assertTrue(cost["errors"])

    def test_no_runs_in_window_is_no_data(self) -> None:
        gh = self.cost_gh([RUN_LAST_WEEK])
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["status"], "no-data")
        self.assertEqual(cost["runs_in_window"], 0)

    def test_empty_repo_is_off(self) -> None:
        cost = daily.collect_cost(CostGitHub(), "", now=FROZEN_NOW)
        self.assertEqual(cost["status"], "off")


class RenderCostTest(unittest.TestCase):
    """Секция «Стоимость» честна к unknown/пустым данным."""

    def test_renders_table_and_total(self) -> None:
        text = render_digest({
            "cost": {
                "status": "ok", "repo": "o/work", "window_hours": 36,
                "since": "2026-12-07T06:00:00Z", "runs_in_window": 2,
                "runs_scanned": 2, "api_calls": 4, "input_tokens": 1010,
                "output_tokens": 205, "estimated_cost_usd": 0.25,
                "cost_unknown_count": 1,
                "rows": [{
                    "run_id": 501, "name": "test-user",
                    "created_at": "2026-12-08T05:00:00Z", "api_calls": 3,
                    "input_tokens": 1000, "output_tokens": 200,
                    "estimated_cost_usd": 0.25, "cost_unknown_count": 0,
                }],
            },
        }, date_iso="2026-12-08")
        self.assertIn("## Стоимость", text)
        self.assertIn("| 501 | test-user | 2026-12-08T05:00 | 3 | 1000 | 200 | 0.2500 |", text)
        self.assertIn("Всего: $0.2500", text)
        self.assertIn("нижняя граница", text)

    def test_all_unknown_renders_nd(self) -> None:
        text = render_digest({
            "cost": {"status": "ok", "rows": [{
                "run_id": 502, "name": "agent", "created_at": "2026-12-08T05:00:00Z",
                "api_calls": 1, "input_tokens": 10, "output_tokens": 5,
                "estimated_cost_usd": None, "cost_unknown_count": 1,
            }], "estimated_cost_usd": None, "cost_unknown_count": 1},
        }, date_iso="2026-12-08")
        self.assertIn("н/д", text)
        self.assertIn("Всего: н/д", text)

    def test_non_finite_unknown_count_renders(self) -> None:
        """F4: подменённый cost_unknown_count=inf не роняет рендер."""
        text = render_digest({
            "cost": {"status": "ok", "rows": [{
                "run_id": 501, "name": "test-user", "created_at": "2026-12-08T05:00:00Z",
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": 0.25, "cost_unknown_count": 0,
            }], "estimated_cost_usd": 0.25,
                "cost_unknown_count": float("inf")},
        }, date_iso="2026-12-08")
        self.assertIn("Всего: $0.2500", text)

    def test_off_and_error_render_nd(self) -> None:
        off = render_digest({"cost": {"status": "off"}}, date_iso="2026-12-08")
        self.assertIn("н/д (источник стоимости не задан)", off)
        err = render_digest({
            "cost": {"status": "error", "errors": ["GitHub API 403 for artifacts"]},
        }, date_iso="2026-12-08")
        self.assertIn("н/д (GitHub API 403", err)

    def test_render_survives_huge_ints(self) -> None:
        """F5: любые int в cost-словаре не роняют _cost_section/_cell."""
        huge = 10 ** 5000
        text = render_digest({
            "cost": {
                "status": "ok", "repo": huge, "window_hours": huge,
                "since": huge, "runs_in_window": huge, "runs_scanned": huge,
                "rows": [{
                    "run_id": huge, "name": huge, "created_at": huge,
                    "api_calls": huge, "input_tokens": huge,
                    "output_tokens": huge, "estimated_cost_usd": huge,
                }],
                "estimated_cost_usd": huge,
                "cost_unknown_count": -1,
            },
        }, date_iso="2026-12-08")
        self.assertIn("## Стоимость", text)
        self.assertIn("Всего: н/д", text)

    def test_negative_zero_cost_is_canonicalized(self) -> None:
        """NIT: -0.0 проходит >= 0, но рендерится «-0.0000»; канонизируем в 0.0."""
        self.assertEqual(repr(daily._finite_cost(-0.0)), "0.0")
        text = render_digest({
            "cost": {
                "status": "ok",
                "rows": [{
                    "run_id": 501, "name": "test-user",
                    "created_at": "2026-12-08T05:00:00Z", "api_calls": 1,
                    "input_tokens": 10, "output_tokens": 5,
                    "estimated_cost_usd": -0.0, "cost_unknown_count": 0,
                }],
                "estimated_cost_usd": -0.0, "cost_unknown_count": 0,
            },
        }, date_iso="2026-12-08")
        self.assertIn("$0.0000", text)
        self.assertNotIn("-0.0000", text)

    def test_huge_finite_cost_renders_exponent_not_300_digits(self) -> None:
        """NIT #4: 1e300 рендерится экспонентой, а не 300+ цифрами."""
        text = render_digest({
            "cost": {
                "status": "ok",
                "rows": [{
                    "run_id": 501, "name": "test-user",
                    "created_at": "2026-12-08T05:00:00Z", "api_calls": 1,
                    "input_tokens": 10, "output_tokens": 5,
                    "estimated_cost_usd": 1e300, "cost_unknown_count": 0,
                }],
                "estimated_cost_usd": 1e300, "cost_unknown_count": 0,
            },
        }, date_iso="2026-12-08")
        self.assertIn("1.0000e+300", text)
        self.assertNotIn("0" * 100, text)

    def test_cell_container_with_huge_int_is_fail_soft(self) -> None:
        """NIT: str([10**5000]) упирается в int→str лимит; _cell не падает."""
        self.assertEqual(daily._cell([10 ** 5000]), "…")
        self.assertEqual(daily._cell([1, 2]), "[1, 2]")


class NormalizeRunIdTest(unittest.TestCase):
    """F6: run_id для harness-event ограничен той же длиной, что id прогонов."""

    def test_overlong_run_id_is_dropped(self) -> None:
        for value in ("9" * 21, "9" * 5000, 10 ** 5000, -(10 ** 5000)):
            with self.subTest(kind=type(value).__name__):
                self.assertEqual(daily._normalize_run_id(value), "")

    def test_cap_length_is_accepted_and_normalized(self) -> None:
        self.assertEqual(daily._normalize_run_id("9" * 20), "9" * 20)
        self.assertEqual(daily._normalize_run_id("000123"), "123")
        self.assertEqual(daily._normalize_run_id(123), "123")

    def test_overlong_run_id_omitted_from_payload(self) -> None:
        payload = daily.integration_payload(
            "daily_digest", "t", run_id="9" * 5000
        )
        self.assertNotIn("run_id", payload)
        self.assertTrue(payload["id"])


class CollectCanaryTest(unittest.TestCase):
    """A3+: канарейка недели — новые задачи против закрытий."""

    @staticmethod
    def harness_issue(number, labels, *, created, title=None) -> dict:
        return make_issue(number, title or f"Задача {number}", labels, state="open") | {
            "created_at": created,
        }

    def test_additions_dedup_labels_and_filter_by_created(self) -> None:
        gh = MockGitHub([
            self.harness_issue(10, ["harness:backlog"], created="2026-12-07T10:00:00Z"),
            # Обе метки — в дополнениях ровно один раз.
            self.harness_issue(11, ["harness:task", "harness:continue"],
                               created="2026-12-06T10:00:00Z"),
            # Создана давно: обновлялась в окне, но не «новая».
            self.harness_issue(12, ["harness:backlog"], created="2026-11-01T10:00:00Z"),
            # Без harness-метки: не задача харнеса.
            self.harness_issue(13, ["question"], created="2026-12-07T10:00:00Z"),
            self.harness_issue(14, ["harness:done"], created="2026-12-05T10:00:00Z",
                               title="Приехавшая и закрытая"),
        ])
        canary = daily.collect_backlog_canary(gh, "o/core", now=FROZEN_NOW)
        self.assertEqual(canary["status"], "ok")
        self.assertEqual(canary["additions"], 3)
        numbers = {item["number"] for item in canary["additions_items"]}
        self.assertEqual(numbers, {10, 11, 14})
        self.assertEqual(canary["closed"], 0)
        self.assertTrue(canary["growing"])

    def test_closures_from_done_and_failed(self) -> None:
        done = self.harness_issue(
            21, ["harness:done"], created="2026-12-07T08:00:00Z",
        )
        done["state"] = "closed"
        done["closed_at"] = "2026-12-07T12:00:00Z"
        failed = self.harness_issue(
            22, ["harness:failed"], created="2026-12-06T08:00:00Z",
        )
        failed["state"] = "closed"
        failed["closed_at"] = "2026-12-07T12:00:00Z"
        gh = MockGitHub([done, failed], comments_by_issue={21: [], 22: []})
        canary = daily.collect_backlog_canary(gh, "o/core", now=FROZEN_NOW)
        self.assertEqual(canary["closed"], 2)
        self.assertEqual(canary["closed_done"], 1)
        self.assertEqual(canary["closed_failed"], 1)
        self.assertFalse(canary["growing"])

    def test_empty_week_is_explicit_zero(self) -> None:
        canary = daily.collect_backlog_canary(MockGitHub([]), "o/core", now=FROZEN_NOW)
        self.assertEqual(canary["additions"], 0)
        self.assertEqual(canary["closed"], 0)
        self.assertFalse(canary["growing"])

    def test_api_error_is_not_ok(self) -> None:
        gh = MockGitHub([])
        gh.list_issues = mock.MagicMock(
            side_effect=daily.GitHubError("GitHub API 500")
        )
        canary = daily.collect_backlog_canary(gh, "o/core", now=FROZEN_NOW)
        self.assertEqual(canary["status"], "error")
        self.assertTrue(canary["error"])

    def test_render_canary_sections(self) -> None:
        growing = render_digest({
            "canary": {
                "status": "ok", "window_days": 7, "since": "2026-12-01",
                "additions": 9, "closed": 4, "closed_done": 3,
                "closed_failed": 1, "backlog_now": 7, "growing": True,
                "additions_items": [{"number": 10, "title": "Новая задача"}],
            },
        }, date_iso="2026-12-08")
        self.assertIn("## Канареечный вопрос недели", growing)
        self.assertIn("новых задач 9, закрыто 4", growing)
        self.assertIn("в backlog сейчас 7", growing)
        self.assertIn("⚠️ Новые backlog-задачи появляются быстрее, чем закрываются (9 > 4)", growing)
        self.assertIn("- новая #10 Новая задача", growing)

        calm = render_digest({
            "canary": {
                "status": "ok", "window_days": 7, "since": "2026-12-01",
                "additions": 2, "closed": 5, "closed_done": 5,
                "closed_failed": 0, "backlog_now": 1, "growing": False,
                "additions_items": [],
            },
        }, date_iso="2026-12-08")
        self.assertIn("✅ Закрытия не отстают от новых задач (5 ≥ 2)", calm)

        empty = render_digest({
            "canary": {
                "status": "ok", "window_days": 7, "since": "2026-12-01",
                "additions": 0, "closed": 0, "closed_done": 0,
                "closed_failed": 0, "backlog_now": 0, "growing": False,
                "additions_items": [],
            },
        }, date_iso="2026-12-08")
        self.assertIn("— за неделю не было ни новых задач, ни закрытий.", empty)

        broken = render_digest({
            "canary": {"status": "error", "error": "harness:backlog: GitHub API 500"},
        }, date_iso="2026-12-08")
        self.assertIn("нет данных (harness:backlog: GitHub API 500)", broken)


class DigestCostCanaryIntegrationTest(unittest.TestCase):
    """A3+ в collect_digest: стоимость и канарейка едут в дайджест."""

    def test_without_cost_repo_cost_is_off_and_canary_collected(self) -> None:
        issues = [
            make_issue(1, "Новая задача", ["harness:backlog"]),
        ]
        issues[0]["created_at"] = "2026-12-07T10:00:00Z"
        gh = MockGitHub(issues)
        with mock.patch.object(daily, "datetime", _FrozenDatetime):
            digest = collect_digest(gh, "o/core", "o/sandbox")
        self.assertEqual(digest["cost"]["status"], "off")
        self.assertEqual(digest["canary"]["additions"], 1)
        self.assertEqual(digest["canary"]["backlog_now"], 1)
        text = render_digest(digest, date_iso="2026-12-08")
        self.assertIn("## Стоимость", text)
        self.assertIn("н/д (источник стоимости не задан)", text)
        self.assertIn("## Канареечный вопрос недели", text)
        self.assertIn("⚠️ Новые backlog-задачи появляются быстрее", text)

    def test_cost_repo_flows_into_digest(self) -> None:
        gh = MockGitHub([])
        cost_gh = CostGitHub(
            [RUN_TODAY],
            artifacts_by_run={501: [{"id": 11, "name": "harness-output"}]},
            zips_by_artifact={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        with mock.patch.object(daily, "datetime", _FrozenDatetime):
            digest = collect_digest(
                gh, "o/core", "o/sandbox", cost_repo="o/work", cost_client=cost_gh
            )
        self.assertEqual(digest["cost"]["status"], "ok")
        self.assertEqual(digest["cost"]["estimated_cost_usd"], 0.25)
        text = render_digest(digest, date_iso="2026-12-08")
        self.assertIn("Всего: $0.2500", text)

    def test_dated_entries_contract(self) -> None:
        """A3: каждая запись дневника — отдельный комментарий с датой.

        Дайджест публикуется одним комментарием с датой в заголовке;
        вердикты тест-юзера — отдельными комментариями с полем «Дата».
        Секции A3+ (стоимость, канарейка) живут внутри комментария дайджеста
        и не ломают ни заголовок, ни маркеры (chronicle/diary_archive).
        """
        gh = MockGitHub(list(FIXTURE_ISSUES), list(FIXTURE_RUNS), comments=[DIARY_COMMENT])
        digest = collect_digest(gh, "o/core", "o/sandbox", diary_issue=15)
        text = render_digest(digest, date_iso="2026-12-04")
        self.assertTrue(text.startswith("# Дневной дайджест 2026-12-04\n"))
        # Маркеры, на которые опираются diary_archive и chronicle, не тронуты.
        self.assertNotIn("<!-- test-user:verdict -->", text)
        self.assertEqual(len(gh.posted), 0)


class DailyWorkflowWiringTest(unittest.TestCase):
    """daily.yml: A/B-гигиена подключена, promotion берёт чистого кандидата."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.doc = yaml.safe_load((ROOT / ".github" / "workflows" / "daily.yml").read_text(encoding="utf-8"))
        cls.steps = cls.doc["jobs"]["daily"]["steps"]

    def _step(self, prefix: str) -> dict:
        return next(s for s in self.steps if (s.get("name") or "").startswith(prefix))

    def _step_by_id(self, step_id: str) -> dict:
        return next(s for s in self.steps if s.get("id") == step_id)

    def test_ab_hygiene_step_present_and_uses_core_token(self) -> None:
        step = self._step("A/B label hygiene")
        self.assertEqual(step["env"]["GH_TOKEN"], "${{ steps.core-token.outputs.token }}")
        self.assertIn("ab_label_plan", step["run"])

    def test_promotion_step_uses_clean_candidate(self) -> None:
        step = self._step("Promote one backlog issue")
        self.assertIn("pick_backlog_candidate", step["run"])
        self.assertNotIn('backlog = [i for i in backlog if "pull_request" not in i]', step["run"])

    def test_work_repo_resolve_step_env_and_outputs(self) -> None:
        resolve = self._step_by_id("work")
        self.assertEqual(
            resolve["env"]["WORK_REPO"],
            "${{ vars.HARNESS_WORK_REPO || format('{0}/fah-work', github.repository_owner) }}",
        )
        self.assertEqual(resolve["env"]["REPO_OWNER"], "${{ github.repository_owner }}")
        run = resolve["run"]
        # Fail-closed: ровно owner/name и owner совпадает с owner репозитория.
        self.assertIn('case "$WORK_REPO" in', run)
        self.assertIn("*/*/*", run)  # a/b/c отвергается
        self.assertIn('owner="${WORK_REPO%%/*}"', run)
        self.assertIn("${WORK_REPO##*/}", run)
        self.assertIn('[ "$owner" != "$REPO_OWNER" ]', run)
        self.assertIn("exit 1", run)
        self.assertIn('echo "repo=$WORK_REPO"', run)

    def test_work_token_uses_resolved_name_after_resolve(self) -> None:
        ids = [s.get("id") for s in self.steps]
        self.assertLess(ids.index("work"), ids.index("work-token"))
        token = self._step_by_id("work-token")
        self.assertEqual(
            token["with"]["repositories"], "${{ steps.work.outputs.name }}"
        )

    def test_dispatch_test_user_uses_resolved_work_repo(self) -> None:
        step = self._step("Dispatch test-user per live project")
        self.assertEqual(step["env"]["WORK_REPO"], "${{ steps.work.outputs.repo }}")
        self.assertIn('os.environ["WORK_REPO"]', step["run"])
        self.assertNotIn("harness-work", step["run"])
        self.assertNotIn("fah-work", step["run"])
        self.assertNotIn("free-autonomy-harness/fah-work", step["run"])

    def test_digest_step_reads_cost_from_work_repo(self) -> None:
        """A3+: стоимость — usage-артефакты work-репо отдельным токеном."""
        digest_step = next(
            s for s in self.steps if s.get("id") == "digest"
        )
        self.assertEqual(digest_step["env"]["WORK_REPO"], "${{ steps.work.outputs.repo }}")
        self.assertEqual(
            digest_step["env"]["WORK_GH_TOKEN"],
            "${{ steps.work-token.outputs.token }}",
        )
        run = digest_step["run"]
        self.assertIn("cost_repo=work_repo", run)
        self.assertIn("cost_client=cost_gh", run)
        self.assertIn("GitHub(work_token) if work_token else gh", run)
        # Порядок: work/work-token резолвятся до digest-шага.
        ids = [s.get("id") for s in self.steps]
        self.assertLess(ids.index("work"), ids.index("digest"))
        self.assertLess(ids.index("work-token"), ids.index("digest"))

    def test_daily_workflow_has_no_stale_repo_names(self) -> None:
        text = (ROOT / ".github" / "workflows" / "daily.yml").read_text(encoding="utf-8")
        for stale in ("harness-work", "harness-core", "harness-console"):
            self.assertNotIn(stale, text)


if __name__ == "__main__":
    unittest.main()
