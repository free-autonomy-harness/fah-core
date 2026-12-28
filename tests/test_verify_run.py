from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from verify.run import NO_CHECKS_CHECK_NAME, verify  # noqa: E402


class VerifyRunTest(unittest.TestCase):
    def test_normal_manifest_passes_and_reports_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            report = verify(
                Path(tmp),
                {
                    "alias": "sample",
                    "verify": [
                        {"name": "true-check", "run": "true", "timeout_seconds": 30}
                    ],
                },
            )
        self.assertTrue(report["ok"])
        self.assertEqual(report["target"], "sample")
        self.assertEqual([c["name"] for c in report["checks"]], ["true-check"])
        self.assertTrue(report["checks"][0]["ok"])

    def test_failing_manifest_check_is_not_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            report = verify(
                Path(tmp),
                {
                    "alias": "sample",
                    "verify": [
                        {"name": "false-check", "run": "exit 3", "timeout_seconds": 30}
                    ],
                },
            )
        self.assertFalse(report["ok"])
        self.assertEqual(report["checks"][0]["exit_code"], 3)

    def test_empty_check_set_fails_closed(self) -> None:
        # Манифест без verify и без profiles/mode на пустом checkout: раньше
        # verify() возвращал {"ok": True, "checks": []}, publish публиковал
        # success без единой выполненной проверки.
        with tempfile.TemporaryDirectory() as tmp:
            for manifest in (
                {"alias": "empty"},
                {"alias": "empty", "verify": []},
            ):
                with self.subTest(manifest=manifest):
                    report = verify(Path(tmp), manifest)
                    self.assertFalse(report["ok"])
                    self.assertEqual(
                        [c["name"] for c in report["checks"]],
                        [NO_CHECKS_CHECK_NAME],
                    )
                    self.assertFalse(report["checks"][0]["ok"])

    def test_explicit_profile_without_verify_still_runs_profile_checks(self) -> None:
        # Пустой verify [] у манифеста с явным mode/python — не пустой набор:
        # проверки режима должны выполняться и давать реальный результат.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_ok.py").write_text(
                "import unittest\n\nclass T(unittest.TestCase):\n"
                "    def test_ok(self):\n        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            report = verify(root, {"alias": "py", "mode": "python", "verify": []})
        self.assertTrue(report["ok"], report)
        names = [c["name"] for c in report["checks"]]
        self.assertIn("python:tests", names)
        self.assertNotIn(NO_CHECKS_CHECK_NAME, names)


if __name__ == "__main__":
    unittest.main()
