"""Тесты Snap-triage: fake decide_fn, без сети и без реальной модели.

Проверяем контракт fail-soft: успешный target/create_repo/clarify, пороги
probability/margin/confidence и их границы, мусорный ответ, исключение,
kill-switch, redaction секретов в state (включая порядок redact→truncate),
fail-closed без scripts.common, таймаут и circuit breaker после трёх ошибок.
"""
from __future__ import annotations

import importlib
import math
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import snap_triage  # noqa: E402

ENV_NAMES = (
    "HARNESS_SNAP_DECISIONS",
    "SNAP_TRIAGE_TIMEOUT",
    "FAH_TEST_API_KEY",
)

CRITERIA = ["target:core", "action:create_repo", "action:clarify"]


def answer(probabilities: dict, confidence: float = 0.9) -> dict:
    """Ответ в форме decision-клиента: один choice-вопрос route."""
    best = max(probabilities, key=probabilities.get) if probabilities else ""
    return {
        "route": {
            "type": "choice",
            "choice": best,
            "probabilities": probabilities,
            "confidence": confidence,
        }
    }


def full(best: str, top: float = 0.8, second: float = 0.1) -> dict:
    """Полное покрытие опций: best сверху, один второй, остальные по нулям."""
    options = list(CRITERIA)
    rest = [item for item in options if item != best]
    probabilities = {item: 0.0 for item in options}
    probabilities[best] = top
    probabilities[rest[0]] = second
    return probabilities


class SnapTriageTest(unittest.TestCase):
    def setUp(self) -> None:
        self._env = {name: os.environ.get(name) for name in ENV_NAMES}
        for name in ENV_NAMES:
            os.environ.pop(name, None)
        self._breaker = (
            snap_triage._consecutive_failures,
            snap_triage._circuit_open,
        )
        snap_triage._consecutive_failures = 0
        snap_triage._circuit_open = False

    def tearDown(self) -> None:
        for name, value in self._env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        (
            snap_triage._consecutive_failures,
            snap_triage._circuit_open,
        ) = self._breaker

    def decide_fn(self, result):
        """Fake decide_fn: запоминает вызовы, возвращает result или бросает его."""
        calls: list[dict] = []

        def fake(state, questions, timeout=None):
            calls.append(
                {"state": state, "questions": questions, "timeout": timeout}
            )
            if isinstance(result, BaseException):
                raise result
            return result

        fake.calls = calls  # type: ignore[attr-defined]
        return fake

    def triage(self, result, text: str = "Задача", targets=("core",), labels=()):
        fake = self.decide_fn(result)
        decision = snap_triage.snap_triage(
            text, list(targets), labels, decide_fn=fake
        )
        return decision, fake

    # --------------------------------------------------------------- routes
    def test_target_route(self) -> None:
        decision, _ = self.triage(answer(full("target:core")))
        self.assertEqual(decision, {"action": "label", "target": "core"})

    def test_create_repo_route(self) -> None:
        decision, _ = self.triage(answer(full("action:create_repo")))
        self.assertEqual(decision, {"action": "create_repo"})

    def test_clarify_route(self) -> None:
        decision, _ = self.triage(answer(full("action:clarify")))
        self.assertEqual(decision, {"action": "clarify"})

    def test_empty_targets_offer_actions_only(self) -> None:
        decision, fake = self.triage(
            answer({"action:create_repo": 0.9, "action:clarify": 0.1}),
            targets=(),
        )
        self.assertEqual(decision, {"action": "create_repo"})
        self.assertEqual(
            fake.calls[0]["questions"][0]["criteria"],
            ["action:create_repo", "action:clarify"],
        )

    def test_duplicate_targets_are_deduplicated(self) -> None:
        _, fake = self.triage(
            answer(full("target:core")), targets=("core", "core", " work ")
        )
        state = fake.calls[0]["state"]
        self.assertEqual(state["known_targets"], ["core", "work"])
        self.assertEqual(
            fake.calls[0]["questions"][0]["criteria"],
            [
                "target:core",
                "target:work",
                "action:create_repo",
                "action:clarify",
            ],
        )

    def test_string_targets_is_one_alias(self) -> None:
        # Строка не должна итерироваться по символам: "core" → один alias.
        fake = self.decide_fn(answer(full("target:core")))
        decision = snap_triage.snap_triage("Задача", "core", decide_fn=fake)
        self.assertEqual(decision, {"action": "label", "target": "core"})
        self.assertEqual(fake.calls[0]["state"]["known_targets"], ["core"])
        self.assertEqual(
            fake.calls[0]["questions"][0]["criteria"], CRITERIA
        )

    # ---------------------------------------------------------- state/question
    def test_state_shape_and_question(self) -> None:
        _, fake = self.triage(
            answer(full("target:core")),
            text="Почини chronicle",
            labels=["allow-deps"],
        )
        call = fake.calls[0]
        self.assertEqual(
            call["state"],
            {
                "task": "Почини chronicle",
                "known_targets": ["core"],
                "labels": ["allow-deps"],
            },
        )
        question = call["questions"][0]
        self.assertEqual(question["name"], "route")
        self.assertEqual(question["type"], "choice")
        self.assertEqual(question["criteria"], CRITERIA)
        self.assertIsInstance(question["instructions"], str)
        self.assertTrue(question["instructions"].strip())

    def test_text_is_truncated(self) -> None:
        _, fake = self.triage(
            answer(full("target:core")), text="x" * (snap_triage.TRIAGE_TEXT_LIMIT + 500)
        )
        task = fake.calls[0]["state"]["task"]
        self.assertEqual(len(task), snap_triage.TRIAGE_TEXT_LIMIT)

    def test_env_secret_is_redacted(self) -> None:
        secret = "test-secret-value-0123456789"
        os.environ["FAH_TEST_API_KEY"] = secret
        _, fake = self.triage(
            answer(full("target:core")), text=f"ключ {secret} в тексте"
        )
        task = fake.calls[0]["state"]["task"]
        self.assertNotIn(secret, task)
        self.assertIn("***", task)

    def test_secret_pattern_is_redacted(self) -> None:
        token = "ghp_" + "A" * 30
        _, fake = self.triage(
            answer(full("target:core")), text=f"token {token} тут"
        )
        task = fake.calls[0]["state"]["task"]
        self.assertNotIn(token, task)
        self.assertIn("***", task)

    def test_labels_are_redacted(self) -> None:
        token = "ghp_" + "E" * 30
        _, fake = self.triage(
            answer(full("target:core")), labels=["allow-deps", token]
        )
        self.assertEqual(
            fake.calls[0]["state"]["labels"], ["allow-deps", "***"]
        )

    def test_redact_happens_before_truncate_at_limit(self) -> None:
        # Токен начинается до лимита и выходит за него: при обрезке до
        # redaction на границе остался бы кусок токена.
        token = "ghp_" + "D" * 30
        prefix = "x" * (snap_triage.TRIAGE_TEXT_LIMIT - 10)
        _, fake = self.triage(
            answer(full("target:core")), text=prefix + token
        )
        task = fake.calls[0]["state"]["task"]
        self.assertNotIn("ghp_", task)
        self.assertEqual(task, prefix + "***")

    # -------------------------------------------------------------- thresholds
    def test_low_probability_is_none(self) -> None:
        decision, _ = self.triage(
            answer(full("target:core", top=0.5, second=0.1), confidence=0.9)
        )
        self.assertIsNone(decision)

    def test_low_margin_is_none(self) -> None:
        decision, _ = self.triage(
            answer(full("target:core", top=0.7, second=0.6), confidence=0.9)
        )
        self.assertIsNone(decision)

    def test_low_confidence_is_none(self) -> None:
        decision, _ = self.triage(
            answer(full("target:core"), confidence=0.4)
        )
        self.assertIsNone(decision)

    def test_probability_boundary_is_inclusive(self) -> None:
        # Ровно 0.6 проходит (top < MIN отсекает только меньше).
        decision, _ = self.triage(
            answer(full("target:core", top=0.6, second=0.1))
        )
        self.assertEqual(decision, {"action": "label", "target": "core"})
        below = math.nextafter(0.6, 0.0)
        decision, _ = self.triage(
            answer(full("target:core", top=below, second=0.1))
        )
        self.assertIsNone(decision)

    def test_margin_boundary_is_inclusive(self) -> None:
        # 0.65 - 0.45 == 0.2 ровно: порог включительный.
        decision, _ = self.triage(
            answer(full("target:core", top=0.65, second=0.45))
        )
        self.assertEqual(decision, {"action": "label", "target": "core"})
        # 0.7 - 0.5 == 0.19999999999999996: чуть ниже порога.
        decision, _ = self.triage(
            answer(full("target:core", top=0.7, second=0.5))
        )
        self.assertIsNone(decision)

    def test_confidence_missing_is_none(self) -> None:
        payload = answer(full("target:core"))
        del payload["route"]["confidence"]
        decision, _ = self.triage(payload)
        self.assertIsNone(decision)

    def test_tie_break_prefers_lexicographic_name(self) -> None:
        self.assertEqual(
            snap_triage._best_option({"target:b": 0.5, "target:a": 0.5}),
            "target:a",
        )

    # ---------------------------------------------------------------- failures
    def test_exception_is_none(self) -> None:
        decision, _ = self.triage(RuntimeError("Snap down"))
        self.assertIsNone(decision)

    def test_huge_int_probability_is_none(self) -> None:
        # 10**400 не влезает в float: OverflowError не должен уходить наружу.
        huge = 10**400
        self.assertIsNone(snap_triage._probability(huge))
        decision, _ = self.triage(
            answer({**full("target:core"), "target:core": huge})
        )
        self.assertIsNone(decision)
        payload = answer(full("target:core"))
        payload["route"]["confidence"] = huge
        decision, _ = self.triage(payload)
        self.assertIsNone(decision)

    def test_decision_parse_exception_is_none(self) -> None:
        # Любая ошибка разбора ответа Snap → None, а не исключение.
        payload = answer(full("target:core"))
        with mock.patch.object(
            snap_triage, "_best_option", side_effect=RuntimeError("boom")
        ):
            self.assertIsNone(
                snap_triage._decision_from_answers(payload, CRITERIA)
            )
        with mock.patch.object(
            snap_triage,
            "_decision_from_answers",
            side_effect=RuntimeError("boom"),
        ):
            decision, _ = self.triage(payload)
        self.assertIsNone(decision)

    def test_garbage_answers_are_none(self) -> None:
        full_probs = full("target:core")
        cases = {
            "none": None,
            "empty": {},
            "route-not-answer": {"route": "target:core"},
            "no-probabilities": {
                "route": {"probabilities": {}, "confidence": 0.9}
            },
            "missing-option": {
                "route": {
                    "probabilities": {"target:core": 1.0},
                    "confidence": 0.9,
                }
            },
            "unknown-option": {
                "route": {
                    "probabilities": {**full_probs, "bogus": 0.0},
                    "confidence": 0.9,
                }
            },
            "string-probability": {
                "route": {
                    "probabilities": {**full_probs, "target:core": "0.8"},
                    "confidence": 0.9,
                }
            },
            "bool-probability": {
                "route": {
                    "probabilities": {**full_probs, "target:core": True},
                    "confidence": 0.9,
                }
            },
            "nan-probability": {
                "route": {
                    "probabilities": {**full_probs, "target:core": float("nan")},
                    "confidence": 0.9,
                }
            },
            "string-confidence": {
                "route": {
                    "probabilities": full_probs,
                    "confidence": "high",
                }
            },
            "confidence-out-of-range": {
                "route": {
                    "probabilities": full_probs,
                    "confidence": 1.5,
                }
            },
        }
        for name, payload in cases.items():
            with self.subTest(case=name):
                decision, _ = self.triage(payload)
                self.assertIsNone(decision)

    # ------------------------------------------------------- kill/breaker/timeout
    def test_kill_switch(self) -> None:
        for value in ("0", "false", "FALSE", " false "):
            with self.subTest(value=value):
                os.environ["HARNESS_SNAP_DECISIONS"] = value
                decision, fake = self.triage(answer(full("target:core")))
                self.assertIsNone(decision)
                self.assertEqual(fake.calls, [])

    def test_non_falsy_switch_keeps_snap_enabled(self) -> None:
        os.environ["HARNESS_SNAP_DECISIONS"] = "1"
        decision, fake = self.triage(answer(full("target:core")))
        self.assertEqual(decision, {"action": "label", "target": "core"})
        self.assertEqual(len(fake.calls), 1)

    def test_circuit_breaker_after_three_exceptions(self) -> None:
        failing = self.decide_fn(RuntimeError("down"))
        with self.assertLogs("scripts.snap_triage", level="WARNING") as logs:
            for _ in range(3):
                self.assertIsNone(
                    snap_triage.snap_triage("Задача", ["core"], decide_fn=failing)
                )
        self.assertIn("circuit breaker", "\n".join(logs.output))
        self.assertEqual(len(failing.calls), 3)
        self.assertTrue(snap_triage._circuit_open)
        # После открытия Snap не вызывается до конца процесса.
        healthy = self.decide_fn(answer(full("target:core")))
        self.assertIsNone(
            snap_triage.snap_triage("Задача", ["core"], decide_fn=healthy)
        )
        self.assertEqual(healthy.calls, [])

    def test_success_resets_failure_streak(self) -> None:
        failing = self.decide_fn(RuntimeError("down"))
        for _ in range(2):
            self.assertIsNone(
                snap_triage.snap_triage("Задача", ["core"], decide_fn=failing)
            )
        self.assertEqual(snap_triage._consecutive_failures, 2)
        decision, _ = self.triage(answer(full("target:core")))
        self.assertEqual(decision, {"action": "label", "target": "core"})
        self.assertEqual(snap_triage._consecutive_failures, 0)
        self.assertFalse(snap_triage._circuit_open)
        self.assertIsNone(
            snap_triage.snap_triage("Задача", ["core"], decide_fn=failing)
        )
        self.assertFalse(snap_triage._circuit_open)

    def test_timeout_default_and_env(self) -> None:
        _, fake = self.triage(answer(full("target:core")))
        self.assertEqual(fake.calls[0]["timeout"], snap_triage.SNAP_TRIAGE_TIMEOUT)
        os.environ["SNAP_TRIAGE_TIMEOUT"] = "7.5"
        _, fake = self.triage(answer(full("target:core")))
        self.assertEqual(fake.calls[0]["timeout"], 7.5)
        os.environ["SNAP_TRIAGE_TIMEOUT"] = "not-a-number"
        _, fake = self.triage(answer(full("target:core")))
        self.assertEqual(fake.calls[0]["timeout"], snap_triage.SNAP_TRIAGE_TIMEOUT)

    def test_timeout_invalid_values_fall_back_to_default(self) -> None:
        for value in ("nan", "inf", "-inf", "0", "-1", "", "  "):
            with self.subTest(value=value):
                os.environ["SNAP_TRIAGE_TIMEOUT"] = value
                _, fake = self.triage(answer(full("target:core")))
                self.assertEqual(
                    fake.calls[0]["timeout"], snap_triage.SNAP_TRIAGE_TIMEOUT
                )

    def test_unavailable_decision_model_is_noop(self) -> None:
        with mock.patch.dict("sys.modules", {"scripts.decision_model": None}):
            self.assertIsNone(snap_triage.snap_triage("Задача", ["core"]))

    def test_missing_common_never_sends_unredacted_text(self) -> None:
        # F1: без scripts.common redaction fail-closed, а не identity:
        # decide_fn не вызывается и токен никуда не уходит.
        token = "ghp_" + "B" * 30
        fake = self.decide_fn(answer(full("target:core")))
        self.addCleanup(importlib.reload, snap_triage)
        with mock.patch.dict("sys.modules", {"scripts.common": None}):
            importlib.reload(snap_triage)
            decision = snap_triage.snap_triage(
                f"token {token} тут", ["core"], decide_fn=fake
            )
        self.assertIsNone(decision)
        self.assertEqual(fake.calls, [])


if __name__ == "__main__":
    unittest.main()
