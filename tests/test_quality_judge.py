from __future__ import annotations

import hashlib
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.quality_judge import (  # noqa: E402
    aggregate_orders,
    build_prompt,
    judge_pair,
    parse_judge,
    sha256_order,
)

RUBRIC = ("correctness", "scope", "tests")


def judge_payload(
    verdict: str = "A",
    a: tuple = (4, 5, 3),
    b: tuple = (2, 3, 1),
    reasons: str = "ok",
) -> dict:
    return {
        "verdict": verdict,
        "scores": {
            "A": dict(zip(RUBRIC, a)),
            "B": dict(zip(RUBRIC, b)),
        },
        "reasons": reasons,
    }


def judge_json(**kwargs) -> str:
    return json.dumps(judge_payload(**kwargs))


def result(verdict: str, a: tuple = (5, 5, 5), b: tuple = (1, 1, 1)) -> dict:
    return {
        "verdict": verdict,
        "scores": {"A": dict(zip(RUBRIC, a)), "B": dict(zip(RUBRIC, b))},
        "reasons": "r",
    }


def presented(target: str, presentation: tuple[str, str]) -> str:
    """Какой вердикт должен сказать судья в этом порядке, чтобы значить target."""
    if presentation == ("A", "B"):
        return target
    return {"A": "B", "B": "A"}.get(target, target)


class ConstantsTest(unittest.TestCase):
    def test_spec_constants(self) -> None:
        from scripts import quality_judge

        self.assertEqual(quality_judge.MAX_CALLS, 6)
        self.assertEqual(quality_judge.MAX_TOKENS, 120_000)
        self.assertEqual(quality_judge.MAX_USD, 0.50)
        self.assertEqual(quality_judge.ISSUE_LIMIT, 8000)
        self.assertEqual(quality_judge.PATCH_LIMIT, 20000)


class BuildPromptTest(unittest.TestCase):
    def test_contains_inputs_and_is_blind(self) -> None:
        prompt = build_prompt("ISSUE-BODY", "PATCH-ALPHA", "PATCH-BETA")
        self.assertIn("ISSUE-BODY", prompt)
        self.assertEqual(prompt.count("PATCH-ALPHA"), 1)
        self.assertEqual(prompt.count("PATCH-BETA"), 1)
        self.assertIn('<patch label="A">', prompt)
        self.assertIn('<patch label="B">', prompt)
        for leaked in ("sha", "branch", "baseline", "retrieved", "model"):
            self.assertNotIn(leaked, prompt.lower())
    def test_mentions_rubric_and_strict_json(self) -> None:
        prompt = build_prompt("i", "a", "b")
        for word in ("correctness", "scope", "tests", "verdict", "reasons"):
            self.assertIn(word, prompt)

    def test_deterministic(self) -> None:
        self.assertEqual(build_prompt("i", "a", "b"), build_prompt("i", "a", "b"))

    def test_issue_is_clipped_to_limit(self) -> None:
        tail = "ISSUE-TAIL-MARKER"
        issue = "x" * 9000 + tail
        prompt = build_prompt(issue, "", "")
        segment = prompt.split("<issue>\n", 1)[1].split("\n</issue>", 1)[0]
        self.assertLessEqual(len(segment), 8000)
        self.assertNotIn(tail, prompt)
        self.assertIn("обрезано", segment)

    def test_patch_is_clipped_to_limit(self) -> None:
        tail = "PATCH-TAIL-MARKER"
        patch = "y" * 25000 + tail
        prompt = build_prompt("", patch, "")
        segment = prompt.split('<patch label="A">\n', 1)[1].split("\n</patch>", 1)[0]
        self.assertLessEqual(len(segment), 20000)
        self.assertNotIn(tail, segment)
        self.assertIn("обрезано", segment)

    def test_short_texts_are_not_clipped(self) -> None:
        prompt = build_prompt("short issue", "short-a", "short-b")
        self.assertNotIn("обрезано", prompt)
        self.assertIn("short issue", prompt)

    def test_issue_dict_uses_body(self) -> None:
        prompt = build_prompt({"title": "T", "body": "BODY-TEXT"}, "", "")
        self.assertIn("BODY-TEXT", prompt)


class ClipTest(unittest.TestCase):
    def test_tiny_limit_never_overflows(self) -> None:
        from scripts.quality_judge import _clip

        for limit in (0, 1, 2, 3, 5, 10, 20, 23, 24):
            clipped = _clip("x" * 100, limit)
            self.assertLessEqual(len(clipped), limit, limit)

    def test_marker_counts_dropped_characters(self) -> None:
        import re

        from scripts.quality_judge import _clip

        text = "x" * 100
        clipped = _clip(text, 30)
        self.assertLessEqual(len(clipped), 30)
        match = re.search(r"обрезано (\d+) символов", clipped)
        self.assertIsNotNone(match)
        kept = clipped.split("\n…[обрезано ", 1)[0]
        self.assertEqual(int(match.group(1)), len(text) - len(kept))

    def test_short_and_empty_inputs(self) -> None:
        from scripts.quality_judge import _clip

        self.assertEqual(_clip("abc", 10), "abc")
        self.assertEqual(_clip(None, 5), "")
        self.assertEqual(_clip("abc", 0), "")


class ParseJudgeTest(unittest.TestCase):
    def test_valid(self) -> None:
        parsed = parse_judge(judge_json(verdict="B", a=(1, 2, 3), b=(4, 5, 0), reasons="why"))
        self.assertEqual(parsed["verdict"], "B")
        self.assertEqual(parsed["scores"]["A"], {"correctness": 1, "scope": 2, "tests": 3})
        self.assertEqual(parsed["scores"]["B"], {"correctness": 4, "scope": 5, "tests": 0})
        self.assertEqual(parsed["reasons"], "why")

    def test_accepts_preparsed_dict(self) -> None:
        self.assertIsNotNone(parse_judge(judge_payload()))

    def test_normalizes_verdict_case(self) -> None:
        self.assertEqual(parse_judge(json.dumps(judge_payload(verdict="a")))["verdict"], "A")
        self.assertEqual(
            parse_judge(json.dumps(judge_payload(verdict="TIE")))["verdict"], "tie"
        )

    def test_truncated_json_is_invalid(self) -> None:
        self.assertIsNone(parse_judge(judge_json()[:25]))

    def test_out_of_range_is_invalid(self) -> None:
        for scores in ((6, 0, 0), (-1, 0, 0), (0, 0, 6)):
            self.assertIsNone(parse_judge(judge_json(a=scores)), scores)
            self.assertIsNone(parse_judge(judge_json(b=scores)), scores)

    def test_non_integer_scores_are_invalid(self) -> None:
        for bad in (4.5, True, "4", None):
            payload = judge_payload()
            payload["scores"]["A"]["scope"] = bad
            self.assertIsNone(parse_judge(json.dumps(payload)), bad)

    def test_missing_fields_are_invalid(self) -> None:
        mutations = [
            lambda p: p.pop("verdict"),
            lambda p: p.pop("scores"),
            lambda p: p["scores"].pop("A"),
            lambda p: p["scores"].pop("B"),
            lambda p: p["scores"]["A"].pop("tests"),
        ]
        for mutate in mutations:
            payload = judge_payload()
            mutate(payload)
            self.assertIsNone(parse_judge(json.dumps(payload)))

    def test_bad_verdict_is_invalid(self) -> None:
        for verdict in ("C", "", None, ["A"], 1):
            payload = judge_payload()
            payload["verdict"] = verdict
            self.assertIsNone(parse_judge(json.dumps(payload)), verdict)

    def test_bad_reasons_are_invalid(self) -> None:
        payload = judge_payload()
        payload["reasons"] = {"why": "x"}
        self.assertIsNone(parse_judge(json.dumps(payload)))

    def test_missing_reasons_default_to_empty(self) -> None:
        payload = judge_payload()
        payload.pop("reasons")
        self.assertEqual(parse_judge(json.dumps(payload))["reasons"], "")

    def test_prose_around_json_is_invalid(self) -> None:
        self.assertIsNone(parse_judge("Вот результат: " + judge_json()))

    def test_non_object_json_is_invalid(self) -> None:
        for raw in ("[1, 2, 3]", "42", '"text"', "null"):
            self.assertIsNone(parse_judge(raw), raw)

    def test_empty_is_invalid(self) -> None:
        for raw in (None, "", "   "):
            self.assertIsNone(parse_judge(raw), raw)

    def test_extra_keys_are_ignored(self) -> None:
        payload = judge_payload()
        payload["confidence"] = 0.9
        payload["scores"]["A"]["extra"] = 1
        parsed = parse_judge(json.dumps(payload))
        self.assertIsNotNone(parsed)
        self.assertNotIn("extra", parsed["scores"]["A"])


class OrderTest(unittest.TestCase):
    def test_sha256_order_is_deterministic_and_reversible(self) -> None:
        order = sha256_order("alpha", "beta")
        self.assertEqual(order, sha256_order("alpha", "beta"))
        self.assertEqual(sha256_order("beta", "alpha"), (order[1], order[0]))
        expected = (
            ("A", "B")
            if hashlib.sha256(b"alpha").hexdigest() <= hashlib.sha256(b"beta").hexdigest()
            else ("B", "A")
        )
        self.assertEqual(order, expected)

    def test_equal_patches_keep_ab_order(self) -> None:
        self.assertEqual(sha256_order("same", "same"), ("A", "B"))

    def test_aggregate_agreement(self) -> None:
        pa, pb = "alpha", "beta"
        order = sha256_order(pa, pb)
        reverse = (order[1], order[0])
        aggregated = aggregate_orders(pa, pb, result("A"), result(presented("A", reverse)))
        self.assertTrue(aggregated["order_agreement"])
        self.assertEqual(aggregated["verdict"], "A")
        self.assertEqual(aggregated["order"], list(order))

    def test_aggregate_maps_scores_back(self) -> None:
        pa, pb = "alpha", "beta"
        order = sha256_order(pa, pb)
        reverse = (order[1], order[0])
        second = result("tie", a=(5, 5, 5), b=(1, 1, 1))
        aggregated = aggregate_orders(pa, pb, result("tie"), second)
        if reverse == ("A", "B"):
            expected_a, expected_b = second["scores"]["A"], second["scores"]["B"]
        else:
            # Во втором порядке предъявленный A — это исходный B.
            expected_a, expected_b = second["scores"]["B"], second["scores"]["A"]
        self.assertEqual(aggregated["second"]["scores"]["A"], expected_a)
        self.assertEqual(aggregated["second"]["scores"]["B"], expected_b)
        self.assertTrue(aggregated["order_agreement"])
        self.assertEqual(aggregated["verdict"], "tie")

    def test_aggregate_disagreement_is_tie(self) -> None:
        pa, pb = "alpha", "beta"
        order = sha256_order(pa, pb)
        reverse = (order[1], order[0])
        aggregated = aggregate_orders(pa, pb, result("A"), result(presented("B", reverse)))
        self.assertFalse(aggregated["order_agreement"])
        self.assertEqual(aggregated["verdict"], "tie")

    def test_aggregate_missing_result(self) -> None:
        aggregated = aggregate_orders("alpha", "beta", result("A"), None)
        self.assertFalse(aggregated["order_agreement"])
        self.assertEqual(aggregated["verdict"], "tie")
        self.assertIsNone(aggregated["second"])

    def test_aggregate_invalid_verdict_is_not_agreement(self) -> None:
        bad = result("A")
        bad["verdict"] = "C"
        aggregated = aggregate_orders("alpha", "beta", result("A"), bad)
        self.assertFalse(aggregated["order_agreement"])
        self.assertEqual(aggregated["verdict"], "tie")
        self.assertIsNone(aggregated["second"])


class JudgePairTest(unittest.TestCase):
    def test_success_tie(self) -> None:
        calls: list[str] = []

        def llm(prompt: str) -> str:
            calls.append(prompt)
            return judge_json(verdict="tie")

        aggregated = judge_pair("issue", "alpha", "beta", llm=llm)
        self.assertEqual(len(calls), 2)
        self.assertTrue(aggregated["order_agreement"])
        self.assertEqual(aggregated["verdict"], "tie")

    def test_first_prompt_uses_sha256_order(self) -> None:
        calls: list[str] = []

        def llm(prompt: str) -> str:
            calls.append(prompt)
            return judge_json(verdict="tie")

        pa, pb = "alpha", "beta"
        judge_pair("issue", pa, pb, llm=llm)
        order = sha256_order(pa, pb)
        first_expected = pa if order == ("A", "B") else pb
        second_expected = pb if order == ("A", "B") else pa
        self.assertIn(f'<patch label="A">\n{first_expected}', calls[0])
        self.assertIn(f'<patch label="A">\n{second_expected}', calls[1])

    def test_position_bias_disagreement(self) -> None:
        # Судья всегда хвалит предъявленный A: после маппинга вердикты расходятся.
        aggregated = judge_pair(
            "issue", "alpha", "beta", llm=lambda _: judge_json(verdict="A")
        )
        self.assertFalse(aggregated["order_agreement"])
        self.assertEqual(aggregated["verdict"], "tie")

    def test_invalid_json_returns_none_without_retry(self) -> None:
        calls: list[str] = []

        def llm(prompt: str) -> str:
            calls.append(prompt)
            return "not json at all"

        self.assertIsNone(judge_pair("issue", "alpha", "beta", llm=llm))
        self.assertEqual(len(calls), 1)

    def test_invalid_second_answer_returns_none(self) -> None:
        calls: list[str] = []

        def llm(prompt: str) -> str:
            calls.append(prompt)
            return judge_json(verdict="tie") if len(calls) == 1 else "{broken"

        self.assertIsNone(judge_pair("issue", "alpha", "beta", llm=llm))
        self.assertEqual(len(calls), 2)

    def test_llm_error_returns_none(self) -> None:
        def llm(prompt: str) -> str:
            raise RuntimeError("boom")

        self.assertIsNone(judge_pair("issue", "alpha", "beta", llm=llm))

    def test_budget_max_calls(self) -> None:
        calls: list[str] = []

        def llm(prompt: str) -> str:
            calls.append(prompt)
            return judge_json(verdict="tie")

        self.assertIsNone(judge_pair("issue", "alpha", "beta", llm=llm, max_calls=1))
        self.assertEqual(len(calls), 1)

    def test_budget_exact_two_calls_succeeds(self) -> None:
        aggregated = judge_pair(
            "issue",
            "alpha",
            "beta",
            llm=lambda _: judge_json(verdict="tie"),
            max_calls=2,
        )
        self.assertIsNotNone(aggregated)

    def test_budget_max_tokens(self) -> None:
        def llm(prompt: str) -> dict:
            return {
                "text": judge_json(verdict="tie"),
                "usage": {"total_tokens": 10**6},
            }

        self.assertIsNone(
            judge_pair("issue", "alpha", "beta", llm=llm, max_tokens=1000)
        )

    def test_budget_max_usd(self) -> None:
        def llm(prompt: str) -> dict:
            return {"text": judge_json(verdict="tie"), "cost_usd": 0.60}

        self.assertIsNone(judge_pair("issue", "alpha", "beta", llm=llm, max_usd=0.50))

    def test_zero_budget_makes_no_calls(self) -> None:
        calls: list[str] = []

        def llm(prompt: str) -> str:
            calls.append(prompt)
            return judge_json(verdict="tie")

        self.assertIsNone(judge_pair("issue", "alpha", "beta", llm=llm, max_tokens=0))
        self.assertEqual(calls, [])

    def test_openai_style_wrapper(self) -> None:
        def llm(prompt: str) -> dict:
            return {"choices": [{"message": {"content": judge_json(verdict="tie")}}]}

        aggregated = judge_pair("issue", "alpha", "beta", llm=llm)
        self.assertEqual(aggregated["verdict"], "tie")

    def test_openai_legacy_choices_text(self) -> None:
        def llm(prompt: str) -> dict:
            return {"choices": [{"text": judge_json(verdict="tie")}]}

        aggregated = judge_pair("issue", "alpha", "beta", llm=llm)
        self.assertEqual(aggregated["verdict"], "tie")

    def test_llm_must_be_callable(self) -> None:
        self.assertIsNone(judge_pair("issue", "alpha", "beta", llm=None))


class NonFiniteUsageTest(unittest.TestCase):
    """NaN/Inf в usage/cost_usd -> fail-open None, а не ValueError/OverflowError."""

    NON_FINITE = (float("nan"), float("inf"), float("-inf"))

    def _usage_responses(self, value: float) -> list[dict]:
        return [
            {"text": judge_json(verdict="tie"), "usage": {"total_tokens": value}},
            {"text": judge_json(verdict="tie"), "usage": {"cost_usd": value}},
            {"text": judge_json(verdict="tie"), "usage": {"prompt_tokens": value, "completion_tokens": 1}},
            {"text": judge_json(verdict="tie"), "tokens": value},
            {"text": judge_json(verdict="tie"), "cost_usd": value},
        ]

    def test_non_finite_usage_returns_none(self) -> None:
        for value in self.NON_FINITE:
            for raw in self._usage_responses(value):
                with self.subTest(value=value, raw=raw):
                    self.assertIsNone(
                        judge_pair("issue", "alpha", "beta", llm=lambda _: raw)
                    )

    def test_budget_record_rejects_non_finite(self) -> None:
        from scripts.quality_judge import _Budget

        for value in self.NON_FINITE:
            for kwargs in ({"tokens": value, "usd": 0.0}, {"tokens": 1, "usd": value}):
                budget = _Budget(6, 120_000, 0.50)
                self.assertFalse(budget.record(**kwargs))
                self.assertEqual(budget.calls, 0)
                self.assertEqual(budget.tokens, 0)
                self.assertEqual(budget.usd, 0.0)

    def test_finite_usage_still_works(self) -> None:
        def llm(prompt: str) -> dict:
            return {
                "text": judge_json(verdict="tie"),
                "usage": {"total_tokens": 100, "cost_usd": 0.01},
            }

        aggregated = judge_pair("issue", "alpha", "beta", llm=llm)
        self.assertIsNotNone(aggregated)
        self.assertEqual(aggregated["verdict"], "tie")

    def test_mixed_huge_int_and_float_usage_returns_none(self) -> None:
        from scripts.quality_judge import _response_usage

        text = judge_json(verdict="tie")
        raw = {"text": text, "usage": {"prompt_tokens": 10**400, "completion_tokens": 1.0}}
        self.assertIsNone(_response_usage(raw, "prompt", "text"))
        self.assertIsNone(judge_pair("issue", "alpha", "beta", llm=lambda _: raw))

    def test_huge_int_tokens_returns_none(self) -> None:
        raw = {"text": judge_json(verdict="tie"), "tokens": 10**400}
        self.assertIsNone(judge_pair("issue", "alpha", "beta", llm=lambda _: raw))

    def test_normal_prompt_plus_completion_usage_unchanged(self) -> None:
        from scripts.quality_judge import _response_usage

        self.assertEqual(
            _response_usage(
                {"usage": {"prompt_tokens": 100, "completion_tokens": 50}}, "p", "t"
            ),
            (150, 0.0),
        )
        self.assertEqual(
            _response_usage(
                {
                    "usage": {
                        "prompt_tokens": 100,
                        "completion_tokens": 50.0,
                        "cost_usd": 0.25,
                    }
                },
                "p",
                "t",
            ),
            (150, 0.25),
        )
        self.assertEqual(
            _response_usage({"usage": {"total_tokens": 100, "cost_usd": 0.01}}, "p", "t"),
            (100, 0.01),
        )


if __name__ == "__main__":
    unittest.main()
