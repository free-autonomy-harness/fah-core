"""Core-часть quality-тестов (#208/#301, rework #297 после #280).

build_report/render_markdown классы исходного #297 (ValidPr/Patch/Cost/
Evidence/Aggregates) и CompareQualityTest тестируют leaf-скрипты
ab_report/ab_compare и в core не переносятся — они уходят в fah-shell PR
вместе с этими скриптами. Здесь: те же факты на уровне хелперов
scripts.ab_quality (бывший ab_report) + BatchQualityTest из #297 как есть.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ab_batch, ab_quality  # noqa: E402

PATCH_A = (
    "diff --git a/src/a.py b/src/a.py\n"
    "--- a/src/a.py\n"
    "+++ b/src/a.py\n"
    "@@ -1 +1 @@\n"
    "-old\n"
    "+new\n"
    "+new2\n"
)
PATCH_AB = PATCH_A + (
    "diff --git a/src/b.py b/src/b.py\n"
    "--- a/src/b.py\n"
    "+++ b/src/b.py\n"
    "@@ -1 +1 @@\n"
    "-x\n"
    "+y\n"
)
VERIFY_OK = [{"name": "unit", "ok": True}, {"name": "lint", "ok": True}]


class ComputeValidPrTest(unittest.TestCase):
    def test_valid_pr_true_from_all_facts(self) -> None:
        self.assertIs(ab_quality.compute_valid_pr(
            pr_exists=True, patch_size=3, patch_files=["src/a.py"],
            status="success", review_passed=True), True)

    def test_valid_pr_false_components(self) -> None:
        base = dict(pr_exists=True, patch_size=3, patch_files=["src/a.py"],
                    status="success", review_passed=True)
        self.assertIs(ab_quality.compute_valid_pr(
            **{**base, "patch_size": 0, "patch_files": []}), False)
        self.assertIs(ab_quality.compute_valid_pr(
            **{**base, "status": "partial"}), False)
        self.assertIs(ab_quality.compute_valid_pr(
            **{**base, "review_passed": False}), False)
        self.assertIs(ab_quality.compute_valid_pr(
            **{**base, "pr_exists": False}), False)

    def test_valid_pr_unknown_without_review_or_pr(self) -> None:
        # Нет review-evidence — unknown, а не ложное False/True.
        self.assertIsNone(ab_quality.compute_valid_pr(
            pr_exists=True, patch_size=3, patch_files=["src/a.py"],
            status="success", review_passed=None))
        # До find_pr в run_mode компонента PR ещё нет: unknown, не True.
        self.assertIsNone(ab_quality.compute_valid_pr(
            pr_exists=None, patch_size=3, patch_files=["src/a.py"],
            status="success", review_passed=True))


class PatchStatsTest(unittest.TestCase):
    def test_patch_size_counts_insertions_deletions_and_files(self) -> None:
        # a.py: -old +new +new2 = 3; b.py: -x +y = 2; заголовки +++/--- не считаются.
        self.assertEqual(ab_quality.parse_patch_text(PATCH_AB),
                         (5, ["src/a.py", "src/b.py"]))
        self.assertEqual(ab_quality.parse_patch_text(""), (0, []))

    def test_patch_stats_from_dir_missing_and_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            self.assertEqual(ab_quality.patch_stats_from_dir(run), (None, None))
            (run / "patch.diff").write_text("", encoding="utf-8")
            self.assertEqual(ab_quality.patch_stats_from_dir(run), (0, []))
            (run / "patch.diff").write_text(PATCH_A, encoding="utf-8")
            self.assertEqual(ab_quality.patch_stats_from_dir(run),
                             (3, ["src/a.py"]))


class VerifyReviewHelpersTest(unittest.TestCase):
    def test_verify_last_attempt_wins_and_failures(self) -> None:
        retry = {"attempts": [
            {"verify": [{"name": "unit", "ok": False}]},
            {"verify": VERIFY_OK},
        ]}
        fail = {"attempts": [
            {"verify": [{"name": "unit", "ok": True}, {"name": "lint", "ok": False}]},
        ]}
        nochecks = {"attempts": [{"verify": []}]}
        broken = {"attempts": [{"verify": ["oops"]}]}
        self.assertIs(ab_quality.verify_passed_from_sources([retry]), True)
        self.assertIs(ab_quality.verify_passed_from_sources([fail]), False)
        # Пустые чеки — неизвестно, а не «пройдено».
        self.assertIsNone(ab_quality.verify_passed_from_sources([nochecks]))
        self.assertIs(ab_quality.verify_passed_from_sources([broken]), False)

    def test_verify_explicit_flag_fallback_without_checks(self) -> None:
        self.assertIs(ab_quality.verify_passed_from_sources(
            [{"verify_passed": True}]), True)
        self.assertIsNone(ab_quality.verify_passed_from_sources([{}]))

    def test_review_passed_from_words_and_flags(self) -> None:
        self.assertIs(ab_quality.review_passed_from_sources([{"review": "PASS"}]), True)
        self.assertIs(ab_quality.review_passed_from_sources([{"review": "approved"}]), True)
        self.assertIs(ab_quality.review_passed_from_sources([{"review": "FAIL"}]), False)
        self.assertIs(ab_quality.review_passed_from_sources(
            [{"review_passed": False}]), False)
        self.assertIsNone(ab_quality.review_passed_from_sources([{"review": "???"}]))
        self.assertIsNone(ab_quality.review_passed_from_sources([{}]))


class ScalarHelpersTest(unittest.TestCase):
    def test_int_str_file_list_edges(self) -> None:
        self.assertIsNone(ab_quality.int_or_none(True))  # bool — не число
        self.assertEqual(ab_quality.int_or_none("17"), 17)
        self.assertEqual(ab_quality.int_or_none(2.0), 2)
        self.assertIsNone(ab_quality.int_or_none(-1))
        self.assertIsNone(ab_quality.int_or_none("bogus"))
        self.assertEqual(ab_quality.str_or_none(" x "), "x")
        self.assertIsNone(ab_quality.str_or_none("  "))
        self.assertEqual(ab_quality.file_list_or_none([]), [])
        self.assertEqual(ab_quality.file_list_or_none(
            [{"path": "a.py"}, "b.py", "a.py"]), ["a.py", "b.py"])
        # Непустой, но ни одного читаемого пути — unknown, не [].
        self.assertIsNone(ab_quality.file_list_or_none([123]))

    def test_regression_files_scope_logic(self) -> None:
        self.assertEqual(ab_quality.regression_from(
            ["src/a.py", "src/b.py"], ["src/a.py"]), ["src/b.py"])
        self.assertEqual(ab_quality.regression_from(
            ["src/b.py", "src/a.py"], ["src/keep.py"]),
            ["src/a.py", "src/b.py"])  # отсортировано
        # Без scope или без списка файлов — unknown, а не [].
        self.assertIsNone(ab_quality.regression_from(["src/a.py"], None))
        self.assertIsNone(ab_quality.regression_from(None, ["src/a.py"]))

    def test_seed_or_none_and_sources(self) -> None:
        self.assertEqual(ab_quality.seed_or_none(0), 0)  # 0 валиден
        self.assertEqual(ab_quality.seed_or_none("42"), 42)
        self.assertIsNone(ab_quality.seed_or_none(True))  # bool — не seed
        self.assertIsNone(ab_quality.seed_or_none("bogus"))
        self.assertIsNone(ab_quality.seed_or_none(None))
        self.assertEqual(ab_quality.seed_from_sources(
            [{"seed": "bogus"}, {"seed": 7}], "seed"), 7)

    def test_cost_unknown_constant(self) -> None:
        self.assertEqual(ab_quality.COST_UNKNOWN, "unknown")


class FakeApi:
    """Минимум GitHub API для Batch.collect_metrics/run_mode без сети."""

    def __init__(self) -> None:
        self.variables: dict[tuple[str, str], str] = {}
        self.artifacts: dict[int, dict] = {}
        self.labels: list[tuple[str, int, list[str]]] = []

    def get_variable(self, repo, name):
        return self.variables.get((repo, name))

    def set_variable(self, repo, name, value):
        self.variables[(repo, name)] = value

    def delete_variable(self, repo, name):
        self.variables.pop((repo, name), None)

    def add_labels(self, repo, number, names):
        self.labels.append(("add", int(number), list(names)))

    def remove_label(self, repo, number, names):
        self.labels.append(("remove", int(number), list(names)))

    def download_artifact_named(self, repo, run_id, name, dest):
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        for filename, content in self.artifacts[int(run_id)].items():
            (dest / filename).write_text(content, encoding="utf-8")
        return dest


def make_batch_cfg(tmpdir: str) -> dict:
    return {
        "target": "fain",
        "target_repo": "o/fain",
        "issue_repo": "o/fah-core",
        "work_repo": "o/fah-work",
        "model_route": "glm-test",
        "report": str(Path(tmpdir) / "ab_batch_report.json"),
        "dry_run": True,
        "run_timeout": 60,
        "publish_timeout": 60,
    }


class BatchQualityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeApi()
        self.batch = ab_batch.Batch(self.fake, make_batch_cfg(self.tmp.name))

    def test_collect_metrics_quality_and_unknown_cost(self) -> None:
        meta = {
            "status": "success",
            "attempts": [{"kind": "route", "duration_s": 5, "verify": VERIFY_OK}],
            "retries": 1,
            "retry_reason": "verify failed",
            "scope_files": ["src/a.py"],
        }
        self.fake.artifacts[555] = {
            "meta.json": json.dumps(meta),
            "patch.diff": PATCH_AB,
            "usage-x.json": json.dumps({"estimated_cost_usd": 0.25, "api_calls": 1}),
        }
        metrics = self.batch.collect_metrics(555)
        self.assertEqual(metrics["cost_usd"], 0.25)
        self.assertEqual(metrics["patch_size"], 5)
        self.assertEqual(metrics["patch_files"], ["src/a.py", "src/b.py"])
        self.assertIs(metrics["verify_passed"], True)
        self.assertEqual(metrics["retries"], 1)
        self.assertEqual(metrics["retry_reason"], "verify failed")
        self.assertEqual(metrics["regression_files"], ["src/b.py"])

        self.fake.artifacts[556] = {"meta.json": json.dumps({"status": "success"})}
        metrics = self.batch.collect_metrics(556)
        self.assertEqual(metrics["cost_usd"], "unknown")
        self.assertIsNone(metrics["patch_size"])
        self.assertIsNone(metrics["verify_passed"])

    def _run_leg(self, pr_number):
        self.batch.dispatch_and_wait = lambda *a, **k: {
            "id": 900, "conclusion": "success",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:01:00Z",
        }
        self.batch.collect_metrics = lambda run_id: {
            "attempts": 1, "wall_s": 10.0, "cost_usd": "unknown", "lessons": 0,
            "meta_status": "success", "patch_size": 3,
            "patch_files": ["src/a.py"], "verify_passed": True,
            "review_passed": True, "merge_sha": None, "retries": None,
            "retry_reason": None, "regression_files": None,
        }
        self.batch.find_pr = lambda *a, **k: pr_number
        entry: dict = {}
        pair = {"pair": "pair1", "baseline": 1, "retrieved": 2}
        return self.batch.run_mode(pair, "retrieved", 2, "a" * 40, entry)

    def test_run_mode_leg_carries_quality(self) -> None:
        result = self._run_leg(321)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["pr"], 321)
        self.assertIs(result["valid_pr"], True)
        self.assertEqual(result["cost_usd"], "unknown")
        self.assertEqual(result["patch_size"], 3)
        self.assertIs(result["verify_passed"], True)

    def test_run_mode_missing_pr_is_known_false(self) -> None:
        result = self._run_leg(None)
        self.assertIsNone(result["pr"])
        self.assertIs(result["valid_pr"], False)



if __name__ == "__main__":
    unittest.main()
