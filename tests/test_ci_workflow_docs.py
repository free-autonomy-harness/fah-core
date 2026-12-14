"""Проводка docs-проверки в core/.github/workflows/ci.yml.

Подготовка consumer-switch на check_docs из fah-docs: CI чекаутит
fah-docs по закреплённому ref и прогоняет его скрипт в shadow-режиме
(continue-on-error); локальный scripts/check_docs.py удалён вместе
с docs/ (переехали в fah-docs) — здесь фиксируем текущую конфигурацию
после удаления локальной копии.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
FAH_DOCS_REF = "2087d09ceb759728fd28951ae24d94845d9d2b8e"
BAD_INTERPOLATION = re.compile(r"\$\{\{\s*(inputs\.|github\.event\.inputs\.)")


class CiDocsWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        self.steps = self.data["jobs"]["test"]["steps"]
        self.names = [step.get("name") for step in self.steps]

    def _step(self, name: str) -> dict:
        return next(step for step in self.steps if step.get("name") == name)

    def test_fah_docs_checkout_is_pinned(self) -> None:
        step = self._step("Checkout fah-docs (docs check, shadow)")
        self.assertEqual(step["uses"], "actions/checkout@v4")
        with_block = step["with"]
        self.assertEqual(with_block["repository"], "free-autonomy-harness/fah-docs")
        self.assertEqual(with_block["ref"], FAH_DOCS_REF)
        self.assertRegex(with_block["ref"], r"^[0-9a-f]{40}$")
        self.assertEqual(with_block["path"], "fah-docs-checkout")
        self.assertEqual(with_block["persist-credentials"], False)

    def test_fah_docs_docs_check_runs_in_shadow(self) -> None:
        step = self._step("Docs check (fah-docs, shadow)")
        self.assertEqual(step.get("continue-on-error"), True)
        self.assertIn("fah-docs-checkout/scripts/check_docs.py", step["run"])
        self.assertIn("--root .", step["run"])

    def test_local_docs_check_removed(self) -> None:
        self.assertNotIn("Docs check", self.names)
        # Локальный скрипт удалён вместе с docs/: остался только shadow
        # из fah-docs выше.
        self.assertFalse((ROOT / "scripts" / "check_docs.py").exists())

    def test_step_order(self) -> None:
        checkout_at = self.names.index("Checkout fah-docs (docs check, shadow)")
        shadow_at = self.names.index("Docs check (fah-docs, shadow)")
        config_at = self.names.index("Config check")
        unit_at = self.names.index("Unit tests")
        self.assertLess(unit_at, checkout_at)
        self.assertLess(checkout_at, shadow_at)
        self.assertLess(shadow_at, config_at)

    def test_no_input_interpolation_in_run_blocks(self) -> None:
        problems = []
        for step in self.steps:
            run = step.get("run")
            if isinstance(run, str):
                for match in BAD_INTERPOLATION.finditer(run):
                    problems.append(f"{step.get('name')}: {match.group(0)}")
        self.assertEqual(problems, [], "inputs только через env: " + "; ".join(problems))

    def test_workflow_permissions_are_read_only_by_default(self) -> None:
        self.assertEqual(self.data["permissions"], {"contents": "read"})


if __name__ == "__main__":
    unittest.main()
