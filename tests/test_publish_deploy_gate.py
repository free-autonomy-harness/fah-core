from __future__ import annotations

import os
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from publish import run as publish_run
from publish.deploy import DeploymentError, DeploymentTimeout


class PublishDeployGateTest(unittest.TestCase):
    """Граница revert: только подтверждённый сбой деплоя откатывает merge."""

    def run_publish(self, gate, *, post_merge=None):
        core = mock.Mock()
        target = mock.Mock()
        core.get_issue.return_value = {
            "number": 9,
            "title": "[sandbox] test",
            "body": "",
            "labels": [{"name": "harness:active"}, {"name": "target:sandbox"}],
        }
        core.issue_comments.return_value = []
        core.get_variable.return_value = "0"
        args = SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=9, run_id="123"
        )
        env = {
            "ISSUE_REPO": "o/core",
            "TARGET_REPO": "free-autonomy-harness/harness-sandbox",
            "TARGET_TOKEN": "target-token",
            "CORE_TOKEN": "core-token",
        }
        pr = {
            "number": 11,
            "html_url": "https://github.com/o/t/pull/11",
            "state": "open",
            "head": {"sha": "b" * 40, "ref": "harness/issue-9-123"},
        }
        target.get_pull.return_value = pr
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
            patch_file = mock.Mock()
            patch_file.stat.return_value.st_size = 12
            stack.enter_context(
                mock.patch.object(publish_run, "load_patch", return_value=patch_file)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_target",
                    return_value={
                        "repo": "free-autonomy-harness/harness-sandbox",
                        "branch": "main",
                        "alias": "sandbox",
                        "require_external_verify": False,
                        "require_native_ci": False,
                        "deployment": {"url": "https://o.github.io/harness-sandbox/"},
                    },
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "clone_target"))
            stack.enter_context(mock.patch.object(publish_run, "apply_patch"))
            stack.enter_context(
                mock.patch.object(publish_run, "take_state", return_value=None)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "verify_in_copy", return_value={"ok": True, "checks": []}
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "load_rules", return_value={}))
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
                mock.patch.object(publish_run, "find_open_pr", return_value=None)
            )
            stack.enter_context(mock.patch.object(publish_run, "commit_all"))
            stack.enter_context(
                mock.patch.object(publish_run, "head_sha", return_value="b" * 40)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "push_branch", return_value="b" * 40)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "create_pr", return_value=pr)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "ensure_base_updated", return_value=("b" * 40, pr)
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "set_status"))
            stack.enter_context(
                mock.patch.object(
                    publish_run, "changed_files", return_value=["src/App.tsx"]
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "select_review_mode", return_value="kernel"
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "dispatch_and_wait_meta_review",
                    return_value={"id": "88"},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "fetch_pull_changed_files",
                    return_value=["src/App.tsx"],
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "collect_premerge_inputs",
                    return_value={"head_sha": "b" * 40},
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "premerge_gate", return_value=(True, []))
            )
            stack.enter_context(
                mock.patch.object(publish_run, "wait_for_checks", return_value=(True, "ok"))
            )
            stack.enter_context(
                mock.patch.object(publish_run, "merge_pr", return_value={"sha": "c" * 40})
            )
            stack.enter_context(
                mock.patch.object(publish_run, "wait_for_ref", return_value=True)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "post_merge_verify",
                    return_value=post_merge or {"ok": True, "checks": []},
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "run_deployment_gate", side_effect=gate)
            )
            stack.enter_context(mock.patch.object(publish_run, "post_state"))
            stack.enter_context(mock.patch.object(publish_run, "upsert_progress"))
            success = stack.enter_context(mock.patch.object(publish_run, "record_success"))
            failure = stack.enter_context(
                mock.patch.object(publish_run, "record_failure", return_value=1)
            )
            revert = stack.enter_context(mock.patch.object(publish_run, "revert_merge"))
            result = publish_run.publish(args)
        return SimpleNamespace(
            result=result,
            core=core,
            success=success,
            failure=failure,
            revert=revert,
        )

    def test_timeout_does_not_revert_and_escalates(self) -> None:
        out = self.run_publish(DeploymentTimeout("deployment not confirmed"))
        self.assertEqual(out.result, 0)
        out.revert.assert_not_called()
        out.failure.assert_not_called()
        out.success.assert_not_called()
        out.core.add_labels.assert_any_call("o/core", 9, ["harness:needs-approval"])

    def test_bookkeeping_error_does_not_revert(self) -> None:
        out = self.run_publish(RuntimeError("progress boom"))
        self.assertEqual(out.result, 0)
        out.revert.assert_not_called()
        out.failure.assert_not_called()
        out.core.add_labels.assert_any_call("o/core", 9, ["harness:needs-approval"])

    def test_deploy_failure_reverts(self) -> None:
        out = self.run_publish(DeploymentError("deployment run 5 finished: failure"))
        self.assertEqual(out.result, 1)
        out.revert.assert_called_once()
        out.failure.assert_called_once()
        out.success.assert_not_called()

    def test_post_merge_verify_failure_still_reverts(self) -> None:
        out = self.run_publish(
            lambda **kwargs: {"state": "done"},
            post_merge={"ok": False, "checks": [{"name": "unit", "ok": False}]},
        )
        self.assertEqual(out.result, 1)
        out.revert.assert_called_once()
        out.failure.assert_called_once()


if __name__ == "__main__":
    unittest.main()
