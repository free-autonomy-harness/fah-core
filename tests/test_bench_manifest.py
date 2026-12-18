from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in __import__("sys").path:
    __import__("sys").path.insert(0, str(ROOT))

from scripts.bench_manifest import (  # noqa: E402
    BenchManifestError,
    load_bench_manifest,
    validate_bench_manifest,
)


def valid_manifest() -> dict:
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
            {"task_id": "task-b", "file": "tasks/task-b.json", "pin": {"sha256": "b" * 64, "k": 1}},
        ],
    }


class ValidateBenchManifestTest(unittest.TestCase):
    def test_valid_passes(self) -> None:
        result = validate_bench_manifest(valid_manifest())
        self.assertEqual(result["bench_id"], "bench-001")
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["base_sha"], "a" * 40)
        self.assertEqual(result["model"], {"name": "nemotron"})
        self.assertEqual(result["seed"], 42)
        self.assertEqual(result["lab_dir"], ".harness-state/labs/bench-001")
        self.assertEqual(result["verify"], {"command": "python scripts/verify.py"})
        self.assertEqual(len(result["tasks"]), 2)
        self.assertEqual(result["tasks"][1]["pin"], {"sha256": "b" * 64, "k": 1})

    def test_missing_required_top_keys(self) -> None:
        base = valid_manifest()
        for key in (
            "bench_id",
            "schema_version",
            "base_sha",
            "model",
            "seed",
            "lab_dir",
            "verify",
            "tasks",
        ):
            with self.subTest(key=key):
                bad = dict(base)
                del bad[key]
                with self.assertRaises(BenchManifestError) as ctx:
                    validate_bench_manifest(bad)
                self.assertIn(key, str(ctx.exception))

    def test_unknown_top_key_rejected(self) -> None:
        bad = valid_manifest()
        bad["extra"] = 1
        with self.assertRaises(BenchManifestError) as ctx:
            validate_bench_manifest(bad)
        self.assertIn("extra", str(ctx.exception))

    def test_bench_id_pattern(self) -> None:
        for bad_id in ("", "Abench", "bench id", "bench!"):
            with self.subTest(bad_id=bad_id):
                m = valid_manifest()
                m["bench_id"] = bad_id
                with self.assertRaises(BenchManifestError):
                    validate_bench_manifest(m)

    def test_schema_version_only_one(self) -> None:
        for bad_ver in (0, 2, "1", True):
            with self.subTest(bad_ver=bad_ver):
                m = valid_manifest()
                m["schema_version"] = bad_ver
                with self.assertRaises(BenchManifestError):
                    validate_bench_manifest(m)

    def test_base_sha_must_be_40_hex(self) -> None:
        for bad_sha in ("", "a" * 39, "a" * 41, "g" * 40):
            with self.subTest(bad_sha=bad_sha):
                m = valid_manifest()
                m["base_sha"] = bad_sha
                with self.assertRaises(BenchManifestError):
                    validate_bench_manifest(m)
        # верхний регистр A-F допустим
        m = valid_manifest()
        m["base_sha"] = "A" * 40
        validate_bench_manifest(m)

    def test_model_name_required_and_no_extra_keys(self) -> None:
        m = valid_manifest()
        m["model"] = {}
        with self.assertRaises(BenchManifestError):
            validate_bench_manifest(m)
        m["model"] = {"name": "nemotron", "version": 2}
        with self.assertRaises(BenchManifestError):
            validate_bench_manifest(m)
        m["model"] = {"name": 123}
        with self.assertRaises(BenchManifestError):
            validate_bench_manifest(m)

    def test_seed_int_not_bool(self) -> None:
        for bad_seed in ("42", 3.14, True, None, -1):
            with self.subTest(bad_seed=bad_seed):
                m = valid_manifest()
                m["seed"] = bad_seed
                with self.assertRaises(BenchManifestError):
                    validate_bench_manifest(m)
        # ноль допустим
        m = valid_manifest()
        m["seed"] = 0
        validate_bench_manifest(m)

    def test_lab_dir_only_under_harness_state(self) -> None:
        for bad_dir in ("harness-state/x", ".harness-state", ".harness-state/../x",
                        "/abs/.harness-state/x", "./.harness-state/x", "..\\x",
                        ".harness-state/x\\y", ".harness-state/x/", ""):
            with self.subTest(bad_dir=bad_dir):
                m = valid_manifest()
                m["lab_dir"] = bad_dir
                with self.assertRaises(BenchManifestError):
                    validate_bench_manifest(m)
        # валидные варианты
        for good_dir in (".harness-state/x", ".harness-state/a/b/c"):
            m = valid_manifest()
            m["lab_dir"] = good_dir
            validate_bench_manifest(m)  # не должно падать

    def test_verify_command_required_and_no_extra_keys(self) -> None:
        m = valid_manifest()
        m["verify"] = {}
        with self.assertRaises(BenchManifestError):
            validate_bench_manifest(m)
        m["verify"] = {"command": "run", "extra": 1}
        with self.assertRaises(BenchManifestError):
            validate_bench_manifest(m)
        m["verify"] = {"command": ""}
        with self.assertRaises(BenchManifestError):
            validate_bench_manifest(m)

    def test_tasks_required_and_not_empty(self) -> None:
        m = valid_manifest()
        m["tasks"] = "not-a-list"
        with self.assertRaises(BenchManifestError):
            validate_bench_manifest(m)
        m["tasks"] = []
        with self.assertRaises(BenchManifestError):
            validate_bench_manifest(m)

    def test_task_task_id_and_file_required(self) -> None:
        for missing in ("task_id", "file"):
            with self.subTest(missing=missing):
                m = valid_manifest()
                del m["tasks"][0][missing]
                with self.assertRaises(BenchManifestError) as ctx:
                    validate_bench_manifest(m)
                self.assertIn(missing, str(ctx.exception))

    def test_task_id_unique(self) -> None:
        m = valid_manifest()
        m["tasks"][1]["task_id"] = "task-a"
        with self.assertRaises(BenchManifestError) as ctx:
            validate_bench_manifest(m)
        self.assertIn("дубликат task_id", str(ctx.exception))

    def test_task_file_no_traversal(self) -> None:
        for bad_file in ("../x", "./x", "x\\y", "", "..\\x", "/abs/x"):
            with self.subTest(bad_file=bad_file):
                m = valid_manifest()
                m["tasks"][0]["file"] = bad_file
                with self.assertRaises(BenchManifestError):
                    validate_bench_manifest(m)

    def test_task_id_pattern(self) -> None:
        m = valid_manifest()
        m["tasks"][0]["task_id"] = "Bad Id"
        with self.assertRaises(BenchManifestError):
            validate_bench_manifest(m)

    def test_pin_sha256_and_k(self) -> None:
        m = valid_manifest()
        # k != 1
        m["tasks"][0]["pin"] = {"sha256": "c" * 64, "k": 2}
        with self.assertRaises(BenchManifestError) as ctx:
            validate_bench_manifest(m)
        self.assertIn("k", str(ctx.exception))
        # k missing
        m["tasks"][0]["pin"] = {"sha256": "c" * 64}
        with self.assertRaises(BenchManifestError):
            validate_bench_manifest(m)
        # sha256 missing
        m["tasks"][0]["pin"] = {"k": 1}
        with self.assertRaises(BenchManifestError):
            validate_bench_manifest(m)
        # sha256 wrong length / not hex
        m["tasks"][0]["pin"] = {"sha256": "c" * 63, "k": 1}
        with self.assertRaises(BenchManifestError):
            validate_bench_manifest(m)
        m["tasks"][0]["pin"] = {"sha256": "g" * 64, "k": 1}
        with self.assertRaises(BenchManifestError):
            validate_bench_manifest(m)
        # pin extra key rejected
        m["tasks"][0]["pin"] = {"sha256": "c" * 64, "k": 1, "extra": 1}
        with self.assertRaises(BenchManifestError):
            validate_bench_manifest(m)

    def test_task_unknown_key_rejected(self) -> None:
        m = valid_manifest()
        m["tasks"][0]["priority"] = 1
        with self.assertRaises(BenchManifestError) as ctx:
            validate_bench_manifest(m)
        self.assertIn("priority", str(ctx.exception))

    def test_pin_explicit_null_rejected(self) -> None:
        # fail-closed: явный null в pin — нарушение типа, а не «нет пина»;
        # молчаливое схлопывание null -> отсутствие пина делает пин неявным.
        m = valid_manifest()
        m["tasks"][0]["pin"] = None
        with self.assertRaises(BenchManifestError) as ctx:
            validate_bench_manifest(m)
        self.assertIn("pin", str(ctx.exception))

    def test_deep_nesting_rejected_as_manifest_error(self) -> None:
        # Bomb из вложенных массивов: RecursionError -> BenchManifestError.
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            fh.write("[" * 100000)
            tmp = fh.name
        try:
            with self.assertRaises(BenchManifestError):
                load_bench_manifest(tmp)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def test_top_level_must_be_dict(self) -> None:
        with self.assertRaises(BenchManifestError):
            validate_bench_manifest(["not", "a", "dict"])
        with self.assertRaises(BenchManifestError):
            validate_bench_manifest("string")

    def test_duplicate_json_keys_rejected(self) -> None:
        text = '{"bench_id":"x","bench_id":"y","schema_version":1,"base_sha":"' + "a" * 40 + '","model":{"name":"m"},"seed":1,"lab_dir":".harness-state/x","verify":{"command":"c"},"tasks":[{"task_id":"t","file":"f"}]}'
        # пишем во временный файл и грузим через load_bench_manifest
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            fh.write(text)
            tmp = fh.name
        try:
            with self.assertRaises(BenchManifestError) as ctx:
                load_bench_manifest(tmp)
            self.assertIn("дубликат JSON-ключа", str(ctx.exception))
        finally:
            Path(tmp).unlink(missing_ok=True)

    def test_invalid_json_rejected(self) -> None:
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            fh.write("{not valid json")
            tmp = fh.name
        try:
            with self.assertRaises(BenchManifestError):
                load_bench_manifest(tmp)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def test_missing_file_rejected(self) -> None:
        with self.assertRaises(BenchManifestError):
            load_bench_manifest("/nonexistent/path/bench.json")


if __name__ == "__main__":
    unittest.main()
