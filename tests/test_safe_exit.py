"""Минимальный safe exit: терминальный harness:give-up.

Контракт:
- give-up никогда не dispatch'ится, даже если на issue остались task/failed;
- автоматический retry не обходит give-up: очередь восстанавливается только
  после ручного снятия лейбла оператором;
- give_up_issue фиксирует причину, снимает queue-лейблы и пишет
  done.state="give-up".
"""
from __future__ import annotations

import json
import os
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from publish import run as publish_run
from scripts import dispatch, notify, resume
from scripts.common import (
    GIVE_UP_DETAIL,
    GIVE_UP_LABEL,
    STATE_MARKER,
    GitHub,
    HarnessError,
    render_progress,
)
from scripts.slot_lease import SlotLease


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
        api.get_issue.return_value = issue
        api.list_issues.side_effect = lambda repo, labels=None, **kwargs: (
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

    def test_resume_live_read_blocks_stale_failed_snapshot(self) -> None:
        stale = make_issue(12, ["harness:failed", "target:sandbox"])
        api = mock.Mock()
        api.list_issues.side_effect = lambda repo, labels, **kwargs: (
            [stale] if labels == "harness:failed" else []
        )
        api.get_issue.return_value = make_issue(12, [GIVE_UP_LABEL])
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


class ResumePublishTerminalTest(unittest.TestCase):
    def _api(self, live_issues: list[dict]) -> mock.Mock:
        api = mock.Mock()
        api.list_issues.return_value = [make_issue(9, ["harness:publish"])]
        api.get_issue.side_effect = lambda repo, number: live_issues.pop(0)
        api.list_pulls.return_value = [
            {
                "number": 7,
                "head": {"ref": "harness/issue-9-777"},
                "base": {"ref": "main"},
                "created_at": "2026-12-13T10:00:00Z",
            }
        ]
        api.issue_comments.return_value = []
        api.default_branch.return_value = "main"
        return api

    def test_give_up_with_publish_request_never_resumes(self) -> None:
        api = self._api(
            [make_issue(9, ["harness:publish", GIVE_UP_LABEL])]
        )

        with (
            mock.patch.object(
                dispatch, "load_target", return_value={"repo": "o/target", "branch": "main"}
            ),
            mock.patch.object(dispatch, "upsert_progress"),
        ):
            resumed = dispatch.resume_publish(api, "o/core", "o/work")

        self.assertEqual(resumed, 0)
        api.dispatch_workflow.assert_not_called()
        api.remove_label.assert_any_call("o/core", 9, "harness:publish")

    def test_give_up_appearing_during_resume_blocks_final_dispatch(self) -> None:
        api = self._api(
            [
                make_issue(9, ["harness:publish"]),
                make_issue(9, ["harness:publish", GIVE_UP_LABEL]),
            ]
        )

        with (
            mock.patch.object(
                dispatch, "load_target", return_value={"repo": "o/target", "branch": "main"}
            ),
            mock.patch.object(dispatch, "upsert_progress"),
        ):
            resumed = dispatch.resume_publish(api, "o/core", "o/work")

        self.assertEqual(resumed, 0)
        api.dispatch_workflow.assert_not_called()

    def test_live_read_error_fails_closed(self) -> None:
        api = mock.Mock()
        api.list_issues.return_value = [make_issue(9, ["harness:publish"])]
        api.get_issue.side_effect = HarnessError("network down")

        with mock.patch.object(dispatch, "upsert_progress"):
            resumed = dispatch.resume_publish(api, "o/core", "o/work")

        self.assertEqual(resumed, 0)
        api.dispatch_workflow.assert_not_called()


class DispatchGiveUpRaceTest(unittest.TestCase):
    def _api(self, issue: dict) -> mock.Mock:
        api = mock.Mock()
        variables: dict[tuple[str, str], str] = {}

        def get_variable(repo: str, name: str) -> str | None:
            if name == "HARNESS_PAUSED":
                return "false"
            if name == dispatch.COMMENT_WATERMARK_VAR:
                return "1000"
            return variables.get((repo, name))

        api.get_variable.side_effect = get_variable
        api.set_variable.side_effect = lambda repo, name, value: variables.__setitem__(
            (repo, name), value
        )
        api.repo_issue_comments.return_value = []
        api.issue_comments.return_value = []
        api.get_issue.return_value = issue
        api.list_issues.side_effect = lambda repo, labels=None, **kwargs: (
            [issue] if labels == "harness:task" else []
        )
        api.default_branch.return_value = "main"
        api.branch_sha.return_value = "a" * 40
        return api

    def _run_dispatch(self, api: mock.Mock) -> int:
        code, _progress = self._run_dispatch_with_progress(api)
        return code

    def _run_dispatch_with_progress(
        self, api: mock.Mock
    ) -> tuple[int, mock.Mock]:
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

    def test_give_up_after_lease_releases_slot_before_active(self) -> None:
        issue = make_issue(9, ["harness:task", "target:sandbox"])
        api = self._api(issue)
        api.get_issue.side_effect = [
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", GIVE_UP_LABEL, "target:sandbox"]),
        ]
        lease = SlotLease("dispatch:test", 9, "2026-12-13T10:00:00+00:00", 5400)

        with (
            mock.patch.object(dispatch, "acquire_slot_lease", return_value=lease) as acquire,
            mock.patch.object(dispatch, "lease_is_owned", return_value=True),
            mock.patch.object(dispatch, "release_slot_lease") as release,
        ):
            code = self._run_dispatch(api)

        self.assertEqual(code, 0)
        acquire.assert_called_once()
        release.assert_called_once()
        self.assertNotIn(
            mock.call("o/r", 9, ["harness:active"]),
            api.add_labels.call_args_list,
        )
        api.dispatch_workflow.assert_not_called()

    def test_give_up_after_active_rolls_back_before_workflow(self) -> None:
        issue = make_issue(9, ["harness:task", "target:sandbox"])
        api = self._api(issue)
        api.get_issue.side_effect = [
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", GIVE_UP_LABEL, "target:sandbox"]),
        ]
        lease = SlotLease("dispatch:test", 9, "2026-12-13T10:00:00+00:00", 5400)

        with (
            mock.patch.object(dispatch, "acquire_slot_lease", return_value=lease),
            mock.patch.object(dispatch, "lease_is_owned", return_value=True),
            mock.patch.object(dispatch, "release_slot_lease"),
        ):
            code = self._run_dispatch(api)

        self.assertEqual(code, 0)
        self.assertIn(
            mock.call("o/r", 9, ["harness:active"]),
            api.add_labels.call_args_list,
        )
        api.remove_label.assert_any_call("o/r", 9, "harness:active")
        api.dispatch_workflow.assert_not_called()

    def test_give_up_after_state_update_rolls_back_before_workflow(self) -> None:
        issue = make_issue(9, ["harness:task", "target:sandbox"])
        api = self._api(issue)
        api.get_issue.side_effect = [
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", GIVE_UP_LABEL, "target:sandbox"]),
        ]
        lease = SlotLease("dispatch:test", 9, "2026-12-13T10:00:00+00:00", 5400)

        with (
            mock.patch.object(dispatch, "acquire_slot_lease", return_value=lease),
            mock.patch.object(dispatch, "lease_is_owned", return_value=True),
            mock.patch.object(dispatch, "release_slot_lease"),
        ):
            code = self._run_dispatch(api)

        self.assertEqual(code, 0)
        api.remove_label.assert_any_call("o/r", 9, "harness:active")
        api.dispatch_workflow.assert_not_called()

    def test_live_read_failure_before_workflow_is_fail_closed_not_give_up(self) -> None:
        """failed live-read перед workflow: без лейбла done=give-up запрещён.

        Issue должна вернуться в очередь (harness:task восстановлен), а не
        потеряться после снятия task при постановке active.
        """
        issue = make_issue(9, ["harness:task", "target:sandbox"])
        api = self._api(issue)
        api.get_issue.side_effect = [
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", "target:sandbox"]),
            HarnessError("network down"),
        ]
        lease = SlotLease("dispatch:test", 9, "2026-12-13T10:00:00+00:00", 5400)

        with (
            mock.patch.object(dispatch, "acquire_slot_lease", return_value=lease),
            mock.patch.object(dispatch, "lease_is_owned", return_value=True),
            mock.patch.object(dispatch, "release_slot_lease") as release,
        ):
            code, progress = self._run_dispatch_with_progress(api)

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        api.remove_label.assert_any_call("o/r", 9, "harness:active")
        api.add_labels.assert_any_call("o/r", 9, ["harness:task"])
        release.assert_called_once()
        done_states = [
            call.kwargs["done"].get("state")
            for call in progress.call_args_list
            if isinstance(call.kwargs.get("done"), dict)
        ]
        self.assertNotIn("give-up", done_states)

    def test_live_read_failure_after_active_restores_queue_without_give_up(self) -> None:
        issue = make_issue(9, ["harness:task", "target:sandbox"])
        api = self._api(issue)
        api.get_issue.side_effect = [
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", "target:sandbox"]),
            HarnessError("network down"),
        ]
        lease = SlotLease("dispatch:test", 9, "2026-12-13T10:00:00+00:00", 5400)

        with (
            mock.patch.object(dispatch, "acquire_slot_lease", return_value=lease),
            mock.patch.object(dispatch, "lease_is_owned", return_value=True),
            mock.patch.object(dispatch, "release_slot_lease") as release,
        ):
            code, progress = self._run_dispatch_with_progress(api)

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        api.add_labels.assert_any_call("o/r", 9, ["harness:task"])
        release.assert_called_once()
        done_states = [
            call.kwargs["done"].get("state")
            for call in progress.call_args_list
            if isinstance(call.kwargs.get("done"), dict)
        ]
        self.assertNotIn("give-up", done_states)


class NotifyTerminalGuardTest(unittest.TestCase):
    ARGS = [
        "--repo", "o/core",
        "--target", "sandbox",
        "--issue", "9",
        "--run-id", "123",
        "--work-repo", "o/work",
    ]

    def test_notify_does_not_dispatch_publish_for_give_up(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = {
            "number": 9,
            "labels": [{"name": GIVE_UP_LABEL}],
        }

        with (
            mock.patch.object(notify, "GitHub", return_value=api),
            mock.patch.object(notify, "upsert_progress") as progress,
        ):
            code = notify.main(self.ARGS)

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        progress.assert_not_called()

    def test_notify_rechecks_give_up_immediately_before_publish_dispatch(self) -> None:
        api = mock.Mock()
        api.get_issue.side_effect = [
            {"number": 9, "labels": []},
            {"number": 9, "labels": []},
            {"number": 9, "labels": [{"name": GIVE_UP_LABEL}]},
        ]

        with (
            mock.patch.object(notify, "GitHub", return_value=api),
            mock.patch.object(notify, "upsert_progress"),
        ):
            code = notify.main(self.ARGS)

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()

    def test_notify_live_read_error_fails_closed(self) -> None:
        api = mock.Mock()
        api.get_issue.side_effect = HarnessError("network down")

        with mock.patch.object(notify, "GitHub", return_value=api):
            code = notify.main(self.ARGS)

        self.assertEqual(code, 1)
        api.dispatch_workflow.assert_not_called()
        api.add_labels.assert_not_called()

    def test_notify_dispatch_failure_does_not_overwrite_give_up(self) -> None:
        api = mock.Mock()
        api.get_issue.side_effect = [
            {"number": 9, "labels": []},
            {"number": 9, "labels": []},
            {"number": 9, "labels": []},
            {"number": 9, "labels": [{"name": GIVE_UP_LABEL}]},
        ]
        api.dispatch_workflow.side_effect = HarnessError("boom")

        with (
            mock.patch.object(notify, "GitHub", return_value=api),
            mock.patch.object(notify, "upsert_progress"),
        ):
            code = notify.main(self.ARGS)

        self.assertEqual(code, 0)
        api.add_labels.assert_not_called()


if __name__ == "__main__":
    unittest.main()
