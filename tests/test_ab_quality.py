from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ab_batch, ab_compare  # noqa: E402
from scripts.ab_report import build_report, render_markdown  # noqa: E402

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


def by_run(report: dict) -> dict[str, dict]:
    return {row["run"]: row for row in report["rows"]}


class QualityFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def make_run(
        self,
        name: str,
        *,
        status: str = "success",
        memory: dict | None = None,
        meta: dict | None = None,
        attempts: list | None = None,
        patch: str | None = PATCH_A,
        usage_cost: float | None = 0.5,
        extra_files: dict | None = None,
    ) -> Path:
        run = self.dir / name
        run.mkdir(parents=True)
        meta_data: dict = {
            "status": status,
            "route": "glm-test",
            "model": "test-model",
            "attempts": (
                attempts
                if attempts is not None
                else [{"kind": "route", "duration_s": 10, "verify": VERIFY_OK}]
            ),
        }
        if meta:
            meta_data.update(meta)
        (run / "meta.json").write_text(json.dumps(meta_data), encoding="utf-8")
        (run / "memory.json").write_text(
            json.dumps(memory if memory is not None else {"enabled": True}),
            encoding="utf-8",
        )
        if patch is not None:
            (run / "patch.diff").write_text(patch, encoding="utf-8")
        if usage_cost is not None:
            (run / "usage.json").write_text(
                json.dumps({
                    "api_calls": 2, "input_tokens": 10, "output_tokens": 5,
                    "estimated_cost": usage_cost,
                }),
                encoding="utf-8",
            )
        for filename, content in (extra_files or {}).items():
            text = content if isinstance(content, str) else json.dumps(content)
            (run / filename).write_text(text, encoding="utf-8")
        return run

    def write_outcomes(self, outcomes: dict, *, inside: bool = False) -> Path:
        path = (self.dir if inside else self.dir.parent) / "outcomes.json"
        path.write_text(json.dumps(outcomes), encoding="utf-8")
        return path


class ValidPrTest(QualityFixture):
    def test_valid_pr_true_from_all_facts(self) -> None:
        self.make_run("run-ok")
        path = self.write_outcomes(
            {"run-ok": {"pr": 42, "review": "PASS", "merged": False}}
        )
        report = build_report(self.dir, path)
        row = by_run(report)["run-ok"]
        self.assertEqual(row["pr"], 42)
        self.assertIs(row["valid_pr"], True)
        self.assertIs(row["verify_passed"], True)
        self.assertEqual(row["patch_size"], 3)
        self.assertEqual(row["patch_files"], ["src/a.py"])
        self.assertIsNone(row["merge_sha"])
        agg = report["by_mode"]["retrieved"]
        self.assertEqual(agg["valid_pr_rate"], 1.0)
        self.assertEqual(agg["verify_pass_rate"], 1.0)

    def test_valid_pr_false_on_empty_patch(self) -> None:
        self.make_run("run-empty", patch="")
        path = self.write_outcomes({"run-empty": {"pr": 42, "review": "PASS"}})
        row = by_run(build_report(self.dir, path))["run-empty"]
        self.assertEqual(row["patch_size"], 0)
        self.assertEqual(row["patch_files"], [])
        self.assertIs(row["valid_pr"], False)

    def test_valid_pr_false_on_partial_status(self) -> None:
        self.make_run("run-partial", status="partial")
        path = self.write_outcomes({"run-partial": {"pr": 42, "review_passed": True}})
        row = by_run(build_report(self.dir, path))["run-partial"]
        self.assertIs(row["valid_pr"], False)

    def test_valid_pr_false_on_review_fail(self) -> None:
        self.make_run("run-fail")
        path = self.write_outcomes({"run-fail": {"pr": 42, "review": "FAIL"}})
        row = by_run(build_report(self.dir, path))["run-fail"]
        self.assertIs(row["valid_pr"], False)

    def test_valid_pr_unknown_without_review(self) -> None:
        """Нет review-evidence — unknown, а не ложное False/True."""
        self.make_run("run-noreview")
        path = self.write_outcomes({"run-noreview": {"pr": 42}})
        report = build_report(self.dir, path)
        self.assertIsNone(by_run(report)["run-noreview"]["valid_pr"])
        self.assertIsNone(report["by_mode"]["retrieved"]["valid_pr_rate"])

    def test_explicit_valid_pr_only_as_fallback(self) -> None:
        self.make_run("run-explicit")
        self.make_run("run-conflict", patch="")
        path = self.write_outcomes({
            "run-explicit": {"pr": 1, "valid_pr": True},
            "run-conflict": {"pr": 2, "review": "PASS", "valid_pr": True},
        })
        rows = by_run(build_report(self.dir, path))
        self.assertIs(rows["run-explicit"]["valid_pr"], True)
        # Вычисленное False (пустой patch) побеждает явный True.
        self.assertIs(rows["run-conflict"]["valid_pr"], False)

    def test_verify_last_attempt_wins_and_failures(self) -> None:
        self.make_run("run-retry", attempts=[
            {"kind": "route", "duration_s": 1,
             "verify": [{"name": "unit", "ok": False}]},
            {"kind": "route", "duration_s": 1, "verify": VERIFY_OK},
        ])
        self.make_run("run-fail", attempts=[
            {"kind": "route", "duration_s": 1,
             "verify": [{"name": "unit", "ok": True}, {"name": "lint", "ok": False}]},
        ])
        self.make_run("run-nochecks", attempts=[
            {"kind": "route", "duration_s": 1, "verify": []},
        ])
        self.make_run("run-broken-check", attempts=[
            {"kind": "route", "duration_s": 1, "verify": ["oops"]},
        ])
        rows = by_run(build_report(self.dir, None))
        self.assertIs(rows["run-retry"]["verify_passed"], True)
        self.assertIs(rows["run-fail"]["verify_passed"], False)
        # Пустые чеки — неизвестно, а не «пройдено».
        self.assertIsNone(rows["run-nochecks"]["verify_passed"])
        self.assertIs(rows["run-broken-check"]["verify_passed"], False)

    def test_verify_explicit_flag_fallback_without_checks(self) -> None:
        self.make_run("run-flag", attempts=[{"kind": "route", "duration_s": 1}])
        path = self.write_outcomes({"run-flag": {"verify_passed": True}})
        row = by_run(build_report(self.dir, path))["run-flag"]
        self.assertIs(row["verify_passed"], True)


class PatchRegressionRetriesTest(QualityFixture):
    def test_patch_size_counts_insertions_deletions_and_files(self) -> None:
        self.make_run("run-patch", patch=PATCH_AB)
        row = by_run(build_report(self.dir, None))["run-patch"]
        # a.py: -old +new +new2 = 3; b.py: -x +y = 2; заголовки +++/--- не считаются.
        self.assertEqual(row["patch_size"], 5)
        self.assertEqual(row["patch_files"], ["src/a.py", "src/b.py"])

    def test_patch_size_explicit_fallback_and_invalid(self) -> None:
        self.make_run("run-explicit", patch=None, meta={"patch_size": 17})
        self.make_run("run-invalid", patch=None, meta={"patch_size": True})
        rows = by_run(build_report(self.dir, None))
        self.assertEqual(rows["run-explicit"]["patch_size"], 17)
        self.assertIsNone(rows["run-invalid"]["patch_size"])

    def test_regression_files_scope_logic(self) -> None:
        self.make_run("run-out", patch=PATCH_AB)
        self.make_run("run-noscope", patch=PATCH_AB)
        self.make_run("run-in", patch=PATCH_AB)
        path = self.write_outcomes({
            "run-out": {"scope_files": ["src/a.py"]},
            "run-in": {"scope_files": ["src/a.py", "src/b.py"]},
        })
        rows = by_run(build_report(self.dir, path))
        self.assertEqual(rows["run-out"]["regression_files"], ["src/b.py"])
        # Без scope — unknown, а не ложное «регрессий нет».
        self.assertIsNone(rows["run-noscope"]["regression_files"])
        self.assertEqual(rows["run-in"]["regression_files"], [])

    def test_retries_explicit_only_never_from_attempts(self) -> None:
        self.make_run("run-retried", meta={
            "retries": 2, "retry_reason": "verify failed",
        }, attempts=[
            {"kind": "route", "duration_s": 1}, {"kind": "route", "duration_s": 1},
        ])
        self.make_run("run-plain", attempts=[
            {"kind": "route", "duration_s": 1}, {"kind": "route", "duration_s": 1},
            {"kind": "route", "duration_s": 1},
        ])
        self.make_run("run-zero", meta={
            "retries": 0, "retry_reason": "stale reason",
        })
        rows = by_run(build_report(self.dir, None))
        self.assertEqual(rows["run-retried"]["retries"], 2)
        self.assertEqual(rows["run-retried"]["retry_reason"], "verify failed")
        # Три route-attempt не превращаются в retries=2.
        self.assertIsNone(rows["run-plain"]["retries"])
        self.assertIsNone(rows["run-plain"]["retry_reason"])
        self.assertEqual(rows["run-zero"]["retries"], 0)
        self.assertIsNone(rows["run-zero"]["retry_reason"])

    def test_merge_sha_alias_and_merge_rate(self) -> None:
        self.make_run("run-sha")
        self.make_run("run-unmerged")
        path = self.write_outcomes({
            "run-sha": {"merge_commit_sha": "abc123def456"},
            "run-unmerged": {"merged": False},
        })
        report = build_report(self.dir, path)
        rows = by_run(report)
        self.assertEqual(rows["run-sha"]["merge_sha"], "abc123def456")
        self.assertIsNone(rows["run-sha"]["merged"])
        agg = report["by_mode"]["retrieved"]
        # merged_rate — прежняя семантика (только outcomes.merged): 0/1.
        self.assertEqual(agg["merged_rate"], 0.0)
        # merge_rate учитывает merge_sha как факт merge: 1 из 2 известных.
        self.assertEqual(agg["merge_rate"], 0.5)


class CostTest(QualityFixture):
    def test_cost_unknown_without_usage(self) -> None:
        self.make_run("run-nocost", usage_cost=None)
        report = build_report(self.dir, None)
        row = by_run(report)["run-nocost"]
        self.assertEqual(row["cost_usd"], "unknown")
        self.assertEqual(row["api_calls"], 0)
        agg = report["by_mode"]["retrieved"]
        self.assertIsNone(agg["total_cost_usd"])
        self.assertEqual(agg["cost_known_runs"], 0)
        markdown = render_markdown(report)
        self.assertIn("unknown", markdown)
        self.assertNotIn("None", markdown.split("Baseline-проверка")[0])

    def test_cost_zero_is_known_with_usage_record(self) -> None:
        self.make_run("run-free", usage_cost=0.0)
        report = build_report(self.dir, None)
        row = by_run(report)["run-free"]
        self.assertEqual(row["cost_usd"], 0.0)
        agg = report["by_mode"]["retrieved"]
        self.assertEqual(agg["total_cost_usd"], 0.0)
        self.assertEqual(agg["cost_known_runs"], 1)

    def test_total_cost_sums_only_known(self) -> None:
        self.make_run("run-known", usage_cost=0.5)
        self.make_run("run-unknown", usage_cost=None)
        agg = build_report(self.dir, None)["by_mode"]["retrieved"]
        self.assertEqual(agg["total_cost_usd"], 0.5)
        self.assertEqual(agg["cost_known_runs"], 1)


class EvidenceLayersTest(QualityFixture):
    def test_outcomes_autodiscovery_inside_artifacts(self) -> None:
        self.make_run("run-auto")
        self.write_outcomes({"run-auto": {"pr": 5, "review": "PASS"}}, inside=True)
        row = by_run(build_report(self.dir, None))["run-auto"]
        self.assertEqual(row["pr"], 5)
        self.assertIs(row["valid_pr"], True)

    def test_global_dry_run_prs_mapping_and_list_forms(self) -> None:
        self.make_run("run-map")
        self.make_run("run-list")
        (self.dir / "dry_run_prs.json").write_text(json.dumps({
            "run-map": {"pr": 7, "review": "PASS"},
        }), encoding="utf-8")
        rows = by_run(build_report(self.dir, None))
        self.assertEqual(rows["run-map"]["pr"], 7)
        self.assertIs(rows["run-map"]["valid_pr"], True)
        self.assertIsNone(rows["run-list"]["pr"])
        # Список записей с полем run читается так же.
        (self.dir / "dry_run_prs.json").write_text(json.dumps([
            {"run": "run-list", "pr_url": "https://example.test/o/r/pull/88",
             "review_passed": True},
        ]), encoding="utf-8")
        rows = by_run(build_report(self.dir, None))
        self.assertEqual(rows["run-list"]["pr"], 88)
        self.assertIs(rows["run-list"]["valid_pr"], True)

    def test_per_run_layers_priority(self) -> None:
        # Per-run dry_run перекрывает общий; outcomes перекрывает ab_report.
        self.make_run("run-dry", extra_files={
            "dry_run_prs.json": {"pr": 9, "review": "PASS"},
        })
        self.make_run("run-oc", extra_files={
            "ab_report.json": {"pr": 11, "review": "FAIL"},
        })
        (self.dir / "dry_run_prs.json").write_text(json.dumps({
            "run-dry": {"pr": 7, "review": "FAIL"},
        }), encoding="utf-8")
        path = self.write_outcomes({"run-oc": {"pr": 13, "review": "PASS"}})
        rows = by_run(build_report(self.dir, path))
        self.assertEqual(rows["run-dry"]["pr"], 9)
        self.assertIs(rows["run-dry"]["valid_pr"], True)
        self.assertEqual(rows["run-oc"]["pr"], 13)
        self.assertIs(rows["run-oc"]["valid_pr"], True)

    def test_per_run_ab_report_rows_form(self) -> None:
        self.make_run("run-rows", extra_files={
            "ab_report.json": {"rows": [
                {"run": "someone-else", "pr": 1},
                {"run": "run-rows", "pr": 21, "review": "APPROVED"},
            ]},
        })
        row = by_run(build_report(self.dir, None))["run-rows"]
        self.assertEqual(row["pr"], 21)
        self.assertIs(row["valid_pr"], True)

    def test_pr_from_url_shapes(self) -> None:
        self.make_run("run-url")
        path = self.write_outcomes({
            "run-url": {"pr_url": "https://example.test/owner/repo/pull/123"},
        })
        row = by_run(build_report(self.dir, path))["run-url"]
        self.assertEqual(row["pr"], 123)


class AggregatesCompatTest(QualityFixture):
    def test_rates_use_known_denominator_only(self) -> None:
        self.make_run("run-true", attempts=[
            {"kind": "route", "duration_s": 1, "verify": VERIFY_OK}])
        self.make_run("run-false", attempts=[
            {"kind": "route", "duration_s": 1,
             "verify": [{"name": "unit", "ok": False}]}])
        self.make_run("run-unknown", attempts=[
            {"kind": "route", "duration_s": 1}])
        path = self.write_outcomes({
            "run-true": {"pr": 1, "review": "PASS"},
            "run-false": {"pr": 2, "review": "FAIL"},
            "run-unknown": {"pr": 3},
        })
        report = build_report(self.dir, path)
        agg = report["by_mode"]["retrieved"]
        self.assertEqual(agg["valid_pr_rate"], 0.5)
        self.assertEqual(agg["verify_pass_rate"], 0.5)

    def test_old_fields_preserved(self) -> None:
        self.make_run("run-old", attempts=[
            {"kind": "preflight", "duration_s": 1},
            {"kind": "route", "duration_s": 60},
            {"kind": "route", "duration_s": 30},
        ], meta={"retries": 1})
        path = self.write_outcomes({
            "run-old": {"merged": True, "reverted": False, "iterations": 3},
        })
        report = build_report(self.dir, path)
        row = by_run(report)["run-old"]
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["wall_time_s"], 91.0)
        self.assertIs(row["merged"], True)
        self.assertIs(row["reverted"], False)
        self.assertEqual(row["pr_iterations"], 3)
        self.assertEqual(row["api_calls"], 2)
        agg = report["by_mode"]["retrieved"]
        self.assertEqual(agg["merged_rate"], 1.0)
        self.assertEqual(agg["revert_rate"], 0.0)
        self.assertEqual(agg["avg_wall_time_s"], 91.0)
        self.assertEqual(agg["retries_total"], 1)
        for key in ("run", "mode", "status", "attempts", "wall_time_s",
                    "cost_usd", "merged", "reverted"):
            self.assertIn(key, row)

    def test_markdown_quality_columns(self) -> None:
        self.make_run("pair1-baseline", memory={})
        self.make_run("pair1-retrieved")
        path = self.write_outcomes({
            "pair1-baseline": {"pr": 1, "review": "PASS"},
            "pair1-retrieved": {"pr": 2},
        })
        markdown = render_markdown(build_report(self.dir, path))
        self.assertIn("valid PR rate", markdown)
        self.assertIn("| valid PR | verify | patch |", markdown)
        self.assertIn("unknown", markdown)

    def test_deterministic_repeat_and_sorted_regression(self) -> None:
        patch = (
            "diff --git a/src/z.py b/src/z.py\n--- a/src/z.py\n+++ b/src/z.py\n+x\n"
            "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n+y\n"
        )
        self.make_run("run-det", patch=patch)
        path = self.write_outcomes({"run-det": {"scope_files": ["src/keep.py"]}})
        first = build_report(self.dir, path)
        second = build_report(self.dir, path)
        self.assertEqual(
            json.dumps(first, sort_keys=True),
            json.dumps(second, sort_keys=True),
        )
        self.assertEqual(
            by_run(first)["run-det"]["regression_files"],
            ["src/a.py", "src/z.py"],
        )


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


def arm(**overrides) -> dict:
    data = {
        "status": "success", "pr": 1, "attempts": 1, "wall_s": 100.0,
        "cost_usd": 0.01, "lessons": 0,
    }
    data.update(overrides)
    return data


class CompareQualityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def compare(self, pairs: list[dict], **kwargs) -> dict:
        path = self.root / "ab_batch_report.json"
        path.write_text(json.dumps({
            "version": 1, "status": "completed",
            "finished_at": "2026-01-01T00:00:00+00:00",
            "pairs": pairs,
        }), encoding="utf-8")
        return ab_compare.compare([str(path)], **kwargs)

    def test_quality_rates_unknown_excluded_and_winner_unchanged(self) -> None:
        pairs = [
            {"pair": "p1",
             "baseline": arm(valid_pr=True, verify_passed=True,
                             merge_sha="abc123", patch_size=10, retries=1,
                             cost_usd="unknown",
                             regression_files=["src/b.py"]),
             "retrieved": arm(valid_pr=False, verify_passed=None,
                              merged=False, patch_size=20, retries=None,
                              cost_usd=0.02, regression_files=[])},
            {"pair": "p2", "baseline": arm(cost_usd="unknown"),
             "retrieved": arm(cost_usd="unknown")},
        ]
        result = self.compare(pairs, min_pairs=2)
        baseline, retrieved = result["baseline"], result["retrieved"]
        self.assertEqual(baseline["valid_pr_rate"], 1.0)
        self.assertEqual(baseline["valid_pr_known"], 1)
        self.assertEqual(retrieved["valid_pr_rate"], 0.0)
        self.assertEqual(baseline["verify_pass_rate"], 1.0)
        self.assertIsNone(retrieved["verify_pass_rate"])
        self.assertEqual(baseline["merge_rate"], 1.0)
        self.assertEqual(retrieved["merge_rate"], 0.0)
        self.assertEqual(baseline["patch_size_avg"], 10.0)
        self.assertEqual(retrieved["patch_size_avg"], 20.0)
        self.assertEqual(baseline["retries_sum"], 1)
        self.assertIsNone(retrieved["retries_sum"])
        self.assertEqual(baseline["regression_files_total"], 1)
        self.assertEqual(retrieved["regression_files_total"], 0)
        # "unknown" cost не посчитан нулём: у baseline нет известных стоимостей.
        self.assertIsNone(baseline["cost_usd_sum"])
        self.assertEqual(baseline["cost_usd_count"], 0)
        self.assertEqual(result["delta"]["valid_pr_rate"], -1.0)
        self.assertIsNone(result["delta"]["verify_pass_rate"])
        # Вердикт прежний: success PR и wall равны, cost baseline неизвестен.
        self.assertEqual(result["winner"], "tie")
        markdown = ab_compare.format_md(result)
        self.assertIn("valid PR rate", markdown)
        self.assertIn("verify pass rate", markdown)

    def test_old_report_without_quality_fields(self) -> None:
        result = self.compare([
            {"pair": "p1", "baseline": arm(), "retrieved": arm()},
        ])
        self.assertIsNone(result["baseline"]["valid_pr_rate"])
        self.assertIsNone(result["baseline"]["verify_pass_rate"])
        self.assertIsNone(result["baseline"]["merge_rate"])
        self.assertIsNone(result["delta"]["valid_pr_rate"])
        markdown = ab_compare.format_md(result)
        self.assertIn("valid PR rate", markdown)
        self.assertIn("n/a", markdown)


if __name__ == "__main__":
    unittest.main()
