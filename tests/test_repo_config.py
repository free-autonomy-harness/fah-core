"""A-39: пин identity-карты owner/repos (образец STREAM_ANCHOR).

Карта живёт в fah.config.yml; REPO_ANCHOR + хеш в scripts/common.py —
единственное место значений. Дрейф конфига или карты = fail-closed.
"""
from __future__ import annotations

import unittest
from pathlib import Path

from scripts import common
from scripts.common import RepoConfigError

ROOT = Path(__file__).resolve().parents[1]


class RepoAnchorPinTest(unittest.TestCase):
    def test_anchor_exact_pin(self) -> None:
        self.assertEqual(
            common.REPO_ANCHOR,
            {
                "owner": "free-autonomy-harness",
                "repos": {
                    "core": "fah-core",
                    "manage": "fah-manage-settings",
                    "verify": "fah-verify",
                    "work": "fah-work",
                    "shell": "fah-shell",
                    "docs": "fah-docs",
                    "connection": "fah-connection",
                    "console": "fah-console",
                    "proxy": "fah-proxy",
                },
            },
        )
        self.assertEqual(
            common._repo_map_digest(
                common.REPO_ANCHOR["owner"], common.REPO_ANCHOR["repos"]
            ),
            common.REPO_MAP_SHA256,
        )

    def test_no_full_fah_literals_in_scripts(self) -> None:
        # Полный литерал owner/fah-* не должен жить ни в одном scripts/*.py:
        # значения даёт только canonical_repo() (common.py самодостаточно
        # хранит owner и bare-имена раздельно, daily.py — только хеш-пин).
        for path in sorted((ROOT / "scripts").glob("*.py")):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(
                "free-autonomy-harness/fah-", text, f"литерал в {path.name}"
            )

    def test_daily_pin_matches_common(self) -> None:
        from scripts import daily

        self.assertEqual(daily._REPO_MAP_SHA256, common.REPO_MAP_SHA256)
        self.assertEqual(
            daily.INTEGRATIONS_DEFAULT_REPO, common.canonical_repo("connection")
        )

    def test_canonical_repo_from_real_config(self) -> None:
        self.assertEqual(common.canonical_owner(), "free-autonomy-harness")
        self.assertEqual(
            common.canonical_repo("manage"),
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(
            common.canonical_repo("proxy"),
            "free-autonomy-harness/fah-proxy",
        )
        self.assertEqual(
            common.canonical_repo("fah-proxy"),
            "free-autonomy-harness/fah-proxy",
        )
        self.assertEqual(
            common.normalize_repo("free-autonomy-harness/fah-proxy"),
            "free-autonomy-harness/fah-proxy",
        )
        self.assertEqual(
            common.normalize_repo("fah-proxy"),
            "free-autonomy-harness/fah-proxy",
        )

    def test_repo_full_for_owner_comes_from_anchor_only(self) -> None:
        # Fallback имён репо в publish/dispatch/give_up/workflow-шагах:
        # owner произвольный (форк), имя роли — только из пина карты.
        self.assertEqual(
            common.repo_full_for_owner("o", "manage"),
            "o/fah-manage-settings",
        )
        self.assertEqual(
            common.repo_full_for_owner("x", "work"),
            "x/fah-work",
        )
        with self.assertRaises(RepoConfigError):
            common.repo_full_for_owner("o", "no-such-role")
        with self.assertRaises(RepoConfigError):
            common.repo_full_for_owner("", "manage")
        with self.assertRaises(RepoConfigError):
            common.repo_full_for_owner("o/x", "manage")

    def test_drift_and_unknown_role_raise(self) -> None:
        drift = {
            "owner": "free-autonomy-harness",
            "repos": dict(common.REPO_ANCHOR["repos"], core="fah-other"),
        }
        with self.assertRaises(RepoConfigError):
            common.canonical_repo("core", drift)
        with self.assertRaises(RepoConfigError):
            common.canonical_repo("no-such-role")
        with self.assertRaises(RepoConfigError):
            common.canonical_repo("core", {})

    def test_mutated_anchor_raises(self) -> None:
        bad_repos = dict(common.REPO_ANCHOR["repos"])
        bad_repos["extra"] = "fah-extra"
        with self.assertRaises(RepoConfigError):
            common.validate_repo_anchor(
                {"owner": common.REPO_ANCHOR["owner"], "repos": bad_repos}
            )
        with self.assertRaises(RepoConfigError):
            common.validate_repo_anchor(
                {"owner": "other-owner", "repos": common.REPO_ANCHOR["repos"]}
            )

    def test_normalize_repo_aliases(self) -> None:
        cfg = {
            "owner": common.REPO_ANCHOR["owner"],
            "repos": dict(common.REPO_ANCHOR["repos"]),
            "repo_aliases": {
                "free-autonomy-harness/fah-manage-settings-old": "manage",
                "harness-core": "core",
            },
        }
        self.assertEqual(
            common.normalize_repo("free-autonomy-harness/fah-manage-settings-old", cfg),
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(common.normalize_repo("harness-core", cfg), "free-autonomy-harness/fah-core")
        self.assertEqual(common.normalize_repo("owner/fain", cfg), "owner/fain")
        self.assertTrue(common.same_repo("harness-core", "free-autonomy-harness/fah-core", cfg))
        self.assertEqual(
            common.canonical_repo("free-autonomy-harness/fah-manage-settings-old", cfg),
            "free-autonomy-harness/fah-manage-settings",
        )
        bad = dict(cfg, repo_aliases={"free-autonomy-harness/old": "no-such-role"})
        with self.assertRaises(RepoConfigError):
            common.normalize_repo("free-autonomy-harness/old", bad)


if __name__ == "__main__":
    unittest.main()
