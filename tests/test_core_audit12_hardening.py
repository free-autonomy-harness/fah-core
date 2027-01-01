"""Core audit12: bounds/recursion в свободных файлах.

* scripts/ab_quality.py: hunk-заголовок `@@ -1,<5000 цифр> +1,1 @@`
  кидал сырой ValueError (>4300 цифр) из parse_patch_text/
  patch_stats_from_dir; рекурсивный patch_size_value на вложенном JSON
  глубины 1500 → RecursionError;
* scripts/quality.py: тот же hunk-заголовок → ValueError из
  parse_patch_stats;
* scripts/ab_compare.py: рекурсивный redact_payload на глубоком отчёте
  (валидный JSON) → RecursionError в compare();
* scripts/review_stream_dispatch.py: lease output.title `stream=<5000 цифр>`
  → ValueError вместо ReviewStreamPayloadError;
* scripts/unconfirmed_wiring.py: маркер `o/r#<5000 цифр>` → ValueError в
  parse_marker (ронял process_issue в run_cycle);
* publish/prepare.py: meta.json/patch.diff через symlink/FIFO читались или
  вешали процесс (`_read_capped`/`path.stat()`), вместо HarnessError.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publish import prepare  # noqa: E402
from scripts import (  # noqa: E402
    ab_compare,
    ab_quality,
    quality,
    review_stream_dispatch as rsd,
    unconfirmed_wiring as uw,
)
from scripts.common import HarnessError  # noqa: E402

HUGE = "9" * 5000


class _Deep:
    pass


def _deep_list(depth: int = 1500):
    value: object = 1
    for _ in range(depth):
        value = [value]
    return value


class AbQualityHunkAndDepthTest(unittest.TestCase):
    def test_huge_hunk_header_is_ignored_not_value_error(self) -> None:
        diff = (
            "diff --git a/x.py b/x.py\n"
            "--- a/x.py\n"
            "+++ b/x.py\n"
            f"@@ -1,{HUGE} +1,1 @@\n"
            "-old\n"
            "+new\n"
        )
        size, files = ab_quality.parse_patch_text(diff)
        self.assertEqual(files, ["x.py"])
        # Строки хунка считаются вне хунка (как обычные +/- без заголовка).
        self.assertEqual(size, 2)

    def test_deep_patch_size_value_is_unknown_not_recursion(self) -> None:
        deep = _deep_list(1500)
        self.assertIsNone(ab_quality.patch_size_value(deep))
        self.assertIsNone(
            ab_quality.extract_quality({"patch_size": deep})["patch_size"]
        )
        self.assertEqual(ab_quality.patch_size_value({"additions": 2, "deletions": 3}), 5)
        self.assertEqual(ab_quality.patch_size_value([1, 2]), 3)

    def test_quality_parse_patch_stats_huge_hunk(self) -> None:
        diff = (
            "diff --git a/x.py b/x.py\n"
            "--- a/x.py\n"
            "+++ b/x.py\n"
            f"@@ -1,{HUGE} +1,1 @@\n"
            "-old\n"
            "+new\n"
        )
        stats = quality.parse_patch_stats(diff)
        # Хунк невалиден и не открывается: содержимое вне хунка не считается.
        self.assertEqual(stats["additions"], 0)
        self.assertEqual(stats["deletions"], 0)
        self.assertEqual(stats["regression_files"], ["x.py"])


class AbCompareRedactDeepTest(unittest.TestCase):
    def test_redact_payload_deep_redacts_and_does_not_recurse(self) -> None:
        deep = _deep_list(1500)
        # Вставим секрет на дно башни.
        node = deep
        while isinstance(node[0], list):
            node = node[0]
        node[0] = "GET /x?api_key=SUPERSECRET123"
        redacted = ab_compare.redact_payload({"pairs": [], "error": deep})
        text = json.dumps(redacted)
        self.assertIn("api_key=***", text)
        self.assertNotIn("SUPERSECRET123", text)

    def test_compare_deep_report_does_not_raise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw = (
                '{"pairs":[{"pair":"p","baseline":{"status":"success"},'
                '"retrieved":{"status":"success"}}],"error":'
                + "[" * 1500
                + "1"
                + "]" * 1500
                + "}"
            )
            (Path(tmp) / "ab_batch_report.json").write_text(raw, encoding="utf-8")
            result = ab_compare.compare([tmp], min_pairs=1)
            self.assertIn("baseline", result)
            json.dumps(result, allow_nan=False)


class ReviewStreamHugeStreamTest(unittest.TestCase):
    def test_huge_stream_digits_raise_payload_error(self) -> None:
        run = {
            "status": "in_progress",
            "name": rsd.LEASE_CHECK_NAME,
            "id": 1,
            "started_at": "2026-01-01T00:00:00Z",
            "output": {"title": "stream=" + HUGE},
        }
        with self.assertRaises(rsd.ReviewStreamPayloadError):
            rsd._busy_stream_id(run, now_ts=1.0)


class UnconfirmedMarkerHugePrTest(unittest.TestCase):
    def test_huge_pr_number_marker_is_none(self) -> None:
        body = f"<!-- unconfirmed:o/r#{HUGE}:{'a' * 40}:infra -->"
        self.assertIsNone(uw.parse_marker(body))
        ok = f"<!-- unconfirmed:o/r#42:{'a' * 40}:infra -->"
        marker = uw.parse_marker(ok)
        self.assertIsNotNone(marker)
        self.assertEqual(marker.pr, 42)


class PrepareMetaAndPatchTest(unittest.TestCase):
    def _run(self, code: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=5,
        )

    def test_meta_symlink_is_harness_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.json"
            outside.write_text('{"target": "evil"}', encoding="utf-8")
            artifact = root / "artifact"
            artifact.mkdir()
            os.symlink(outside, artifact / "meta.json")
            with self.assertRaises(HarnessError) as caught:
                prepare.load_meta(artifact)
            self.assertIn("symlink", str(caught.exception))

    def test_meta_fifo_is_harness_error_without_hang(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp)
            os.mkfifo(artifact / "meta.json")
            code = (
                "import sys; sys.path.insert(0, '.')\n"
                "from pathlib import Path\n"
                "from publish import prepare\n"
                "from scripts.common import HarnessError\n"
                f"p = Path({str(artifact)!r})\n"
                "try:\n"
                "    prepare.load_meta(p)\n"
                "except HarnessError as exc:\n"
                "    print('harness-error', exc)\n"
            )
            result = self._run(code)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("harness-error", result.stdout)

    def test_patch_symlink_and_fifo_are_harness_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.diff"
            outside.write_text("diff --git a/x b/x\n", encoding="utf-8")
            artifact = root / "artifact"
            artifact.mkdir()
            os.symlink(outside, artifact / "patch.diff")
            with self.assertRaises(HarnessError) as caught:
                prepare.load_patch(artifact)
            self.assertIn("symlink", str(caught.exception))
            (artifact / "patch.diff").unlink()
            os.mkfifo(artifact / "patch.diff")
            code = (
                "import sys; sys.path.insert(0, '.')\n"
                "from pathlib import Path\n"
                "from publish import prepare\n"
                "from scripts.common import HarnessError\n"
                f"p = Path({str(artifact)!r})\n"
                "try:\n"
                "    prepare.load_patch(p)\n"
                "except HarnessError as exc:\n"
                "    print('harness-error', exc)\n"
            )
            result = self._run(code)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("harness-error", result.stdout)


if __name__ == "__main__":
    unittest.main()
