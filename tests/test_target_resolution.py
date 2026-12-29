from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import common
from scripts.common import (
    HarnessError,
    load_target,
    resolve_target_alias,
    target_alias,
    unknown_target_hint,
)


class TargetAliasResolutionTest(unittest.TestCase):
    """Issue #323: лейбл target:* мог пережить переименование проекта."""

    def test_repo_name_resolves_to_alias(self) -> None:
        # targets/work.yml: alias `work`, repo `free-autonomy-harness/fah-work`.
        self.assertEqual(target_alias(["target:fah-work", "harness:task"]), "work")

    def test_alias_is_idempotent(self) -> None:
        self.assertEqual(target_alias(["target:work"]), "work")

    def test_repo_name_resolves_for_other_targets(self) -> None:
        self.assertEqual(target_alias(["target:fah-connection"]), "integrations")
        self.assertEqual(target_alias(["target:harness-sandbox"]), "sandbox")

    def test_legacy_and_actual_label_prefer_resolvable(self) -> None:
        # Ветхий лейбл без манифеста рядом с живым не должен ломать dispatch.
        self.assertEqual(target_alias(["target:smoke", "target:work"]), "work")

    def test_unknown_label_returns_name_without_crash(self) -> None:
        # Ошибку (с подсказкой) выдаёт load_target, а не разбор лейблов.
        self.assertEqual(target_alias(["target:smoke"]), "smoke")
        self.assertIsNone(target_alias(["harness:task"]))

    def test_uppercase_label_normalized(self) -> None:
        self.assertEqual(target_alias(["target:FAH-WORK"]), "work")

    def test_load_target_accepts_repo_name(self) -> None:
        manifest = load_target("fah-work")
        self.assertEqual(manifest["alias"], "work")
        self.assertEqual(manifest["repo"], "free-autonomy-harness/fah-work")

    def test_resolve_target_alias_keeps_unknown(self) -> None:
        self.assertEqual(resolve_target_alias("no-such-target-xyz"), "no-such-target-xyz")
        self.assertEqual(resolve_target_alias("work"), "work")


class UnknownTargetHintTest(unittest.TestCase):
    def test_error_lists_known_targets(self) -> None:
        with self.assertRaises(HarnessError) as ctx:
            load_target("no-such-target-xyz")
        message = str(ctx.exception)
        self.assertIn("no-such-target-xyz", message)
        self.assertIn("known targets:", message)
        # Подсказка связывает repo-имя с alias'ом (issue #323).
        self.assertIn("fah-work→work", message)

    def test_bridge_error_keeps_variable_name_and_hint(self) -> None:
        with self.assertRaises(HarnessError) as ctx:
            load_target("no-such-target-xyz", bridge=lambda name: None)
        message = str(ctx.exception)
        self.assertIn("HARNESS_TARGET_NO_SUCH_TARGET_XYZ", message)
        self.assertIn("known targets:", message)


class TargetsDirIsolationTest(unittest.TestCase):
    """Резолв читает TARGETS_DIR на момент вызова (тесты патчат его)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "work.yml").write_text(
            "alias: work\nrepo: o/fah-work\nbranch: main\n", encoding="utf-8"
        )
        # Без alias: имя target'а = stem файла, repo-name другой.
        (self.root / "docs.yml").write_text(
            "repo: o/docs-repo\nbranch: main\n", encoding="utf-8"
        )
        # Битый манифест не должен прятать остальные имена.
        (self.root / "broken.yml").write_text("repo: [unclosed\n", encoding="utf-8")
        self.patch = mock.patch.object(common, "TARGETS_DIR", self.root)
        self.patch.start()

    def tearDown(self) -> None:
        self.patch.stop()
        self._tmp.cleanup()

    def test_repo_name_and_stem_resolution(self) -> None:
        self.assertEqual(resolve_target_alias("fah-work"), "work")
        self.assertEqual(resolve_target_alias("work"), "work")
        self.assertEqual(resolve_target_alias("docs"), "docs")
        self.assertEqual(resolve_target_alias("docs-repo"), "docs")

    def test_load_target_by_repo_name(self) -> None:
        manifest = load_target("fah-work")
        self.assertEqual(manifest["alias"], "work")
        self.assertEqual(manifest["repo"], "o/fah-work")

    def test_hint_without_manifests(self) -> None:
        with tempfile.TemporaryDirectory() as empty:
            with mock.patch.object(common, "TARGETS_DIR", Path(empty)):
                self.assertEqual(unknown_target_hint(), "known targets: none")


class AgentDispatchFlagTest(unittest.TestCase):
    """agent_dispatch: явный флаг манифеста, строгий bool, fail-closed."""

    def _write_and_load(self, body: str, alias: str = "t"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / f"{alias}.yml").write_text(body, encoding="utf-8")
            with mock.patch.object(common, "TARGETS_DIR", root):
                return load_target(alias)

    def test_default_true_when_flag_absent(self) -> None:
        manifest = self._write_and_load("repo: o/r\nbranch: main\n")
        self.assertIs(manifest["agent_dispatch"], True)

    def test_false_is_preserved(self) -> None:
        manifest = self._write_and_load(
            "repo: o/r\nbranch: main\nagent_dispatch: false\n"
        )
        self.assertIs(manifest["agent_dispatch"], False)

    def test_garbage_value_fails_closed(self) -> None:
        for bad in ('"false"', "0", "null", "[false]", "{a: 1}", '"no"'):
            with self.subTest(bad=bad):
                with self.assertRaises(HarnessError) as ctx:
                    self._write_and_load(
                        f"repo: o/r\nbranch: main\nagent_dispatch: {bad}\n"
                    )
                self.assertIn("agent_dispatch", str(ctx.exception))

    def test_infra_manifests_disable_agent_dispatch(self) -> None:
        for alias in ("fah-manage-settings", "fah-verify", "fah-proxy"):
            with self.subTest(alias=alias):
                self.assertIs(load_target(alias)["agent_dispatch"], False)

    def test_agent_targets_keep_agent_dispatch(self) -> None:
        for alias in ("fain", "work", "core", "fah-docs"):
            with self.subTest(alias=alias):
                self.assertIs(load_target(alias)["agent_dispatch"], True)


if __name__ == "__main__":
    unittest.main()
