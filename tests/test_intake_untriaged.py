"""Тесты intake-untriaged: полностью unlabelled issue получает стартовый лейбл."""
from __future__ import annotations

import unittest
from unittest import mock

from scripts.intake_untriaged import decide_label, intake_untriaged_issues


def _issue(number, labels=None, association="OWNER", login="owner", is_pr=False):
    item = {
        "number": number,
        "labels": [{"name": label} for label in (labels or [])],
        "author_association": association,
        "user": {"login": login},
    }
    if is_pr:
        item["pull_request"] = {"url": "https://api.github.com/repos/o/r/pulls/1"}
    return item


class DecideLabelTest(unittest.TestCase):
    def test_owner_gets_task(self):
        self.assertEqual(decide_label("OWNER", "owner"), "harness:task")

    def test_member_gets_task(self):
        self.assertEqual(decide_label("MEMBER", "member"), "harness:task")

    def test_collaborator_gets_task(self):
        self.assertEqual(decide_label("COLLABORATOR", "collab"), "harness:task")

    def test_first_time_contributor_skipped(self):
        self.assertIsNone(decide_label("FIRST_TIME_CONTRIBUTOR", "stranger"))

    def test_none_association_skipped(self):
        self.assertIsNone(decide_label("NONE", "stranger"))


class IntakeUntriagedTest(unittest.TestCase):
    def test_unlabelled_owner_issue_gets_task(self):
        api = mock.Mock()
        api.list_issues.return_value = [_issue(322)]
        result = intake_untriaged_issues(api, "o/core")
        self.assertEqual(result, [322])
        api.add_labels.assert_called_once_with("o/core", 322, ["harness:task"])

    def test_issue_with_harness_label_skipped(self):
        api = mock.Mock()
        api.list_issues.return_value = [
            _issue(1, labels=["harness:task"]),
            _issue(2, labels=["harness:failed"]),
            _issue(3, labels=["harness:done"]),
        ]
        result = intake_untriaged_issues(api, "o/core")
        self.assertEqual(result, [])
        api.add_labels.assert_not_called()

    def test_issue_with_target_label_skipped(self):
        api = mock.Mock()
        api.list_issues.return_value = [_issue(1, labels=["target:fain"])]
        result = intake_untriaged_issues(api, "o/core")
        self.assertEqual(result, [])
        api.add_labels.assert_not_called()

    def test_pr_skipped(self):
        api = mock.Mock()
        api.list_issues.return_value = [_issue(1, is_pr=True)]
        result = intake_untriaged_issues(api, "o/core")
        self.assertEqual(result, [])
        api.add_labels.assert_not_called()

    def test_untrusted_author_skipped(self):
        api = mock.Mock()
        api.list_issues.return_value = [
            _issue(1, association="FIRST_TIME_CONTRIBUTOR", login="stranger")
        ]
        result = intake_untriaged_issues(api, "o/core")
        self.assertEqual(result, [])
        api.add_labels.assert_not_called()

    def test_idempotent_second_run_noop(self):
        """После первой выдачи issue имеет harness:task — второй pass no-op."""
        api = mock.Mock()
        api.list_issues.return_value = [
            _issue(322, labels=["harness:task"])
        ]
        result = intake_untriaged_issues(api, "o/core")
        self.assertEqual(result, [])
        api.add_labels.assert_not_called()

    def test_label_error_does_not_stop_other_issues(self):
        api = mock.Mock()
        api.list_issues.return_value = [_issue(1), _issue(2)]
        api.add_labels.side_effect = [Exception("api down"), None]
        result = intake_untriaged_issues(api, "o/core")
        self.assertEqual(result, [2])
        self.assertEqual(api.add_labels.call_count, 2)


if __name__ == "__main__":
    unittest.main()
