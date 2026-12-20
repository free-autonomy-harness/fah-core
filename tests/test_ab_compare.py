from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ab_compare  # noqa: E402


def arm(
    *,
    status: str = "success",
    pr: int | None = 1,
    attempts: int | None = 2,
    wall_s: float | None = 100.0,
    cost_usd: float | None = 0.01,
    lessons: int | None = 0,
    **overrides: object,
) -> dict:
    data = {
        "status": status,
        "pr": pr,
        "attempts": attempts,
        "wall_s": wall_s,
        "cost_usd": cost_usd,
        "lessons": lessons,
    }
    data.update(overrides)
    return data


def pair(name: str, baseline, retrieved, status: str = "done") -> dict:
    return {"pair": name, "baseline": baseline, "retrieved": retrieved, "status": status}


def report(pairs: list[dict], finished_at: str = "2026-01-01T00:00:00+00:00", **extra) -> dict:
    data = {
        "version": 1,
        "status": extra.pop("status", "completed"),
        "started_at": extra.pop("started_at", finished_at),
        "finished_at": finished_at,
        "pairs": pairs,
    }
    data.update(extra)
    return data


def write_report(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def good_pairs(count: int, *, retrieved_pr: int | None = None, retrieved_wall: float = 100.0) -> list[dict]:
    """count сравнимых пар; retrieved_pr — сколько пар с PR у retrieved (None = все)."""
    if retrieved_pr is None:
        retrieved_pr = count
    pairs = []
    for i in range(count):
        pairs.append(
            pair(
                f"pair{i}",
                arm(pr=1000 + i, wall_s=100.0),
                arm(pr=(2000 + i) if i < retrieved_pr else None, wall_s=retrieved_wall),
            )
        )
    return pairs


class CompareTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def compare_one(self, data: dict, **kwargs) -> dict:
        path = write_report(self.root / "ab_batch_report.json", data)
        return ab_compare.compare([str(path)], **kwargs)

    # ---- вердикты -------------------------------------------------------
    def test_baseline_better(self) -> None:
        # retrieved потерял 10 PR — baseline побеждает несмотря на меньший wall_s.
        data = report(good_pairs(50, retrieved_pr=40, retrieved_wall=80.0))
        result = self.compare_one(data)
        self.assertEqual(result["winner"], "baseline")
        self.assertEqual(result["comparable_pairs"], 50)
        self.assertEqual(result["baseline"]["success_pr"], 50)
        self.assertEqual(result["retrieved"]["success_pr"], 40)
        self.assertEqual(result["delta"]["success_pr"], -10)

    def test_retrieved_better(self) -> None:
        pairs = good_pairs(50)
        # У retrieved не хватает PR у 5 пар -> baseline хуже.
        for i in range(5):
            pairs[i]["baseline"]["pr"] = None
        result = self.compare_one(report(pairs))
        self.assertEqual(result["winner"], "retrieved")
        self.assertEqual(result["retrieved"]["success_pr"], 50)
        self.assertEqual(result["baseline"]["success_pr"], 45)
        self.assertEqual(result["delta"]["success_pr"], 5)

    def test_tie(self) -> None:
        result = self.compare_one(report(good_pairs(50)))
        self.assertEqual(result["winner"], "tie")
        self.assertEqual(result["delta"]["success_pr"], 0)
        self.assertEqual(result["delta"]["wall_s_median"], 0)

    def test_insufficient_data(self) -> None:
        result = self.compare_one(report(good_pairs(49)))
        self.assertEqual(result["winner"], "insufficient_data")
        self.assertIn("49", result["winner_reason"])
        # порог можно понизить
        result = self.compare_one(report(good_pairs(49)), min_pairs=49)
        self.assertEqual(result["winner"], "tie")

    # ---- дубликаты отчётов ---------------------------------------------
    def test_duplicate_reports_last_wins_and_not_summed(self) -> None:
        old = report(
            [
                pair("p1", arm(pr=None, attempts=9, wall_s=900.0, status="failed"),
                     arm(pr=None, status="failed"), status="failed"),
                pair("p2", arm(pr=1), arm(pr=2)),
            ],
            finished_at="2026-01-01T00:00:00+00:00",
        )
        new = report(
            [
                pair("p1", arm(pr=11, attempts=2), arm(pr=12, attempts=3)),
                pair("p2", arm(pr=1), arm(pr=2)),
            ],
            finished_at="2026-01-02T00:00:00+00:00",
        )
        write_report(self.root / "nested" / "run1" / "ab_batch_report.json", old)
        write_report(self.root / "nested" / "run2" / "ab_batch_report.json", new)

        result = ab_compare.compare([str(self.root)])
        self.assertEqual(result["pairs_total"], 2)
        self.assertEqual(result["comparable_pairs"], 2)
        self.assertEqual(result["baseline"]["pairs_done"], 2)
        self.assertEqual(result["retrieved"]["pairs_done"], 2)
        # старая запись p1 (attempts=9) не суммируется: берём только новую.
        self.assertEqual(result["baseline"]["attempts_sum"], 4)  # 2 + 2
        self.assertEqual(result["retrieved"]["attempts_sum"], 5)  # 3 + 2
        dup = {(d["pair"], d["mode"]) for d in result["duplicates"]}
        self.assertIn(("p1", "baseline"), dup)
        self.assertIn(("p1", "retrieved"), dup)
        self.assertIn(("p2", "baseline"), dup)  # p2 есть в обоих отчётах

    def test_later_report_wins_by_finished_at_not_path(self) -> None:
        # Лексикографически первым идёт "a", но он новее.
        write_report(
            self.root / "a" / "ab_batch_report.json",
            report([pair("p1", arm(pr=1), arm(pr=2))], finished_at="2026-02-01T00:00:00+00:00"),
        )
        write_report(
            self.root / "b" / "ab_batch_report.json",
            report([pair("p1", arm(pr=None, status="failed"), arm(pr=None), status="failed")],
                   finished_at="2026-01-01T00:00:00+00:00"),
        )
        result = ab_compare.compare([str(self.root)])
        self.assertEqual(result["baseline"]["pairs_done"], 1)
        self.assertEqual(result["retrieved"]["pairs_done"], 1)

    # ---- исключения провайдера/слота -----------------------------------
    def test_provider_error_and_slot_busy_excluded(self) -> None:
        pairs = good_pairs(50)
        pairs.append(
            pair(
                "pair_provider",
                arm(pr=1),
                arm(status="provider_error", pr=None, attempts=None, wall_s=None),
                status="provider_error",
            )
        )
        pairs.append(pair("pair_slot", None, None, status="slot_busy"))
        result = self.compare_one(report(pairs))

        self.assertEqual(result["pairs_total"], 52)
        self.assertEqual(result["comparable_pairs"], 50)
        self.assertEqual(result["winner"], "tie")
        self.assertEqual(result["retrieved"]["pairs_provider_error"], 1)
        self.assertEqual(result["retrieved"]["pairs_done"], 50)
        self.assertEqual(result["baseline"]["pairs_provider_error"], 0)
        # slot_busy виден у обеих рук и не входит в done.
        self.assertEqual(result["baseline"]["pairs_slot_busy"], 1)
        self.assertEqual(result["retrieved"]["pairs_slot_busy"], 1)
        self.assertEqual(result["baseline"]["pairs_done"], 51)  # baseline отработал и в provider-паре
        # 50 сравнимых — вердикт возможен; с порогом 51 — уже нет.
        self.assertEqual(self.compare_one(report(pairs), min_pairs=51)["winner"], "insufficient_data")

    def test_report_level_slot_busy_excluded(self) -> None:
        data = report(
            [pair("p1", None, None, status="pending"), pair("p2", None, None, status="pending")],
            status="slot_busy",
        )
        result = self.compare_one(data)
        self.assertEqual(result["baseline"]["pairs_slot_busy"], 2)
        self.assertEqual(result["retrieved"]["pairs_slot_busy"], 2)
        self.assertEqual(result["comparable_pairs"], 0)
        self.assertEqual(result["winner"], "insufficient_data")

    def test_incomplete_pair_not_counted(self) -> None:
        pairs = good_pairs(50)
        pairs.append(pair("pair_half", arm(pr=1), None, status="done"))
        result = self.compare_one(report(pairs))
        self.assertEqual(result["pairs_total"], 51)
        self.assertEqual(result["comparable_pairs"], 50)
        self.assertEqual(result["retrieved"]["pairs_pending"], 1)
        self.assertEqual(result["winner"], "tie")

    # ---- вывод и redaction ---------------------------------------------
    def test_json_output_is_parseable(self) -> None:
        data = report(good_pairs(50))
        path = write_report(self.root / "ab_batch_report.json", data)
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = ab_compare.main([str(path), "--format", "json"])
        self.assertEqual(code, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["winner"], "tie")
        self.assertEqual(parsed["min_pairs"], 50)

    def test_md_output_compact_table(self) -> None:
        data = report(good_pairs(50))
        path = write_report(self.root / "ab_batch_report.json", data)
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = ab_compare.main([str(path), "--format", "md"])
        self.assertEqual(code, 0)
        text = buf.getvalue()
        self.assertIn("# A/B памяти", text)
        self.assertIn("| success PR |", text)
        self.assertIn("provider_error", text)
        self.assertIn("tie", text)

    def test_redaction_of_query_tokens(self) -> None:
        url = "https://api.example.test/run?api_key=SUPERSECRET123&token=TOPSECRET456"
        data = report(good_pairs(50), status="failed", error=f"request failed: {url}")
        path = write_report(self.root / "ab_batch_report.json", data)
        buf = io.StringIO()
        with redirect_stdout(buf):
            ab_compare.main([str(path), "--format", "json"])
        out = buf.getvalue()
        self.assertNotIn("SUPERSECRET123", out)
        self.assertNotIn("TOPSECRET456", out)
        self.assertIn("api_key=***", out)
        self.assertIn("token=***", out)

        md_buf = io.StringIO()
        with redirect_stdout(md_buf):
            ab_compare.main([str(path), "--format", "md"])
        self.assertNotIn("SUPERSECRET123", md_buf.getvalue())

    def test_redact_text_standalone(self) -> None:
        text = "GET /x?api_key=abc123&access_token=zzz&plain=1"
        redacted = ab_compare.redact_text(text)
        self.assertNotIn("abc123", redacted)
        self.assertNotIn("zzz", redacted)
        self.assertIn("plain=1", redacted)

    def test_missing_input_returns_2(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(io.StringIO()):
            code = ab_compare.main([str(self.root / "nope")])
        self.assertEqual(code, 2)

    # ---- quality-метрики core-копии (#208) ------------------------------
    # Эти сценарии раньше жили в tests/test_ab_quality.py::CompareQualityTest,
    # но проверяют scripts/ab_compare.py, поэтому их место здесь, рядом с
    # остальными тестами core-копии (без зависимости от leaf-репозитория).
    def test_quality_rates_only_known_outcomes(self) -> None:
        pairs = [
            pair("p1", arm(valid_pr=True, verify_passed=True),
                 arm(valid_pr=False, verify_passed=None)),
            pair("p2", arm(valid_pr=None, verify_passed=None),
                 arm(valid_pr=True, verify_passed=True)),
            pair("p3", arm(valid_pr=True, verify_passed=False),
                 arm(valid_pr=None, verify_passed=False)),
        ]
        result = self.compare_one(report(pairs), min_pairs=3)
        baseline, retrieved = result["baseline"], result["retrieved"]
        # valid_pr: None не попадает в знаменатель.
        self.assertEqual(baseline["valid_pr_known"], 2)
        self.assertEqual(baseline["valid_pr_count"], 2)
        self.assertEqual(baseline["valid_pr_rate"], 1.0)
        self.assertEqual(retrieved["valid_pr_known"], 2)
        self.assertEqual(retrieved["valid_pr_count"], 1)
        self.assertEqual(retrieved["valid_pr_rate"], 0.5)
        # verify_passed: None не считается провалом.
        self.assertEqual(baseline["verify_passed_known"], 2)
        self.assertEqual(baseline["verify_pass_rate"], 0.5)
        self.assertEqual(retrieved["verify_passed_known"], 2)
        self.assertEqual(retrieved["verify_pass_rate"], 0.5)
        self.assertEqual(result["delta"]["valid_pr_rate"], -0.5)
        self.assertEqual(result["delta"]["verify_pass_rate"], 0.0)
        # Качество не меняет прежний вердикт.
        self.assertEqual(result["winner"], "tie")

    def test_quality_merge_rate_counts_sha_and_flag(self) -> None:
        pairs = [
            pair("p1", arm(merged=True), arm(merged=False)),
            pair("p2", arm(merge_sha="abc123"), arm(merge_commit_sha="def456")),
            pair("p3", arm(merged=None, merge_sha="   "), arm()),
        ]
        result = self.compare_one(report(pairs), min_pairs=3)
        baseline, retrieved = result["baseline"], result["retrieved"]
        self.assertEqual(baseline["merge_known"], 2)
        self.assertEqual(baseline["merge_count"], 2)
        self.assertEqual(baseline["merge_rate"], 1.0)
        self.assertEqual(retrieved["merge_known"], 2)
        self.assertEqual(retrieved["merge_count"], 1)
        self.assertEqual(retrieved["merge_rate"], 0.5)
        self.assertEqual(result["delta"]["merge_rate"], -0.5)

    def test_quality_sizes_retries_regressions(self) -> None:
        pairs = [
            pair("p1",
                 arm(patch_size=10, retries=1, regression_files=["a.py", "b.py"]),
                 arm(patch_size=30, retries=None, regression_files=[])),
            pair("p2",
                 arm(patch_size=20, retries=2, regression_files=[]),
                 arm(patch_size="unknown", retries=0, regression_files=["c.py"])),
        ]
        result = self.compare_one(report(pairs), min_pairs=2)
        baseline, retrieved = result["baseline"], result["retrieved"]
        self.assertEqual(baseline["patch_size_avg"], 15.0)
        self.assertEqual(baseline["patch_size_count"], 2)
        self.assertEqual(retrieved["patch_size_avg"], 30.0)
        self.assertEqual(retrieved["patch_size_count"], 1)
        self.assertEqual(baseline["retries_sum"], 3)
        self.assertEqual(baseline["retries_known"], 2)
        self.assertEqual(retrieved["retries_sum"], 0)  # 0 — известное значение
        self.assertEqual(retrieved["retries_known"], 1)
        self.assertEqual(baseline["regression_files_total"], 2)
        self.assertEqual(baseline["regression_files_known"], 2)
        self.assertEqual(retrieved["regression_files_total"], 1)
        self.assertEqual(retrieved["regression_files_known"], 2)
        self.assertEqual(result["delta"]["patch_size_avg"], 15.0)
        self.assertEqual(result["delta"]["retries_sum"], -3)
        self.assertEqual(result["delta"]["regression_files_total"], -1)

    def test_quality_cost_unknown_not_zero(self) -> None:
        pairs = [
            pair("p1", arm(cost_usd="unknown"), arm(cost_usd=0.02)),
            pair("p2", arm(cost_usd="unknown"), arm(cost_usd="unknown")),
        ]
        result = self.compare_one(report(pairs), min_pairs=2)
        baseline, retrieved = result["baseline"], result["retrieved"]
        self.assertIsNone(baseline["cost_usd_sum"])
        self.assertEqual(baseline["cost_usd_count"], 0)
        self.assertEqual(retrieved["cost_usd_sum"], 0.02)
        self.assertEqual(retrieved["cost_usd_count"], 1)
        self.assertIsNone(result["delta"]["cost_usd_sum"])

    def test_quality_markdown_columns(self) -> None:
        pairs = [
            pair("p1",
                 arm(valid_pr=True, verify_passed=True, merge_sha="abc",
                     patch_size=10, retries=1, regression_files=["a.py"]),
                 arm(valid_pr=False, verify_passed=None, merged=False,
                     patch_size=20, retries=None, regression_files=[])),
        ]
        result = self.compare_one(report(pairs), min_pairs=1)
        markdown = ab_compare.format_md(result)
        for label in ("valid PR rate", "verify pass rate", "merge rate",
                      "patch size avg", "retries sum", "regression files total"):
            self.assertIn(label, markdown)

    def test_old_report_without_quality_fields(self) -> None:
        result = self.compare_one(report([pair("p1", arm(), arm())]))
        quality_fields = ("valid_pr_rate", "verify_pass_rate", "merge_rate",
                          "patch_size_avg", "retries_sum", "regression_files_total")
        for field in quality_fields:
            self.assertIsNone(result["baseline"][field], field)
            self.assertIsNone(result["delta"][field], field)
        markdown = ab_compare.format_md(result)
        self.assertIn("valid PR rate", markdown)
        self.assertIn("n/a", markdown)


if __name__ == "__main__":
    unittest.main()
