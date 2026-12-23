"""Reconcile rename репозитория target'а: alias/labels stable, меняется только repo.

Решение владельца: при переименовании GitHub-репозитория (живой кейс
``oauth-worker-tool`` → ``dev-oauth``) манифест ``targets/<alias>.yml``
сохраняет имя файла и alias, а обновляется только поле ``repo:``. Детект --
``GET /repos/<repo>`` с redirect'ом на актуальный ``full_name``; любая
неоднозначность/ошибка API -- fail-closed (ничего не меняем).
"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import target_register  # noqa: E402
from scripts.common import GitHubError, HarnessError  # noqa: E402

WORKFLOW = ROOT / ".github" / "workflows" / "target-register.yml"

MANIFEST = """\
# Target `notes`: серверный воркер, не node-app и не сайт.
repo: "o/old-notes"
branch: "main"
require_native_ci: true
require_external_verify: true
auto_labels: ["allow-tests"]
verify:
  - name: unit-tests
    run: npm test
    timeout_seconds: 120
"""


class FakeApi:
    """Минимальная поверхность GitHub для reconcile: rename-карта + variables."""

    api = "https://api.github.com"

    def __init__(self, renames=None, errors=None, variables=None) -> None:
        self.renames = dict(renames or {})
        self.errors = dict(errors or {})
        self.variables = dict(variables or {})
        self.set_calls: list[tuple[str, str, str]] = []
        self.get_repo_calls: list[str] = []

    def get_repo(self, repo: str):
        self.get_repo_calls.append(repo)
        if repo in self.errors:
            raise self.errors[repo]
        full = self.renames.get(repo, repo)
        return {
            "full_name": full,
            "default_branch": "main",
            "url": f"https://api.github.com/repos/{full}",
        }

    def get_variable(self, repo: str, name: str):
        return self.variables.get(name)

    def set_variable(self, repo: str, name: str, value: str) -> None:
        self.set_calls.append((repo, name, value))
        self.variables[name] = value


class RenameManifestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def _write(self, text: str = MANIFEST, alias: str = "notes") -> Path:
        path = self.dir / f"{alias}.yml"
        path.write_text(text, encoding="utf-8")
        return path

    def test_rename_updates_only_repo_and_keeps_alias(self) -> None:
        path = self._write()
        api = FakeApi({"o/old-notes": "o/new-notes"})

        report = target_register.reconcile_renames(api, self.dir)

        self.assertEqual(report.errors, [])
        self.assertEqual(report.refused, [])
        self.assertEqual([item["alias"] for item in report.renamed], ["notes"])
        self.assertTrue(report.renamed[0]["applied"])
        self.assertTrue(path.exists(), "имя файла не меняется")
        # Прочие поля, комментарии и форматирование сохранены байт-в-байт.
        self.assertEqual(
            path.read_text(encoding="utf-8"),
            MANIFEST.replace('"o/old-notes"', '"o/new-notes"'),
        )

    def test_no_rename_is_noop(self) -> None:
        path = self._write()
        api = FakeApi()

        report = target_register.reconcile_renames(api, self.dir)

        self.assertEqual(report.renamed, [])
        self.assertEqual(report.unchanged, ["notes"])
        self.assertEqual(path.read_text(encoding="utf-8"), MANIFEST)
        self.assertEqual(api.set_calls, [])

    def test_foreign_owner_refused_by_default(self) -> None:
        path = self._write()
        api = FakeApi({"o/old-notes": "other/new-notes"})

        report = target_register.reconcile_renames(api, self.dir)

        self.assertEqual(report.renamed, [])
        self.assertEqual(len(report.refused), 1)
        self.assertIn("--allow-owner", report.refused[0]["reason"])
        self.assertEqual(path.read_text(encoding="utf-8"), MANIFEST)

    def test_allow_owner_applies_transfer(self) -> None:
        path = self._write()
        api = FakeApi({"o/old-notes": "other/new-notes"})

        report = target_register.reconcile_renames(api, self.dir, allow_owner=True)

        self.assertEqual(report.refused, [])
        self.assertEqual(report.renamed[0]["new_repo"], "other/new-notes")
        self.assertIn('repo: "other/new-notes"', path.read_text(encoding="utf-8"))

    def test_api_error_fails_closed(self) -> None:
        path = self._write()
        api = FakeApi(errors={"o/old-notes": GitHubError(500, "boom", "u")})

        report = target_register.reconcile_renames(api, self.dir)

        self.assertEqual(report.renamed, [])
        self.assertTrue(report.errors)
        self.assertEqual(path.read_text(encoding="utf-8"), MANIFEST)

    def test_malformed_full_name_fails_closed(self) -> None:
        path = self._write()
        api = FakeApi({"o/old-notes": "no-slash"})

        report = target_register.reconcile_renames(api, self.dir)

        self.assertEqual(report.renamed, [])
        self.assertTrue(report.errors)
        self.assertEqual(path.read_text(encoding="utf-8"), MANIFEST)

    def test_missing_full_name_fails_closed(self) -> None:
        path = self._write()
        api = FakeApi()
        api.get_repo = lambda repo: {"default_branch": "main"}  # type: ignore[method-assign]

        report = target_register.reconcile_renames(api, self.dir)

        self.assertEqual(report.renamed, [])
        self.assertTrue(report.errors)
        self.assertEqual(path.read_text(encoding="utf-8"), MANIFEST)

    def test_cross_host_response_fails_closed(self) -> None:
        # Redirect обязан остаться на своём API-хосте: чужому хосту не верим.
        path = self._write()
        api = FakeApi()
        api.get_repo = lambda repo: {  # type: ignore[method-assign]
            "full_name": "o/new-notes",
            "url": "https://evil.example/repos/o/new-notes",
        }

        report = target_register.reconcile_renames(api, self.dir)

        self.assertEqual(report.renamed, [])
        self.assertTrue(report.errors)
        self.assertEqual(path.read_text(encoding="utf-8"), MANIFEST)

    def test_dry_run_writes_nothing(self) -> None:
        path = self._write()
        api = FakeApi({"o/old-notes": "o/new-notes"})

        report = target_register.reconcile_renames(api, self.dir, dry_run=True)

        self.assertEqual([item["alias"] for item in report.renamed], ["notes"])
        self.assertFalse(report.renamed[0]["applied"])
        self.assertTrue(report.dry_run)
        self.assertEqual(path.read_text(encoding="utf-8"), MANIFEST)
        self.assertEqual(api.set_calls, [])

    def test_second_run_is_idempotent(self) -> None:
        path = self._write()
        api = FakeApi({"o/old-notes": "o/new-notes"})
        target_register.reconcile_renames(api, self.dir)
        after_first = path.read_text(encoding="utf-8")

        report = target_register.reconcile_renames(api, self.dir)

        self.assertEqual(report.renamed, [])
        self.assertEqual(report.unchanged, ["notes"])
        self.assertEqual(path.read_text(encoding="utf-8"), after_first)

    def test_alias_filter_scans_only_requested(self) -> None:
        self._write()
        self._write(
            MANIFEST.replace("notes", "other").replace("o/old-notes", "o/other"),
            alias="other",
        )
        api = FakeApi()

        report = target_register.reconcile_renames(api, self.dir, alias="notes")

        self.assertEqual(report.aliases, ["notes"])
        self.assertEqual(api.get_repo_calls, ["o/old-notes"])

    def test_unknown_alias_filter_raises(self) -> None:
        with self.assertRaises(HarnessError):
            target_register.reconcile_renames(FakeApi(), self.dir, alias="ghost")

    def test_manifest_declaring_other_alias_fails_closed(self) -> None:
        path = self._write(
            MANIFEST.replace('repo: "o/old-notes"', 'alias: other\nrepo: "o/old-notes"')
        )
        api = FakeApi({"o/old-notes": "o/new-notes"})

        report = target_register.reconcile_renames(api, self.dir)

        self.assertEqual(report.renamed, [])
        self.assertTrue(report.errors)
        self.assertIn("alias", report.errors[0])
        self.assertIn('repo: "o/old-notes"', path.read_text(encoding="utf-8"))

    def test_single_quoted_style_preserved(self) -> None:
        path = self._write("repo: 'o/old-notes'\nbranch: main\n")
        api = FakeApi({"o/old-notes": "o/new-notes"})

        target_register.reconcile_renames(api, self.dir)

        self.assertIn("repo: 'o/new-notes'", path.read_text(encoding="utf-8"))

    def test_unquoted_style_preserved(self) -> None:
        path = self._write("repo: o/old-notes  # адрес\nbranch: main\n")
        api = FakeApi({"o/old-notes": "o/new-notes"})

        target_register.reconcile_renames(api, self.dir)

        self.assertIn(
            "repo: o/new-notes  # адрес", path.read_text(encoding="utf-8")
        )


class RenameBridgeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        (self.dir / "notes.yml").write_text(MANIFEST, encoding="utf-8")

    def _run(self, variables, **kwargs):
        api = FakeApi({"o/old-notes": "o/new-notes"}, variables=variables)
        report = target_register.reconcile_renames(
            api, self.dir, bridge_repo="o/core", **kwargs
        )
        return api, report

    def test_bridge_pointing_to_old_repo_is_updated(self) -> None:
        api, report = self._run(
            {
                "HARNESS_TARGET_NOTES": json.dumps(
                    {"alias": "notes", "repo": "o/old-notes"}
                )
            }
        )
        self.assertEqual(report.bridges_updated, ["HARNESS_TARGET_NOTES"])
        repo, name, value = api.set_calls[0]
        self.assertEqual((repo, name), ("o/core", "HARNESS_TARGET_NOTES"))
        payload = json.loads(value)
        self.assertEqual(payload["repo"], "o/new-notes")
        self.assertEqual(payload["alias"], "notes")

    def test_bridge_of_other_alias_is_kept(self) -> None:
        api, report = self._run(
            {
                "HARNESS_TARGET_NOTES": json.dumps(
                    {"alias": "other", "repo": "o/old-notes"}
                )
            }
        )
        self.assertEqual(api.set_calls, [])
        self.assertEqual(report.bridges_kept, ["HARNESS_TARGET_NOTES"])

    def test_bridge_with_other_repo_is_kept(self) -> None:
        api, report = self._run(
            {
                "HARNESS_TARGET_NOTES": json.dumps(
                    {"alias": "notes", "repo": "o/elsewhere"}
                )
            }
        )
        self.assertEqual(api.set_calls, [])
        self.assertEqual(report.bridges_kept, ["HARNESS_TARGET_NOTES"])

    def test_absent_bridge_is_noop(self) -> None:
        api, report = self._run({})
        self.assertEqual(api.set_calls, [])
        self.assertEqual(report.bridges_updated, [])

    def test_unreadable_bridge_is_kept(self) -> None:
        api, report = self._run({"HARNESS_TARGET_NOTES": "{not json"})
        self.assertEqual(api.set_calls, [])
        self.assertEqual(report.bridges_kept, ["HARNESS_TARGET_NOTES"])

    def test_dry_run_plans_bridge_but_does_not_write(self) -> None:
        api, report = self._run(
            {
                "HARNESS_TARGET_NOTES": json.dumps(
                    {"alias": "notes", "repo": "o/old-notes"}
                )
            },
            dry_run=True,
        )
        self.assertEqual(report.bridges_updated, ["HARNESS_TARGET_NOTES"])
        self.assertEqual(api.set_calls, [])

    def test_bridge_read_error_is_reported(self) -> None:
        api = FakeApi({"o/old-notes": "o/new-notes"})
        api.get_variable = mock.Mock(  # type: ignore[method-assign]
            side_effect=GitHubError(500, "boom", "u")
        )
        report = target_register.reconcile_renames(
            api, self.dir, bridge_repo="o/core"
        )
        self.assertEqual(report.bridges_kept, ["HARNESS_TARGET_NOTES"])
        self.assertTrue(report.errors)


DISABLED_MANIFEST = """\
# Архивный проект (удалён решением владельца) -- фикстура для тестов.
enabled: false
alias: notes
repo: "o/deleted-notes"
branch: main
"""


class DisabledTargetTest(unittest.TestCase):
    """enabled: false -- архив/фикстура: не сканируется и не краснит режим."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def _write(self, alias: str, text: str) -> Path:
        path = self.dir / f"{alias}.yml"
        path.write_text(text, encoding="utf-8")
        return path

    def test_disabled_target_with_404_is_skipped(self) -> None:
        self._write("notes", DISABLED_MANIFEST)
        api = FakeApi(errors={"o/deleted-notes": GitHubError(404, "Not Found", "u")})

        report = target_register.reconcile_renames(api, self.dir)

        self.assertEqual(report.skipped, ["notes"])
        self.assertEqual(report.errors, [])
        self.assertEqual(report.renamed, [])
        # Выключенный target даже не дергает API.
        self.assertEqual(api.get_repo_calls, [])

    def test_disabled_without_alias_field_is_skipped(self) -> None:
        self._write("notes", DISABLED_MANIFEST.replace("alias: notes\n", ""))
        api = FakeApi(errors={"o/deleted-notes": GitHubError(404, "Not Found", "u")})

        report = target_register.reconcile_renames(api, self.dir)

        self.assertEqual(report.skipped, ["notes"])
        self.assertEqual(report.errors, [])

    def test_enabled_target_with_404_is_error(self) -> None:
        # Поля enabled нет -> target включён (семантика dispatch/daily).
        self._write("notes", MANIFEST.replace('"o/old-notes"', '"o/gone-notes"'))
        api = FakeApi(errors={"o/gone-notes": GitHubError(404, "Not Found", "u")})

        report = target_register.reconcile_renames(api, self.dir)

        self.assertEqual(report.skipped, [])
        self.assertTrue(report.errors)
        self.assertIn("404", report.errors[0])

    def test_explicit_enabled_true_with_404_is_error(self) -> None:
        self._write(
            "notes",
            MANIFEST.replace('repo: ', 'enabled: true\nrepo: ', 1),
        )
        api = FakeApi(errors={"o/old-notes": GitHubError(404, "Not Found", "u")})

        report = target_register.reconcile_renames(api, self.dir)

        self.assertEqual(report.skipped, [])
        self.assertTrue(report.errors)

    def test_mixed_set_skips_disabled_and_reconciles_enabled(self) -> None:
        disabled = self._write("notes", DISABLED_MANIFEST)
        disabled_text = disabled.read_text(encoding="utf-8")
        enabled = self._write(
            "other",
            MANIFEST.replace("notes", "other").replace("o/old-notes", "o/old-other"),
        )
        api = FakeApi(
            {"o/old-other": "o/new-other"},
            errors={"o/deleted-notes": GitHubError(404, "Not Found", "u")},
        )

        report = target_register.reconcile_renames(api, self.dir)

        self.assertEqual(report.skipped, ["notes"])
        self.assertEqual(report.errors, [])
        self.assertEqual([item["alias"] for item in report.renamed], ["other"])
        self.assertIn('repo: "o/new-other"', enabled.read_text(encoding="utf-8"))
        self.assertEqual(disabled.read_text(encoding="utf-8"), disabled_text)

    def test_json_report_includes_skipped(self) -> None:
        self._write("notes", DISABLED_MANIFEST)
        api = FakeApi(errors={"o/deleted-notes": GitHubError(404, "Not Found", "u")})

        payload = target_register.reconcile_renames(api, self.dir).as_dict()

        self.assertEqual(payload["skipped"], ["notes"])
        self.assertEqual(payload["errors"], [])

    def test_dry_run_skips_disabled_without_writes(self) -> None:
        path = self._write("notes", DISABLED_MANIFEST)
        api = FakeApi(errors={"o/deleted-notes": GitHubError(404, "Not Found", "u")})

        report = target_register.reconcile_renames(api, self.dir, dry_run=True)

        self.assertEqual(report.skipped, ["notes"])
        self.assertEqual(report.errors, [])
        self.assertEqual(path.read_text(encoding="utf-8"), DISABLED_MANIFEST)


class RenameCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        (self.dir / "notes.yml").write_text(MANIFEST, encoding="utf-8")

    def _main(self, api, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.object(target_register, "GitHub", return_value=api), \
             mock.patch.object(target_register, "TARGETS_DIR", self.dir), \
             redirect_stdout(out):
            rc = target_register.main(["reconcile-renames", "--repo", "o/core", *argv])
        return rc, out.getvalue()

    def test_json_dry_run_reports_plan_without_writes(self) -> None:
        api = FakeApi({"o/old-notes": "o/new-notes"})
        rc, output = self._main(api, "--dry-run", "--json")
        self.assertEqual(rc, 0)
        payload = json.loads(output)
        self.assertEqual(payload["renamed"][0]["alias"], "notes")
        self.assertEqual(payload["renamed"][0]["new_repo"], "o/new-notes")
        self.assertTrue(payload["dry_run"])
        self.assertTrue(payload["owner_steps"])
        self.assertEqual(api.set_calls, [])
        self.assertEqual(
            (self.dir / "notes.yml").read_text(encoding="utf-8"), MANIFEST
        )

    def test_api_error_exits_nonzero(self) -> None:
        api = FakeApi(errors={"o/old-notes": GitHubError(500, "boom", "u")})
        rc, output = self._main(api, "--json")
        self.assertEqual(rc, 1)
        self.assertTrue(json.loads(output)["errors"])

    def test_owner_refusal_exits_nonzero(self) -> None:
        api = FakeApi({"o/old-notes": "other/new-notes"})
        rc, output = self._main(api, "--json")
        self.assertEqual(rc, 1)
        self.assertTrue(json.loads(output)["refused"])

    def test_json_out_file_is_written(self) -> None:
        api = FakeApi({"o/old-notes": "o/new-notes"})
        report_path = self.dir / "report.json"
        rc, _ = self._main(api, "--dry-run", "--json", "--json-out", str(report_path))
        self.assertEqual(rc, 0)
        payload = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["renamed"][0]["new_repo"], "o/new-notes")

    def test_disabled_target_404_exits_zero(self) -> None:
        (self.dir / "notes.yml").write_text(DISABLED_MANIFEST, encoding="utf-8")
        api = FakeApi(errors={"o/deleted-notes": GitHubError(404, "Not Found", "u")})
        rc, output = self._main(api, "--json")
        self.assertEqual(rc, 0)
        payload = json.loads(output)
        self.assertEqual(payload["skipped"], ["notes"])
        self.assertEqual(payload["errors"], [])


class RenameWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        import yaml

        self.text = WORKFLOW.read_text(encoding="utf-8")
        self.data = yaml.safe_load(self.text)

    def _on(self) -> dict:
        return self.data.get("on", self.data.get(True))

    def _rename_text(self) -> str:
        job = self.data["jobs"]["reconcile-renames"]
        return "\n".join(str(step.get("run") or "") for step in job["steps"])

    def test_mode_input_and_rename_job_exist(self) -> None:
        inputs = self._on()["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["mode"]["options"], ["register", "reconcile-renames"])
        self.assertEqual(inputs["mode"]["default"], "register")
        job = self.data["jobs"]["reconcile-renames"]
        self.assertIn("inputs.mode == 'reconcile-renames'", str(job["if"]))
        # Регистрация не запускается в rename-режиме (гейт на шаге манифеста).
        register_steps = self.data["jobs"]["register"]["steps"]
        manifest = next(
            step for step in register_steps if step.get("name") == "Write manifest and branch"
        )
        self.assertEqual(manifest["if"], "inputs.mode == 'register'")

    def test_rename_job_reuses_registration_branch_and_pr_mechanism(self) -> None:
        text = self._rename_text()
        self.assertIn("reconcile-renames", text)
        self.assertIn("harness/target-register/$alias", text)
        self.assertIn("gh pr list", text)
        self.assertIn("gh pr create", text)
        self.assertIn("--json-out", text)
        self.assertIn("git push -f origin \"$branch\"", text)

    def test_rename_pr_body_is_alias_stable_with_owner_steps(self) -> None:
        text = self._rename_text()
        self.assertIn("repo renamed", text)
        self.assertIn("stable", text)
        self.assertIn("token scopes", text)
        self.assertIn("repositories:", text)
        self.assertIn("Pages", text)
        # Значения repo/url в owner-шагах не печатаются: только маркеры.
        self.assertIn("значения не печатаются", text)

    def test_rename_job_does_not_merge_or_dispatch(self) -> None:
        text = self._rename_text()
        self.assertNotIn("gh pr merge", text)
        self.assertNotIn("/dispatches", text)

    def test_rename_job_is_main_only(self) -> None:
        job = self.data["jobs"]["reconcile-renames"]
        condition = str(job["if"])
        self.assertIn("github.ref == 'refs/heads/main'", condition)


if __name__ == "__main__":
    unittest.main()
