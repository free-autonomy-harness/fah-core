from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

from publish import run as publish_run
from scripts import health, notify
from scripts.common import GitHubError, HarnessError, state_comment
from scripts.dispatch import (
    DEFAULT_WATCHDOG_MINUTES,
    acknowledge_manual_retry,
    apply_comment_command,
    comment_label,
    fail_issue,
)


ROOT = Path(__file__).resolve().parents[1]


def comment_event(
    body: str,
    *,
    login: str = "alice",
    user_type: str = "User",
    association: str = "OWNER",
) -> dict:
    return {
        "issue": {"number": 9},
        "comment": {
            "body": body,
            "author_association": association,
            "user": {"login": login, "type": user_type},
        },
    }


class FlowTest(unittest.TestCase):
    def test_manual_task_retry_clears_failed(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = {
            "number": 9,
            "labels": [
                {"name": "target:sandbox"},
                {"name": "harness:task"},
                {"name": "harness:failed"},
            ],
        }
        api.issue_comments.return_value = []
        labels = acknowledge_manual_retry(
            api,
            "o/r",
            9,
            ["target:sandbox", "harness:task", "harness:failed"],
        )
        self.assertNotIn("harness:failed", labels)
        api.remove_label.assert_called_once_with("o/r", 9, "harness:failed")
        api.add_labels.assert_not_called()

    def test_issue_comment_commands_are_trusted_and_bot_safe(self) -> None:
        self.assertEqual(comment_label(comment_event("/harness retry")), "harness:task")
        self.assertEqual(
            comment_label(comment_event("/harness continue\nпояснение")),
            "harness:continue",
        )
        self.assertIsNone(comment_label(comment_event("обычный комментарий")))
        self.assertIsNone(comment_label(comment_event("/harness run", association="NONE")))
        self.assertIsNone(comment_label(comment_event("/harness run", user_type="Bot")))
        self.assertIsNone(
            comment_label(comment_event("/harness run", login="free-autonomy-harness-bot[bot]"))
        )
        pr_event = comment_event("/harness run")
        pr_event["issue"]["pull_request"] = {"url": "https://example.invalid"}
        self.assertIsNone(comment_label(pr_event))

    def test_dispatch_failure_leaves_failed_without_queue_label(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = {"number": 9, "labels": []}
        api.issue_comments.return_value = []
        fail_issue(api, "o/r", 9, "boom")
        api.add_labels.assert_called_once_with("o/r", 9, ["harness:failed"])
        self.assertEqual(
            [call.args[2] for call in api.remove_label.call_args_list],
            [
                "harness:active",
                "harness:task",
                "harness:continue",
                "harness:autocreated-pending",
            ],
        )

    def test_comment_retry_adds_task_before_removing_failure(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = {
            "number": 9,
            "labels": [{"name": "harness:failed"}, {"name": "target:sandbox"}],
        }
        api.issue_comments.return_value = []
        self.assertTrue(apply_comment_command(api, "o/r", comment_event("/harness retry")))
        calls = [
            call
            for call in api.mock_calls
            if call[0] in {"remove_label", "add_labels"}
        ]
        task_index = calls.index(mock.call.add_labels("o/r", 9, ["harness:task"]))
        failed_index = calls.index(mock.call.remove_label("o/r", 9, "harness:failed"))
        # Сначала новый queue-лейбл, потом снятие старого failed: сбой удаления
        # не теряет команду.
        self.assertLess(task_index, failed_index)

    def test_early_continue_event_cannot_pass_active_guard(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = {"number": 9, "labels": []}
        publish_run.transition_to_continue(api, "o/r", 9)
        calls = [
            call
            for call in api.mock_calls
            if call[0] in {"remove_label", "add_labels"}
        ]
        # Queue-label виден до cleanup: ранний labeled-dispatch увидит active и
        # выйдет. После state/progress его заменяет explicit wake-up ниже.
        self.assertEqual(calls[0], mock.call.add_labels("o/r", 9, ["harness:continue"]))
        self.assertLess(
            calls.index(mock.call.add_labels("o/r", 9, ["harness:continue"])),
            calls.index(mock.call.remove_label("o/r", 9, "harness:active")),
        )

    def test_next_iteration_has_explicit_dispatch_wakeup(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = {"number": 9, "labels": []}
        api.default_branch.return_value = "main"
        publish_run.dispatch_next_iteration(api, "o/r", 9, 2)
        api.dispatch_workflow.assert_called_once_with("o/r", "dispatch.yml", "main", {})

    def test_watchdog_default_exceeds_model_worst_case(self) -> None:
        # Calls: 120+90+60+60+60=390 мин; preflight: 5*5=25 мин.
        self.assertEqual(DEFAULT_WATCHDOG_MINUTES, 450)
        self.assertGreater(DEFAULT_WATCHDOG_MINUTES, 415)

    def test_health_reports_failed_without_key_error(self) -> None:
        api = mock.Mock()
        api.get_variable.side_effect = lambda repo, name: {
            "HARNESS_PAUSED": "false",
            "HARNESS_FAILURES": "0",
            "HARNESS_DRY_RUN": "false",
        }[name]
        api.list_issues.side_effect = lambda repo, labels, **kwargs: (
            [{"number": 9}] if labels == "harness:failed" else []
        )
        api.issue_comments.return_value = [
            {
                "user": {"login": "free-autonomy-harness-bot[bot]"},
                "body": state_comment({"iteration": 2, "finished": False, "plan": ["step"]}),
            }
        ]
        output = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True),
            mock.patch.object(health, "GitHub", return_value=api),
            redirect_stdout(output),
        ):
            self.assertEqual(health.main(), 0)
        self.assertIn("failed: 1 #9", output.getvalue())
        self.assertIn("issue #9: iteration 2", output.getvalue())

    def test_missing_artifact_meta_uses_failed_transition(self) -> None:
        core = mock.Mock()
        target = mock.Mock()
        core.get_issue.return_value = {
            "number": 9,
            "title": "[sandbox] test",
            "labels": [{"name": "harness:active"}],
        }
        core.get_variable.return_value = "0"
        core.issue_comments.return_value = []
        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(
                artifact_dir=tmp,
                target="sandbox",
                issue=9,
                run_id="123",
            )
            env = {
                "ISSUE_REPO": "o/core",
                "TARGET_REPO": "free-autonomy-harness/harness-sandbox",
                "TARGET_TOKEN": "target-token",
                "CORE_TOKEN": "core-token",
            }
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(publish_run, "GitHub", side_effect=[core, target]),
            ):
                self.assertEqual(publish_run.publish(args), 1)
        core.add_labels.assert_any_call("o/core", 9, ["harness:failed"])
        core.remove_label.assert_any_call("o/core", 9, "harness:active")

    def test_unfinished_publish_dispatches_after_complete_transition(self) -> None:
        core = mock.Mock()
        target = mock.Mock()
        core.default_branch.return_value = "main"
        core.get_issue.return_value = {
            "number": 9,
            "title": "[sandbox] test",
            "labels": [{"name": "harness:active"}, {"name": "target:sandbox"}],
        }
        events: list[tuple[str, str]] = []
        core.remove_label.side_effect = lambda repo, issue, label: events.append(("remove", label))
        core.add_labels.side_effect = lambda repo, issue, labels: events.append(("add", labels[0]))
        core.dispatch_workflow.side_effect = lambda *args: events.append(("dispatch", args[1]))
        args = SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=9, run_id="123"
        )
        env = {
            "ISSUE_REPO": "o/core",
            "TARGET_REPO": "free-autonomy-harness/harness-sandbox",
            "TARGET_TOKEN": "target-token",
            "CORE_TOKEN": "core-token",
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(publish_run, "GitHub", side_effect=[core, target]),
            mock.patch.object(
                publish_run,
                "load_meta",
                return_value={"base_sha": "a" * 40, "route": "test"},
            ),
            mock.patch.object(publish_run, "validate_meta"),
            mock.patch.object(publish_run, "load_patch", return_value=Path("patch.diff")),
            mock.patch.object(publish_run, "clone_target"),
            mock.patch.object(publish_run, "apply_patch"),
            mock.patch.object(
                publish_run,
                "take_state",
                return_value={"iteration": 1, "finished": False, "plan": ["next"]},
            ),
            mock.patch.object(publish_run, "has_staged_changes", return_value=False),
            mock.patch.object(publish_run, "verify_in_copy", return_value={"ok": True, "checks": []}),
            mock.patch.object(
                publish_run,
                "post_state",
                side_effect=lambda *args, **kwargs: events.append(("state", "saved")),
            ),
            mock.patch.object(
                publish_run,
                "upsert_progress",
                side_effect=lambda *args, **kwargs: events.append(("progress", "saved")),
            ),
        ):
            self.assertEqual(publish_run.publish(args), 0)
        names = [name for name, value in events]
        # Ранний add continue намеренно допускает race с active guard. Гарантия —
        # финальный wake-up только после ПОСЛЕДНЕЙ label mutation и state/progress.
        last_label_index = max(
            index for index, name in enumerate(names) if name in {"add", "remove"}
        )
        state_index = names.index("state", last_label_index)
        progress_index = names.index("progress", state_index)
        dispatch_index = names.index("dispatch", progress_index)
        self.assertLess(last_label_index, state_index)
        self.assertLess(state_index, progress_index)
        self.assertLess(progress_index, dispatch_index)
        self.assertIn(("remove", "harness:active"), events)
        self.assertIn(("add", "harness:continue"), events)

    def test_state_only_final_without_pr_closes_issue(self) -> None:
        core = mock.Mock()
        target = mock.Mock()
        target.get.return_value = {"status": "ahead"}
        core.get_issue.return_value = {
            "number": 9,
            "title": "[sandbox] test",
            "labels": [{"name": "harness:active"}, {"name": "target:sandbox"}],
        }
        args = SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=9, run_id="123"
        )
        env = {
            "ISSUE_REPO": "o/core",
            "TARGET_REPO": "free-autonomy-harness/harness-sandbox",
            "TARGET_TOKEN": "target-token",
            "CORE_TOKEN": "core-token",
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(publish_run, "GitHub", side_effect=[core, target]),
            mock.patch.object(
                publish_run,
                "load_meta",
                return_value={"base_sha": "a" * 40, "route": "test"},
            ),
            mock.patch.object(publish_run, "validate_meta"),
            mock.patch.object(publish_run, "load_patch", return_value=Path("patch.diff")),
            mock.patch.object(publish_run, "clone_target"),
            mock.patch.object(publish_run, "apply_patch"),
            mock.patch.object(
                publish_run,
                "take_state",
                return_value={"iteration": 1, "finished": True, "plan": []},
            ),
            mock.patch.object(publish_run, "has_staged_changes", return_value=False),
            mock.patch.object(publish_run, "verify_in_copy", return_value={"ok": True, "checks": []}),
            mock.patch.object(publish_run, "find_open_pr", return_value=None),
            mock.patch.object(publish_run, "post_state"),
            mock.patch.object(publish_run, "upsert_progress") as up,
        ):
            self.assertEqual(publish_run.publish(args), 0)
        core.add_labels.assert_any_call("o/core", 9, ["harness:done"])
        core.close_issue.assert_called_once_with("o/core", 9)
        # Живой баг аудита CAPABILITIES: этап deploy не должен остаться
        # "running" от прошлого прогона в уже закрытом issue.
        deploy_states = [
            call.kwargs["deploy"]["state"]
            for call in up.call_args_list
            if "deploy" in call.kwargs
        ]
        self.assertTrue(deploy_states, "ожидался этап deploy в progress")
        self.assertEqual(deploy_states, ["skipped"] * len(deploy_states))

    def test_state_only_final_recovers_accumulated_branch_as_pr(self) -> None:
        """Код на continue-ветке не теряется: publish сам открывает PR и мержит."""
        core = mock.Mock()
        core.issue_comments.return_value = []
        target = mock.Mock()
        target.get.return_value = {"status": "behind"}
        target.pull_files.return_value = [{"filename": "src/App.tsx"}]
        # #290: merge идёт по фактическому head PR из get_pull, поэтому стаб
        # должен отдавать реальный PR, а не Mock.
        target.get_pull.return_value = {
            "number": 11,
            "head": {"sha": "a" * 40},
            "base": {"ref": "main"},
            "mergeable_state": "clean",
        }
        core.get_issue.return_value = {
            "number": 9,
            "title": "[sandbox] test",
            "body": "",
            "labels": [{"name": "harness:active"}, {"name": "target:sandbox"}],
        }
        args = SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=9, run_id="123"
        )
        env = {
            "ISSUE_REPO": "o/core",
            "TARGET_REPO": "free-autonomy-harness/harness-sandbox",
            "TARGET_TOKEN": "target-token",
            "CORE_TOKEN": "core-token",
            "VERIFY_REPO": "o/verify",
            "VERIFY_TOKEN": "verify-token",
        }
        verify = mock.Mock()
        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            stack.enter_context(
                mock.patch.object(
                    publish_run, "GitHub", side_effect=[core, target, verify]
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_meta",
                    return_value={"base_sha": "a" * 40, "route": "test"},
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "validate_meta"))
            stack.enter_context(
                mock.patch.object(publish_run, "load_patch", return_value=Path("patch.diff"))
            )
            stack.enter_context(mock.patch.object(publish_run, "clone_target"))
            stack.enter_context(mock.patch.object(publish_run, "apply_patch"))
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "take_state",
                    return_value={"iteration": 2, "finished": True, "plan": []},
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "has_staged_changes", return_value=False)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "verify_in_copy", return_value={"ok": True, "checks": []}
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "find_open_pr", return_value=None)
            )
            create = stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "create_pr",
                    return_value={
                        "number": 11,
                        "html_url": "https://github.com/o/t/pull/11",
                    },
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "wait_for_checks", return_value=(True, "ok"))
            )
            review = stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "dispatch_and_wait_meta_review",
                    return_value={"id": "77"},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "premerge_gate", return_value=(True, [])
                )
            )
            merge = stack.enter_context(
                mock.patch.object(publish_run, "merge_pr", return_value={"sha": "c" * 40})
            )
            stack.enter_context(
                mock.patch.object(publish_run, "wait_for_ref", return_value=True)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "post_merge_verify", return_value={"ok": True, "checks": []}
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "run_deployment_gate"))
            stack.enter_context(
                mock.patch.object(
                    publish_run, "changed_files", return_value=["src/App.tsx"]
                )
            )
            success = stack.enter_context(
                mock.patch.object(publish_run, "record_success")
            )
            stack.enter_context(mock.patch.object(publish_run, "post_state"))
            stack.enter_context(mock.patch.object(publish_run, "upsert_progress"))
            failure = stack.enter_context(
                mock.patch.object(publish_run, "record_failure", return_value=0)
            )
            self.assertEqual(publish_run.publish(args), 0)
        # Ветка продолжения стала PR в main, а не потерялась при закрытии issue.
        create.assert_called_once()
        self.assertEqual(create.call_args.kwargs["head"], "harness/issue-9-continue")
        self.assertEqual(create.call_args.kwargs["base"], "main")
        self.assertEqual(review.call_args.args[5], "a" * 40)
        merge.assert_called_once()
        success.assert_called_once()
        failure.assert_not_called()
        core.close_issue.assert_not_called()
        # Перед dispatch stale external/verify сбрасывается в pending.
        pending = [
            call
            for call in target.create_status.call_args_list
            if call.args[2] == "external/verify" and call.args[3] == "pending"
        ]
        self.assertTrue(pending, target.create_status.call_args_list)

    def test_state_only_final_with_open_pr_verifies_pr_head(self) -> None:
        """Финальная итерация без правок обязана тестировать накопленный PR."""
        core = mock.Mock()
        core.issue_comments.return_value = []
        target = mock.Mock()
        target.pull_files.return_value = [{"filename": "src/App.tsx"}]
        core.get_issue.return_value = {
            "number": 9,
            "title": "[sandbox] test",
            "body": "",
            "labels": [{"name": "harness:continue"}, {"name": "target:sandbox"}],
        }
        pr = {"number": 10, "head": {"sha": "b" * 40}}
        # #290: merge идёт по фактическому head PR из get_pull.
        target.get_pull.return_value = pr
        args = SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=9, run_id="123"
        )
        env = {
            "ISSUE_REPO": "o/core",
            "TARGET_REPO": "free-autonomy-harness/harness-sandbox",
            "TARGET_TOKEN": "target-token",
            "CORE_TOKEN": "core-token",
        }
        verify_results = iter([
            {"ok": True, "checks": []},  # холостой прогон на base
            {"ok": True, "checks": [{"name": "unit-tests", "ok": True}]},  # на PR head
        ])
        merge_events: list[str] = []
        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            stack.enter_context(
                mock.patch.object(publish_run, "GitHub", side_effect=[core, target])
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_meta",
                    return_value={"base_sha": "a" * 40, "route": "test"},
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "validate_meta"))
            stack.enter_context(
                mock.patch.object(publish_run, "load_patch", return_value=Path("patch.diff"))
            )
            stack.enter_context(mock.patch.object(publish_run, "clone_target"))
            stack.enter_context(mock.patch.object(publish_run, "apply_patch"))
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "take_state",
                    return_value={"iteration": 2, "finished": True, "plan": []},
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "has_staged_changes", return_value=False)
            )
            verify_mock = stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "verify_in_copy",
                    side_effect=lambda d, m: next(verify_results),
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "find_open_pr", return_value=pr)
            )
            co = stack.enter_context(
                mock.patch.object(publish_run, "checkout_ref", return_value="b" * 40)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "wait_for_checks", return_value=(True, "ok"))
            )
            review = stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "dispatch_and_wait_meta_review",
                    side_effect=lambda *args, **kwargs: merge_events.append("review")
                    or {"id": "77"},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "premerge_gate",
                    side_effect=lambda *args, **kwargs: merge_events.append("gate")
                    or (True, []),
                )
            )
            merge = stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "merge_pr",
                    side_effect=lambda *args, **kwargs: merge_events.append("merge")
                    or {"sha": "c" * 40},
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "wait_for_ref", return_value=True)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "post_merge_verify", return_value={"ok": True, "checks": []}
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "run_deployment_gate"))
            stack.enter_context(
                mock.patch.object(
                    publish_run, "changed_files", return_value=["src/App.tsx"]
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "close_pr"))
            stack.enter_context(mock.patch.object(publish_run, "record_success"))
            stack.enter_context(mock.patch.object(publish_run, "post_state"))
            stack.enter_context(mock.patch.object(publish_run, "upsert_progress"))
            publish_run.publish(args)
        # PR head был подтянут и финальный verify гонялся на нём.
        co.assert_called_once()
        self.assertEqual(co.call_args[0][1], "b" * 40)
        self.assertEqual(verify_mock.call_count, 2)
        self.assertEqual(review.call_args.args[5], "b" * 40)
        self.assertEqual(merge_events, ["review", "gate", "merge"])
        # Финал не должен уходить в новую итерацию: накопленный PR мержится.
        merge.assert_called_once()

    def test_state_only_final_fails_when_pr_head_verify_fails(self) -> None:
        core = mock.Mock()
        target = mock.Mock()
        core.get_issue.return_value = {
            "number": 9,
            "title": "[sandbox] test",
            "labels": [{"name": "harness:continue"}, {"name": "target:sandbox"}],
        }
        pr = {"number": 10, "head": {"sha": "b" * 40}}
        args = SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=9, run_id="123"
        )
        env = {
            "ISSUE_REPO": "o/core",
            "TARGET_REPO": "free-autonomy-harness/harness-sandbox",
            "TARGET_TOKEN": "target-token",
            "CORE_TOKEN": "core-token",
        }
        verify_results = iter([
            {"ok": True, "checks": []},
            {"ok": False, "checks": [{"name": "unit-tests", "ok": False,
                                      "exit_code": 1, "stderr": "2 tests failed"}]},
        ])
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(publish_run, "GitHub", side_effect=[core, target]),
            mock.patch.object(
                publish_run,
                "load_meta",
                return_value={"base_sha": "a" * 40, "route": "test"},
            ),
            mock.patch.object(publish_run, "validate_meta"),
            mock.patch.object(publish_run, "load_patch", return_value=Path("patch.diff")),
            mock.patch.object(publish_run, "clone_target"),
            mock.patch.object(publish_run, "apply_patch"),
            mock.patch.object(
                publish_run,
                "take_state",
                return_value={"iteration": 2, "finished": True, "plan": []},
            ),
            mock.patch.object(publish_run, "has_staged_changes", return_value=False),
            mock.patch.object(publish_run, "verify_in_copy", side_effect=lambda d, m: next(verify_results)) as verify_mock,
            mock.patch.object(publish_run, "find_open_pr", return_value=pr),
            mock.patch.object(publish_run, "checkout_ref", return_value="b" * 40) as co,
            mock.patch.object(publish_run, "post_state"),
            mock.patch.object(publish_run, "upsert_progress"),
            mock.patch.object(publish_run, "record_failure") as record_failure,
        ):
            publish_run.publish(args)
        # Merge не случился: финальные тесты красные -> failure.
        self.assertEqual(co.call_count, 1)
        self.assertEqual(verify_mock.call_count, 2)
        record_failure.assert_called_once()

    def test_notify_dispatch_failure_is_visible_and_terminal(self) -> None:
        api = mock.Mock()
        api.default_branch.return_value = "main"
        api.dispatch_workflow.side_effect = HarnessError("boom")
        api.issue_comments.return_value = []
        api.get_issue.return_value = {
            "number": 9,
            "labels": [{"name": "harness:active"}],
        }
        with mock.patch.object(notify, "GitHub", return_value=api):
            result = notify.main(
                [
                    "--repo", "o/r",
                    "--target", "sandbox",
                    "--issue", "9",
                    "--run-id", "123",
                    "--work-repo", "o/work",
                ]
            )
        self.assertEqual(result, 1)
        api.add_labels.assert_called_once_with("o/r", 9, ["harness:failed"])

    def test_workflow_does_not_react_to_summary_edits_or_bot_comments(self) -> None:
        path = ROOT / ".github" / "workflows" / "dispatch.yml"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        triggers = data.get("on") or data.get(True)
        # Никаких edited: правки тела/сводки не должны будить очередь.
        # closed добавлен 2026-12-07 — освобождение слота после закрытия
        # активной задачи (см. tests/test_dispatch_triggers.py).
        # opened добавлен 2026-12-11 — задача, созданная сразу с harness:task,
        # стартует без cron; edited по-прежнему запрещён.
        self.assertEqual(sorted(triggers["issues"]["types"]), ["closed", "labeled", "opened"])
        self.assertNotIn("edited", triggers["issues"]["types"])
        self.assertEqual(triggers["issue_comment"]["types"], ["created"])
        condition = data["jobs"]["dispatch"]["if"]
        self.assertIn("github.event.comment.user.type != 'Bot'", condition)
        self.assertIn("github.event.sender.type != 'Bot'", condition)
        self.assertIn("github.event.comment.user.login != 'free-autonomy-harness-bot[bot]'", condition)


class ParentClosureTest(unittest.TestCase):
    """A4 FSM-интеграция: после закрытия issue publish синхронизирует родителя.

    Мок ставится на scripts.subissues.sync_parent_closure: publish/run
    импортирует его лениво внутри функции, поэтому патч модуля виден.
    """

    def _core(self) -> mock.Mock:
        core = mock.Mock()
        core.get_issue.return_value = {
            "number": 9,
            "title": "[sandbox] test",
            "labels": [{"name": "harness:active"}, {"name": "target:sandbox"}],
        }
        return core

    def _publish_state_only(self, core: mock.Mock) -> int:
        """Публикация по образцу test_state_only_final_without_pr_closes_issue."""
        args = SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=9, run_id="123"
        )
        env = {
            "ISSUE_REPO": "o/core",
            "TARGET_REPO": "free-autonomy-harness/harness-sandbox",
            "TARGET_TOKEN": "target-token",
            "CORE_TOKEN": "core-token",
        }
        target = mock.Mock()
        target.get.return_value = {"status": "ahead"}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(publish_run, "GitHub", side_effect=[core, target]),
            mock.patch.object(
                publish_run,
                "load_meta",
                return_value={"base_sha": "a" * 40, "route": "test"},
            ),
            mock.patch.object(publish_run, "validate_meta"),
            mock.patch.object(publish_run, "load_patch", return_value=Path("patch.diff")),
            mock.patch.object(publish_run, "clone_target"),
            mock.patch.object(publish_run, "apply_patch"),
            mock.patch.object(
                publish_run,
                "take_state",
                return_value={"iteration": 1, "finished": True, "plan": []},
            ),
            mock.patch.object(publish_run, "has_staged_changes", return_value=False),
            mock.patch.object(publish_run, "verify_in_copy", return_value={"ok": True, "checks": []}),
            mock.patch.object(publish_run, "find_open_pr", return_value=None),
            mock.patch.object(publish_run, "post_state"),
            mock.patch.object(publish_run, "upsert_progress"),
        ):
            return publish_run.publish(args)

    def test_state_only_close_syncs_parent_closure(self) -> None:
        core = self._core()
        with mock.patch("scripts.subissues.sync_parent_closure") as sync_parent:
            self.assertEqual(self._publish_state_only(core), 0)
        core.close_issue.assert_called_once_with("o/core", 9)
        sync_parent.assert_called_once_with(core, "o/core", 9)

    def test_sync_parent_closure_error_does_not_fail_publish(self) -> None:
        core = self._core()
        with mock.patch(
            "scripts.subissues.sync_parent_closure",
            side_effect=HarnessError("sub_issues API unavailable"),
        ):
            self.assertEqual(self._publish_state_only(core), 0)
        # Закрытие и метки прошли как обычно: ошибка sync на них не влияет.
        core.close_issue.assert_called_once_with("o/core", 9)
        core.add_labels.assert_any_call("o/core", 9, ["harness:done"])
        failed_calls = [
            call
            for call in core.add_labels.call_args_list
            if call.args[2] == ["harness:failed"]
        ]
        self.assertEqual(failed_calls, [])

    def test_record_success_syncs_parent_closure(self) -> None:
        # Вторая точка интеграции: обычное закрытие после merge (record_success).
        core = mock.Mock()
        core.issue_comments.return_value = []
        core.get_issue.return_value = {"number": 9, "labels": []}
        with mock.patch("scripts.subissues.sync_parent_closure") as sync_parent:
            publish_run.record_success(
                core,
                "o/core",
                9,
                pr={"number": 5, "html_url": "https://example.invalid/pr/5"},
                route="test",
                files=["app.py"],
                verify_report={"checks": [{"name": "unit", "ok": True}]},
            )
        core.close_issue.assert_called_once_with("o/core", 9)
        sync_parent.assert_called_once_with(core, "o/core", 9)


class BaseMergedIntoTest(unittest.TestCase):
    """base_merged_into: squash merge не должен считаться «код потерян»."""

    def _api(self, compare_status: str, base_tree: str, main_tree: str) -> mock.Mock:
        api = mock.Mock()

        def get(path: str):
            if path.startswith("/repos/o/r/compare/"):
                return {"status": compare_status}
            if path.endswith("/commits/base"):
                return {"commit": {"tree": {"sha": base_tree}}}
            if path.endswith("/commits/main"):
                return {"commit": {"tree": {"sha": main_tree}}}
            raise AssertionError(path)

        api.get.side_effect = get
        return api

    def test_ahead_and_identical(self) -> None:
        self.assertTrue(publish_run.base_merged_into(self._api("ahead", "t1", "t2"), "o/r", "base", "main"))
        self.assertTrue(publish_run.base_merged_into(self._api("identical", "t1", "t2"), "o/r", "base", "main"))

    def test_diverged_but_same_tree_counts_as_merged(self) -> None:
        """Squash merge: история diverged, дерево base уже в main.

        Живой случай lab issue-16: PR #7 смержен squash'ом (merge sha
        5711c924af), compare e7d4153...main = diverged, деревья равны
        (c0c08100d909) — повторный publish должен закрывать issue, а не
        открывать пустой PR.
        """
        api = self._api("diverged", "same-tree", "same-tree")
        self.assertTrue(publish_run.base_merged_into(api, "o/r", "base", "main"))

    def test_diverged_with_different_tree_is_not_merged(self) -> None:
        api = self._api("diverged", "t1", "t2")
        self.assertFalse(publish_run.base_merged_into(api, "o/r", "base", "main"))

    def test_compare_error_falls_back_to_trees(self) -> None:
        api = mock.Mock()

        def get(path: str):
            if path.startswith("/repos/o/r/compare/"):
                raise GitHubError(500, "down", path)
            if path.endswith("/commits/base"):
                return {"commit": {"tree": {"sha": "same"}}}
            return {"commit": {"tree": {"sha": "same"}}}

        api.get.side_effect = get
        self.assertTrue(publish_run.base_merged_into(api, "o/r", "base", "main"))

    def test_all_apis_down_is_not_merged(self) -> None:
        api = mock.Mock()
        api.get.side_effect = GitHubError(500, "down", "url")
        self.assertFalse(publish_run.base_merged_into(api, "o/r", "base", "main"))


if __name__ == "__main__":
    unittest.main()
