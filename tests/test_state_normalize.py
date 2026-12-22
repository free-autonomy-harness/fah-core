from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    PLAN_MAX_STEPS,
    PLAN_STEP_LIMIT,
    normalize_state,
    state_comment,
)


class NormalizeStateTest(unittest.TestCase):
    def test_canonical_state_untouched(self) -> None:
        raw = {
            "iteration": 2,
            "finished": False,
            "plan": ["шаг один", "шаг два"],
            "summary": "сделано",
            "next": "продолжить",
        }
        state, warnings = normalize_state(raw)
        self.assertEqual(state["iteration"], 2)
        self.assertIs(state["finished"], False)
        self.assertEqual(state["plan"], ["шаг один", "шаг два"])
        self.assertEqual(warnings, [])

    def test_plan_string_is_split_and_markdown_stripped(self) -> None:
        raw = {
            "plan": (
                "1. vite.config.ts: base '/harness-sandbox/'\n"
                "- index.html: watchdog загрузки\n"
                "* [x] api/chat.ts: таймаут\n"
                "\n"
                "2) README обновить"
            )
        }
        state, warnings = normalize_state(raw)
        self.assertEqual(
            state["plan"],
            [
                "vite.config.ts: base '/harness-sandbox/'",
                "index.html: watchdog загрузки",
                "api/chat.ts: таймаут",
                "README обновить",
            ],
        )
        self.assertTrue(any("был строкой" in w for w in warnings))

    def test_plan_dict_items_are_flattened(self) -> None:
        raw = {"plan": [{"step": "починить"}, "готово"]}
        state, warnings = normalize_state(raw)
        self.assertEqual(state["plan"], ["починить", "готово"])
        self.assertTrue(any("шаг-объект" in w for w in warnings))

    def test_plan_limits_and_blanks(self) -> None:
        raw = {"plan": ["", "  ", *[f"шаг {i}" for i in range(20)]]}
        state, warnings = normalize_state(raw)
        self.assertEqual(len(state["plan"]), PLAN_MAX_STEPS)
        self.assertTrue(any("оставлены первые" in w for w in warnings))

    def test_long_step_is_truncated(self) -> None:
        raw = {"plan": ["x" * (PLAN_STEP_LIMIT + 100)]}
        state, warnings = normalize_state(raw)
        self.assertLessEqual(len(state["plan"][0]), PLAN_STEP_LIMIT + 1)
        self.assertTrue(any("обрезан" in w for w in warnings))

    def test_iteration_coercion(self) -> None:
        state, warnings = normalize_state({"iteration": "2.0"})
        self.assertEqual(state["iteration"], 2)
        state, warnings = normalize_state({"iteration": "abc"})
        self.assertNotIn("iteration", state)
        self.assertTrue(any("iteration" in w for w in warnings))

    def test_iteration_infinity_is_dropped(self) -> None:
        """Infinity из json.loads: int(float('inf')) → OverflowError, поле убираем."""
        state, warnings = normalize_state({"iteration": float("inf")})
        self.assertNotIn("iteration", state)
        self.assertTrue(any("iteration" in w for w in warnings))

    def test_finished_truthy_strings(self) -> None:
        for value in ("true", "YES", "да", 1, True):
            state, _ = normalize_state({"finished": value})
            self.assertIs(state["finished"], True, value)
        for value in ("false", "NO", "нет", 0, "", None, "мусор"):
            state, warnings = normalize_state({"finished": value})
            self.assertIs(state["finished"], False, value)
        self.assertTrue(any("не распознано" in w for w in warnings))

    def test_summary_next_coerced_and_truncated(self) -> None:
        state, warnings = normalize_state(
            {"summary": ["из", "списка"], "next": "x" * 3000}
        )
        self.assertEqual(state["summary"], '["из", "списка"]')
        self.assertLessEqual(len(state["next"]), 2001)
        self.assertEqual(len(warnings), 2)

    def test_state_comment_renders_normalized_plan_and_warnings(self) -> None:
        state, _ = normalize_state(
            {"iteration": "1", "finished": "да", "plan": "- шаг один"}
        )
        body = state_comment(state)
        self.assertIn("1. шаг один", body)
        self.assertIn("Завершено: **да ✅**", body)

    def test_state_comment_shows_autofix_warnings(self) -> None:
        state, warnings = normalize_state({"plan": "1. один\n2. два", "iteration": "мусор"})
        body = state_comment(state)
        self.assertIn("Замечания к формату state", body)
        self.assertIn("- iteration", body)
        self.assertEqual(len(warnings), 2)


if __name__ == "__main__":
    unittest.main()
