"""Быстрый post-merge selftest: детекция поломок main и таймауты.

Главный инвариант: набор детерминирован (без сети и внешних сервисов) и
честно различает три исхода: зелёный (0), провал (1), timeout (2). Именно
по этому различению kernel-merge решает «оставить merge», «откатить» или
«fail-closed без revert».
"""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from scripts import selftest_fast

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "selftest.yml"


class RepositoryGreenTest(unittest.TestCase):
    def test_repository_is_green(self) -> None:
        report = selftest_fast.run_fast_selftest(ROOT, deadline_seconds=120)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["exit_code"], 0)
        self.assertFalse(report["timed_out"])
        self.assertEqual(
            [check["name"] for check in report["checks"]],
            list(selftest_fast.CHECK_NAMES),
        )


class FailureDetectionTest(unittest.TestCase):
    def test_compile_error_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            (root / "scripts" / "broken.py").write_text(
                "def broken(:\n", encoding="utf-8"
            )
            report = selftest_fast.run_fast_selftest(
                root, only=["compile"], deadline_seconds=30
            )
        self.assertFalse(report["ok"])
        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(report["checks"][0]["name"], "compile")
        self.assertFalse(report["checks"][0]["ok"])

    def test_missing_compile_dirs_is_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            report = selftest_fast.run_fast_selftest(
                Path(tmp), only=["compile"], deadline_seconds=30
            )
        self.assertFalse(report["ok"])
        self.assertIn("каталог", report["checks"][0]["detail"])

    def test_import_failure_detected(self) -> None:
        def runner(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="ImportError: boom"
            )

        report = selftest_fast.run_fast_selftest(
            ROOT, only=["import-smoke"], runner=runner, deadline_seconds=30
        )
        self.assertFalse(report["ok"])
        self.assertEqual(report["exit_code"], 1)
        self.assertIn("ImportError: boom", report["checks"][0]["detail"])

    def test_runner_os_error_is_failure(self) -> None:
        def runner(cmd, **kwargs):
            raise OSError("no python")

        report = selftest_fast.run_fast_selftest(
            ROOT, only=["config"], runner=runner, deadline_seconds=30
        )
        self.assertFalse(report["ok"])
        self.assertIn("не запустился", report["checks"][0]["detail"])


class TimeoutTest(unittest.TestCase):
    def test_timeout_sets_exit_2(self) -> None:
        def runner(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 0))

        report = selftest_fast.run_fast_selftest(
            ROOT, only=["import-smoke"], runner=runner, deadline_seconds=30
        )
        self.assertTrue(report["timed_out"])
        self.assertEqual(report["exit_code"], 2)
        self.assertFalse(report["ok"])

    def test_exhausted_deadline_is_timeout_without_running(self) -> None:
        calls: list[list[str]] = []

        def runner(cmd, **kwargs):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        report = selftest_fast.run_fast_selftest(
            ROOT, only=["config"], runner=runner, deadline_seconds=0
        )
        self.assertTrue(report["timed_out"])
        self.assertEqual(report["exit_code"], 2)
        self.assertEqual(calls, [])


class CliTest(unittest.TestCase):
    def test_json_report_written(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "report.json"
            code = selftest_fast.main(
                [
                    "--json", str(out),
                    "--quiet",
                    "--deadline-seconds", "120",
                ]
            )
            self.assertEqual(code, 0)
            data = json.loads(out.read_text(encoding="utf-8"))
        self.assertTrue(data["ok"])
        self.assertEqual(data["exit_code"], 0)

    def test_cli_returns_failure_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code = selftest_fast.main(
                ["--root", tmp, "--quiet", "--deadline-seconds", "5"]
            )
        self.assertEqual(code, 1)


class SelftestWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        self.on = self.data.get("on") or self.data.get(True)
        self.jobs = self.data["jobs"]

    def test_workflow_dispatch_has_fast_mode_and_ref(self) -> None:
        inputs = self.on["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["mode"]["options"], ["full", "fast"])
        self.assertEqual(inputs["mode"]["default"], "full")
        self.assertIn("ref", inputs)

    def test_schedule_still_runs_full(self) -> None:
        self.assertIn("schedule", self.on)
        fast = self.jobs["fast"]
        self.assertEqual(fast["if"], "inputs.mode == 'fast'")
        full = self.jobs["selftest"]
        self.assertEqual(full["if"], "inputs.mode != 'fast'")

    def test_fast_job_checks_out_requested_ref_and_runs_script(self) -> None:
        fast = self.jobs["fast"]
        checkout = next(
            step for step in fast["steps"]
            if str(step.get("uses", "")).startswith("actions/checkout")
        )
        self.assertEqual(
            checkout["with"]["ref"], "${{ inputs.ref || github.sha }}"
        )
        runs = "\n".join(
            str(step.get("run") or "") for step in fast["steps"]
        )
        self.assertIn("scripts/selftest_fast.py", runs)
        self.assertLessEqual(fast["timeout-minutes"], 10)

    def test_full_job_keeps_existing_checks(self) -> None:
        runs = "\n".join(
            str(step.get("run") or "") for step in self.jobs["selftest"]["steps"]
        )
        self.assertIn("python -m unittest discover -s tests -v", runs)
        self.assertIn("python scripts/check_config.py", runs)

    def test_no_input_interpolation_in_run_blocks(self) -> None:
        import re

        bad = re.compile(r"\$\{\{\s*(inputs\.|github\.event\.inputs\.)")
        for job in self.jobs.values():
            for step in job.get("steps") or []:
                self.assertNotRegex(
                    str(step.get("run") or ""), bad, step.get("name")
                )


if __name__ == "__main__":
    unittest.main()
