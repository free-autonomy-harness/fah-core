"""Терминальный give-up не перезаписывается поздними progress-записями.

Мета-ревью PR #269: в ``record_iteration_limit``/``record_approval`` проверка
give-up стояла ПОСЛЕ ``upsert_progress``, поэтому ``done=give-up`` мог быть
перезаписан на ``failed``/``approval`` до отказа от меток. Контракт после фикса:

- live-проверка give-up стоит до progress-записи (и до меток);
- ``upsert_progress(preserve_terminal=True)`` не даёт перезаписать уже
  записанный ``done=give-up`` даже при гонке между проверкой и записью.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publish import run as publish_run  # noqa: E402
from scripts import notify  # noqa: E402
from scripts.common import (  # noqa: E402
    GIVE_UP_LABEL,
    PROGRESS_MARKER,
    HarnessError,
    upsert_progress,
)

BOT = "free-autonomy-harness-bot[bot]"


def progress_comment(payload: dict, comment_id: int = 5) -> dict:
    return {
        "id": comment_id,
        "user": {"login": BOT},
        "body": f"## Harness: что происходит\n\n{PROGRESS_MARKER}\n```json\n"
        + json.dumps(payload)
        + "\n```\n",
    }


def make_issue(labels: list[str] | None = None) -> dict:
    return {
        "number": 9,
        "labels": [{"name": name} for name in (labels or [])],
    }


class UpsertProgressPreserveTerminalTest(unittest.TestCase):
    def _api(self, done_state: str) -> mock.Mock:
        api = mock.Mock()
        api.issue_comments.return_value = [
            progress_comment({"done": {"state": done_state, "detail": "x"}})
        ]
        return api

    def test_terminal_done_is_not_overwritten(self) -> None:
        api = self._api("give-up")
        with mock.patch.dict(os.environ, {"HARNESS_BOT_LOGIN": BOT}, clear=False):
            persisted = upsert_progress(
                api, "o/r", 9, preserve_terminal=True, done={"state": "failed"}
            )
        self.assertFalse(persisted)
        api.update_comment.assert_not_called()
        api.comment.assert_not_called()

    def test_terminal_done_blocks_side_updates_too(self) -> None:
        # Любая поздняя запись (не только done) не должна трогать progress
        # терминального issue: give_up_issue уже зафиксировал причину.
        api = self._api("give-up")
        with mock.patch.dict(os.environ, {"HARNESS_BOT_LOGIN": BOT}, clear=False):
            persisted = upsert_progress(
                api, "o/r", 9, preserve_terminal=True, verify={"state": "running"}
            )
        self.assertFalse(persisted)
        api.update_comment.assert_not_called()

    def test_explicit_give_up_write_is_allowed(self) -> None:
        api = self._api("give-up")
        with mock.patch.dict(os.environ, {"HARNESS_BOT_LOGIN": BOT}, clear=False):
            persisted = upsert_progress(
                api,
                "o/r",
                9,
                preserve_terminal=True,
                done={"state": "give-up", "detail": "уточнение причины"},
            )
        self.assertTrue(persisted)
        api.update_comment.assert_called_once()

    def test_non_terminal_progress_is_written(self) -> None:
        api = self._api("running")
        with mock.patch.dict(os.environ, {"HARNESS_BOT_LOGIN": BOT}, clear=False):
            persisted = upsert_progress(
                api, "o/r", 9, preserve_terminal=True, done={"state": "failed"}
            )
        self.assertTrue(persisted)
        api.update_comment.assert_called_once()


class RecordIterationLimitGiveUpOrderTest(unittest.TestCase):
    def test_live_give_up_skips_progress_and_labels(self) -> None:
        core = mock.Mock()
        core.get_issue.return_value = make_issue([GIVE_UP_LABEL])
        with mock.patch.object(publish_run, "upsert_progress") as progress:
            code = publish_run.record_iteration_limit(core, "o/core", 9, 6, None)
        self.assertEqual(code, 1)
        progress.assert_not_called()
        core.add_labels.assert_not_called()
        core.comment.assert_not_called()

    def test_live_read_error_skips_progress_and_labels(self) -> None:
        core = mock.Mock()
        core.get_issue.side_effect = HarnessError("network down")
        with mock.patch.object(publish_run, "upsert_progress") as progress:
            code = publish_run.record_iteration_limit(core, "o/core", 9, 6, None)
        self.assertEqual(code, 1)
        progress.assert_not_called()
        core.add_labels.assert_not_called()

    def test_terminal_progress_is_not_overwritten_by_failed(self) -> None:
        core = mock.Mock()
        core.get_issue.return_value = make_issue()
        core.issue_comments.return_value = [
            progress_comment({"done": {"state": "give-up", "detail": "причина"}})
        ]
        with mock.patch.dict(os.environ, {"HARNESS_BOT_LOGIN": BOT}, clear=False):
            code = publish_run.record_iteration_limit(core, "o/core", 9, 6, None)
        self.assertEqual(code, 1)
        core.update_comment.assert_not_called()
        core.add_labels.assert_not_called()


class RecordApprovalGiveUpOrderTest(unittest.TestCase):
    ARGS = dict(
        pr={"html_url": "https://example.invalid/pr/7"},
        approval_paths=["publish/run.py"],
        run_url=None,
    )

    def test_live_give_up_skips_progress_and_labels(self) -> None:
        core = mock.Mock()
        core.get_issue.return_value = make_issue([GIVE_UP_LABEL])
        with mock.patch.object(publish_run, "upsert_progress") as progress:
            publish_run.record_approval(core, "o/core", 9, **self.ARGS)
        progress.assert_not_called()
        core.add_labels.assert_not_called()
        core.comment.assert_not_called()

    def test_live_read_error_skips_progress_and_labels(self) -> None:
        core = mock.Mock()
        core.get_issue.side_effect = HarnessError("network down")
        with mock.patch.object(publish_run, "upsert_progress") as progress:
            publish_run.record_approval(core, "o/core", 9, **self.ARGS)
        progress.assert_not_called()
        core.add_labels.assert_not_called()

    def test_terminal_progress_is_not_overwritten_by_approval(self) -> None:
        core = mock.Mock()
        core.get_issue.return_value = make_issue()
        core.issue_comments.return_value = [
            progress_comment({"done": {"state": "give-up", "detail": "причина"}})
        ]
        with mock.patch.dict(os.environ, {"HARNESS_BOT_LOGIN": BOT}, clear=False):
            publish_run.record_approval(core, "o/core", 9, **self.ARGS)
        core.update_comment.assert_not_called()
        core.add_labels.assert_not_called()


class NotifyProgressOrderTest(unittest.TestCase):
    ARGS = [
        "--repo", "o/core",
        "--target", "sandbox",
        "--issue", "9",
        "--run-id", "123",
        "--work-repo", "o/work",
    ]

    def test_progress_write_after_give_up_cannot_clobber_terminal(self) -> None:
        # Первые две live-проверки чистые, третья (перед dispatch) видит
        # give-up; progress-запись между ними не должна перезаписать
        # done=give-up (preserve_terminal) и dispatch не выполняется.
        api = mock.Mock()
        api.get_issue.side_effect = [
            make_issue(),
            make_issue(),
            make_issue([GIVE_UP_LABEL]),
        ]
        api.issue_comments.return_value = [
            progress_comment({"done": {"state": "give-up", "detail": "причина"}})
        ]
        with (
            mock.patch.object(notify, "GitHub", return_value=api),
            mock.patch.dict(os.environ, {"HARNESS_BOT_LOGIN": BOT}, clear=False),
        ):
            code = notify.main(self.ARGS)
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        api.update_comment.assert_not_called()


if __name__ == "__main__":
    unittest.main()
