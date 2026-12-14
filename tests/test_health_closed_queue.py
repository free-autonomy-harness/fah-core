"""Ретро-repair stale queued на закрытых done-issue (инцидент #180)."""
from __future__ import annotations

import unittest
from unittest import mock

from scripts import health


class RepairClosedQueueTest(unittest.TestCase):
    def setUp(self) -> None:
        self.api = mock.MagicMock()
        self.api.issue_comments.return_value = [{"body": "progress"}]
        self.api.list_issues.return_value = [
            {"number": 180, "state": "closed"},
        ]

    def test_closed_done_issue_is_repaired_with_bounded_scan(self) -> None:
        done = {"state": "done", "detail": "merged"}
        progress = {
            "queued": {"state": "running", "detail": "ожидает свободный dispatch"},
            "done": done,
        }
        with mock.patch.object(health, "load_progress", return_value=progress), \
                mock.patch.object(health, "upsert_progress") as upsert:
            self.assertEqual(health.repair_closed_queue(self.api, "o/core"), [180])
        self.api.list_issues.assert_called_once_with(
            "o/core",
            labels="harness:done",
            state="all",
            sort="updated",
            direction="desc",
            limit=20,
        )
        upsert.assert_called_once_with(self.api, "o/core", 180, done=done)

    def test_open_issue_is_not_touched(self) -> None:
        self.api.list_issues.return_value = [{"number": 180, "state": "open"}]
        with mock.patch.object(health, "load_progress") as load:
            self.assertEqual(health.repair_closed_queue(self.api, "o/core"), [])
        load.assert_not_called()

    def test_only_exact_stale_queue_is_repaired(self) -> None:
        cases = [
            {"state": "running", "detail": "ручной retry"},
            {"state": "done", "detail": "ожидает свободный dispatch"},
            {"state": "pending", "detail": "ожидает свободный dispatch"},
        ]
        for queued in cases:
            with self.subTest(queued=queued):
                progress = {"queued": queued, "done": {"state": "done"}}
                with mock.patch.object(health, "load_progress", return_value=progress), \
                        mock.patch.object(health, "upsert_progress") as upsert:
                    self.assertEqual(health.repair_closed_queue(self.api, "o/core"), [])
                upsert.assert_not_called()

    def test_unfinished_done_stage_is_not_repaired(self) -> None:
        progress = {
            "queued": {"state": "running", "detail": "ожидает свободный dispatch"},
            "done": {"state": "running"},
        }
        with mock.patch.object(health, "load_progress", return_value=progress), \
                mock.patch.object(health, "upsert_progress") as upsert:
            self.assertEqual(health.repair_closed_queue(self.api, "o/core"), [])
        upsert.assert_not_called()

    def test_terminal_done_states_are_supported(self) -> None:
        for state in ("done", "failed", "skipped", "give-up"):
            with self.subTest(state=state):
                progress = {
                    "queued": {"state": "running", "detail": "ожидает свободный dispatch"},
                    "done": {"state": state},
                }
                with mock.patch.object(health, "load_progress", return_value=progress), \
                        mock.patch.object(health, "upsert_progress"):
                    self.assertEqual(health.repair_closed_queue(self.api, "o/core"), [180])


if __name__ == "__main__":
    unittest.main()
