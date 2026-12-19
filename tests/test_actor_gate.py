"""T33: actor-гейт ручного workflow_dispatch - runtime-контракт (fah-core).

``scripts/actor_gate.py`` разрешает запуск harness-боту (автоматический
dispatch из core) или оператору (``HARNESS_OPERATOR``); остальные акторы
отклоняются fail-closed. Матрица кейсов паритетна twin-тесту
``fah-work/tests/test_actor_gate.py`` (один контракт в двух trust-доменах)
плюс core-случаи: exact match и strip пробелов. Проводка гейта в 5 workflow
зафиксирована в ``test_actor_gate_workflow.py``.
"""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "actor_gate.py"
BOT = "free-autonomy-harness-bot[bot]"
OPERATOR = "octocat"
GATE_ENV = ("ACTOR", "TRIGGERING_ACTOR", "OPERATOR", "BOT_ACTOR")


def run_gate(**env: str) -> subprocess.CompletedProcess[str]:
    clean = {key: value for key, value in os.environ.items() if key not in GATE_ENV}
    # На первом запуске github.triggering_actor равен github.actor; re-run
    # тесты передают TRIGGERING_ACTOR явно.
    env.setdefault("TRIGGERING_ACTOR", env.get("ACTOR", ""))
    clean.update(env)
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        capture_output=True,
        text=True,
        env=clean,
        check=False,
    )


class ActorGateTest(unittest.TestCase):
    # --- разрешённые акторы ------------------------------------------------

    def test_harness_bot_is_allowed(self) -> None:
        result = run_gate(ACTOR=BOT, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(BOT, result.stdout)

    def test_operator_is_allowed(self) -> None:
        result = run_gate(ACTOR=OPERATOR, OPERATOR=OPERATOR, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_custom_bot_actor_is_allowed(self) -> None:
        """Форк с переименованным ботом настраивает HARNESS_BOT_ACTOR."""
        custom = "fork-owner-bot[bot]"
        result = run_gate(ACTOR=custom, BOT_ACTOR=custom)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_login_match_is_case_insensitive(self) -> None:
        result = run_gate(ACTOR="OctoCat", OPERATOR=OPERATOR, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = run_gate(ACTOR=BOT.upper(), BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 0, result.stderr)

    # --- отказы (fail-closed) ---------------------------------------------

    def test_outsider_is_rejected(self) -> None:
        result = run_gate(ACTOR="random-user", OPERATOR=OPERATOR, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::", result.stderr)

    def test_empty_actor_is_rejected(self) -> None:
        result = run_gate(OPERATOR=OPERATOR, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 1)

    def test_missing_operator_blocks_manual_runs(self) -> None:
        """OPERATOR не задан - ручной актор не проходит (только бот)."""
        result = run_gate(ACTOR=OPERATOR, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 1)
        result = run_gate(ACTOR=BOT, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_bot_actor_blocks_bot(self) -> None:
        """BOT_ACTOR не задан - бот не проходит по логину (только оператор)."""
        result = run_gate(ACTOR=BOT, OPERATOR=OPERATOR)
        self.assertEqual(result.returncode, 1)
        result = run_gate(ACTOR=OPERATOR, OPERATOR=OPERATOR)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_nothing_allowed_without_config(self) -> None:
        for actor in (BOT, OPERATOR, "github-actions[bot]"):
            with self.subTest(actor=actor):
                self.assertEqual(run_gate(ACTOR=actor).returncode, 1)

    def test_operator_of_another_repo_is_not_special(self) -> None:
        """Гейт сравнивает актора с OPERATOR, а не с любым «человеком»."""
        result = run_gate(ACTOR="someone-else", OPERATOR=OPERATOR, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 1)

    # --- re-run: actor остаётся исходным, triggering_actor - новый --------

    def test_rerun_of_bot_run_by_outsider_is_rejected(self) -> None:
        """Re-run бот-прогона человеком с write: actor=бот, triggering=человек."""
        result = run_gate(
            ACTOR=BOT,
            TRIGGERING_ACTOR="random-user",
            OPERATOR=OPERATOR,
            BOT_ACTOR=BOT,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::", result.stderr)

    def test_rerun_of_bot_run_by_operator_is_allowed(self) -> None:
        result = run_gate(
            ACTOR=BOT,
            TRIGGERING_ACTOR=OPERATOR,
            OPERATOR=OPERATOR,
            BOT_ACTOR=BOT,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rerun_by_operator_of_outsider_run_is_rejected(self) -> None:
        """Проверяются оба логина: оператор не «отмывает» исходного актора."""
        result = run_gate(
            ACTOR="random-user",
            TRIGGERING_ACTOR=OPERATOR,
            OPERATOR=OPERATOR,
            BOT_ACTOR=BOT,
        )
        self.assertEqual(result.returncode, 1)

    def test_empty_triggering_actor_is_rejected(self) -> None:
        """triggering_actor не пришёл - fail-closed, даже если actor бот."""
        result = run_gate(ACTOR=BOT, TRIGGERING_ACTOR="", BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 1)

    # --- core-дополнения: exact match и strip ------------------------------

    def test_match_is_exact_not_prefix(self) -> None:
        """Логин сравнивается целиком: префикс оператора/бота не проходит."""
        for actor, operator, bot_actor in (
            (OPERATOR + "2", OPERATOR, BOT),
            (BOT + "x", OPERATOR, BOT),
        ):
            with self.subTest(actor=actor):
                result = run_gate(
                    ACTOR=actor, OPERATOR=operator, BOT_ACTOR=bot_actor
                )
                self.assertEqual(result.returncode, 1)

    def test_surrounding_whitespace_is_stripped(self) -> None:
        """Пробелы вокруг логина из env не ломают сравнение (normalize strip)."""
        result = run_gate(
            ACTOR=f"  {OPERATOR}  ", OPERATOR=OPERATOR, BOT_ACTOR=BOT
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        result = run_gate(ACTOR=f" {BOT} ", BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
