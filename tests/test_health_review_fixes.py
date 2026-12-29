"""Ревью-фиксы health.py: heartbeat, naive-время, news API, группы обзора."""
from __future__ import annotations

import io
import os
import re
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from unittest import mock

from scripts import health
from scripts.common import (
    PROGRESS_MARKER,
    extract_marked_json,
    render_progress,
    state_comment,
)

BOT = "free-autonomy-harness-bot[bot]"
NOW = datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc)


def bot_comment(body: str, comment_id: int = 1) -> dict:
    return {"id": comment_id, "body": body, "user": {"login": BOT}}


class HeartbeatTest(unittest.TestCase):
    """H1/H2/H7: health не продлевает heartbeat, не падает на naive-времени."""

    def test_heartbeat_does_not_bump_heartbeat_at(self) -> None:
        api = mock.Mock()
        old = "2026-01-01T00:00:00+00:00"
        body = render_progress(
            {"agent": {"state": "running", "detail": "old"}, "heartbeat_at": old}
        )
        api.issue_comments.return_value = [bot_comment(body)]

        health.heartbeat(
            api, "o/r", [{"number": 9, "updated_at": "2026-11-30T15:00:00Z"}]
        )

        updated = api.update_comment.call_args.args[2]
        self.assertIn("агент выполняется", updated)
        self.assertEqual(extract_marked_json(updated, PROGRESS_MARKER)["heartbeat_at"], old)

    def test_naive_timestamp_is_treated_as_utc(self) -> None:
        self.assertEqual(
            health._parse_timestamp("2026-11-30T15:00:00"),
            datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            health._parse_timestamp("2026-11-30T15:00:00Z"),
            datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc),
        )

    def test_garbage_timestamp_returns_none(self) -> None:
        for raw in ("", None, "не время", 123):
            with self.subTest(raw=raw):
                self.assertIsNone(health._parse_timestamp(raw))

    def test_heartbeat_survives_naive_updated_at(self) -> None:
        api = mock.Mock()
        api.issue_comments.return_value = [
            bot_comment(render_progress({"agent": {"state": "running"}}))
        ]

        # Раньше naive - aware давал TypeError мимо except ValueError.
        health.heartbeat(
            api, "o/r", [{"number": 9, "updated_at": "2026-11-30T15:00:00"}]
        )

        updated = api.update_comment.call_args.args[2]
        self.assertIn("агент выполняется", updated)

    def test_heartbeat_deletes_only_bot_ledger_comments(self) -> None:
        """P2: маркер ledger в человеческом комментарии не даёт его удалить."""
        api = mock.Mock()
        human = {
            "id": 101,
            "body": "<!-- harness-run-ledger v1 -->\nмой текст",
            "user": {"login": "alice"},
        }
        bot = bot_comment("<!-- harness-run-ledger v1 -->\nстарый архив", comment_id=102)
        progress = bot_comment(render_progress({"agent": {"state": "done"}}), comment_id=103)
        api.issue_comments.return_value = [human, bot, progress]

        health.heartbeat(
            api, "o/r", [{"number": 9, "updated_at": "2026-11-30T15:00:00Z"}]
        )

        deleted = [call.args[1] for call in api.delete_comment.call_args_list]
        self.assertEqual(deleted, [102])
        self.assertNotIn(101, deleted)

    def test_heartbeat_does_not_resurrect_finished_agent(self) -> None:
        """H7: между чтением и записью work/agent завершил этап."""
        api = mock.Mock()
        running = render_progress({"agent": {"state": "running"}})
        done = render_progress({"agent": {"state": "done", "detail": "finished"}})
        api.issue_comments.side_effect = [
            [bot_comment(running)],
            [bot_comment(done)],
        ]

        health.heartbeat(
            api, "o/r", [{"number": 9, "updated_at": "2026-11-30T15:00:00Z"}]
        )

        api.update_comment.assert_not_called()


class PagedActions:
    """Actions API по страницам: page=N в пути отдаёт pages[N-1]."""

    def __init__(self, pages: list[list[dict]]):
        self.pages = pages
        self.gets: list[str] = []
        self.dispatches: list[tuple[str, str, str, dict]] = []

    def get(self, path: str, **kwargs):
        self.gets.append(path)
        match = re.search(r"[?&]page=(\d+)", path)
        page = int(match.group(1)) if match else 1
        runs = self.pages[page - 1] if page <= len(self.pages) else []
        return {"workflow_runs": list(runs)}

    def dispatch_workflow(self, repo, workflow, ref, inputs):
        self.dispatches.append((repo, workflow, ref, dict(inputs)))


class NewsWatchdogReviewTest(unittest.TestCase):
    """H3/H4: workflow+branch endpoint, пагинация, активность status != completed."""

    def run_watchdog(self, api: PagedActions):
        with mock.patch.dict(
            health.os.environ,
            {
                "NEWS_WATCHDOG": "1",
                "NEWS_REPO": "owner/fain",
                "NEWS_BRANCH": "main",
                "NEWS_STALE_MINUTES": "",
            },
            clear=False,
        ):
            return health.news_watchdog(api, now=NOW)

    @staticmethod
    def news_run(**overrides) -> dict:
        run = {
            "name": "Update news",
            "status": "completed",
            "conclusion": "success",
            "updated_at": "2026-12-11T13:00:00Z",
        }
        run.update(overrides)
        return run

    def test_runs_are_queried_by_workflow_and_branch(self) -> None:
        api = PagedActions([[self.news_run()]])

        self.run_watchdog(api)

        self.assertIn("/actions/workflows/news-update.yml/runs", api.gets[0])
        self.assertIn("branch=main", api.gets[0])

    def test_history_is_paginated_beyond_first_page(self) -> None:
        old_failures = [
            self.news_run(conclusion="failure", updated_at="2026-12-01T00:00:00Z")
            for _ in range(100)
        ]
        api = PagedActions([old_failures, [self.news_run()]])

        result = self.run_watchdog(api)

        self.assertIsNone(result)
        self.assertEqual(len(api.gets), 2)
        self.assertEqual(api.dispatches, [])

    def test_status_waiting_counts_as_active(self) -> None:
        """H4: не только queued/in_progress блокирует kick."""
        api = PagedActions(
            [[self.news_run(status="waiting", conclusion=None)]]
        )

        result = self.run_watchdog(api)

        self.assertIn("active news-update run", result or "")
        self.assertEqual(api.dispatches, [])

    def test_naive_run_timestamp_does_not_crash(self) -> None:
        api = PagedActions(
            [[self.news_run(updated_at="2026-12-11T12:00:00")]]
        )

        result = self.run_watchdog(api)

        self.assertIn("kicked", result or "")
        self.assertEqual(len(api.dispatches), 1)


class HealthMainReviewTest(unittest.TestCase):
    """H5/H6/H8: truthy-переменные, группы обзора, агрегат failures."""

    def main_api(
        self,
        *,
        issues: dict[str, list[dict]] | None = None,
        variables: dict[str, str] | None = None,
        comments: list[dict] | None = None,
    ) -> mock.Mock:
        api = mock.Mock()
        variables = variables or {}
        issues = issues or {}
        api.get_variable.side_effect = lambda repo, name: variables.get(name)
        api.list_issues.side_effect = lambda repo, labels=None, **kwargs: list(
            issues.get(labels, [])
        )
        api.issue_comments.return_value = list(comments or [])
        return api

    def run_main(self, api: mock.Mock) -> str:
        output = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True),
            mock.patch.object(health, "GitHub", return_value=api),
            mock.patch.object(health, "news_watchdog", return_value=None),
            redirect_stdout(output),
        ):
            self.assertEqual(health.main(), 0)
        return output.getvalue()

    def test_paused_and_dry_run_use_truthy(self) -> None:
        api = self.main_api(
            variables={"HARNESS_PAUSED": " TRUE ", "HARNESS_DRY_RUN": " On "}
        )

        output = self.run_main(api)

        self.assertIn("- paused: **True**", output)
        self.assertIn("- dry-run: True", output)

    def test_publish_approval_and_task_are_reported(self) -> None:
        api = self.main_api(
            issues={
                "harness:publish": [{"number": 30, "labels": []}],
                "harness:needs-approval": [{"number": 31, "labels": []}],
                "harness:needs-labels": [{"number": 32, "labels": []}],
                "harness:task": [{"number": 33, "labels": []}],
            }
        )

        output = self.run_main(api)

        self.assertIn("- publish: 1 #30", output)
        self.assertIn("- needs-approval: 1 #31", output)
        self.assertIn("- needs-labels: 1 #32", output)
        # task входит в state/plan-обзор, а не только в счётчик группы.
        self.assertIn("issue #33: state-комментарий отсутствует", output)

    def test_active_group_includes_closed_issues(self) -> None:
        api = self.main_api()

        self.run_main(api)

        api.list_issues.assert_any_call("o/r", labels="harness:active", state="all")

    def test_aggregate_failures_not_shadowed_by_issue_state(self) -> None:
        api = self.main_api(
            issues={"harness:active": [{"number": 9, "labels": []}]},
            variables={"HARNESS_FAILURES": "5"},
            comments=[
                bot_comment(
                    state_comment(
                        {"iteration": 2, "finished": False, "failures": 2}
                    )
                )
            ],
        )

        output = self.run_main(api)

        self.assertIn("- failures (агрегат с последнего resume): 5", output)
        self.assertIn("failures=2", output)

    def test_progress_check_reuses_downloaded_comments(self) -> None:
        api = mock.Mock()
        comments = [bot_comment(render_progress({"agent": {"state": "running"}}))]

        with (
            mock.patch.object(health.progress_check, "scan_issue", return_value=[]),
            mock.patch.object(
                health.progress_check, "sync_comment", return_value="clean"
            ) as sync,
        ):
            health.progress_check_line(
                api, "o/r", {"number": 7, "labels": []}, comments, BOT
            )

        sync.assert_called_once_with(
            api, "o/r", 7, [], bot=BOT, comments=comments
        )


if __name__ == "__main__":
    unittest.main()
