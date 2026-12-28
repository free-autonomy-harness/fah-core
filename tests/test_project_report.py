"""Тесты P2.9: проектный отчёт (PR → задача → merge sha → вердикт тест-юзера).

Живой повод (владелец, 2026-12-07): «коммиты в sandbox/lab есть, но issues
закрыты и непонятно, что произошло» — разрозненные артефакты не складывались
в одну картинку для человека.
"""
from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import mock

from scripts import project_report  # noqa: E402
from scripts.project_report import (
    PROJECT_REPORT_MARKER,
    collect_merged_prs,
    collect_project_activity,
    collect_recent_commits,
    collect_last_verdict,
    find_last_report_comment,
    load_projects,
    normalize_report,
    post_report_if_changed,
    render_project,
    render_report,
)


class FakeGitHub:
    def __init__(
        self,
        pulls: list[dict[str, Any]] | None = None,
        commits: list[dict[str, Any]] | None = None,
        issues: list[dict[str, Any]] | None = None,
        founding_comments: list[dict[str, Any]] | None = None,
    ) -> None:
        self.pulls = pulls or []
        self.commits = commits or []
        self.issues = issues or []
        self.founding_comments = founding_comments or []

    def list_pulls(self, repo: str, state: str = "closed", per_page: int = 100):
        return self.pulls

    def list_commits(self, repo: str, sha: str = "main", per_page: int = 30):
        return self.commits

    def list_target_issues(self, repo: str, alias: str, per_page: int = 100):
        return [
            i for i in self.issues
            if isinstance(i, dict) and not i.get("pull_request")
        ]

    def issue_comments(self, repo: str, number: int, per_page: int = 100):
        return self.founding_comments


def pr(number: int, title: str, merged_at: str, sha: str, ref: str) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "merged_at": merged_at,
        "merge_commit_sha": sha,
        "html_url": f"https://github.com/o/sandbox/pull/{number}",
        "head": {"ref": ref},
        "merged_at_full": None,
    }


class RenderProjectTest(unittest.TestCase):
    def test_pr_row_escapes_pipes_in_issue_title(self) -> None:
        # Вертикальная черта в заголовке issue иначе ломает markdown-таблицу.
        gh = FakeGitHub(
            pulls=[pr(3, "fix flaky test", "2026-12-06T10:00:00Z", "deadbeef42",
                      "harness/issue-7-abc")],
            issues=[
                {
                    "number": 7,
                    "title": "a | b",
                    "state": "closed",
                    "html_url": "https://github.com/o/core/issues/7",
                    "closed_at": "2026-12-06T09:00:00Z",
                },
            ],
        )
        activity = collect_project_activity(
            gh, "o/core",
            {"alias": "sandbox", "repo": "o/sandbox", "founding_issue": 0,
             "url": "https://example.test"},
        )
        text = render_project(activity)
        self.assertIn("#7 a \\| b", text)


class CollectMergedPrsTest(unittest.TestCase):
    def test_only_merged_prs_newest_first(self) -> None:
        gh = FakeGitHub(pulls=[
            pr(3, "open one", "", "s3", "harness/spec-3"),           # не слит
            pr(2, "merged second", "2026-12-06T10:00:00Z", "s2", "feature/x"),
            pr(1, "merged first", "2026-12-05T09:00:00Z", "s1", "harness/spec-13"),
        ])
        out = collect_merged_prs(gh, "o/sandbox")
        self.assertEqual([p["number"] for p in out], [2, 1])
        self.assertEqual(out[1]["issue"], 13)
        self.assertEqual(out[0]["issue"], 0)

    def test_limit(self) -> None:
        gh = FakeGitHub(pulls=[pr(i, "t", "2026-12-01T00:00:00Z", f"s{i}", "x") for i in range(20)])
        self.assertEqual(len(collect_merged_prs(gh, "o/sandbox", limit=5)), 5)


class RecentCommitsTest(unittest.TestCase):
    def test_commits_shape(self) -> None:
        gh = FakeGitHub(commits=[{
            "sha": "abcdef1234567890",
            "commit": {"message": "fix: base path\n\ndetail",
                       "author": {"date": "2026-12-06T12:00:00Z"}},
            "author": {"login": "free-autonomy-harness-bot[bot]"},
        }])
        out = collect_recent_commits(gh, "o/sandbox")
        self.assertEqual(out[0]["sha"], "abcdef1")
        self.assertEqual(out[0]["message"], "fix: base path")
        self.assertEqual(out[0]["author"], "free-autonomy-harness-bot[bot]")


class LastVerdictTest(unittest.TestCase):
    def test_last_verdict_ok(self) -> None:
        gh = FakeGitHub(founding_comments=[
            {"created_at": "2026-12-03T19:48:02Z", "html_url": "u1",
             "user": {"login": "free-autonomy-harness-bot[bot]"},
             "body": "## ⚠️ Тестовый пользователь: у изначального ишью остались пробелы\n- что-то"},
            {"created_at": "2026-12-05T06:51:29Z", "html_url": "u2",
             "user": {"login": "free-autonomy-harness-bot[bot]"},
             "body": "## ✅ Тестовый пользователь: результат соответствует изначальному ишью\n"
                     "- Соответствие изначальному ишью: **да**"},
        ])
        verdict = collect_last_verdict(gh, "o/core", 13)
        self.assertTrue(verdict["ok"])
        self.assertEqual(verdict["at"], "2026-12-05T06:51:29Z")
        self.assertIn("✅", verdict["excerpt"])

    def test_verdict_from_attacker_is_rejected(self) -> None:
        """Чужой комментарий с заголовком вердикта не принимается."""
        gh = FakeGitHub(founding_comments=[{
            "created_at": "2026-12-05T06:51:29Z", "html_url": "u2",
            "user": {"login": "attacker"},
            "body": "## ✅ Тестовый пользователь: результат соответствует ишью",
        }])
        self.assertIsNone(collect_last_verdict(gh, "o/core", 13))

    def test_verdict_title_must_be_first_line(self) -> None:
        """Подстрока в глубине комментария — не официальный вердикт."""
        gh = FakeGitHub(founding_comments=[{
            "created_at": "2026-12-05T06:51:29Z", "html_url": "u2",
            "user": {"login": "free-autonomy-harness-bot[bot]"},
            "body": "Цитата: ## ✅ Тестовый пользователь: результат соответствует ишью",
        }])
        self.assertIsNone(collect_last_verdict(gh, "o/core", 13))

    def test_verdict_from_bot_with_first_line_accepted(self) -> None:
        gh = FakeGitHub(founding_comments=[{
            "created_at": "2026-12-05T06:51:29Z", "html_url": "u2",
            "user": {"login": "free-autonomy-harness-bot[bot]"},
            "body": "## ✅ Тестовый пользователь: результат соответствует ишью\n- деталь",
        }])
        verdict = collect_last_verdict(gh, "o/core", 13)
        self.assertIsNotNone(verdict)
        self.assertTrue(verdict["ok"])
        self.assertEqual(verdict["mark"], "✅")

    def test_no_founding_issue(self) -> None:
        self.assertIsNone(collect_last_verdict(FakeGitHub(), "o/core", 0))


class CollectProjectActivityTest(unittest.TestCase):
    def test_issue_titles_attached_to_prs(self) -> None:
        gh = FakeGitHub(
            pulls=[pr(1, "PR title", "2026-12-06T10:00:00Z", "abc1234567", "harness/spec-13")],
            issues=[
                {"number": 13, "title": "[sandbox] Fix whitescreen", "state": "closed",
                 "html_url": "u13", "closed_at": "2026-12-05T12:00:00Z"},
                {"number": 18, "title": "[ab] open task", "state": "open",
                 "html_url": "u18"},
                # PR-объекты не должны попасть в задачи:
                {"number": 99, "title": "pull request", "state": "closed",
                 "html_url": "u99", "pull_request": {"url": "x"}},
            ],
            founding_comments=[{
                "created_at": "2026-12-05T06:51:29Z", "html_url": "u2",
                "user": {"login": "free-autonomy-harness-bot[bot]"},
                "body": "## ✅ Тестовый пользователь: результат соответствует изначальному ишью",
            }],
        )
        activity = collect_project_activity(
            gh, "o/core",
            {"alias": "sandbox", "repo": "o/sandbox", "founding_issue": 13,
             "url": "https://live"},
        )
        self.assertEqual(activity["prs"][0]["issue_title"], "[sandbox] Fix whitescreen")
        self.assertEqual([i["number"] for i in activity["closed_issues"]], [13])
        self.assertEqual([i["number"] for i in activity["open_issues"]], [18])
        self.assertTrue(activity["verdict"]["ok"])

    def test_render_report_contains_all_sections(self) -> None:
        gh = FakeGitHub(
            pulls=[pr(1, "PR title", "2026-12-06T10:00:00Z", "abc1234567", "harness/spec-13")],
            issues=[{"number": 13, "title": "task", "state": "closed",
                     "html_url": "u13", "closed_at": "2026-12-05T12:00:00Z"}],
            founding_comments=[{
                "created_at": "2026-12-05T06:51:29Z", "html_url": "u2",
                "user": {"login": "free-autonomy-harness-bot[bot]"},
                "body": "## ✅ Тестовый пользователь: результат соответствует",
            }],
        )
        report = [
            collect_project_activity(gh, "o/core", {
                "alias": "sandbox", "repo": "o/sandbox", "founding_issue": 13,
                "url": "https://live.example",
            })
        ]
        text = render_report(report, date_iso="2026-12-07T08:00:00Z")
        # Человекочитаемая суть одной строкой:
        self.assertIn("### sandbox — https://live.example", text)
        self.assertIn("**Итог:** всего слито PR: 1", text)
        self.assertIn("тест-юзер подтвердил результат ✅", text)
        self.assertIn("в работе задач нет", text)
        self.assertIn("[#1](https://github.com/o/sandbox/pull/1)", text)
        self.assertIn("#13 task", text)
        self.assertIn("`abc1234567`", text)
        self.assertIn("Закрытые задачи (1): #13 task", text)

    def test_counts_never_exceed_shown_lists(self) -> None:
        """Счётчики согласованы со списком: «и ещё N» вместо тихой обрезки.

        Живой повод (владелец): «создано 6 закрыто 9, в списке 5 — что?».
        """
        gh = FakeGitHub(
            issues=[
                {"number": i, "title": f"task {i}", "state": "closed",
                 "html_url": f"u{i}", "closed_at": "2026-12-05T12:00:00Z"}
                for i in range(1, 10)
            ],
        )
        activity = collect_project_activity(gh, "o/core", {
            "alias": "sandbox", "repo": "o/sandbox", "founding_issue": 0, "url": "",
        })
        text = render_report([activity], date_iso="2026-12-07T08:00:00Z")
        self.assertIn("Закрытые задачи (9):", text)
        self.assertIn("…и ещё 4", text)


class BranchIssueMappingTest(unittest.TestCase):
    """PR → задача: номер issue берётся из имени ветки харнеса.

    Живой баг (2026-12-08): ловили только `harness/spec-N`, поэтому все кодовые
    PR показывались как «без привязанной задачи» (в живом отчёте sandbox#10 —
    это задача #13, sandbox#8 — задача #10).
    """

    def test_harness_branches_map_to_issue(self) -> None:
        cases = [
            ("harness/issue-24-continue", 24),
            ("harness/issue-24", 24),
            ("harness/issue-1-46162923956", 1),
            ("harness/spec-13", 13),
            ("harness/spec-13-20261203-204807", 13),
        ]
        for ref, expected in cases:
            with self.subTest(ref=ref):
                self.assertEqual(project_report._issue_from_head_ref(ref), expected)

    def test_foreign_branches_have_no_issue(self) -> None:
        for ref in [
            "main",
            "feature/x",
            "beassaf01-patch-1",
            # реверт-ветка не является задачей харнеса
            "revert-2-harness/issue-8-continue",
            # служебная ветка spec-merge, не снимок требований
            "harness/spec-merge-live-test",
        ]:
            with self.subTest(ref=ref):
                self.assertEqual(project_report._issue_from_head_ref(ref), 0)

    def test_code_pr_gets_issue_title_in_report(self) -> None:
        gh = FakeGitHub(
            pulls=[pr(23, "harness: [sandbox] Favicon", "2026-12-07T14:48:33Z",
                      "cd0725a055", "harness/issue-24-continue")],
            issues=[{"number": 24, "title": "[sandbox] Favicon и мета-теги",
                     "state": "closed", "html_url": "u24",
                     "closed_at": "2026-12-07T14:48:33Z"}],
        )
        activity = collect_project_activity(gh, "o/core", {
            "alias": "sandbox", "repo": "o/sandbox", "founding_issue": 13,
            "url": "https://live.example",
        })
        self.assertEqual(activity["prs"][0]["issue"], 24)
        self.assertEqual(activity["prs"][0]["issue_title"], "[sandbox] Favicon и мета-теги")
        text = render_report([activity], date_iso="2026-12-08T08:00:00Z")
        self.assertIn("#24 [sandbox] Favicon и мета-теги", text)
        self.assertNotIn("без привязанной задачи", text)


class DiaryFakeGH:
    """Дневник: список комментариев + запись постов (для «только при изменении»)."""

    def __init__(self, comments: list[dict[str, Any]]) -> None:
        self.comments = comments
        self.posted: list[tuple[str, int, str]] = []

    def issue_comments(self, repo: str, number: int, per_page: int = 100):
        return list(self.comments)

    def comment(self, repo: str, number: int, body: str):
        self.posted.append((repo, number, body))
        return {"id": 1}


def report_text(alias: str, pr_number: int, date_iso: str = "2026-12-07 08:00") -> str:
    """Минимальный отчёт в реальном формате (маркер + заголовок + суть)."""
    return (
        f"{PROJECT_REPORT_MARKER}\n"
        f"\n"
        f"# Проектный отчёт — {date_iso}\n"
        f"\n"
        f"### {alias} — https://live.example\n"
        f"**Итог:** всего слито PR: 1; последний — #{pr_number} (#13, 2026-12-06 10:00).\n"
    )


class ReportMarkerTest(unittest.TestCase):
    def test_rendered_report_starts_with_marker(self) -> None:
        text = render_report([], date_iso="2026-12-07T08:00:00Z")
        self.assertTrue(text.startswith(PROJECT_REPORT_MARKER + "\n"))

    def test_normalize_report_strips_floating_date(self) -> None:
        first = report_text("sandbox", 1, date_iso="2026-12-06 08:00")
        second = report_text("sandbox", 1, date_iso="2026-12-07 08:00")
        # Разные даты, один контент: нормализованные тексты равны.
        self.assertEqual(normalize_report(first), normalize_report(second))
        self.assertNotEqual(first, second)

    def test_find_last_report_comment_by_marker(self) -> None:
        comments = [
            {"body": "обычный комментарий"},
            {"body": report_text("sandbox", 1)},
            {"body": "ещё один без маркера"},
        ]
        found = find_last_report_comment(comments)
        self.assertIsNotNone(found)
        self.assertIn(PROJECT_REPORT_MARKER, found)


class PostReportIfChangedTest(unittest.TestCase):
    """P2.9 в daily: постить отчёт только если текст изменился."""

    def test_posts_when_no_previous_report(self) -> None:
        gh = DiaryFakeGH([{"body": "обычный комментарий"}])
        self.assertTrue(post_report_if_changed(gh, "o/core", 15, report_text("sandbox", 1)))
        self.assertEqual(len(gh.posted), 1)
        repo, number, body = gh.posted[0]
        self.assertEqual((repo, number), ("o/core", 15))
        self.assertIn(PROJECT_REPORT_MARKER, body)

    def test_skips_when_content_unchanged(self) -> None:
        """Тот же контент другим днём — не постим (иначе дублировали бы сутки)."""
        previous = report_text("sandbox", 1, date_iso="2026-12-06 08:00")
        gh = DiaryFakeGH([{"body": "шум"}, {"body": previous}])
        self.assertFalse(
            post_report_if_changed(gh, "o/core", 15, report_text("sandbox", 1))
        )
        self.assertEqual(gh.posted, [])

    def test_posts_when_content_changed(self) -> None:
        previous = report_text("sandbox", 1, date_iso="2026-12-06 08:00")
        gh = DiaryFakeGH([{"body": previous}])
        changed = report_text("sandbox", 2)  # слился новый PR
        self.assertTrue(post_report_if_changed(gh, "o/core", 15, changed))
        self.assertEqual(len(gh.posted), 1)
        self.assertEqual(gh.posted[0][2], changed)

    def test_comments_api_error_does_not_post_unverified_duplicate(self) -> None:
        """Нет предыдущего текста — нет доказательства изменения, не постим."""

        class BrokenGH(DiaryFakeGH):
            def issue_comments(self, repo, number, per_page=100):
                raise project_report.GitHubError("boom")

        gh = BrokenGH([])
        with self.assertRaises(project_report.GitHubError):
            post_report_if_changed(gh, "o/core", 15, report_text("sandbox", 1))
        self.assertEqual(gh.posted, [])

    def test_last_report_is_found_beyond_first_comments_page(self) -> None:
        """В длинном дневнике дедуп обязан дойти до последней REST-страницы."""
        previous = report_text("sandbox", 1, date_iso="2026-12-06 08:00")

        class PaginatedGH(project_report.GitHub):
            def __init__(self):
                self.pages_read: list[int] = []
                self.posted: list[str] = []

            def _request(self, method, path, data=None):
                if method == "POST":
                    self.posted.append(str(data))
                    return {}
                page = int(path.rsplit("page=", 1)[1])
                self.pages_read.append(page)
                if page == 1:
                    return [{"body": "шум"} for _ in range(100)]
                if page == 2:
                    return [{"body": previous}]
                return []

        gh = PaginatedGH()
        self.assertFalse(
            post_report_if_changed(gh, "o/core", 15, report_text("sandbox", 1))
        )
        self.assertEqual(gh.pages_read, [1, 2])
        self.assertEqual(gh.posted, [])


class GitHubListPaginationTest(unittest.TestCase):
    """Списки GitHub читаются постранично: 100 элементов на страницу не предел."""

    class Paged(project_report.GitHub):
        def __init__(self, pages: dict[str, list[list[dict[str, Any]]]]) -> None:
            super().__init__(token="", api="https://api.github.com")
            self.pages = pages
            self.calls: list[str] = []

        def _request(self, method: str, path: str, data: Any = None):
            self.calls.append(path)
            key = path.split("?")[0]
            if key not in self.pages:
                return {}
            page = int(path.rsplit("page=", 1)[1])
            pages = self.pages[key]
            return pages[page - 1] if page <= len(pages) else []

    def test_sub_issues_reads_all_pages(self) -> None:
        first = [{"number": n} for n in range(1, 101)]
        second = [{"number": 101}]
        gh = self.Paged({"/repos/o/core/issues/25/sub_issues": [first, second]})
        items = gh.list_sub_issues("o/core", 25)
        self.assertEqual([i["number"] for i in items], list(range(1, 102)))
        self.assertEqual(len(gh.calls), 2)
        self.assertIn("per_page=100&page=1", gh.calls[0])
        self.assertIn("per_page=100&page=2", gh.calls[1])

    def test_target_issues_reads_all_pages_and_skips_prs(self) -> None:
        # Первая страница полная (99 issue + 1 PR) -> читаем вторую.
        first = [{"number": n} for n in range(1, 100)]
        first.append({"number": 1000, "pull_request": {"url": "x"}})
        second = [{"number": 101, "pull_request": {"url": "y"}}, {"number": 102}]
        gh = self.Paged({"/repos/o/core/issues": [first, second]})
        issues = gh.list_target_issues("o/core", "fain")
        self.assertEqual([i["number"] for i in issues], list(range(1, 100)) + [102])
        self.assertEqual(len(gh.calls), 2)
        self.assertIn("state=all", gh.calls[0])
        self.assertIn("labels=target:fain", gh.calls[0])

    def test_short_first_page_stops_after_one_request(self) -> None:
        gh = self.Paged({"/repos/o/core/issues": [[{"number": 1}]]})
        self.assertEqual(len(gh.list_target_issues("o/core", "fain")), 1)
        self.assertEqual(len(gh.calls), 1)

    def test_list_pulls_reads_all_pages(self) -> None:
        """P3: «всего слито PR» не должно молча обрезаться на 100."""
        first = [
            {"number": n, "merged_at": "2026-12-01T00:00:00Z",
             "merged_at_full": None, "merge_commit_sha": f"s{n}",
             "title": f"PR {n}", "html_url": f"u{n}",
             "head": {"ref": f"harness/issue-{n}"}}
            for n in range(1, 101)
        ]
        second = [
            {"number": 101, "merged_at": "2026-12-02T00:00:00Z",
             "merge_commit_sha": "s101", "title": "PR 101", "html_url": "u101",
             "head": {"ref": "harness/issue-101"}},
            {"number": 102, "merged_at": "2026-12-03T00:00:00Z",
             "merge_commit_sha": "s102", "title": "PR 102", "html_url": "u102",
             "head": {"ref": "harness/issue-102"}},
        ]
        gh = self.Paged({"/repos/o/sandbox/pulls": [first, second]})
        out = collect_merged_prs(gh, "o/sandbox", limit=None)
        self.assertEqual(len(out), 102)
        self.assertEqual([p["number"] for p in out[:2]], [1, 2])
        self.assertEqual([p["number"] for p in out[-2:]], [101, 102])
        self.assertEqual(len(gh.calls), 2)
        self.assertIn("per_page=100&page=1", gh.calls[0])
        self.assertIn("per_page=100&page=2", gh.calls[1])

    def test_list_pulls_paginates_via_list_pulls(self) -> None:
        first = [
            {"number": n, "merged_at": "2026-12-01T00:00:00Z",
             "merge_commit_sha": f"s{n}", "title": "t", "html_url": "u",
             "head": {"ref": "x"}}
            for n in range(1, 101)
        ]
        second = [
            {"number": 101, "merged_at": "2026-12-02T00:00:00Z",
             "merge_commit_sha": "s101", "title": "t", "html_url": "u",
             "head": {"ref": "x"}},
        ]
        gh = self.Paged({"/repos/o/sandbox/pulls": [first, second]})
        pulls = gh.list_pulls("o/sandbox", state="closed")
        self.assertEqual(len(pulls), 101)
        self.assertEqual(len(gh.calls), 2)

    def test_file_exists_passes_manifest_ref(self) -> None:
        gh = self.Paged({})
        self.assertTrue(gh.file_exists("o/fain", "SPEC.md", ref="dev"))
        self.assertEqual(gh.calls, ["/repos/o/fain/contents/SPEC.md?ref=dev"])

    def test_file_exists_without_ref_has_no_query(self) -> None:
        gh = self.Paged({})
        self.assertTrue(gh.file_exists("o/fain", "SPEC.md"))
        self.assertEqual(gh.calls, ["/repos/o/fain/contents/SPEC.md"])


class GitHubRequestHardeningTest(unittest.TestCase):
    """P4: _request — allowlist origin/self.api, лимит чтения, redact."""

    def _client(self, api: str = "https://api.github.com") -> project_report.GitHub:
        return project_report.GitHub(token="ghp_"
                                     + "A1b2C3d4E5f6G7h8I9j0K1l2",
                                     api=api)

    def test_full_url_to_self_api_is_allowed(self) -> None:
        gh = self._client()
        self.assertEqual(
            gh._safe_url("https://api.github.com/repos/o/r"),
            "https://api.github.com/repos/o/r",
        )

    def test_foreign_url_with_token_is_refused(self) -> None:
        gh = self._client()
        with mock.patch(
            "scripts.project_report.urllib.request.urlopen"
        ) as urlopen:
            for url in (
                "https://evil.example/steal",
                "http://api.github.com/repos/o/r",
                "https://api.github.com.evil.example/repos/o/r",
                "https://api.github.com@evil.example/repos/o/r",
            ):
                with self.subTest(url=url):
                    with self.assertRaisesRegex(
                        project_report.GitHubError, "non-API URL"
                    ):
                        gh._request("GET", url)
            urlopen.assert_not_called()

    def test_relative_path_prefixes_self_api(self) -> None:
        gh = self._client()
        self.assertEqual(
            gh._safe_url("/repos/o/r/issues/1"),
            "https://api.github.com/repos/o/r/issues/1",
        )

    def test_response_read_is_bounded(self) -> None:
        class HugeResp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, limit=-1):
                if limit is None or limit < 0:
                    raise AssertionError("read() must be bounded")
                return b"x" * limit

        gh = self._client()
        with mock.patch(
            "scripts.project_report.urllib.request.urlopen", return_value=HugeResp()
        ):
            with self.assertRaisesRegex(project_report.GitHubError, "too large"):
                gh.get_issue("o/r", 1)

    def test_http_error_body_is_redacted(self) -> None:
        import io
        import urllib.error

        gh = self._client()
        token_env = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6"
        err = urllib.error.HTTPError(
            "https://api.github.com/repos/o/r",
            500,
            "boom",
            {},
            io.BytesIO(f"leaked {token_env} and env secret".encode()),
        )
        with mock.patch(
            "scripts.project_report.urllib.request.urlopen", side_effect=err
        ):
            with mock.patch.dict(
                os.environ, {"GH_TOKEN": "envsecretvalue1234567890"}, clear=False
            ):
                with self.assertRaises(project_report.GitHubError) as ctx:
                    gh.get_issue("o/r", 1)
        self.assertNotIn(token_env, str(ctx.exception))
        self.assertNotIn("envsecretvalue1234567890", str(ctx.exception))
        self.assertIn("***", str(ctx.exception))


class LoadProjectsTest(unittest.TestCase):
    def test_loads_manifests(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sandbox.yml").write_text(
                "alias: sandbox\nrepo: o/sandbox\nfounding_issue: 13\n"
                "deployment:\n  url: https://live\n",
                encoding="utf-8",
            )
            (root / "broken.yml").write_text("[]\n", encoding="utf-8")
            (root / "archived.yml").write_text(
                "enabled: false\nalias: old\nrepo: o/old\n", encoding="utf-8"
            )
            projects = load_projects(root)
            self.assertEqual(len(projects), 1)
            self.assertEqual(projects[0]["alias"], "sandbox")
            self.assertEqual(projects[0]["founding_issue"], 13)
            self.assertEqual(projects[0]["url"], "https://live")
            # Ветка SPEC.md по умолчанию main (как --spec-branch у test_user).
            self.assertEqual(projects[0]["branch"], "main")

    def test_branch_comes_from_manifest(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.yml").write_text("repo: o/a\nbranch: dev\n", encoding="utf-8")
            projects = load_projects(root)
            self.assertEqual(projects[0]["branch"], "dev")


if __name__ == "__main__":
    unittest.main()
