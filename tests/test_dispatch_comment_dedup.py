"""Один комментарий — одно применение: event-путь + rescue-скан (2026-12-11).

На `issue_comment` dispatch применял `/harness …` дважды: сначала
`apply_comment_command(event)`, потом `rescue_comment_commands` видел тот же
комментарий как «свежий» (он выше watermark) и применял его повторно —
лишние `get_issue`/`add_labels`/`upsert_progress`. Теперь id комментария
события передаётся в rescue как `skip_comment_id`: скан его не применяет,
но watermark считает по полному списку комментариев (event-путь уже
обработал его), поэтому повторного применения на следующем прогоне нет.
Остальные свежие команды rescue по-прежнему применяет.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import dispatch  # noqa: E402

WATERMARK_VAR = "HARNESS_COMMENT_WATERMARK"
EVENT_COMMENT_ID = 130


def repo_comment(comment_id: int, number: int, body: str) -> dict:
    return {
        "id": comment_id,
        "issue_url": f"https://api.github.com/repos/o/r/issues/{number}",
        "body": body,
        "created_at": "2026-12-11T12:00:00Z",
        "author_association": "OWNER",
        "user": {"login": "alice", "type": "User"},
    }


def issue(number: int, labels: list[str]) -> dict:
    return {
        "number": number,
        "title": f"[core] задача {number}",
        "created_at": "2026-12-10T09:00:00Z",
        "updated_at": "2026-12-10T09:00:00Z",
        "author_association": "OWNER",
        "user": {"login": "alice"},
        "labels": [{"name": name} for name in labels],
    }


def comment_event(comment_id: int, number: int, body: str) -> dict:
    return {
        "issue": {"number": number},
        "comment": {
            "id": comment_id,
            "body": body,
            "author_association": "OWNER",
            "user": {"login": "alice", "type": "User"},
        },
    }


class RescueSkipCommentTest(unittest.TestCase):
    """rescue_comment_commands(skip_comment_id=…): пропуск без потери watermark."""

    def setUp(self) -> None:
        self.api = mock.Mock()
        self.api.issue_comments.return_value = []

    def _issues(self, repo: str, number: int) -> dict:
        labels = {
            48: ["harness:failed", "target:core"],
            49: ["target:core"],
        }[number]
        return issue(number, labels)

    def test_skipped_event_comment_is_not_applied_but_moves_watermark(self) -> None:
        self.api.get_variable.return_value = "100"
        self.api.repo_issue_comments.return_value = [
            repo_comment(EVENT_COMMENT_ID, 48, "/harness retry"),
        ]
        self.api.get_issue.side_effect = self._issues

        applied = dispatch.rescue_comment_commands(
            self.api, "o/r", skip_comment_id=EVENT_COMMENT_ID
        )

        self.assertEqual(applied, 0)
        self.api.get_issue.assert_not_called()
        self.api.add_labels.assert_not_called()
        self.api.remove_label.assert_not_called()
        # Event-путь уже применил команду: watermark обязан её учесть,
        # иначе следующий прогон применит её повторно.
        self.api.set_variable.assert_called_once_with(
            "o/r", WATERMARK_VAR, str(EVENT_COMMENT_ID)
        )

    def test_other_fresh_commands_still_apply_next_to_skipped_one(self) -> None:
        self.api.get_variable.return_value = "100"
        self.api.repo_issue_comments.return_value = [
            repo_comment(129, 48, "/harness retry"),  # старее event-комментария
            repo_comment(EVENT_COMMENT_ID, 48, "/harness retry"),  # пропуск
            repo_comment(131, 49, "/harness continue"),  # применяется
        ]
        self.api.get_issue.side_effect = self._issues

        applied = dispatch.rescue_comment_commands(
            self.api, "o/r", skip_comment_id=EVENT_COMMENT_ID
        )

        self.assertEqual(applied, 2)
        targets = {call.args[1] for call in self.api.get_issue.call_args_list}
        self.assertEqual(targets, {48, 49})
        retry_calls = [
            call for call in self.api.add_labels.call_args_list if call.args[1] == 48
        ]
        self.assertEqual(retry_calls, [mock.call("o/r", 48, ["harness:task"])])
        self.api.add_labels.assert_any_call("o/r", 49, ["harness:continue"])
        self.api.set_variable.assert_called_once_with("o/r", WATERMARK_VAR, "131")

    def test_bootstrap_window_still_accounts_for_skipped_comment(self) -> None:
        self.api.get_variable.return_value = None  # watermark ещё не записан
        self.api.repo_issue_comments.return_value = [
            repo_comment(EVENT_COMMENT_ID, 48, "/harness retry"),
        ]
        self.api.get_issue.side_effect = self._issues

        applied = dispatch.rescue_comment_commands(
            self.api, "o/r", skip_comment_id=EVENT_COMMENT_ID
        )

        self.assertEqual(applied, 0)
        self.api.add_labels.assert_not_called()
        self.api.set_variable.assert_called_once_with(
            "o/r", WATERMARK_VAR, str(EVENT_COMMENT_ID)
        )

    def test_without_skip_comment_the_scan_is_unchanged(self) -> None:
        """Контракт по умолчанию: без skip скан применяет комментарий как раньше."""
        self.api.get_variable.return_value = "100"
        self.api.repo_issue_comments.return_value = [
            repo_comment(EVENT_COMMENT_ID, 48, "/harness retry"),
        ]
        self.api.get_issue.side_effect = self._issues

        applied = dispatch.rescue_comment_commands(self.api, "o/r")

        self.assertEqual(applied, 1)
        self.api.add_labels.assert_called_once_with("o/r", 48, ["harness:task"])


class EventCommentParsingTest(unittest.TestCase):
    def test_event_comment_id(self) -> None:
        self.assertEqual(
            dispatch.event_comment_id(comment_event(130, 48, "/harness retry")), 130
        )
        self.assertIsNone(dispatch.event_comment_id({"issue": {"number": 48}}))
        self.assertIsNone(dispatch.event_comment_id({"comment": {"id": "x"}}))
        self.assertIsNone(dispatch.event_comment_id({"comment": {"id": 0}}))
        self.assertIsNone(dispatch.event_comment_id({"comment": None}))


class MainIssueCommentAppliesOnceTest(unittest.TestCase):
    """dispatch.main: issue_comment применяется ровно один раз за прогон."""

    def _api(self, watermark: str) -> mock.Mock:
        api = mock.Mock()
        variables = {
            ("o/r", "HARNESS_PAUSED"): "false",
            ("o/r", WATERMARK_VAR): watermark,
        }

        def get_variable(repo: str, name: str) -> str | None:
            return variables.get((repo, name))

        def set_variable(repo: str, name: str, value: str) -> None:
            variables[(repo, name)] = value

        api.get_variable.side_effect = get_variable
        api.set_variable.side_effect = set_variable
        api.list_issues.return_value = []
        api.issue_comments.return_value = []
        api.get_issue.side_effect = lambda repo, number: {
            48: issue(48, ["harness:failed", "target:core"]),
            49: issue(49, ["target:core"]),
        }[number]
        return api

    def _run_main(self, api: mock.Mock, event: dict) -> int:
        with tempfile.TemporaryDirectory() as tmp:
            event_path = Path(tmp) / "event.json"
            event_path.write_text(json.dumps(event), encoding="utf-8")
            with ExitStack() as stack:
                stack.enter_context(
                    mock.patch.dict(
                        os.environ,
                        {
                            "GITHUB_REPOSITORY": "o/r",
                            "GITHUB_EVENT_NAME": "issue_comment",
                            "GITHUB_EVENT_PATH": str(event_path),
                        },
                        clear=True,
                    )
                )
                stack.enter_context(
                    mock.patch.object(dispatch, "GitHub", return_value=api)
                )
                progress = stack.enter_context(
                    mock.patch.object(dispatch, "upsert_progress")
                )
                self.progress = progress
                return dispatch.main()

    def test_event_retry_applied_once_while_other_commands_rescued(self) -> None:
        api = self._api("120")
        api.repo_issue_comments.return_value = [
            repo_comment(EVENT_COMMENT_ID, 48, "/harness retry"),
            repo_comment(131, 49, "/harness continue"),
        ]

        self.assertEqual(
            self._run_main(
                api, comment_event(EVENT_COMMENT_ID, 48, "/harness retry")
            ),
            0,
        )

        # Event-путь применил retry один раз: снятие failed и task — однократно.
        failed_removals = [
            call
            for call in api.remove_label.call_args_list
            if call.args[1:] == (48, "harness:failed")
        ]
        self.assertEqual(failed_removals, [mock.call("o/r", 48, "harness:failed")])
        task_adds = [
            call for call in api.add_labels.call_args_list if call.args[1:] == (48, ["harness:task"])
        ]
        self.assertEqual(task_adds, [mock.call("o/r", 48, ["harness:task"])])
        # upsert_progress для #48 — один раз, от event-пути (не от rescue).
        progress_48 = [call for call in self.progress.call_args_list if call.args[2] == 48]
        self.assertEqual(len(progress_48), 1)
        self.assertEqual(
            progress_48[0].kwargs["queued"]["detail"], "запуск запрошен комментарием"
        )
        # Другая свежая команда rescue применена.
        self.api_continue_calls = [
            call for call in api.add_labels.call_args_list
            if call.args[1:] == (49, ["harness:continue"])
        ]
        self.assertEqual(len(self.api_continue_calls), 1)
        # Watermark учёл и пропущенный event-комментарий, и rescue-команду.
        api.set_variable.assert_called_once_with("o/r", WATERMARK_VAR, "131")


if __name__ == "__main__":
    unittest.main()
