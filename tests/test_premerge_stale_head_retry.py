"""Bounded stale-head retry before meta-review dispatch (read-after-write lag)."""
from __future__ import annotations

import os
import unittest
from unittest import mock

from publish.pr import HeadSyncError
from scripts import premerge_gate as premerge_gate_module
from scripts.premerge_gate import (
    DEFAULT_STALE_HEAD_RETRIES,
    DEFAULT_STALE_HEAD_RETRY_DELAY_SECONDS,
    STALE_HEAD_RETRIES_ENV,
    STALE_HEAD_RETRY_DELAY_ENV,
    _stale_head_retry_config,
    dispatch_and_wait_meta_review,
)

HEAD = "a" * 40
OLD_HEAD = "b" * 40
VERIFY_REPO = "o/verify"
TARGET_REPO = "o/target"
HEAD_REF = "harness/issue-7"
REVIEWER_APP_ID = "4242"


def pr_payload(head: str = HEAD, ref: str = HEAD_REF, state: str = "open") -> dict:
    return {
        "state": state,
        "head": {"sha": head, "ref": ref},
    }


class StaleHeadTarget:
    """get_pull returns a scripted sequence; check_runs yields a fresh run."""

    def __init__(self, pull_results: list) -> None:
        self.pull_results = list(pull_results)
        self.pull_calls: list[tuple[str, int]] = []
        self.check_calls = 0

    def get_pull(self, repo: str, number: int) -> dict:
        self.pull_calls.append((repo, number))
        if len(self.pull_results) > 1:
            return self.pull_results.pop(0)
        return self.pull_results[0]

    def check_runs(self, repo: str, head_sha: str) -> list[dict]:
        self.check_calls += 1
        if self.check_calls == 1:
            return []
        return [
            {
                "id": 501,
                "name": "meta-review",
                "head_sha": HEAD,
                "status": "completed",
                "conclusion": "success",
                "details_url": f"https://github.com/{VERIFY_REPO}/actions/runs/1/job/2",
                "app": {"id": int(REVIEWER_APP_ID)},
            }
        ]


class RaisingPullTarget:
    def __init__(self) -> None:
        self.pull_calls = 0

    def get_pull(self, repo: str, number: int) -> dict:
        self.pull_calls += 1
        raise RuntimeError("api boom")

    def check_runs(self, repo: str, head_sha: str) -> list[dict]:
        raise AssertionError("check_runs must not be reached")


class FakeVerify:
    def __init__(self) -> None:
        self.posts: list[tuple[str, dict]] = []

    def post(self, path: str, payload: dict) -> None:
        self.posts.append((path, payload))


class StaleHeadRetryTest(unittest.TestCase):
    def _dispatch(self, target, *, sleep_mock, env_map=None):
        env_map = env_map or {
            STALE_HEAD_RETRIES_ENV: "2",
            STALE_HEAD_RETRY_DELAY_ENV: "0.05",
        }
        verify = FakeVerify()
        with (
            mock.patch.dict(os.environ, env_map, clear=False),
            mock.patch.object(premerge_gate_module, "GitHub", return_value=verify),
            mock.patch.object(
                premerge_gate_module.time, "sleep", sleep_mock
            ),
        ):
            result = dispatch_and_wait_meta_review(
                target,
                VERIFY_REPO,
                "verify-token",
                TARGET_REPO,
                7,
                HEAD,
                timeout=1,
                poll=0,
                reviewer_app_id=REVIEWER_APP_ID,
                issue_repo=TARGET_REPO,
                issue_number=7,
                head_ref=HEAD_REF,
            )
        return result, verify

    def test_stale_then_fresh_dispatches_once_with_retries_recorded(self) -> None:
        target = StaleHeadTarget([pr_payload(head=OLD_HEAD), pr_payload(head=HEAD)])
        sleeps: list[float] = []
        result, verify = self._dispatch(
            target, sleep_mock=lambda s: sleeps.append(s)
        )
        self.assertEqual(result["id"], 501)
        self.assertEqual(
            target.pull_calls, [(TARGET_REPO, 7), (TARGET_REPO, 7)]
        )
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 0.05)
        self.assertEqual(len(verify.posts), 1)
        _, payload = verify.posts[0]
        self.assertEqual(payload["client_payload"]["head_sha"], HEAD)

    def test_stale_always_raises_stale_api_after_bounded_reads(self) -> None:
        target = StaleHeadTarget([pr_payload(head=OLD_HEAD)])
        sleeps: list[float] = []
        with self.assertRaises(HeadSyncError) as raised:
            self._dispatch(target, sleep_mock=lambda s: sleeps.append(s))
        error = raised.exception
        self.assertEqual(error.classification, "stale_api")
        self.assertEqual(len(target.pull_calls), 3)
        self.assertEqual(len(sleeps), 2)
        self.assertAlmostEqual(sleeps[0], 0.05)
        self.assertAlmostEqual(sleeps[1], 0.10)
        message = str(error)
        self.assertIn("after 3 attempts", message)
        self.assertIn(f"payload={HEAD}", message)
        self.assertIn(f"api={OLD_HEAD}", message)
        self.assertIn("reviewer was not dispatched", message)

    def test_head_ref_mismatch_fails_immediately_without_retry(self) -> None:
        target = StaleHeadTarget(
            [pr_payload(head=HEAD, ref="harness/issue-other")]
        )
        sleeps: list[float] = []
        with self.assertRaises(HeadSyncError) as raised:
            self._dispatch(target, sleep_mock=lambda s: sleeps.append(s))
        self.assertEqual(raised.exception.classification, "branch_mismatch")
        self.assertEqual(len(target.pull_calls), 1)
        self.assertEqual(sleeps, [])

    def test_closed_pr_fails_immediately_without_retry(self) -> None:
        target = StaleHeadTarget([pr_payload(head=OLD_HEAD, state="closed")])
        sleeps: list[float] = []
        with self.assertRaises(HeadSyncError) as raised:
            self._dispatch(target, sleep_mock=lambda s: sleeps.append(s))
        self.assertEqual(raised.exception.classification, "pr_closed")
        self.assertEqual(len(target.pull_calls), 1)
        self.assertEqual(sleeps, [])

    def test_api_error_fails_immediately_without_retry(self) -> None:
        target = RaisingPullTarget()
        sleeps: list[float] = []
        with self.assertRaises(HeadSyncError) as raised:
            self._dispatch(target, sleep_mock=lambda s: sleeps.append(s))
        self.assertEqual(raised.exception.classification, "api_error")
        self.assertEqual(target.pull_calls, 1)
        self.assertEqual(sleeps, [])

    def test_malformed_payload_fails_immediately_without_retry(self) -> None:
        target = StaleHeadTarget(["not-a-mapping"])
        sleeps: list[float] = []
        with self.assertRaises(HeadSyncError) as raised:
            self._dispatch(target, sleep_mock=lambda s: sleeps.append(s))
        self.assertEqual(raised.exception.classification, "api_error")
        self.assertEqual(len(target.pull_calls), 1)
        self.assertEqual(sleeps, [])


class StaleHeadRetryConfigTest(unittest.TestCase):
    def test_defaults_without_env(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            for name in (
                STALE_HEAD_RETRIES_ENV,
                STALE_HEAD_RETRY_DELAY_ENV,
            ):
                os.environ.pop(name, None)
            self.assertEqual(
                _stale_head_retry_config(),
                (
                    DEFAULT_STALE_HEAD_RETRIES,
                    DEFAULT_STALE_HEAD_RETRY_DELAY_SECONDS,
                ),
            )

    def test_valid_env_overrides(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                STALE_HEAD_RETRIES_ENV: "3",
                STALE_HEAD_RETRY_DELAY_ENV: "1.5",
            },
            clear=False,
        ):
            self.assertEqual(_stale_head_retry_config(), (3, 1.5))

    def test_garbage_env_falls_back_to_defaults(self) -> None:
        for bad in ("abc", "-1", "nan", "inf", "100500", "0.0001", "100"):
            with mock.patch.dict(
                os.environ,
                {
                    STALE_HEAD_RETRIES_ENV: bad,
                    STALE_HEAD_RETRY_DELAY_ENV: bad,
                },
                clear=False,
            ):
                self.assertEqual(
                    _stale_head_retry_config(),
                    (
                        DEFAULT_STALE_HEAD_RETRIES,
                        DEFAULT_STALE_HEAD_RETRY_DELAY_SECONDS,
                    ),
                    bad,
                )

    def test_zero_retries_disables_retry_and_fails_closed(self) -> None:
        target = StaleHeadTarget([pr_payload(head=OLD_HEAD)])
        sleeps: list[float] = []
        verify = FakeVerify()
        with (
            mock.patch.dict(
                os.environ,
                {STALE_HEAD_RETRIES_ENV: "0"},
                clear=False,
            ),
            mock.patch.object(premerge_gate_module, "GitHub", return_value=verify),
            mock.patch.object(premerge_gate_module.time, "sleep", lambda s: sleeps.append(s)),
        ):
            with self.assertRaises(HeadSyncError) as raised:
                dispatch_and_wait_meta_review(
                    target,
                    VERIFY_REPO,
                    "verify-token",
                    TARGET_REPO,
                    7,
                    HEAD,
                    timeout=1,
                    poll=0,
                    reviewer_app_id=REVIEWER_APP_ID,
                    issue_repo=TARGET_REPO,
                    issue_number=7,
                    head_ref=HEAD_REF,
                )
        self.assertEqual(raised.exception.classification, "stale_api")
        self.assertEqual(len(target.pull_calls), 1)
        self.assertEqual(sleeps, [])


if __name__ == "__main__":
    unittest.main()
