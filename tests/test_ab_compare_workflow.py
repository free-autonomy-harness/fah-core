"""Регрессии read-only `core / ab-compare`: consumer-switch на ab_compare из fah-shell@main."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows" / "ab-compare.yml"


class AbCompareWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = WF.read_text(encoding="utf-8")
        self.doc = yaml.safe_load(self.text)
        self.on = self.doc.get("on", self.doc.get(True))
        self.steps = self.doc["jobs"]["compare"]["steps"]

    def _step(self, name: str) -> dict:
        matches = [step for step in self.steps if step.get("name") == name]
        self.assertEqual(len(matches), 1, name)
        return matches[0]

    def _token_step(self, step_id: str) -> dict:
        matches = [step for step in self.steps if step.get("id") == step_id]
        self.assertEqual(len(matches), 1, step_id)
        return matches[0]

    def test_only_manual_read_only(self) -> None:
        self.assertEqual(list(self.on), ["workflow_dispatch"])
        self.assertEqual(self.doc["permissions"], {"contents": "read"})
        self.assertNotIn("schedule", self.on)

    def test_downloads_artifacts_and_compares(self) -> None:
        self.assertIn("python scripts/ab_download_reports.py", self.text)
        self.assertIn("python fah-shell/scripts/ab_compare.py", self.text)
        self.assertNotIn("python scripts/ab_compare.py", self.text)
        self.assertIn("ab_compare.json", self.text)
        self.assertIn("ab_compare.md", self.text)
        self.assertIn("ab-comparison", self.text)

    def test_compare_runs_from_fah_shell_checkout(self) -> None:
        self.assertEqual(self.text.count("python fah-shell/scripts/ab_compare.py"), 2)
        step = self._step("Compare baseline vs retrieved")
        self.assertIn("fah-shell/scripts/ab_compare.py", step["run"])
        self.assertNotIn("python scripts/ab_compare.py", step["run"])

    def test_checks_out_core_and_fah_shell_main_explicitly(self) -> None:
        checkouts = [
            s
            for s in self.steps
            if str(s.get("uses", "")).startswith("actions/checkout@")
        ]
        self.assertEqual(len(checkouts), 2)
        core = [s for s in checkouts if "repository" not in (s.get("with") or {})]
        leaf = [s for s in checkouts if (s.get("with") or {}).get("repository")]
        self.assertEqual(len(core), 1)
        self.assertFalse(core[0]["with"]["persist-credentials"])
        self.assertEqual(len(leaf), 1)
        with_block = leaf[0]["with"]
        self.assertEqual(with_block["repository"], "${{ format('{0}/fah-shell', github.repository_owner) }}")
        self.assertEqual(with_block["ref"], "main")
        self.assertEqual(with_block["path"], "fah-shell")
        self.assertEqual(
            with_block["token"], "${{ steps.fah-shell-token.outputs.token }}"
        )
        self.assertFalse(with_block["persist-credentials"])

    def test_fah_shell_token_is_read_only_and_scoped(self) -> None:
        token = self._token_step("fah-shell-token")
        self.assertTrue(
            str(token["uses"]).startswith("actions/create-github-app-token@")
        )
        self.assertEqual(token["with"]["repositories"], "fah-shell")
        self.assertEqual(token["with"]["permission-contents"], "read")
        self.assertEqual(token["with"]["app-id"], "${{ secrets.APP_ID }}")
        self.assertEqual(
            token["with"]["private-key"], "${{ secrets.APP_PRIVATE_KEY }}"
        )
        # Leaf-токен не должен уметь читать core-артефакты: это scope core-токена.
        self.assertNotIn("permission-actions", token["with"])

    def test_downloader_stays_in_core(self) -> None:
        # Граница: качает core-артефакты только core-скрипт своим core-токеном.
        step = self._step("Download all batch reports")
        self.assertIn("python scripts/ab_download_reports.py", step["run"])
        self.assertNotIn("fah-shell/scripts/ab_download_reports.py", step["run"])
        self.assertEqual(step["env"]["REPO"], "${{ github.repository }}")
        self.assertEqual(
            step["env"]["GH_TOKEN"], "${{ steps.app-token.outputs.token }}"
        )

    def test_token_is_core_only_actions_read(self) -> None:
        step = self._token_step("app-token")
        self.assertEqual(step["with"]["permission-actions"], "read")
        self.assertEqual(step["with"]["repositories"], "${{ github.event.repository.name }}")
        self.assertNotIn("permission-contents", step["with"])

    def test_no_ab_report_or_probe_budget_in_workflow(self) -> None:
        # ab_report/probe_budget остаются в core и этим workflow не запускаются.
        self.assertNotIn("ab_report.py", self.text)
        self.assertNotIn("probe_budget", self.text)

    def test_no_inputs_interpolated_into_run(self) -> None:
        for step in self.steps:
            run = step.get("run") or ""
            self.assertIsNone(re.search(r"\$\{\{\s*inputs\.", run), step.get("name"))

    def test_limits_validated(self) -> None:
        self.assertIn('LIMIT" -lt 1', self.text)
        self.assertIn('LIMIT" -gt 100', self.text)
        self.assertIn('MIN_PAIRS" -lt 1', self.text)


if __name__ == "__main__":
    unittest.main()
