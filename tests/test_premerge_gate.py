"""Deterministic pre-merge gate: every mandatory signal is fail-closed."""
from __future__ import annotations

import unittest

from scripts.premerge_gate import premerge_gate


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


if __name__ == "__main__":
    unittest.main()
