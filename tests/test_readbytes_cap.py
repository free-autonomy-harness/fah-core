"""Кап размера для bench_manifest.py и module_manifest.py.

Внешний манифест читается через stat + read(limit+1): гигантский файл
отвергается до open/read, гонка роста после stat ловится чтением не больше
limit+1 байт, файл ровно в лимит проходит, нормализация байт-в-байт
совпадает с прежней (read_bytes).
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import bench_manifest, module_manifest  # noqa: E402
from scripts.bench_manifest import (  # noqa: E402
    BenchManifestError,
    load_bench_manifest,
)
from scripts.module_manifest import (  # noqa: E402
    ModuleManifestError,
    load_module_manifest,
)


def _bench_payload() -> dict:
    return {
        "bench_id": "bench-001",
        "schema_version": 1,
        "base_sha": "a" * 40,
        "model": {"name": "nemotron"},
        "seed": 42,
        "lab_dir": ".harness-state/labs/bench-001",
        "verify": {"command": "python scripts/verify.py"},
        "tasks": [
            {"task_id": "task-a", "file": "tasks/task-a.json"},
            {
                "task_id": "task-b",
                "file": "tasks/task-b.json",
                "pin": {"sha256": "b" * 64, "k": 1},
            },
        ],
    }


VALID_MODULE_YAML = """\
name: fah-connection
kind: connector
entrypoint: bus.py
subscribe:
  - issue.opened
  - telegram.*
publish:
  - connection.event
required_secrets:
  - TELEGRAM_BOT_TOKEN
healthcheck: python3 bus.py --healthcheck
"""

VALID_MODULE_NORMALIZED = {
    "name": "fah-connection",
    "kind": "connector",
    "entrypoint": "bus.py",
    "enabled": True,
    "subscribe": ["issue.opened", "telegram.*"],
    "publish": ["connection.event"],
    "required_secrets": ["TELEGRAM_BOT_TOKEN"],
    "healthcheck": {"type": "command", "command": "python3 bus.py --healthcheck"},
}


class _ReadSpy:
    """Обёртка file-объекта: пишет аргументы read(n) в журнал."""

    def __init__(self, fh, calls: list[int]):
        self._fh = fh
        self._calls = calls

    def read(self, size: int = -1) -> bytes:
        self._calls.append(size)
        return self._fh.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._fh.close()
        return False

    def close(self) -> None:
        self._fh.close()


def _spy_open(calls: list[int]):
    # Чтение идёт через os.open + os.fdopen (lstat + O_NOFOLLOW + fstat):
    # оборачиваем fdopen, чтобы видеть аргументы read(n).
    real_fdopen = os.fdopen

    def fake_fdopen(fd, *args, **kwargs):
        fh = real_fdopen(fd, *args, **kwargs)
        return _ReadSpy(fh, calls)

    return fake_fdopen


def _forbid_read_bytes():
    def boom(*args, **kwargs):
        raise AssertionError("Path.read_bytes() не должен вызываться")

    return boom


def _fake_stat_size(path: Path, fake_size: int):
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


class BenchManifestReadCapTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_oversized_rejected_without_full_read(self) -> None:
        path = self.tmp / "bench.json"
        payload = json.dumps(_bench_payload(), ensure_ascii=False).encode("utf-8")
        # Файл больше капа: добавляем пробелы-паддинг.
        oversized = payload + b" " * (bench_manifest.MAX_BENCH_MANIFEST_BYTES + 100)
        path.write_bytes(oversized)
        calls: list[int] = []
        with mock.patch.object(Path, "read_bytes", _forbid_read_bytes()), \
                mock.patch.object(os, "fdopen", _spy_open(calls)):
            with self.assertRaises(BenchManifestError) as ctx:
                load_bench_manifest(path)
        self.assertIn("файл слишком большой", str(ctx.exception))
        # stat отсекает до open/read: ни одного чтения.
        self.assertEqual(calls, [])

    def test_growth_past_cap_after_stat_is_capped(self) -> None:
        path = self.tmp / "bench.json"
        payload = json.dumps(_bench_payload(), ensure_ascii=False).encode("utf-8")
        path.write_bytes(payload + b" " * 100)
        calls: list[int] = []
        limit = len(payload) + 10
        with mock.patch.object(bench_manifest, "MAX_BENCH_MANIFEST_BYTES", limit), \
                mock.patch.object(Path, "read_bytes", _forbid_read_bytes()), \
                mock.patch.object(os, "fdopen", _spy_open(calls)), \
                mock.patch.object(Path, "stat", _fake_stat_size(path, len(payload))):
            with self.assertRaises(BenchManifestError) as ctx:
                load_bench_manifest(path)
        self.assertIn("файл слишком большой", str(ctx.exception))
        self.assertEqual(calls, [limit + 1])

    def test_exact_cap_passes_and_normalizes(self) -> None:
        path = self.tmp / "bench.json"
        payload = json.dumps(_bench_payload(), ensure_ascii=False).encode("utf-8")
        path.write_bytes(payload)
        with mock.patch.object(
            bench_manifest, "MAX_BENCH_MANIFEST_BYTES", len(payload)
        ), mock.patch.object(Path, "read_bytes", _forbid_read_bytes()):
            result = load_bench_manifest(path)
        self.assertEqual(result, _bench_payload())

    def test_over_cap_by_one_rejected(self) -> None:
        path = self.tmp / "bench.json"
        payload = json.dumps(_bench_payload(), ensure_ascii=False).encode("utf-8")
        path.write_bytes(payload)
        calls: list[int] = []
        with mock.patch.object(
            bench_manifest, "MAX_BENCH_MANIFEST_BYTES", len(payload) - 1
        ), mock.patch.object(Path, "read_bytes", _forbid_read_bytes()), \
                mock.patch.object(os, "fdopen", _spy_open(calls)):
            with self.assertRaises(BenchManifestError):
                load_bench_manifest(path)
        self.assertEqual(calls, [])

    def test_symlink_bench_manifest_is_rejected(self) -> None:
        # bench.json приходит из checkout/PR: симлинк не легитимен,
        # fail-closed в существующей форме ошибки чтения.
        outside = self.tmp / "outside.json"
        outside.write_text(
            json.dumps(_bench_payload(), ensure_ascii=False), encoding="utf-8"
        )
        link = self.tmp / "bench.json"
        link.symlink_to(outside)
        with self.assertRaises(BenchManifestError) as ctx:
            load_bench_manifest(link)
        self.assertIn("не читается", str(ctx.exception))
        self.assertIn("symlink", str(ctx.exception))

    def test_symlink_toctou_bench_manifest_rejected_by_o_nofollow(self) -> None:
        # Мутант O_NOFOLLOW->0 выживал бы: при обойдённом lstat-чеке open
        # пошёл бы по симлинку и прочитал внешний файл. Только O_NOFOLLOW
        # даёт ELOOP.
        outside = self.tmp / "outside.json"
        outside.write_text(
            json.dumps(_bench_payload(), ensure_ascii=False), encoding="utf-8"
        )
        link = self.tmp / "bench.json"
        link.symlink_to(outside)
        with mock.patch.object(
            bench_manifest.Path, "lstat", return_value=os.lstat(outside)
        ), mock.patch.object(
            bench_manifest.Path, "stat", return_value=os.stat(outside)
        ):
            with self.assertRaises(BenchManifestError) as ctx:
                load_bench_manifest(link)
        self.assertIn("не читается", str(ctx.exception))
        self.assertIn("Too many levels of symbolic links", str(ctx.exception))


class ModuleManifestReadCapTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        (self.tmp / "bus.py").write_text("# stub\n", encoding="utf-8")

    def _path(self) -> Path:
        path = self.tmp / "module.yml"
        path.write_text(VALID_MODULE_YAML, encoding="utf-8")
        return path

    def test_oversized_rejected_without_full_read(self) -> None:
        path = self.tmp / "module.yml"
        raw = VALID_MODULE_YAML.encode("utf-8")
        oversized = raw + b"# " + b"x" * (module_manifest.MAX_MANIFEST_BYTES + 100) + b"\n"
        path.write_bytes(oversized)
        calls: list[int] = []
        with mock.patch.object(Path, "read_bytes", _forbid_read_bytes()), \
                mock.patch.object(os, "fdopen", _spy_open(calls)):
            with self.assertRaises(ModuleManifestError) as ctx:
                load_module_manifest(path)
        self.assertIn("файл слишком большой", str(ctx.exception))
        self.assertEqual(calls, [])

    def test_growth_past_cap_after_stat_is_capped(self) -> None:
        path = self.tmp / "module.yml"
        raw = VALID_MODULE_YAML.encode("utf-8")
        path.write_bytes(raw + b"# " + b"x" * 100 + b"\n")
        calls: list[int] = []
        limit = len(raw) + 10
        with mock.patch.object(module_manifest, "MAX_MANIFEST_BYTES", limit), \
                mock.patch.object(Path, "read_bytes", _forbid_read_bytes()), \
                mock.patch.object(os, "fdopen", _spy_open(calls)), \
                mock.patch.object(Path, "stat", _fake_stat_size(path, len(raw))):
            with self.assertRaises(ModuleManifestError) as ctx:
                load_module_manifest(path)
        self.assertIn("файл слишком большой", str(ctx.exception))
        self.assertEqual(calls, [limit + 1])

    def test_exact_cap_passes_and_normalizes(self) -> None:
        path = self._path()
        size = len(VALID_MODULE_YAML.encode("utf-8"))
        with mock.patch.object(
            module_manifest, "MAX_MANIFEST_BYTES", size
        ), mock.patch.object(Path, "read_bytes", _forbid_read_bytes()):
            result = load_module_manifest(path)
        self.assertEqual(result, VALID_MODULE_NORMALIZED)

    def test_over_cap_by_one_rejected(self) -> None:
        path = self._path()
        size = len(VALID_MODULE_YAML.encode("utf-8"))
        calls: list[int] = []
        with mock.patch.object(
            module_manifest, "MAX_MANIFEST_BYTES", size - 1
        ), mock.patch.object(Path, "read_bytes", _forbid_read_bytes()), \
                mock.patch.object(os, "fdopen", _spy_open(calls)):
            with self.assertRaises(ModuleManifestError):
                load_module_manifest(path)
        self.assertEqual(calls, [])

    def test_symlink_module_manifest_and_registry_rejected(self) -> None:
        # module.yml и modules.json приходят из checkout/registry: симлинк
        # не легитимен, fail-closed в существующей форме ошибки чтения.
        outside_yml = self.tmp / "outside.yml"
        outside_yml.write_text(VALID_MODULE_YAML, encoding="utf-8")
        link_yml = self.tmp / "link.yml"
        link_yml.symlink_to(outside_yml)
        with self.assertRaises(ModuleManifestError) as ctx:
            load_module_manifest(link_yml)
        self.assertIn("не читается", str(ctx.exception))
        self.assertIn("symlink", str(ctx.exception))
        outside_json = self.tmp / "outside.json"
        outside_json.write_text(
            json.dumps({"version": 1, "modules": []}), encoding="utf-8"
        )
        link_json = self.tmp / "link.json"
        link_json.symlink_to(outside_json)
        with self.assertRaises(ModuleManifestError) as ctx:
            module_manifest.validate_modules_registry(link_json)
        self.assertIn("не читается", str(ctx.exception))
        self.assertIn("symlink", str(ctx.exception))

    def test_symlink_toctou_module_manifest_rejected_by_o_nofollow(self) -> None:
        outside = self.tmp / "outside.yml"
        outside.write_text(VALID_MODULE_YAML, encoding="utf-8")
        link = self.tmp / "module.yml"
        link.symlink_to(outside)
        with mock.patch.object(
            module_manifest.Path, "lstat", return_value=os.lstat(outside)
        ), mock.patch.object(
            module_manifest.Path, "stat", return_value=os.stat(outside)
        ):
            with self.assertRaises(ModuleManifestError) as ctx:
                load_module_manifest(link)
        self.assertIn("не читается", str(ctx.exception))
        self.assertIn("Too many levels of symbolic links", str(ctx.exception))

    def test_registry_oversized_rejected_without_full_read(self) -> None:
        path = self.tmp / "modules.json"
        raw = json.dumps({"version": 1, "modules": []}).encode("utf-8")
        path.write_bytes(raw + b" " * (module_manifest.MAX_REGISTRY_BYTES + 10))
        calls: list[int] = []
        with mock.patch.object(Path, "read_bytes", _forbid_read_bytes()), \
                mock.patch.object(os, "fdopen", _spy_open(calls)):
            with self.assertRaises(ModuleManifestError) as ctx:
                module_manifest.validate_modules_registry(path)
        self.assertIn("файл слишком большой", str(ctx.exception))
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
