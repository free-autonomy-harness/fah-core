"""Регрессия check_config: дубликат YAML-ключа = ошибка, а не молчаливый проигрыш.

Живой баг 2026-12-06: в шаг `core / publish` добавили второй блок `env:`;
PyYAML оставил последний дубликат (check_config зелёный), а GitHub отверг
workflow — каждый push давал startup_failure, dispatch publish не работал
(runs 47669400731…47695347412).

P0-пакет CI-оптимизаций: `check_config` валидировал только workflow самого
core, поэтому новые `verify/.github/workflows/ci.yml` и
`manage-settings/.github/workflows/ci.yml` строгим парсером не покрывались.
Теперь `check_workflows_dir` проверяет и соседние репозитории harness'а
(verify / manage-settings / work), когда они лежат рядом (полный workspace).
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.check_config import (
    SIBLING_REPOS,
    _sibling_workflows_dir,
    check_workflow_yaml,
    check_workflows_dir,
)
from scripts.common import HarnessError

ROOT = Path(__file__).resolve().parents[1]


class CheckWorkflowYamlTest(unittest.TestCase):
    def test_valid_workflow_passes(self) -> None:
        check_workflow_yaml(
            "name: x\n"
            "on:\n"
            "  workflow_dispatch:\n"
            "jobs:\n"
            "  a:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - env:\n"
            "          A: 1\n"
            "        run: echo ok\n"
        )

    def test_duplicate_step_key_fails(self) -> None:
        with self.assertRaises(HarnessError):
            check_workflow_yaml(
                "jobs:\n"
                "  a:\n"
                "    steps:\n"
                "      - env:\n"
                "          A: 1\n"
                "      - env:\n"
                "          B: 2\n"
                "        env:\n"
                "          C: 3\n"
                "        run: echo\n"
            )

    def test_duplicate_top_level_key_fails(self) -> None:
        with self.assertRaises(HarnessError):
            check_workflow_yaml("name: x\nname: y\n")

    def test_nested_duplicate_fails(self) -> None:
        with self.assertRaises(HarnessError):
            check_workflow_yaml("jobs:\n  a:\n  a:\n")


VALID_WORKFLOW = (
    "name: ci\n"
    "on:\n"
    "  push:\n"
    "    branches: [main]\n"
    "  pull_request:\n"
    "jobs:\n"
    "  test:\n"
    "    runs-on: ubuntu-latest\n"
    "    steps:\n"
    "      - run: echo ok\n"
)


class WorkflowRunTriggerTest(unittest.TestCase):
    """workflow_run не принимает inputs и должен ждать именно completed.

    Живой факт: в chronicle.yml inputs лежали под workflow_run (GitHub их
    игнорирует/отклоняет), а health без types просыпался на любом событии.
    """

    def test_workflow_run_triggers_are_valid(self) -> None:
        import yaml

        checked = 0
        for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
            doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            triggers = doc.get("on", doc.get(True)) or {}
            workflow_run = triggers.get("workflow_run")
            if workflow_run is None:
                continue
            checked += 1
            with self.subTest(workflow=path.name):
                self.assertNotIn("inputs", workflow_run, "workflow_run не принимает inputs")
                self.assertIn("completed", workflow_run.get("types") or [], "нужен types: [completed]")
        self.assertGreater(checked, 0, "ни одного workflow_run не найдено")


class CheckWorkflowsDirTest(unittest.TestCase):
    """Строгая проверка каталога workflow (core + соседние репозитории)."""

    def _write(self, directory: Path, name: str, text: str) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(text, encoding="utf-8")

    def test_valid_workflow_dir_has_no_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wf = Path(tmp) / "workflows"
            self._write(wf, "ci.yml", VALID_WORKFLOW)
            self.assertEqual(check_workflows_dir(wf), [])

    def test_duplicate_key_in_dir_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wf = Path(tmp) / "workflows"
            self._write(wf, "bad.yml", "name: x\nname: y\n")
            errors = check_workflows_dir(wf)
            self.assertEqual(len(errors), 1, errors)
            self.assertIn("bad.yml", errors[0])

    def test_missing_jobs_and_trigger_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wf = Path(tmp) / "workflows"
            self._write(wf, "no-jobs.yml", "name: x\non:\n  workflow_dispatch:\n")
            self._write(wf, "no-trigger.yml", "name: y\njobs:\n  a:\n    runs-on: ubuntu-latest\n")
            errors = check_workflows_dir(wf)
            self.assertTrue(any("no jobs" in e for e in errors), errors)
            self.assertTrue(any("no trigger" in e for e in errors), errors)

    def test_missing_directory_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            errors = check_workflows_dir(Path(tmp) / "absent")
            self.assertEqual(len(errors), 1, errors)

    def test_core_workflows_are_valid(self) -> None:
        errors = check_workflows_dir(ROOT / ".github" / "workflows")
        self.assertEqual(errors, [], "core workflow-файлы не проходят строгий check_config")

    def test_sibling_repos_workflows_are_valid_when_present(self) -> None:
        """В полном workspace проверяются и соседние репозитории harness'а."""
        checked = 0
        for name in SIBLING_REPOS:
            wf = _sibling_workflows_dir(name)
            if wf is None:
                continue
            checked += 1
            with self.subTest(repository=name):
                self.assertEqual(
                    check_workflows_dir(wf), [], f"{name}: workflow-файлы не проходят строгий check_config"
                )
        if not checked:
            self.skipTest("соседние репозитории harness'а не найдены (CI проверяет только core)")

    def test_non_repo_sibling_directory_is_ignored(self) -> None:
        """Случайный каталог рядом с core не должен ронять check_config."""
        # Каталоги без `.git` игнорируются: в CI рядом с checkout'ом могут
        # лежать посторонние папки.
        self.assertIsNone(_sibling_workflows_dir("definitely-not-a-repo-xyz"))


if __name__ == "__main__":
    unittest.main()
