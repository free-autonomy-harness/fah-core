"""Operator trigger ``core / give-up`` (#200 slice 1): reachability + actor gate.

До этого среза ``give_up_issue`` вызывался только из ``record_stagnation`` —
доверенного ручного пути не существовало. Здесь фиксируется контракт нового
workflow: только main, только ``HARNESS_OPERATOR``, inputs issue+reason, и
CLI ``scripts/give_up.py`` гейтит повторно до создания GitHub клиента.
"""
from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows" / "give-up.yml"

from scripts import give_up  # noqa: E402
from publish import run as publish_run  # noqa: E402
from scripts.common import GIVE_UP_LABEL  # noqa: E402


class GiveUpWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.doc = yaml.safe_load(WF.read_text(encoding="utf-8"))
        self.on = self.doc.get("on", self.doc.get(True, {}))
        self.job = self.doc["jobs"]["give-up"]
        self.steps = self.job["steps"]

    def _step(self, name: str) -> dict:
        return next(s for s in self.steps if s.get("name") == name)

    def test_only_workflow_dispatch_with_issue_and_reason(self) -> None:
        self.assertEqual(set(self.on), {"workflow_dispatch"})
        inputs = self.on["workflow_dispatch"]["inputs"]
        self.assertTrue(inputs["issue"]["required"])
        self.assertTrue(inputs["reason"]["required"])
        self.assertIn("expected_head_sha", inputs)

    def test_job_if_ref_main_and_actor_gate(self) -> None:
        job_if = str(self.job["if"])
        self.assertIn("github.ref == 'refs/heads/main'", job_if)
        self.assertIn("vars.HARNESS_OPERATOR != ''", job_if)
        self.assertIn("github.actor == vars.HARNESS_OPERATOR", job_if)

    def test_actor_gate_is_first_step_before_checkout_and_token(self) -> None:
        first = self.steps[0]
        self.assertEqual(first.get("name"), "Actor gate")
        self.assertEqual(first["env"]["ACTOR"], "${{ github.actor }}")
        self.assertEqual(first["env"]["HARNESS_OPERATOR"], "${{ vars.HARNESS_OPERATOR }}")
        self.assertIn('[ -z "$HARNESS_OPERATOR" ]', first["run"])
        self.assertIn('[ "$ACTOR" != "$HARNESS_OPERATOR" ]', first["run"])
        names = [str(s.get("name") or s.get("uses") or "") for s in self.steps]
        gate_idx = names.index("Actor gate")
        checkout_idx = next(i for i, s in enumerate(self.steps) if "uses" in s and "checkout" in s["uses"])
        token_idx = next(i for i, s in enumerate(self.steps) if "create-github-app-token" in str(s.get("uses", "")))
        self.assertLess(gate_idx, checkout_idx)
        self.assertLess(gate_idx, token_idx)

    def test_checkout_is_main_and_pin_checked_with_git(self) -> None:
        checkout = next(s for s in self.steps if "checkout" in str(s.get("uses", "")))
        self.assertEqual(checkout["with"]["ref"], "main")
        pin = self._step("Head pin gate")
        self.assertIn("git rev-parse HEAD", pin["run"])
        self.assertIn("EXPECTED_HEAD_SHA", pin["run"])

    def test_no_input_interpolation_in_run_scripts(self) -> None:
        for step in self.steps:
            self.assertNotIn("${{ inputs.", str(step.get("run") or ""), step.get("name"))

    def test_final_step_calls_give_up_cli_via_env(self) -> None:
        step = self._step("Give up issue")
        self.assertIn("scripts/give_up.py", step["run"])
        self.assertEqual(step["env"]["GIVE_UP_ISSUE"], "${{ inputs.issue }}")
        self.assertEqual(step["env"]["GIVE_UP_REASON"], "${{ inputs.reason }}")
        self.assertEqual(step["env"]["HARNESS_OPERATOR"], "${{ vars.HARNESS_OPERATOR }}")
        self.assertNotIn("${{ inputs.", step["run"])

    def test_token_scoped_to_this_repo(self) -> None:
        token = next(s for s in self.steps if "create-github-app-token" in str(s.get("uses", "")))
        self.assertEqual(
            token["with"]["repositories"], "${{ github.event.repository.name }}"
        )


class GiveUpCliGateTest(unittest.TestCase):
    def test_operator_allowed_exact_match_only(self) -> None:
        self.assertTrue(give_up.operator_allowed("alice", "alice"))
        self.assertTrue(give_up.operator_allowed(" alice ", "alice"))
        self.assertFalse(give_up.operator_allowed("mallory", "alice"))
        self.assertFalse(give_up.operator_allowed("alice", ""))
        self.assertFalse(give_up.operator_allowed("", "alice"))
        self.assertFalse(give_up.operator_allowed(None, "alice"))
        self.assertFalse(give_up.operator_allowed("alice", None))

    def test_validate_head_pin(self) -> None:
        sha = "a" * 40
        give_up.validate_head_pin("", None)
        give_up.validate_head_pin(None, "whatever")
        give_up.validate_head_pin(sha, sha)
        with self.assertRaises(ValueError):
            give_up.validate_head_pin(sha, "b" * 40)
        with self.assertRaises(ValueError):
            give_up.validate_head_pin("ABC", sha)
        with self.assertRaises(ValueError):
            give_up.validate_head_pin("A" * 40, sha)

    def test_main_denies_non_operator_before_github_client(self) -> None:
        with mock.patch.object(give_up, "GitHub") as github_cls:
            code = give_up.main([
                "--issue", "9", "--reason", "stop",
                "--actor", "mallory", "--operator", "alice",
            ])
        self.assertEqual(code, 2)
        github_cls.assert_not_called()

    def test_main_denies_empty_operator_var(self) -> None:
        with mock.patch.dict(os.environ, {"HARNESS_OPERATOR": ""}, clear=False):
            with mock.patch.object(give_up, "GitHub") as github_cls:
                code = give_up.main([
                    "--issue", "9", "--reason", "stop",
                    "--actor", "alice", "--operator", "",
                ])
        self.assertEqual(code, 2)
        github_cls.assert_not_called()

    def test_main_rejects_blank_reason_and_bad_issue_before_client(self) -> None:
        with mock.patch.object(give_up, "GitHub") as github_cls:
            self.assertEqual(give_up.main([
                "--issue", "9", "--reason", "  ",
                "--actor", "alice", "--operator", "alice",
            ]), 2)
            self.assertEqual(give_up.main([
                "--issue", "0", "--reason", "stop",
                "--actor", "alice", "--operator", "alice",
            ]), 2)
            self.assertEqual(give_up.main([
                "--issue", "x", "--reason", "stop",
                "--actor", "alice", "--operator", "alice",
            ]), 2)
        github_cls.assert_not_called()

    def test_main_idempotent_when_give_up_already_set(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = {
            "number": 9,
            "labels": [{"name": GIVE_UP_LABEL}],
        }
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/core"}, clear=True),
            mock.patch.object(give_up, "GitHub", return_value=api),
            mock.patch.object(publish_run, "upsert_progress") as progress,
            mock.patch.object(publish_run, "release_slot_lease"),
        ):
            code = give_up.main([
                "--issue", "9", "--reason", "stop again",
                "--actor", "alice", "--operator", "alice",
            ])
        self.assertEqual(code, 0)
        api.comment.assert_not_called()
        api.add_labels.assert_not_called()
        progress.assert_not_called()

    def test_main_fails_when_label_not_confirmed_after_call(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = {"number": 9, "labels": []}
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/core"}, clear=True),
            mock.patch.object(give_up, "GitHub", return_value=api),
            mock.patch.object(give_up, "give_up_issue", return_value=1),
        ):
            code = give_up.main([
                "--issue", "9", "--reason", "stop",
                "--actor", "alice", "--operator", "alice",
            ])
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
