"""P2/P3 «unbounded чтения»: usage.py, check_config.py, publish/prepare.py.

Каждый внешний файл читается с капом: stat().st_size отсекает гигантский
файл до open/read, само чтение ограничено cap+1 байтом (гонка роста файла
после stat тоже ловится). Превышение — доменная ошибка/пропуск по контракту
модуля, а не OOM.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publish import prepare  # noqa: E402
from scripts import check_config, usage  # noqa: E402
from scripts.common import HarnessError  # noqa: E402


def _small_stat(path: Path, fake_size: int):
    """Подменить st_size только для одного пути (гонка роста после stat)."""
    real_stat = Path.stat

    def fake_stat(self, *args, **kwargs):
        if self == path:
            real = real_stat(self, *args, **kwargs)
            return os.stat_result((
                real.st_mode, real.st_ino, real.st_dev, real.st_nlink,
                real.st_uid, real.st_gid, fake_size,
                real.st_atime, real.st_mtime, real.st_ctime,
            ))
        return real_stat(self, *args, **kwargs)

    return fake_stat


class UsageCapTest(unittest.TestCase):
    def test_caps_are_documented_constants(self):
        self.assertEqual(usage.MAX_USAGE_FILE_BYTES, 4 * 1024 * 1024)

    def test_oversized_usage_is_skipped_not_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.json"
            path.write_text('{"route": "x", "pad": "' + "a" * 2048 + '"}', encoding="utf-8")
            with mock.patch.object(usage, "MAX_USAGE_FILE_BYTES", 1024):
                self.assertEqual(usage.load_usage(path), {})
                report = usage.aggregate(Path(tmp))
            self.assertEqual(report["rows"], [])
            self.assertEqual(report["totals"]["api_calls"], 0)
            self.assertEqual(report["totals"]["cost_unknown_count"], 0)

    def test_exact_cap_is_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = '{"route": "x"}'
            path = Path(tmp) / "usage.json"
            path.write_text(payload, encoding="utf-8")
            with mock.patch.object(usage, "MAX_USAGE_FILE_BYTES", len(payload)):
                self.assertEqual(usage.load_usage(path), {"route": "x"})

    def test_growth_past_cap_after_stat_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.json"
            payload = '{"route": "x"}'
            path.write_text(payload, encoding="utf-8")
            real_stat = Path.stat
            with mock.patch.object(usage, "MAX_USAGE_FILE_BYTES", len(payload) - 1), \
                    mock.patch.object(Path, "stat", _small_stat(path, 1)):
                self.assertEqual(usage.load_usage(path), {})
            self.assertEqual(real_stat(path).st_size, len(payload))


class CheckConfigCapTest(unittest.TestCase):
    def test_caps_are_documented_constants(self):
        self.assertEqual(check_config.MAX_WORKFLOW_FILE_BYTES, 1024 * 1024)

    def test_oversized_workflow_is_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            wf = Path(tmp) / "workflows"
            wf.mkdir()
            valid = "name: x\non:\n  workflow_dispatch:\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
            (wf / "big.yml").write_text(valid + "# pad\n" * 1024, encoding="utf-8")
            with mock.patch.object(check_config, "MAX_WORKFLOW_FILE_BYTES", 512):
                errors = check_config.check_workflows_dir(wf)
            self.assertEqual(len(errors), 1, errors)
            self.assertIn("big.yml", errors[0])
            self.assertIn("too large", errors[0])

    def test_exact_cap_workflow_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            wf = Path(tmp) / "workflows"
            wf.mkdir()
            valid = "name: x\non:\n  workflow_dispatch:\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
            (wf / "ok.yml").write_text(valid, encoding="utf-8")
            with mock.patch.object(
                check_config, "MAX_WORKFLOW_FILE_BYTES", len(valid.encode("utf-8"))
            ):
                self.assertEqual(check_config.check_workflows_dir(wf), [])

    def test_growth_past_cap_after_stat_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            wf = Path(tmp) / "workflows"
            wf.mkdir()
            valid = "name: x\non:\n  workflow_dispatch:\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
            path = wf / "grow.yml"
            path.write_text(valid, encoding="utf-8")
            with mock.patch.object(
                check_config, "MAX_WORKFLOW_FILE_BYTES", len(valid.encode("utf-8")) - 1
            ), mock.patch.object(Path, "stat", _small_stat(path, 1)):
                errors = check_config.check_workflows_dir(wf)
            self.assertEqual(len(errors), 1, errors)
            self.assertIn("grow.yml", errors[0])
            self.assertIn("too large", errors[0])

    def test_symlink_workflow_is_rejected_not_followed(self) -> None:
        # workflow-файлы приходят из checkout/PR: симлинк не легитимен,
        # ошибка идёт существующим путём сайта (check_workflows_dir -> errors).
        with tempfile.TemporaryDirectory() as tmp:
            wf = Path(tmp) / "workflows"
            wf.mkdir()
            valid = "name: x\non:\n  workflow_dispatch:\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
            outside = Path(tmp) / "outside.yml"
            outside.write_text(valid, encoding="utf-8")
            (wf / "link.yml").symlink_to(outside)
            errors = check_config.check_workflows_dir(wf)
            self.assertEqual(len(errors), 1, errors)
            self.assertIn("link.yml", errors[0])
            self.assertIn("symlink", errors[0])

    def test_symlink_toctou_workflow_rejected_by_o_nofollow(self) -> None:
        # Мутант O_NOFOLLOW->0 выживал бы: при обойдённом lstat-чеке open
        # пошёл бы по симлинку и прочитал внешний файл. Только O_NOFOLLOW
        # даёт ELOOP.
        with tempfile.TemporaryDirectory() as tmp:
            wf = Path(tmp) / "workflows"
            wf.mkdir()
            valid = "name: x\non:\n  workflow_dispatch:\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
            outside = Path(tmp) / "outside.yml"
            outside.write_text(valid, encoding="utf-8")
            path = wf / "link.yml"
            path.symlink_to(outside)
            real_lstat, real_stat = Path.lstat, Path.stat

            def fake_lstat(self, *a, **kw):
                if self == path:
                    return real_lstat(outside)
                return real_lstat(self, *a, **kw)

            def fake_stat(self, *a, **kw):
                if self == path:
                    return real_stat(outside)
                return real_stat(self, *a, **kw)

            with mock.patch.object(Path, "lstat", fake_lstat), \
                    mock.patch.object(Path, "stat", fake_stat):
                errors = check_config.check_workflows_dir(wf)
            self.assertEqual(len(errors), 1, errors)
            self.assertIn("Too many levels of symbolic links", errors[0])


class PrepareCapTest(unittest.TestCase):
    def test_caps_are_documented_constants(self):
        self.assertEqual(prepare.MAX_META_BYTES, 4 * 1024 * 1024)
        self.assertEqual(prepare.MAX_PATCH_BYTES, 16 * 1024 * 1024)

    def test_oversized_meta_is_harness_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp)
            raw = '{"target": "sandbox", "pad": "' + "a" * 2048 + '"}'
            (artifact / "meta.json").write_text(raw, encoding="utf-8")
            with mock.patch.object(prepare, "MAX_META_BYTES", 1024):
                with self.assertRaises(HarnessError) as caught:
                    prepare.load_meta(artifact)
            self.assertIn("too large", str(caught.exception))

    def test_exact_cap_meta_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp)
            raw = '{"target": "sandbox"}'
            (artifact / "meta.json").write_text(raw, encoding="utf-8")
            with mock.patch.object(prepare, "MAX_META_BYTES", len(raw.encode("utf-8"))):
                self.assertEqual(prepare.load_meta(artifact), {"target": "sandbox"})

    def test_growth_past_cap_meta_after_stat_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp)
            raw = '{"target": "sandbox"}'
            path = artifact / "meta.json"
            path.write_text(raw, encoding="utf-8")
            with mock.patch.object(
                prepare, "MAX_META_BYTES", len(raw.encode("utf-8")) - 1
            ), mock.patch.object(Path, "stat", _small_stat(path, 1)):
                with self.assertRaises(HarnessError) as caught:
                    prepare.load_meta(artifact)
            self.assertIn("too large", str(caught.exception))

    def test_oversized_patch_is_harness_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp)
            (artifact / "patch.diff").write_text("diff\n" * 512, encoding="utf-8")
            with mock.patch.object(prepare, "MAX_PATCH_BYTES", 1024):
                with self.assertRaises(HarnessError) as caught:
                    prepare.load_patch(artifact)
            self.assertIn("patch too large", str(caught.exception))

    def test_exact_cap_patch_is_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp)
            content = "diff\n" * 512
            (artifact / "patch.diff").write_text(content, encoding="utf-8")
            with mock.patch.object(prepare, "MAX_PATCH_BYTES", len(content.encode("utf-8"))):
                self.assertEqual(prepare.load_patch(artifact).name, "patch.diff")

    def test_empty_patch_still_not_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp)
            (artifact / "patch.diff").write_text("", encoding="utf-8")
            with self.assertRaises(HarnessError) as caught:
                prepare.load_patch(artifact)
            self.assertIn("patch not found", str(caught.exception))

    def test_fallback_patch_name_checked_against_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp)
            (artifact / "patch").write_text("diff\n" * 512, encoding="utf-8")
            with mock.patch.object(prepare, "MAX_PATCH_BYTES", 1024):
                with self.assertRaises(HarnessError) as caught:
                    prepare.load_patch(artifact)
            self.assertIn("patch too large", str(caught.exception))
            self.assertIn("patch", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
