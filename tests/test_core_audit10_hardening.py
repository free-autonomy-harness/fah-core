"""Core audit10: symlink/FIFO/JSON-bounds в free-файлах + secret-scan targets.

* ab_compare / ab_quality: read_text следовал symlink и вешал FIFO; big-int и
  NaN/Infinity из внешнего JSON роняли агрегатор (OverflowError/ValueError);
* state.load_state @файл: symlink/FIFO/не-UTF-8 → сырой traceback или hang;
* deploy.scaffold._target_package: package.json с huge-int/глубокой
  вложенностью → сырой ValueError/RecursionError мимо HarnessError;
* publish/pr: status_id(float('inf')) → OverflowError; head не-dict и
  не-mapping PR в find_open_pr/_validated_pr → AttributeError;
* targets/*.yml: no-client-secrets grep -RInE не видел .mjs/.cjs/.mts/.cts и
  разыменовывал symlink-каталоги.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy import scaffold  # noqa: E402
from publish import pr as pr_mod  # noqa: E402
from scripts import ab_compare, ab_quality, state as state_script  # noqa: E402
from scripts.common import HarnessError  # noqa: E402


def _python(code: str, timeout: int = 5) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


class AbCompareHardeningTest(unittest.TestCase):
    def test_symlink_and_fifo_reports_are_not_read_or_hung(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.json"
            outside.write_text(
                '{"pairs":[{"pair":"x","baseline":{"status":"success"},'
                '"retrieved":{"status":"success"}}]}',
                encoding="utf-8",
            )
            link = root / "link.json"
            os.symlink(outside, link)
            self.assertIsNone(ab_compare.load_report(link))
            fifo = root / "fifo.json"
            os.mkfifo(fifo)
            result = _python(
                "import sys; sys.path.insert(0, '.')\n"
                "from pathlib import Path\n"
                "from scripts import ab_compare\n"
                f"print(ab_compare.load_report(Path({str(fifo)!r})))\n"
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("None", result.stdout)

    def test_infinite_and_huge_metric_values_do_not_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "ab_batch_report.json"
            for raw in (
                '{"pairs":[{"pair":"p","baseline":{"status":"success",'
                '"attempts":1e400},"retrieved":{"status":"success","attempts":1}}]}',
                '{"pairs":[{"pair":"p","baseline":{"status":"success",'
                '"wall_s":NaN},"retrieved":{"status":"success","wall_s":1}}]}',
                '{"pairs":[{"pair":"p","baseline":{"status":"success",'
                '"wall_s":1e308},"retrieved":{"status":"success","wall_s":1e308}}]}',
            ):
                report.write_text(raw, encoding="utf-8")
                result = ab_compare.compare([str(root)], min_pairs=1)
                self.assertIn("baseline", result)
                # Результат остаётся строгим JSON (без NaN/Infinity).
                text = json.dumps(result, allow_nan=False)
                self.assertNotIn("Infinity", text)
                self.assertNotIn("NaN", text)

    def test_cli_reports_huge_int_as_exit_2_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ab_batch_report.json").write_text(
                '{"pairs":[{"pair":"p","baseline":{"status":"success",'
                '"wall_s":' + "9" * 500 + '},"retrieved":{"status":"success",'
                '"wall_s":1}}]}',
                encoding="utf-8",
            )
            result = subprocess.run(
                [sys.executable, "scripts/ab_compare.py", str(root)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertNotIn("Infinity", result.stdout)

    def test_num_overflow_and_non_finite(self) -> None:
        self.assertIsNone(ab_compare.num(10**400))
        self.assertIsNone(ab_compare.num(float("inf")))
        self.assertIsNone(ab_compare.num(float("nan")))
        self.assertEqual(ab_compare.num(2), 2.0)


class AbQualityHardeningTest(unittest.TestCase):
    def test_load_json_any_rejects_symlink_and_huge_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.json"
            outside.write_text('{"x": 1}', encoding="utf-8")
            link = root / "link.json"
            os.symlink(outside, link)
            self.assertIsNone(ab_quality.load_json_any(link))
            big = root / "big.json"
            big.write_bytes(b'{"x":' + b" " * (ab_quality.MAX_JSON_ANY_BYTES + 10) + b"1}")
            self.assertIsNone(ab_quality.load_json_any(big))
            self.assertEqual(ab_quality.load_json_any(outside), {"x": 1})

    def test_patch_stats_from_dir_rejects_symlink_patch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.diff"
            outside.write_text(
                "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
                "@@ -1 +1 @@\n-a\n+b\n",
                encoding="utf-8",
            )
            run = root / "run"
            run.mkdir()
            os.symlink(outside, run / "patch.diff")
            self.assertEqual(ab_quality.patch_stats_from_dir(run), (None, None))
            partial = run / "patch-partial-1.patch"
            os.symlink(outside, partial)
            (run / "patch.diff").unlink()
            self.assertEqual(ab_quality.patch_stats_from_dir(run), (None, None))

    def test_huge_pr_url_number_is_unknown_not_value_error(self) -> None:
        meta = {"pr_url": "https://github.com/o/r/pull/" + "9" * 5000}
        quality = ab_quality.extract_quality(meta)
        self.assertIsNone(quality["pr"])


class StateLoadStateHardeningTest(unittest.TestCase):
    def test_symlink_state_file_is_harness_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            victim = root / "victim.json"
            victim.write_text('{"plan": ["secret"]}', encoding="utf-8")
            link = root / "link.json"
            os.symlink(victim, link)
            with self.assertRaises(HarnessError):
                state_script.load_state("@" + str(link))

    def test_non_utf8_state_file_is_harness_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_bytes(b'{"summary": "\xff"}')
            with self.assertRaises(HarnessError):
                state_script.load_state("@" + str(bad))

    def test_fifo_state_file_is_harness_error_without_hang(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fifo = Path(tmp) / "fifo.json"
            os.mkfifo(fifo)
            result = _python(
                "import sys; sys.path.insert(0, '.')\n"
                "from scripts import state\n"
                "from scripts.common import HarnessError\n"
                f"path = {str(fifo)!r}\n"
                "try:\n"
                "    state.load_state('@' + path)\n"
                "except HarnessError:\n"
                "    print('harness-error')\n"
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("harness-error", result.stdout)


class _StubContentsAPI:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files

    def get(self, path: str) -> object:
        name = path.split("?", 1)[0].rsplit("/", 1)[-1]
        if name not in self.files:
            raise AssertionError(f"unexpected path {path}")
        return {
            "content": base64.b64encode(self.files[name]).decode("ascii"),
            "sha": "sha",
        }


class ScaffoldJsonBoundsTest(unittest.TestCase):
    def test_huge_int_and_deep_package_json_are_harness_error(self) -> None:
        lock = b"{}"
        for label, raw in (
            ("huge-int", b'{"scripts": {"build": "x"}, "n": ' + b"9" * 5000 + b"}"),
            ("deep", b"[" * 100000 + b"]" * 100000),
        ):
            with self.subTest(label=label):
                api = _StubContentsAPI(
                    {"package.json": raw, "package-lock.json": lock}
                )
                with self.assertRaises(HarnessError):
                    scaffold._target_package(api, "o/r")


class PublishPrPayloadHardeningTest(unittest.TestCase):
    def test_status_id_infinite_float_is_unknown(self) -> None:
        self.assertEqual(pr_mod.status_id({"id": float("inf")}), -1)
        self.assertEqual(pr_mod.status_id({"id": float("nan")}), -1)
        self.assertEqual(pr_mod.status_id({"id": 7}), 7)

    def test_non_mapping_head_is_malformed_not_attribute_error(self) -> None:
        with self.assertRaises(pr_mod.HeadSyncError):
            pr_mod._validated_pr(
                {"number": 1, "state": "open", "head": "oops"},
                repo="o/r",
                number=1,
                branch="branch",
            )
        self.assertEqual(
            pr_mod.pull_head_sha({"head": "oops"}, default="d"), "d"
        )

    def test_find_open_pr_skips_malformed_pulls(self) -> None:
        class _Api:
            def list_pulls(self, repo, state, base):
                return [
                    "garbage",
                    {"number": 2, "head": "oops", "base": {"ref": "main"}},
                    {"number": 3, "head": {"ref": "b", "sha": "s"},
                     "base": "oops"},
                    {"number": 4, "head": {"ref": "b", "sha": "s"},
                     "base": {"ref": "main"}},
                ]

        found = pr_mod.find_open_pr(_Api(), "o/r", head="b", base="main")
        self.assertEqual(found["number"], 4)


class TargetsSecretScanTest(unittest.TestCase):
    SECRET_BY_ALIAS = {
        "console": "const k = process.env.STRIPE_SECRET_KEY;\n",
        "sandbox": "const k = process.env.STRIPE_SECRET_KEY;\n",
        "lab": "const k = process.env.STRIPE_SECRET_KEY;\n",
        "influencer": "const k = import.meta.env.VITE_API_TOKEN;\n",
    }

    def _run(self, alias: str, run: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", "-c", run],
            cwd=str(Path(self.tmp) / "repo"),
            capture_output=True,
            text=True,
            timeout=30,
        )

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        (Path(self.tmp) / "repo").mkdir()
        (Path(self.tmp) / "outside").mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _manifest_run(self, alias: str) -> str:
        manifest = yaml.safe_load(
            (ROOT / "targets" / f"{alias}.yml").read_text(encoding="utf-8")
        )
        return next(
            c["run"] for c in manifest["verify"] if c["name"] == "no-client-secrets"
        )

    def test_esm_and_cjs_extensions_are_scanned(self) -> None:
        for alias in ("console", "sandbox", "lab", "influencer"):
            for ext in (".mjs", ".cjs", ".mts", ".cts"):
                with self.subTest(alias=alias, ext=ext):
                    f = Path(self.tmp) / "repo" / f"app{ext}"
                    f.write_text(self.SECRET_BY_ALIAS[alias], encoding="utf-8")
                    try:
                        proc = self._run(alias, self._manifest_run(alias))
                    finally:
                        f.unlink()
                    self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)

    def test_symlink_directory_to_outside_is_not_scanned(self) -> None:
        outside = Path(self.tmp) / "outside" / "secret.js"
        outside.write_text("STRIPE_SECRET_KEY\n", encoding="utf-8")
        link = Path(self.tmp) / "repo" / "link"
        os.symlink(Path(self.tmp) / "outside", link)
        try:
            for alias in (
                "console", "sandbox", "lab", "influencer", "integrations", "fain"
            ):
                with self.subTest(alias=alias):
                    proc = self._run(alias, self._manifest_run(alias))
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertNotIn("STRIPE_SECRET_KEY", proc.stdout)
        finally:
            link.unlink()

    def test_no_grep_recursive_uppercase_remains_in_no_client_secrets(self) -> None:
        for path in sorted((ROOT / "targets").glob("*.yml")):
            manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
            for check in manifest.get("verify", []):
                if check.get("name") == "no-client-secrets":
                    self.assertNotIn("grep -RIn", check["run"], path.name)


if __name__ == "__main__":
    unittest.main()
