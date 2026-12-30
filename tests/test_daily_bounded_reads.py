"""Bounded no-follow reads for daily.py local config/manifest inputs.

fah.config.yml (_canonical_repo) и targets/*.yml (enumerate_projects) —
файлы рабочего дерева: размер ограничен MAX_CONFIG_BYTES /
MAX_TARGET_MANIFEST_BYTES, симлинк/не-обычный файл не читаются
(lstat + O_NOFOLLOW + fstat), ошибка идёт существующим путём сайта.
"""
from __future__ import annotations

import errno
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import daily  # noqa: E402

VALID_MANIFEST = (
    "alias: sandbox\nrepo: o/sandbox\nbranch: release\n"
    "founding_issue: 13\n"
    "deployment:\n  url: https://live\n"
)


class TargetManifestBoundsTest(unittest.TestCase):
    def test_oversized_manifest_is_clean_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = VALID_MANIFEST + "#" * (daily.MAX_TARGET_MANIFEST_BYTES + 1)
            (root / "sandbox.yml").write_text(body, encoding="utf-8")
            with mock.patch.object(
                yaml_mod(), "safe_load", side_effect=AssertionError("not parsed")
            ):
                with self.assertRaises(daily.GitHubError) as ctx:
                    daily.enumerate_projects(root)
            self.assertIn("cannot parse", str(ctx.exception))
            self.assertIn("file too large", str(ctx.exception))
            self.assertIn("sandbox.yml", str(ctx.exception))

    def test_at_limit_manifest_parses_identically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "small.yml").write_text(
                VALID_MANIFEST.replace("sandbox", "small"), encoding="utf-8"
            )
            exact = VALID_MANIFEST.replace("sandbox", "exact")
            pad = daily.MAX_TARGET_MANIFEST_BYTES - len(exact.encode("utf-8"))
            self.assertGreater(pad, 0)
            exact_padded = exact + "#" * (pad - 1) + "\n"
            self.assertEqual(
                len(exact_padded.encode("utf-8")),
                daily.MAX_TARGET_MANIFEST_BYTES,
            )
            (root / "exact.yml").write_text(exact_padded, encoding="utf-8")
            projects = {p["alias"]: p for p in daily.enumerate_projects(root)}
            self.assertEqual(projects["exact"]["branch"], "release")
            self.assertEqual(projects["exact"]["live_url"], "https://live")
            self.assertEqual(projects["exact"]["founding_issue"], 13)
            for key in ("branch", "live_url", "founding_issue"):
                self.assertEqual(projects["exact"][key], projects["small"][key])

    def test_symlink_manifest_is_rejected_not_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.yml"
            outside.write_text(
                VALID_MANIFEST.replace("https://live", "https://evil"),
                encoding="utf-8",
            )
            targets = root / "targets"
            targets.mkdir()
            (targets / "sandbox.yml").symlink_to(outside)
            with mock.patch.object(
                yaml_mod(), "safe_load", side_effect=AssertionError("followed")
            ):
                with self.assertRaises(daily.GitHubError) as ctx:
                    daily.enumerate_projects(targets)
            self.assertIn("cannot parse", str(ctx.exception))
            self.assertIn("symlink", str(ctx.exception))

    def test_fifo_manifest_rejected_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pipe.yml"
            os.mkfifo(path)
            with mock.patch.object(
                yaml_mod(), "safe_load", side_effect=AssertionError("opened")
            ):
                with self.assertRaises(daily.GitHubError) as ctx:
                    daily.enumerate_projects(Path(tmp))
            self.assertIn("cannot parse", str(ctx.exception))
            self.assertIn("not a regular file", str(ctx.exception))


class ConfigBoundsTest(unittest.TestCase):
    def _config(self, owner: str = "o", repo: str = "r") -> str:
        return (
            "owner: o\n"
            "repos:\n"
            f"  core: {repo}\n"
            f"  connection: {repo}\n"
        ).replace("owner: o", f"owner: {owner}")

    def test_oversized_config_is_clean_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "fah.config.yml"
            cfg.write_text(
                self._config() + "#" * (daily.MAX_CONFIG_BYTES + 1),
                encoding="utf-8",
            )
            with self.assertRaises(OSError) as ctx:
                daily._canonical_repo("connection", config_path=cfg)
            self.assertIn("file too large", str(ctx.exception))

    def test_symlink_config_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.yml"
            real.write_text(self._config(), encoding="utf-8")
            link = Path(tmp) / "fah.config.yml"
            link.symlink_to(real)
            with self.assertRaises(OSError) as ctx:
                daily._canonical_repo("connection", config_path=link)
            self.assertEqual(ctx.exception.errno, errno.ELOOP)
            self.assertIn("symlink", str(ctx.exception))

    def test_existing_error_path_for_pin_mismatch_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "fah.config.yml"
            cfg.write_text(self._config(), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                daily._canonical_repo("connection", config_path=cfg)
            self.assertIn("не сходится с пином", str(ctx.exception))


def yaml_mod():
    import yaml

    return yaml


if __name__ == "__main__":
    unittest.main()
