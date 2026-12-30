"""Fail-closed payload-контракт publish/pr.py для не-dict head/base/pull.

Мутационная волна 6 (core#503): Mapping-guard'ы в guard_non_empty_pr,
assert_pr_head и ensure_up_to_date_branch не были покрыты тестами на битом
payload.  Не-dict head/base/pull не должен ронять их сырым AttributeError:
guard_non_empty_pr возвращает "", а assert_pr_head и
ensure_up_to_date_branch поднимают HeadSyncError.
"""
from __future__ import annotations

import unittest
from unittest import mock

from publish.pr import (
    HeadSyncError,
    assert_pr_head,
    ensure_up_to_date_branch,
    guard_non_empty_pr,
)

SHA = "a" * 40
TIP = "b" * 40


class GuardNonEmptyPrPayloadTest(unittest.TestCase):
    def test_non_mapping_head_is_empty_not_attribute_error(self) -> None:
        api = mock.Mock()
        api.branch_sha.return_value = TIP
        pr = {
            "number": 1,
            "head": "oops",
            "base": {"ref": "main", "sha": TIP},
        }
        self.assertEqual(
            guard_non_empty_pr(api, "o/r", pr, base_branch="main"), ""
        )
        api.branch_sha.assert_not_called()

    def test_non_mapping_base_is_ignored_with_valid_head(self) -> None:
        api = mock.Mock()
        api.branch_sha.return_value = TIP
        pr = {"number": 1, "head": {"sha": SHA}, "base": "oops"}
        self.assertEqual(guard_non_empty_pr(api, "o/r", pr), SHA)
        api.branch_sha.assert_not_called()


class AssertPrHeadPayloadTest(unittest.TestCase):
    def test_non_mapping_head_payload_is_api_error(self) -> None:
        api = mock.Mock()
        api.get_pull.return_value = {
            "number": 7,
            "state": "open",
            "head": "oops",
        }
        with self.assertRaises(HeadSyncError) as ctx:
            assert_pr_head(api, "o/r", 7, SHA)
        self.assertEqual(ctx.exception.classification, "api_error")
        self.assertIn("no head SHA", str(ctx.exception))

    def test_non_mapping_pull_payload_is_api_error(self) -> None:
        for payload in (None, "oops", []):
            with self.subTest(payload=payload):
                api = mock.Mock()
                api.get_pull.return_value = payload
                with self.assertRaises(HeadSyncError) as ctx:
                    assert_pr_head(api, "o/r", 7, SHA)
                self.assertEqual(ctx.exception.classification, "api_error")


class EnsureUpToDateBranchPayloadTest(unittest.TestCase):
    def test_non_mapping_pr_head_cannot_prove_branch(self) -> None:
        api = mock.Mock()
        api.get_pull.return_value = {
            "number": 7,
            "state": "open",
            "head": {"sha": SHA},
            "mergeable_state": "clean",
        }
        pr = {"number": 7, "head": "oops"}
        with self.assertRaises(HeadSyncError) as ctx:
            ensure_up_to_date_branch(
                api, "o/r", pr, head=SHA, timeout=0, poll=0
            )
        self.assertEqual(ctx.exception.classification, "branch_mismatch")
        api.put.assert_not_called()

    def test_non_mapping_pull_head_is_api_error(self) -> None:
        api = mock.Mock()
        api.get_pull.return_value = {
            "number": 7,
            "state": "open",
            "head": "oops",
        }
        pr = {"number": 7, "head": {"ref": "harness/issue-7", "sha": SHA}}
        with self.assertRaises(HeadSyncError) as ctx:
            ensure_up_to_date_branch(
                api, "o/r", pr, head=SHA, timeout=0, poll=0
            )
        self.assertEqual(ctx.exception.classification, "api_error")
        api.put.assert_not_called()

    def test_branch_falls_back_to_pr_head_mapping(self) -> None:
        api = mock.Mock()
        api.get_pull.return_value = {
            "number": 7,
            "state": "open",
            "head": {"sha": SHA},
            "mergeable_state": "clean",
        }
        pr = {"number": 7, "head": {"ref": "harness/from-pr", "sha": SHA}}
        head, fresh = ensure_up_to_date_branch(
            api, "o/r", pr, head=SHA, timeout=0, poll=0
        )
        self.assertEqual(head, SHA)
        self.assertEqual(fresh["head"]["sha"], SHA)
        api.put.assert_not_called()


if __name__ == "__main__":
    unittest.main()
