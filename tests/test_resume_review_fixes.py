"""Ревью-фиксы resume.py: лимит итераций, concurrency, сброс этапов."""
from __future__ import annotations

import contextlib
import io
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import yaml

from scripts import resume
from scripts.common import state_comment

BOT = "free-autonomy-harness-bot[bot]"
ROOT = Path(__file__).resolve().parents[1]


def bot_comment(body: str, comment_id: int = 1) -> dict:
    return {"id": comment_id, "user": {"login": BOT}, "body": body}


class ResumeReviewFixesTest(unittest.TestCase):
    def api(
        self,
        issues_by_label: dict[str, list[dict]] | None = None,
        comments: dict[int, list[dict]] | None = None,
    ) -> mock.Mock:
        api = mock.Mock()
        api.default_branch.return_value = "main"
        issues_by_label = issues_by_label or {}
        comments = comments or {}
        api.list_issues.side_effect = lambda repo, labels, **kwargs: list(
            issues_by_label.get(labels, [])
        )
        api.issue_comments.side_effect = lambda repo, number: list(
            comments.get(number, [])
        )
        # #298: live-read лейблов (give-up guard) перед мутациями resume.
        api.get_issue.side_effect = lambda repo, number: {
            "number": number,
            "labels": [],
        }
        return api

    def run_resume(self, api: mock.Mock):
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True),
            mock.patch.object(resume, "GitHub", return_value=api),
            mock.patch.object(resume, "upsert_progress") as upsert,
            redirect_stdout(io.StringIO()),
        ):
            code = resume.main()
        return code, upsert

    def test_iteration_limit_blocks_and_clears_queue(self) -> None:
        issue = {
            "number": 44,
            "labels": [{"name": "harness:failed"}, {"name": "harness:dry-run"}],
        }
        api = self.api(
            {"harness:failed": [issue]},
            {44: [bot_comment(state_comment({"iteration": 31}))]},
        )

        code, upsert = self.run_resume(api)

        self.assertEqual(code, 0)
        api.add_labels.assert_called_once_with("o/r", 44, ["harness:blocked"])
        removed = {call.args[2] for call in api.remove_label.call_args_list}
        self.assertEqual(
            removed,
            {"harness:task", "harness:continue", "harness:dry-run", "harness:failed"},
        )
        self.assertNotIn("harness:blocked", removed)
        api.dispatch_workflow.assert_not_called()
        upsert.assert_called_once()
        self.assertEqual(
            upsert.call_args.kwargs["done"]["state"], "failed"
        )

    def test_iteration_limit_comment_is_posted_once(self) -> None:
        limit_note = bot_comment(
            f"{resume.LIMIT_MARKER} (30) уже исчерпан, задача оставлена "
            "в `harness:blocked`. Переформулируйте задачу."
        )
        issue = {"number": 44, "labels": [{"name": "harness:blocked"}]}
        api = self.api(
            {"harness:blocked": [issue]},
            {
                44: [
                    limit_note,
                    bot_comment(state_comment({"iteration": 31}), comment_id=2),
                ]
            },
        )

        self.run_resume(api)

        api.comment.assert_not_called()

    def test_publish_in_flight_is_not_requeued(self) -> None:
        """R2: resume не гоняет очередь параллельно с publish по одному issue."""
        issue = {
            "number": 45,
            "labels": [{"name": "harness:failed"}, {"name": "harness:publish"}],
        }
        api = self.api({"harness:failed": [issue]}, {45: []})

        self.run_resume(api)

        api.add_labels.assert_not_called()
        api.remove_label.assert_not_called()
        api.issue_comments.assert_not_called()

    def test_requeue_resets_stale_stages(self) -> None:
        """R3: этапы старого прогона не читаются как состояние нового."""
        issue = {"number": 46, "labels": [{"name": "harness:failed"}]}
        api = self.api({"harness:failed": [issue]}, {46: []})

        _, upsert = self.run_resume(api)

        updates = upsert.call_args.kwargs
        self.assertEqual(updates["agent"], {"state": "pending"})
        self.assertEqual(updates["verify"], {"state": "pending"})
        self.assertEqual(updates["merge"], {"state": "pending"})
        self.assertEqual(updates["queued"]["state"], "running")
        self.assertEqual(updates["done"], {"state": "pending"})

    def test_resume_workflow_serializes_runs(self) -> None:
        doc = yaml.safe_load(
            (ROOT / ".github" / "workflows" / "resume.yml").read_text(encoding="utf-8")
        )
        self.assertEqual(doc["concurrency"]["group"], "core-resume")
        self.assertFalse(doc["concurrency"]["cancel-in-progress"])


class ResumeStderrRedactTest(unittest.TestCase):
    """P2 #8: три stderr-пути resume не печатают сырые секреты из {exc}."""

    PAT = "ghp_" + "Z" * 24
    ENV_SECRET = "env-secret-value-123456"

    def run_resume(self, api: mock.Mock, **patches):
        err = io.StringIO()
        env = {"GITHUB_REPOSITORY": "o/r", "DEMO_API_KEY": self.ENV_SECRET}
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            stack.enter_context(mock.patch.object(resume, "GitHub", return_value=api))
            stack.enter_context(mock.patch.object(resume, "upsert_progress"))
            for name, value in patches.items():
                stack.enter_context(mock.patch.object(resume, name, **value))
            stack.enter_context(redirect_stdout(io.StringIO()))
            stack.enter_context(redirect_stderr(err))
            code = resume.main()
        return code, err.getvalue()

    def issue(self, labels: list[str]) -> dict:
        return {"number": 51, "labels": [{"name": name} for name in labels]}

    def test_live_read_error_is_redacted(self) -> None:
        api = mock.Mock()
        api.default_branch.return_value = "main"
        issue = self.issue(["harness:failed"])
        api.list_issues.side_effect = lambda repo, labels, **kw: (
            [issue] if labels == "harness:failed" else []
        )
        api.get_issue.side_effect = RuntimeError(
            f"boom {self.PAT} token={self.ENV_SECRET}"
        )

        code, stderr = self.run_resume(api)

        self.assertEqual(code, 0)
        self.assertIn("cannot verify give-up state", stderr)
        self.assertIn("***", stderr)
        self.assertNotIn(self.PAT, stderr)
        self.assertNotIn(self.ENV_SECRET, stderr)

    def test_reset_failures_error_is_redacted(self) -> None:
        api = mock.Mock()
        api.default_branch.return_value = "main"
        issue = self.issue(["harness:failed"])
        api.list_issues.side_effect = lambda repo, labels, **kw: (
            [issue] if labels == "harness:failed" else []
        )
        api.get_issue.return_value = {"number": 51, "labels": []}
        api.issue_comments.return_value = []

        code, stderr = self.run_resume(
            api,
            reset_failures={
                "side_effect": resume.HarnessError(
                    f"reset failed {self.PAT} key={self.ENV_SECRET}"
                )
            },
        )

        self.assertEqual(code, 0)
        self.assertIn("cannot reset failures of #51", stderr)
        self.assertIn("***", stderr)
        self.assertNotIn(self.PAT, stderr)
        self.assertNotIn(self.ENV_SECRET, stderr)

    def test_dispatch_error_is_redacted(self) -> None:
        api = mock.Mock()
        api.default_branch.return_value = "main"
        issue = self.issue(["harness:failed"])
        api.list_issues.side_effect = lambda repo, labels, **kw: (
            [issue] if labels == "harness:failed" else []
        )
        api.get_issue.return_value = {"number": 51, "labels": []}
        api.issue_comments.return_value = []
        api.dispatch_workflow.side_effect = resume.HarnessError(
            f"dispatch rejected {self.PAT} token={self.ENV_SECRET}"
        )

        code, stderr = self.run_resume(api)

        self.assertEqual(code, 0)
        self.assertIn("cannot request dispatch", stderr)
        self.assertIn("***", stderr)
        self.assertNotIn(self.PAT, stderr)
        self.assertNotIn(self.ENV_SECRET, stderr)


if __name__ == "__main__":
    unittest.main()
