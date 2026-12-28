from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ab_quality, quality  # noqa: E402


def q(score: float | None) -> dict:
    return {"score": score}


REAL_DIFF = """\
diff --git a/src/keep.py b/src/keep.py
index 1111111..2222222 100644
--- a/src/keep.py
+++ b/src/keep.py
@@ -1,3 +1,4 @@
 line
-old
+new
+added
 tail
diff --git a/src/new.py b/src/new.py
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/src/new.py
@@ -0,0 +1,2 @@
+one
+two
diff --git a/src/gone.py b/src/gone.py
deleted file mode 100644
index 4444444..0000000
--- a/src/gone.py
+++ /dev/null
@@ -1,2 +0,0 @@
-one
-two
diff --git a/src/old_name.py b/src/renamed.py
similarity index 80%
rename from src/old_name.py
rename to src/renamed.py
index 5555555..6666666 100644
--- a/src/old_name.py
+++ b/src/renamed.py
@@ -1 +1 @@
-x
+y
"""


class ConstantsTest(unittest.TestCase):
    def test_spec_constants(self) -> None:
        self.assertEqual(
            quality.WEIGHTS,
            {
                "verify": 3,
                "meta_review": 2,
                "judge": 2,
                "regression": 2,
                "patch": 1,
                "merged": 1,
            },
        )
        self.assertEqual(quality.EPS, 0.05)
        self.assertEqual(quality.CAP_META_REJECT, 0.40)
        self.assertEqual(quality.CAP_NO_VALID_PR, 0.50)
        self.assertEqual(quality.CAP_REVERTED, 0.20)
        self.assertEqual(quality.REGRESSION_HALF, 3)
        self.assertEqual(quality.PATCH_HALF, 500)
        self.assertEqual(quality.MIN_PAIRS, 3)
        self.assertEqual(quality.REQUIRED_BETTER, 2)
        self.assertEqual(quality.CAP_ORDER, ("meta_reject", "no_valid_pr", "reverted"))


class ComponentTest(unittest.TestCase):
    def test_every_component_known(self) -> None:
        result = quality.quality_score(
            {
                "verify": "pass",
                "meta_review": "approve",
                "judge": 5,
                "regression": 0,
                "patch": 0,
                "merged": True,
            }
        )
        for name in quality.COMPONENTS:
            self.assertEqual(result["components"][name], 1.0, name)
        self.assertEqual(result["score"], 1.0)
        self.assertEqual(result["caps"], [])

    def test_every_component_unknown(self) -> None:
        for name in quality.COMPONENTS:
            result = quality.quality_score({name: None})
            self.assertIsNone(result["components"][name], name)
            self.assertIsNone(result["score"], name)

    def test_verify_known_and_unknown(self) -> None:
        for value in ("pass", "passed", "success", "ok", True, 1, {"status": "passed"}):
            self.assertEqual(
                quality.quality_score({"verify": value})["components"]["verify"], 1.0, value
            )
        for value in ("fail", "failed", "reject", "error", False, 0, {"conclusion": "failure"}):
            self.assertEqual(
                quality.quality_score({"verify": value})["components"]["verify"], 0.0, value
            )
        for value in (None, "", "unknown", "pending", "skipped", "in_progress", "n/a"):
            self.assertIsNone(
                quality.quality_score({"verify": value})["components"]["verify"], value
            )

    def test_verify_check_run_dict_uses_conclusion(self) -> None:
        # Форма check-run: status "completed" сам по себе исхода не несёт.
        cases = [
            ({"status": "completed", "conclusion": "success"}, 1.0),
            ({"status": "completed", "conclusion": "failure"}, 0.0),
            ({"status": "completed", "conclusion": "cancelled"}, 0.0),
        ]
        for value, expected in cases:
            self.assertEqual(
                quality.quality_score({"verify": value})["components"]["verify"],
                expected,
                value,
            )
        for value in (
            {"status": "completed"},
            {"status": "completed", "conclusion": None},
            {"status": "in_progress"},
        ):
            self.assertIsNone(
                quality.quality_score({"verify": value})["components"]["verify"], value
            )

    def test_truth_check_run_dict_for_caps(self) -> None:
        failed = quality.quality_score(
            {"pr_valid": {"status": "completed", "conclusion": "failure"}}
        )
        self.assertEqual(failed["caps"], ["no_valid_pr"])
        passed = quality.quality_score(
            {"pr_valid": {"status": "completed", "conclusion": "success"}}
        )
        self.assertEqual(passed["caps"], [])
        unknown = quality.quality_score({"pr_valid": {"status": "completed"}})
        self.assertEqual(unknown["caps"], [])

    def test_meta_review(self) -> None:
        self.assertEqual(
            quality.quality_score({"meta_review": "approve"})["components"]["meta_review"], 1.0
        )
        self.assertEqual(
            quality.quality_score({"meta_review": "reject"})["components"]["meta_review"], 0.0
        )
        self.assertEqual(
            quality.quality_score({"meta_review": "changes_requested"})["components"][
                "meta_review"
            ],
            0.0,
        )
        self.assertIsNone(
            quality.quality_score({"meta_review": "comment"})["components"]["meta_review"]
        )
        self.assertIsNone(quality.quality_score({})["components"]["meta_review"])

    def test_judge(self) -> None:
        cases = [
            (0, 0.0),
            (5, 1.0),
            (2.5, 0.5),
            (1, 0.2),
            (6, 1.0),  # зажимается в max
            (-1, 0.0),
            ({"score": 4, "max": 5}, 0.8),
            ({"score": 1, "max": 1}, 1.0),
            ({"normalized": 0.25}, 0.25),
        ]
        for value, expected in cases:
            self.assertAlmostEqual(
                quality.quality_score({"judge": value})["components"]["judge"],
                expected,
                places=6,
                msg=value,
            )
        for value in (None, "great", True, {"nope": 1}, {"score": 4, "max": 0}):
            self.assertIsNone(
                quality.quality_score({"judge": value})["components"]["judge"], value
            )

    def test_regression_half_life(self) -> None:
        self.assertEqual(
            quality.quality_score({"regression": 0})["components"]["regression"], 1.0
        )
        self.assertEqual(
            quality.quality_score({"regression": 3})["components"]["regression"], 0.5
        )
        self.assertEqual(
            quality.quality_score({"regression": 6})["components"]["regression"], 0.25
        )
        self.assertEqual(
            quality.quality_score({"regression": ["a.py", "b.py", "c.py"]})["components"][
                "regression"
            ],
            0.5,
        )
        self.assertEqual(
            quality.quality_score({"regression": {"files": ["a.py"]}})["components"][
                "regression"
            ],
            0.5 ** (1 / 3),
        )
        self.assertIsNone(
            quality.quality_score({"regression": "many"})["components"]["regression"]
        )

    def test_patch_half_life(self) -> None:
        self.assertEqual(quality.quality_score({"patch": 0})["components"]["patch"], 1.0)
        self.assertEqual(quality.quality_score({"patch": 500})["components"]["patch"], 0.5)
        self.assertEqual(quality.quality_score({"patch": 1000})["components"]["patch"], 0.25)
        self.assertEqual(
            quality.quality_score({"patch": {"additions": 400, "deletions": 100}})[
                "components"
            ]["patch"],
            0.5,
        )
        self.assertEqual(
            quality.quality_score({"patch": {"lines": 500}})["components"]["patch"], 0.5
        )
        self.assertIsNone(quality.quality_score({"patch": "big"})["components"]["patch"])

    def test_merged(self) -> None:
        self.assertEqual(
            quality.quality_score({"merged": True})["components"]["merged"], 1.0
        )
        self.assertEqual(
            quality.quality_score({"merged": False})["components"]["merged"], 0.0
        )
        self.assertEqual(
            quality.quality_score({"merged": "merged"})["components"]["merged"], 1.0
        )
        self.assertEqual(
            quality.quality_score({"merged": "open"})["components"]["merged"], 0.0
        )
        self.assertIsNone(quality.quality_score({"merged": None})["components"]["merged"])

    def test_merged_mapping_needs_merged_or_merged_at(self) -> None:
        # "closed" неоднозначен: закрытый PR мог быть смержен.
        self.assertIsNone(
            quality.quality_score({"merged": {"state": "closed"}})["components"]["merged"]
        )
        self.assertIsNone(quality.quality_score({"merged": "closed"})["components"]["merged"])
        self.assertEqual(
            quality.quality_score({"merged": {"state": "closed", "merged": False}})[
                "components"
            ]["merged"],
            0.0,
        )
        self.assertEqual(
            quality.quality_score(
                {"merged": {"state": "closed", "merged_at": "2026-01-01T00:00:00Z"}}
            )["components"]["merged"],
            1.0,
        )

    def test_merged_infers_verify(self) -> None:
        inferred = quality.quality_score({"merged": True})
        self.assertEqual(inferred["components"]["verify"], 1.0)
        self.assertEqual(inferred["score"], 1.0)  # (3*1 + 1*1) / 4

    def test_merged_does_not_override_explicit_verify_fail(self) -> None:
        result = quality.quality_score({"merged": True, "verify": "fail"})
        self.assertEqual(result["components"]["verify"], 0.0)
        self.assertEqual(result["score"], 0.25)  # (0*3 + 1*1) / 4


class QualityScoreTest(unittest.TestCase):
    def test_renormalizes_over_known_components(self) -> None:
        self.assertEqual(quality.quality_score({"verify": "pass"})["score"], 1.0)
        self.assertEqual(quality.quality_score({"verify": "fail"})["score"], 0.0)
        # (0*3 + 1*2) / (3+2)
        self.assertEqual(quality.quality_score({"verify": "fail", "judge": 5})["score"], 0.4)
        # (1*3 + 0.2*2) / 5
        self.assertAlmostEqual(
            quality.quality_score({"verify": "pass", "judge": 1})["score"], 0.68
        )

    def test_unknown_component_does_not_change_mean(self) -> None:
        with_unknown = quality.quality_score(
            {"verify": "pass", "judge": 3, "meta_review": None}
        )
        without = quality.quality_score({"verify": "pass", "judge": 3})
        self.assertEqual(with_unknown["score"], without["score"])

    def test_all_unknown_is_null(self) -> None:
        result = quality.quality_score({})
        self.assertIsNone(result["score"])
        self.assertEqual(result["caps"], [])
        self.assertIsNone(quality.quality_score(None)["score"])

    def test_meta_reject_cap(self) -> None:
        result = quality.quality_score(
            {
                "verify": "pass",
                "meta_review": "reject",
                "judge": 5,
                "regression": 0,
                "patch": 0,
                "merged": True,
            }
        )
        self.assertAlmostEqual(result["score"], 0.40)
        self.assertEqual(result["caps"], ["meta_reject"])

    def test_no_valid_pr_cap(self) -> None:
        result = quality.quality_score({"verify": "pass", "pr_valid": False})
        self.assertEqual(result["score"], 0.50)
        self.assertEqual(result["caps"], ["no_valid_pr"])

    def test_reverted_cap(self) -> None:
        result = quality.quality_score({"verify": "pass", "reverted": True})
        self.assertEqual(result["score"], 0.20)
        self.assertEqual(result["caps"], ["reverted"])

    def test_caps_apply_in_order_and_take_minimum(self) -> None:
        result = quality.quality_score(
            {
                "verify": "pass",
                "meta_review": "reject",
                "merged": True,
                "pr_valid": False,
                "reverted": True,
            }
        )
        self.assertEqual(result["caps"], ["meta_reject", "no_valid_pr", "reverted"])
        self.assertEqual(result["score"], 0.20)
        self.assertEqual(result["cap"], 0.20)

    def test_cap_only_limits_upper_bound(self) -> None:
        # Сырая оценка 0.0 ниже cap 0.4 — cap не поднимает её.
        result = quality.quality_score({"verify": "fail", "meta_review": "reject"})
        self.assertEqual(result["score"], 0.0)
        self.assertEqual(result["caps"], ["meta_reject"])

    def test_pr_valid_true_does_not_cap(self) -> None:
        result = quality.quality_score({"verify": "pass", "pr_valid": True})
        self.assertEqual(result["caps"], [])
        self.assertEqual(result["score"], 1.0)

    def test_caps_recorded_even_when_score_unknown(self) -> None:
        result = quality.quality_score({"reverted": True})
        self.assertIsNone(result["score"])
        self.assertEqual(result["caps"], ["reverted"])


class NonFiniteGuardTest(unittest.TestCase):
    """NaN/Inf не считаются известными значениями и не дают perfect-оценку."""

    NON_FINITE = (float("nan"), float("inf"), float("-inf"))

    def test_clamp01_rejects_non_finite(self) -> None:
        for value in self.NON_FINITE:
            self.assertIsNone(quality._clamp01(value), value)

    def test_judge_component_rejects_non_finite(self) -> None:
        for value in self.NON_FINITE:
            self.assertIsNone(quality._judge_component(value), value)
            self.assertIsNone(quality._judge_component({"normalized": value}), value)
            self.assertIsNone(quality._judge_component({"score": value}), value)
            self.assertIsNone(quality._judge_component({"score": 4, "max": value}), value)
            self.assertIsNone(
                quality.quality_score({"judge": value})["components"]["judge"], value
            )

    def test_nan_judge_does_not_give_perfect_score(self) -> None:
        # До фикса: _clamp01(nan) == 1.0 -> score 0.666667 (2/3).
        result = quality.quality_score({"judge": float("nan"), "merged": False})
        self.assertIsNone(result["components"]["judge"])
        self.assertEqual(result["score"], 0.0)

    def test_non_finite_counts_and_scores_are_unknown(self) -> None:
        for value in self.NON_FINITE:
            with self.subTest(value=value):
                self.assertIsNone(quality._count_of(value))
                self.assertIsNone(quality._score_of(value))
                for key in ("regression", "patch"):
                    self.assertIsNone(
                        quality.quality_score({key: value})["components"][key]
                    )
                    self.assertIsNone(quality.quality_score({key: value})["score"])
                outcome = quality.pair_outcome(value, 0.5)
                self.assertEqual(outcome["outcome"], "excluded")
                self.assertIsNone(outcome["delta"])
                self.assertIsNone(quality._truth(value))
                self.assertIsNone(quality._status_text(value))
                self.assertIsNone(quality._merged_component(value))
                self.assertIsNone(quality.quality_score({"verify": value})["components"]["verify"])

    def test_huge_int_does_not_raise(self) -> None:
        huge = 10**400
        self.assertEqual(
            quality.quality_score({"regression": huge})["components"]["regression"], 0.0
        )
        self.assertEqual(
            quality.quality_score({"patch": huge})["components"]["patch"], 0.0
        )
        self.assertIsNone(quality._judge_component(huge))

    def test_finite_values_still_work(self) -> None:
        self.assertEqual(quality._clamp01(-1), 0.0)
        self.assertEqual(quality._clamp01(2), 1.0)
        self.assertEqual(quality._judge_component(5), 1.0)
        self.assertAlmostEqual(quality._judge_component(2.5), 0.5)
        self.assertEqual(quality._count_of(3.9), 3)
        self.assertEqual(quality._truth(1), True)
        self.assertEqual(quality._merged_component(1.0), 1.0)
        self.assertEqual(quality.pair_outcome(0.5, 0.7)["outcome"], "better")


class PairOutcomeTest(unittest.TestCase):
    def test_basic(self) -> None:
        better = quality.pair_outcome(0.5, 0.7)
        self.assertEqual(better["outcome"], "better")
        self.assertAlmostEqual(better["delta"], 0.2)
        self.assertEqual(quality.pair_outcome(0.7, 0.5)["outcome"], "worse")
        self.assertEqual(quality.pair_outcome(0.5, 0.52)["outcome"], "equal")

    def test_excluded_when_any_side_unknown(self) -> None:
        for a, b in ((None, 0.5), (0.5, None), (None, None)):
            outcome = quality.pair_outcome(a, b)
            self.assertEqual(outcome["outcome"], "excluded")
            self.assertIsNone(outcome["delta"])

    def test_accepts_quality_score_dicts(self) -> None:
        self.assertEqual(quality.pair_outcome(q(0.4), q(0.6))["outcome"], "better")

    # 27 дельт: границы EPS, знаки, нули и исключения.
    DELTA_TABLE = [
        (None, None, "excluded"),
        (None, 0.0, "excluded"),
        (None, 1.0, "excluded"),
        (0.0, None, "excluded"),
        (0.5, None, "excluded"),
        (1.0, None, "excluded"),
        (0.0, 0.0, "equal"),
        (0.0, 0.5, "better"),
        (0.0, 1.0, "better"),
        (0.5, 0.0, "worse"),
        (0.5, 0.5, "equal"),
        (0.5, 1.0, "better"),
        (1.0, 0.0, "worse"),
        (1.0, 0.5, "worse"),
        (1.0, 1.0, "equal"),
        (0.5, 0.45, "equal"),  # delta ровно -EPS
        (0.5, 0.44, "worse"),
        (0.5, 0.549, "equal"),
        (0.5, 0.55, "equal"),  # delta ровно +EPS (float-шум не должен решать)
        (0.5, 0.551, "better"),
        (0.25, 0.30, "equal"),
        (0.25, 0.31, "better"),
        (0.75, 0.70, "equal"),
        (0.75, 0.69, "worse"),
        (0.1, 0.2, "better"),
        (0.9, 0.1, "worse"),
        (0.333, 0.333, "equal"),
    ]

    def test_delta_table_has_27_rows(self) -> None:
        self.assertEqual(len(self.DELTA_TABLE), 27)

    def test_delta_table(self) -> None:
        for a, b, expected in self.DELTA_TABLE:
            self.assertEqual(quality.pair_outcome(a, b)["outcome"], expected, (a, b))


class AggregatePairsTest(unittest.TestCase):
    def test_fewer_than_min_pairs_is_inconclusive(self) -> None:
        result = quality.aggregate_pairs([{"outcome": "better"}, {"outcome": "equal"}])
        self.assertEqual(result["pairs"], 2)
        self.assertEqual(result["verdict"], "inconclusive")
        self.assertFalse(result["significant"])

    def test_two_valid_pairs_inconclusive_even_with_excluded(self) -> None:
        result = quality.aggregate_pairs(
            [
                {"outcome": "better"},
                {"outcome": "equal"},
                {"outcome": "excluded"},
            ]
        )
        self.assertEqual(result["pairs"], 2)
        self.assertEqual(result["excluded"], 1)
        self.assertEqual(result["verdict"], "inconclusive")
        self.assertFalse(result["significant"])

    def test_three_equal_is_tie(self) -> None:
        result = quality.aggregate_pairs([{"outcome": "equal"}] * 3)
        self.assertEqual(result["verdict"], "tie")
        self.assertFalse(result["significant"])

    def test_four_equal_is_tie(self) -> None:
        result = quality.aggregate_pairs([{"outcome": "equal"}] * 4)
        self.assertEqual(result["verdict"], "tie")
        self.assertFalse(result["significant"])

    def test_all_features_better(self) -> None:
        result = quality.aggregate_pairs(
            [
                {"outcome": "better"},
                {"outcome": "equal"},
                {"outcome": "better"},
            ]
        )
        self.assertEqual(result["verdict"], "all_features_better")
        self.assertTrue(result["significant"])

    def test_all_features_better_needs_two(self) -> None:
        result = quality.aggregate_pairs(
            [
                {"outcome": "better"},
                {"outcome": "equal"},
                {"outcome": "equal"},
            ]
        )
        self.assertEqual(result["verdict"], "inconclusive")

    def test_any_worse_blocks_all_features_better(self) -> None:
        result = quality.aggregate_pairs(
            [
                {"outcome": "better"},
                {"outcome": "better"},
                {"outcome": "worse"},
            ]
        )
        self.assertEqual(result["verdict"], "inconclusive")

    def test_mirror_bare_better(self) -> None:
        result = quality.aggregate_pairs(
            [
                {"outcome": "worse"},
                {"outcome": "equal"},
                {"outcome": "worse"},
            ]
        )
        self.assertEqual(result["verdict"], "bare_better")
        self.assertTrue(result["significant"])

    def test_mixed_better_and_worse_is_inconclusive(self) -> None:
        result = quality.aggregate_pairs(
            [
                {"outcome": "better"},
                {"outcome": "worse"},
                {"outcome": "equal"},
            ]
        )
        self.assertEqual(result["verdict"], "inconclusive")

    def test_raw_score_pairs_are_accepted(self) -> None:
        result = quality.aggregate_pairs([(0.1, 0.5), (0.2, 0.6), (0.5, 0.5)])
        self.assertEqual(result["pairs"], 3)
        self.assertEqual(result["better"], 2)
        self.assertEqual(result["verdict"], "all_features_better")

    def test_dict_pairs_are_accepted(self) -> None:
        result = quality.aggregate_pairs(
            [
                {"a": 0.9, "b": 0.1},
                {"a": 0.9, "b": 0.2},
                {"a": 0.9, "b": 0.3},
            ]
        )
        self.assertEqual(result["verdict"], "bare_better")

    def test_unrecognized_outcome_counts_as_excluded(self) -> None:
        result = quality.aggregate_pairs(
            [{"outcome": "weird"}, {"outcome": "better"}, {"outcome": "equal"}]
        )
        self.assertEqual(result["pairs"], 2)
        self.assertEqual(result["excluded"], 1)
        self.assertEqual(result["verdict"], "inconclusive")

    def test_empty_is_inconclusive(self) -> None:
        result = quality.aggregate_pairs([])
        self.assertEqual(result["pairs"], 0)
        self.assertEqual(result["verdict"], "inconclusive")
        self.assertFalse(result["significant"])


class RetryReasonTest(unittest.TestCase):
    def test_categories(self) -> None:
        cases = {
            None: "unknown",
            "": "unknown",
            "HTTP 503 from provider": "provider_error",
            "429 rate limit": "provider_error",
            "slot busy: lease held": "slot_busy",
            "request timed out after 600s": "timeout",
            "Connection reset by peer": "network",
            "401 Unauthorized": "auth",
            "merge conflict in scripts/x.py": "merge_conflict",
            "pytest failed: 3 assertions": "tests_failed",
            "verify rejected the PR": "verify_failed",
            # Порядок правил фиксирован: таймаут раньше тестов, assert раньше verify.
            "pytest timeout after 60s": "timeout",
            "verify assertion failed": "tests_failed",
            "run cancelled by user": "cancelled",
            "latest attempt failed": "unknown",
            "something odd": "unknown",
        }
        for reason, expected in cases.items():
            self.assertEqual(quality.classify_retry_reason(reason), expected, reason)

    def test_retryable(self) -> None:
        self.assertTrue(quality.is_retryable("timeout"))
        self.assertTrue(quality.is_retryable("slot busy"))
        self.assertTrue(quality.is_retryable("provider 502"))
        self.assertFalse(quality.is_retryable("tests failed"))
        self.assertFalse(quality.is_retryable("401 unauthorized"))
        self.assertFalse(quality.is_retryable(None))


class PatchStatsTest(unittest.TestCase):
    def test_real_diff(self) -> None:
        stats = quality.parse_patch_stats(REAL_DIFF)
        self.assertEqual(stats["additions"], 5)
        self.assertEqual(stats["deletions"], 4)
        self.assertEqual(stats["files"], 4)
        self.assertEqual(
            stats["regression_files"],
            ["src/gone.py", "src/keep.py", "src/old_name.py"],
        )
        self.assertEqual(
            stats["paths"],
            [
                "src/gone.py",
                "src/keep.py",
                "src/new.py",
                "src/old_name.py",
                "src/renamed.py",
            ],
        )

    def test_new_files_are_not_regressions(self) -> None:
        diff = (
            "diff --git a/src/fresh.py b/src/fresh.py\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/src/fresh.py\n"
            "@@ -0,0 +1 @@\n"
            "+hello\n"
        )
        stats = quality.parse_patch_stats(diff)
        self.assertEqual(stats["regression_files"], [])
        self.assertEqual(stats["additions"], 1)
        self.assertEqual(stats["files"], 1)

    def test_regression_files_are_unique(self) -> None:
        diff = (
            "diff --git a/x.py b/x.py\n"
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -1 +1 @@\n"
            "-a\n"
            "+b\n"
            "diff --git a/x.py b/x.py\n"
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -2 +2 @@\n"
            "-c\n"
            "+d\n"
        )
        stats = quality.parse_patch_stats(diff)
        self.assertEqual(stats["regression_files"], ["x.py"])
        self.assertEqual(stats["files"], 2)
        self.assertEqual(stats["additions"], 2)
        self.assertEqual(stats["deletions"], 2)

    def test_empty_and_none(self) -> None:
        for value in (None, ""):
            stats = quality.parse_patch_stats(value)
            self.assertEqual(stats["additions"], 0)
            self.assertEqual(stats["deletions"], 0)
            self.assertEqual(stats["files"], 0)
            self.assertEqual(stats["regression_files"], [])

    def test_deleted_file_is_regression(self) -> None:
        diff = (
            "diff --git a/old.py b/old.py\n"
            "deleted file mode 100644\n"
            "--- a/old.py\n"
            "+++ /dev/null\n"
            "@@ -1 +0,0 @@\n"
            "-gone\n"
        )
        stats = quality.parse_patch_stats(diff)
        self.assertEqual(stats["regression_files"], ["old.py"])
        self.assertEqual(stats["deletions"], 1)

    def test_pure_rename(self) -> None:
        diff = (
            "diff --git a/old.py b/new.py\n"
            "similarity index 100%\n"
            "rename from old.py\n"
            "rename to new.py\n"
        )
        stats = quality.parse_patch_stats(diff)
        self.assertEqual(stats["files"], 1)
        self.assertEqual(stats["regression_files"], ["old.py"])
        self.assertEqual(stats["paths"], ["new.py", "old.py"])

    def test_plain_unified_diff_without_git_header(self) -> None:
        diff = "--- a/x.py\t2020-01-01 00:00:00\n+++ b/x.py\t2020-01-01 00:00:01\n@@ -1 +1 @@\n-old\n+new\n"
        stats = quality.parse_patch_stats(diff)
        self.assertEqual(stats["files"], 1)
        self.assertEqual(stats["regression_files"], ["x.py"])
        self.assertEqual(stats["additions"], 1)
        self.assertEqual(stats["deletions"], 1)

    def test_binary_diff(self) -> None:
        diff = (
            "diff --git a/img.png b/img.png\n"
            "index 1111111..2222222 100644\n"
            "Binary files a/img.png and b/img.png differ\n"
        )
        stats = quality.parse_patch_stats(diff)
        self.assertEqual(stats["files"], 1)
        self.assertEqual(stats["regression_files"], ["img.png"])
        self.assertEqual(stats["additions"], 0)
        self.assertEqual(stats["deletions"], 0)

    def test_hunk_content_that_looks_like_headers(self) -> None:
        diff = (
            "diff --git a/x.py b/x.py\n"
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -1,2 +1,2 @@\n"
            "--- old line\n"
            "+++ new line\n"
            " context\n"
        )
        stats = quality.parse_patch_stats(diff)
        self.assertEqual(stats["files"], 1)
        self.assertEqual(stats["regression_files"], ["x.py"])
        self.assertEqual(stats["additions"], 1)
        self.assertEqual(stats["deletions"], 1)

    def test_quoted_path_with_octal_escape(self) -> None:
        diff = (
            'diff --git "a/\\321\\204.py" "b/\\321\\204.py"\n'
            '--- "a/\\321\\204.py"\n'
            '+++ "b/\\321\\204.py"\n'
            "@@ -1 +1 @@\n"
            "-a\n"
            "+b\n"
        )
        stats = quality.parse_patch_stats(diff)
        self.assertEqual(stats["regression_files"], ["ф.py"])
        self.assertEqual(stats["paths"], ["ф.py"])

    def test_no_newline_marker_is_not_content(self) -> None:
        diff = (
            "diff --git a/x.py b/x.py\n"
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -1 +1 @@\n"
            "-a\n"
            "\\ No newline at end of file\n"
            "+b\n"
            "\\ No newline at end of file\n"
        )
        stats = quality.parse_patch_stats(diff)
        self.assertEqual(stats["additions"], 1)
        self.assertEqual(stats["deletions"], 1)

    def test_git_binary_patch_payload_is_not_content(self) -> None:
        diff = (
            "diff --git a/img.png b/img.png\n"
            "index 1111111..2222222 100644\n"
            "GIT binary patch\n"
            "literal 5\n"
            "+fake-added-line\n"
            "-fake-deleted-line\n"
            "@@ -1 +1 @@\n"
            "\n"
            "diff --git a/x.py b/x.py\n"
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
        )
        stats = quality.parse_patch_stats(diff)
        # Строки payload бинарного блока не считаются содержимым диффа.
        self.assertEqual(stats["additions"], 1)
        self.assertEqual(stats["deletions"], 1)
        self.assertEqual(stats["files"], 2)

    def test_crlf_diff(self) -> None:
        diff = (
            "diff --git a/x.py b/x.py\r\n"
            "--- a/x.py\r\n"
            "+++ b/x.py\r\n"
            "@@ -1,2 +1,2 @@\r\n"
            "-old\r\n"
            "+new\r\n"
            " context\r\n"
        )
        stats = quality.parse_patch_stats(diff)
        self.assertEqual(stats["additions"], 1)
        self.assertEqual(stats["deletions"], 1)
        self.assertEqual(stats["regression_files"], ["x.py"])
        self.assertEqual(stats["paths"], ["x.py"])

    def test_hunk_with_overstated_counters_recovers(self) -> None:
        # Счётчики заголовка больше фактических строк: следующий файл не теряется.
        diff = (
            "diff --git a/x.py b/x.py\n"
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -1,5 +1,5 @@\n"
            "-old\n"
            "+new\n"
            "diff --git a/y.py b/y.py\n"
            "--- a/y.py\n"
            "+++ b/y.py\n"
            "@@ -1 +1 @@\n"
            "-a\n"
            "+b\n"
        )
        stats = quality.parse_patch_stats(diff)
        self.assertEqual(stats["additions"], 2)
        self.assertEqual(stats["deletions"], 2)
        self.assertEqual(stats["files"], 2)
        self.assertEqual(stats["regression_files"], ["x.py", "y.py"])

    def test_plain_diff_deleted_file_does_not_swallow_next_entry(self) -> None:
        # У удалённого файла +++ = /dev/null (новый путь None). Следующий ---
        # обязан открыть новую запись, а не перезаписать старый путь: иначе
        # files/paths/regression_files занижаются (meta-review reject).
        diff = (
            "--- a/gone.txt\n"
            "+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n"
            "-old1\n"
            "-old2\n"
            "--- a/kept.txt\n"
            "+++ b/kept.txt\n"
            "@@ -1 +1 @@\n"
            "-before\n"
            "+after\n"
        )
        stats = quality.parse_patch_stats(diff)
        self.assertEqual(stats["additions"], 1)
        self.assertEqual(stats["deletions"], 3)
        self.assertEqual(stats["files"], 2)
        self.assertEqual(stats["paths"], ["gone.txt", "kept.txt"])
        self.assertEqual(stats["regression_files"], ["gone.txt", "kept.txt"])


class PatchParserIdentityTest(unittest.TestCase):
    """Дедуп с каноническим парсером ab_quality (#302, T30): одна грамматика.

    На общем подмножестве оба парсера обязаны разбирать одинаковые входы
    одинаково: ``size`` общего парсера == ``additions + deletions``, а новые
    пути совпадают подмножеством ``paths``. Расширения ``parse_patch_stats``,
    которых у общего парсера нет (git-кавычки, payload ``GIT binary patch``),
    из общего инварианта исключены сознательно.
    """

    CASES: dict[str, str] = {
        "real_diff": REAL_DIFF,
        "new_file": (
            "diff --git a/src/fresh.py b/src/fresh.py\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/src/fresh.py\n"
            "@@ -0,0 +1 @@\n"
            "+hello\n"
        ),
        "deleted_file": (
            "diff --git a/old.py b/old.py\n"
            "deleted file mode 100644\n"
            "--- a/old.py\n"
            "+++ /dev/null\n"
            "@@ -1 +0,0 @@\n"
            "-gone\n"
        ),
        "pure_rename": (
            "diff --git a/old.py b/new.py\n"
            "similarity index 100%\n"
            "rename from old.py\n"
            "rename to new.py\n"
        ),
        "plain_unified": (
            "--- a/x.py\t2020-01-01 00:00:00\n"
            "+++ b/x.py\t2020-01-01 00:00:01\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
        ),
        "headers_inside_hunk": (
            "diff --git a/x.py b/x.py\n"
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -1,2 +1,2 @@\n"
            "--- old line\n"
            "+++ new line\n"
            " context\n"
        ),
        "no_newline_marker": (
            "diff --git a/x.py b/x.py\n"
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -1 +1 @@\n"
            "-a\n"
            "\\ No newline at end of file\n"
            "+b\n"
            "\\ No newline at end of file\n"
        ),
        "overstated_counters": (
            "diff --git a/x.py b/x.py\n"
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -1,5 +1,5 @@\n"
            "-old\n"
            "+new\n"
            "diff --git a/y.py b/y.py\n"
            "--- a/y.py\n"
            "+++ b/y.py\n"
            "@@ -1 +1 @@\n"
            "-a\n"
            "+b\n"
        ),
        "two_entries_same_file": (
            "diff --git a/x.py b/x.py\n"
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -1 +1 @@\n"
            "-a\n"
            "+b\n"
            "diff --git a/x.py b/x.py\n"
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -2 +2 @@\n"
            "-c\n"
            "+d\n"
        ),
        "crlf": (
            "diff --git a/x.py b/x.py\r\n"
            "--- a/x.py\r\n"
            "+++ b/x.py\r\n"
            "@@ -1,2 +1,2 @@\r\n"
            "-old\r\n"
            "+new\r\n"
            " context\r\n"
        ),
    }

    def test_hunk_grammar_is_shared_with_ab_quality(self) -> None:
        """Грамматика хунков одна на репо: импорт, а не вторая копия (T30)."""
        self.assertIs(quality._HUNK_RE, ab_quality._HUNK_RE)

    def test_size_identity_with_common_parser(self) -> None:
        """``size`` общего парсера == additions + deletions на общих входах."""
        for name, diff in self.CASES.items():
            with self.subTest(case=name):
                size, _files = ab_quality.parse_patch_text(diff)
                stats = quality.parse_patch_stats(diff)
                self.assertEqual(size, stats["additions"] + stats["deletions"])

    def test_new_side_paths_subset_of_stats_paths(self) -> None:
        """Новые пути общего парсера не противоречат ``paths`` stats."""
        for name, diff in self.CASES.items():
            with self.subTest(case=name):
                _size, files = ab_quality.parse_patch_text(diff)
                stats = quality.parse_patch_stats(diff)
                self.assertTrue(set(files).issubset(set(stats["paths"])))

    def test_parse_is_deterministic(self) -> None:
        """Тот же вход -> тот же результат (детерминизм без сети и состояния)."""
        for name, diff in self.CASES.items():
            with self.subTest(case=name):
                self.assertEqual(
                    quality.parse_patch_stats(diff),
                    quality.parse_patch_stats(diff),
                )


if __name__ == "__main__":
    unittest.main()
