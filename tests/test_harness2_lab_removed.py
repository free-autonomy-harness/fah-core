"""Regression guards после consumer-switch: lab живёт в fah-shell, не в core.

Удалённый `tests/test_harness2_lab_workflow.py` покрывал не только workflow:
отсутствие локальных lab-скриптов и `.harness-state/` в `.gitignore`.
Здесь сохранены эти два чека, чтобы lab не вернулся в core незаметно.
"""
from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class Harness2LabRemovedTest(unittest.TestCase):
    def test_local_lab_scripts_removed(self) -> None:
        # Реализация lab переехала в fah-shell; в core её быть не должно.
        self.assertFalse((ROOT / "scripts" / "harness2_lab.sh").exists())
        self.assertFalse((ROOT / "scripts" / "harness2_report.py").exists())
        self.assertFalse((ROOT / "tests" / "test_harness2_report.py").exists())

    def test_state_dir_ignored_by_git(self) -> None:
        ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".harness-state/", ignore)


if __name__ == "__main__":
    unittest.main()
