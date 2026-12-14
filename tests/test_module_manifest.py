"""P8.1: fail-closed валидатор манифестов модулей-плагинов.

Контракт (уточнение владельца 2026-12-11): модуль = отдельный репо-плагин,
``fah-connection`` — шина (события сначала в event-store, затем console/
модули). ``scripts/module_manifest.py`` — единая точка валидации
``module.yml`` и ``modules.json``: без сети, без запуска entrypoint,
любое отклонение — ModuleManifestError (fail-closed).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path

from scripts.module_manifest import (
    ALLOWED_REGISTRY_ENTRY_KEYS,
    ALLOWED_TOP_KEYS,
    EVENT_NAME_RE,
    EVENT_SUBSCRIBE_RE,
    KINDS,
    NAME_RE,
    REGISTRY_VERSIONS,
    REPO_RE,
    REQUIRED_TOP_KEYS,
    SECRET_NAME_RE,
    SHA_RE,
    ZERO_SHA,
    ModuleManifestError,
    load_module_manifest,
    main,
    validate_modules_registry,
)

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "scripts" / "module_manifest.schema.json"
GOOD_SHA = "0123456789abcdef0123456789abcdef01234567"
GOOD_SHA_2 = "fedcba9876543210fedcba9876543210fedcba98"

VALID_CONNECTOR_YAML = """\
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

VALID_UI_YAML = """\
name: fah-console
kind: ui
entrypoint: index.html
healthcheck:
  type: http
  url: https://console.example/healthz
"""

VALID_WORKFLOW_YAML = """\
name: fah-reminders
kind: workflow
entrypoint: run.py
healthcheck:
  type: tcp
  host: 127.0.0.1
  port: 8080
"""


class ModuleManifestTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def write_module(
        self,
        yaml_text: str,
        *,
        name: str = "module.yml",
        files: tuple[str, ...] = ("bus.py",),
    ) -> Path:
        for rel in files:
            path = self.tmp / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# entrypoint stub\n", encoding="utf-8")
        path = self.tmp / name
        path.write_text(yaml_text, encoding="utf-8")
        return path

    def write_side_module(self, subdir: str, yaml_text: str) -> None:
        """Модуль для registry: module.yml + заглушка объявленного entrypoint."""
        path = self.tmp / subdir / "module.yml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml_text, encoding="utf-8")
        match = re.search(r"^entrypoint:\s*(\S+)", yaml_text, re.MULTILINE)
        entrypoint = match.group(1) if match else "bus.py"
        stub = self.tmp / subdir / entrypoint
        stub.parent.mkdir(parents=True, exist_ok=True)
        stub.write_text("# entrypoint stub\n", encoding="utf-8")

    def write_registry(
        self,
        entries: list[dict] | None = None,
        *,
        payload: dict | None = None,
        text: str | None = None,
    ) -> Path:
        if text is None:
            if payload is None:
                payload = {"version": 1, "modules": entries or []}
            text = json.dumps(payload, indent=2)
        path = self.tmp / "modules.json"
        path.write_text(text, encoding="utf-8")
        return path

    def assert_registry_error(self, path: Path, needle: str) -> ModuleManifestError:
        with self.assertRaises(ModuleManifestError) as ctx:
            validate_modules_registry(path)
        self.assertIn(needle, str(ctx.exception))
        return ctx.exception

    def assert_manifest_error(self, yaml_text: str, needle: str) -> ModuleManifestError:
        path = self.write_module(yaml_text)
        with self.assertRaises(ModuleManifestError) as ctx:
            load_module_manifest(path)
        self.assertIn(needle, str(ctx.exception))
        return ctx.exception


class ValidManifestsTest(ModuleManifestTestCase):
    def test_valid_connector_full_normalized(self) -> None:
        path = self.write_module(VALID_CONNECTOR_YAML)
        self.assertEqual(
            load_module_manifest(path),
            {
                "name": "fah-connection",
                "kind": "connector",
                "entrypoint": "bus.py",
                "enabled": True,
                "subscribe": ["issue.opened", "telegram.*"],
                "publish": ["connection.event"],
                "required_secrets": ["TELEGRAM_BOT_TOKEN"],
                "healthcheck": {
                    "type": "command",
                    "command": "python3 bus.py --healthcheck",
                },
            },
        )

    def test_minimal_manifest_defaults(self) -> None:
        path = self.write_module(
            "name: fah-connection\nkind: connector\nentrypoint: bus.py\n"
            "healthcheck: python3 bus.py --healthcheck\n"
        )
        manifest = load_module_manifest(path)
        self.assertTrue(manifest["enabled"])
        self.assertEqual(manifest["subscribe"], [])
        self.assertEqual(manifest["publish"], [])
        self.assertEqual(manifest["required_secrets"], [])

    def test_valid_ui_http_healthcheck(self) -> None:
        path = self.write_module(VALID_UI_YAML, files=("index.html",))
        manifest = load_module_manifest(path)
        self.assertEqual(manifest["kind"], "ui")
        self.assertEqual(
            manifest["healthcheck"],
            {
                "type": "http",
                "url": "https://console.example/healthz",
                "expect_status": 200,
                "timeout_seconds": 5.0,
            },
        )

    def test_valid_workflow_tcp_healthcheck(self) -> None:
        path = self.write_module(VALID_WORKFLOW_YAML, files=("run.py",))
        manifest = load_module_manifest(path)
        self.assertEqual(manifest["kind"], "workflow")
        self.assertEqual(
            manifest["healthcheck"],
            {"type": "tcp", "host": "127.0.0.1", "port": 8080, "timeout_seconds": 5.0},
        )

    def test_valid_argv_healthcheck_and_entrypoint_subdir(self) -> None:
        path = self.write_module(
            "name: fah-reminders\n"
            "kind: workflow\n"
            "entrypoint: src/run.py\n"
            "healthcheck:\n"
            "  type: command\n"
            "  argv: [python3, src/check.py]\n",
            files=("src/run.py", "src/check.py"),
        )
        manifest = load_module_manifest(path)
        self.assertEqual(manifest["entrypoint"], "src/run.py")
        self.assertEqual(
            manifest["healthcheck"], {"type": "command", "argv": ["python3", "src/check.py"]}
        )

    def test_disabled_manifest_is_valid(self) -> None:
        path = self.write_module(
            VALID_CONNECTOR_YAML.replace(
                "entrypoint: bus.py", "entrypoint: bus.py\nenabled: false"
            )
        )
        self.assertFalse(load_module_manifest(path)["enabled"])

    def test_load_does_not_execute_entrypoint(self) -> None:
        # Валидатор только читает: entrypoint не запускается.
        path = self.tmp / "bus.py"
        path.write_text("import os\nos.mkdir('EXECUTED')\n", encoding="utf-8")
        manifest_path = self.write_module(
            "name: fah-connection\nkind: connector\nentrypoint: bus.py\n"
            "healthcheck: python3 bus.py --healthcheck\n",
            files=(),
        )
        load_module_manifest(manifest_path)
        self.assertFalse((self.tmp / "EXECUTED").exists())


class FailClosedManifestTest(ModuleManifestTestCase):
    def test_unknown_top_level_key(self) -> None:
        self.assert_manifest_error(
            VALID_CONNECTOR_YAML + "extra: 1\n", "неизвестные ключи манифеста: extra"
        )

    def test_non_string_yaml_key(self) -> None:
        self.assert_manifest_error(
            VALID_CONNECTOR_YAML + "1: one\n", "ключ манифеста не строка"
        )

    def test_duplicate_yaml_key(self) -> None:
        self.assert_manifest_error(
            VALID_CONNECTOR_YAML + "kind: ui\n", "duplicate mapping key"
        )

    def test_top_level_not_mapping(self) -> None:
        path = self.write_module("- a\n- b\n")
        with self.assertRaises(ModuleManifestError):
            load_module_manifest(path)

    def test_bad_name(self) -> None:
        for bad in ("FAH-Connection", "-lead", "_lead", "a", "a" * 64, "a b", ""):
            with self.subTest(name=bad):
                self.assert_manifest_error(
                    VALID_CONNECTOR_YAML.replace("name: fah-connection", f"name: {bad}"),
                    "name",
                )

    def test_bad_kind(self) -> None:
        self.assert_manifest_error(
            VALID_CONNECTOR_YAML.replace("kind: connector", "kind: plugin"), "kind"
        )

    def test_enabled_must_be_bool(self) -> None:
        for bad in ('enabled: "true"', "enabled: 1", "enabled: null"):
            with self.subTest(enabled=bad):
                self.assert_manifest_error(
                    VALID_CONNECTOR_YAML.replace(
                        "entrypoint: bus.py", f"entrypoint: bus.py\n{bad}"
                    ),
                    "enabled",
                )

    def test_entrypoint_traversal_rejected(self) -> None:
        for bad in (
            "../../etc/passwd",
            "a/../../x.py",
            "..",
            "/etc/passwd",
            "src/../../x.py",
            "./bus.py",
        ):
            with self.subTest(entrypoint=bad):
                self.assert_manifest_error(
                    VALID_CONNECTOR_YAML.replace("entrypoint: bus.py", f"entrypoint: {bad}"),
                    "entrypoint",
                )

    def test_entrypoint_backslash_and_drive(self) -> None:
        for bad in ("src\\bus.py", "C:/bus.py"):
            with self.subTest(entrypoint=bad):
                self.assert_manifest_error(
                    VALID_CONNECTOR_YAML.replace("entrypoint: bus.py", f"entrypoint: {bad}"),
                    "entrypoint",
                )

    def test_entrypoint_symlink_escape(self) -> None:
        outside = self.tmp.parent / f"outside-{id(self)}"
        outside.write_text("secret\n", encoding="utf-8")
        self.addCleanup(outside.unlink)
        (self.tmp / "link.py").symlink_to(outside)
        self.assert_manifest_error(
            VALID_CONNECTOR_YAML.replace("entrypoint: bus.py", "entrypoint: link.py"),
            "пределы модуля",
        )

    def test_entrypoint_file_must_exist(self) -> None:
        self.assert_manifest_error(
            VALID_CONNECTOR_YAML.replace("entrypoint: bus.py", "entrypoint: nope.py"),
            "не найден",
        )

    def test_entrypoint_must_be_string(self) -> None:
        for bad in ("entrypoint: 1", "entrypoint: []", "entrypoint:\n"):
            with self.subTest(entrypoint=bad):
                self.assert_manifest_error(
                    VALID_CONNECTOR_YAML.replace("entrypoint: bus.py", bad), "entrypoint"
                )

    def test_subscribe_publish_types_and_patterns(self) -> None:
        base = (
            "name: fah-connection\n"
            "kind: connector\n"
            "entrypoint: bus.py\n"
            "{EXTRA}"
            "healthcheck: python3 bus.py --healthcheck\n"
        )
        for fragment, needle in (
            ('subscribe: "issue.opened"\n', "списком строк"),
            ("subscribe:\n  - issue.[\n", "subscribe"),
            ("subscribe:\n  - 1\n", "списком строк"),
            ("subscribe:\n  - issue.opened\n  - issue.opened\n", "дубликаты"),
            ("subscribe:\n  - '*'\n", "subscribe"),
            ("subscribe:\n  - a**b\n", "subscribe"),
            ("subscribe:\n  - Issue.Opened\n", "subscribe"),
            ("publish:\n  - issue.*\n", "publish"),
            ("publish:\n  - issue.(\n", "publish"),
        ):
            with self.subTest(fragment=fragment):
                self.assert_manifest_error(
                    base.replace("{EXTRA}", fragment), needle
                )

    def test_bad_secret_names(self) -> None:
        for bad in ("my_token", "1BAD", "MY-TOKEN", "MY TOKEN", "MY_TOKEN=abc123"):
            with self.subTest(secret=bad):
                self.assert_manifest_error(
                    VALID_CONNECTOR_YAML.replace(
                        "  - TELEGRAM_BOT_TOKEN", f"  - {bad}"
                    ),
                    "required_secrets",
                )

    def test_duplicate_secret_names(self) -> None:
        self.assert_manifest_error(
            VALID_CONNECTOR_YAML.replace(
                "  - TELEGRAM_BOT_TOKEN",
                "  - TELEGRAM_BOT_TOKEN\n  - TELEGRAM_BOT_TOKEN",
            ),
            "дубликаты",
        )

    def test_secret_like_keys_rejected(self) -> None:
        for fragment, needle in (
            ("token: ghp_x\n", "секретоподобное поле 'token'"),
            ("api_key: x\n", "секретоподобное поле"),
            ("password: hunter2\n", "секретоподобное поле"),
            ("credentials:\n  password: hunter2\n", "секретоподобное поле"),
            ("auth:\n  client_secret: x\n", "секретоподобное поле"),
            ("PRIVATE_KEY: |\n  -----BEGIN RSA PRIVATE KEY-----\n", "секретоподобное поле"),
        ):
            with self.subTest(fragment=fragment):
                self.assert_manifest_error(VALID_CONNECTOR_YAML + fragment, needle)

    def test_embedded_secret_values_rejected(self) -> None:
        for fragment, needle in (
            ('note: "ghp_' + "A1b2C3d4E5" * 4 + '"\n', "встроенный секрет"),
            ('note: "sk-ant-' + "A1b2C3d4E5" * 4 + '"\n', "встроенный секрет"),
            ('note: "AKIAIOSFODNN7EXAMPLE"\n', "встроенный секрет"),
            ('note: "Authorization: Bearer AAAABBBBCCCCDDDD1111"\n', "встроенный секрет"),
            ('note: "password=hunter222"\n', "встроенный секрет"),
            ("  url: https://x.example/health?token=abc123def456\n", "встроенный секрет"),
        ):
            with self.subTest(fragment=fragment):
                if fragment.startswith("  url:"):
                    text = VALID_UI_YAML.replace(
                        "  url: https://console.example/healthz\n", fragment
                    )
                else:
                    text = VALID_CONNECTOR_YAML + fragment
                self.assert_manifest_error(text, needle)

    def test_required_secrets_key_itself_allowed(self) -> None:
        # required_secrets — имена, не значения: сам ключ не секрет-скан.
        path = self.write_module(VALID_CONNECTOR_YAML)
        self.assertEqual(
            load_module_manifest(path)["required_secrets"], ["TELEGRAM_BOT_TOKEN"]
        )

    def test_oversized_manifest_rejected(self) -> None:
        path = self.write_module(
            VALID_CONNECTOR_YAML + "# " + "x" * (300 * 1024) + "\n"
        )
        with self.assertRaises(ModuleManifestError):
            load_module_manifest(path)

    def test_deeply_nested_yaml_rejected(self) -> None:
        deep = "".join("  " * i + f"k{i}:\n" for i in range(40))
        self.assert_manifest_error(deep, "глубже")

    def test_missing_required_keys(self) -> None:
        for needle, text in (
            ("name", "kind: connector\nentrypoint: bus.py\nhealthcheck: x\n"),
            ("kind", "name: fah-connection\nentrypoint: bus.py\nhealthcheck: x\n"),
            ("entrypoint", "name: fah-connection\nkind: connector\nhealthcheck: x\n"),
        ):
            with self.subTest(missing=needle):
                self.assert_manifest_error(text, f"обязательные ключи: {needle}")

    def test_missing_file(self) -> None:
        with self.assertRaises(ModuleManifestError):
            load_module_manifest(self.tmp / "nope" / "module.yml")


class HealthcheckTest(ModuleManifestTestCase):
    def strip_healthcheck(self) -> str:
        return VALID_CONNECTOR_YAML.replace(
            "healthcheck: python3 bus.py --healthcheck\n", ""
        )

    def test_missing_healthcheck(self) -> None:
        # Ключ отсутствует целиком -> сообщение про обязательные ключи;
        # `healthcheck:` без значения -> "healthcheck обязателен".
        self.assert_manifest_error(
            self.strip_healthcheck(), "обязательные ключи: healthcheck"
        )

    def test_empty_healthcheck(self) -> None:
        self.assert_manifest_error(
            self.strip_healthcheck() + "healthcheck:\n", "healthcheck обязателен"
        )

    def test_wrong_healthcheck_type(self) -> None:
        for fragment in ("healthcheck: [a, b]\n", "healthcheck: 5\n"):
            with self.subTest(fragment=fragment):
                self.assert_manifest_error(
                    self.strip_healthcheck() + fragment,
                    "должен быть строкой или mapping",
                )

    def test_command_interpolation_rejected(self) -> None:
        for fragment, needle in (
            (
                "healthcheck: \"curl -H 'Authorization: Bearer $TELEGRAM_BOT_TOKEN' https://x\"\n",
                "интерполяция",
            ),
            (
                "healthcheck: \"curl https://x?tok=${TELEGRAM_BOT_TOKEN}\"\n",
                "интерполяция",
            ),
            ("healthcheck: \"echo $HOME\"\n", "интерполяция"),
            ("healthcheck: \"echo `whoami`\"\n", "backtick"),
            ('healthcheck: "python3 a.py\\npython3 b.py"\n', "перевод строки"),
        ):
            with self.subTest(fragment=fragment):
                self.assert_manifest_error(
                    self.strip_healthcheck() + fragment, needle
                )

    def test_command_mentioning_required_secret_rejected(self) -> None:
        # Даже без '$' — упоминание имени секрета в healthcheck запрещено.
        self.assert_manifest_error(
            self.strip_healthcheck()
            + "healthcheck: \"curl -H 'Authorization: TELEGRAM_BOT_TOKEN' https://x\"\n",
            "секрет TELEGRAM_BOT_TOKEN",
        )

    def test_command_healthcheck_requires_exactly_one_of(self) -> None:
        for fragment in (
            "healthcheck:\n  type: command\n",
            "healthcheck:\n  type: command\n  command: x\n  argv: [x]\n",
        ):
            with self.subTest(fragment=fragment):
                self.assert_manifest_error(
                    self.strip_healthcheck() + fragment, "ровно одно"
                )

    def test_healthcheck_unknown_keys_and_types(self) -> None:
        for fragment, needle in (
            ("healthcheck:\n  type: grpc\n  port: 1\n", "неизвестный тип healthcheck"),
            ("healthcheck:\n  url: https://x\n", "требует type"),
            (
                "healthcheck:\n  type: http\n  url: https://x\n  headers:\n"
                "    Authorization: x\n",
                "неизвестные ключи http-healthcheck",
            ),
            (
                "healthcheck:\n  type: command\n  command: x\n  shell: true\n",
                "неизвестные ключи command-healthcheck",
            ),
        ):
            with self.subTest(fragment=fragment):
                self.assert_manifest_error(
                    self.strip_healthcheck() + fragment, needle
                )

    def test_http_healthcheck_failures(self) -> None:
        for fragment, needle in (
            ("healthcheck:\n  type: http\n", "требует url"),
            ("healthcheck:\n  type: http\n  url: file:///etc/passwd\n", "http/https"),
            ("healthcheck:\n  type: http\n  url: ftp://x\n", "http/https"),
            (
                "healthcheck:\n  type: http\n  url: https://user:pass@x\n",
                "userinfo",
            ),
            (
                "healthcheck:\n  type: http\n  url: https://x\n  expect_status: 99\n",
                "expect_status",
            ),
            (
                "healthcheck:\n  type: http\n  url: https://x\n  expect_status: '200'\n",
                "expect_status",
            ),
            (
                "healthcheck:\n  type: http\n  url: https://x\n  timeout_seconds: 31\n",
                "timeout_seconds",
            ),
            (
                "healthcheck:\n  type: http\n  url: https://x\n  timeout_seconds: 0\n",
                "timeout_seconds",
            ),
        ):
            with self.subTest(fragment=fragment):
                self.assert_manifest_error(
                    self.strip_healthcheck() + fragment, needle
                )

    def test_tcp_healthcheck_failures(self) -> None:
        for fragment, needle in (
            ("healthcheck:\n  type: tcp\n  host: 127.0.0.1\n", "port"),
            ("healthcheck:\n  type: tcp\n  host: 127.0.0.1\n  port: 0\n", "port"),
            ("healthcheck:\n  type: tcp\n  host: 127.0.0.1\n  port: '80'\n", "port"),
            ("healthcheck:\n  type: tcp\n  port: 80\n", "host"),
            ("healthcheck:\n  type: tcp\n  host: 'a b'\n  port: 80\n", "host"),
        ):
            with self.subTest(fragment=fragment):
                self.assert_manifest_error(
                    self.strip_healthcheck() + fragment, needle
                )


class RegistryTest(ModuleManifestTestCase):
    def test_valid_registry_with_disabled_module(self) -> None:
        self.write_side_module("a", VALID_CONNECTOR_YAML)
        self.write_side_module("b", VALID_UI_YAML)
        path = self.write_registry(
            [
                {
                    "name": "fah-connection",
                    "repo": "free-autonomy-harness/fah-connection",
                    "manifest": "a/module.yml",
                },
                {
                    "name": "fah-console",
                    "repo": "free-autonomy-harness/fah-console",
                    "manifest": "b/module.yml",
                    "enabled": False,
                },
            ]
        )
        modules = validate_modules_registry(path)
        self.assertEqual(
            modules,
            [
                {
                    "name": "fah-connection",
                    "repo": "free-autonomy-harness/fah-connection",
                    "manifest": "a/module.yml",
                    "enabled": True,
                    "kind": "connector",
                    "manifest_path": str((self.tmp / "a" / "module.yml").resolve()),
                },
                {
                    "name": "fah-console",
                    "repo": "free-autonomy-harness/fah-console",
                    "manifest": "b/module.yml",
                    "enabled": False,
                    "kind": "ui",
                    "manifest_path": str((self.tmp / "b" / "module.yml").resolve()),
                },
            ],
        )

    def test_registry_default_manifest_path(self) -> None:
        self.write_side_module(".", VALID_CONNECTOR_YAML)
        path = self.write_registry(
            [{"name": "fah-connection", "repo": "o/fah-connection"}]
        )
        modules = validate_modules_registry(path)
        self.assertEqual(modules[0]["manifest"], "module.yml")

    def test_registry_empty_modules_list_valid(self) -> None:
        path = self.write_registry([])
        self.assertEqual(validate_modules_registry(path), [])

    def test_duplicate_module_names_and_repos(self) -> None:
        self.write_side_module("a", VALID_CONNECTOR_YAML)
        entry = {
            "name": "fah-connection",
            "repo": "o/fah-connection",
            "manifest": "a/module.yml",
        }
        path = self.write_registry([entry, dict(entry)])
        with self.assertRaises(ModuleManifestError) as ctx:
            validate_modules_registry(path)
        self.assertIn("дубликат модуля name", str(ctx.exception))
        other = dict(entry, name="fah-conn-2")
        path = self.write_registry([entry, other])
        with self.assertRaises(ModuleManifestError) as ctx:
            validate_modules_registry(path)
        self.assertIn("дубликат модуля repo", str(ctx.exception))

    def test_registry_name_must_match_manifest(self) -> None:
        self.write_side_module("a", VALID_CONNECTOR_YAML)
        path = self.write_registry(
            [{"name": "fah-other", "repo": "o/fah-connection", "manifest": "a/module.yml"}]
        )
        with self.assertRaises(ModuleManifestError) as ctx:
            validate_modules_registry(path)
        self.assertIn("не совпадает", str(ctx.exception))

    def test_registry_manifest_must_exist(self) -> None:
        path = self.write_registry(
            [{"name": "fah-connection", "repo": "o/fah-connection"}]
        )
        with self.assertRaises(ModuleManifestError) as ctx:
            validate_modules_registry(path)
        self.assertIn("не найден", str(ctx.exception))

    def test_registry_manifest_must_be_module_yml_inside_registry(self) -> None:
        for manifest in ("other.yml", "../a/module.yml", "/etc/module.yml", "a/bus.yml"):
            with self.subTest(manifest=manifest):
                path = self.write_registry(
                    [
                        {
                            "name": "fah-connection",
                            "repo": "o/fah-connection",
                            "manifest": manifest,
                        }
                    ]
                )
                with self.assertRaises(ModuleManifestError):
                    validate_modules_registry(path)

    def test_registry_invalid_manifest_propagates(self) -> None:
        self.write_side_module(
            "a", VALID_CONNECTOR_YAML.replace("healthcheck: python3 bus.py --healthcheck\n", "")
        )
        path = self.write_registry(
            [{"name": "fah-connection", "repo": "o/fah-connection", "manifest": "a/module.yml"}]
        )
        with self.assertRaises(ModuleManifestError) as ctx:
            validate_modules_registry(path)
        self.assertIn("обязательные ключи: healthcheck", str(ctx.exception))

    def test_registry_structural_failures(self) -> None:
        self.write_side_module("a", VALID_CONNECTOR_YAML)
        good = {"name": "fah-connection", "repo": "o/fah-connection", "manifest": "a/module.yml"}
        cases = (
            ("неизвестные ключи registry", {"modules": [good], "extra": 1}),
            ("нет ключа modules", {}),
            ("modules должен быть списком", {"modules": good}),
            ("version", {"modules": [good], "version": 3}),
        )
        for needle, payload in cases:
            with self.subTest(needle=needle):
                path = self.write_registry(payload=payload)
                with self.assertRaises(ModuleManifestError) as ctx:
                    validate_modules_registry(path)
                self.assertIn(needle, str(ctx.exception))
        entry_cases = (
            ("неизвестные ключи записи", dict(good, kind="connector")),
            ("объектом", "fah-connection"),
            ("name", dict(good, name="FAH")),
            ("owner/repo", dict(good, repo="justname")),
            ("owner/repo", dict(good, repo="../o/fah-connection")),
            ("enabled", dict(good, enabled="true")),
        )
        for needle, entry in entry_cases:
            with self.subTest(needle=needle):
                path = self.write_registry([entry])
                with self.assertRaises(ModuleManifestError) as ctx:
                    validate_modules_registry(path)
                self.assertIn(needle, str(ctx.exception))

    def test_registry_duplicate_json_key(self) -> None:
        path = self.write_registry(
            [], text='{"modules": [], "modules": [{"name": "a", "repo": "o/a"}]}\n'
        )
        with self.assertRaises(ModuleManifestError) as ctx:
            validate_modules_registry(path)
        self.assertIn("дубликат JSON-ключа", str(ctx.exception))

    def test_registry_invalid_json_and_top_level(self) -> None:
        path = self.write_registry([], text="not json")
        with self.assertRaises(ModuleManifestError):
            validate_modules_registry(path)
        path = self.write_registry([], text="[1, 2]")
        with self.assertRaises(ModuleManifestError) as ctx:
            validate_modules_registry(path)
        self.assertIn("объектом", str(ctx.exception))

    def test_registry_missing_file(self) -> None:
        with self.assertRaises(ModuleManifestError):
            validate_modules_registry(self.tmp / "nope.json")


class RegistryV2Test(ModuleManifestTestCase):
    """Registry version 2: sha, remote-записи и уникальность (repo, manifest)."""

    def registry_v2(self, entries: list[dict], **extra: object) -> Path:
        payload: dict = {"version": 2, "modules": entries}
        payload.update(extra)
        return self.write_registry(payload=payload)

    def test_v2_entry_with_sha_remote(self) -> None:
        path = self.registry_v2(
            [
                {
                    "name": "fah-connection",
                    "repo": "free-autonomy-harness/fah-connection",
                    "sha": GOOD_SHA,
                }
            ]
        )
        self.assertEqual(
            validate_modules_registry(path),
            [
                {
                    "name": "fah-connection",
                    "repo": "free-autonomy-harness/fah-connection",
                    "manifest": "module.yml",
                    "sha": GOOD_SHA,
                    "remote": True,
                    "enabled": True,
                    "kind": None,
                    "manifest_path": None,
                }
            ],
        )

    def test_v2_entry_without_sha_has_sha_none_and_remote(self) -> None:
        path = self.registry_v2([{"name": "fah-console", "repo": "o/fah-console"}])
        entry = validate_modules_registry(path)[0]
        self.assertIn("sha", entry)
        self.assertIsNone(entry["sha"])
        self.assertTrue(entry["remote"])
        self.assertIsNone(entry["kind"])
        self.assertIsNone(entry["manifest_path"])

    def test_v1_result_has_no_sha_or_remote_keys(self) -> None:
        # Обратная совместимость v1: форма результата прежняя.
        self.write_side_module(".", VALID_CONNECTOR_YAML)
        path = self.write_registry(
            [{"name": "fah-connection", "repo": "o/fah-connection"}]
        )
        entry = validate_modules_registry(path)[0]
        self.assertNotIn("sha", entry)
        self.assertNotIn("remote", entry)

    def test_v2_local_manifest_next_to_registry(self) -> None:
        self.write_side_module(".", VALID_CONNECTOR_YAML)
        path = self.registry_v2(
            [{"name": "fah-connection", "repo": "o/fah-connection", "sha": GOOD_SHA}]
        )
        entry = validate_modules_registry(path)[0]
        self.assertFalse(entry["remote"])
        self.assertEqual(entry["kind"], "connector")
        self.assertEqual(
            entry["manifest_path"], str((self.tmp / "module.yml").resolve())
        )
        self.assertEqual(entry["sha"], GOOD_SHA)

    def test_v2_module_dirs_checks_checkout(self) -> None:
        self.write_side_module("checkout", VALID_CONNECTOR_YAML)
        path = self.registry_v2(
            [{"name": "fah-connection", "repo": "o/fah-connection"}]
        )
        entry = validate_modules_registry(
            path, module_dirs={"fah-connection": self.tmp / "checkout"}
        )[0]
        self.assertFalse(entry["remote"])
        self.assertEqual(entry["kind"], "connector")
        self.assertEqual(
            entry["manifest_path"],
            str((self.tmp / "checkout" / "module.yml").resolve()),
        )

    def test_v2_module_dirs_unknown_name_stays_remote(self) -> None:
        path = self.registry_v2(
            [{"name": "fah-connection", "repo": "o/fah-connection"}]
        )
        entry = validate_modules_registry(
            path, module_dirs={"other": self.tmp / "checkout"}
        )[0]
        self.assertTrue(entry["remote"])

    def test_v2_module_dirs_missing_manifest_is_error(self) -> None:
        path = self.registry_v2(
            [{"name": "fah-connection", "repo": "o/fah-connection"}]
        )
        with self.assertRaises(ModuleManifestError) as ctx:
            validate_modules_registry(
                path, module_dirs={"fah-connection": self.tmp / "nope"}
            )
        self.assertIn("не найден", str(ctx.exception))

    def test_v2_module_dirs_relative_anchored_at_registry_not_cwd(self) -> None:
        # Относительный module_dir резолвится от каталога registry, а не от cwd.
        self.write_side_module("checkout", VALID_CONNECTOR_YAML)
        path = self.registry_v2(
            [{"name": "fah-connection", "repo": "o/fah-connection"}]
        )
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        old_cwd = Path.cwd()
        os.chdir(elsewhere)
        self.addCleanup(os.chdir, old_cwd)
        entry = validate_modules_registry(
            path, module_dirs={"fah-connection": Path("checkout")}
        )[0]
        self.assertFalse(entry["remote"])
        self.assertEqual(
            entry["manifest_path"],
            str((self.tmp / "checkout" / "module.yml").resolve()),
        )

    def test_v2_module_dirs_symlink_resolved_and_escape_rejected(self) -> None:
        # Symlinked module_dir допустим (сравнение по реальному пути), а
        # symlink манифеста наружу каталога модуля — traversal-ошибка.
        self.write_side_module("real-checkout", VALID_CONNECTOR_YAML)
        link = self.tmp / "checkout-link"
        link.symlink_to(self.tmp / "real-checkout", target_is_directory=True)
        path = self.registry_v2(
            [{"name": "fah-connection", "repo": "o/fah-connection"}]
        )
        entry = validate_modules_registry(
            path, module_dirs={"fah-connection": link}
        )[0]
        self.assertFalse(entry["remote"])
        self.assertEqual(
            entry["manifest_path"],
            str((self.tmp / "real-checkout" / "module.yml").resolve()),
        )
        outside = self.tmp / "outside.yml"
        outside.write_text(VALID_CONNECTOR_YAML, encoding="utf-8")
        manifest = self.tmp / "real-checkout" / "module.yml"
        manifest.unlink()
        manifest.symlink_to(outside)
        with self.assertRaises(ModuleManifestError) as ctx:
            validate_modules_registry(path, module_dirs={"fah-connection": link})
        self.assertIn("пределы", str(ctx.exception))

    def test_v2_manifest_name_must_match(self) -> None:
        self.write_side_module(
            "checkout",
            VALID_CONNECTOR_YAML.replace("name: fah-connection", "name: fah-other"),
        )
        path = self.registry_v2(
            [{"name": "fah-connection", "repo": "o/fah-connection"}]
        )
        with self.assertRaises(ModuleManifestError) as ctx:
            validate_modules_registry(
                path, module_dirs={"fah-connection": self.tmp / "checkout"}
            )
        self.assertIn("не совпадает", str(ctx.exception))

    def test_v2_bad_sha_rejected(self) -> None:
        for bad in (
            GOOD_SHA[:-1],
            GOOD_SHA + "a",
            GOOD_SHA.upper(),
            None,
            123,
            0.5,
            ZERO_SHA,
            "g" * 40,
            "",
        ):
            with self.subTest(sha=bad):
                path = self.registry_v2(
                    [
                        {
                            "name": "fah-connection",
                            "repo": "o/fah-connection",
                            "sha": bad,
                        }
                    ]
                )
                self.assert_registry_error(path, "sha")

    def test_sha_forbidden_in_v1(self) -> None:
        path = self.write_registry(
            [{"name": "fah-connection", "repo": "o/fah-connection", "sha": GOOD_SHA}]
        )
        self.assert_registry_error(path, "version 2")

    def test_v2_duplicate_name(self) -> None:
        path = self.registry_v2(
            [
                {"name": "fah-a", "repo": "o/r1"},
                {"name": "fah-a", "repo": "o/r2"},
            ]
        )
        self.assert_registry_error(path, "дубликат модуля name")

    def test_v2_duplicate_repo_manifest(self) -> None:
        path = self.registry_v2(
            [
                {"name": "fah-a", "repo": "o/r", "manifest": "a/module.yml"},
                {"name": "fah-b", "repo": "o/r", "manifest": "a/module.yml"},
            ]
        )
        self.assert_registry_error(path, "дубликат модуля repo")

    def test_v2_manifest_default_participates_in_uniqueness(self) -> None:
        path = self.registry_v2(
            [
                {"name": "fah-a", "repo": "o/r"},
                {"name": "fah-b", "repo": "o/r", "manifest": "module.yml"},
            ]
        )
        self.assert_registry_error(path, "дубликат модуля repo")

    def test_v2_same_repo_different_manifest_ok(self) -> None:
        path = self.registry_v2(
            [
                {"name": "fah-a", "repo": "o/r", "manifest": "a/module.yml"},
                {
                    "name": "fah-b",
                    "repo": "o/r",
                    "manifest": "b/module.yml",
                    "sha": GOOD_SHA_2,
                },
            ]
        )
        modules = validate_modules_registry(path)
        self.assertEqual(
            [m["manifest"] for m in modules], ["a/module.yml", "b/module.yml"]
        )
        self.assertEqual([m["sha"] for m in modules], [None, GOOD_SHA_2])

    def test_version_must_be_1_or_2(self) -> None:
        for bad in (3, True, "2", None, 0, 1.5):
            with self.subTest(version=bad):
                path = self.write_registry(payload={"version": bad, "modules": []})
                self.assert_registry_error(path, "version")
        path = self.write_registry(payload={"version": 2, "modules": []})
        self.assertEqual(validate_modules_registry(path), [])

    def test_v2_unknown_entry_key(self) -> None:
        path = self.registry_v2(
            [{"name": "fah-a", "repo": "o/r", "kind": "connector"}]
        )
        self.assert_registry_error(path, "неизвестные ключи записи")

    def test_v2_entry_duplicate_json_key(self) -> None:
        text = (
            '{"version": 2, "modules": ['
            '{"name": "fah-a", "repo": "o/r", "sha": "' + GOOD_SHA + '", '
            '"sha": "' + GOOD_SHA_2 + '"}]}'
        )
        path = self.write_registry(text=text)
        self.assert_registry_error(path, "дубликат JSON-ключа")

    def test_v2_repo_owner_length_and_segments(self) -> None:
        for bad in (
            "a" * 40 + "/r",
            "o/.",
            "o/..",
            "../o/r",
            ".o/r",
            "o/r/extra",
            "o",
        ):
            with self.subTest(repo=bad):
                path = self.registry_v2([{"name": "fah-a", "repo": bad}])
                self.assert_registry_error(path, "repo")
        # owner ровно 39 символов валиден.
        path = self.registry_v2([{"name": "fah-a", "repo": "a" * 39 + "/r"}])
        self.assertEqual(len(validate_modules_registry(path)), 1)

    def test_v2_manifest_path_rules(self) -> None:
        for bad in (
            "../module.yml",
            "/module.yml",
            "a\\module.yml",
            "a/../module.yml",
            "module.json",
            "C:/module.yml",
            "",
        ):
            with self.subTest(manifest=bad):
                path = self.registry_v2(
                    [{"name": "fah-a", "repo": "o/r", "manifest": bad}]
                )
                self.assert_registry_error(path, "manifest")

    def test_v2_enabled_must_be_bool(self) -> None:
        for bad in ("true", 1, None):
            with self.subTest(enabled=bad):
                path = self.registry_v2(
                    [{"name": "fah-a", "repo": "o/r", "enabled": bad}]
                )
                self.assert_registry_error(path, "enabled")


class CliAndSchemaTest(ModuleManifestTestCase):
    def test_cli_manifest_ok_error_and_bad_suffix(self) -> None:
        path = self.write_module(VALID_CONNECTOR_YAML)
        self.assertEqual(main([str(path)]), 0)
        bad = self.write_module(VALID_CONNECTOR_YAML + "extra: 1\n", name="bad.yml")
        self.assertEqual(main([str(bad)]), 1)
        other = self.tmp / "x.txt"
        other.write_text("x", encoding="utf-8")
        self.assertEqual(main([str(other)]), 2)
        self.assertEqual(main(["--help"]), 2)
        self.assertEqual(main([]), 2)

    def test_cli_registry_ok_and_error(self) -> None:
        self.write_side_module("a", VALID_CONNECTOR_YAML)
        registry = self.tmp / "modules.json"
        registry.write_text(
            json.dumps(
                {
                    "modules": [
                        {
                            "name": "fah-connection",
                            "repo": "o/fah-connection",
                            "manifest": "a/module.yml",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(main([str(registry)]), 0)
        registry.write_text("{bad json", encoding="utf-8")
        self.assertEqual(main([str(registry)]), 1)

    def test_schema_file_is_consistent_with_validator(self) -> None:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        self.assertEqual(schema["$schema"], "http://json-schema.org/draft-07/schema#")
        self.assertEqual(set(schema["properties"]), set(ALLOWED_TOP_KEYS))
        self.assertEqual(schema["required"], list(REQUIRED_TOP_KEYS))
        self.assertFalse(schema.get("additionalProperties", True))
        self.assertEqual(schema["properties"]["name"]["pattern"], NAME_RE.pattern)
        self.assertEqual(
            schema["properties"]["required_secrets"]["items"]["pattern"],
            SECRET_NAME_RE.pattern,
        )
        self.assertEqual(schema["properties"]["kind"]["enum"], list(KINDS))
        self.assertEqual(
            schema["properties"]["subscribe"]["items"]["pattern"],
            EVENT_SUBSCRIBE_RE.pattern,
        )
        self.assertEqual(
            schema["properties"]["publish"]["items"]["pattern"], EVENT_NAME_RE.pattern
        )
        definitions = schema["definitions"]
        self.assertIn("modulesRegistry", definitions)
        self.assertEqual(
            definitions["registryEntry"]["properties"]["repo"]["pattern"], REPO_RE.pattern
        )
        # Семантика ключевых pattern'ов схемы совпадает с валидатором.
        for pattern, good, bad in (
            (EVENT_SUBSCRIBE_RE.pattern, "telegram.*", "Telegram.*"),
            (EVENT_NAME_RE.pattern, "issue.opened", "issue.*"),
            (SECRET_NAME_RE.pattern, "MY_TOKEN_2", "my_token"),
            (NAME_RE.pattern, "fah-connection", "-fah"),
        ):
            with self.subTest(pattern=pattern):
                self.assertTrue(re.fullmatch(pattern, good))
                self.assertFalse(re.fullmatch(pattern, bad))
        entrypoint = schema["properties"]["entrypoint"]
        not_pattern = entrypoint["not"]["pattern"]
        for good in ("src/run.py", "bus.py", "a/b/c.txt"):
            with self.subTest(entrypoint=good):
                self.assertTrue(re.search(entrypoint["pattern"], good))
                self.assertNotRegex(good, not_pattern)
        for bad in ("../run.py", "/abs/bus.py", "a/../b", ".."):
            with self.subTest(entrypoint=bad):
                # Отклонено хотя бы одним из двух правил схемы.
                self.assertTrue(
                    not re.search(entrypoint["pattern"], bad)
                    or re.search(not_pattern, bad)
                )

    def test_schema_registry_v2_consistent_with_validator(self) -> None:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        registry = schema["definitions"]["modulesRegistry"]
        self.assertEqual(
            registry["properties"]["version"]["enum"], list(REGISTRY_VERSIONS)
        )
        entry = schema["definitions"]["registryEntry"]
        self.assertEqual(set(entry["properties"]), set(ALLOWED_REGISTRY_ENTRY_KEYS[2]))
        self.assertFalse(entry["additionalProperties"])
        self.assertEqual(entry["properties"]["sha"]["pattern"], SHA_RE.pattern)
        self.assertEqual(entry["properties"]["sha"]["not"]["const"], ZERO_SHA)
        self.assertEqual(entry["properties"]["repo"]["pattern"], REPO_RE.pattern)
        self.assertIn("sha", entry["properties"]["sha"]["description"].lower())
        # v1: sha запрещён и схемой (conditional), и кодом.
        self.assertIn("allOf", registry)
        for good in (GOOD_SHA, GOOD_SHA_2):
            self.assertTrue(re.fullmatch(SHA_RE.pattern, good))
        for bad in (ZERO_SHA[:-1], GOOD_SHA + "a", GOOD_SHA.upper(), "g" * 40):
            self.assertFalse(re.fullmatch(SHA_RE.pattern, bad))

    def test_cli_registry_v2_remote_warning(self) -> None:
        registry = self.write_registry(
            payload={
                "version": 2,
                "modules": [
                    {
                        "name": "fah-connection",
                        "repo": "o/fah-connection",
                        "sha": GOOD_SHA,
                    }
                ],
            }
        )
        stderr, stdout = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
            self.assertEqual(main([str(registry)]), 0)
        self.assertIn("warning", stderr.getvalue())
        self.assertIn("remote", stderr.getvalue())
        self.assertIn('"remote": true', stdout.getvalue())

    def test_cli_registry_v2_local_no_warning(self) -> None:
        self.write_side_module(".", VALID_CONNECTOR_YAML)
        registry = self.write_registry(
            payload={
                "version": 2,
                "modules": [
                    {"name": "fah-connection", "repo": "o/fah-connection"}
                ],
            }
        )
        stderr, stdout = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
            self.assertEqual(main([str(registry)]), 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertIn('"remote": false', stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
