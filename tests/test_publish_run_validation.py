"""Валидация --run-id в publish/run.main() (P3 F7): fail-closed на нечисловых значениях.

run_id — Actions run id, всегда число; он попадает в имена refs
`harness/issue-{n}-{run_id}` и в state/мета. Произвольная строка из
workflow_dispatch не должна доходить до создания refs.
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


if __name__ == "__main__":
    unittest.main()
