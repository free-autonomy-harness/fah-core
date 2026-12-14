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
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from publish import run as publish_run
from scripts import dispatch, notify, resume
from scripts.common import GIVE_UP_DETAIL, GIVE_UP_LABEL, HarnessError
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

        # Успешный штатный give-up — 0 (не красный run); 1 — только откат.
        self.assertEqual(code, 0)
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
            publish_run, "give_up_issue", return_value=0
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

        self.assertEqual(code, 0)
        give_up.assert_called_once()
        args = give_up.call_args.args
        self.assertEqual(args[:3], (core, "o/core", 9))
        self.assertIn("Код не менялся 2 итерации подряд", args[3])
        self.assertIn("live-проверка на проде", give_up.call_args.args[3])


class GiveUpTransactionTest(unittest.TestCase):
    """Terminal валиден только вместе с причиной; ошибки записи fail-closed."""

    def test_blank_reason_is_rejected_without_mutation(self) -> None:
        core = mock.Mock()

        for reason in ("", "   ", "\n\t"):
            with self.subTest(reason=reason):
                with self.assertRaises(ValueError):
                    publish_run.give_up_issue(core, "o/core", 9, reason)

        core.add_labels.assert_not_called()
        core.comment.assert_not_called()
        core.remove_label.assert_not_called()

    def test_reason_comment_failure_rolls_back_terminal_label(self) -> None:
        core = mock.Mock()
        core.comment.side_effect = HarnessError("comment failed")

        with (
            mock.patch.object(publish_run, "upsert_progress") as progress,
            mock.patch.object(publish_run, "release_slot_lease") as release,
        ):
            code = publish_run.give_up_issue(core, "o/core", 9, "нет доступа к OAuth")

        self.assertEqual(code, 1)
        progress.assert_not_called()
        core.add_labels.assert_called_once_with("o/core", 9, [GIVE_UP_LABEL])
        self.assertIn(
            mock.call.remove_label("o/core", 9, GIVE_UP_LABEL),
            core.remove_label.call_args_list,
        )
        release.assert_called_once_with(core, "o/core", 9)

    def test_progress_failure_rolls_back_terminal_label(self) -> None:
        core = mock.Mock()

        with (
            mock.patch.object(publish_run, "upsert_progress", return_value=False),
            mock.patch.object(publish_run, "release_slot_lease"),
        ):
            code = publish_run.give_up_issue(core, "o/core", 9, "внешний ресурс недоступен")

        self.assertEqual(code, 1)
        core.comment.assert_called_once()
        self.assertIn(
            mock.call.remove_label("o/core", 9, GIVE_UP_LABEL),
            core.remove_label.call_args_list,
        )

    def test_cleanup_removes_stale_lifecycle_labels_and_releases_slot(self) -> None:
        core = mock.Mock()

        with (
            mock.patch.object(publish_run, "upsert_progress", return_value=True),
            mock.patch.object(publish_run, "release_slot_lease") as release,
        ):
            code = publish_run.give_up_issue(core, "o/core", 9, "нужна ручная проверка")

        self.assertEqual(code, 0)
        removed = {call.args[2] for call in core.remove_label.call_args_list}
        self.assertTrue(
            {
                "harness:active",
                "harness:task",
                "harness:continue",
                "harness:failed",
                "harness:dry-run",
                "harness:needs-labels",
                "harness:publish",
                "harness:blocked",
            }.issubset(removed)
        )
        release.assert_called_once_with(core, "o/core", 9)

    def test_slot_release_fallback_runs_when_active_label_removal_fails(self) -> None:
        core = mock.Mock()

        def remove_label(repo: str, number: int, label: str) -> None:
            if label == "harness:active":
                raise HarnessError("label endpoint failed")

        core.remove_label.side_effect = remove_label
        with (
            mock.patch.object(publish_run, "upsert_progress", return_value=True),
            mock.patch.object(publish_run, "release_slot_lease") as release,
        ):
            code = publish_run.give_up_issue(core, "o/core", 9, "ошибка инфраструктуры")

        self.assertEqual(code, 0)
        release.assert_called_once_with(core, "o/core", 9)


class TerminalFailureTest(unittest.TestCase):
    def test_record_failure_does_not_overwrite_give_up(self) -> None:
        core = mock.Mock()
        core.get_issue.return_value = {
            "number": 9,
            "labels": [{"name": GIVE_UP_LABEL}],
        }
        target = mock.Mock()

        with (
            mock.patch.object(publish_run, "upsert_progress") as progress,
            mock.patch.object(publish_run, "close_pr") as close_pr,
            mock.patch.object(publish_run, "set_status") as set_status,
        ):
            code = publish_run.record_failure(
                core,
                "o/core",
                9,
                "verify failed",
                target_api=target,
                target_repo="o/target",
                head="a" * 40,
                pr={"number": 7},
                branch="harness/issue-9-123",
            )

        # Позитивный give-up — штатная остановка: 0, не красный run.
        self.assertEqual(code, 0)
        progress.assert_not_called()
        close_pr.assert_not_called()
        set_status.assert_not_called()
        core.add_labels.assert_not_called()
        core.remove_label.assert_not_called()
        core.comment.assert_not_called()

    def test_record_failure_live_read_error_fails_closed(self) -> None:
        core = mock.Mock()
        core.get_issue.side_effect = HarnessError("network down")
        target = mock.Mock()

        with (
            mock.patch.object(publish_run, "upsert_progress") as progress,
            mock.patch.object(publish_run, "close_pr") as close_pr,
            mock.patch.object(publish_run, "set_status") as set_status,
        ):
            code = publish_run.record_failure(
                core,
                "o/core",
                9,
                "verify failed",
                target_api=target,
                target_repo="o/target",
                head="a" * 40,
                pr={"number": 7},
                branch="harness/issue-9-123",
            )

        self.assertEqual(code, 1)
        progress.assert_not_called()
        close_pr.assert_not_called()
        set_status.assert_not_called()
        core.add_labels.assert_not_called()
        core.remove_label.assert_not_called()
        core.comment.assert_not_called()

    def test_dispatch_failed_transition_does_not_overwrite_give_up(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = make_issue(9, [GIVE_UP_LABEL])

        with mock.patch.object(dispatch, "upsert_progress") as progress:
            dispatch.fail_issue(api, "o/r", 9, "boom")

        api.remove_label.assert_not_called()
        api.add_labels.assert_not_called()
        api.comment.assert_not_called()
        progress.assert_not_called()

    def test_transient_failure_stays_failed_and_does_not_create_give_up(self) -> None:
        core = mock.Mock()
        core.get_issue.return_value = {"number": 9, "labels": []}
        core.get_variable.return_value = "0"

        with (
            mock.patch.object(publish_run, "upsert_progress"),
            mock.patch.object(publish_run, "increment_failure", return_value=1),
        ):
            code = publish_run.record_failure(core, "o/core", 9, "network timeout")

        self.assertEqual(code, 1)
        core.add_labels.assert_any_call("o/core", 9, ["harness:failed"])
        self.assertNotIn(
            mock.call.add_labels("o/core", 9, [GIVE_UP_LABEL]),
            core.add_labels.call_args_list,
        )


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
                make_issue(9, ["harness:publish", "target:sandbox"]),
                make_issue(9, ["harness:publish", "target:sandbox", GIVE_UP_LABEL]),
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

    def test_give_up_after_resume_dispatch_skips_progress(self) -> None:
        api = self._api(
            [
                make_issue(9, ["harness:publish", "target:sandbox"]),
                make_issue(9, ["harness:publish", "target:sandbox"]),
                make_issue(9, ["harness:publish", "target:sandbox", GIVE_UP_LABEL]),
            ]
        )

        with (
            mock.patch.object(
                dispatch, "load_target", return_value={"repo": "o/target", "branch": "main"}
            ),
            mock.patch.object(dispatch, "upsert_progress") as progress,
        ):
            resumed = dispatch.resume_publish(api, "o/core", "o/work")

        # Dispatch уже состоялся (publish его увидит и остановится сам),
        # но progress/comment поверх terminal не записываем.
        self.assertEqual(resumed, 1)
        api.dispatch_workflow.assert_called_once()
        progress.assert_not_called()
        api.comment.assert_not_called()
        api.remove_label.assert_any_call("o/core", 9, "harness:publish")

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
        api.list_issues.side_effect = lambda repo, labels, **kwargs: (
            [issue] if labels == "harness:task" else []
        )
        api.default_branch.return_value = "main"
        api.branch_sha.return_value = "a" * 40
        return api

    def _run_dispatch(self, api: mock.Mock) -> int:
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True),
            mock.patch.object(dispatch, "GitHub", return_value=api),
            mock.patch.object(
                dispatch,
                "load_target",
                return_value={"repo": "o/harness-sandbox", "branch": "main"},
            ),
            mock.patch.object(dispatch, "upsert_progress"),
            mock.patch.object(dispatch, "upsert_state", return_value="created"),
        ):
            return dispatch.main()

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


class PublishTerminalGuardTest(unittest.TestCase):
    ENV = {
        "ISSUE_REPO": "o/core",
        "TARGET_REPO": "o/target",
        "TARGET_TOKEN": "target-token",
        "CORE_TOKEN": "core-token",
    }

    def _args(self) -> SimpleNamespace:
        return SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=9, run_id="123"
        )

    def _issue(self, labels: list[str]) -> dict:
        return {
            "number": 9,
            "title": "[sandbox] test",
            "body": "",
            "labels": [{"name": label} for label in labels],
        }

    def test_publish_stops_before_artifact_and_verify_when_give_up_exists(self) -> None:
        core = mock.Mock()
        core.get_issue.return_value = self._issue([GIVE_UP_LABEL])
        target = mock.Mock()

        with (
            mock.patch.dict(os.environ, self.ENV, clear=True),
            mock.patch.object(publish_run, "GitHub", side_effect=[core, target]),
            mock.patch.object(
                publish_run,
                "load_target",
                return_value={"repo": "o/target", "branch": "main"},
            ),
            mock.patch.object(publish_run, "load_meta") as load_meta,
            mock.patch.object(publish_run, "verify_in_copy") as verify,
            mock.patch.object(publish_run, "merge_pr") as merge,
            mock.patch.object(publish_run, "record_failure") as failure,
        ):
            code = publish_run.publish(self._args())

        self.assertEqual(code, 0)
        load_meta.assert_not_called()
        verify.assert_not_called()
        merge.assert_not_called()
        failure.assert_not_called()

    def test_publish_rechecks_give_up_before_verify(self) -> None:
        core = mock.Mock()
        core.get_issue.side_effect = [
            self._issue(["harness:active"]),
            self._issue(["harness:active", GIVE_UP_LABEL]),
        ]
        core.issue_comments.return_value = []
        target = mock.Mock()

        with (
            mock.patch.dict(os.environ, self.ENV, clear=True),
            mock.patch.object(publish_run, "GitHub", side_effect=[core, target]),
            mock.patch.object(
                publish_run,
                "load_target",
                return_value={"repo": "o/target", "branch": "main"},
            ),
            mock.patch.object(
                publish_run,
                "load_meta",
                return_value={"base_sha": "a" * 40, "route": "test", "status": "success"},
            ),
            mock.patch.object(publish_run, "validate_meta"),
            mock.patch.object(publish_run, "load_patch", return_value=Path("patch.diff")),
            mock.patch.object(publish_run, "clone_target"),
            mock.patch.object(publish_run, "apply_patch"),
            mock.patch.object(publish_run, "take_state", return_value=None),
            mock.patch.object(publish_run, "upsert_progress"),
            mock.patch.object(publish_run, "verify_in_copy") as verify,
            mock.patch.object(publish_run, "merge_pr") as merge,
            mock.patch.object(publish_run, "record_failure") as failure,
        ):
            code = publish_run.publish(self._args())

        self.assertEqual(code, 0)
        verify.assert_not_called()
        merge.assert_not_called()
        failure.assert_not_called()

    def test_publish_rechecks_give_up_immediately_before_merge(self) -> None:
        core = mock.Mock()
        core.issue_comments.return_value = []
        core.get_variable.return_value = ""
        terminal = {"give_up": False}

        def get_issue(repo: str, number: int) -> dict:
            labels = [GIVE_UP_LABEL] if terminal["give_up"] else ["harness:active"]
            return {
                "number": number,
                "title": "[sandbox] test",
                "body": "",
                "labels": [{"name": label} for label in labels],
            }

        core.get_issue.side_effect = get_issue
        target = mock.Mock()
        pr = {"number": 7, "html_url": "https://example.invalid/pr/7"}
        head = "b" * 40

        def checks_ready(*args: object, **kwargs: object) -> tuple[bool, str]:
            terminal["give_up"] = True
            return True, "ok"

        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, self.ENV, clear=True))
            stack.enter_context(
                mock.patch.object(publish_run, "GitHub", side_effect=[core, target])
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_target",
                    return_value={"repo": "o/target", "branch": "main"},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_meta",
                    return_value={
                        "base_sha": "a" * 40,
                        "route": "test",
                        "status": "success",
                    },
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "validate_meta"))
            stack.enter_context(
                mock.patch.object(publish_run, "load_patch", return_value=Path(__file__))
            )
            stack.enter_context(mock.patch.object(publish_run, "clone_target"))
            stack.enter_context(mock.patch.object(publish_run, "apply_patch"))
            stack.enter_context(
                mock.patch.object(publish_run, "take_state", return_value=None)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "has_staged_changes", return_value=True)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "guard_check",
                    return_value={
                        "ok": True,
                        "violations": [],
                        "requires_approval": False,
                        "approval_paths": [],
                        "files": [],
                    },
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "verify_in_copy",
                    return_value={"ok": True, "checks": []},
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "commit_all"))
            stack.enter_context(
                mock.patch.object(publish_run, "head_sha", return_value=head)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "find_open_pr", return_value=None)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "push_branch", return_value=head)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "create_pr", return_value=pr)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "pr_body", return_value="body")
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "ensure_up_to_date_branch",
                    return_value=(head, pr),
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "set_status"))
            stack.enter_context(
                mock.patch.object(publish_run, "pr_changed_files", return_value=[])
            )
            stack.enter_context(mock.patch.object(publish_run, "upsert_progress"))
            stack.enter_context(
                mock.patch.object(
                    publish_run, "wait_for_checks", side_effect=checks_ready
                )
            )
            merge = stack.enter_context(mock.patch.object(publish_run, "merge_pr"))
            failure = stack.enter_context(
                mock.patch.object(publish_run, "record_failure")
            )
            code = publish_run.publish(self._args())

        self.assertEqual(code, 0)
        merge.assert_not_called()
        failure.assert_not_called()

    def test_publish_stops_before_status_when_give_up_during_commit(self) -> None:
        # Mid-run: оператор ставит give-up, пока publish коммитит/пушит.
        # PR мог успеть создаться, но success-статус и merge запрещены.
        core = mock.Mock()
        core.issue_comments.return_value = []
        core.get_variable.return_value = ""
        terminal = {"give_up": False}

        def get_issue(repo: str, number: int) -> dict:
            labels = [GIVE_UP_LABEL] if terminal["give_up"] else ["harness:active"]
            return {
                "number": number,
                "title": "[sandbox] test",
                "body": "",
                "labels": [{"name": label} for label in labels],
            }

        def commit_flips(*args: object, **kwargs: object) -> None:
            terminal["give_up"] = True

        core.get_issue.side_effect = get_issue
        target = mock.Mock()
        pr = {"number": 7, "html_url": "https://example.invalid/pr/7"}
        head = "b" * 40

        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, self.ENV, clear=True))
            stack.enter_context(
                mock.patch.object(publish_run, "GitHub", side_effect=[core, target])
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_target",
                    return_value={"repo": "o/target", "branch": "main"},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_meta",
                    return_value={
                        "base_sha": "a" * 40,
                        "route": "test",
                        "status": "success",
                    },
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "validate_meta"))
            stack.enter_context(
                mock.patch.object(publish_run, "load_patch", return_value=Path(__file__))
            )
            stack.enter_context(mock.patch.object(publish_run, "clone_target"))
            stack.enter_context(mock.patch.object(publish_run, "apply_patch"))
            stack.enter_context(
                mock.patch.object(publish_run, "take_state", return_value=None)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "has_staged_changes", return_value=True)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "guard_check",
                    return_value={
                        "ok": True,
                        "violations": [],
                        "requires_approval": False,
                        "approval_paths": [],
                        "files": [],
                    },
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "verify_in_copy",
                    return_value={"ok": True, "checks": []},
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "commit_all", side_effect=commit_flips)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "head_sha", return_value=head)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "find_open_pr", return_value=None)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "push_branch", return_value=head)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "create_pr", return_value=pr)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "pr_body", return_value="body")
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "ensure_up_to_date_branch",
                    return_value=(head, pr),
                )
            )
            set_status = stack.enter_context(mock.patch.object(publish_run, "set_status"))
            stack.enter_context(mock.patch.object(publish_run, "upsert_progress"))
            merge = stack.enter_context(mock.patch.object(publish_run, "merge_pr"))
            failure = stack.enter_context(
                mock.patch.object(publish_run, "record_failure")
            )
            code = publish_run.publish(self._args())

        self.assertEqual(code, 0)
        set_status.assert_not_called()
        merge.assert_not_called()
        failure.assert_not_called()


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

    def test_notify_give_up_after_dispatch_skips_final_progress(self) -> None:
        api = mock.Mock()
        api.get_issue.side_effect = [
            {"number": 9, "labels": []},
            {"number": 9, "labels": []},
            {"number": 9, "labels": []},
            {"number": 9, "labels": [{"name": GIVE_UP_LABEL}]},
        ]

        with (
            mock.patch.object(notify, "GitHub", return_value=api),
            mock.patch.object(notify, "upsert_progress") as progress,
        ):
            code = notify.main(self.ARGS)

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_called_once()
        # Только pre-dispatch progress; финальный поверх terminal — нет.
        self.assertEqual(progress.call_count, 1)


class OperatorGiveUpCommandTest(unittest.TestCase):
    """`/harness give-up <причина>` — операторный trigger терминальной остановки."""

    def _comment(
        self,
        body: str,
        *,
        association: str = "OWNER",
        login: str = "alice",
        user_type: str = "User",
    ) -> dict:
        return {
            "body": body,
            "author_association": association,
            "user": {"login": login, "type": user_type},
        }

    def _event(self, body: str, **kwargs: object) -> dict:
        return {
            "issue": {"number": 9},
            "comment": self._comment(body, **kwargs),  # type: ignore[arg-type]
        }

    def test_trusted_give_up_parses_reason_preserving_case(self) -> None:
        comment = self._comment(
            "/harness give-up Нужен OAuth-доступ\nподробности второй строкой"
        )
        self.assertEqual(dispatch.command_from_comment(comment), GIVE_UP_LABEL)
        self.assertEqual(
            dispatch.give_up_reason_from_comment(comment),
            "Нужен OAuth-доступ\nподробности второй строкой",
        )
        self.assertEqual(
            dispatch.COMMENT_COMMANDS["/harness give-up"], GIVE_UP_LABEL
        )

    def test_untrusted_bot_and_lookalike_give_up_rejected(self) -> None:
        for comment in (
            self._comment("/harness give-up причина", association="NONE"),
            self._comment("/harness give-up причина", user_type="Bot"),
            self._comment("/harness give-up причина", login="some-bot[bot]"),
            self._comment(
                "/harness give-up причина",
                login="free-autonomy-harness-bot[bot]",
            ),
            self._comment("/harness give-upxyz причина"),
        ):
            with self.subTest(comment=comment):
                self.assertIsNone(dispatch.command_from_comment(comment))
                self.assertEqual(dispatch.give_up_reason_from_comment(comment), "")

    def test_empty_reason_refused_without_any_mutation(self) -> None:
        for body in ("/harness give-up", "/harness give-up   ", "/harness give-up\n  "):
            api = mock.Mock()
            api.get_issue.return_value = make_issue(
                9, ["harness:active", "harness:task"]
            )
            with mock.patch.object(dispatch, "upsert_progress") as progress:
                self.assertTrue(
                    dispatch.apply_comment_command(api, "o/r", self._event(body))
                )
            api.add_labels.assert_not_called()
            api.remove_label.assert_not_called()
            api.comment.assert_not_called()
            progress.assert_not_called()

    def test_trusted_give_up_during_active_delegates_to_transaction(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = make_issue(
            9,
            [
                "harness:active",
                "harness:task",
                "harness:failed",
                "harness:publish",
                "harness:blocked",
            ],
        )
        with mock.patch.object(
            publish_run, "give_up_issue", return_value=0
        ) as give_up:
            self.assertTrue(
                dispatch.apply_comment_command(
                    api, "o/r", self._event("/harness give-up внешний сервис недоступен")
                )
            )
        give_up.assert_called_once_with(api, "o/r", 9, "внешний сервис недоступен")
        api.add_labels.assert_not_called()

    def test_trusted_give_up_during_active_full_cleanup(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = make_issue(
            9,
            [
                "harness:active",
                "harness:task",
                "harness:continue",
                "harness:failed",
                "harness:publish",
                "harness:blocked",
                "target:sandbox",
            ],
        )
        with (
            mock.patch.object(
                publish_run, "upsert_progress", return_value=True
            ) as progress,
            mock.patch.object(publish_run, "release_slot_lease") as release,
        ):
            self.assertTrue(
                dispatch.apply_comment_command(
                    api, "o/r", self._event("/harness give-up нужна ручная проверка")
                )
            )

        api.add_labels.assert_called_once_with("o/r", 9, [GIVE_UP_LABEL])
        removed = {call.args[2] for call in api.remove_label.call_args_list}
        self.assertTrue(
            {
                "harness:active",
                "harness:task",
                "harness:continue",
                "harness:failed",
                "harness:publish",
                "harness:blocked",
            }.issubset(removed)
        )
        self.assertIn("нужна ручная проверка", api.comment.call_args.args[2])
        self.assertEqual(progress.call_args.kwargs["done"]["state"], "give-up")
        release.assert_called_once_with(api, "o/r", 9)

    def test_rescue_scanned_give_up_applies_and_empty_reason_refused(self) -> None:
        def scanned(body: str) -> dict:
            return {
                "id": 5,
                "body": body,
                "author_association": "OWNER",
                "user": {"login": "alice", "type": "User"},
                "issue_url": "https://api.github.com/repos/o/r/issues/9",
            }

        api = mock.Mock()
        api.get_issue.return_value = make_issue(9, ["harness:active"])
        with mock.patch.object(
            publish_run, "give_up_issue", return_value=0
        ) as give_up:
            self.assertTrue(dispatch.apply_scanned_comment(api, "o/r", scanned("/harness give-up причина оператора")))
        give_up.assert_called_once_with(api, "o/r", 9, "причина оператора")

        api_empty = mock.Mock()
        api_empty.get_issue.return_value = make_issue(9, ["harness:active"])
        with mock.patch.object(publish_run, "give_up_issue") as give_up_empty:
            self.assertTrue(
                dispatch.apply_scanned_comment(api_empty, "o/r", scanned("/harness give-up"))
            )
        give_up_empty.assert_not_called()
        api_empty.add_labels.assert_not_called()

    def test_give_up_command_on_terminal_issue_is_noop(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = make_issue(9, [GIVE_UP_LABEL])
        with (
            mock.patch.object(publish_run, "give_up_issue") as give_up,
            mock.patch.object(dispatch, "upsert_progress"),
        ):
            self.assertTrue(
                dispatch.apply_comment_command(
                    api, "o/r", self._event("/harness give-up повторная причина")
                )
            )
        give_up.assert_not_called()
        api.add_labels.assert_not_called()

    def test_acknowledge_manual_retry_live_give_up_blocks(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = make_issue(9, [GIVE_UP_LABEL])
        with mock.patch.object(dispatch, "upsert_progress") as progress:
            result = dispatch.acknowledge_manual_retry(
                api, "o/r", 9, ["harness:task", "harness:failed"]
            )
        self.assertIn(GIVE_UP_LABEL, result)
        api.remove_label.assert_not_called()
        api.add_labels.assert_not_called()
        progress.assert_not_called()


class PublishWriterTerminalGuardTest(unittest.TestCase):
    """Каждый publish-писатель обязан останавливаться на live give-up."""

    def _core(self, labels: list[str]) -> mock.Mock:
        core = mock.Mock()
        core.get_issue.return_value = {"number": 9, "labels": [{"name": n} for n in labels]}
        return core

    def test_dispatch_next_iteration_skips_give_up_and_unknown(self) -> None:
        core = self._core([GIVE_UP_LABEL])
        with mock.patch.object(publish_run, "upsert_progress") as progress:
            publish_run.dispatch_next_iteration(core, "o/core", 9, 2)
        core.dispatch_workflow.assert_not_called()
        progress.assert_not_called()

        core_unknown = mock.Mock()
        core_unknown.get_issue.side_effect = HarnessError("network down")
        with mock.patch.object(publish_run, "upsert_progress") as progress_unknown:
            publish_run.dispatch_next_iteration(core_unknown, "o/core", 9, 2)
        core_unknown.dispatch_workflow.assert_not_called()
        progress_unknown.assert_not_called()

    def test_transition_to_continue_skips_give_up(self) -> None:
        core = self._core([GIVE_UP_LABEL])
        self.assertFalse(publish_run.transition_to_continue(core, "o/core", 9))
        core.add_labels.assert_not_called()
        core.remove_label.assert_not_called()

    def test_post_state_and_dry_run_labels_skip_give_up(self) -> None:
        core = self._core([GIVE_UP_LABEL])
        core.issue_comments.return_value = []
        publish_run.post_state(core, "o/core", 9, {"finished": False}, 1)
        core.comment.assert_not_called()
        core.update_comment.assert_not_called()

        core_dry = self._core([GIVE_UP_LABEL])
        publish_run.apply_dry_run_labels(core_dry, "o/core", 9)
        core_dry.add_labels.assert_not_called()
        core_dry.remove_label.assert_not_called()

    def test_record_success_second_check_blocks_done_and_close(self) -> None:
        core = mock.Mock()
        core.get_issue.side_effect = [
            {"number": 9, "labels": []},
            {"number": 9, "labels": [{"name": GIVE_UP_LABEL}]},
        ]
        core.issue_comments.return_value = []
        with mock.patch.object(publish_run, "upsert_progress"):
            publish_run.record_success(
                core,
                "o/core",
                9,
                pr={"number": 5, "html_url": "https://example.invalid/pr/5"},
                route="test",
                files=[],
                verify_report={"checks": []},
                external_enabled=False,
            )
        core.add_labels.assert_not_called()
        core.close_issue.assert_not_called()

    def test_record_needs_labels_and_approval_skip_give_up(self) -> None:
        core = self._core([GIVE_UP_LABEL])
        with mock.patch.object(publish_run, "upsert_progress") as progress:
            code = publish_run.record_needs_labels(
                core, "o/core", 9, "guard", needed=["allow-deps"], run_id="1", run_url=None
            )
        self.assertEqual(code, 0)
        progress.assert_not_called()
        core.add_labels.assert_not_called()

        core_approval = self._core([GIVE_UP_LABEL])
        with mock.patch.object(publish_run, "upsert_progress") as progress_approval:
            publish_run.record_approval(
                core_approval,
                "o/core",
                9,
                pr={"number": 5, "html_url": "https://example.invalid/pr/5"},
                approval_paths=["publish/run.py"],
                run_url=None,
            )
        progress_approval.assert_not_called()
        core_approval.add_labels.assert_not_called()

    def test_record_iteration_limit_give_up_zero_unknown_one(self) -> None:
        core = self._core([GIVE_UP_LABEL])
        with mock.patch.object(publish_run, "upsert_progress") as progress:
            self.assertEqual(
                publish_run.record_iteration_limit(core, "o/core", 9, 31, None), 0
            )
        progress.assert_not_called()
        core.add_labels.assert_not_called()

        core_unknown = mock.Mock()
        core_unknown.get_issue.side_effect = HarnessError("network down")
        self.assertEqual(
            publish_run.record_iteration_limit(core_unknown, "o/core", 9, 31, None), 1
        )
        core_unknown.add_labels.assert_not_called()


if __name__ == "__main__":
    unittest.main()
