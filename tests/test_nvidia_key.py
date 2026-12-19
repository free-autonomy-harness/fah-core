"""T105: декларативный Q1 selector core-контура (scripts/nvidia_key.py).

Порт поведения verify#25 на Q1: alias из fah.config.yml приоритетен, но
проверяется на партицию очереди, иначе динамический ограниченный odd 1..16 с
выбором, стабильным по discriminator; base NVIDIA_API_KEY — только если
нечётных нет; чётные (Q2) в Q1 не попадают, fallback Q1↔Q2 запрещён.
Неканонические имена (`_01`, Unicode-цифры) не принимаются, структурно
невалидный config fail-closed. Ошибки не содержат значений секретов; CLI
печатает только имя ключа.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from scripts.nvidia_key import main, select_secret_name

ROOT = Path(__file__).resolve().parents[1]

# Дежурные «значения» фикстур: нужны только чтобы проверять, что они не утекут.
BASE = "vk-fake-base-value"
ONE = "vk-fake-odd-one-value"
THREE = "vk-fake-odd-three-value"
TWO = "vk-fake-even-two-value"
FOUR = "vk-fake-even-four-value"
ALIAS = "vk-fake-alias-value"
FAKE_VALUES = (BASE, ONE, THREE, TWO, FOUR, ALIAS)


def assert_no_leak(testcase: unittest.TestCase, text: str) -> None:
    """Ни одно значение фикстуры не попало в текст ошибки/вывода."""
    for value in FAKE_VALUES:
        testcase.assertNotIn(value, text)


class SelectSecretNameTest(unittest.TestCase):
    def test_config_alias_is_priority(self) -> None:
        config = {"providers": {"nvidia": {"secret": "CORE_NVIDIA_API_KEY", "queue": "issue"}}}
        secrets = {
            "CORE_NVIDIA_API_KEY": ALIAS,
            "NVIDIA_API_KEY": BASE,
            "NVIDIA_API_KEY_1": ONE,
            "NVIDIA_API_KEY_3": THREE,
        }
        self.assertEqual(
            select_secret_name(config, secrets, "issue", 1), "CORE_NVIDIA_API_KEY"
        )

    def test_repo_config_alias_wins_over_odd(self) -> None:
        config = yaml.safe_load((ROOT / "fah.config.yml").read_text(encoding="utf-8"))
        secrets = {"NVIDIA_API_KEY": BASE, "NVIDIA_API_KEY_1": ONE, "NVIDIA_API_KEY_3": THREE}
        self.assertEqual(select_secret_name(config, secrets, "issue"), "NVIDIA_API_KEY")

    def test_odd_rotation_stable_by_discriminator(self) -> None:
        secrets = {
            "NVIDIA_API_KEY_1": ONE,
            "NVIDIA_API_KEY_2": TWO,
            "NVIDIA_API_KEY_3": THREE,
            "NVIDIA_API_KEY_4": FOUR,
        }
        self.assertEqual(select_secret_name({}, secrets, "issue", 0), "NVIDIA_API_KEY_1")
        self.assertEqual(select_secret_name({}, secrets, "issue", 1), "NVIDIA_API_KEY_3")
        self.assertEqual(select_secret_name({}, secrets, "issue", 2), "NVIDIA_API_KEY_1")
        self.assertEqual(select_secret_name({}, secrets, "issue", 3), "NVIDIA_API_KEY_3")

    def test_new_odd_key_auto_discovered(self) -> None:
        before = {"NVIDIA_API_KEY_1": ONE}
        after = {**before, "NVIDIA_API_KEY_3": THREE}
        self.assertEqual(select_secret_name({}, before, "issue", 1), "NVIDIA_API_KEY_1")
        self.assertEqual(select_secret_name({}, after, "issue", 1), "NVIDIA_API_KEY_3")

    def test_even_keys_never_selected_in_q1(self) -> None:
        secrets = {"NVIDIA_API_KEY_2": TWO, "NVIDIA_API_KEY_4": FOUR}
        with self.assertRaises(ValueError) as caught:
            select_secret_name({}, secrets, "issue")
        self.assertIn("issue", str(caught.exception))
        assert_no_leak(self, str(caught.exception))

    def test_dynamic_scan_is_bounded_to_16(self) -> None:
        only_far = {"NVIDIA_API_KEY_17": ONE}
        with self.assertRaises(ValueError):
            select_secret_name({}, only_far, "issue")
        bounded = {"NVIDIA_API_KEY_1": ONE, "NVIDIA_API_KEY_17": ONE}
        self.assertEqual(select_secret_name({}, bounded, "issue", 1), "NVIDIA_API_KEY_1")

    def test_base_fallback_when_no_odd(self) -> None:
        secrets = {"NVIDIA_API_KEY": BASE, "NVIDIA_API_KEY_2": TWO}
        self.assertEqual(select_secret_name({}, secrets, "issue"), "NVIDIA_API_KEY")

    def test_base_not_used_while_odd_available(self) -> None:
        secrets = {"NVIDIA_API_KEY": BASE, "NVIDIA_API_KEY_1": ONE, "NVIDIA_API_KEY_3": THREE}
        self.assertEqual(select_secret_name({}, secrets, "issue", 0), "NVIDIA_API_KEY_1")
        self.assertEqual(select_secret_name({}, secrets, "issue", 1), "NVIDIA_API_KEY_3")

    def test_missing_everything_fails_closed(self) -> None:
        with self.assertRaises(ValueError) as caught:
            select_secret_name({}, {"OTHER_SECRET": "x"}, "issue")
        self.assertIn("no available NVIDIA secret", str(caught.exception))

    def test_q2_never_falls_back_to_q1(self) -> None:
        for secrets in (
            {"NVIDIA_API_KEY": BASE},
            {"NVIDIA_API_KEY_1": ONE, "NVIDIA_API_KEY_3": THREE},
            {"NVIDIA_API_KEY": BASE, "NVIDIA_API_KEY_1": ONE},
        ):
            with self.assertRaises(ValueError) as caught:
                select_secret_name({}, secrets, "service")
            self.assertIn("service", str(caught.exception))
            assert_no_leak(self, str(caught.exception))

    def test_config_queue_mismatch_fails_closed(self) -> None:
        config = {"providers": {"nvidia": {"secret": "NVIDIA_API_KEY", "queue": "issue"}}}
        with self.assertRaises(ValueError) as caught:
            select_secret_name(config, {"NVIDIA_API_KEY": BASE}, "service")
        # Причина generic, значение queue из конфига не интерполируется.
        self.assertEqual(str(caught.exception), "config queue does not match requested queue")
        service_config = {"providers": {"nvidia": {"queue": "service"}}}
        with self.assertRaises(ValueError):
            select_secret_name(service_config, {"NVIDIA_API_KEY_2": TWO}, "issue")

    def test_unknown_queue_fails_closed(self) -> None:
        with self.assertRaises(ValueError):
            select_secret_name({}, {"NVIDIA_API_KEY_1": ONE}, "chat")

    def test_negative_discriminator_fails_closed(self) -> None:
        with self.assertRaises(ValueError):
            select_secret_name({}, {"NVIDIA_API_KEY_1": ONE}, "issue", -1)

    def test_service_queue_selects_even_only(self) -> None:
        secrets = {"NVIDIA_API_KEY": BASE, "NVIDIA_API_KEY_2": TWO, "NVIDIA_API_KEY_3": THREE}
        self.assertEqual(select_secret_name({}, secrets, "service", 0), "NVIDIA_API_KEY_2")
        self.assertEqual(select_secret_name({}, secrets, "service", 1), "NVIDIA_API_KEY_2")

    def test_blank_secret_values_are_ignored(self) -> None:
        secrets = {"NVIDIA_API_KEY": "   ", "NVIDIA_API_KEY_1": ""}
        with self.assertRaises(ValueError):
            select_secret_name({}, secrets, "issue")

    def test_alias_without_value_falls_back_to_dynamic_odd(self) -> None:
        config = {"providers": {"nvidia": {"secret": "CORE_NVIDIA_API_KEY", "queue": "issue"}}}
        secrets = {"NVIDIA_API_KEY_1": ONE, "NVIDIA_API_KEY_3": THREE}
        self.assertEqual(select_secret_name(config, secrets, "issue", 1), "NVIDIA_API_KEY_3")

    def test_alias_queue_partition_is_enforced(self) -> None:
        # Чётный alias не попадает в Q1, base/нечётный — в Q2.
        cases = (
            ("NVIDIA_API_KEY_2", "issue", {"NVIDIA_API_KEY_2": TWO}),
            ("NVIDIA_API_KEY", "service", {"NVIDIA_API_KEY": BASE}),
            ("NVIDIA_API_KEY_1", "service", {"NVIDIA_API_KEY_1": ONE}),
        )
        for alias, queue, secrets in cases:
            config = {"providers": {"nvidia": {"secret": alias, "queue": queue}}}
            with self.assertRaises(ValueError) as caught:
                select_secret_name(config, secrets, queue)
            self.assertIn("another queue", str(caught.exception))
            assert_no_leak(self, str(caught.exception))

    def test_arbitrary_alias_is_trusted_for_any_queue(self) -> None:
        config = {"providers": {"nvidia": {"secret": "CORE_NVIDIA_API_KEY", "queue": "service"}}}
        secrets = {"CORE_NVIDIA_API_KEY": ALIAS, "NVIDIA_API_KEY_2": TWO}
        self.assertEqual(select_secret_name(config, secrets, "service"), "CORE_NVIDIA_API_KEY")

    def test_non_canonical_index_is_never_returned(self) -> None:
        # `_01` не каноничен: имя `NVIDIA_API_KEY_1` могло бы не существовать.
        with self.assertRaises(ValueError):
            select_secret_name({}, {"NVIDIA_API_KEY_01": ONE}, "issue")
        secrets = {"NVIDIA_API_KEY_01": THREE, "NVIDIA_API_KEY_1": ONE}
        self.assertEqual(select_secret_name({}, secrets, "issue", 0), "NVIDIA_API_KEY_1")
        self.assertEqual(select_secret_name({}, secrets, "issue", 1), "NVIDIA_API_KEY_1")

    def test_unicode_digits_are_not_key_indices(self) -> None:
        # \d в Python принимает Unicode-цифры; имена секретов — только ASCII.
        with self.assertRaises(ValueError):
            select_secret_name({}, {"NVIDIA_API_KEY_١": ONE}, "issue")

    def test_non_canonical_alias_fails_closed(self) -> None:
        config = {"providers": {"nvidia": {"secret": "NVIDIA_API_KEY_01", "queue": "issue"}}}
        with self.assertRaises(ValueError) as caught:
            select_secret_name(config, {"NVIDIA_API_KEY_01": ONE}, "issue")
        self.assertIn("canonical", str(caught.exception))
        assert_no_leak(self, str(caught.exception))

    def test_structurally_invalid_config_fails_closed(self) -> None:
        secrets = {"NVIDIA_API_KEY_1": ONE}
        invalid = (
            ["providers"],
            "providers",
            42,
            {"providers": ["nvidia"]},
            {"providers": "nvidia"},
            {"providers": {"nvidia": "x"}},
            {"providers": {"nvidia": ["queue", "issue"]}},
            {"providers": {"nvidia": {}}},
            {"providers": {"nvidia": {"secret": "NVIDIA_API_KEY"}}},
            {"providers": {"nvidia": {"queue": "chat"}}},
            {"providers": {"nvidia": {"queue": 1}}},
            {"providers": {"nvidia": {"queue": "issue", "secret": ""}}},
            {"providers": {"nvidia": {"queue": "issue", "secret": 1}}},
        )
        for config in invalid:
            with self.assertRaises(ValueError) as caught:
                select_secret_name(config, secrets, "issue")
            assert_no_leak(self, str(caught.exception))

    def test_empty_config_document_is_no_config(self) -> None:
        self.assertEqual(select_secret_name(None, {"NVIDIA_API_KEY_1": ONE}, "issue"), "NVIDIA_API_KEY_1")
        self.assertEqual(select_secret_name({}, {"NVIDIA_API_KEY_1": ONE}, "issue"), "NVIDIA_API_KEY_1")

    def test_other_providers_only_is_no_nvidia_config(self) -> None:
        config = {"providers": {"subq": {"limit": 5}}}
        self.assertEqual(select_secret_name(config, {"NVIDIA_API_KEY_1": ONE}, "issue"), "NVIDIA_API_KEY_1")


class CliMainTest(unittest.TestCase):
    def _run_main(self, argv: list[str], environ: dict[str, str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["nvidia_key.py", *argv]), \
                mock.patch.dict(os.environ, environ, clear=True), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main()
        return code, out.getvalue(), err.getvalue()

    def _tmp_config(self, text: str) -> str:
        handle = tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False)
        with handle:
            handle.write(text)
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_cli_prints_only_key_name(self) -> None:
        config = str(ROOT / "fah.config.yml")
        env = {"ALL_SECRETS_JSON": json.dumps({"NVIDIA_API_KEY": BASE, "NVIDIA_API_KEY_1": ONE})}
        code, out, err = self._run_main(["--queue", "issue", "--config", config], env)
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "NVIDIA_API_KEY")
        self.assertEqual(err, "")
        assert_no_leak(self, out + err)

    def test_cli_odd_rotation_by_discriminator(self) -> None:
        config = self._tmp_config("providers:\n  nvidia:\n    queue: issue\n")
        env = {"ALL_SECRETS_JSON": json.dumps({"NVIDIA_API_KEY_1": ONE, "NVIDIA_API_KEY_3": THREE})}
        code, out, err = self._run_main(
            ["--queue", "issue", "--config", config, "--discriminator", "1"], env
        )
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "NVIDIA_API_KEY_3")
        assert_no_leak(self, out + err)

    def test_cli_invalid_json_fails_closed_without_leak(self) -> None:
        config = str(ROOT / "fah.config.yml")
        env = {"ALL_SECRETS_JSON": "{broken json " + BASE}
        code, out, err = self._run_main(["--queue", "issue", "--config", config], env)
        self.assertEqual(code, 2)
        self.assertIn("not valid JSON", err)
        self.assertEqual(out, "")
        assert_no_leak(self, out + err)

    def test_cli_invalid_config_fails_closed_without_leak(self) -> None:
        config = self._tmp_config('providers:\n  nvidia:\n    secret: "' + ALIAS + "\n")
        env = {"ALL_SECRETS_JSON": json.dumps({"NVIDIA_API_KEY": BASE})}
        code, out, err = self._run_main(["--queue", "issue", "--config", config], env)
        self.assertEqual(code, 2)
        self.assertIn("not valid YAML", err)
        self.assertEqual(out, "")
        assert_no_leak(self, out + err)

    def test_cli_structurally_invalid_config_fails_closed(self) -> None:
        for text in ("providers: [nvidia]\n", "providers:\n  nvidia: scalar\n",
                     "providers:\n  nvidia:\n    secret: NVIDIA_API_KEY\n"):
            config = self._tmp_config(text)
            env = {"ALL_SECRETS_JSON": json.dumps({"NVIDIA_API_KEY_1": ONE})}
            code, out, err = self._run_main(["--queue", "issue", "--config", config], env)
            self.assertEqual(code, 2, msg=text)
            self.assertIn("config", err)
            self.assertEqual(out, "")
            assert_no_leak(self, out + err)

    def test_cli_non_canonical_index_fails_closed(self) -> None:
        config = self._tmp_config("providers:\n  nvidia:\n    queue: issue\n")
        env = {"ALL_SECRETS_JSON": json.dumps({"NVIDIA_API_KEY_01": ONE})}
        code, out, err = self._run_main(["--queue", "issue", "--config", config], env)
        self.assertEqual(code, 2)
        self.assertIn("no available NVIDIA secret", err)
        self.assertEqual(out, "")

    def test_cli_alias_wrong_queue_fails_closed(self) -> None:
        config = self._tmp_config(
            "providers:\n  nvidia:\n    secret: NVIDIA_API_KEY_2\n    queue: issue\n"
        )
        env = {"ALL_SECRETS_JSON": json.dumps({"NVIDIA_API_KEY_2": TWO})}
        code, out, err = self._run_main(["--queue", "issue", "--config", config], env)
        self.assertEqual(code, 2)
        self.assertIn("another queue", err)
        self.assertEqual(out, "")
        assert_no_leak(self, out + err)

    def test_cli_missing_config_fails_closed(self) -> None:
        env = {"ALL_SECRETS_JSON": "{}"}
        code, out, err = self._run_main(
            ["--queue", "issue", "--config", str(ROOT / "no-such-config.yml")], env
        )
        self.assertEqual(code, 2)
        self.assertIn("not readable", err)
        self.assertEqual(out, "")

    def test_cli_empty_queue_fails_closed(self) -> None:
        config = str(ROOT / "fah.config.yml")
        env = {"ALL_SECRETS_JSON": "{}"}
        code, out, err = self._run_main(["--queue", "issue", "--config", config], env)
        self.assertEqual(code, 2)
        self.assertIn("no available NVIDIA secret", err)
        self.assertEqual(out, "")

    def test_cli_config_queue_mismatch_fails_closed(self) -> None:
        config = str(ROOT / "fah.config.yml")
        env = {"ALL_SECRETS_JSON": json.dumps({"NVIDIA_API_KEY_2": TWO})}
        code, out, err = self._run_main(["--queue", "service", "--config", config], env)
        self.assertEqual(code, 2)
        self.assertIn("does not match", err)
        self.assertEqual(out, "")
        assert_no_leak(self, out + err)

    def test_cli_negative_discriminator_fails_closed(self) -> None:
        config = self._tmp_config("providers:\n  nvidia:\n    queue: issue\n")
        env = {"ALL_SECRETS_JSON": json.dumps({"NVIDIA_API_KEY_1": ONE})}
        code, out, err = self._run_main(
            ["--queue", "issue", "--config", config, "--discriminator", "-1"], env
        )
        self.assertEqual(code, 2)
        self.assertIn("discriminator", err)
        self.assertEqual(out, "")


class RepoConfigTest(unittest.TestCase):
    def test_repo_config_is_name_and_queue_only(self) -> None:
        # Подмножество providers.nvidia: limit и прочие несекретные поля main
        # допустимы, проверяются только имя секрета и очередь.
        config = yaml.safe_load((ROOT / "fah.config.yml").read_text(encoding="utf-8"))
        nvidia = config["providers"]["nvidia"]
        expected = {"secret": "NVIDIA_API_KEY", "queue": "issue"}
        self.assertEqual({key: nvidia.get(key) for key in expected}, expected)

    def test_repo_config_has_no_secret_values(self) -> None:
        text = (ROOT / "fah.config.yml").read_text(encoding="utf-8")
        self.assertNotIn("toJSON", text)
        assert_no_leak(self, text)


if __name__ == "__main__":
    unittest.main()
