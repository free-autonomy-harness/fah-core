"""Проводка docs-проверки в core/.github/workflows/ci.yml после C2.

Документация переехала в fah-docs. Эта часть сплита #282 удаляет локальный
scripts/check_docs.py и его проводку в CI (оригиналы docs/ в core удаляются
остальными частями сплита). Shadow-шаг fah-docs из core CI убран:
check_docs листа ждёт guides/CAPABILITIES.md и REQUIRED_GUIDES, которых
в core-дереве нет, поэтому shadow не мог быть зелёным. Локальный Docs check
тоже убран вместе со скриптом; нового link-check в этой задаче не заводим.
CI гоняет только Unit tests и Config check.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
BAD_INTERPOLATION = re.compile(r"\$\{\{\s*(inputs\.|github\.event\.inputs\.)")


class CiDocsWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        self.steps = self.data["jobs"]["test"]["steps"]
        self.names = [step.get("name") for step in self.steps]

    def _step(self, name: str) -> dict:
        return next(step for step in self.steps if step.get("name") == name)

    def test_no_fah_docs_checkout(self) -> None:
        for step in self.steps:
            with_block = step.get("with") or {}
            self.assertNotEqual(
                with_block.get("repository"),
                "free-autonomy-harness/fah-docs",
                step.get("name"),
            )
            run = step.get("run") or ""
            self.assertNotIn("fah-docs-checkout", run)
        self.assertNotIn("Checkout fah-docs (docs check, shadow)", self.names)
        self.assertNotIn("Docs check (fah-docs, shadow)", self.names)

    def test_no_local_docs_check(self) -> None:
        self.assertNotIn("Docs check", self.names)
        for step in self.steps:
            run = step.get("run") or ""
            self.assertNotIn("scripts/check_docs.py", run)
            self.assertNotIn("check_docs.py", run)
        # Локальный скрипт удалён в этой части сплита (C2).
        self.assertFalse((ROOT / "scripts" / "check_docs.py").exists())

    def test_unit_and_config_steps_present_in_order(self) -> None:
        unit = self._step("Unit tests")
        config = self._step("Config check")
        self.assertEqual(unit["run"], "python -m unittest discover -s tests -v")
        self.assertEqual(config["run"], "python scripts/check_config.py")
        self.assertLess(
            self.names.index("Unit tests"), self.names.index("Config check")
        )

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
