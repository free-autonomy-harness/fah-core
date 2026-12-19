"""/harness give-up: операторский trigger терминального safe exit.

Мета-ревью PR #269 отметило, что новый путь не покрыт тестами:
- префиксный парсинг `/harness give-up <причина>` (COMMENT_COMMANDS-ключ);
- причина обязательна: пустая команда отклоняется без единого лейбла;
- обработчик зовёт канонический give_up_issue, а не ставит лейбл сам.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import dispatch  # noqa: E402
from scripts.common import GIVE_UP_LABEL  # noqa: E402


def trusted_comment(
    body: str,
    *,
    login: str = "alice",
    user_type: str = "User",
    association: str = "OWNER",
) -> dict:
    return {
        "body": body,
        "author_association": association,
        "user": {"login": login, "type": user_type},
    }


def make_issue(number: int = 9, labels: list[str] | None = None) -> dict:
    return {
        "number": number,
        "author_association": "OWNER",
        "user": {"login": "alice"},
        "labels": [{"name": name} for name in (labels or [])],
    }


class GiveUpCommandParsingTest(unittest.TestCase):
    """Префиксная команда: ключ словаря + обязательная причина отдельно."""

    def test_prefix_command_with_reason(self) -> None:
        self.assertEqual(
            dispatch.command_from_comment(
                trusted_comment("/harness give-up сломан target")
            ),
            GIVE_UP_LABEL,
        )

    def test_case_insensitive_first_line(self) -> None:
        self.assertEqual(
            dispatch.command_from_comment(trusted_comment("/Harness GIVE-UP причина")),
            GIVE_UP_LABEL,
        )

    def test_bare_command_is_parsed_and_rejected_later(self) -> None:
        # Отсутствие причины решает обработчик (явный отказ в логе), а не
        # парсер: иначе команда молча терялась бы как неизвестная.
        self.assertEqual(
            dispatch.command_from_comment(trusted_comment("/harness give-up")),
            GIVE_UP_LABEL,
        )

    def test_word_boundary_required(self) -> None:
        self.assertIsNone(
            dispatch.command_from_comment(trusted_comment("/harness give-upx"))
        )

    def test_untrusted_author_and_bots_ignored(self) -> None:
        self.assertIsNone(
            dispatch.command_from_comment(
                trusted_comment("/harness give-up x", association="NONE")
            )
        )
        self.assertIsNone(
            dispatch.command_from_comment(
                trusted_comment("/harness give-up x", login="someone[bot]")
            )
        )
        self.assertIsNone(
            dispatch.command_from_comment(
                trusted_comment(
                    "/harness give-up x",
                    login="free-autonomy-harness-bot[bot]",
                )
            )
        )

    def test_reason_single_line(self) -> None:
        self.assertEqual(
            dispatch.give_up_reason_from_comment(
                trusted_comment("/harness give-up target отвечает 500")
            ),
            "target отвечает 500",
        )

    def test_reason_multiline_keeps_rest_of_comment(self) -> None:
        self.assertEqual(
            dispatch.give_up_reason_from_comment(
                trusted_comment("/harness give-up первая строка\nвторая строка\n\nтретья")
            ),
            "первая строка\nвторая строка\n\nтретья",
        )

    def test_reason_empty_when_missing_untrusted_or_other_command(self) -> None:
        self.assertEqual(
            dispatch.give_up_reason_from_comment(trusted_comment("/harness give-up")),
            "",
        )
        self.assertEqual(
            dispatch.give_up_reason_from_comment(
                trusted_comment("/harness give-up x", association="NONE")
            ),
            "",
        )
        self.assertEqual(
            dispatch.give_up_reason_from_comment(trusted_comment("/harness retry")),
            "",
        )


class GiveUpCommandApplyTest(unittest.TestCase):
    """Обработчик: причина обязательна, лейбл ставит только give_up_issue."""

    def _api(self, labels: list[str] | None = None) -> mock.Mock:
        api = mock.Mock()
        api.get_issue.return_value = make_issue(labels=labels)
        api.issue_comments.return_value = []
        return api

    def test_blank_reason_refused_without_mutation(self) -> None:
        api = self._api()
        with mock.patch("publish.run.give_up_issue") as give_up:
            handled = dispatch.apply_issue_command(
                api, "o/r", 9, GIVE_UP_LABEL, reason="   "
            )
        self.assertTrue(handled)
        give_up.assert_not_called()
        api.add_labels.assert_not_called()

    def test_reason_calls_canonical_give_up_issue(self) -> None:
        api = self._api()
        with mock.patch("publish.run.give_up_issue", return_value=1) as give_up:
            handled = dispatch.apply_issue_command(
                api, "o/r", 9, GIVE_UP_LABEL, reason="target сломан"
            )
        self.assertTrue(handled)
        give_up.assert_called_once_with(api, "o/r", 9, "target сломан")
        # Транзакция (лейбл → причина → progress → cleanup) живёт в give_up_issue.
        api.add_labels.assert_not_called()

    def test_reason_blank_after_redaction_is_refused(self) -> None:
        api = self._api()
        with mock.patch(
            "publish.run.give_up_issue", side_effect=ValueError("blank")
        ) as give_up:
            handled = dispatch.apply_issue_command(
                api, "o/r", 9, GIVE_UP_LABEL, reason="x"
            )
        self.assertTrue(handled)
        give_up.assert_called_once()

    def test_already_give_up_is_idempotent_without_call(self) -> None:
        api = self._api(labels=[GIVE_UP_LABEL])
        with mock.patch("publish.run.give_up_issue") as give_up:
            handled = dispatch.apply_issue_command(
                api, "o/r", 9, GIVE_UP_LABEL, reason="x"
            )
        self.assertTrue(handled)
        give_up.assert_not_called()

    def test_event_path_passes_reason(self) -> None:
        api = self._api()
        event = {
            "issue": {"number": 9},
            "comment": trusted_comment("/harness give-up причина события"),
        }
        with mock.patch("publish.run.give_up_issue", return_value=1) as give_up:
            self.assertTrue(dispatch.apply_comment_command(api, "o/r", event))
        give_up.assert_called_once_with(api, "o/r", 9, "причина события")

    def test_scanned_comment_path_passes_reason(self) -> None:
        api = self._api()
        comment = {
            "id": 130,
            "issue_url": "https://api.github.com/repos/o/r/issues/9",
            "body": "/harness give-up причина скана",
            "author_association": "OWNER",
            "user": {"login": "alice", "type": "User"},
        }
        with mock.patch("publish.run.give_up_issue", return_value=1) as give_up:
            self.assertTrue(dispatch.apply_scanned_comment(api, "o/r", comment))
        give_up.assert_called_once_with(api, "o/r", 9, "причина скана")


if __name__ == "__main__":
    unittest.main()
