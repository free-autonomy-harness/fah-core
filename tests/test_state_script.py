"""Ревью-фиксы state.py: нормализация, один снапшот + CAS, OSError."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import state as state_script
from scripts.common import (
    DEFAULT_BOT_LOGIN,
    STATE_MARKER,
    HarnessError,
    upsert_state,
)

BOT = DEFAULT_BOT_LOGIN


def bot_comment(body: str, comment_id: int = 1) -> dict:
    return {"id": comment_id, "user": {"login": BOT}, "body": body}


def state_body(payload: dict) -> str:
    return (
        "## Harness: состояние итерации\n\n"
        + STATE_MARKER
        + "\n```json\n"
        + json.dumps(payload, ensure_ascii=False)
        + "\n```\n"
    )


class StateScriptTest(unittest.TestCase):
    def test_main_normalizes_state_before_upsert(self) -> None:
        """S1: finished "да" и iteration "2.0" приводятся до записи."""
        api = mock.Mock()
        api.issue_comments.return_value = []
        with (
            mock.patch.object(state_script, "GitHub", return_value=api),
            mock.patch.object(
                state_script, "upsert_state", return_value="created"
            ) as upsert,
        ):
            state_script.main(
                [
                    "--repo",
                    "o/r",
                    "--issue",
                    "7",
                    "--state",
                    '{"iteration": "2.0", "finished": "да"}',
                ]
            )

        written = upsert.call_args.args[3]
        self.assertEqual(written["iteration"], 2)
        self.assertIs(written["finished"], True)

    def test_merge_reads_comments_once_and_sets_expected_id(self) -> None:
        """S2: merge и запись используют один снапшот комментариев."""
        api = mock.Mock()
        snapshot = [bot_comment(state_body({"iteration": 2, "plan": ["a"]}), 11)]
        api.issue_comments.return_value = snapshot
        with (
            mock.patch.object(state_script, "GitHub", return_value=api),
            mock.patch.object(
                state_script, "upsert_state", return_value="updated"
            ) as upsert,
        ):
            state_script.main(
                ["--repo", "o/r", "--issue", "7", "--merge", "--state", '{"summary": "s"}']
            )

        api.issue_comments.assert_called_once()
        self.assertIs(upsert.call_args.kwargs["comments"], snapshot)
        self.assertEqual(upsert.call_args.kwargs["expected_comment_id"], 11)
        merged = upsert.call_args.args[3]
        self.assertEqual(merged["plan"], ["a"])
        self.assertEqual(merged["summary"], "s")
        self.assertEqual(merged["iteration"], 2)

    def test_merge_without_state_comment_has_no_expected_id(self) -> None:
        api = mock.Mock()
        api.issue_comments.return_value = []
        with (
            mock.patch.object(state_script, "GitHub", return_value=api),
            mock.patch.object(
                state_script, "upsert_state", return_value="created"
            ) as upsert,
        ):
            state_script.main(
                ["--repo", "o/r", "--issue", "7", "--merge", "--state", "{}"]
            )

        self.assertIsNone(upsert.call_args.kwargs["expected_comment_id"])

    def test_missing_state_file_is_harness_error(self) -> None:
        """S3: OSError читаемого файла не вылетает мимо HarnessError."""
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.json"
            with self.assertRaises(HarnessError) as ctx:
                state_script.load_state("@" + str(missing))
        self.assertIn("cannot read state file", str(ctx.exception))

    def test_upsert_state_expected_comment_mismatch_is_cas_error(self) -> None:
        api = mock.Mock()
        api.issue_comments.return_value = [
            bot_comment(state_body({"iteration": 2}), 12)
        ]
        with self.assertRaises(HarnessError):
            upsert_state(api, "o/r", 7, {"iteration": 3}, expected_comment_id=11)
        api.update_comment.assert_not_called()

    def test_upsert_state_uses_passed_snapshot_without_second_get(self) -> None:
        api = mock.Mock()
        snapshot = [bot_comment(state_body({"iteration": 2}), 12)]

        action = upsert_state(api, "o/r", 7, {"iteration": 3}, comments=snapshot)

        api.issue_comments.assert_not_called()
        self.assertEqual(action, "updated")
        api.update_comment.assert_called_once()


if __name__ == "__main__":
    unittest.main()
