"""P2.1: счётчик ошибок — per issue, а не глобальный.

Ключевой инвариант: ошибка issue A не меняет счётчик issue B, а две ошибки
в одной issue блокируют только её.
"""
from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    STATE_MARKER,
    GitHub,
    HarnessError,
    parse_state_comment,
    state_comment,
)
from scripts.failures import (  # noqa: E402
    BLOCK_AFTER,
    GLOBAL_PAUSE_AFTER,
    increment_failure,
    read_failures,
    reset_failures,
    write_failures,
)


class FakeGitHub:
    """Минимальный GitHub: комментарии issue + переменные + лейблы."""

    def __init__(self) -> None:
        self.comments: dict[int, list[dict]] = {}
        self.variables: dict[str, str] = {}
        self.labels: dict[int, list[str]] = {}
        self.issue_body: dict[int, str] = {}
        self._next_id = 1000

    # --- comments ---
    def issue_comments(self, repo: str, issue: int) -> list[dict]:
        return list(self.comments.get(issue, []))

    def comment(self, repo: str, issue: int, body: str) -> dict:
        self._next_id += 1
        item = {
            "id": self._next_id,
            "body": body,
            "user": {"login": "free-autonomy-harness-bot[bot]"},
        }
        self.comments.setdefault(issue, []).append(item)
        return item

    def update_comment(self, repo: str, comment_id: int, body: str) -> dict:
        for issue, items in self.comments.items():
            for item in items:
                if item["id"] == comment_id:
                    item["body"] = body
                    return item
        raise AssertionError(f"comment {comment_id} not found")

    # --- issue ---
    def get_issue(self, repo: str, issue: int) -> dict:
        return {"number": issue, "body": self.issue_body.get(issue, "")}

    def update_issue(self, repo: str, issue: int, body: str = "") -> dict:
        self.issue_body[issue] = body
        return {}

    # --- variables ---
    def get_variable(self, repo: str, name: str) -> str:
        return self.variables.get(name, "")

    def set_variable(self, repo: str, name: str, value: str) -> dict:
        self.variables[name] = value
        return {}

    # --- labels ---
    def add_labels(self, repo: str, issue: int, labels: list[str]) -> list[dict]:
        current = self.labels.setdefault(issue, [])
        for label in labels:
            if label not in current:
                current.append(label)
        return []

    def remove_label(self, repo: str, issue: int, label: str) -> None:
        if issue in self.labels and label in self.labels[issue]:
            self.labels[issue].remove(label)


class PerIssueFailuresTest(unittest.TestCase):
    def test_failure_counter_starts_at_zero(self) -> None:
        gh = FakeGitHub()  # type: ignore[arg-type]
        self.assertEqual(read_failures(gh, "o/core", 14), 0)

    def test_increment_is_per_issue(self) -> None:
        gh = FakeGitHub()  # type: ignore[arg-type]
        increment_failure(gh, "o/core", 14)
        increment_failure(gh, "o/core", 14)
        self.assertEqual(read_failures(gh, "o/core", 14), 2)
        # issue B не затронута падением issue A
        self.assertEqual(read_failures(gh, "o/core", 15), 0)

    def test_success_resets_only_own_counter(self) -> None:
        gh = FakeGitHub()  # type: ignore[arg-type]
        increment_failure(gh, "o/core", 14)
        increment_failure(gh, "o/core", 15)
        reset_failures(gh, "o/core", 14)
        self.assertEqual(read_failures(gh, "o/core", 14), 0)
        self.assertEqual(read_failures(gh, "o/core", 15), 1)

    def test_counter_keeps_other_state_fields(self) -> None:
        gh = FakeGitHub()  # type: ignore[arg-type]
        gh.comment(
            "o/core",
            14,
            state_comment({"iteration": 3, "finished": False, "plan": ["шаг"]}),
        )
        increment_failure(gh, "o/core", 14)
        body = gh.comments[14][-1]["body"]
        self.assertIn('"failures": 1', body)
        self.assertIn('"iteration": 3', body)
        self.assertIn('"plan"', body)

    def test_counter_ignores_comments_of_other_users(self) -> None:
        gh = FakeGitHub()  # type: ignore[arg-type]
        gh.comments[14] = [
            {
                "id": 1,
                "body": state_comment({"failures": 99}),
                "user": {"login": "random-user"},
            }
        ]
        self.assertEqual(read_failures(gh, "o/core", 14), 0)

    def test_state_comment_renders_failures(self) -> None:
        body = state_comment({"failures": 2})
        self.assertIn("Ошибок подряд в этой задаче: **2**", body)

    def test_state_comment_renders_infinite_failures_as_zero(self) -> None:
        """Infinity из json.loads: int() → OverflowError, а не трейсбек."""
        body = state_comment({"failures": float("inf")})
        self.assertIn("Ошибок подряд в этой задаче: **0**", body)

    def test_read_failures_tolerates_infinite_counter(self) -> None:
        """Счётчик Infinity в state-комментарии читается как 0, без падения."""
        gh = FakeGitHub()  # type: ignore[arg-type]
        gh.comments[14] = [
            {
                "id": 1,
                "body": f"text\n\n{STATE_MARKER}\n```json\n{{\"failures\": Infinity}}\n```\n",
                "user": {"login": "free-autonomy-harness-bot[bot]"},
            }
        ]
        self.assertEqual(read_failures(gh, "o/core", 14), 0)

    def test_thresholds(self) -> None:
        self.assertEqual(BLOCK_AFTER, 2)
        self.assertGreater(GLOBAL_PAUSE_AFTER, BLOCK_AFTER)


class FailureStateReadErrorTest(unittest.TestCase):
    """Fail-open state wipe: transient ошибка чтения не должна терять state."""

    STATE = {"iteration": 3, "plan": ["a"], "finished": True, "failures": 2}

    def _seeded(self) -> tuple[FakeGitHub, int]:
        gh = FakeGitHub()  # type: ignore[arg-type]
        gh.comment("o/core", 14, state_comment(dict(self.STATE)))
        comment_id = gh.comments[14][0]["id"]
        return gh, comment_id

    def _fail_once_then_return(self, gh: FakeGitHub) -> None:
        original = gh.issue_comments
        calls = {"n": 0}

        def flaky(repo: str, issue: int) -> list[dict]:
            calls["n"] += 1
            if calls["n"] == 1:
                raise HarnessError("GitHub API 502: transient")
            return original(repo, issue)

        gh.issue_comments = flaky  # type: ignore[method-assign]

    def test_increment_read_error_does_not_overwrite_state(self) -> None:
        gh, comment_id = self._seeded()
        self._fail_once_then_return(gh)
        with self.assertRaises(HarnessError):
            increment_failure(gh, "o/core", 14)
        body = gh.comments[14][0]["body"]
        self.assertEqual(gh.comments[14][0]["id"], comment_id)
        self.assertEqual(len(gh.comments[14]), 1)
        parsed = parse_state_comment(body)
        self.assertEqual(parsed, self.STATE)
        self.assertNotIn('"failures": 1', body)

    def test_reset_read_error_does_not_overwrite_state(self) -> None:
        gh, _ = self._seeded()
        self._fail_once_then_return(gh)
        self.assertEqual(reset_failures(gh, "o/core", 14), 0)
        self.assertEqual(len(gh.comments[14]), 1)
        self.assertEqual(parse_state_comment(gh.comments[14][0]["body"]), self.STATE)

    def test_reset_read_error_skips_upsert(self) -> None:
        import scripts.failures as failures_mod

        gh, _ = self._seeded()
        gh.issue_comments = mock.Mock(side_effect=HarnessError("GitHub API 502"))
        with mock.patch.object(failures_mod, "upsert_state") as upsert:
            self.assertEqual(reset_failures(gh, "o/core", 14), 0)
        upsert.assert_not_called()

    def test_increment_preserves_state_fields_normal_path(self) -> None:
        gh, _ = self._seeded()
        increment_failure(gh, "o/core", 14)
        body = gh.comments[14][0]["body"]
        parsed = parse_state_comment(body)
        self.assertEqual(parsed.get("failures"), 3)
        self.assertEqual(parsed.get("iteration"), 3)
        self.assertEqual(parsed.get("plan"), ["a"])
        self.assertTrue(parsed.get("finished"))

    def test_increment_without_state_comment_creates_it(self) -> None:
        gh = FakeGitHub()  # type: ignore[arg-type]
        self.assertEqual(increment_failure(gh, "o/core", 14), 1)
        self.assertEqual(len(gh.comments[14]), 1)
        self.assertEqual(parse_state_comment(gh.comments[14][0]["body"]).get("failures"), 1)


class PublishFailureSemanticsTest(unittest.TestCase):
    """publish.record_failure: блокируется только своя issue."""

    def _publish(self):
        import publish.run as prun

        return prun

    def test_record_failure_blocks_only_that_issue(self) -> None:
        prun = self._publish()
        gh = FakeGitHub()  # type: ignore[arg-type]

        with mock.patch.object(prun, "increment_failure", side_effect=[1, 2]):
            prun.record_failure(gh, "o/core", 14, "verify failed")
            prun.record_failure(gh, "o/core", 14, "verify failed again")

        self.assertIn("harness:blocked", gh.labels.get(14, []))
        # Глобальная пауза на двух ошибках одной issue НЕ включается:
        # остальные issue продолжают работать.
        self.assertNotEqual(gh.variables.get("HARNESS_PAUSED"), "true")
        # Агрегат для health растёт.
        self.assertEqual(gh.variables.get("HARNESS_FAILURES"), "2")

    def test_record_failure_keeps_other_issue_untouched(self) -> None:
        prun = self._publish()
        gh = FakeGitHub()  # type: ignore[arg-type]

        with mock.patch.object(prun, "increment_failure", side_effect=[1, 1]):
            prun.record_failure(gh, "o/core", 14, "boom")
            prun.record_failure(gh, "o/core", 15, "boom")

        self.assertNotIn("harness:blocked", gh.labels.get(14, []))
        self.assertNotIn("harness:blocked", gh.labels.get(15, []))

    def test_record_failure_tolerates_garbage_global_counter(self) -> None:
        """HARNESS_FAILURES испорчен вручную — publish не падает, считаем от нуля."""
        prun = self._publish()
        gh = FakeGitHub()  # type: ignore[arg-type]
        gh.variables["HARNESS_FAILURES"] = "garbage!!"

        rc = prun.record_failure(gh, "o/core", 14, "boom")

        self.assertEqual(rc, 1)
        self.assertEqual(gh.variables.get("HARNESS_FAILURES"), "1")
        self.assertIn("harness:failed", gh.labels.get(14, []))


if __name__ == "__main__":
    unittest.main()
