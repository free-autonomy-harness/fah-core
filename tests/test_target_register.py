"""Авторегистрация target после `triage create_repo` (issue #88).

Поток: repo-new создаёт репозиторий → dispatch запускает target-register
(PR с `targets/<alias>.yml`) и выставляет variable-мост
`HARNESS_TARGET_<ALIAS>` (JSON манифеста). load_target читает файл первым,
мост — только если файла ещё нет; офлайн-вызовы без bridge в сеть не ходят.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import common, dispatch  # noqa: E402
from scripts.common import GitHubError, HarnessError, load_target  # noqa: E402

WORKFLOW = ROOT / ".github" / "workflows" / "target-register.yml"

BRIDGE_MANIFEST = {
    "alias": "notes",
    "repo": "o/harness-notes",
    "branch": "main",
    "mode": "app",
    "verify": [],
    "auto_labels": ["allow-tests"],
    "require_external_verify": True,
    "require_native_ci": False,
}


class TargetVariableNameTest(unittest.TestCase):
    def test_dashes_become_underscores_and_upper(self) -> None:
        self.assertEqual(
            common.target_variable_name("my-project"), "HARNESS_TARGET_MY_PROJECT"
        )
        self.assertEqual(common.target_variable_name("notes"), "HARNESS_TARGET_NOTES")
        self.assertEqual(common.target_variable_name("a_b"), "HARNESS_TARGET_A_B")


class TargetRegisterWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = WORKFLOW.read_text(encoding="utf-8")
        import yaml

        self.data = yaml.safe_load(self.text)

    def test_workflow_exists_with_dispatch_inputs(self) -> None:
        on = self.data.get("on")
        if on is None:  # PyYAML 1.1 парсит `on` как True
            on = self.data.get(True)
        inputs = on["workflow_dispatch"]["inputs"]
        for name in ("alias", "repo", "branch", "issue"):
            self.assertIn(name, inputs)
        self.assertEqual(inputs["branch"]["default"], "main")

    def test_permissions_allow_manifest_pr_and_issue_comment(self) -> None:
        permissions = self.data["permissions"]
        self.assertEqual(permissions["contents"], "write")
        self.assertEqual(permissions["pull-requests"], "write")
        self.assertEqual(permissions["issues"], "write")

    def test_writes_manifest_branch_and_variable_bridge(self) -> None:
        self.assertIn("targets/$ALIAS.yml", self.text)
        self.assertIn("harness/target-register/$ALIAS", self.text)
        self.assertIn("HARNESS_TARGET_", self.text)
        self.assertIn("gh pr create", self.text)

    def test_existing_pr_is_refreshed_and_automation_is_requested(self) -> None:
        self.assertIn("gh pr edit", self.text)
        self.assertNotIn("if: steps.manifest.outputs.changed == 'true'", self.text)
        self.assertNotIn("Closes https://github.com/$GITHUB_REPOSITORY/issues/$ISSUE", self.text)
        self.assertIn("registration-only", self.text)
        self.assertIn("НЕ закрывает issue", self.text)
        self.assertIn('os.environ["VERIFY_REPO"], "meta-review"', self.text)
        self.assertIn('os.environ["MANAGE_REPO"], "kernel-merge"', self.text)
        self.assertIn("fah-verify,fah-manage-settings", self.text)

    def test_new_target_manifest_requires_external_verify(self) -> None:
        self.assertIn('"require_external_verify": True', self.text)
        self.assertNotIn('"require_external_verify": False', self.text)

    def test_new_target_manifest_does_not_require_native_ci_before_scaffold(self) -> None:
        self.assertIn('"require_native_ci": False', self.text)


class LoadTargetBridgeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def _load(self, alias: str, bridge=None) -> dict:
        with mock.patch.object(common, "TARGETS_DIR", self.root):
            return load_target(alias, bridge=bridge)

    def test_file_wins_over_bridge(self) -> None:
        (self.root / "notes.yml").write_text(
            "repo: o/from-file\nbranch: main\n", encoding="utf-8"
        )

        def bridge(name: str) -> str:  # pragma: no cover - не должен вызываться
            raise AssertionError(f"bridge must not be called ({name})")

        manifest = self._load("notes", bridge)
        self.assertEqual(manifest["repo"], "o/from-file")

    def test_bridge_resolves_when_file_missing(self) -> None:
        calls: list[str] = []

        def bridge(name: str) -> str:
            calls.append(name)
            return json.dumps(BRIDGE_MANIFEST)

        manifest = self._load("notes", bridge)
        self.assertEqual(calls, ["HARNESS_TARGET_NOTES"])
        self.assertEqual(manifest["alias"], "notes")
        self.assertEqual(manifest["repo"], "o/harness-notes")
        self.assertEqual(manifest["mode"], "app")
        self.assertEqual(manifest["verify"], [])
        self.assertEqual(manifest["auto_labels"], ["allow-tests"])
        self.assertFalse(manifest["require_native_ci"])  # до первого bootstrap PR native CI ещё нет
        self.assertTrue(manifest["require_external_verify"])

    def test_empty_variable_raises_harness_error(self) -> None:
        with self.assertRaises(HarnessError) as ctx:
            self._load("notes", lambda name: None)
        self.assertIn("HARNESS_TARGET_NOTES", str(ctx.exception))

    def test_invalid_json_raises_harness_error(self) -> None:
        with self.assertRaises(HarnessError) as ctx:
            self._load("notes", lambda name: "{not json")
        self.assertIn("invalid JSON", str(ctx.exception))

    def test_bridge_manifest_validated_like_yaml(self) -> None:
        with self.assertRaises(HarnessError) as ctx:
            self._load("notes", lambda name: json.dumps({"branch": "main"}))
        self.assertIn("missing repo", str(ctx.exception))
        with self.assertRaises(HarnessError) as ctx:
            self._load("notes", lambda name: json.dumps(
                {"repo": "no-slash", "branch": "main"}
            ))
        self.assertIn("owner/name", str(ctx.exception))

    def test_no_bridge_missing_file_keeps_previous_behaviour(self) -> None:
        with self.assertRaises(HarnessError) as ctx:
            self._load("notes")
        self.assertIn("not found", str(ctx.exception))
        self.assertIn("notes", str(ctx.exception))


class NewTargetManifestTest(unittest.TestCase):
    def test_minimal_vite_template(self) -> None:
        manifest = dispatch.new_target_manifest("notes", "o/harness-notes")
        self.assertEqual(manifest["alias"], "notes")
        self.assertEqual(manifest["repo"], "o/harness-notes")
        self.assertEqual(manifest["branch"], "main")
        self.assertEqual(manifest["mode"], "app")
        self.assertEqual(manifest["verify"], [])
        self.assertEqual(manifest["auto_labels"], ["allow-tests"])
        # Мост нового target'а не слабее файла манифеста (target-register.yml).
        self.assertTrue(manifest["require_external_verify"])


class TriageRegistersTargetTest(unittest.TestCase):
    def setUp(self) -> None:
        self.api = mock.MagicMock()
        self.api.list_issues.return_value = []
        self.api.default_branch.return_value = "main"
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "2",
        }.get(name)
        self.decision = {
            "action": "create_repo",
            "target": "",
            "repo_name": "harness-notes",
            "labels": ["allow-deps"],
        }
        # repo-new асинхронен: до dispatch репо ещё нет (404), после — появился.
        self.api.get_repo.side_effect = [
            GitHubError(404, "Not Found", "u"),
            {"default_branch": "main"},
        ]
        self.env = mock.patch.dict(
            os.environ, {"HARNESS_MANAGE_REPO": "o/fah-manage-settings"}
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def _confirmed_marker(self) -> tuple[dict, dict]:
        marker = {
            "state": "pending", "repo": "o/harness-notes", "attempts": 1,
            "at": dispatch.utcnow(), "run_id": 881,
        }
        confirmed = {
            "kind": "success", "run_id": 881, "run_url": "",
            "detail": "bootstrap-result подтверждён",
        }
        return marker, confirmed

    def test_dispatch_variable_label_no_clarify(self) -> None:
        first = dispatch._triage_create_repo(
            self.api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )
        self.assertIs(first, dispatch.TRIAGE_DEFERRED)
        marker, confirmed = self._confirmed_marker()
        with mock.patch.object(dispatch, "_repo_create_marker", return_value=marker), \
             mock.patch.object(dispatch, "_repo_new_attempt_state", return_value=confirmed):
            alias = dispatch._triage_create_repo(
                self.api, "o/core", 7, self.decision, "LLM",
                issue_body="template: vite\nЗадача.",
            )
        self.assertEqual(alias, "harness-notes")

        workflows = {
            call.args[1]: call for call in self.api.dispatch_workflow.call_args_list
        }
        self.assertIn("repo-new.yml", workflows)
        self.assertIn(dispatch.TARGET_REGISTER_WORKFLOW, workflows)
        register = workflows[dispatch.TARGET_REGISTER_WORKFLOW]
        self.assertEqual(register.args[0], "o/core")
        self.assertEqual(register.args[2], "main")
        self.assertEqual(
            register.args[3],
            {"alias": "harness-notes", "repo": "o/harness-notes", "branch": "main", "issue": 7},
        )

        self.api.set_variable.assert_called_once()
        repo, name, value = self.api.set_variable.call_args.args
        self.assertEqual((repo, name), ("o/core", "HARNESS_TARGET_HARNESS_NOTES"))
        self.assertEqual(json.loads(value)["repo"], "o/harness-notes")

        self.api.add_labels.assert_any_call(
            "o/core", 7, ["target:harness-notes", "allow-deps"]
        )
        bodies = [call.args[2] for call in self.api.comment.call_args_list]
        self.assertFalse(any("triage — нужен оператор" in body for body in bodies))

    def test_register_failure_is_not_masked_by_variable_bridge(self) -> None:
        # Ошибка target-register не подавляется: bridge не ставится, target-лейбл
        # не выдаётся, issue остаётся в очереди для идемпотентного повтора.
        self.api.dispatch_workflow.side_effect = [
            None,
            HarnessError("no permission"),
        ]
        first = dispatch._triage_create_repo(
            self.api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )
        self.assertIs(first, dispatch.TRIAGE_DEFERRED)
        marker, confirmed = self._confirmed_marker()
        with mock.patch.object(dispatch, "_repo_create_marker", return_value=marker), \
             mock.patch.object(dispatch, "_repo_new_attempt_state", return_value=confirmed):
            result = dispatch._triage_create_repo(
                self.api, "o/core", 7, self.decision, "LLM",
                issue_body="template: vite\nЗадача.",
            )
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.api.set_variable.assert_not_called()
        added = [label for call in self.api.add_labels.call_args_list for label in call.args[2]]
        self.assertNotIn("target:harness-notes", added)
        bodies = [call.args[2] for call in self.api.comment.call_args_list]
        self.assertFalse(any("triage — нужен оператор" in body for body in bodies))
        self.assertTrue(any("target-register" in body for body in bodies), bodies)


class TargetRepoReadyTest(unittest.TestCase):
    def test_existing_repo_is_ready(self) -> None:
        api = mock.MagicMock()
        api.get_repo.return_value = {"default_branch": "main"}
        self.assertTrue(dispatch.target_repo_ready(api, {"repo": "o/harness-notes"}))

    def test_404_means_repo_not_created_yet(self) -> None:
        api = mock.MagicMock()
        api.get_repo.side_effect = GitHubError(404, "Not Found")
        self.assertFalse(dispatch.target_repo_ready(api, {"repo": "o/harness-notes"}))

    def test_other_errors_propagate(self) -> None:
        api = mock.MagicMock()
        api.get_repo.side_effect = GitHubError(500, "boom")
        with self.assertRaises(GitHubError):
            dispatch.target_repo_ready(api, {"repo": "o/harness-notes"})


if __name__ == "__main__":
    unittest.main()
