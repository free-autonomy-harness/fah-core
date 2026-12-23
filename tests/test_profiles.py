"""Профили verify: static-site против node-app (план P4.5).

Живой баг (владелец, 2026-12-08): один профиль `node-vite` на все target'ы —
статическому сайту (`fain`) приходилось держать npm-сборку, хотя
node-зависимостей у него нет. Профили разведены: `static-site` (структура и
ссылки, без `npm ci`) и `node-app` (полный node-vite набор). Неизвестный
профиль = ошибка, а не «всё зелёное».
"""
from __future__ import annotations

import codecs
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from publish.pr import attempts_count, pr_body, refresh_pr_body
from scripts.common import HarnessError, TARGETS_DIR, load_target
from verify.profiles import (
    APP,
    BOT,
    MAX_TIMEOUT_SECONDS,
    NODE_APP,
    PYTHON,
    SITE,
    STATIC_SITE,
    detect_mode,
    detect_profile,
    expand_profiles,
    manifest_mode,
    manifest_profiles,
    mode_checks,
    node_app_checks,
    normalize_mode,
    normalize_profile,
    profile_checks,
    python_checks,
    bot_checks,
)


class FakeAPI:
    def __init__(self):
        self.calls = []

    def update_pull(self, repo, number, **fields):
        self.calls.append((repo, number, fields))


class ProfilesAndMetadataTest(unittest.TestCase):
    def package(self, root: Path) -> None:
        (root / "package.json").write_text(json.dumps({
            "scripts": {"typecheck": "tsc", "test:coverage": "vitest", "build": "vite build"},
            "devDependencies": {"vite": "1"},
        }))
        (root / "package-lock.json").write_text("{}")

    def static_site(self, root: Path) -> None:
        """fain-подобный сайт: package.json без зависимостей, сборка на node."""
        (root / "package.json").write_text(json.dumps({
            "name": "fain",
            "scripts": {
                "typecheck": "node --check js/main.js",
                "test": "node --test test/",
                "build": "node scripts/build.mjs",
            },
        }))
        (root / "package-lock.json").write_text("{}")
        (root / "index.html").write_text(
            "<!DOCTYPE html><html><head><title>fain</title></head>"
            "<body><script src=\"./js/main.js\"></script></body></html>"
        )

    def test_node_profile_uses_package_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.package(root)
            checks = node_app_checks(root, {})
            self.assertEqual(
                [item["name"] for item in checks],
                ["node-app:npm-ci", "node-app:typecheck", "node-app:unit-coverage", "node-app:build"],
            )
            (root / "package-lock.json").unlink()
            failed = node_app_checks(root, {})[0]
            self.assertTrue(failed["fail_guard"])
            self.assertIn("exit 1", failed["run"])

    def test_node_test_runner_has_no_coverage_flag_fallback(self) -> None:
        """node --test не понимает --coverage: нужен понятный fail-closed."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(json.dumps({
                "scripts": {
                    "typecheck": "tsc --noEmit",
                    "test": "node --test",
                    "build": "vite build",
                },
                "devDependencies": {"vite": "1"},
            }))
            (root / "package-lock.json").write_text("{}")
            checks = node_app_checks(root, {})
            coverage = next(item for item in checks if item["name"] == "node-app:unit-coverage")
            self.assertTrue(coverage["fail_guard"])
            self.assertIn("no unit coverage", coverage["run"])
            self.assertNotIn("npm run test -- --coverage", coverage["run"])

    def test_vitest_and_jest_test_runners_get_coverage_flag(self) -> None:
        for test_script in ("vitest run", "jest --runInBand"):
            with self.subTest(test_script=test_script):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    (root / "package.json").write_text(json.dumps({
                        "scripts": {
                            "typecheck": "tsc --noEmit",
                            "test": test_script,
                            "build": "vite build",
                        },
                        "devDependencies": {"vite": "1"},
                    }))
                    (root / "package-lock.json").write_text("{}")
                    checks = node_app_checks(root, {})
                    coverage = next(item for item in checks if item["name"] == "node-app:unit-coverage")
                    self.assertNotIn("fail_guard", coverage)
                    self.assertEqual(coverage["run"], "npm run test -- --coverage")

    def test_explicit_coverage_scripts_take_precedence(self) -> None:
        for script_name, expected in (
            ("test:coverage", "npm run test:coverage"),
            ("coverage", "npm run coverage"),
        ):
            with self.subTest(script_name=script_name):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    (root / "package.json").write_text(json.dumps({
                        "scripts": {
                            "typecheck": "tsc --noEmit",
                            "test": "node --test",
                            script_name: "vitest run --coverage",
                            "build": "vite build",
                        },
                        "devDependencies": {"vite": "1"},
                    }))
                    (root / "package-lock.json").write_text("{}")
                    checks = node_app_checks(root, {})
                    coverage = next(item for item in checks if item["name"] == "node-app:unit-coverage")
                    self.assertNotIn("fail_guard", coverage)
                    self.assertEqual(coverage["run"], expected)

    def test_legacy_node_vite_profile_is_still_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.package(root)
            self.assertEqual(normalize_profile("node-vite"), NODE_APP)
            legacy = profile_checks(root, "node-vite", {})
            current = profile_checks(root, NODE_APP, {})
            self.assertEqual(
                [item["name"] for item in legacy],
                [item["name"] for item in current],
            )

    def test_unknown_profile_is_error(self) -> None:
        with self.assertRaisesRegex(HarnessError, "unknown verification profile"):
            normalize_profile("react-app")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(HarnessError, "unknown verification profile"):
                profile_checks(Path(tmp), "react-app", {})

    def test_static_site_profile_does_not_require_npm_ci(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.static_site(root)
            checks = profile_checks(root, STATIC_SITE, {"strict": True})
            names = [item["name"] for item in checks]
            self.assertEqual(names, ["static-site:structure", "static-site:links"])
            for item in checks:
                self.assertNotIn("npm ci", item["run"])
                self.assertNotIn("npm run", item["run"])

    def test_detect_profile_picks_static_site_for_fain_like_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.static_site(root)
            self.assertEqual(detect_profile(root), STATIC_SITE)

    def test_detect_profile_picks_node_app_for_sandbox_like_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.package(root)
            self.assertEqual(detect_profile(root), NODE_APP)

    def test_expand_profiles_auto_detects_when_profile_not_declared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.static_site(root)
            checks = expand_profiles(root, {"verify": []})
            self.assertEqual(
                [item["name"] for item in checks],
                ["static-site:structure", "static-site:links"],
            )

    def test_expand_profiles_unknown_profile_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checks = expand_profiles(root, {"profile": "react-app"})
            self.assertTrue(checks)
            for item in checks:
                self.assertTrue(item["fail_guard"])
                self.assertIn("exit 1", item["run"])

    def test_declared_static_site_on_node_app_is_conflict(self) -> None:
        """Явный static-site на Vite-проекте тихо выключил бы npm ci."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.package(root)
            checks = expand_profiles(root, {"profile": STATIC_SITE})
            self.assertTrue(checks)
            for item in checks:
                self.assertTrue(item["fail_guard"])
                self.assertIn("declare profile node-app", item["run"])

    def test_declared_static_site_on_static_repo_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.static_site(root)
            checks = expand_profiles(root, {"profile": STATIC_SITE})
            self.assertEqual(
                [item["name"] for item in checks],
                ["static-site:structure", "static-site:links"],
            )
            for item in checks:
                self.assertNotIn("fail_guard", item)

    def test_manifest_profiles_merges_field_and_list(self) -> None:
        self.assertEqual(
            manifest_profiles({"profile": "node-app", "profiles": ["node-vite"]}),
            ["node-app", "node-vite"],
        )
        self.assertEqual(manifest_profiles({}), [])

    def test_manifest_profiles_normalizes_scalar_and_non_iterable(self) -> None:
        # Скаляр `profiles: static-site` не должен разбираться на символы,
        # а неитерируемое значение — ронять построение проверок трейсбеком.
        self.assertEqual(manifest_profiles({"profiles": "static-site"}), ["static-site"])
        self.assertEqual(manifest_profiles({"profiles": 5}), ["5"])
        self.assertEqual(manifest_profiles({"profiles": None}), [])

    def test_node_app_profile_rejects_non_mapping_dependencies(self) -> None:
        for field in ("dependencies", "devDependencies"):
            with self.subTest(field=field):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    (root / "package.json").write_text(
                        json.dumps({field: ["vite"], "scripts": {}}), encoding="utf-8"
                    )
                    checks = node_app_checks(root, {})
                    self.assertEqual([item["name"] for item in checks], ["node-app:package-json"])
                    self.assertTrue(checks[0]["fail_guard"])
                    self.assertIn(f"{field} must be a JSON object", checks[0]["run"])

    def test_detect_profile_rejects_non_mapping_dependencies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(
                json.dumps({"dependencies": []}), encoding="utf-8"
            )
            with self.assertRaisesRegex(HarnessError, "dependencies must be a JSON object"):
                detect_profile(root)

    def test_expand_profiles_bad_package_json_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(
                json.dumps({"dependencies": ["vite"]}), encoding="utf-8"
            )
            checks = expand_profiles(root, {})
            self.assertEqual([item["name"] for item in checks], ["mode:auto-detect"])
            self.assertTrue(checks[0]["fail_guard"])

    def _assert_package_bytes_fail_closed(self, root: Path, payload: bytes) -> None:
        """Битые байты package.json: везде HarnessError/fail_check, без трейсбека."""
        (root / "package.json").write_bytes(payload)
        with self.assertRaises(HarnessError):
            detect_profile(root)
        checks = node_app_checks(root, {})
        self.assertEqual([item["name"] for item in checks], ["node-app:package-json"])
        self.assertTrue(checks[0]["fail_guard"])
        expanded = expand_profiles(root, {})
        self.assertEqual([item["name"] for item in expanded], ["mode:auto-detect"])
        self.assertTrue(expanded[0]["fail_guard"])

    def test_bad_package_json_bytes_fail_closed_without_traceback(self) -> None:
        # Фаззинг PR #390: UnicodeDecodeError (BOM UTF-16/32, latin-1, битые
        # multibyte/overlong), ValueError лимита цифр int и RecursionError
        # глубокой вложенности не должны выходить трейсбеком мимо HarnessError.
        payloads = {
            "utf16le_bom": codecs.BOM_UTF16_LE + '{"dependencies": {}}'.encode("utf-16-le"),
            "utf16be_bom": codecs.BOM_UTF16_BE + '{"dependencies": {}}'.encode("utf-16-be"),
            "utf32le_bom": codecs.BOM_UTF32_LE + '{"dependencies": {}}'.encode("utf-32-le"),
            "latin1_byte": b'{"a": "\xff"}',
            "bad_continuation": b'{"a": "\xc3\x28"}',
            "truncated_multibyte": b'{"a": "\xe2\x82"}',
            "overlong_encoding": b'{"a": "\xc0\xaf"}',
            "deep_object_100k": b'{"a": ' * 100000 + b"1" + b"}" * 100000,
        }
        if sys.version_info >= (3, 11):
            # CPython >= 3.11 отвергает int-строки длиннее 4300 цифр.
            payloads["int_4301_digits"] = b'{"x": ' + b"1" * 4301 + b"}"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text("<html><body></body></html>", encoding="utf-8")
            for label, payload in payloads.items():
                with self.subTest(label=label):
                    self._assert_package_bytes_fail_closed(root, payload)

    def test_deeply_nested_package_json_message_is_stable(self) -> None:
        # Сообщение RecursionError содержит нестабильный объём стека, поэтому
        # наружу отдаётся стабильный текст.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_bytes(b"[" * 100000 + b"]" * 100000)
            with self.assertRaisesRegex(HarnessError, "nested too deeply"):
                detect_profile(root)
            checks = node_app_checks(root, {})
            self.assertEqual([item["name"] for item in checks], ["node-app:package-json"])
            self.assertIn("nested too deeply", checks[0]["run"])

    def test_unreadable_package_json_oserror_cases_stay_fail_closed(self) -> None:
        # OSError-кейсы (каталог, симлинк, chmod 000, отсутствие файла) не
        # должны регрессировать в трейсбек.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text("<html><body></body></html>", encoding="utf-8")
            pkg = root / "package.json"

            # Каталог вместо package.json.
            pkg.mkdir()
            checks = node_app_checks(root, {})
            self.assertEqual([item["name"] for item in checks], ["node-app:package-json"])
            self.assertTrue(checks[0]["fail_guard"])
            self.assertIn("not found", checks[0]["run"])
            pkg.rmdir()

            # Симлинк на /dev/null (не регулярный файл).
            if os.name == "posix":
                os.symlink("/dev/null", pkg)
                checks = node_app_checks(root, {})
                self.assertEqual([item["name"] for item in checks], ["node-app:package-json"])
                self.assertTrue(checks[0]["fail_guard"])
                pkg.unlink()

            # Нет файла вовсе.
            checks = node_app_checks(root, {})
            self.assertEqual([item["name"] for item in checks], ["node-app:package-json"])
            self.assertTrue(checks[0]["fail_guard"])

            # chmod 000: PermissionError (OSError) при чтении. Под root файл
            # всё равно читается, поэтому кейс только для непривилегированного.
            if os.name == "posix" and os.geteuid() != 0:
                pkg.write_text("{}", encoding="utf-8")
                pkg.chmod(0o000)
                try:
                    checks = node_app_checks(root, {})
                    expanded = expand_profiles(root, {})
                finally:
                    pkg.chmod(0o600)
                self.assertEqual([item["name"] for item in checks], ["node-app:package-json"])
                self.assertTrue(checks[0]["fail_guard"])
                self.assertIn("invalid package.json", checks[0]["run"])
                self.assertEqual([item["name"] for item in expanded], ["mode:auto-detect"])
                self.assertTrue(expanded[0]["fail_guard"])

    def test_expand_profiles_non_iterable_profiles_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            checks = expand_profiles(Path(tmp), {"profiles": 5})
            self.assertEqual([item["name"] for item in checks], ["mode:unknown"])
            self.assertTrue(checks[0]["fail_guard"])

    def test_expand_profiles_non_mapping_options_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifests = (
                {"profile": "static-site", "profile_options": {"site": "x"}},
                {"profile": "static-site", "profile_options": [1]},
            )
            for manifest in manifests:
                with self.subTest(manifest=manifest):
                    checks = expand_profiles(root, manifest)
                    self.assertEqual(len(checks), 1)
                    self.assertTrue(checks[0]["fail_guard"])

    def test_expand_profiles_invalid_timeouts_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text("<html><body></body></html>", encoding="utf-8")
            for timeouts in (
                "abc",
                {"structure": "abc"},
                {"structure": 0},
                {"structure": -5},
                {"structure": float("inf")},
                {"structure": float("-inf")},
                {"structure": float("nan")},
                {"structure": True},
                {"structure": None},
                # Огромный int: subprocess.run упал бы OverflowError'ом.
                {"structure": 10**400},
                # Выше предела job-таймаута CI.
                {"structure": MAX_TIMEOUT_SECONDS + 1},
            ):
                with self.subTest(timeouts=timeouts):
                    checks = expand_profiles(
                        root,
                        {
                            "profile": "static-site",
                            "profile_options": {"site": {"timeouts": timeouts}},
                        },
                    )
                    self.assertEqual(len(checks), 1)
                    self.assertTrue(checks[0]["fail_guard"])
                    self.assertIn("timeout", checks[0]["run"])

    def test_expand_profiles_valid_timeouts_are_applied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text("<html><body></body></html>", encoding="utf-8")
            checks = expand_profiles(
                root,
                {
                    "profile": "static-site",
                    "profile_options": {"site": {"timeouts": {"structure": 10}}},
                },
            )
            by_name = {item["name"]: item for item in checks}
            self.assertEqual(by_name["static-site:structure"]["timeout_seconds"], 10)
            self.assertEqual(by_name["static-site:links"]["timeout_seconds"], 120)

    def test_expand_profiles_max_timeout_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text("<html><body></body></html>", encoding="utf-8")
            checks = expand_profiles(
                root,
                {
                    "profile": "static-site",
                    "profile_options": {
                        "site": {"timeouts": {"structure": MAX_TIMEOUT_SECONDS}}
                    },
                },
            )
            by_name = {item["name"]: item for item in checks}
            self.assertEqual(
                by_name["static-site:structure"]["timeout_seconds"], MAX_TIMEOUT_SECONDS
            )
            self.assertNotIn("fail_guard", by_name["static-site:structure"])

    def test_expand_profiles_explicit_static_site_with_broken_package_json_fails_closed(
        self,
    ) -> None:
        # profile_conflict зовёт detect_profile: нечитаемый package.json бросает
        # HarnessError и должен стать падающей проверкой, а не трейсбеком.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text("<html><body></body></html>", encoding="utf-8")
            (root / "package.json").write_text(
                json.dumps({"dependencies": ["vite"]}), encoding="utf-8"
            )
            checks = expand_profiles(root, {"profile": STATIC_SITE})
            self.assertEqual(len(checks), 1)
            self.assertTrue(checks[0]["fail_guard"])
            self.assertIn("dependencies must be a JSON object", checks[0]["run"])

    def test_pr_body_and_refresh_have_current_iteration(self) -> None:
        body = pr_body(
            issue_repo="o/fah-core",
            issue=10,
            target="sandbox",
            route="mistral-large-4-nvidia",
            model="mistralai/mistral-large-4-1t-a52b",
            attempts=2,
            base_sha="base",
            head="head",
        )
        self.assertIn("https://github.com/o/fah-core/issues/10", body)
        self.assertIn("mistral-large-4-nvidia", body)
        self.assertIn("Head SHA: `head`", body)
        api = FakeAPI()
        self.assertTrue(refresh_pr_body(api, "o/target", {"number": 8}, body))
        self.assertEqual(api.calls[0][2]["body"], body)

    def test_attempts_exclude_preflight(self) -> None:
        self.assertEqual(attempts_count({"attempts": [
            {"kind": "preflight"},
            {"kind": "route"},
            {"route": "legacy"},
        ]}), 2)

    def test_attempts_count_of_non_list_is_zero(self) -> None:
        # meta.json внешний: скаляр/объект в attempts не должен падать.
        for raw in ("route", 3, {"kind": "route"}, None):
            with self.subTest(attempts=raw):
                self.assertEqual(attempts_count({"attempts": raw}), 0)
        self.assertEqual(attempts_count({}), 0)


class ManifestProfileTest(unittest.TestCase):
    def write_manifest(self, alias: str, body: str) -> Path:
        path = TARGETS_DIR / f"{alias}.yml"
        path.write_text(body, encoding="utf-8")
        self.addCleanup(path.unlink)
        return path

    def test_manifest_profile_must_be_known(self) -> None:
        self.write_manifest(
            "test-unknown-profile",
            "alias: test-unknown-profile\nrepo: o/r\nbranch: main\nprofile: react-app\n",
        )
        with self.assertRaisesRegex(HarnessError, "unknown verification profile"):
            load_target("test-unknown-profile")

    def test_manifest_profile_is_accepted(self) -> None:
        self.write_manifest(
            "test-known-profile",
            "alias: test-known-profile\nrepo: o/r\nbranch: main\nprofile: static-site\n",
        )
        manifest = load_target("test-known-profile")
        self.assertEqual(manifest["profile"], "static-site")


class ModesTest(unittest.TestCase):
    def python_repo(self, root: Path) -> None:
        (root / "pyproject.toml").write_text("[project]\nname = \"x\"\n")
        (root / "main.py").write_text("x = 1\n")
        (root / "tests").mkdir()
        (root / "tests" / "test_main.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        self.assertEqual(1, 1)\n"
        )

    def bot_repo(self, root: Path) -> None:
        (root / "bot.py").write_text("x = 1\n")
        (root / "tests").mkdir()
        (root / "tests" / "test_bot.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        self.assertEqual(1, 1)\n"
        )

    def test_normalize_mode_all_modes_and_aliases(self) -> None:
        self.assertEqual(normalize_mode(SITE), SITE)
        self.assertEqual(normalize_mode(APP), APP)
        self.assertEqual(normalize_mode(PYTHON), PYTHON)
        self.assertEqual(normalize_mode(BOT), BOT)
        # профильные имена — алиасы на режимы.
        self.assertEqual(normalize_mode(STATIC_SITE), SITE)
        self.assertEqual(normalize_mode(NODE_APP), APP)
        self.assertEqual(normalize_mode("node-vite"), APP)

    def test_normalize_mode_unknown_is_error(self) -> None:
        with self.assertRaisesRegex(HarnessError, "unknown verification mode"):
            normalize_mode("react-app")

    def test_detect_mode_python_and_bot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            self.assertEqual(detect_mode(root), PYTHON)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.bot_repo(root)
            self.assertEqual(detect_mode(root), BOT)

    def test_python_checks_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            self.assertEqual(
                [item["name"] for item in python_checks(root, {})],
                ["python:compile", "python:tests", "python:artefacts", "python:secrets"],
            )

    def test_python_checks_missing_tests_is_fail_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("")
            (root / "main.py").write_text("x = 1\n")
            checks = python_checks(root, {})
            tests = next(c for c in checks if c["name"] == "python:tests")
            self.assertTrue(tests["fail_guard"])
            self.assertIn("exit 1", tests["run"])

    def test_bot_checks_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.bot_repo(root)
            self.assertEqual(
                [item["name"] for item in bot_checks(root, {})],
                ["bot:compile", "bot:tests", "bot:artefacts", "bot:secrets"],
            )

    def test_bot_checks_missing_sources_is_fail_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Нет .py-файлов вообще — компиляция нечего проверять.
            (root / "README.md").write_text("# bot\n")
            checks = bot_checks(root, {})
            compile_ = next(c for c in checks if c["name"] == "bot:compile")
            self.assertTrue(compile_["fail_guard"])
            self.assertIn("exit 1", compile_["run"])

    def test_expand_profiles_explicit_mode_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            checks = expand_profiles(root, {"mode": PYTHON})
            self.assertEqual(
                [item["name"] for item in checks],
                ["python:compile", "python:tests", "python:artefacts", "python:secrets"],
            )

    def test_expand_profiles_explicit_mode_bot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.bot_repo(root)
            checks = expand_profiles(root, {"mode": BOT})
            self.assertEqual(
                [item["name"] for item in checks],
                ["bot:compile", "bot:tests", "bot:artefacts", "bot:secrets"],
            )

    def test_expand_profiles_unknown_mode_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checks = expand_profiles(root, {"mode": "react-app"})
            self.assertTrue(checks)
            for item in checks:
                self.assertTrue(item["fail_guard"])
                self.assertIn("exit 1", item["run"])

    def test_expand_profiles_alias_profile_static_site_to_site(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text("<html></html>")
            checks = expand_profiles(root, {"profile": STATIC_SITE})
            self.assertEqual(
                [item["name"] for item in checks],
                ["static-site:structure", "static-site:links"],
            )

    def test_expand_profiles_alias_profile_node_app_to_app(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(
                json.dumps({
                    "scripts": {"typecheck": "tsc", "test:coverage": "vitest", "build": "vite build"},
                    "devDependencies": {"vite": "1"},
                })
            )
            (root / "package-lock.json").write_text("{}")
            checks = expand_profiles(root, {"profile": NODE_APP})
            self.assertEqual(
                [item["name"] for item in checks],
                ["node-app:npm-ci", "node-app:typecheck", "node-app:unit-coverage", "node-app:build"],
            )

    def test_expand_profiles_autodetect_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            checks = expand_profiles(root, {"verify": []})
            self.assertEqual(
                [item["name"] for item in checks],
                ["python:compile", "python:tests", "python:artefacts", "python:secrets"],
            )

    def test_manifest_mode(self) -> None:
        self.assertEqual(manifest_mode({"mode": "python"}), PYTHON)
        self.assertEqual(manifest_mode({}), "")
        self.assertEqual(manifest_mode({"mode": "  bot  "}), BOT)

    def test_mode_checks_unknown_is_error(self) -> None:
        with self.assertRaisesRegex(HarnessError, "unknown verification mode"):
            mode_checks(Path("."), "react-app", {})


class ModeRegressionTest(unittest.TestCase):
    """Регрессии режима #87: последовательность checks и маркеры автодетекта.

    Проверки выполняются как в verify/run.run_check: bash -lc в ОДНОМ workdir —
    compile/tests не должны оставлять артефактов, которые валит python:artefacts,
    а secrets не должен падать на собственном кавычении паттерна.
    """

    def run_checks(self, root: Path, checks: list[dict]) -> list[dict]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "CI": "1",
        }
        results = []
        for check in checks:
            proc = subprocess.run(
                ["bash", "-lc", str(check["run"])],
                cwd=str(root), env=env, text=True, capture_output=True,
            )
            results.append({"name": check["name"], "ok": proc.returncode == 0,
                            "code": proc.returncode, "stderr": proc.stderr[-500:]})
        return results

    def python_repo(self, root: Path) -> None:
        (root / "pyproject.toml").write_text("[project]\nname = \"x\"\n")
        (root / "app.py").write_text("VALUE = 1\n")
        (root / "tests").mkdir()
        (root / "tests" / "test_app.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        self.assertEqual(1, 1)\n"
        )

    def bot_repo(self, root: Path) -> None:
        (root / "bot.py").write_text("TOKEN_ENV = 'TELEGRAM_BOT_TOKEN'\n")
        (root / "tests").mkdir()
        (root / "tests" / "test_bot.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        self.assertEqual(1, 1)\n"
        )

    def test_python_sequence_green_in_one_workdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            results = self.run_checks(root, python_checks(root, {}))
            for item in results:
                self.assertTrue(item["ok"], f"{item['name']}: {item['stderr']}")

    def test_bot_sequence_green_in_one_workdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.bot_repo(root)
            results = self.run_checks(root, bot_checks(root, {}))
            for item in results:
                self.assertTrue(item["ok"], f"{item['name']}: {item['stderr']}")

    def test_secrets_dummy_token_in_tests_is_not_a_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            (root / "tests" / "test_fixtures.py").write_text(
                'TOKEN = "1234567890:AAEdummy-token-for-tests-0000"\n'
            )
            results = self.run_checks(root, python_checks(root, {}))
            secrets = next(item for item in results if item["name"] == "python:secrets")
            self.assertTrue(secrets["ok"], secrets["stderr"])

    def test_secrets_value_with_dot_is_caught(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            (root / "config.py").write_text(
                'NVIDIA_API_KEY = "sk-proj.abcd1234abcd1234.abcd1234"\n'
            )
            results = self.run_checks(root, python_checks(root, {}))
            secrets = next(item for item in results if item["name"] == "python:secrets")
            self.assertFalse(secrets["ok"], "hardcoded secret with dots must fail")

    def test_artefacts_git_based_ignores_run_generated_caches(self) -> None:
        """Кэши, созданные проверками в workdir, не валидят artefacts;
        закоммиченные/застейдженные — валидят (независимо от порядка)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run([*git, "add", "-A"], cwd=root, check=True)
            subprocess.run([*git, "commit", "-qm", "init"], cwd=root, check=True)
            results = self.run_checks(root, python_checks(root, {}))
            for item in results:
                self.assertTrue(item["ok"], f"{item['name']}: {item['stderr']}")
            (root / "tests" / "__pycache__").mkdir()
            (root / "tests" / "__pycache__" / "junk.pyc").write_text("junk")
            subprocess.run([*git, "add", "-A"], cwd=root, check=True)
            results = self.run_checks(root, python_checks(root, {}))
            artefacts = next(i for i in results if i["name"] == "python:artefacts")
            self.assertFalse(artefacts["ok"], "committed __pycache__ must fail")

    def test_autodetect_readme_mentions_do_not_make_bot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            (root / "README.md").write_text(
                "# x\nSet TELEGRAM_BOT_TOKEN in secrets.\n"
            )
            self.assertEqual(detect_mode(root), PYTHON)

    def test_load_target_mode_bot_accepted_react_app_rejected(self) -> None:
        path = TARGETS_DIR / "test-mode-bot.yml"
        path.write_text(
            "alias: test-mode-bot\nrepo: o/r\nbranch: main\nmode: bot\n",
            encoding="utf-8",
        )
        self.addCleanup(path.unlink)
        manifest = load_target("test-mode-bot")
        self.assertEqual(manifest["mode"], BOT)
        path2 = TARGETS_DIR / "test-mode-react.yml"
        path2.write_text(
            "alias: test-mode-react\nrepo: o/r\nbranch: main\nmode: react-app\n",
            encoding="utf-8",
        )
        self.addCleanup(path2.unlink)
        with self.assertRaisesRegex(HarnessError, "unknown verification mode"):
            load_target("test-mode-react")

    def test_expand_profiles_mode_profile_conflict_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            checks = expand_profiles(root, {"mode": BOT, "profile": "node-app"})
            self.assertEqual(len(checks), 1)
            self.assertEqual(checks[0]["name"], "mode:conflict")
            self.assertTrue(checks[0]["fail_guard"])

    def test_expand_profiles_reads_legacy_profile_options(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            checks = expand_profiles(root, {
                "mode": PYTHON,
                "profile_options": {"python": {"timeouts": {"tests": 777}}},
            })
            tests = next(c for c in checks if c["name"] == "python:tests")
            self.assertEqual(tests["timeout_seconds"], 777)
            # Legacy-ключ по имени профиля не теряется для site/app.
            (root / "index.html").write_text("<html></html>")
            site = expand_profiles(root, {
                "profile": STATIC_SITE,
                "profile_options": {"static-site": {"timeouts": {"structure": 55}}},
            })
            structure = next(c for c in site if c["name"] == "static-site:structure")
            self.assertEqual(structure["timeout_seconds"], 55)


if __name__ == "__main__":
    unittest.main()
