from __future__ import annotations

import unittest
from unittest import mock

from publish.merge import merge_pr, wait_for_ref
from scripts.common import GitHubError, HarnessError


class FakeApi:
    def __init__(
        self,
        *,
        ref_sha: str = "",
        compare: str | None = None,
        pull: dict | None = None,
        merge_results: list | None = None,
    ) -> None:
        self.ref_sha = ref_sha
        self.compare = compare
        self.pull = pull or {}
        self.merge_results = list(merge_results or [])

    def get(self, path: str):
        if "/git/ref/heads/" in path:
            return {"object": {"sha": self.ref_sha}}
        if "/compare/" in path:
            if self.compare is None:
                raise GitHubError(404, "Not Found", path)
            return {"status": self.compare}
        raise AssertionError(path)

    def merge_pull(self, repo, number, sha, **kwargs):
        item = self.merge_results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get_pull(self, repo, number):
        return self.pull


class WaitForRefTest(unittest.TestCase):
    def test_exact_tip_matches(self) -> None:
        api = FakeApi(ref_sha="a" * 40)
        self.assertTrue(wait_for_ref(api, "o/r", "main", "a" * 40, timeout=1, poll=0))

    def test_merge_sha_as_ancestor_of_tip(self) -> None:
        # После нашего merge в ветку приехал ещё один: tip != merge_sha,
        # но merge_sha — предок tip (compare ahead).
        api = FakeApi(ref_sha="b" * 40, compare="ahead")
        with mock.patch("publish.merge.time.sleep"):
            self.assertTrue(wait_for_ref(api, "o/r", "main", "a" * 40, timeout=1, poll=0))

    def test_diverged_ref_is_not_merged(self) -> None:
        api = FakeApi(ref_sha="b" * 40, compare="diverged")
        with mock.patch("publish.merge.time.sleep"):
            self.assertFalse(wait_for_ref(api, "o/r", "main", "a" * 40, timeout=0.01, poll=0))


class MergePrTest(unittest.TestCase):
    def test_retry_after_already_merged_returns_success(self) -> None:
        # Merge API выполнился, но retry получил 405: PR уже merged.
        api = FakeApi(pull={"merged": True, "merge_commit_sha": "c" * 40})
        api.merge_results = [HarnessError("HTTP 405: Pull Request is not mergeable")]
        with mock.patch("publish.merge.time.sleep"):
            result = merge_pr(api, "o/r", 7, "a" * 40)
        self.assertTrue(result["merged"])
        self.assertEqual(result["sha"], "c" * 40)
        self.assertTrue(result.get("already_merged"))

    def test_retry_then_success(self) -> None:
        api = FakeApi()
        api.merge_results = [
            {"merged": False, "message": "not yet"},
            {"merged": True, "sha": "c" * 40},
        ]
        with mock.patch("publish.merge.time.sleep"):
            result = merge_pr(api, "o/r", 7, "a" * 40)
        self.assertTrue(result["merged"])

    def test_all_attempts_failed_raises(self) -> None:
        api = FakeApi()
        api.merge_results = [
            {"merged": False, "message": "no"},
            {"merged": False, "message": "no"},
            {"merged": False, "message": "no"},
        ]
        with mock.patch("publish.merge.time.sleep"):
            with self.assertRaises(HarnessError):
                merge_pr(api, "o/r", 7, "a" * 40)


if __name__ == "__main__":
    unittest.main()
