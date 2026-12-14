"""resume_publish: поиск открытого PR по ветке задачи.

Инцидент #66: многошаговая задача живёт на ветке `harness/issue-<n>-continue`,
а resume искал только `harness/issue-<n>-<run_id>` — бот отвечал «Не найден
открытый PR», хотя PR#7 был открыт. Фикстуры ниже воспроизводят оба случая.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import dispatch  # noqa: E402
from scripts.common import STATE_MARKER  # noqa: E402

BOT = "free-autonomy-harness-bot[bot]"


def state_comment(run_id: str, iteration: int = 2) -> dict:
    body = (
        "## Harness state\n\n"
        + STATE_MARKER
        + "\n```json\n"
        + json.dumps({"iteration": iteration, "run_id": run_id, "finished": False})
        + "\n```\n"
    )
    return {"id": 1, "user": {"login": BOT}, "body": body}


def make_issue() -> dict:
    return {
        "number": 66,
        "title": "[console] P6.4",
        "author_association": "OWNER",
        "user": {"login": "alice"},
        "labels": [{"name": "harness:publish"}, {"name": "target:sandbox"}],
    }


def make_pr(number: int, branch: str, created: str) -> dict:
    return {
        "number": number,
        "head": {"ref": branch},
        "base": {"ref": "main"},
        "created_at": created,
    }


def run_resume(pulls, comments, issue=None):
    api = mock.Mock()
    api.list_issues.return_value = [issue or make_issue()]
    api.list_pulls.return_value = pulls
    api.issue_comments.return_value = comments
    api.default_branch.return_value = "main"
    with (
        mock.patch.object(
            dispatch, "load_target", return_value={"repo": "o/target", "branch": "main"}
        ),
        mock.patch.object(dispatch, "upsert_progress"),
    ):
        resumed = dispatch.resume_publish(api, "o/core", "o/work")
    return api, resumed


class ResumePublishBranchTest(unittest.TestCase):
    def dispatched_run_id(self, api):
        api.dispatch_workflow.assert_called_once()
        return api.dispatch_workflow.call_args.args[3]["run_id"]

    def test_continue_branch_found_and_run_id_from_state(self) -> None:
        pulls = [make_pr(7, "harness/issue-66-continue", "2026-12-10T10:00:00Z")]
        api, resumed = run_resume(pulls, [state_comment("777")])
        self.assertEqual(resumed, 1)
        self.assertEqual(self.dispatched_run_id(api), "777")
        api.remove_label.assert_called_once_with("o/core", 66, "harness:publish")

    def test_continue_branch_preferred_over_run_id_branch(self) -> None:
        # Даже если PR по run_id свежее — многошаговый PR имеет приоритет.
        pulls = [
            make_pr(5, "harness/issue-66-111", "2026-12-12T10:00:00Z"),
            make_pr(7, "harness/issue-66-continue", "2026-12-01T10:00:00Z"),
        ]
        api, resumed = run_resume(pulls, [state_comment("777")])
        self.assertEqual(resumed, 1)
        self.assertEqual(self.dispatched_run_id(api), "777")

    def test_freshest_run_id_pr_wins(self) -> None:
        pulls = [
            make_pr(5, "harness/issue-66-111", "2026-12-01T10:00:00Z"),
            make_pr(9, "harness/issue-66-222", "2026-12-11T10:00:00Z"),
        ]
        api, resumed = run_resume(pulls, [])
        self.assertEqual(resumed, 1)
        self.assertEqual(self.dispatched_run_id(api), "222")

    def test_bare_branch_as_fallback(self) -> None:
        pulls = [make_pr(3, "harness/issue-66", "2026-12-01T10:00:00Z")]
        api, resumed = run_resume(pulls, [state_comment("777")])
        self.assertEqual(resumed, 1)
        self.assertEqual(self.dispatched_run_id(api), "777")

    def test_run_id_branch_still_works(self) -> None:
        """Обычный resume по run_id не ломается (регрессия)."""
        pulls = [make_pr(5, "harness/issue-66-424242", "2026-12-01T10:00:00Z")]
        api, resumed = run_resume(pulls, [])  # state-комментарий не нужен
        self.assertEqual(resumed, 1)
        self.assertEqual(self.dispatched_run_id(api), "424242")

    def test_continue_without_state_comment_reports_and_stops(self) -> None:
        pulls = [make_pr(7, "harness/issue-66-continue", "2026-12-10T10:00:00Z")]
        api, resumed = run_resume(pulls, [])
        self.assertEqual(resumed, 0)
        api.dispatch_workflow.assert_not_called()
        api.remove_label.assert_called_once_with("o/core", 66, "harness:publish")
        body = api.comment.call_args.args[2]
        self.assertIn("run_id", body)

    def test_no_open_pr_reports_and_stops(self) -> None:
        api, resumed = run_resume([], [state_comment("777")])
        self.assertEqual(resumed, 0)
        api.dispatch_workflow.assert_not_called()
        body = api.comment.call_args.args[2]
        self.assertIn("Не найден открытый PR", body)
        api.remove_label.assert_called_once_with("o/core", 66, "harness:publish")

    def test_freshest_continue_pr_wins(self) -> None:
        pulls = [
            make_pr(4, "harness/issue-66-continue", "2026-12-01T10:00:00Z"),
            make_pr(8, "harness/issue-66-continue", "2026-12-11T10:00:00Z"),
        ]
        api, resumed = run_resume(pulls, [state_comment("777")])
        self.assertEqual(resumed, 1)
        comment = api.comment.call_args.args[2]
        self.assertIn("#8", comment)

    def test_publish_resume_forces_merge_by_default(self) -> None:
        pulls = [make_pr(7, "harness/issue-66-continue", "2026-12-10T10:00:00Z")]
        api, _ = run_resume(pulls, [state_comment("777")])
        self.assertEqual(api.dispatch_workflow.call_args.args[3]["force_merge"], "true")

    def test_publish_resume_does_not_override_dry_run_label(self) -> None:
        issue = make_issue()
        issue["labels"].append({"name": "harness:dry-run"})
        pulls = [make_pr(7, "harness/issue-66-continue", "2026-12-10T10:00:00Z")]
        api, _ = run_resume(pulls, [state_comment("777")], issue=issue)
        self.assertNotIn("force_merge", api.dispatch_workflow.call_args.args[3])
        self.assertIn("dry-run", api.comment.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
