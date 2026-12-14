from __future__ import annotations

import io
import json
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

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
) -> dict:
    return {
        "status": status,
        "pr": pr,
        "attempts": attempts,
        "wall_s": wall_s,
        "cost_usd": cost_usd,
        "lessons": lessons,
    }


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


# ---------------------------------------------------------------- quality
def make_quality_module() -> types.ModuleType:
    """Мини-двойник scripts.quality с тем же контрактом aggregate_pairs."""
    module = types.ModuleType("scripts.quality")

    def quality_score(run):
        score = run.get("judge_score")
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            return {"score": None}
        return {"score": float(score)}

    def aggregate_pairs(pairs):
        valid = [p for p in pairs if p.get("a") is not None and p.get("b") is not None]
        better = sum(1 for p in valid if p["b"] > p["a"])
        worse = sum(1 for p in valid if p["b"] < p["a"])
        equal = len(valid) - better - worse
        if len(valid) < 3:
            verdict = "inconclusive"
        elif worse == 0 and better >= 2:
            verdict = "all_features_better"
        elif better == 0 and worse >= 2:
            verdict = "bare_better"
        elif valid and equal == len(valid):
            verdict = "tie"
        else:
            verdict = "inconclusive"
        return {
            "pairs": len(valid),
            "excluded": len(pairs) - len(valid),
            "better": better,
            "worse": worse,
            "equal": equal,
            "verdict": verdict,
            "significant": verdict in {"all_features_better", "bare_better"},
        }

    module.quality_score = quality_score
    module.aggregate_pairs = aggregate_pairs
    return module


@contextmanager
def quality_module():
    with mock.patch.dict(sys.modules, {"scripts.quality": make_quality_module()}):
        yield


@contextmanager
def missing_quality_module():
    # None в sys.modules -> importlib бросает ImportError (модуль недоступен).
    with mock.patch.dict(sys.modules, {"scripts.quality": None}):
        yield


def scored(arm_result: dict, score) -> dict:
    data = dict(arm_result)
    data["judge_score"] = score
    return data


class QualityCompareTest(unittest.TestCase):
    """--quality: отдельный блок, graceful missing, legacy не мутируется."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write(self, data: dict) -> Path:
        return write_report(self.root / "ab_batch_report.json", data)

    def quality_pairs(self, count: int = 3, *, retrieved_missing: int = 0) -> list[dict]:
        pairs = []
        for i in range(count):
            # Пара сравнима (обе руки success), но у retrieved нет оценки.
            retrieved = (
                scored(arm(pr=2), None) if i < retrieved_missing
                else scored(arm(pr=2), 0.6)
            )
            pairs.append(pair(f"p{i}", scored(arm(pr=1), 0.2), retrieved))
        return pairs

    def test_quality_block_only_with_flag(self) -> None:
        path = self.write(report(self.quality_pairs()))
        with quality_module():
            plain = ab_compare.compare([str(path)])
            with_quality = ab_compare.compare([str(path)], quality=True)
        self.assertNotIn("quality", plain)
        self.assertIn("quality", with_quality)

    def test_missing_module_is_graceful(self) -> None:
        path = self.write(report(self.quality_pairs()))
        with missing_quality_module():
            result = ab_compare.compare([str(path)], quality=True, min_pairs=3)
        quality = result["quality"]
        self.assertIs(quality["quality_module_missing"], True)
        self.assertIsNone(quality["aggregate"])
        self.assertEqual(quality["pairs"], [])
        self.assertIs(quality["has_data"], False)
        # Legacy-вердикт считается как обычно.
        self.assertEqual(result["winner"], "tie")

    def test_quality_pairs_and_aggregate_with_module(self) -> None:
        path = self.write(report(self.quality_pairs(count=4)))
        with quality_module():
            result = ab_compare.compare([str(path)], quality=True)
        quality = result["quality"]
        self.assertIs(quality["quality_module_missing"], False)
        self.assertIs(quality["has_data"], True)
        self.assertEqual(len(quality["pairs"]), 4)
        self.assertEqual(quality["pairs"][0], {"pair": "p0", "a": 0.2, "b": 0.6})
        agg = quality["aggregate"]
        self.assertEqual((agg["pairs"], agg["excluded"]), (4, 0))
        self.assertEqual(agg["better"], 4)
        self.assertEqual(agg["verdict"], "all_features_better")
        self.assertIs(agg["significant"], True)

    def test_one_sided_pairs_excluded_but_visible(self) -> None:
        path = self.write(report(self.quality_pairs(count=3, retrieved_missing=3)))
        with quality_module():
            result = ab_compare.compare([str(path)], quality=True)
        quality = result["quality"]
        self.assertEqual(len(quality["pairs"]), 3)
        self.assertTrue(all(p["b"] is None for p in quality["pairs"]))
        self.assertEqual(quality["aggregate"]["excluded"], 3)
        self.assertEqual(quality["aggregate"]["pairs"], 0)
        self.assertIs(quality["has_data"], False)

    def test_has_quality_data_needs_min_pairs(self) -> None:
        two = [{"a": 0.1, "b": 0.2}, {"a": 0.1, "b": 0.2}]
        three = two + [{"a": 0.1, "b": 0.2}]
        self.assertIs(ab_compare.has_quality_data(two), False)
        self.assertIs(ab_compare.has_quality_data(three), True)
        self.assertEqual(ab_compare.QUALITY_MIN_PAIRS, 3)
        # односторонняя пара не считается
        self.assertIs(
            ab_compare.has_quality_data(three + [{"a": 0.1, "b": None}]), True
        )
        self.assertIs(ab_compare.has_quality_data([{"a": 0.1, "b": None}] * 3), False)

    def test_quality_arm_rejects_bool_and_respects_missing_module(self) -> None:
        with quality_module():
            self.assertEqual(ab_compare.quality_arm({"judge_score": 0}), 0.0)
            self.assertIsNone(ab_compare.quality_arm({"judge_score": True}))
            self.assertIsNone(ab_compare.quality_arm({"judge_score": "0.5"}))
            self.assertIsNone(ab_compare.quality_arm(None))
        with missing_quality_module():
            self.assertIsNone(ab_compare.quality_arm({"judge_score": 0.9}))

    def test_quality_does_not_mutate_legacy_metrics(self) -> None:
        path = self.write(report(self.quality_pairs(count=4)))
        with quality_module():
            legacy = ab_compare.compare([str(path)])
            with_quality = ab_compare.compare([str(path)], quality=True)
        quality = with_quality.pop("quality")
        self.assertIs(quality["has_data"], True)
        self.assertEqual(with_quality, legacy)

    def test_md_quality_section_only_with_flag(self) -> None:
        path = self.write(report(self.quality_pairs()))
        with quality_module():
            legacy_md = ab_compare.format_md(ab_compare.compare([str(path)]))
            quality_md = ab_compare.format_md(
                ab_compare.compare([str(path)], quality=True)
            )
        with missing_quality_module():
            missing_md = ab_compare.format_md(
                ab_compare.compare([str(path)], quality=True)
            )
        self.assertNotIn("## Качество", legacy_md)
        self.assertIn("## Качество", quality_md)
        self.assertIn("недоступен", missing_md)

    def test_cli_quality_flag(self) -> None:
        path = self.write(report(self.quality_pairs()))
        with quality_module():
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = ab_compare.main([str(path), "--quality", "--format", "json"])
            self.assertEqual(code, 0)
            parsed = json.loads(buf.getvalue())
            self.assertIn("quality", parsed)
            self.assertEqual(parsed["quality"]["aggregate"]["verdict"],
                             "all_features_better")
            plain_buf = io.StringIO()
            with redirect_stdout(plain_buf):
                ab_compare.main([str(path), "--format", "json"])
            self.assertNotIn("quality", json.loads(plain_buf.getvalue()))

    def test_legacy_golden_unchanged(self) -> None:
        data = report([
            pair("p1", arm(pr=1, attempts=1, wall_s=10.0, cost_usd=0.5),
                 arm(pr=2, attempts=2, wall_s=20.0, cost_usd=1.0)),
            pair("p2", arm(pr=None, attempts=3, wall_s=30.0, cost_usd=0.0),
                 arm(pr=4, attempts=4, wall_s=40.0, cost_usd=2.0)),
            pair("p3", arm(pr=5, attempts=5, wall_s=50.0, cost_usd=0.25),
                 arm(pr=None, attempts=6, wall_s=60.0, cost_usd=0.75)),
        ])
        path = self.write(data)
        result = ab_compare.compare([str(path)], min_pairs=3)
        golden = {
            "winner": "baseline",
            "winner_reason": "success PR равны, медиана wall_s: 30.0 vs 40.0",
            "pairs_total": 3,
            "pairs_done": 3,
            "comparable_pairs": 3,
            "delta": {
                "success_pr": 0,
                "success_pr_rate": 0.0,
                "attempts_avg": 1.0,
                "wall_s_avg": 10.0,
                "wall_s_median": 10.0,
                "cost_usd_sum": 3.0,
                "lessons_sum": 0,
            },
        }
        self.assertEqual({key: result[key] for key in golden}, golden)


if __name__ == "__main__":
    unittest.main()
