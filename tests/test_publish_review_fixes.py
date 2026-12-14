"""Регрессии по второму ревью publish/run: partial, continue-PR, лимит итераций."""
from __future__ import annotations

import os
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from publish import run as publish_run
from scripts.common import HarnessError

TARGET_REPO = "free-autonomy-harness/harness-sandbox"


class PublishReviewFixTest(unittest.TestCase):
    def _run(
        self,
        *,
        state: dict | None = None,
        meta: dict | None = None,
        existing_pr: dict | None = None,
        branch_sha: str = "b" * 40,
        create_pr_result: dict | None = None,
        merge_sha: str = "c" * 40,
        progress_events: list | None = None,
        success_result: bool = True,
        target_main_status: str = "behind",
    ) -> tuple[int, dict]:
        core = mock.Mock()
        target = mock.Mock()
        core.get_issue.return_value = {
            "number": 9,
            "title": "[sandbox] test",
            "body": "",
            "labels": [{"name": "harness:continue"}, {"name": "target:sandbox"}],
        }
        core.get_variable.return_value = "false"
        core.issue_comments.return_value = []
        target.get.return_value = {"status": target_main_status}
        target.branch_sha.return_value = branch_sha
        pr = existing_pr or {"number": 10, "head": {"sha": "b" * 40}, "html_url": "u"}
        target.create_pull.return_value = create_pr_result or pr
        args = SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=9, run_id="123"
        )
        env = {
            "ISSUE_REPO": "o/core",
            "TARGET_REPO": TARGET_REPO,
            "TARGET_TOKEN": "target-token",
            "CORE_TOKEN": "core-token",
        }
        events = progress_events if progress_events is not None else []
        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            stack.enter_context(
                mock.patch.object(
                    publish_run, "GitHub", side_effect=[core, target, mock.Mock()]
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_target",
                    return_value={"repo": TARGET_REPO, "branch": "main"},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_meta",
                    return_value={
                        "base_sha": "a" * 40,
                        "route": "test",
                        **(meta or {}),
                    },
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "validate_meta"))
            stack.enter_context(
                mock.patch.object(
                    publish_run, "load_patch", return_value=Path("patch.diff")
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "clone_target"))
            stack.enter_context(mock.patch.object(publish_run, "apply_patch"))
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "take_state",
                    return_value=state
                    if state is not None
                    else {"iteration": 1, "finished": True, "plan": []},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "has_staged_changes", return_value=False
                )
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
            verify = stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "verify_in_copy",
                    return_value={"ok": True, "checks": [{"name": "t", "ok": True}]},
                )
            )
            find_pr = stack.enter_context(
                mock.patch.object(
                    publish_run, "find_open_pr", return_value=existing_pr
                )
            )
            checkout = stack.enter_context(
                mock.patch.object(publish_run, "checkout_ref", return_value="b" * 40)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "wait_for_checks", return_value=(True, "ok")
                )
            )
            merge = stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "merge_pr",
                    side_effect=lambda *a, **k: (
                        events.append(("merge", a[2])) or {"sha": merge_sha}
                    ),
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "wait_for_ref", return_value=True)
            )
            post_merge = stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "post_merge_verify",
                    return_value={"ok": True, "checks": []},
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "run_deployment_gate")
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "deployment_preflight",
                    side_effect=lambda *a, **k: events.append(("preflight", a[2])),
                )
            )
            success = stack.enter_context(
                mock.patch.object(
                    publish_run, "record_success", return_value=success_result
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "post_state"))
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "upsert_progress",
                    side_effect=lambda *a, **k: events.append(("progress", k)),
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "changed_files", return_value=["x.py"])
            )
            limit = stack.enter_context(
                mock.patch.object(publish_run, "record_iteration_limit")
            )
            code = publish_run.publish(args)
        return code, {
            "core": core,
            "merge": merge,
            "verify": verify,
            "checkout": checkout,
            "find_pr": find_pr,
            "post_merge": post_merge,
            "success": success,
            "limit": limit,
            "events": events,
        }

    def test_partial_with_reused_pr_is_never_merged(self) -> None:
        code, mocks = self._run(
            state={"iteration": 2, "finished": True, "plan": []},
            meta={"status": "partial", "files": ["x.py"]},
            existing_pr={"number": 10, "head": {"sha": "b" * 40}},
        )
        self.assertEqual(code, 0)
        mocks["merge"].assert_not_called()

    def test_finished_over_iteration_limit_still_merges(self) -> None:
        code, mocks = self._run(
            state={"iteration": publish_run.MAX_ITERATIONS + 5, "finished": True, "plan": []},
            existing_pr={"number": 10, "head": {"sha": "b" * 40}},
        )
        self.assertEqual(code, 0)
        mocks["limit"].assert_not_called()
        mocks["merge"].assert_called_once()

    def test_closed_pr_is_reopened_from_accumulated_branch(self) -> None:
        code, mocks = self._run(
            state={"iteration": 2, "finished": True, "plan": [], "pr": "https://pr/1"},
            existing_pr=None,
            branch_sha="b" * 40,
            create_pr_result={"number": 11, "head": {"sha": "b" * 40}, "html_url": "u11"},
        )
        self.assertEqual(code, 0)
        mocks["merge"].assert_called_once()
        self.assertEqual(mocks["merge"].call_args.args[2], 11)

    def test_unrecoverable_closed_pr_is_not_success(self) -> None:
        code, mocks = self._run(
            state={"iteration": 2, "finished": True, "plan": [], "pr": "https://pr/1"},
            existing_pr=None,
            branch_sha="",
        )
        self.assertEqual(code, 1)
        mocks["merge"].assert_not_called()

    def test_closed_pr_whose_branch_is_already_merged_closes_issue(self) -> None:
        code, mocks = self._run(
            state={"iteration": 2, "finished": True, "plan": [], "pr": "https://pr/1"},
            existing_pr=None,
            branch_sha="b" * 40,
            target_main_status="ahead",
        )
        self.assertEqual(code, 0)
        mocks["merge"].assert_not_called()
        mocks["core"].close_issue.assert_called_once()

    def test_deployment_preflight_runs_before_merge(self) -> None:
        code, mocks = self._run(
            existing_pr={"number": 10, "head": {"sha": "b" * 40}},
        )
        self.assertEqual(code, 0)
        kinds = [kind for kind, _ in mocks["events"]]
        self.assertIn("preflight", kinds)
        self.assertIn("merge", kinds)
        self.assertLess(kinds.index("preflight"), kinds.index("merge"))

    def test_finalization_failure_is_not_success(self) -> None:
        code, _ = self._run(
            existing_pr={"number": 10, "head": {"sha": "b" * 40}},
            success_result=False,
        )
        self.assertEqual(code, 1)


class RecordFailureTest(unittest.TestCase):
    def _record(self, *, branch: str, pr: dict | None) -> tuple:
        core = mock.Mock()
        target = mock.Mock()
        with (
            mock.patch.object(publish_run, "close_pr") as close,
            mock.patch.object(publish_run, "upsert_progress"),
            mock.patch.object(publish_run, "increment_failure", return_value=1),
            mock.patch.object(publish_run, "set_status"),
        ):
            publish_run.record_failure(
                core, "o/core", 9, "boom",
                target_api=target, target_repo="o/t", pr=pr, branch=branch,
            )
        return close, core

    def test_continue_branch_pr_is_kept_open(self) -> None:
        close, core = self._record(
            branch="harness/issue-9-continue", pr={"number": 3}
        )
        close.assert_not_called()
        core.remove_label.assert_any_call("o/core", 9, "harness:needs-approval")

    def test_regular_branch_pr_is_closed(self) -> None:
        close, _ = self._record(branch="harness/issue-9-123", pr={"number": 3})
        close.assert_called_once_with(mock.ANY, "o/t", 3)


class FailureStageTest(unittest.TestCase):
    def test_stage_mapping(self) -> None:
        self.assertEqual(publish_run.failure_stage("live verify failed"), "deploy")
        self.assertEqual(publish_run.failure_stage("deployment run 1 finished"), "deploy")
        self.assertEqual(publish_run.failure_stage("post-merge verify failed: unit"), "verify")
        self.assertEqual(publish_run.failure_stage("native CI failed: unit"), "external")
        self.assertEqual(publish_run.failure_stage("checks failed: x"), "external")
        self.assertEqual(publish_run.failure_stage("merge failed after 3 attempts"), "merge")
        self.assertEqual(publish_run.failure_stage("guard failed: x"), "patch")


class WaitBudgetTest(unittest.TestCase):
    def test_each_wait_is_capped_by_remaining_budget(self) -> None:
        budget = publish_run.WaitBudget(100)
        self.assertEqual(budget.take(80), 80)
        self.assertEqual(budget.take(80), 20)
        self.assertEqual(budget.take(80), 1)
        self.assertEqual(budget.remaining, 0)


if __name__ == "__main__":
    unittest.main()
