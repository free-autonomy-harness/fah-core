"""Минимальный safe exit: терминальный harness:give-up.

Контракт:
- give-up никогда не dispatch'ится, даже если на issue остались task/failed;
- автоматический retry не обходит give-up: очередь восстанавливается только
  после ручного снятия лейбла оператором;
- give_up_issue фиксирует причину, снимает queue-лейблы и пишет
  done.state="give-up".
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from publish import run as publish_run
from scripts import dispatch, resume
from scripts.common import GIVE_UP_DETAIL, GIVE_UP_LABEL


def make_issue(number: int, labels: list[str]) -> dict:
    return {
        "number": number,
        "title": f"[sandbox] задача {number}",
        "created_at": "2026-12-13T09:00:00Z",
        "updated_at": "2026-12-13T09:00:00Z",
        "author_association": "OWNER",
        "user": {"login": "alice"},
        "labels": [{"name": name} for name in labels],
        "state": "open",
    }


class GiveUpDispatchTest(unittest.TestCase):
    def _api(self, issue: dict) -> mock.Mock:
        api = mock.Mock()
        variables: dict[tuple[str, str], str] = {}

        def get_variable(repo: str, name: str) -> str | None:
            if name == "HARNESS_PAUSED":
                return "false"
            if name == dispatch.COMMENT_WATERMARK_VAR:
                return "1000"
            return variables.get((repo, name))

        def set_variable(repo: str, name: str, value: str) -> None:
            variables[(repo, name)] = value

        api.get_variable.side_effect = get_variable
        api.set_variable.side_effect = set_variable
        api.repo_issue_comments.return_value = []
        api.issue_comments.return_value = []
        api.list_issues.side_effect = lambda repo, labels, **kwargs: (
            [issue] if labels == "harness:task" else []
        )
        api.default_branch.return_value = "main"
        api.branch_sha.return_value = "a" * 40
        return api

    def _run_dispatch(self, api: mock.Mock) -> tuple[int, mock.Mock]:
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True),
            mock.patch.object(dispatch, "GitHub", return_value=api),
            mock.patch.object(
                dispatch,
                "load_target",
                return_value={"repo": "o/harness-sandbox", "branch": "main"},
            ),
            mock.patch.object(dispatch, "upsert_progress") as progress,
            mock.patch.object(dispatch, "upsert_state", return_value="created"),
        ):
            code = dispatch.main()
        return code, progress

    def test_give_up_issue_is_not_dispatched(self) -> None:
        issue = make_issue(
            9,
            ["harness:task", "harness:failed", GIVE_UP_LABEL, "target:sandbox"],
        )
        api = self._api(issue)

        code, progress = self._run_dispatch(api)

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        api.add_labels.assert_not_called()
        api.remove_label.assert_not_called()
        queued = [
            call.kwargs["queued"]
            for call in progress.call_args_list
            if "queued" in call.kwargs
        ]
        self.assertEqual(queued, [{"state": "done", "detail": GIVE_UP_DETAIL}])

    def test_manual_retry_cannot_bypass_give_up(self) -> None:
        api = mock.Mock()
        labels = ["harness:task", "harness:failed", GIVE_UP_LABEL]

        with mock.patch.object(dispatch, "upsert_progress") as progress:
            result = dispatch.acknowledge_manual_retry(api, "o/r", 9, labels)

        self.assertEqual(result, labels)
        api.remove_label.assert_not_called()
        api.add_labels.assert_not_called()
        progress.assert_not_called()

    def test_comment_retry_is_ignored_while_give_up_exists(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = {
            "number": 9,
            "labels": [{"name": GIVE_UP_LABEL}],
        }
        event = {
            "issue": {"number": 9},
            "comment": {
                "body": "/harness retry",
                "author_association": "OWNER",
                "user": {"login": "alice", "type": "User"},
            },
        }

        with mock.patch.object(dispatch, "upsert_progress") as progress:
            self.assertTrue(dispatch.apply_comment_command(api, "o/r", event))

        api.add_labels.assert_not_called()
        api.remove_label.assert_not_called()
        self.assertEqual(
            progress.call_args.kwargs["queued"],
            {"state": "done", "detail": GIVE_UP_DETAIL},
        )

    def test_retry_works_after_operator_removes_give_up(self) -> None:
        issue = make_issue(
            10,
            ["harness:task", "harness:failed", "target:sandbox"],
        )
        api = self._api(issue)

        code, _ = self._run_dispatch(api)

        self.assertEqual(code, 0)
        api.remove_label.assert_any_call("o/r", 10, "harness:failed")
        api.dispatch_workflow.assert_called_once()
        self.assertEqual(api.dispatch_workflow.call_args.args[3]["issue"], 10)

    def test_resume_does_not_requeue_give_up(self) -> None:
        issue = make_issue(
            11,
            ["harness:failed", GIVE_UP_LABEL, "target:sandbox"],
        )
        api = mock.Mock()
        api.list_issues.side_effect = lambda repo, labels, **kwargs: (
            [issue]
            if labels in {"harness:failed", GIVE_UP_LABEL}
            else []
        )
        api.issue_comments.return_value = []
        api.default_branch.return_value = "main"

        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True),
            mock.patch.object(resume, "GitHub", return_value=api),
        ):
            code = resume.main()

        self.assertEqual(code, 0)
        api.add_labels.assert_not_called()
        api.remove_label.assert_not_called()
        api.dispatch_workflow.assert_not_called()


class GiveUpIssueTest(unittest.TestCase):
    def test_give_up_issue_records_reason_and_terminal_state(self) -> None:
        core = mock.Mock()

        with mock.patch.object(publish_run, "upsert_progress") as progress:
            code = publish_run.give_up_issue(
                core,
                "o/core",
                9,
                "внешний шаг невозможен без решения оператора",
            )

        self.assertEqual(code, 1)
        core.add_labels.assert_called_once_with("o/core", 9, [GIVE_UP_LABEL])
        for label in ("harness:active", "harness:task", "harness:continue"):
            core.remove_label.assert_any_call("o/core", 9, label)
        body = core.comment.call_args.args[2]
        self.assertIn("внешний шаг невозможен без решения оператора", body)
        self.assertIn(GIVE_UP_LABEL, body)
        done = progress.call_args.kwargs["done"]
        self.assertEqual(done["state"], "give-up")
        self.assertEqual(
            progress.call_args.kwargs["queued"],
            {"state": "done", "detail": GIVE_UP_DETAIL},
        )

    def test_record_stagnation_uses_give_up(self) -> None:
        core = mock.Mock()

        with mock.patch.object(
            publish_run, "give_up_issue", return_value=1
        ) as give_up:
            code = publish_run.record_stagnation(
                core,
                "o/core",
                9,
                6,
                2,
                "live-проверка на проде",
                None,
            )

        self.assertEqual(code, 1)
        give_up.assert_called_once()
        args = give_up.call_args.args
        self.assertEqual(args[:3], (core, "o/core", 9))
        self.assertIn("Код не менялся 2 итерации подряд", args[3])
        self.assertIn("live-проверка на проде", give_up.call_args.args[3])


if __name__ == "__main__":
    unittest.main()
