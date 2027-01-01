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
    resolve_authoritative_head,
    wait_for_checks,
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

    def test_non_mapping_pr_returns_empty_not_attribute_error(self) -> None:
        for pr in (None, "oops", [], 123):
            with self.subTest(pr=pr):
                api = mock.Mock()
                self.assertEqual(
                    guard_non_empty_pr(api, "o/r", pr, base_branch="main"), ""
                )
                api.branch_sha.assert_not_called()

    def test_non_str_head_sha_returns_empty(self) -> None:
        for bad_sha in (None, 123, True, ["a"], {"sha": SHA}):
            with self.subTest(bad_sha=bad_sha):
                api = mock.Mock()
                pr = {
                    "number": 1,
                    "head": {"sha": bad_sha},
                    "base": {"ref": "main", "sha": TIP},
                }
                self.assertEqual(
                    guard_non_empty_pr(api, "o/r", pr, base_branch="main"), ""
                )
                api.branch_sha.assert_not_called()

    def test_non_str_base_fields_ignored_with_valid_head(self) -> None:
        api = mock.Mock()
        pr = {
            "number": 1,
            "head": {"sha": SHA},
            "base": {"ref": 123, "sha": ["bad"]},
        }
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

    def test_empty_expected_sha_fails_closed(self) -> None:
        api = mock.Mock()
        api.get_pull.return_value = {
            "number": 7,
            "state": "open",
            "head": {"ref": "harness/issue-7", "sha": SHA},
        }
        with self.assertRaises(HeadSyncError) as ctx:
            assert_pr_head(api, "o/r", 7, "")
        self.assertEqual(ctx.exception.classification, "stale_api")

    def test_non_str_head_sha_fails_closed(self) -> None:
        for bad_sha in (None, 123, True):
            with self.subTest(bad_sha=bad_sha):
                api = mock.Mock()
                api.get_pull.return_value = {
                    "number": 7,
                    "state": "open",
                    "head": {"ref": "harness/issue-7", "sha": bad_sha},
                }
                with self.assertRaises(HeadSyncError):
                    assert_pr_head(api, "o/r", 7, SHA)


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

    def test_hostile_pr_number_fails_closed_as_api_error(self) -> None:
        bad_numbers = (
            None,
            True,
            False,
            "abc",
            float("inf"),
            float("nan"),
            "1" * 5000,
        )
        for bad_num in bad_numbers:
            with self.subTest(number=repr(bad_num)[:30]):
                api = mock.Mock()
                pr = {"number": bad_num, "head": {"ref": "harness/x", "sha": SHA}}
                with self.assertRaises(HeadSyncError) as ctx1:
                    ensure_up_to_date_branch(
                        api, "o/r", pr, head=SHA, timeout=0, poll=0
                    )
                self.assertEqual(ctx1.exception.classification, "api_error")
                with self.assertRaises(HeadSyncError) as ctx2:
                    resolve_authoritative_head(
                        api,
                        "o/r",
                        pr,
                        pushed_sha=SHA,
                        branch="harness/x",
                        timeout=0,
                        poll=0,
                        ls_remote=lambda *_: SHA,
                    )
                self.assertEqual(ctx2.exception.classification, "api_error")
                api.get_pull.assert_not_called()

    def test_non_mapping_pr_fails_closed_as_api_error(self) -> None:
        for pr in (None, "oops", []):
            with self.subTest(pr=pr):
                api = mock.Mock()
                with self.assertRaises(HeadSyncError) as ctx:
                    ensure_up_to_date_branch(
                        api, "o/r", pr, head=SHA, timeout=0, poll=0  # type: ignore[arg-type]
                    )
                self.assertEqual(ctx.exception.classification, "api_error")

    def test_poll_pull_non_mapping_payload_is_api_error(self) -> None:
        api = mock.Mock()
        api.get_pull.side_effect = [
            {
                "number": 7,
                "state": "open",
                "head": {"ref": "harness/issue-7", "sha": SHA},
                "mergeable_state": "unknown",
            },
            "oops",
        ]
        pr = {"number": 7, "head": {"ref": "harness/issue-7", "sha": SHA}}
        with self.assertRaises(HeadSyncError) as ctx:
            ensure_up_to_date_branch(
                api, "o/r", pr, head=SHA, timeout=1, poll=0
            )
        self.assertEqual(ctx.exception.classification, "api_error")
        api.put.assert_not_called()

    def test_compare_non_mapping_payload_is_api_error(self) -> None:
        api = mock.Mock()
        api.get_pull.return_value = {
            "number": 7,
            "state": "open",
            "head": {"ref": "harness/issue-7", "sha": SHA},
        }
        api.get.return_value = ["oops"]
        pr = {"number": 7, "head": {"ref": "harness/issue-7", "sha": SHA}}
        with self.assertRaises(HeadSyncError) as ctx:
            resolve_authoritative_head(
                api,
                "o/r",
                pr,
                pushed_sha=SHA,
                branch="harness/issue-7",
                timeout=0,
                poll=0,
                ls_remote=lambda *_: TIP,
            )
        self.assertEqual(ctx.exception.classification, "api_error")


class WaitForChecksPayloadTest(unittest.TestCase):
    def test_non_dict_check_runs_and_non_mapping_pull_do_not_crash(self) -> None:
        api = mock.Mock()
        api.get_pull.return_value = "oops"
        api.statuses.return_value = []
        api.check_runs.return_value = [None, "oops"]
        with mock.patch("publish.pr.time.monotonic", side_effect=[0.0, 0.5, 2.0]):
            ok, msg = wait_for_checks(
                api,
                "o/r",
                SHA,
                require_native_ci=False,
                timeout=1,
                poll=0,
                pr_number=7,
            )
        self.assertFalse(ok)
        self.assertIn("timeout", msg)
        api.get_pull.assert_called()
        api.check_runs.assert_called()


if __name__ == "__main__":
    unittest.main()
