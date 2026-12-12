from __future__ import annotations

import unittest

from publish.run import compute_issue_dry_run, is_ab_pair


def issue(body: str = "", labels: list[str] | None = None) -> dict:
    return {
        "body": body,
        "labels": [{"name": name} for name in (labels or [])],
    }


class IsAbPairTest(unittest.TestCase):
    def test_ab_pair_marker_detected(self) -> None:
        self.assertTrue(is_ab_pair(issue("texto\n<!-- ab-pair:pair1 -->\nmore")))

    def test_ab_pair_marker_with_spaces(self) -> None:
        self.assertTrue(is_ab_pair(issue("x\n<!--  ab-pair:pair_2  -->\ny")))

    def test_ab_pair_no_marker(self) -> None:
        self.assertFalse(is_ab_pair(issue("обычная задача без маркера")))

    def test_ab_pair_empty_body(self) -> None:
        self.assertFalse(is_ab_pair(issue("")))
        self.assertFalse(is_ab_pair({}))


class ComputeIssueDryRunTest(unittest.TestCase):
    def call(
        self,
        *,
        labels: set[str] | None = None,
        body: str = "",
        dry_run_var: bool = False,
        dry_run_all_var: bool = False,
        force_merge: bool = False,
    ) -> bool:
        return compute_issue_dry_run(
            labels=labels or set(),
            issue=issue(body),
            dry_run_var=dry_run_var,
            dry_run_all_var=dry_run_all_var,
            force_merge=force_merge,
        )

    def test_ordinary_task_dry_run_var_true_is_live(self) -> None:
        """Обычная задача + HARNESS_DRY_RUN=true (без ALL) → LIVE (merge)."""
        self.assertFalse(
            self.call(body="сделай фикс", dry_run_var=True, dry_run_all_var=False)
        )

    def test_ab_pair_dry_run_var_true_is_dry_run(self) -> None:
        """ab-pair issue + переменная=true → dry-run."""
        self.assertTrue(
            self.call(body="<!-- ab-pair:pair1 -->", dry_run_var=True, dry_run_all_var=False)
        )

    def test_dry_run_label_always_dry_run(self) -> None:
        """Лейбл harness:dry-run → dry-run всегда (даже обычная задача)."""
        self.assertTrue(
            self.call(labels={"harness:dry-run"}, body="обычная задача",
                      dry_run_var=False, dry_run_all_var=False)
        )
        # И даже когда HARNESS_DRY_RUN=false / не задан.
        self.assertTrue(
            self.call(labels={"harness:dry-run"}, body="<!-- ab-pair:pair1 -->",
                      dry_run_var=False, dry_run_all_var=False)
        )

    def test_dry_run_all_all_dry_run(self) -> None:
        """HARNESS_DRY_RUN_ALL=true → все dry-run, включая обычную задачу."""
        self.assertTrue(
            self.call(body="обычная задача", dry_run_var=False, dry_run_all_var=True)
        )
        self.assertTrue(
            self.call(body="<!-- ab-pair:pair1 -->", dry_run_var=False, dry_run_all_var=True)
        )

    def test_nothing_set_is_live(self) -> None:
        self.assertFalse(self.call(body="обычная задача"))

    def test_force_merge_disables_any_dry_run(self) -> None:
        self.assertFalse(
            self.call(labels={"harness:dry-run"}, body="<!-- ab-pair:pair1 -->",
                      dry_run_var=True, dry_run_all_var=True, force_merge=True)
        )
        self.assertFalse(
            self.call(body="<!-- ab-pair:pair1 -->", dry_run_var=True,
                      dry_run_all_var=False, force_merge=True)
        )


if __name__ == "__main__":
    unittest.main()
