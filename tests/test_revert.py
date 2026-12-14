from __future__ import annotations

import unittest

from publish.revert import _ensure_revert_pr
from scripts.common import HarnessError


class FakeApi:
    def __init__(self, pulls=None, create_error=None) -> None:
        self.pulls = list(pulls or [])
        self.create_error = create_error
        self.created: list[dict] = []
        self.deleted: list[str] = []

    def list_pulls(self, repo, state="open", base="main"):
        return [
            pr for pr in self.pulls if (pr.get("base") or {}).get("ref") == base
        ]

    def create_pull(self, repo, title, head, base, body):
        if self.create_error is not None:
            raise self.create_error
        pr = {"number": 5, "head": {"ref": head}, "base": {"ref": base}}
        self.created.append(pr)
        return pr

    def delete_branch(self, repo, branch):
        self.deleted.append(branch)


class EnsureRevertPrTest(unittest.TestCase):
    def test_existing_open_pr_is_reused(self) -> None:
        existing = {"number": 4, "head": {"ref": "harness/revert-abc"}, "base": {"ref": "main"}}
        api = FakeApi([existing])
        pr = _ensure_revert_pr(
            api, "o/r", "main", "harness/revert-abc", title="t", body="b"
        )
        self.assertIs(pr, existing)
        self.assertEqual(api.created, [])

    def test_new_pr_is_created(self) -> None:
        api = FakeApi()
        pr = _ensure_revert_pr(
            api, "o/r", "main", "harness/revert-abc", title="t", body="b"
        )
        self.assertEqual(pr["number"], 5)
        self.assertEqual(len(api.created), 1)

    def test_create_race_returns_visible_pr(self) -> None:
        # create_pull упал, но PR уже появился (параллельный retry) — берём его.
        api = FakeApi(create_error=HarnessError("already exists"))
        api.pulls = [
            {"number": 6, "head": {"ref": "harness/revert-abc"}, "base": {"ref": "main"}}
        ]
        pr = _ensure_revert_pr(
            api, "o/r", "main", "harness/revert-abc", title="t", body="b"
        )
        self.assertEqual(pr["number"], 6)

    def test_orphan_branch_is_deleted_before_failing(self) -> None:
        api = FakeApi(create_error=HarnessError("validation failed"))
        with self.assertRaises(HarnessError):
            _ensure_revert_pr(
                api, "o/r", "main", "harness/revert-abc", title="t", body="b"
            )
        self.assertEqual(api.deleted, ["harness/revert-abc"])


if __name__ == "__main__":
    unittest.main()
