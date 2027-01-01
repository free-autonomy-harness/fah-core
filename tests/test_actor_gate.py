"""T33: actor-гейт ручного workflow_dispatch - runtime-контракт (fah-core).

``scripts/actor_gate.py`` разрешает запуск harness-боту (автоматический
dispatch из core) или оператору (``HARNESS_OPERATOR`` / список ``operators``
в ``fah.config.yml``); остальные акторы отклоняются fail-closed. Матрица
кейсов паритетна twin-тесту ``fah-work/tests/test_actor_gate.py`` (один
контракт в двух trust-доменах) плюс core-случаи: exact match и strip
пробелов. Проводка гейта в 5 workflow зафиксирована в
``test_actor_gate_workflow.py``.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import actor_gate  # noqa: E402

SCRIPT = ROOT / "scripts" / "actor_gate.py"
CONFIG = ROOT / "fah.config.yml"
BOT = "free-autonomy-harness-bot[bot]"
SETTINGS_BOT = "free-autonomy-harness-settings[bot]"
BOT_LIST = f"{BOT},{SETTINGS_BOT}"
OPERATOR = "octocat"
# Синтетический логин для временных конфигов: реальные операторы живут
# только в fah.config.yml (C0: никаких логинов в коде/тестах).
CFG_LOGIN = "config-operator"
ABSENT_CONFIG = str(ROOT / "__no_such_actor_gate_config__.yml")
GATE_ENV = (
    "ACTOR",
    "TRIGGERING_ACTOR",
    "OPERATOR",
    "BOT_ACTOR",
    "ACTOR_GATE_CONFIG",
)


def run_gate(**env: str) -> subprocess.CompletedProcess[str]:
    clean = {key: value for key, value in os.environ.items() if key not in GATE_ENV}
    # На первом запуске github.triggering_actor равен github.actor; re-run
    # тесты передают TRIGGERING_ACTOR явно.
    env.setdefault("TRIGGERING_ACTOR", env.get("ACTOR", ""))
    # По умолчанию изолируем от реального fah.config.yml: базовые кейсы
    # проверяют контракт vars-only (как до появления operators).
    env.setdefault("ACTOR_GATE_CONFIG", ABSENT_CONFIG)
    clean.update(env)
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        capture_output=True,
        text=True,
        env=clean,
        check=False,
    )


def write_config(directory: str, text: str) -> str:
    path = Path(directory) / "fah.config.yml"
    path.write_text(text, encoding="utf-8")
    return str(path)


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

    # --- operators из fah.config.yml (версионируемый allowlist) ------------

    def test_config_operator_is_allowed(self) -> None:
        """Логин из operators конфига проходит без vars OPERATOR."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = write_config(tmp, f"operators:\n  - {CFG_LOGIN}\n")
            result = run_gate(
                ACTOR=CFG_LOGIN, BOT_ACTOR=BOT, ACTOR_GATE_CONFIG=cfg
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(CFG_LOGIN, result.stdout)

    def test_config_operator_match_is_case_insensitive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = write_config(tmp, f"operators:\n  - {CFG_LOGIN}\n")
            result = run_gate(
                ACTOR=CFG_LOGIN.upper(), BOT_ACTOR=BOT, ACTOR_GATE_CONFIG=cfg
            )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_config_operator_in_triggering_only_is_rejected(self) -> None:
        """Re-run чужого прогона оператором из конфига: оба логина проверяются."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = write_config(tmp, f"operators:\n  - {CFG_LOGIN}\n")
            result = run_gate(
                ACTOR="random-user",
                TRIGGERING_ACTOR=CFG_LOGIN,
                BOT_ACTOR=BOT,
                ACTOR_GATE_CONFIG=cfg,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("::error::", result.stderr)
            result = run_gate(
                ACTOR=BOT,
                TRIGGERING_ACTOR=CFG_LOGIN,
                BOT_ACTOR=BOT,
                ACTOR_GATE_CONFIG=cfg,
            )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_config_falls_back_to_vars_only(self) -> None:
        """Нет fah.config.yml -> поведение как раньше: только vars."""
        result = run_gate(
            ACTOR=CFG_LOGIN,
            OPERATOR=OPERATOR,
            BOT_ACTOR=BOT,
            ACTOR_GATE_CONFIG=ABSENT_CONFIG,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::", result.stderr)
        result = run_gate(
            ACTOR=OPERATOR,
            OPERATOR=OPERATOR,
            BOT_ACTOR=BOT,
            ACTOR_GATE_CONFIG=ABSENT_CONFIG,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_garbage_config_falls_back_to_vars_only(self) -> None:
        """Битый YAML / не список / мусорные элементы -> vars-only, не доступ."""
        cases = {
            "broken-yaml": "operators: [unclosed\n",
            "scalar": f"operators: {CFG_LOGIN}\n",
            "mapping": f"operators:\n  {CFG_LOGIN}: true\n",
            "null": "operators:\n",
            "empty-list": "operators: []\n",
            "int-item": "operators:\n  - 123\n",
            "empty-item": "operators:\n  - ''\n",
            "mixed-item": f"operators:\n  - {CFG_LOGIN}\n  - 42\n",
            "root-list": f"- {CFG_LOGIN}\n",
        }
        for name, text in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                cfg = write_config(tmp, text)
                rejected = run_gate(
                    ACTOR=CFG_LOGIN,
                    OPERATOR=OPERATOR,
                    BOT_ACTOR=BOT,
                    ACTOR_GATE_CONFIG=cfg,
                )
                self.assertEqual(rejected.returncode, 1)
                # vars-оператор и бот продолжают работать.
                allowed = run_gate(
                    ACTOR=OPERATOR,
                    OPERATOR=OPERATOR,
                    BOT_ACTOR=BOT,
                    ACTOR_GATE_CONFIG=cfg,
                )
                self.assertEqual(allowed.returncode, 0, allowed.stderr)

    def test_config_empty_list_denies_without_vars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = write_config(tmp, "operators: []\n")
            result = run_gate(ACTOR=CFG_LOGIN, ACTOR_GATE_CONFIG=cfg)
        self.assertEqual(result.returncode, 1)

    def test_vars_operator_still_allowed_with_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = write_config(tmp, f"operators:\n  - {CFG_LOGIN}\n")
            result = run_gate(
                ACTOR=OPERATOR,
                OPERATOR=OPERATOR,
                BOT_ACTOR=BOT,
                ACTOR_GATE_CONFIG=cfg,
            )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_outsider_rejected_with_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = write_config(tmp, f"operators:\n  - {CFG_LOGIN}\n")
            result = run_gate(
                ACTOR=CFG_LOGIN + "2",
                OPERATOR=OPERATOR,
                BOT_ACTOR=BOT,
                ACTOR_GATE_CONFIG=cfg,
            )
        self.assertEqual(result.returncode, 1)

    def test_real_config_declares_operators(self) -> None:
        """fah.config.yml содержит непустой список валидных логинов."""
        logins = actor_gate.config_operators()
        self.assertTrue(logins, "operators в fah.config.yml пуст/не прочитан")
        for login in logins:
            self.assertRegex(
                login,
                r"^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?(?:\[bot\])?$",
            )

    def test_real_config_operator_passes_gate(self) -> None:
        """Хотя бы один оператор из реального fah.config.yml проходит гейт."""
        login = sorted(actor_gate.config_operators())[0]
        result = run_gate(
            ACTOR=login, BOT_ACTOR=BOT, ACTOR_GATE_CONFIG=str(CONFIG)
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_operator_login_literals_in_code(self) -> None:
        """C0: логины операторов живут только в fah.config.yml, не в коде."""
        source = SCRIPT.read_text(encoding="utf-8").casefold()
        for login in actor_gate.config_operators():
            with self.subTest(login=login):
                self.assertNotIn(login, source)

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

    # --- несколько доверенных ботов в BOT_ACTOR (список через запятую) ----

    def test_settings_bot_is_allowed_with_bot_list(self) -> None:
        """merge-train (settings[bot]) проходит при списке доверенных ботов."""
        result = run_gate(
            ACTOR=SETTINGS_BOT,
            TRIGGERING_ACTOR=SETTINGS_BOT,
            BOT_ACTOR=BOT_LIST,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(SETTINGS_BOT, result.stdout)

    def test_both_bots_are_allowed_with_bot_list(self) -> None:
        for bot in (BOT, SETTINGS_BOT):
            with self.subTest(bot=bot):
                result = run_gate(ACTOR=bot, BOT_ACTOR=BOT_LIST)
                self.assertEqual(result.returncode, 0, result.stderr)
        # dispatch-бот как actor и settings-бот как re-run triggering.
        result = run_gate(
            ACTOR=BOT, TRIGGERING_ACTOR=SETTINGS_BOT, BOT_ACTOR=BOT_LIST
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_bot_list_ignores_whitespace_and_empty_items(self) -> None:
        """strip элементов, пустые элементы и хвостовые запятые игнорируются."""
        result = run_gate(
            ACTOR=SETTINGS_BOT,
            BOT_ACTOR=f"  {BOT} , ,{SETTINGS_BOT.upper()} , ",
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_outsider_rejected_with_bot_list(self) -> None:
        """Список ботов не ослабляет гейт: посторонний по-прежнему отказ."""
        for actor in ("random-user", "free-autonomy-harness-settings[bot]2",
                      "github-actions[bot]", "free-autonomy-harness-bot[bot]x"):
            with self.subTest(actor=actor):
                result = run_gate(
                    ACTOR=actor,
                    TRIGGERING_ACTOR=actor,
                    BOT_ACTOR=BOT_LIST,
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn("::error::", result.stderr)

    def test_outsider_triggering_actor_rejected_with_bot_list(self) -> None:
        result = run_gate(
            ACTOR=SETTINGS_BOT,
            TRIGGERING_ACTOR="random-user",
            BOT_ACTOR=BOT_LIST,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::", result.stderr)

    def test_empty_or_garbage_bot_list_is_fail_closed(self) -> None:
        """Пустой/мусорный список ботов не даёт доступа ни одному боту."""
        for raw in ("", " ", ",", ", ,", " , , "):
            for actor in (BOT, SETTINGS_BOT):
                with self.subTest(bot_actor=raw, actor=actor):
                    result = run_gate(ACTOR=actor, BOT_ACTOR=raw)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("::error::", result.stderr)

    def test_single_bot_actor_is_backward_compatible(self) -> None:
        """Одиночный логин в BOT_ACTOR (старый контракт) работает как раньше."""
        result = run_gate(ACTOR=BOT, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 0, result.stderr)
        # Второй бот при одиночном BOT_ACTOR не проходит.
        result = run_gate(ACTOR=SETTINGS_BOT, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::", result.stderr)
        # Одиночный settings-бот (форк/переопределение) тоже проходит.
        result = run_gate(ACTOR=SETTINGS_BOT, BOT_ACTOR=SETTINGS_BOT)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_parse_bot_actors(self) -> None:
        self.assertEqual(actor_gate.parse_bot_actors(""), frozenset())
        self.assertEqual(actor_gate.parse_bot_actors(" , "), frozenset())
        self.assertEqual(
            actor_gate.parse_bot_actors(f" {BOT} ,, {SETTINGS_BOT} "),
            frozenset({BOT.casefold(), SETTINGS_BOT.casefold()}),
        )
        # Одиночный логин.
        self.assertEqual(
            actor_gate.parse_bot_actors(BOT), frozenset({BOT.casefold()})
        )

    def test_actor_allowed_accepts_bot_list(self) -> None:
        self.assertTrue(actor_gate.actor_allowed(SETTINGS_BOT, bot_actor=BOT_LIST))
        self.assertTrue(actor_gate.actor_allowed(BOT, bot_actor=BOT))
        self.assertFalse(
            actor_gate.actor_allowed("random-user", bot_actor=BOT_LIST)
        )
        self.assertFalse(actor_gate.actor_allowed(SETTINGS_BOT, bot_actor=", "))


if __name__ == "__main__":
    unittest.main()
