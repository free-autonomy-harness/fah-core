"""F4 P4 (аудит fah-core 2026-12-26): необработанное исключение publish.

Сырой ``traceback.print_exc()`` печатал в лог URL/пути/фрагменты внешних
данных и секреты мимо ``redact_secrets``. Теперь печатается тип +
``truncate(redact_secrets(str(exc)), 2000)`` (сначала redact, потом усечение,
чтобы секрет на границе 2000 не оставил сырой префикс), а полный traceback — только
под явным ``FAH_DEBUG_TRACEBACK=1``.
"""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest import mock

from publish import run as publish_run


def _publish_args() -> SimpleNamespace:
    return SimpleNamespace(
        artifact_dir="artifact", target="sandbox", issue=9, run_id="123"
    )


def _env(**extra: str) -> dict[str, str]:
    env = {
        "ISSUE_REPO": "o/core",
        "TARGET_REPO": "free-autonomy-harness/harness-sandbox",
        "TARGET_TOKEN": "target-token",
        "CORE_TOKEN": "core-token",
    }
    env.update(extra)
    return env


class UnhandledTracebackRedactTest(unittest.TestCase):
    def _run_publish_raising(self, exc: BaseException, *, env: dict[str, str]):
        """Гоняет publish() до unhandled-ветки: clone_target бросает exc."""
        core = mock.Mock()
        target = mock.Mock()
        core.get_issue.return_value = {
            "number": 9,
            "title": "[sandbox] test",
            "body": "",
            "labels": [{"name": "harness:active"}],
        }
        core.issue_comments.return_value = []
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(publish_run, "GitHub", side_effect=[core, target]),
            mock.patch.object(
                publish_run,
                "load_meta",
                return_value={"base_sha": "a" * 40, "route": "test"},
            ),
            mock.patch.object(publish_run, "validate_meta"),
            mock.patch.object(publish_run, "load_patch", return_value="patch"),
            mock.patch.object(publish_run, "clone_target", side_effect=exc),
            mock.patch.object(publish_run, "record_failure", return_value=1) as rf,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            rc = publish_run.publish(_publish_args())
        return rc, stdout.getvalue(), stderr.getvalue(), rf

    def test_unhandled_exception_is_redacted_without_traceback(self) -> None:
        secret = "core-token"
        exc = RuntimeError(
            f"clone failed for https://x-access-token:{secret}@github.com/o/r"
        )
        rc, out, err, rf = self._run_publish_raising(exc, env=_env())
        self.assertEqual(rc, 1)
        # Исключение по-прежнему уходит в record_failure — поток не меняется.
        rf.assert_called_once()
        self.assertIn("***", out)
        self.assertNotIn(secret, out)
        self.assertNotIn(secret, err)
        self.assertIn("RuntimeError", out)
        self.assertNotIn("Traceback (most recent call last)", out)
        self.assertNotIn("Traceback (most recent call last)", err)

    def test_debug_env_prints_full_traceback(self) -> None:
        exc = RuntimeError("boom")
        rc, out, err, rf = self._run_publish_raising(
            exc, env=_env(FAH_DEBUG_TRACEBACK="1")
        )
        self.assertEqual(rc, 1)
        rf.assert_called_once()
        self.assertIn("Traceback (most recent call last)", err)
        self.assertIn("RuntimeError: boom", err)

    def test_secret_on_truncation_boundary_is_fully_redacted(self) -> None:
        # Гейт-нит (класс #160): сначала redact, потом truncate. Иначе секрет,
        # попавший на границу 2000, оставляет сырой префикс в выводе.
        secret = "ghp_" + "q" * 36
        exc = RuntimeError("x" * 1990 + secret)
        rc, out, err, rf = self._run_publish_raising(
            exc, env=_env(TARGET_TOKEN=secret)
        )
        self.assertEqual(rc, 1)
        rf.assert_called_once()
        self.assertIn("***", out)
        self.assertNotIn(secret, out)
        self.assertNotIn("ghp_", out)
        # Хвост секрета (за границей 2000) и его префикс не должны остаться.
        self.assertNotIn(secret[:6], out)
        self.assertNotIn("qqqqqq", out)
        self.assertLess(len(out), 3000)
        self.assertNotIn("Traceback (most recent call last)", out)
        self.assertNotIn("Traceback (most recent call last)", err)

    def test_unhandled_message_is_truncated(self) -> None:
        exc = RuntimeError("x" * 5000)
        rc, out, err, rf = self._run_publish_raising(exc, env=_env())
        self.assertEqual(rc, 1)
        rf.assert_called_once()
        self.assertIn("RuntimeError", out)
        self.assertIn("truncated", out)
        self.assertLess(len(out), 3000)
        self.assertNotIn("Traceback (most recent call last)", out)
        self.assertNotIn("Traceback (most recent call last)", err)


class MainFatalRedactTest(unittest.TestCase):
    """Аудит fah-core P1 #1: внешний except в main() не редактирует вывод.

    ``main()`` печатает ``fatal: {type}: {exc}`` в stderr; исключение,
    вылетевшее из ``publish()``, могло содержать env-секрет или токен по
    паттерну (ghp_...). Формат: одна строка ``fatal: <type>: <redacted>``
    без полного traceback.
    """

    def _run_main_raising(self, exc: BaseException, *, env: dict[str, str]):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(publish_run, "publish", side_effect=exc),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            rc = publish_run.main(
                ["--target", "sandbox", "--issue", "9", "--run-id", "123"]
            )
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_fatal_redacts_env_secret_and_pattern(self) -> None:
        env_secret = "env-secret-value-123456"
        pattern_secret = "ghp_" + "a" * 36
        exc = RuntimeError(f"boom token {pattern_secret} env {env_secret}")
        rc, out, err = self._run_main_raising(
            exc, env=_env(CORE_TOKEN=env_secret, TARGET_TOKEN="target-token")
        )
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("fatal: RuntimeError:", err)
        self.assertIn("***", err)
        self.assertNotIn(pattern_secret, err)
        self.assertNotIn("ghp_", err)
        self.assertNotIn(env_secret, err)
        self.assertNotIn("Traceback (most recent call last)", err)
        self.assertEqual(err.count("\n"), 1)

    def test_fatal_truncates_long_message_without_traceback(self) -> None:
        exc = RuntimeError("x" * 5000)
        rc, out, err = self._run_main_raising(exc, env=_env())
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("fatal: RuntimeError:", err)
        self.assertIn("truncated", err)
        self.assertLess(len(err), 3000)
        self.assertNotIn("Traceback (most recent call last)", err)

    def test_fatal_redacts_secret_on_truncation_boundary(self) -> None:
        # redact до truncate: секрет на границе 2000 не оставляет сырой префикс.
        secret = "ghp_" + "q" * 36
        exc = RuntimeError("x" * 1990 + secret)
        rc, out, err = self._run_main_raising(exc, env=_env())
        self.assertEqual(rc, 1)
        self.assertIn("***", err)
        self.assertNotIn(secret, err)
        self.assertNotIn("ghp_", err)
        self.assertNotIn("qqqqqq", err)
        self.assertLess(len(err), 3000)
        self.assertNotIn("Traceback (most recent call last)", err)


if __name__ == "__main__":
    unittest.main()
