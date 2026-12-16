"""Deterministic pre-merge gate: every mandatory signal is fail-closed."""
from __future__ import annotations

import io
import unittest
from unittest import mock

from scripts.premerge_gate import (
    check_run_source_repo,
    gate_block_error,
    gate_verdict,
    premerge_gate,
)


def valid_inputs() -> dict:
    return {
        "head_sha": "a" * 40,
        "checks": [
            {"name": "harness/verify", "ok": True},
            {"name": "external/verify", "ok": True},
        ],
        "native_tests": [
            {"name": "test", "status": "completed", "conclusion": "success"},
        ],
        "review_success": True,
        "finished": True,
        "force_merge": False,
    }


class PremergeGateTest(unittest.TestCase):
    def test_all_evidence_passes(self) -> None:
        ok, reasons = premerge_gate(valid_inputs())
        self.assertTrue(ok)
        self.assertEqual(reasons, [])

    def test_missing_head_sha_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["head_sha"] = ""
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("head_sha" in reason for reason in reasons))

    def test_missing_checks_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["checks"] = []
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("checks" in reason for reason in reasons))

    def test_failed_check_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["checks"] = [{"name": "harness/verify", "ok": False}]
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("checks" in reason for reason in reasons))

    def test_missing_native_tests_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["native_tests"] = []
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("native_tests" in reason for reason in reasons))

    def test_skipped_native_test_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["native_tests"] = [
            {"name": "test", "status": "completed", "conclusion": "skipped"}
        ]
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("native_tests" in reason for reason in reasons))

    def test_missing_review_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["review_success"] = False
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("review_success" in reason for reason in reasons))

    def test_unfinished_task_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["finished"] = False
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("finished" in reason for reason in reasons))

    def test_force_merge_is_the_only_bypass_and_is_reported(self) -> None:
        inputs = valid_inputs()
        inputs.update(
            {
                "head_sha": "",
                "checks": [],
                "native_tests": [],
                "review_success": False,
                "finished": False,
                "force_merge": True,
            }
        )
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok)
        self.assertTrue(any("forced" in reason.lower() for reason in reasons))

    def test_check_name_to_state_mapping_is_supported(self) -> None:
        inputs = valid_inputs()
        inputs["checks"] = {
            "harness/verify": "success",
            "external/verify": "success",
        }
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)


class NamedChannelTest(unittest.TestCase):
    def test_missing_harness_verify_channel_blocks(self) -> None:
        inputs = valid_inputs()
        # Только посторонние зелёные проверки: named-канал отсутствует.
        inputs["checks"] = [{"name": "unit-tests", "ok": True}]
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(
            any("harness/verify" in reason for reason in reasons),
            reasons,
        )

    def test_failed_harness_verify_channel_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["checks"] = [{"name": "harness/verify", "ok": False}]
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("harness/verify" in reason for reason in reasons))

    def test_external_verify_required_only_when_requested(self) -> None:
        inputs = valid_inputs()
        inputs["checks"] = [{"name": "harness/verify", "ok": True}]
        # require_external не запрошен — external/verify не обязателен.
        ok, _ = premerge_gate(inputs)
        self.assertTrue(ok)
        inputs["require_external"] = True
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("external/verify" in reason for reason in reasons))
        inputs["checks"].append({"name": "external/verify", "ok": True})
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)

    def test_native_ci_not_required_when_disabled(self) -> None:
        inputs = valid_inputs()
        inputs["native_tests"] = []
        inputs["require_native_ci"] = False
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)

    def test_native_ci_required_by_default(self) -> None:
        inputs = valid_inputs()
        inputs.pop("native_tests")
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("native_tests" in reason for reason in reasons))


class ImmunePathsTest(unittest.TestCase):
    def test_immune_path_touched_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["changed_files"] = ["docs/readme.md", "manage-settings/scripts/x.py"]
        inputs["immune_paths"] = ["manage-settings/", "verify/"]
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(
            any("immune paths touched" in reason for reason in reasons), reasons
        )
        self.assertTrue(any("manage-settings/scripts/x.py" in reason for reason in reasons))

    def test_clean_changed_files_pass(self) -> None:
        inputs = valid_inputs()
        inputs["changed_files"] = ["docs/readme.md", "src/app.py"]
        inputs["immune_paths"] = ["manage-settings/", "verify/"]
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)

    def test_unknown_changed_files_block_when_immune_paths_configured(self) -> None:
        inputs = valid_inputs()
        inputs["immune_paths"] = ["verify/"]
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(
            any("changed files are unknown" in reason for reason in reasons), reasons
        )

    def test_immune_paths_ignored_when_not_configured(self) -> None:
        inputs = valid_inputs()
        inputs["changed_files"] = None
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)

    def test_explicit_incomplete_changed_files_block_even_when_list_looks_clean(
        self,
    ) -> None:
        # changed_files_complete=False: список может выглядеть чистым, но
        # неполнота перечня делает это доказательство недействительным.
        inputs = valid_inputs()
        inputs["changed_files"] = ["docs/readme.md", "src/app.py"]
        inputs["changed_files_complete"] = False
        inputs["immune_paths"] = ["manage-settings/", "verify/"]
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(
            any("changed files are unknown" in reason for reason in reasons), reasons
        )

    def test_forced_merge_still_blocks_on_immune_path_touched(self) -> None:
        # FORCE_MERGE не bypass'ит immune-пути: forced merge, трогающий
        # control-plane каталог, обязан блокироваться до forced-return.
        inputs = valid_inputs()
        inputs.update(
            {
                "force_merge": True,
                "changed_files": ["docs/readme.md", "verify/run.py"],
                "changed_files_complete": True,
                "immune_paths": ["manage-settings/", "verify/"],
            }
        )
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(
            any("immune paths touched" in reason for reason in reasons), reasons
        )
        self.assertTrue(any("verify/run.py" in reason for reason in reasons))

    def test_forced_merge_blocks_when_changed_files_unknown(self) -> None:
        # Incomplete evidence при configured immune — fail-closed даже при
        # FORCE_MERGE (call-sites не должны пропускать fetch при force).
        inputs = valid_inputs()
        inputs.update(
            {
                "force_merge": True,
                "changed_files": None,
                "changed_files_complete": False,
                "immune_paths": ["manage-settings/", "verify/"],
            }
        )
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(
            any("changed files are unknown" in reason for reason in reasons), reasons
        )

    def test_forced_merge_passes_with_complete_clean_files_and_marker(self) -> None:
        inputs = valid_inputs()
        inputs.update(
            {
                "force_merge": True,
                "head_sha": "",
                "checks": [],
                "changed_files": ["docs/readme.md", "src/app.py"],
                "changed_files_complete": True,
                "immune_paths": ["manage-settings/", "verify/"],
            }
        )
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)
        self.assertTrue(any("forced" in reason.lower() for reason in reasons))


class CheckRunSourceRepoTest(unittest.TestCase):
    def _source(self, url: str) -> str:
        return check_run_source_repo({"details_url": url})

    def test_real_job_details_url_is_accepted(self) -> None:
        # Реальный shape GitHub: .../actions/runs/<id>/job/<job-id> (7 сегментов).
        self.assertEqual(
            self._source("https://github.com/o/target/actions/runs/123/job/456"),
            "o/target",
        )

    def test_bare_run_and_attempt_tails_are_accepted(self) -> None:
        for url in (
            "https://github.com/o/target/actions/runs/123",
            "https://github.com/o/target/actions/runs/123/attempts/2",
            "https://github.com/o/target/actions/runs/123/job/456/attempts/2",
            "https://github.com/o/target/actions/runs/123/attempts/2/job/456",
        ):
            with self.subTest(url=url):
                self.assertEqual(self._source(url), "o/target")

    def test_malformed_details_urls_are_rejected(self) -> None:
        for url in (
            "",
            "http://github.com/o/target/actions/runs/123/job/456",
            "https://example.com/o/target/actions/runs/123/job/456",
            "https://github.com/o/target/actions/runs/abc/job/456",
            "https://github.com/o/target/actions/runs/0/job/456",
            "https://github.com/o/target/actions/runs/123/job/abc",
            "https://github.com/o/target/actions/runs/123/job",
            "https://github.com/o/target/actions/runs/123/job/456/extra/1",
            "https://github.com/o/target/actions/runs/123/job/456/job/789",
            "https://github.com/o/target/actions/runs/123?foo=bar",
            "https://github.com/o/target/tree/main",
        ):
            with self.subTest(url=url):
                self.assertEqual(self._source(url), "")


class GateVerdictTest(unittest.TestCase):
    def test_verdict_carries_ok_forced_and_reasons(self) -> None:
        inputs = valid_inputs()
        verdict = gate_verdict(inputs)
        self.assertTrue(verdict["ok"])
        self.assertFalse(verdict["forced"])
        self.assertEqual(verdict["reasons"], [])
        self.assertEqual(verdict["head_sha"], "a" * 40)

        inputs["finished"] = False
        verdict = gate_verdict(inputs)
        self.assertFalse(verdict["ok"])
        self.assertIn("finished is not true", verdict["reasons"])

    def test_verdict_marks_forced_merge(self) -> None:
        inputs = valid_inputs()
        inputs["force_merge"] = True
        verdict = gate_verdict(inputs)
        self.assertTrue(verdict["ok"])
        self.assertTrue(verdict["forced"])

    def test_block_error_keeps_structured_verdict_visible(self) -> None:
        """Вердикт не теряется при блокировке: печатается в stderr и
        дублируется в сообщении исключения."""
        inputs = valid_inputs()
        inputs["finished"] = False
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            error = gate_block_error("merge", inputs)
        message = str(error)
        self.assertIn("premerge gate blocked merge", message)
        self.assertIn('"ok": false', message)
        self.assertIn('"forced": false', message)
        self.assertIn("finished is not true", message)
        self.assertIn("premerge_gate=", message)
        self.assertIn("premerge_gate=", err.getvalue())


if __name__ == "__main__":
    unittest.main()
