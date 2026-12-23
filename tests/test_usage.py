from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import usage  # noqa: E402


def write_usage(directory: Path, name: str, payload) -> Path:
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class SafeFloatTests(unittest.TestCase):
    def test_missing_and_garbage_are_unknown(self):
        for value in (None, "", "   ", "abc", "nan", "inf", [], {}, True, False):
            with self.subTest(value=value):
                self.assertIsNone(usage._safe_float(value))

    def test_non_finite_numbers_are_unknown(self):
        self.assertIsNone(usage._safe_float(float("nan")))
        self.assertIsNone(usage._safe_float(float("inf")))
        self.assertIsNone(usage._safe_float("-inf"))

    def test_huge_int_is_unknown(self):
        # int из 309+ цифр не влезает в float: OverflowError → None.
        for digits in (309, 400):
            with self.subTest(digits=digits):
                self.assertIsNone(usage._safe_float(int("9" * digits)))

    def test_valid_numbers(self):
        cases = [
            (0, 0.0),
            (0.0, 0.0),
            (-1.5, -1.5),
            (2, 2.0),
            ("1.25", 1.25),
            (" 0 ", 0.0),
            ("-0.5", -0.5),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(usage._safe_float(raw), expected)


class LoadUsageTests(unittest.TestCase):
    def test_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(usage.load_usage(Path(tmp) / "usage.json"), {})

    def test_empty_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_usage(Path(tmp), "usage.json", "")
            self.assertEqual(usage.load_usage(path), {})

    def test_garbage_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_usage(Path(tmp), "usage.json", "not json {")
            self.assertEqual(usage.load_usage(path), {})

    def test_non_dict_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, payload in (("usage-list.json", "[1, 2]"), ("usage-null.json", "null")):
                with self.subTest(name=name):
                    self.assertEqual(usage.load_usage(write_usage(Path(tmp), name, payload)), {})

    def test_valid_dict(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_usage(Path(tmp), "usage.json", {"route": "glm", "api_calls": 1})
            self.assertEqual(usage.load_usage(path), {"route": "glm", "api_calls": 1})

    def test_json_int_digit_limit_is_ignored(self):
        # int длиннее 4300 цифр: json.loads кидает ValueError, файл пропускается.
        with tempfile.TemporaryDirectory() as tmp:
            path = write_usage(Path(tmp), "usage.json", '{"n": ' + "1" * 5000 + "}")
            self.assertEqual(usage.load_usage(path), {})

    def test_deep_nesting_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_usage(Path(tmp), "usage.json", "[" * 200000 + "]" * 200000)
            self.assertEqual(usage.load_usage(path), {})

    def test_broken_utf8_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.json"
            path.write_bytes(b'{"route": "\xff"}')
            self.assertEqual(usage.load_usage(path), {})


class AggregateTests(unittest.TestCase):
    def aggregate(self, tmp: str):
        return usage.aggregate(Path(tmp))

    def test_empty_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = self.aggregate(tmp)
        self.assertEqual(report["rows"], [])
        self.assertEqual(
            report["totals"],
            {
                "api_calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "estimated_cost_usd": 0.0,
                "cost_unknown_count": 0,
            },
        )

    def test_empty_and_unparsable_files_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage-empty.json", "")
            write_usage(Path(tmp), "usage-bad.json", "not json {")
            write_usage(Path(tmp), "usage-ok.json", {"estimated_cost_usd": 1.0})
            report = self.aggregate(tmp)
        self.assertEqual(len(report["rows"]), 1)
        self.assertEqual(report["totals"]["estimated_cost_usd"], 1.0)
        self.assertEqual(report["totals"]["cost_unknown_count"], 0)

    def test_garbage_cost_is_unknown_not_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage.json", {"estimated_cost_usd": "abc"})
            report = self.aggregate(tmp)
        row = report["rows"][0]
        self.assertIsNone(row["estimated_cost_usd"])
        self.assertTrue(row["cost_missing"])
        self.assertEqual(report["totals"]["estimated_cost_usd"], 0.0)
        self.assertEqual(report["totals"]["cost_unknown_count"], 1)

    def test_huge_int_api_calls_does_not_crash(self):
        # int из 309+ цифр в usage-файле: aggregate не падает, поле → 0.
        for digits in (309, 400):
            with self.subTest(digits=digits):
                with tempfile.TemporaryDirectory() as tmp:
                    write_usage(
                        Path(tmp), "usage.json",
                        {"route": "glm", "api_calls": int("9" * digits)},
                    )
                    report = self.aggregate(tmp)
                self.assertEqual(report["rows"][0]["api_calls"], 0)
                self.assertEqual(report["totals"]["api_calls"], 0)

    def test_negative_api_calls_is_zero_not_negative(self):
        # Счётчик вызовов не бывает отрицательным: -5 невалиден, как мусор,
        # и не попадает ни в row, ни в totals.
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage-a.json", {"api_calls": -5})
            write_usage(Path(tmp), "usage-b.json", {"api_calls": 2})
            report = self.aggregate(tmp)
        rows = {Path(row["file"]).name: row for row in report["rows"]}
        self.assertEqual(rows["usage-a.json"]["api_calls"], 0)
        self.assertEqual(rows["usage-b.json"]["api_calls"], 2)
        self.assertEqual(report["totals"]["api_calls"], 2)

    def test_negative_token_falls_back_to_next_field(self):
        # Отрицательный токен-счётчик не побеждает валидный fallback.
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(
                Path(tmp), "usage-a.json",
                {"input_tokens": -5, "prompt_tokens": 7, "output_tokens": -3},
            )
            report = self.aggregate(tmp)
        row = report["rows"][0]
        self.assertEqual(row["input_tokens"], 7)
        self.assertEqual(row["output_tokens"], 0)
        self.assertEqual(report["totals"]["input_tokens"], 7)
        self.assertEqual(report["totals"]["output_tokens"], 0)

    def test_missing_cost_is_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage.json", {"api_calls": 2, "input_tokens": 5})
            report = self.aggregate(tmp)
        self.assertIsNone(report["rows"][0]["estimated_cost_usd"])
        self.assertTrue(report["rows"][0]["cost_missing"])
        self.assertEqual(report["totals"]["cost_unknown_count"], 1)

    def test_null_cost_is_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage.json", {"estimated_cost_usd": None})
            report = self.aggregate(tmp)
        self.assertIsNone(report["rows"][0]["estimated_cost_usd"])
        self.assertEqual(report["totals"]["cost_unknown_count"], 1)

    def test_explicit_zero_is_known_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage.json", {"estimated_cost_usd": 0})
            report = self.aggregate(tmp)
        row = report["rows"][0]
        self.assertEqual(row["estimated_cost_usd"], 0.0)
        self.assertFalse(row["cost_missing"])
        self.assertEqual(report["totals"]["estimated_cost_usd"], 0.0)
        self.assertEqual(report["totals"]["cost_unknown_count"], 0)

    def test_negative_cost_is_unknown(self):
        # Отрицательная цена не стоимость: unknown, в итог не входит.
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage.json", {"estimated_cost_usd": -0.5})
            report = self.aggregate(tmp)
        row = report["rows"][0]
        self.assertIsNone(row["estimated_cost_usd"])
        self.assertTrue(row["cost_missing"])
        self.assertEqual(report["totals"]["estimated_cost_usd"], 0.0)
        self.assertEqual(report["totals"]["cost_unknown_count"], 1)

    def test_negative_first_field_falls_back_to_second(self):
        # Отрицательная цена — не known (как мусор): не подменяет второе поле.
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(
                Path(tmp), "usage.json",
                {"estimated_cost": -1, "estimated_cost_usd": 0.75},
            )
            report = self.aggregate(tmp)
        self.assertEqual(report["rows"][0]["estimated_cost_usd"], 0.75)

    def test_string_number_cost(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage.json", {"estimated_cost_usd": "1.25"})
            report = self.aggregate(tmp)
        self.assertEqual(report["rows"][0]["estimated_cost_usd"], 1.25)
        self.assertEqual(report["totals"]["estimated_cost_usd"], 1.25)

    def test_multiple_artifacts_known_and_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write_usage(directory, "usage-a.json", {"estimated_cost_usd": 0.5})
            write_usage(directory, "usage-b.json", {"estimated_cost_usd": "garbage"})
            write_usage(directory, "usage-c.json", {"estimated_cost_usd": 0})
            write_usage(directory, "usage-d.json", {"estimated_cost_usd": -0.25})
            write_usage(directory, "nested/usage-e.json", {"api_calls": 1})
            report = self.aggregate(tmp)
        self.assertEqual(len(report["rows"]), 5)
        self.assertEqual(report["totals"]["estimated_cost_usd"], 0.5)
        # usage-b garbage, usage-d negative, usage-e без цены.
        self.assertEqual(report["totals"]["cost_unknown_count"], 3)

    def test_single_huge_cost_is_kept(self):
        # 1e308 конечен: одиночная цена остаётся как есть, не unknown.
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage.json", {"estimated_cost_usd": 1e308})
            report = self.aggregate(tmp)
        self.assertEqual(report["rows"][0]["estimated_cost_usd"], 1e308)
        self.assertEqual(report["totals"]["estimated_cost_usd"], 1e308)
        self.assertEqual(report["totals"]["cost_unknown_count"], 0)

    def test_cost_sum_overflow_is_unknown_not_inf(self):
        # Две конечные цены 1e308 в сумме дают inf: итог не представим → None
        # (inf в отчёт не попадает). Переполнение выбрасывает всю сумму,
        # поэтому оба вклада — unknown, а не только второй файл.
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage-a.json", {"estimated_cost_usd": 1e308})
            write_usage(Path(tmp), "usage-b.json", {"estimated_cost_usd": 1e308})
            report = self.aggregate(tmp)
        totals = report["totals"]
        self.assertIsNone(totals["estimated_cost_usd"])
        self.assertEqual([row["estimated_cost_usd"] for row in report["rows"]], [1e308, 1e308])
        self.assertEqual(totals["cost_unknown_count"], 2)

    def test_negative_cost_is_not_summed(self):
        # Отрицательные цены не входят в сумму: итог не уходит в минус.
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage-a.json", {"estimated_cost_usd": -1e308})
            write_usage(Path(tmp), "usage-b.json", {"estimated_cost_usd": -1e308})
            report = self.aggregate(tmp)
        self.assertEqual(report["totals"]["estimated_cost_usd"], 0.0)
        self.assertEqual(report["totals"]["cost_unknown_count"], 2)

    def test_cost_after_overflow_stays_unknown(self):
        # После переполнения итог не «восстанавливается» частичной суммой:
        # a и b выброшены переполнением, c тоже не вошёл в итог.
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage-a.json", {"estimated_cost_usd": 1e308})
            write_usage(Path(tmp), "usage-b.json", {"estimated_cost_usd": 1e308})
            write_usage(Path(tmp), "usage-c.json", {"estimated_cost_usd": 0.5})
            report = self.aggregate(tmp)
        self.assertIsNone(report["totals"]["estimated_cost_usd"])
        self.assertEqual(report["totals"]["cost_unknown_count"], 3)

    def test_non_finite_cost_input_is_unknown(self):
        # NaN/Infinity из json.loads: цена файла unknown, в сумму не идёт.
        for token in ("Infinity", "-Infinity", "NaN"):
            with self.subTest(token=token):
                with tempfile.TemporaryDirectory() as tmp:
                    write_usage(
                        Path(tmp), "usage.json", '{"estimated_cost_usd": ' + token + "}"
                    )
                    report = self.aggregate(tmp)
                row = report["rows"][0]
                self.assertIsNone(row["estimated_cost_usd"])
                self.assertTrue(row["cost_missing"])
                self.assertEqual(report["totals"]["estimated_cost_usd"], 0.0)
                self.assertEqual(report["totals"]["cost_unknown_count"], 1)

    def test_estimated_cost_takes_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(
                Path(tmp), "usage.json", {"estimated_cost": 2.0, "estimated_cost_usd": 9.0}
            )
            report = self.aggregate(tmp)
        self.assertEqual(report["rows"][0]["estimated_cost_usd"], 2.0)

    def test_explicit_zero_not_overridden_by_second_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(
                Path(tmp), "usage.json", {"estimated_cost": 0, "estimated_cost_usd": 9.0}
            )
            report = self.aggregate(tmp)
        self.assertEqual(report["rows"][0]["estimated_cost_usd"], 0.0)
        self.assertEqual(report["totals"]["estimated_cost_usd"], 0.0)

    def test_garbage_first_field_falls_back_to_second(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(
                Path(tmp), "usage.json", {"estimated_cost": "bad", "estimated_cost_usd": 3.0}
            )
            report = self.aggregate(tmp)
        self.assertEqual(report["rows"][0]["estimated_cost_usd"], 3.0)

    def test_token_fields_and_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write_usage(
                directory,
                "usage-a.json",
                {"input_tokens": 10, "prompt_tokens": 99, "output_tokens": 4},
            )
            write_usage(directory, "usage-b.json", {"prompt_tokens": 7, "completion_tokens": 3})
            write_usage(directory, "usage-c.json", {"input_tokens": 0, "prompt_tokens": 99})
            report = self.aggregate(tmp)
        rows = {Path(row["file"]).name: row for row in report["rows"]}
        self.assertEqual(rows["usage-a.json"]["input_tokens"], 10)
        self.assertEqual(rows["usage-a.json"]["output_tokens"], 4)
        self.assertEqual(rows["usage-b.json"]["input_tokens"], 7)
        self.assertEqual(rows["usage-b.json"]["output_tokens"], 3)
        self.assertEqual(rows["usage-c.json"]["input_tokens"], 0)
        self.assertEqual(report["totals"]["input_tokens"], 17)
        self.assertEqual(report["totals"]["output_tokens"], 7)

    def test_totals_stay_float_for_consumer(self):
        # ab_batch.py читает totals["estimated_cost_usd"] как float; признак
        # неизвестности отдельной цены передаётся cost_unknown_count, а не None.
        # Исключение — переполнение суммы конечных цен: там None (inf не пишем).
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage.json", {"estimated_cost_usd": "garbage"})
            report = self.aggregate(tmp)
        totals = report["totals"]
        self.assertIsInstance(totals["estimated_cost_usd"], float)
        self.assertEqual(totals["estimated_cost_usd"], 0.0)
        self.assertEqual(totals["cost_unknown_count"], 1)


class RenderTests(unittest.TestCase):
    def render(self, directory: Path, *args: str) -> str:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            rc = usage.main(["--dir", str(directory), *args])
        self.assertEqual(rc, 0)
        return buffer.getvalue()

    def test_format_cost(self):
        self.assertEqual(len(usage.format_cost(None)), 10)
        self.assertEqual(len(usage.format_cost(0.0)), 10)
        self.assertIn("unknown", usage.format_cost(None))
        self.assertIn("0.0000", usage.format_cost(0.0))

    def test_unknown_prints_unknown_not_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage.json", {"estimated_cost_usd": "garbage"})
            output = self.render(Path(tmp))
        self.assertIn("unknown", output)
        self.assertNotIn("0.0000", output)

    def test_explicit_zero_prints_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage.json", {"estimated_cost_usd": 0})
            output = self.render(Path(tmp))
        self.assertIn("0.0000", output)
        self.assertNotIn("unknown", output)

    def test_mixed_prints_known_total_and_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage-a.json", {"estimated_cost_usd": 0.5})
            write_usage(Path(tmp), "usage-b.json", {"estimated_cost_usd": "garbage"})
            output = self.render(Path(tmp))
        self.assertIn("0.5000", output)
        self.assertIn("1 artifact(s) with unknown or overflowed cost", output)

    def test_empty_directory_renders_zero_total(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = self.render(Path(tmp))
        self.assertIn("TOTAL", output)
        self.assertIn("0.0000", output)

    def test_overflow_prints_unknown_not_inf(self):
        # Сумма 1e308 + 1e308 переполняется: TOTAL печатается как unknown,
        # а не inf.
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage-a.json", {"estimated_cost_usd": 1e308})
            write_usage(Path(tmp), "usage-b.json", {"estimated_cost_usd": 1e308})
            output = self.render(Path(tmp))
        self.assertIn("unknown", output)
        self.assertNotIn("inf", output.lower())

    def test_json_output_overflow_is_null_not_inf(self):
        # Две цены 1e308 переполняют сумму: в JSON итог null, а не Infinity.
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage-a.json", {"estimated_cost_usd": 1e308})
            write_usage(Path(tmp), "usage-b.json", {"estimated_cost_usd": 1e308})
            output = self.render(Path(tmp), "--json")
        self.assertNotIn("Infinity", output)
        self.assertNotIn("-Infinity", output)
        report = json.loads(output)
        self.assertIsNone(report["totals"]["estimated_cost_usd"])
        self.assertEqual(report["totals"]["cost_unknown_count"], 2)
        self.assertEqual(
            [row["estimated_cost_usd"] for row in report["rows"]], [1e308, 1e308]
        )

    def test_json_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage-a.json", {"estimated_cost_usd": 0.5})
            write_usage(Path(tmp), "usage-b.json", {"estimated_cost_usd": "garbage"})
            output = self.render(Path(tmp), "--json")
        report = json.loads(output)
        self.assertEqual(report["totals"]["estimated_cost_usd"], 0.5)
        self.assertEqual(report["totals"]["cost_unknown_count"], 1)
        costs = {Path(row["file"]).name: row["estimated_cost_usd"] for row in report["rows"]}
        self.assertEqual(costs["usage-a.json"], 0.5)
        self.assertIsNone(costs["usage-b.json"])


if __name__ == "__main__":
    unittest.main()
