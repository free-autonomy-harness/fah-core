"""Валидация --run-id в publish/run.main() (P3 F7): fail-closed на нечисловых значениях.

run_id — Actions run id, всегда число; он попадает в имена refs
`harness/issue-{n}-{run_id}` и в state/мета. Произвольная строка из
workflow_dispatch не должна доходить до создания refs.

Второй класс — граничные кейсы redact-логики except-путей publish/run.py:
record_failure/record_transient собирают reason как
`f"{type(exc).__name__}: {exc}"` и публикуют через
`redact_secrets(truncate(reason, 4000))` (плюс `redact_secret_values`
поверх в part-путях). Здесь проверяются границы: пустое сообщение,
порог длины секрета, многострочный текст, не-строковый payload.
"""
from __future__ import annotations

import sys
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publish.run import main  # noqa: E402


class RunIdValidationTest(unittest.TestCase):
    def test_numeric_run_id_passes_to_publish(self) -> None:
        """Валидный числовой run_id проходит валидацию и доходит до publish()."""
        seen: list[object] = []

        def fake_publish(args: object) -> int:
            seen.append(args)
            return 0

        import publish.run as publish_run

        with unittest.mock.patch.object(publish_run, "publish", fake_publish):
            rc = main(["--target", "sandbox", "--issue", "9", "--run-id", "12345"])

        self.assertEqual(rc, 0)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].run_id, "12345")  # type: ignore[attr-defined]

    def test_non_numeric_run_id_fails_closed(self) -> None:
        """Нечисловые run_id отклоняются с exit 2, значение не эхится целиком."""
        import io
        from contextlib import redirect_stderr

        import publish.run as publish_run

        bad_values = ["abc", "-1", "1e5", "1 2", ""]
        for value in bad_values:
            with self.subTest(value=value):
                published = False

                def fake_publish(args: object) -> int:
                    nonlocal published
                    published = True
                    return 0

                stderr = io.StringIO()
                with unittest.mock.patch.object(publish_run, "publish", fake_publish):
                    with redirect_stderr(stderr):
                        rc = main(["--target", "sandbox", "--issue", "9", "--run-id", value])

                self.assertEqual(rc, 2, f"ожидали exit 2 для {value!r}")
                self.assertFalse(published, "publish() не должен вызываться при мусорном run_id")
                # Значение не должно попадать в stderr целиком (анти-эхо).
                if value:
                    self.assertNotIn(value, stderr.getvalue())
                # publish() вообще не зовётся — ветка fail-closed.


class RedactBoundaryTest(unittest.TestCase):
    """Граничные кейсы redact-хелперов из scripts/common.py на except-путях.

    Контракт по коду (scripts/common.py): redact_secrets маскирует значения
    env-секретов с len(value) >= 8 (короткие не трогает), redact_secret_values
    маскирует паттерны вида ghp_/nvapi-/sk- c >= 20 символами после префикса.
    """

    def test_exception_with_empty_message_is_not_none(self) -> None:
        """except-путь с пустым сообщением: пустая/осмысленная строка, не 'None'.

        Причина для record_failure собирается как
        f"{type(exc).__name__}: {exc}" — пустое сообщение не должно дать
        'None' или уронить сборку текста.
        """
        import uuid

        from scripts.common import redact_secrets, truncate

        exc = RuntimeError("")
        reason = f"{type(exc).__name__}: {exc}"
        self.assertEqual(reason, "RuntimeError: ")

        redacted = redact_secrets(truncate(reason, 4000))
        self.assertIsNotNone(redacted)
        self.assertNotIn("None", redacted)
        self.assertEqual(redacted, "RuntimeError: ")
        # Весь reason-пайплайн даёт непустую печатаемую строку.
        marker = f"fail-{uuid.uuid4().hex}"
        self.assertEqual(
            redact_secrets(truncate(f"{marker}: {RuntimeError('')}", 4000)),
            f"{marker}: {RuntimeError('')}",
        )

    def test_secret_value_at_length_threshold(self) -> None:
        """Порог len(value) >= 8 в redact_secrets: 7 символов проходит, 8 маскируется.

        Значение — секрет, положенный в env под секретным именем; ниже порога
        redact его оставляет (недостаточно длинный, чтобы считать секретом),
        на пороге и выше — маскирует.
        """
        import os
        import uuid

        from scripts.common import redact_secrets

        name = f"HARNESS_TEST_{uuid.uuid4().hex[:8].upper()}_SECRET"
        old = os.environ.get(name)
        try:
            # Ниже порога: 7 символов — redact_secrets значение не трогает.
            short = uuid.uuid4().hex[:7]
            os.environ[name] = short
            self.assertEqual(redact_secrets(f"token={short}"), f"token={short}")
            # Ровно на пороге: 8 символов — уже маскируется.
            at_threshold = uuid.uuid4().hex[:8]
            os.environ[name] = at_threshold
            self.assertEqual(redact_secrets(f"token={at_threshold}"), "token=***")
            # Выше порога: длинное значение тоже маскируется целиком.
            long_value = uuid.uuid4().hex * 4
            os.environ[name] = long_value
            self.assertEqual(redact_secrets(f"token={long_value}"), "token=***")
        finally:
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old

    def test_secret_pattern_at_prefix_threshold(self) -> None:
        """Порог паттерна ghp_[A-Za-z0-9]{20,} в redact_secret_values: 19/20 символов."""
        import uuid

        from scripts.common import redact_secret_values

        alphabet = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        tail19 = "".join(alphabet[uuid.uuid4().int % len(alphabet)] for _ in range(19))
        tail20 = tail19 + alphabet[uuid.uuid4().int % len(alphabet)]
        # 19 символов после ghp_ — не матчится {20,}: остаётся как есть.
        self.assertEqual(redact_secret_values(f"ghp_{tail19}"), f"ghp_{tail19}")
        # Ровно 20 — матчится: весь токен маскируется.
        self.assertEqual(redact_secret_values(f"ghp_{tail20}"), "***")

    def test_multiline_message_secret_masked_structure_kept(self) -> None:
        """Многострочный reason: секрет замаскирован, структура строк сохранена.

        Секрет в одной из строк не должен «разъесть» соседние строки: заменa
        только точечная, переводы строк остаются на местах.
        """
        import os
        import uuid

        from scripts.common import redact_secrets, truncate

        name = f"HARNESS_TEST_{uuid.uuid4().hex[:8].upper()}_SECRET"
        secret = uuid.uuid4().hex + uuid.uuid4().hex  # len > 8
        old = os.environ.get(name)
        os.environ[name] = secret
        try:
            lines = [
                "trace line 1: preparing publish",
                f"trace line 2: token={secret}",
                "trace line 3: merge failed",
            ]
            reason = "\n".join(lines)
            redacted = redact_secrets(truncate(reason, 4000))
            redacted_lines = redacted.split("\n")
            self.assertEqual(len(redacted_lines), len(lines))
            self.assertEqual(redacted_lines[0], lines[0])
            self.assertEqual(redacted_lines[1], "trace line 2: token=***")
            self.assertEqual(redacted_lines[2], lines[2])
            self.assertNotIn(secret, redacted)
        finally:
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old

    def test_non_string_exception_str_does_not_crash(self) -> None:
        """Не-строковый payload без __str__-исключений: str() не роняет путь.

        Обычный объект (без кастомного __str__) даёт дефолтный repr — reason
        собирается и красактится без исключений.
        """
        import uuid

        from scripts.common import redact_secrets, truncate

        class Plain:  # noqa: D401 — без __str__, дефолтный object.__repr__
            pass

        payload = Plain()
        marker = f"fail-{uuid.uuid4().hex}"
        reason = f"{marker}: {type(payload).__name__}: {payload}"
        redacted = redact_secrets(truncate(reason, 4000))
        self.assertIn(marker, redacted)
        self.assertIn("Plain", redacted)
        self.assertIn("object at 0x", redacted)


if __name__ == "__main__":
    unittest.main()
