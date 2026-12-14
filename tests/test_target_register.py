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

from scripts import common, dispatch, target_register  # noqa: E402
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
        # Манифест строит общий модуль scripts/target_register.py (workflow
        # делегирует ему), поэтому поведение проверяется на функции.
        self.assertIn("scripts/target_register.py ensure-target", self.text)
        self.assertTrue(
            dispatch.new_target_manifest("notes", "o/harness-notes")[
                "require_external_verify"
            ]
        )

    def test_new_target_manifest_does_not_require_native_ci_before_scaffold(self) -> None:
        self.assertFalse(
            dispatch.new_target_manifest("notes", "o/harness-notes")[
                "require_native_ci"
            ]
        )

    def test_register_job_is_dispatch_only(self) -> None:
        self.assertEqual(
            self.data["jobs"]["register"]["if"],
            "github.event_name == 'workflow_dispatch'",
        )

    def test_closed_registration_pr_triggers_cleanup(self) -> None:
        on = self.data.get("on")
        if on is None:  # PyYAML 1.1 парсит `on` как True
            on = self.data.get(True)
        self.assertEqual(on["pull_request"]["types"], ["closed"])
        cleanup = self.data["jobs"]["cleanup"]
        self.assertIn("github.event.pull_request.merged == true", str(cleanup["if"]))
        self.assertIn(
            "startsWith(github.event.pull_request.head.ref, 'harness/target-register/')",
            str(cleanup["if"]),
        )
        self.assertIn(
            "scripts/target_register.py cleanup", self.text
        )

    def test_push_to_main_triggers_reconcile(self) -> None:
        on = self.data.get("on")
        if on is None:
            on = self.data.get(True)
        self.assertEqual(on["push"]["branches"], ["main"])
        reconcile = self.data["jobs"]["reconcile"]
        self.assertEqual(reconcile["if"], "github.event_name == 'push'")
        self.assertIn("scripts/target_register.py reconcile", self.text)

    def test_bridge_is_not_republished_when_manifest_already_in_main(self) -> None:
        self.assertIn('git cat-file -e "origin/main:targets/$ALIAS.yml"', self.text)
        self.assertIn("bridge $name not needed", self.text)


class TargetRegisterCleanupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def _manifest(self, alias: str) -> None:
        (self.root / f"{alias}.yml").write_text(
            f"repo: o/{alias}\nbranch: main\n", encoding="utf-8"
        )

    def test_bridge_variables_filters_by_prefix(self) -> None:
        self.assertEqual(
            target_register.bridge_variables(
                ["HARNESS_TARGET_B", "OTHER", "HARNESS_TARGET_A", "HARNESS_TARGET_A"]
            ),
            ["HARNESS_TARGET_A", "HARNESS_TARGET_B"],
        )

    def test_stale_bridge_variables_only_migrated_aliases(self) -> None:
        names = ["HARNESS_TARGET_NOTES", "HARNESS_TARGET_LEGACY", "OTHER"]
        self.assertEqual(
            target_register.stale_bridge_variables(names, ["notes"]),
            ["HARNESS_TARGET_NOTES"],
        )

    def test_bridge_alias_parses_json(self) -> None:
        self.assertEqual(
            target_register.bridge_alias(json.dumps({"alias": "notes"})), "notes"
        )
        self.assertIsNone(target_register.bridge_alias(None))
        self.assertIsNone(target_register.bridge_alias(""))
        self.assertIsNone(target_register.bridge_alias("{not json"))
        self.assertIsNone(target_register.bridge_alias(json.dumps(["notes"])))
        self.assertIsNone(target_register.bridge_alias(json.dumps({"repo": "o/x"})))

    def test_reconcile_deletes_only_migrated_bridges(self) -> None:
        self._manifest("notes")
        api = mock.MagicMock()
        api.list_variables.return_value = [
            "HARNESS_TARGET_NOTES",
            "HARNESS_TARGET_LEGACY",
            "UNRELATED",
        ]
        api.get_variable.side_effect = lambda repo, name: {
            "HARNESS_TARGET_NOTES": json.dumps({"alias": "notes", "repo": "o/notes"}),
            "HARNESS_TARGET_LEGACY": json.dumps({"alias": "legacy", "repo": "o/legacy"}),
        }[name]

        report = target_register.reconcile(api, "o/core", self.root)

        api.delete_variable.assert_called_once_with("o/core", "HARNESS_TARGET_NOTES")
        self.assertEqual(report.deleted, ["HARNESS_TARGET_NOTES"])
        self.assertEqual(report.remaining, ["HARNESS_TARGET_LEGACY"])
        self.assertEqual(report.aliases, ["notes"])
        self.assertEqual(report.error, "")

    def test_reconcile_keeps_colliding_bridge_of_unmigrated_alias(self) -> None:
        # my-project.yml есть, но переменная MY_PROJECT принадлежит my_project.
        self._manifest("my-project")
        api = mock.MagicMock()
        api.list_variables.return_value = ["HARNESS_TARGET_MY_PROJECT"]
        api.get_variable.return_value = json.dumps({"alias": "my_project"})

        report = target_register.reconcile(api, "o/core", self.root)

        api.delete_variable.assert_not_called()
        self.assertEqual(report.remaining, ["HARNESS_TARGET_MY_PROJECT"])

    def test_reconcile_keeps_unreadable_bridge_value(self) -> None:
        self._manifest("notes")
        api = mock.MagicMock()
        api.list_variables.return_value = ["HARNESS_TARGET_NOTES"]
        api.get_variable.return_value = "{not json"

        report = target_register.reconcile(api, "o/core", self.root)

        api.delete_variable.assert_not_called()
        self.assertEqual(report.remaining, ["HARNESS_TARGET_NOTES"])

    def test_reconcile_list_error_is_logged_not_raised(self) -> None:
        api = mock.MagicMock()
        api.list_variables.side_effect = GitHubError(500, "boom", "u")

        report = target_register.reconcile(api, "o/core", self.root)

        self.assertIn("boom", report.error)
        api.delete_variable.assert_not_called()

    def test_reconcile_delete_error_keeps_variable(self) -> None:
        self._manifest("notes")
        api = mock.MagicMock()
        api.list_variables.return_value = ["HARNESS_TARGET_NOTES"]
        api.get_variable.return_value = json.dumps({"alias": "notes"})
        api.delete_variable.side_effect = GitHubError(403, "denied", "u")

        report = target_register.reconcile(api, "o/core", self.root)

        self.assertEqual(report.deleted, [])
        self.assertEqual(report.remaining, ["HARNESS_TARGET_NOTES"])

    def test_cleanup_deletes_bridge_after_manifest_merged(self) -> None:
        self._manifest("notes")
        api = mock.MagicMock()
        self.assertTrue(
            target_register.cleanup_bridge(api, "o/core", "notes", targets_dir=self.root)
        )
        api.delete_variable.assert_called_once_with("o/core", "HARNESS_TARGET_NOTES")

    def test_cleanup_skips_when_manifest_still_missing(self) -> None:
        api = mock.MagicMock()
        self.assertFalse(
            target_register.cleanup_bridge(api, "o/core", "notes", targets_dir=self.root)
        )
        api.delete_variable.assert_not_called()

    def test_cleanup_force_deletes_without_manifest(self) -> None:
        api = mock.MagicMock()
        self.assertTrue(
            target_register.cleanup_bridge(
                api, "o/core", "notes", targets_dir=self.root, force=True
            )
        )
        api.delete_variable.assert_called_once_with("o/core", "HARNESS_TARGET_NOTES")

    def test_cleanup_api_error_is_logged_not_raised(self) -> None:
        self._manifest("notes")
        api = mock.MagicMock()
        api.delete_variable.side_effect = GitHubError(403, "denied", "u")
        self.assertFalse(
            target_register.cleanup_bridge(api, "o/core", "notes", targets_dir=self.root)
        )

    def test_main_cleanup_returns_zero_on_api_error(self) -> None:
        api = mock.MagicMock()
        api.delete_variable.side_effect = GitHubError(403, "denied", "u")
        with mock.patch.object(target_register, "GitHub", return_value=api), \
             mock.patch.object(target_register, "TARGETS_DIR", self.root):
            rc = target_register.main(
                ["cleanup", "--repo", "o/core", "--alias", "notes"]
            )
        self.assertEqual(rc, 0)

    def test_main_reconcile_json_returns_zero_on_api_error(self) -> None:
        api = mock.MagicMock()
        api.list_variables.side_effect = GitHubError(500, "boom", "u")
        with mock.patch.object(target_register, "GitHub", return_value=api), \
             mock.patch.object(target_register, "TARGETS_DIR", self.root), \
             mock.patch("sys.stdout") as stdout:
            rc = target_register.main(["reconcile", "--repo", "o/core", "--json"])
        self.assertEqual(rc, 0)
        printed = "".join(call.args[0] for call in stdout.write.call_args_list)
        self.assertIn('"error"', printed)
        self.assertIn("boom", printed)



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

    def test_dispatch_variable_label_no_clarify(self) -> None:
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

    def test_register_failure_does_not_clarify(self) -> None:
        # Workflow мог не запуститься — variable-мост всё равно едет.
        self.api.dispatch_workflow.side_effect = [
            None,
            HarnessError("no permission"),
        ]
        alias = dispatch._triage_create_repo(
            self.api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )
        self.assertEqual(alias, "harness-notes")
        self.api.set_variable.assert_called_once()
        bodies = [call.args[2] for call in self.api.comment.call_args_list]
        self.assertFalse(any("triage — нужен оператор" in body for body in bodies))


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
