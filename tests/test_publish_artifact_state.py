"""Live bug 2026-12-28: publish читает harness-state.json из корня артефакта.

fah-work исключил harness-state.json из patch.diff, поэтому take_state()
возвращал None, state_finished(None) -> False, и premerge gate блокировал
merge (finished is not true). Fallback: если state нет в патче, publish
читает harness-state.json из корня артефакта (рядом с meta.json/patch.diff).
State из патча сохраняет приоритет (обратная совместимость).
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from publish import run as publish_run

HEAD = "b" * 40
BASE = "a" * 40


def _pr(*, ref: str = "harness/issue-9-123") -> dict:
    return {
        "number": 11,
        "html_url": "https://github.com/o/t/pull/11",
        "state": "open",
        "head": {"sha": HEAD, "ref": ref},
    }


class PublishArtifactStateTest(unittest.TestCase):
    """Сквозной publish в стиле существующих fake-harness тестов."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.artifact = Path(self._tmp.name) / "artifact"
        self.artifact.mkdir()

    def _write_artifact_state(self, state: dict) -> None:
        (self.artifact / "harness-state.json").write_text(
            json.dumps(state), encoding="utf-8"
        )

    def run_publish(
        self,
        *,
        patch_state: dict | None = None,
        artifact_state: dict | None = None,
        artifact_state_raw: str | None = None,
    ):
        if artifact_state is not None:
            self._write_artifact_state(artifact_state)
        if artifact_state_raw is not None:
            (self.artifact / "harness-state.json").write_text(
                artifact_state_raw, encoding="utf-8"
            )
        core = mock.Mock()
        target = mock.Mock()
        core.get_issue.return_value = {
            "number": 9,
            "title": "[sandbox] task",
            "body": "",
            "labels": [
                {"name": "harness:active"},
                {"name": "target:sandbox"},
            ],
        }
        core.issue_comments.return_value = []
        core.get_variable.return_value = "0"
        args = SimpleNamespace(
            artifact_dir=str(self.artifact), target="sandbox", issue=9, run_id="123"
        )
        env = {
            "ISSUE_REPO": "o/core",
            "TARGET_REPO": "free-autonomy-harness/harness-sandbox",
            "TARGET_TOKEN": "target-token",
            "CORE_TOKEN": "core-token",
        }
        state_present = patch_state is not None or artifact_state is not None
        pr = _pr(
            ref="harness/issue-9-continue" if state_present else "harness/issue-9-123"
        )
        target.get_pull.return_value = dict(pr)
        passed_gate_inputs: dict = {}
        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            stack.enter_context(
                mock.patch.object(publish_run, "GitHub", side_effect=[core, target])
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_meta",
                    return_value={"base_sha": BASE, "route": "test", "status": "success"},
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
                    },
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "clone_target"))
            stack.enter_context(mock.patch.object(publish_run, "apply_patch"))
            stack.enter_context(
                mock.patch.object(publish_run, "take_state", return_value=patch_state)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "has_staged_changes", return_value=True
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "verify_in_copy",
                    return_value={
                        "ok": True,
                        "checks": [
                            {"name": "harness/verify", "ok": True},
                        ],
                    },
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "load_rules", return_value={})
            )
            guard_report = {
                "ok": True,
                "violations": [],
                "requires_approval": False,
                "approval_paths": [],
                "files": ["src/App.tsx"],
            }
            if patch_state is not None:
                guard_report = dict(guard_report, files=[])
            stack.enter_context(
                mock.patch.object(
                    publish_run, "guard_check", return_value=guard_report
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "find_open_pr", return_value=None)
            )
            stack.enter_context(mock.patch.object(publish_run, "commit_all"))
            stack.enter_context(
                mock.patch.object(publish_run, "head_sha", return_value=HEAD)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "push_branch", return_value=HEAD)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "create_pr", return_value=dict(pr))
            )
            stack.enter_context(
                mock.patch.object(publish_run, "pr_body", return_value="body")
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "ensure_base_updated", return_value=(HEAD, dict(pr))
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
                    publish_run, "fetch_pull_changed_files",
                    return_value=["src/App.tsx"],
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "wait_for_checks", return_value=(True, "ok")
                )
            )

            def collect(*args_: object, **kwargs: object) -> dict:
                passed_gate_inputs.update(kwargs)
                passed_gate_inputs["head_sha"] = kwargs.get("head_sha") or HEAD
                passed_gate_inputs["checks"] = [
                    {"name": "harness/verify", "ok": True},
                ]
                passed_gate_inputs["native_tests"] = []
                passed_gate_inputs["review_success"] = True
                passed_gate_inputs["require_native_ci"] = False
                passed_gate_inputs["require_external"] = False
                return dict(passed_gate_inputs)

            stack.enter_context(
                mock.patch.object(
                    publish_run, "collect_premerge_inputs", side_effect=collect
                )
            )
            merge_pr = stack.enter_context(
                mock.patch.object(
                    publish_run, "merge_pr", return_value={"sha": "c" * 40}
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "wait_for_ref", return_value=True)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "post_merge_verify",
                    return_value={"ok": True, "checks": []},
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "post_state"))
            stack.enter_context(mock.patch.object(publish_run, "upsert_progress"))
            stack.enter_context(mock.patch.object(publish_run, "reset_failures"))
            stack.enter_context(mock.patch.object(publish_run, "run_deployment_gate",
                                                  return_value={"state": "skipped"}))
            success = stack.enter_context(
                mock.patch.object(publish_run, "record_success")
            )
            failure = stack.enter_context(
                mock.patch.object(publish_run, "record_failure", return_value=1)
            )
            with mock.patch.object(publish_run, "log"):
                code = publish_run.publish(args)
        return SimpleNamespace(
            code=code,
            gate_inputs=passed_gate_inputs,
            merge_pr=merge_pr,
            success=success,
            failure=failure,
            core=core,
        )

    def test_artifact_state_finished_true_unblocks_premerge_gate(self) -> None:
        # Live bug: state исключён из patch.diff, но есть в корне артефакта.
        out = self.run_publish(
            artifact_state={"iteration": 2, "finished": True, "plan": []}
        )
        self.assertEqual(out.code, 0)
        self.assertIs(out.gate_inputs.get("finished"), True)
        out.merge_pr.assert_called_once()
        out.failure.assert_not_called()
        out.success.assert_called_once()

    def test_missing_artifact_state_stays_fail_closed(self) -> None:
        out = self.run_publish()
        self.assertEqual(out.code, 1)
        self.assertIs(out.gate_inputs.get("finished"), False)
        out.merge_pr.assert_not_called()
        out.failure.assert_called_once()
        self.assertIn("finished is not true", out.failure.call_args.args[3])

    def test_invalid_artifact_state_is_harness_error(self) -> None:
        out = self.run_publish(artifact_state_raw="{broken")
        self.assertEqual(out.code, 1)
        out.merge_pr.assert_not_called()
        out.failure.assert_called_once()
        self.assertIn("invalid harness-state.json", out.failure.call_args.args[3])

    def test_patch_embedded_state_wins_over_artifact_state(self) -> None:
        out = self.run_publish(
            patch_state={"iteration": 2, "finished": True, "plan": []},
            artifact_state={"iteration": 3, "finished": False, "plan": []},
        )
        self.assertEqual(out.code, 0)
        self.assertIs(out.gate_inputs.get("finished"), True)
        out.merge_pr.assert_called_once()


if __name__ == "__main__":
    unittest.main()
