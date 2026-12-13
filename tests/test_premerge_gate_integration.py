"""Both publish merge paths must pass through the shared pre-merge gate."""
from __future__ import annotations

import unittest
from unittest import mock

from publish import revert as publish_revert
from publish import run as publish_run
from scripts.common import HarnessError
from scripts.premerge_gate import collect_premerge_inputs


class FakeApi:
    def combined_status(self, repo: str, sha: str) -> dict:
        return {
            "statuses": [
                {"context": "harness/verify", "state": "success"},
                {"context": "external/verify", "state": "success"},
            ]
        }

    def check_runs(self, repo: str, sha: str) -> list[dict]:
        return [
            {
                "name": "test",
                "status": "completed",
                "conclusion": "success",
            },
            {
                "name": "meta-review",
                "status": "completed",
                "conclusion": "success",
            },
        ]


class PremergeInputCollectionTest(unittest.TestCase):
    def test_collects_native_test_and_review_from_same_head(self) -> None:
        inputs = collect_premerge_inputs(
            FakeApi(),
            "o/target",
            "b" * 40,
            finished=True,
            force_merge=False,
        )
        self.assertEqual(inputs["head_sha"], "b" * 40)
        self.assertTrue(inputs["review_success"])
        self.assertEqual(len(inputs["native_tests"]), 1)
        self.assertTrue(inputs["native_tests"][0]["ok"])


class PublishMergeGateTest(unittest.TestCase):
    def test_publish_merge_is_not_called_for_a_different_head(self) -> None:
        with (
            mock.patch.object(publish_run, "premerge_gate") as gate,
            mock.patch.object(publish_run, "merge_pr") as merge,
        ):
            with self.assertRaisesRegex(HarnessError, "head_sha does not match"):
                publish_run.merge_pr_with_gate(
                    mock.Mock(),
                    "o/target",
                    7,
                    "d" * 40,
                    gate_inputs={"head_sha": "c" * 40},
                )
        gate.assert_not_called()
        merge.assert_not_called()

    def test_publish_merge_is_not_called_when_gate_blocks(self) -> None:
        with (
            mock.patch.object(
                publish_run,
                "premerge_gate",
                return_value=(False, ["review_success is not true"]),
            ),
            mock.patch.object(publish_run, "merge_pr") as merge,
        ):
            with self.assertRaisesRegex(HarnessError, "premerge gate blocked merge"):
                publish_run.merge_pr_with_gate(
                    mock.Mock(),
                    "o/target",
                    7,
                    "c" * 40,
                    gate_inputs={"head_sha": "c" * 40},
                )
        merge.assert_not_called()

    def test_publish_merge_is_called_only_after_gate_passes(self) -> None:
        with (
            mock.patch.object(
                publish_run,
                "premerge_gate",
                return_value=(True, []),
            ) as gate,
            mock.patch.object(
                publish_run,
                "merge_pr",
                return_value={"sha": "d" * 40},
            ) as merge,
        ):
            result = publish_run.merge_pr_with_gate(
                mock.Mock(),
                "o/target",
                7,
                "c" * 40,
                gate_inputs={"head_sha": "c" * 40},
            )
        self.assertEqual(result["sha"], "d" * 40)
        gate.assert_called_once()
        merge.assert_called_once()

    def test_forced_merge_is_visible_in_the_merge_report(self) -> None:
        with mock.patch.object(
            publish_run,
            "merge_pr",
            return_value={"sha": "d" * 40},
        ) as merge:
            publish_run.merge_pr_with_gate(
                mock.Mock(),
                "o/target",
                7,
                "c" * 40,
                gate_inputs={
                    "head_sha": "c" * 40,
                    "force_merge": True,
                },
                message="ordinary report",
            )
        self.assertIn("FORCE_MERGE", merge.call_args.kwargs["message"])


class RevertMergeGateTest(unittest.TestCase):
    def test_revert_merge_is_not_called_when_gate_blocks(self) -> None:
        with (
            mock.patch.object(
                publish_revert,
                "premerge_gate",
                return_value=(False, ["native_tests are missing"]),
            ),
            mock.patch.object(publish_revert, "merge_pr") as merge,
        ):
            with self.assertRaisesRegex(HarnessError, "premerge gate blocked revert merge"):
                publish_revert.merge_pr_with_gate(
                    mock.Mock(),
                    "o/target",
                    8,
                    "e" * 40,
                    gate_inputs={"head_sha": "e" * 40},
                )
        merge.assert_not_called()

    def test_revert_merge_is_called_only_after_gate_passes(self) -> None:
        with (
            mock.patch.object(
                publish_revert,
                "premerge_gate",
                return_value=(True, []),
            ) as gate,
            mock.patch.object(
                publish_revert,
                "merge_pr",
                return_value={"sha": "f" * 40},
            ) as merge,
        ):
            result = publish_revert.merge_pr_with_gate(
                mock.Mock(),
                "o/target",
                8,
                "e" * 40,
                gate_inputs={"head_sha": "e" * 40},
            )
        self.assertEqual(result["sha"], "f" * 40)
        gate.assert_called_once()
        merge.assert_called_once()


if __name__ == "__main__":
    unittest.main()
