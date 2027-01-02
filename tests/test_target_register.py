"""Авторегистрация target после `triage create_repo` (issue #88).

Поток: repo-new создаёт репозиторий → dispatch запускает target-register
(PR с `targets/<alias>.yml`) и выставляет variable-мост
`HARNESS_TARGET_<ALIAS>` (JSON манифеста). load_target читает файл первым,
мост — только если файла ещё нет; офлайн-вызовы без bridge в сеть не ходят.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import tracemalloc
import unittest
from datetime import date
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
        self.assertNotIn("Closes https://github.com/$GITHUB_REPOSITORY/issues/$ISSUE", self.text)
        self.assertIn("registration-only", self.text)
        self.assertIn("НЕ закрывает issue", self.text)
        self.assertIn('os.environ["VERIFY_REPO"], "meta-review"', self.text)
        self.assertIn('os.environ["MANAGE_REPO"], "kernel-merge"', self.text)
        # A-39: verify/manage для токена и dispatch'ей — из fah.config.yml
        # (шаг Resolve infra repos), литералов имён в workflow нет.
        self.assertIn("steps.infra.outputs.manage", self.text)
        self.assertIn("steps.infra.outputs.verify", self.text)
        self.assertIn("steps.infra.outputs.repositories", self.text)
        self.assertNotIn("fah-manage-settings", self.text)

    def test_kernel_merge_payload_does_not_finalize_origin_issue(self) -> None:
        # #340: kernel-merge финализирует issue из payload (harness:done +
        # close). Registration PR не выполняет задачу — issue туда не идёт.
        self.assertNotIn('"issue": issue', self.text)
        # Человеку issue всё ещё видна: PR body и комментарий регистрации.
        self.assertIn("Related issue (создание репо)", self.text)
        self.assertIn("gh issue comment", self.text)

    def test_pr_step_runs_only_when_manifest_changed(self) -> None:
        # BR-3: без diff нет PR-шага (и запроса ревью).
        self.assertIn("if: steps.manifest.outputs.changed == 'true'", self.text)
        pr_block = self.text.split("Open or refresh pull request", 1)[1]
        pr_block = pr_block.split("- name:", 1)[0]
        self.assertIn("if: steps.manifest.outputs.changed == 'true'", pr_block)
        self.assertIn("steps.pr.outputs.number != ''", self.text)

    def test_actions_are_pinned_to_sha(self) -> None:
        # BR-5: сторонние actions подключаются по полному SHA, не по тегу.
        import re

        uses = re.findall(r"uses:\s*([^\s#]+)", self.text)
        self.assertTrue(uses)
        for value in uses:
            self.assertRegex(value, r"^[^@]+@[0-9a-f]{40}$", value)

    def _run_open_refresh(self, state: str) -> list[list[str]]:
        """Выполняет workflow-шаг с fake gh и возвращает вызовы gh."""
        steps = self.data["jobs"]["register"]["steps"]
        script = next(
            step["run"]
            for step in steps
            if step.get("name") == "Open or refresh pull request"
        )
        fake_gh = """#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["GH_CALLS"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
if args[:2] == ["pr", "list"]:
    state = os.environ.get("FAKE_PR_STATE", "")
    if state:
        print(state, os.environ.get("FAKE_PR_NUMBER", "42"))
elif args[:2] == ["pr", "view"]:
    # Как настоящий gh: закрытый PR по ветке не находится, пока его не reopen.
    reopened = any(
        json.loads(line)[:2] == ["pr", "reopen"]
        for line in open(os.environ["GH_CALLS"], encoding="utf-8")
    )
    if os.environ.get("FAKE_PR_STATE") == "CLOSED" and not reopened:
        sys.exit(1)
    fields = args[args.index("--json") + 1] if "--json" in args else ""
    if "number" in fields:
        print(os.environ.get("FAKE_PR_NUMBER", "42"))
    else:
        print("https://github.com/o/core/pull/" + os.environ.get("FAKE_PR_NUMBER", "42"))
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = root / "bin"
            bindir.mkdir()
            gh = bindir / "gh"
            gh.write_text(fake_gh, encoding="utf-8")
            gh.chmod(0o755)
            calls = root / "gh-calls.jsonl"
            output = root / "github-output"
            env = os.environ.copy()
            env.update(
                {
                    "PATH": f"{bindir}{os.pathsep}{env.get('PATH', '')}",
                    "GH_TOKEN": "test-token",
                    "GH_CALLS": str(calls),
                    "GITHUB_OUTPUT": str(output),
                    "FAKE_PR_STATE": state,
                    "FAKE_PR_NUMBER": "42",
                    "GITHUB_REPOSITORY": "o/core",
                    "ALIAS": "notes",
                    "TARGET_REPO": "o/harness-notes",
                    "ISSUE": "",
                    "RUNNER_TMP": str(root),
                }
            )
            result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", script],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(
                result.returncode,
                0,
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
            )
            self.github_output = (
                output.read_text(encoding="utf-8") if output.exists() else ""
            )
            return [
                json.loads(line)
                for line in calls.read_text(encoding="utf-8").splitlines()
            ]

    def test_closed_registration_pr_is_reopened_and_body_is_refreshed(self) -> None:
        calls = self._run_open_refresh("CLOSED")

        lookups = [call for call in calls if call[:2] == ["pr", "list"]]
        self.assertEqual(len(lookups), 1, "lookup must be a single pr list call")
        for lookup in lookups:
            self.assertIn("--state", lookup)
            self.assertEqual(lookup[lookup.index("--state") + 1], "all")
            self.assertIn("--head", lookup)
            self.assertEqual(
                lookup[lookup.index("--head") + 1],
                "harness/target-register/notes",
            )

        reopen = next(call for call in calls if call[:2] == ["pr", "reopen"])
        edit = next(call for call in calls if call[:2] == ["pr", "edit"])
        self.assertEqual(reopen[2], "42")
        self.assertEqual(edit[2], "42")
        self.assertIn("--body-file", edit)
        self.assertLess(
            calls.index(reopen),
            calls.index(edit),
            "body should be refreshed after the closed PR is reopened",
        )
        self.assertFalse(any(call[:2] == ["pr", "create"] for call in calls))
        self.assertIn("number=42", self.github_output)

    def test_closed_pr_invisible_to_pr_view_is_still_reopened(self) -> None:
        # Исходный баг: `gh pr view <branch>` не находит закрытый PR, и workflow
        # пытался создать второй. Fake gh, как и настоящий, прячет закрытый PR
        # от pr view до reopen; поиск идёт через pr list --state all.
        calls = self._run_open_refresh("CLOSED")

        self.assertTrue(any(call[:2] == ["pr", "reopen"] for call in calls))
        self.assertFalse(any(call[:2] == ["pr", "create"] for call in calls))

    def test_open_registration_pr_is_only_edited(self) -> None:
        calls = self._run_open_refresh("OPEN")

        self.assertTrue(any(call[:2] == ["pr", "edit"] for call in calls))
        self.assertFalse(any(call[:2] == ["pr", "reopen"] for call in calls))
        self.assertFalse(any(call[:2] == ["pr", "create"] for call in calls))
        self.assertIn("number=42", self.github_output)

    def test_merged_registration_pr_is_a_noop(self) -> None:
        calls = self._run_open_refresh("MERGED")

        self.assertFalse(any(call[:2] == ["pr", "edit"] for call in calls))
        self.assertFalse(any(call[:2] == ["pr", "reopen"] for call in calls))
        self.assertFalse(any(call[:2] == ["pr", "create"] for call in calls))
        self.assertFalse(any(call[:2] == ["pr", "view"] for call in calls))
        self.assertEqual(self.github_output, "")

    def test_missing_registration_pr_is_created(self) -> None:
        calls = self._run_open_refresh("")

        self.assertTrue(any(call[:2] == ["pr", "create"] for call in calls))
        self.assertFalse(any(call[:2] == ["pr", "reopen"] for call in calls))
        self.assertFalse(any(call[:2] == ["pr", "edit"] for call in calls))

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
            "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'",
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

    def test_bridge_alias_tolerates_json_limits(self) -> None:
        # Значение repo variable внешнее: int-лимит и глубокая вложенность
        # не должны ронять register/reconcile.
        self.assertIsNone(target_register.bridge_alias('{"n": ' + "1" * 5000 + "}"))
        self.assertIsNone(target_register.bridge_alias("[" * 200000 + "]" * 200000))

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
        self.assertEqual(report.error, "")

    def test_reconcile_read_error_sets_report_error(self) -> None:
        # TR-6: fail-soft только DELETE; ошибка чтения моста — error (exit 1).
        self._manifest("notes")
        api = mock.MagicMock()
        api.list_variables.return_value = ["HARNESS_TARGET_NOTES"]
        api.get_variable.side_effect = GitHubError(500, "boom", "u")

        report = target_register.reconcile(api, "o/core", self.root)

        api.delete_variable.assert_not_called()
        self.assertIn("boom", report.error)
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
        api.get_variable.return_value = json.dumps({"alias": "notes"})
        self.assertTrue(
            target_register.cleanup_bridge(api, "o/core", "notes", targets_dir=self.root)
        )
        api.get_variable.assert_called_once_with("o/core", "HARNESS_TARGET_NOTES")
        api.delete_variable.assert_called_once_with("o/core", "HARNESS_TARGET_NOTES")

    def test_cleanup_keeps_bridge_of_other_alias(self) -> None:
        # Коллизия нормализации: my-project.yml есть, но мост называет my_project.
        self._manifest("my-project")
        api = mock.MagicMock()
        api.get_variable.return_value = json.dumps({"alias": "my_project"})
        self.assertFalse(
            target_register.cleanup_bridge(
                api, "o/core", "my-project", targets_dir=self.root
            )
        )
        api.delete_variable.assert_not_called()

    def test_cleanup_keeps_unreadable_bridge(self) -> None:
        self._manifest("notes")
        api = mock.MagicMock()
        api.get_variable.return_value = "{not json"
        self.assertFalse(
            target_register.cleanup_bridge(api, "o/core", "notes", targets_dir=self.root)
        )
        api.delete_variable.assert_not_called()

    def test_cleanup_missing_variable_is_noop(self) -> None:
        self._manifest("notes")
        api = mock.MagicMock()
        api.get_variable.side_effect = GitHubError(404, "Not Found", "u")
        self.assertFalse(
            target_register.cleanup_bridge(api, "o/core", "notes", targets_dir=self.root)
        )
        api.delete_variable.assert_not_called()

    def test_cleanup_read_error_propagates(self) -> None:
        # TR-6: fail-soft только у DELETE; ошибка чтения моста пробрасывается.
        self._manifest("notes")
        api = mock.MagicMock()
        api.get_variable.side_effect = GitHubError(500, "boom", "u")
        with self.assertRaises(GitHubError):
            target_register.cleanup_bridge(
                api, "o/core", "notes", targets_dir=self.root
            )

    def test_cleanup_skips_when_manifest_still_missing(self) -> None:
        api = mock.MagicMock()
        self.assertFalse(
            target_register.cleanup_bridge(api, "o/core", "notes", targets_dir=self.root)
        )
        api.delete_variable.assert_not_called()

    def test_cleanup_force_deletes_without_manifest(self) -> None:
        api = mock.MagicMock()
        api.get_variable.return_value = json.dumps({"alias": "notes"})
        self.assertTrue(
            target_register.cleanup_bridge(
                api, "o/core", "notes", targets_dir=self.root, force=True
            )
        )
        api.delete_variable.assert_called_once_with("o/core", "HARNESS_TARGET_NOTES")

    def test_cleanup_api_error_is_logged_not_raised(self) -> None:
        self._manifest("notes")
        api = mock.MagicMock()
        api.get_variable.return_value = json.dumps({"alias": "notes"})
        api.delete_variable.side_effect = GitHubError(403, "denied", "u")
        self.assertFalse(
            target_register.cleanup_bridge(api, "o/core", "notes", targets_dir=self.root)
        )

    def test_main_cleanup_returns_zero_on_delete_error(self) -> None:
        # Fail-soft остаётся только у самого DELETE.
        self._manifest("notes")
        api = mock.MagicMock()
        api.get_variable.return_value = json.dumps({"alias": "notes"})
        api.delete_variable.side_effect = GitHubError(403, "denied", "u")
        with mock.patch.object(target_register, "GitHub", return_value=api), \
             mock.patch.object(target_register, "TARGETS_DIR", self.root):
            rc = target_register.main(
                ["cleanup", "--repo", "o/core", "--alias", "notes"]
            )
        self.assertEqual(rc, 0)

    def test_main_reconcile_json_returns_one_on_api_error(self) -> None:
        # TR-6: report.error (list/read) → non-zero exit; fail-soft только DELETE.
        api = mock.MagicMock()
        api.list_variables.side_effect = GitHubError(500, "boom", "u")
        with mock.patch.object(target_register, "GitHub", return_value=api), \
             mock.patch.object(target_register, "TARGETS_DIR", self.root), \
             mock.patch("sys.stdout") as stdout:
            rc = target_register.main(["reconcile", "--repo", "o/core", "--json"])
        self.assertEqual(rc, 1)
        printed = "".join(call.args[0] for call in stdout.write.call_args_list)
        self.assertIn('"error"', printed)
        self.assertIn("boom", printed)

    def test_main_cleanup_returns_one_on_read_error(self) -> None:
        self._manifest("notes")
        api = mock.MagicMock()
        api.get_variable.side_effect = GitHubError(500, "boom", "u")
        with mock.patch.object(target_register, "GitHub", return_value=api), \
             mock.patch.object(target_register, "TARGETS_DIR", self.root):
            rc = target_register.main(
                ["cleanup", "--repo", "o/core", "--alias", "notes"]
            )
        self.assertEqual(rc, 1)
        api.delete_variable.assert_not_called()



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

    def test_file_alias_mismatch_raises(self) -> None:
        # BR-1: манифест не должен отвечать за другой target.
        (self.root / "notes.yml").write_text(
            "alias: other\nrepo: o/from-file\nbranch: main\n", encoding="utf-8"
        )
        with self.assertRaises(HarnessError) as ctx:
            self._load("notes")
        self.assertIn("declares alias", str(ctx.exception))

    def test_bridge_alias_mismatch_raises(self) -> None:
        manifest = dict(BRIDGE_MANIFEST, alias="other")
        with self.assertRaises(HarnessError) as ctx:
            self._load("notes", lambda name: json.dumps(manifest))
        self.assertIn("declares alias", str(ctx.exception))


class AliasRegexTest(unittest.TestCase):
    def test_single_alias_regex(self) -> None:
        # TR-7: один и тот же ALIAS_RE в repo_new/common/target_register.
        from scripts import repo_new

        self.assertIs(common.ALIAS_RE, repo_new.ALIAS_RE)
        self.assertIs(target_register.ALIAS_RE, repo_new.ALIAS_RE)
        for bad in ("Bad", "-x", "_x", "", "a b"):
            self.assertIsNone(common.ALIAS_RE.fullmatch(bad), bad)
        for good in ("notes", "a1", "my-project", "a_b"):
            self.assertIsNotNone(common.ALIAS_RE.fullmatch(good), good)


class TestUserSummaryTest(unittest.TestCase):
    def test_newest_card_verdict_wins(self) -> None:
        # TR-4: карточка редактируется на месте; старые версии в ленте
        # остаются, поэтому вердикт читается из самой свежей.
        api = mock.MagicMock()
        api.issue_comments.return_value = [
            {
                "body": (
                    f"{target_register.TEST_USER_CARD_MARKER}\n"
                    "- Последний вердикт: **continue** (старое)\n"
                )
            },
            {
                "body": (
                    f"{target_register.TEST_USER_CARD_MARKER}\n"
                    "- Последний вердикт: **done** (новое)\n"
                )
            },
        ]
        self.assertEqual(
            target_register._test_user_summary(api, "o/core", 5),
            "Последний вердикт: **done** (новое)",
        )

    def test_no_card_returns_empty(self) -> None:
        api = mock.MagicMock()
        api.issue_comments.return_value = [{"body": "обычный комментарий"}]
        self.assertEqual(target_register._test_user_summary(api, "o/core", 5), "")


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


class ManifestYamlGuardTest(unittest.TestCase):
    """_read_manifest/render_target_manifest: битый YAML → доменная ошибка."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_deep_yaml_is_domain_error(self) -> None:
        # Глубокая вложенность YAML: парсер упирается в RecursionError,
        # наружу выходит HarnessError, а не падение.
        path = self.root / "notes.yml"
        depth = 10_000
        path.write_text("a: " + "[" * depth + "]" * depth, encoding="utf-8")
        with self.assertRaises(HarnessError):
            target_register._read_manifest(path, "notes")

    def test_yaml_date_is_domain_error(self) -> None:
        # YAML-дата читается как datetime.date и не сериализуется в JSON:
        # рендер даёт доменную ошибку, а не TypeError.
        path = self.root / "notes.yml"
        path.write_text("repo: o/notes\nsince: 2024-01-02\n", encoding="utf-8")
        manifest = target_register._read_manifest(path, "notes")
        self.assertEqual(manifest["since"], date(2024, 1, 2))
        with self.assertRaises(HarnessError):
            target_register.render_target_manifest(manifest)

    def test_deep_manifest_render_is_domain_error(self) -> None:
        # Манифест слишком глубок для json.dumps (RecursionError).
        deep: list = []
        current = deep
        for _ in range(100_000):
            nested: list = []
            current.append(nested)
            current = nested
        with self.assertRaises(HarnessError):
            target_register.render_target_manifest({"repo": "o/notes", "verify": deep})

    def test_huge_int_is_domain_error(self) -> None:
        # Лимит 4300 цифр у int: ValueError из конструктора YAML не выходит
        # наружу, а становится доменной ошибкой.
        path = self.root / "notes.yml"
        path.write_text("repo: o/notes\nsize: " + "9" * 5000 + "\n", encoding="utf-8")
        with self.assertRaises(HarnessError):
            target_register._read_manifest(path, "notes")

    def test_non_utf8_manifest_is_domain_error(self) -> None:
        # Битый UTF-8 файла: UnicodeDecodeError (подкласс ValueError) →
        # доменная ошибка, а не падение.
        path = self.root / "notes.yml"
        path.write_bytes(b"repo: o/notes\nname: \xff\xfe broken\n")
        with self.assertRaises(HarnessError):
            target_register._read_manifest(path, "notes")

    def test_alias_bomb_is_domain_error_fast_and_small(self) -> None:
        # YAML-алиасы разворачиваются экспоненциально: 393 байта с ×10 на
        # уровень дают 58 MB строки и сотни MiB RSS на 6 уровнях. Бюджет
        # узлов должен отказывать быстро и без аллокаций.
        lines = ["l0: &l0 [x, x, x, x, x, x, x, x, x, x]"]
        for level in range(1, 7):
            refs = ", ".join([f"*l{level - 1}"] * 10)
            lines.append(f"l{level}: &l{level} [{refs}]")
        path = self.root / "notes.yml"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        manifest = target_register._read_manifest(path, "notes")
        tracemalloc.start()
        try:
            started = time.perf_counter()
            with self.assertRaises(HarnessError):
                target_register.render_target_manifest(manifest)
            elapsed = time.perf_counter() - started
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        # Без фикса: секунды и сотни MiB; с фиксом — миллисекунды и доли MiB.
        self.assertLess(elapsed, 2.0)
        self.assertLess(peak, 32 * 2**20)

    def test_expanded_nodes_memoizes_shared_dag(self) -> None:
        # Мемоизация по id: каждый уникальный узел DAG обходится ровно один
        # раз, хотя в развёрнутом дереве он встречается тысячи раз. Проба
        # падает на втором обходе узла, поэтому мутация «убрать memo»
        # убивается сразу, без экспоненциального зависания.
        class _ProbeList(list):
            def __init__(self, items: list) -> None:
                super().__init__(items)
                self.visits = 0

            def __iter__(self):
                self.visits += 1
                if self.visits > 1:
                    raise AssertionError("list-узел обойдён повторно: memo не работает")
                return super().__iter__()

        class _ProbeDict(dict):
            def __init__(self, data: dict) -> None:
                super().__init__(data)
                self.visits = 0

            def items(self):
                self.visits += 1
                if self.visits > 1:
                    raise AssertionError("dict-узел обойдён повторно: memo не работает")
                return super().items()

        inner = _ProbeList([1, 2])
        shared = _ProbeDict({"a": inner, "b": inner, "c": [inner]})
        dag = [shared] * 100
        nodes = target_register._expanded_nodes(dag, {}, set())
        # inner = 1+1+1; shared = 1+(1+3)+(1+3)+(1+1+3); dag = 1+100*shared.
        self.assertEqual(nodes, 1 + 100 * (1 + 4 + 4 + 5))
        self.assertEqual(inner.visits, 1)
        self.assertEqual(shared.visits, 1)

    def test_expanded_nodes_charges_long_scalars(self) -> None:
        # Скаляр копируется на каждое вхождение алиаса: вес растёт с длиной,
        # иначе 1MB-строка × 1000 вхождений проходит как 1000 «узлов».
        self.assertEqual(target_register._expanded_nodes("short", {}, set()), 1)
        self.assertEqual(
            target_register._expanded_nodes("x" * 640, {}, set()), 1 + 640 // 64
        )
        self.assertEqual(
            target_register._expanded_nodes(b"y" * 128, {}, set()), 1 + 128 // 64
        )

    def test_yaml_nan_inf_render_is_domain_error(self) -> None:
        # YAML `.nan`/`.inf` → float nan/inf. json.dumps по умолчанию пишет
        # NaN/Infinity (JSON-расширение), и YAML читает их обратно строкой —
        # не round-trip. Строгий JSON отказывает доменной ошибкой.
        payloads = ("x: .nan", "y: .inf", "z: -.inf", "nested: [1, .nan]")
        for payload in payloads:
            with self.subTest(payload=payload):
                path = self.root / "notes.yml"
                path.write_text(f"repo: o/notes\n{payload}\n", encoding="utf-8")
                manifest = target_register._read_manifest(path, "notes")
                with self.assertRaises(HarnessError):
                    target_register.render_target_manifest(manifest)

    def test_non_finite_top_level_key_is_domain_error(self) -> None:
        # Top-level ключ-float: json.dumps сериализует только значения, а
        # `{inf: 1}` рендерился как валидная YAML-строка `inf: 1` (вложенные
        # ключи _check_finite уже отклонял). Render обязан проверять весь
        # манифест, включая собственные ключи.
        for key in (float("inf"), float("-inf"), float("nan")):
            with self.subTest(key=key):
                with self.assertRaises(HarnessError):
                    target_register.render_target_manifest({key: 1})

    def test_huge_int_top_level_key_is_domain_error(self) -> None:
        # str() int'а больше лимита 4300 цифр бросает ValueError; из
        # f-строки ключа он выходил наружу. Теперь HarnessError с коротким
        # сообщением: сам 5001-значный ключ в текст ошибки не попадает.
        with self.assertRaises(HarnessError) as raised:
            target_register.render_target_manifest({10**5000: 1})
        self.assertLessEqual(len(str(raised.exception)), 300)

    def test_oversized_int_top_level_key_is_domain_error(self) -> None:
        # Под лимитом цифр (4001), но необъятный ключ: YAML на мегабайты
        # не пишем, ключ манифеста — имя поля, а не данные.
        with self.assertRaises(HarnessError) as raised:
            target_register.render_target_manifest({10**4000: 1})
        self.assertLessEqual(len(str(raised.exception)), 300)

    def test_normal_manifest_still_renders(self) -> None:
        # Бюджет не мешает обычному манифесту: рендер и обратное чтение.
        manifest = target_register.new_target_manifest("notes", "o/notes")
        text = target_register.render_target_manifest(manifest)
        path = self.root / "notes.yml"
        path.write_text(text, encoding="utf-8")
        self.assertEqual(target_register._read_manifest(path, "notes")["repo"], "o/notes")


class EnsureTargetFilesystemTest(unittest.TestCase):
    """ensure_target: аномалии targets/<alias>.yml → доменная ошибка."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_broken_symlink_is_domain_error_and_target_not_written(self) -> None:
        # Битый симлинк: exists() идёт по нему и даёт False, а write_text
        # создал бы файл в цели симлинка (вне targets/) и вернул «created».
        directory = self.root / "targets"
        directory.mkdir()
        outside = self.root / "outside.yml"
        link = directory / "notes.yml"
        link.symlink_to(outside)
        with self.assertRaises(HarnessError):
            target_register.ensure_target("o/notes", "notes", targets_dir=directory)
        self.assertFalse(outside.exists())
        self.assertTrue(link.is_symlink())

    def test_valid_symlink_manifest_is_refused(self) -> None:
        # P2 core-audit4: живой симлинк targets/notes.yml -> outside больше не
        # читается и не переписывается через цель: reject до чтения/записи.
        directory = self.root / "targets"
        directory.mkdir()
        real = self.root / "real-notes.yml"
        original = 'repo: "o/notes"\nbranch: "main"\n'
        real.write_text(original, encoding="utf-8")
        (directory / "notes.yml").symlink_to(real)
        with self.assertRaises(HarnessError) as raised:
            target_register.ensure_target(
                "o/notes", "notes", targets_dir=directory
            )
        self.assertIn("симлинк", str(raised.exception))
        self.assertEqual(real.read_text(encoding="utf-8"), original)
        self.assertTrue((directory / "notes.yml").is_symlink())

    def test_valid_symlink_manifest_update_does_not_write_outside(self) -> None:
        # update require_native_ci false->true раньше шёл path.write_text по
        # симлинку и переписывал outside. Теперь отказ до чтения/записи.
        directory = self.root / "targets"
        directory.mkdir()
        outside = self.root / "outside.yml"
        original = (
            'repo: "o/notes"\nbranch: "main"\nrequire_native_ci: false\n'
        )
        outside.write_text(original, encoding="utf-8")
        link = directory / "notes.yml"
        link.symlink_to(outside)
        gh = mock.MagicMock()
        gh.get.side_effect = [
            [{"name": ".github", "type": "dir"}, {"name": "package.json", "type": "file"}],
            [{"name": "ci.yml", "type": "file"}],
        ]
        with self.assertRaises(HarnessError) as raised:
            target_register.ensure_target(
                "o/notes", "notes", gh=gh, targets_dir=directory
            )
        self.assertIn("симлинк", str(raised.exception))
        self.assertEqual(outside.read_text(encoding="utf-8"), original)
        self.assertTrue(link.is_symlink())

    def test_read_manifest_rejects_symlink_without_reading_outside(self) -> None:
        # _read_manifest (ensure/reconcile/rename) не следует по симлинку.
        outside = self.root / "outside.yml"
        outside.write_text('repo: "o/notes"\nbranch: "main"\n', encoding="utf-8")
        link = self.root / "notes.yml"
        link.symlink_to(outside)
        with self.assertRaises(HarnessError) as raised:
            target_register._read_manifest(link, "notes")
        self.assertIn("симлинк", str(raised.exception))

    def test_reconcile_renames_symlink_manifest_not_written_outside(self) -> None:
        # reconcile_renames: симлинк targets/notes.yml -> outside получает
        # ошибку плана, outside не изменён (раньше plan/rename читали и
        # переписывали outside).
        directory = self.root / "targets"
        directory.mkdir()
        outside = self.root / "outside.yml"
        original = 'repo: "o/old-notes"\nbranch: "main"\n'
        outside.write_text(original, encoding="utf-8")
        link = directory / "notes.yml"
        link.symlink_to(outside)
        api = mock.MagicMock()
        api.api = "https://api.github.com"
        api.get_repo.return_value = {
            "full_name": "o/new-notes",
            "url": "https://api.github.com/repos/o/new-notes",
        }
        report = target_register.reconcile_renames(api, directory)
        self.assertEqual(report.renamed, [])
        self.assertTrue(report.errors)
        self.assertIn("симлинк", report.errors[0])
        self.assertEqual(outside.read_text(encoding="utf-8"), original)
        self.assertTrue(link.is_symlink())

    def test_read_manifest_symlink_toctou_is_rejected_by_o_nofollow(self) -> None:
        # Мутант O_NOFOLLOW->0 выживал: при обойдённой is_symlink-проверке
        # (гонка/подмена) открытие шло по симлинку. Только O_NOFOLLOW даёт
        # ELOOP -> HarnessError; без него victim был бы прочитан.
        outside = self.root / "outside.yml"
        outside.write_text('repo: "o/notes"\nbranch: "main"\n', encoding="utf-8")
        link = self.root / "notes.yml"
        link.symlink_to(outside)
        with mock.patch.object(Path, "is_symlink", lambda _self: False):
            with self.assertRaises(HarnessError) as raised:
                target_register._read_manifest_bytes(link, "notes")
        message = str(raised.exception)
        self.assertTrue(
            "симлинк" in message or "symbolic links" in message,
            message,
        )
        self.assertEqual(
            outside.read_text(encoding="utf-8"),
            'repo: "o/notes"\nbranch: "main"\n',
        )

    def test_write_manifest_symlink_toctou_is_rejected_by_o_nofollow(self) -> None:
        # Аналогично для записи: без O_NOFOLLOW _write_manifest_text
        # перезаписал бы victim через симлинк при обойдённой проверке.
        outside = self.root / "outside.yml"
        original = 'repo: "o/old-notes"\nbranch: "main"\n'
        outside.write_text(original, encoding="utf-8")
        link = self.root / "notes.yml"
        link.symlink_to(outside)
        with mock.patch.object(Path, "is_symlink", lambda _self: False):
            with self.assertRaises(HarnessError) as raised:
                target_register._write_manifest_text(
                    link, 'repo: "o/new-notes"\nbranch: "main"\n', "notes"
                )
        self.assertTrue(
            "симлинк" in str(raised.exception)
            or "не удалось записать" in str(raised.exception)
        )
        self.assertEqual(outside.read_text(encoding="utf-8"), original)

    @unittest.skipUnless(Path("/dev/null").exists(), "/dev/null is required")
    def test_non_regular_manifest_is_domain_error(self) -> None:
        # Мутант S_ISREG выживал: /dev/null — не симлинк, и без fstat
        # _read_manifest_bytes вернул бы b"", а запись «успешно» ушла бы в
        # устройство.
        with self.assertRaises(HarnessError) as raised:
            target_register._read_manifest_bytes(Path("/dev/null"), "notes")
        self.assertIn("не обычный файл", str(raised.exception))
        with self.assertRaises(HarnessError) as raised:
            target_register._write_manifest_text(
                Path("/dev/null"), 'repo: "o/notes"\n', "notes"
            )
        self.assertIn("не обычный файл", str(raised.exception))

    def test_non_finite_manifest_is_domain_error(self) -> None:
        # YAML `.nan`/`.inf` в уже существующем манифесте: status exists ничего
        # не рендерил (render-путь ловил, ensure-путь нет), а --json-out писал
        # NaN/Infinity. Теперь ensure-ветка отказывает доменной ошибкой.
        directory = self.root / "targets"
        directory.mkdir()
        path = directory / "notes.yml"
        payloads = (
            "x: .nan",
            "y: .inf",
            "z: -.inf",
            "nested: [1, .nan]",
            "deep:\n  inner: {value: .inf}",
            ".nan: 1",
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                path.write_text(
                    f'repo: "o/notes"\nbranch: "main"\n{payload}\n', encoding="utf-8"
                )
                with self.assertRaises(HarnessError) as raised:
                    target_register.ensure_target(
                        "o/notes", "notes", targets_dir=directory
                    )
                self.assertIn("нефинитный", str(raised.exception))

    def test_non_finite_manifest_does_not_write_json_out(self) -> None:
        # CLI ensure-target --json-out: мост не должен получить нестрогий JSON.
        directory = self.root / "targets"
        directory.mkdir()
        (directory / "notes.yml").write_text(
            'repo: "o/notes"\nbranch: "main"\nx: .nan\n', encoding="utf-8"
        )
        output = self.root / "manifest.json"
        api = mock.MagicMock()
        with mock.patch.object(target_register, "GitHub", return_value=api), \
             mock.patch.object(target_register, "TARGETS_DIR", directory):
            with self.assertRaises(HarnessError):
                target_register.main(
                    [
                        "ensure-target",
                        "--alias",
                        "notes",
                        "--repo",
                        "o/notes",
                        "--json-out",
                        str(output),
                    ]
                )
        self.assertFalse(output.exists())

    def test_json_out_is_strict_json_for_normal_manifest(self) -> None:
        # Успешный путь не меняется: обычный манифест пишет валидный JSON.
        directory = self.root / "targets"
        directory.mkdir()
        (directory / "notes.yml").write_text(
            'repo: "o/notes"\nbranch: "main"\n', encoding="utf-8"
        )
        output = self.root / "manifest.json"
        api = mock.MagicMock()
        with mock.patch.object(target_register, "GitHub", return_value=api), \
             mock.patch.object(target_register, "TARGETS_DIR", directory), \
             mock.patch("sys.stdout"):
            rc = target_register.main(
                [
                    "ensure-target",
                    "--alias",
                    "notes",
                    "--repo",
                    "o/notes",
                    "--json-out",
                    str(output),
                ]
            )
        self.assertEqual(rc, 0)
        text = output.read_text(encoding="utf-8")
        self.assertNotIn("NaN", text)
        self.assertNotIn("Infinity", text)
        self.assertEqual(json.loads(text)["repo"], "o/notes")

    def test_check_finite_handles_cyclic_anchor(self) -> None:
        # YAML `a: &x {b: *x}` даёт цикл: обход не должен зацикливаться.
        cyclic: dict = {}
        cyclic["self"] = cyclic
        target_register._check_finite(cyclic, "notes")
        cyclic["bad"] = float("nan")
        with self.assertRaises(HarnessError):
            target_register._check_finite(cyclic, "notes")


class TriageRegistersTargetTest(unittest.TestCase):
    def setUp(self) -> None:
        self.api = mock.MagicMock()
        self.api.get_issue.return_value = {"number": 7, "labels": []}
        self.api.list_issues.return_value = []
        self.api.default_branch.return_value = "main"
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "2",
        }.get(name)
        # Регистрации ещё нет: ни PR, ни ветки target-register.
        self.api.list_pulls.return_value = []
        self.api.branch_sha.side_effect = GitHubError(404, "Not Found", "u")
        self.decision = {
            "action": "create_repo",
            "target": "",
            "repo_name": "harness-notes",
            "labels": ["allow-deps"],
        }
        # Async-модель #276: triage вызывается, когда репо уже появилось
        # (следующий dispatch после repo-new). Синхронный список #274
        # [404, есть] здесь не нужен и мешал return_value в отдельных тестах;
        # отсутствие репо моделирует test_missing_repo_* своим side_effect.
        self.api.get_repo.return_value = {"default_branch": "main"}

        def get(path, *args, **kwargs):
            # BR-2: ни манифеста в main, ни открытого PR регистрации.
            if "/contents/targets/" in str(path):
                raise GitHubError(404, "Not Found", "u")
            if "/pulls?" in str(path):
                return []
            return {}

        self.api.get.side_effect = get
        self.env = mock.patch.dict(
            os.environ, {"HARNESS_MANAGE_REPO": "o/fah-manage-settings"}
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def _create(self):
        return dispatch._triage_create_repo(
            self.api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )

    def test_dispatch_variable_label_no_clarify(self) -> None:
        # Репо уже существует: target регистрируется, issue в очередь.
        self.api.get_repo.return_value = {"default_branch": "main"}
        alias = self._create()
        self.assertEqual(alias, "harness-notes")

        workflows = {
            call.args[1]: call for call in self.api.dispatch_workflow.call_args_list
        }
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

    def test_repeat_dispatch_even_if_variable_exists(self) -> None:
        # Variable-мост сам по себе не признак регистрации: dispatch должен
        # повториться, пока нет PR/ветки.
        self.api.get_repo.return_value = {"default_branch": "main"}
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "2",
            "HARNESS_TARGET_HARNESS_NOTES": json.dumps({"repo": "o/harness-notes"}),
        }.get(name)
        self._create()
        workflows = [call.args[1] for call in self.api.dispatch_workflow.call_args_list]
        self.assertIn(dispatch.TARGET_REGISTER_WORKFLOW, workflows)

    def test_existing_registration_pr_skips_redispatch(self) -> None:
        self.api.get_repo.return_value = {"default_branch": "main"}
        self.api.list_pulls.return_value = [{"number": 12, "state": "open"}]
        self._create()
        workflows = [call.args[1] for call in self.api.dispatch_workflow.call_args_list]
        self.assertNotIn(dispatch.TARGET_REGISTER_WORKFLOW, workflows)

    def test_missing_repo_dispatches_repo_new_and_defers(self) -> None:
        self.api.get_repo.side_effect = GitHubError(404, "Not Found", "u")
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        workflows = [call.args[1] for call in self.api.dispatch_workflow.call_args_list]
        self.assertEqual(workflows, [dispatch.REPO_NEW_WORKFLOW])

    def test_register_failure_is_not_masked_by_variable_bridge(self) -> None:
        # Ошибка target-register не подавляется: bridge не ставится, target-лейбл
        # не выдаётся, issue остаётся в очереди для идемпотентного повтора.
        self.api.get_repo.return_value = {"default_branch": "main"}
        self.api.dispatch_workflow.side_effect = HarnessError("no permission")
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.api.set_variable.assert_not_called()
        added = [label for call in self.api.add_labels.call_args_list for label in call.args[2]]
        self.assertNotIn("target:harness-notes", added)
        bodies = [call.args[2] for call in self.api.comment.call_args_list]
        self.assertFalse(any("triage — нужен оператор" in body for body in bodies))
        self.assertTrue(any("target-register" in body for body in bodies), bodies)

    def test_bridge_is_not_proof_of_registration(self) -> None:
        # BR-2: мост есть, но ни манифеста, ни PR — регистрацию повторяем.
        # Мост указывает на ЭТОТ же репозиторий (свой target на повторном
        # triage, #276-гейт коллизии alias), но durable-признаков нет.
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "2",
            "HARNESS_TARGET_HARNESS_NOTES": json.dumps(
                {"alias": "harness-notes", "repo": "o/harness-notes"}
            ),
        }.get(name)
        dispatch._triage_create_repo(
            self.api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )
        workflows = [call.args[1] for call in self.api.dispatch_workflow.call_args_list]
        self.assertIn(dispatch.TARGET_REGISTER_WORKFLOW, workflows)

    def test_open_registration_pr_skips_register(self) -> None:
        # BR-2: открытый PR регистрации — durable-признак, повтор не нужен.
        def get(path, *args, **kwargs):
            if "/contents/targets/" in str(path):
                raise GitHubError(404, "Not Found", "u")
            if "/pulls?" in str(path):
                return [{"number": 77}]
            return {}

        self.api.get.side_effect = get
        dispatch._triage_create_repo(
            self.api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )
        workflows = [call.args[1] for call in self.api.dispatch_workflow.call_args_list]
        self.assertNotIn(dispatch.TARGET_REGISTER_WORKFLOW, workflows)
        self.api.set_variable.assert_not_called()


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
