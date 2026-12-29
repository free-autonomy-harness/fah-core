"""Регрессии wiring «Хроники» (P4.1) в core/.github/workflows/chronicle.yml.

Проверяем то, что нельзя увидеть в unit-тестах скрипта: порядок шагов,
inputs только через env (CV103), права App-токенов и отсутствие merge.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "chronicle.yml"
BAD_INTERPOLATION = re.compile(r"\$\{\{\s*(inputs\.|github\.event\.inputs\.)")


class ChronicleWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        self.steps = self.data["jobs"]["chronicle"]["steps"]
        self.names = [step.get("name") for step in self.steps]

    def _step(self, name: str) -> dict:
        return next(step for step in self.steps if step.get("name") == name)

    def test_triggers_manual_and_schedule(self) -> None:
        triggers = self.data.get("on", self.data.get(True))
        self.assertIn("workflow_dispatch", triggers)
        self.assertIn("schedule", triggers)
        self.assertTrue(triggers["schedule"][0]["cron"])

    def test_inputs_live_under_workflow_dispatch_not_workflow_run(self) -> None:
        """P3: inputs поддерживаются только workflow_dispatch."""
        triggers = self.data.get("on", self.data.get(True))
        dispatch = triggers["workflow_dispatch"]
        self.assertIsInstance(dispatch, dict)
        self.assertIn("inputs", dispatch)
        expected = {
            "date", "issue_repo", "diary_issue", "chronicle_repo",
            "base_branch", "publish", "force_merge",
        }
        self.assertEqual(set(dispatch["inputs"]), expected)
        for name, spec in dispatch["inputs"].items():
            self.assertIn("type", spec, name)
            self.assertIn("default", spec, name)
        # workflow_run не имеет (невалидного) блока inputs.
        self.assertNotIn("inputs", triggers["workflow_run"])
        self.assertEqual(triggers["workflow_run"]["types"], ["completed"])

    def test_inputs_are_not_interpolated_in_run_blocks(self) -> None:
        problems = []
        for step in self.steps:
            run = step.get("run")
            if isinstance(run, str):
                for match in BAD_INTERPOLATION.finditer(run):
                    problems.append(f"{step.get('name')}: {match.group(0)}")
        self.assertEqual(problems, [], "inputs только через env: " + "; ".join(problems))

    def test_workflow_installs_requirements_before_collect(self) -> None:
        """S1: зависимости ставятся до collect-шага (иначе нет PyYAML)."""
        install = self._step("Install dependencies")
        self.assertIn("python -m pip install -r requirements.txt", install["run"])
        install_at = self.names.index("Install dependencies")
        day_at = self.names.index("Collect day (fah-core → YYYY-MM/YYYY-MM-DD.md)")
        self.assertLess(install_at, day_at)

    def test_day_step_uses_env_inputs(self) -> None:
        step = self._step("Collect day (fah-core → YYYY-MM/YYYY-MM-DD.md)")
        self.assertIn("python scripts/chronicle.py day", step["run"])
        self.assertIn('--issue-repo "$ISSUE_REPO"', step["run"])
        self.assertIn('--diary-issue "$DIARY_ISSUE"', step["run"])
        self.assertIn('--date "$DAY"', step["run"])
        self.assertIn('--out "$OUT"', step["run"])
        env = step["env"]
        self.assertEqual(env["ISSUE_REPO"], "${{ github.event.inputs.issue_repo || format('{0}/fah-core', github.repository_owner) }}")
        self.assertEqual(env["DIARY_ISSUE"], "${{ github.event.inputs.diary_issue || '15' }}")
        self.assertEqual(env["DAY"], "${{ github.event.inputs.date || '' }}")
        self.assertIn("GH_TOKEN", env)

    def test_site_step_after_day(self) -> None:
        day_at = self.names.index("Collect day (fah-core → YYYY-MM/YYYY-MM-DD.md)")
        site_at = self.names.index("Build site (index.html по дереву месячных md)")
        sync_at = self.names.index("Publish to chronicle repo (branch + PR)")
        self.assertLess(day_at, site_at)
        self.assertLess(site_at, sync_at)
        site = self._step("Build site (index.html по дереву месячных md)")
        self.assertIn("python scripts/chronicle.py site", site["run"])
        self.assertIn('--out "$OUT"', site["run"])

    def test_published_tree_is_restored_before_day(self) -> None:
        """Без восстановления опубликованного дерева сайт знал бы один день."""
        restore_at = self.names.index("Restore published chronicle tree")
        merge_at = self.names.index("Merge restored tree into local chronicle")
        day_at = self.names.index("Collect day (fah-core → YYYY-MM/YYYY-MM-DD.md)")
        site_at = self.names.index("Build site (index.html по дереву месячных md)")
        self.assertLess(restore_at, merge_at)
        self.assertLess(merge_at, day_at)
        self.assertLess(day_at, site_at)
        restore = self._step("Restore published chronicle tree")
        self.assertEqual(restore["continue-on-error"], True)
        self.assertEqual(restore["with"]["path"], "chronicle-remote")
        merge = self._step("Merge restored tree into local chronicle")
        self.assertIn("chronicle-remote/[0-9][0-9][0-9][0-9]-[0-9][0-9]", merge["run"])
        self.assertIn("cp -r", merge["run"])
        self.assertIn("index.html", merge["run"])

    def test_sync_step_publishes_and_merges_own_pr(self) -> None:
        # Автономный режим (решение владельца 2026-12-08): sync мержит свой PR.
        step = self._step("Publish to chronicle repo (branch + PR)")
        self.assertIn("python scripts/chronicle.py sync", step["run"])
        self.assertIn('--repo "$CHRONICLE_REPO"', step["run"])
        self.assertIn('--base "$BASE_BRANCH"', step["run"])
        self.assertIn("--merge", step["run"])
        self.assertIn("GH_TOKEN", step["env"])

    def test_sync_step_is_additive(self) -> None:
        """--prune не передаётся: sync не стирает опубликованную историю."""
        step = self._step("Publish to chronicle repo (branch + PR)")
        self.assertNotIn("--prune", step["run"])

    def test_no_actions_runs_are_collected(self) -> None:
        """P4.6: фоновые прогоны Actions в хронику не попадают."""
        for step in self.steps:
            self.assertNotIn("/actions/runs", str(step.get("run") or ""))
            self.assertNotIn("permission-actions", step.get("with") or {})

    def test_app_tokens_have_least_privilege(self) -> None:
        core = self._step("Core read token")
        self.assertEqual(core["with"]["permission-issues"], "read")
        # Прогоны Actions в хронику больше не попадают (P4.6) — права на
        # actions не нужны.
        self.assertNotIn("permission-actions", core["with"])
        chronicle = self._step("Chronicle write token")
        self.assertEqual(chronicle["with"]["permission-contents"], "write")
        self.assertEqual(chronicle["with"]["permission-pull-requests"], "write")
        # токен репозитория-хроники создаётся на имя репо, а не на core
        self.assertEqual(chronicle["with"]["owner"], "${{ github.repository_owner }}")
        self.assertEqual(chronicle["with"]["repositories"], "${{ steps.repos.outputs.name }}")

    def test_workflow_permissions_are_read_only_by_default(self) -> None:
        self.assertEqual(self.data["permissions"], {"contents": "read"})

    def test_artifact_uploaded_even_on_failure(self) -> None:
        step = self._step("Upload chronicle tree")
        self.assertEqual(step["if"], "always()")
        self.assertEqual(step["with"]["path"], "chronicle/")


if __name__ == "__main__":
    unittest.main()
