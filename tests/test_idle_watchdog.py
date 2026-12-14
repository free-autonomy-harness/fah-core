"""Idle-watchdog: снятие harness:active при отсутствии heartbeat.

Контекст инцидентов #65/#66: work/agent зависал на «Run Hermes model chain»
(провайдер 503/429), issue висел в active часами, пока не срабатывал
hard limit 450 мин. Теперь watchdog дополнительно сбрасывает active,
если heartbeat в progress-комментарии молчит дольше HARNESS_ACTIVE_IDLE_MINUTES
(по умолчанию 90 — с запасом на длинные модельные вызовы, выбросы до 90 мин).
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import dispatch  # noqa: E402
from scripts.common import GIVE_UP_LABEL, PROGRESS_MARKER  # noqa: E402

BOT = "free-autonomy-harness-bot[bot]"


def marked(payload: dict) -> str:
    return f"text\n\n{PROGRESS_MARKER}\n```json\n{json.dumps(payload)}\n```\n"


def iso(minutes_ago: float) -> str:
    return (
        datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    ).isoformat(timespec="seconds")


def make_issue(number: int, updated_minutes_ago: float = 5.0) -> dict:
    return {
        "number": number,
        "title": f"[sandbox] задача {number}",
        "created_at": iso(600),
        "updated_at": iso(updated_minutes_ago),
        "author_association": "OWNER",
        "user": {"login": "alice"},
        "labels": [{"name": "harness:active"}],
    }


def make_api(comments_by_issue: dict[int, list[dict]]) -> mock.Mock:
    api = mock.Mock()
    api.issue_comments.side_effect = lambda repo, number: comments_by_issue.get(number, [])
    api.get_issue.side_effect = lambda repo, number: {
        "number": number,
        "labels": [{"name": "harness:active"}],
    }
    return api


def progress_comment(payload: dict) -> list[dict]:
    return [{"id": 1, "user": {"login": BOT}, "body": marked(payload)}]


class IdleWatchdogTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env = mock.patch.dict(
            os.environ,
            {"HARNESS_BOT_LOGIN": BOT, "WATCHDOG_MINUTES": "450"},
            clear=False,
        )
        self.env.start()
        os.environ.pop("HARNESS_ACTIVE_IDLE_MINUTES", None)

    def tearDown(self) -> None:
        self.env.stop()

    def test_default_idle_limit_is_90(self) -> None:
        self.assertEqual(dispatch.DEFAULT_ACTIVE_IDLE_MINUTES, 90)
        self.assertEqual(dispatch.active_idle_limit_minutes(), 90.0)

    def test_stale_heartbeat_resets_active(self) -> None:
        # Прогон начался 150 минут назад, heartbeat молчит 120 — issue завис.
        # updated_at свежий (health дёргал комментарий) и не должен спасать.
        issue = make_issue(1, updated_minutes_ago=1)
        api = make_api(
            {
                1: progress_comment(
                    {
                        "run_started_at": iso(150),
                        "heartbeat_at": iso(120),
                    }
                )
            }
        )
        self.assertTrue(dispatch.watchdog(api, "o/r", [issue]))
        removed = [call.args[2] for call in api.remove_label.call_args_list]
        self.assertEqual(removed, ["harness:active", "harness:task", "harness:continue"])
        api.add_labels.assert_called_once_with("o/r", 1, ["harness:failed"])
        body = api.comment.call_args.args[2]
        self.assertIn("heartbeat", body)

    def test_give_up_is_not_rewritten_as_failed(self) -> None:
        issue = make_issue(1, updated_minutes_ago=1)
        api = make_api(
            {
                1: progress_comment(
                    {
                        "run_started_at": iso(150),
                        "heartbeat_at": iso(120),
                    }
                )
            }
        )
        api.get_issue.side_effect = lambda repo, number: {
            "number": number,
            "labels": [{"name": GIVE_UP_LABEL}],
        }

        self.assertTrue(dispatch.watchdog(api, "o/r", [issue]))
        api.remove_label.assert_called_once_with("o/r", 1, "harness:active")
        api.add_labels.assert_not_called()
        api.comment.assert_not_called()

    def test_give_up_appearing_before_watchdog_reset_not_failed(self) -> None:
        # Первый live-read ещё без give-up (active), второй — уже terminal:
        # stale-reset не должен превращать give-up в harness:failed.
        issue = make_issue(1, updated_minutes_ago=1)
        api = make_api(
            {
                1: progress_comment(
                    {
                        "run_started_at": iso(150),
                        "heartbeat_at": iso(120),
                    }
                )
            }
        )
        api.get_issue.side_effect = [
            {"number": 1, "labels": [{"name": "harness:active"}]},
            {"number": 1, "labels": [{"name": GIVE_UP_LABEL}]},
        ]

        with mock.patch.object(dispatch, "release_slot_lease"):
            self.assertTrue(dispatch.watchdog(api, "o/r", [issue]))
        api.remove_label.assert_called_once_with("o/r", 1, "harness:active")
        api.add_labels.assert_not_called()
        api.comment.assert_not_called()

    def test_fresh_heartbeat_keeps_active(self) -> None:
        # Длинная итерация: старт 300 мин назад (ещё не hard limit), но
        # heartbeat свежий — трогать нельзя.
        issue = make_issue(1, updated_minutes_ago=1)
        api = make_api(
            {
                1: progress_comment(
                    {
                        "run_started_at": iso(300),
                        "heartbeat_at": iso(5),
                    }
                )
            }
        )
        self.assertFalse(dispatch.watchdog(api, "o/r", [issue]))
        api.remove_label.assert_not_called()
        api.add_labels.assert_not_called()

    def test_hard_limit_still_applies_with_fresh_heartbeat(self) -> None:
        # Hard limit — резерв: heartbeat свежий, но 500 мин > 450.
        issue = make_issue(1, updated_minutes_ago=1)
        api = make_api(
            {
                1: progress_comment(
                    {
                        "run_started_at": iso(500),
                        "heartbeat_at": iso(1),
                    }
                )
            }
        )
        self.assertTrue(dispatch.watchdog(api, "o/r", [issue]))
        api.add_labels.assert_called_once_with("o/r", 1, ["harness:failed"])

    def test_young_run_without_heartbeat_untouched(self) -> None:
        issue = make_issue(1, updated_minutes_ago=1)
        api = make_api(
            {1: progress_comment({"run_started_at": iso(30)})}
        )
        self.assertFalse(dispatch.watchdog(api, "o/r", [issue]))

    def test_missing_progress_comment_falls_back_to_updated_at(self) -> None:
        stale = make_issue(1, updated_minutes_ago=120)
        fresh = make_issue(2, updated_minutes_ago=5)
        api = make_api({})
        self.assertTrue(dispatch.watchdog(api, "o/r", [stale]))
        self.assertFalse(dispatch.watchdog(api, "o/r", [fresh]))

    def test_idle_limit_env_override(self) -> None:
        with mock.patch.dict(os.environ, {"HARNESS_ACTIVE_IDLE_MINUTES": "30"}):
            issue = make_issue(1, updated_minutes_ago=1)
            api = make_api(
                {
                    1: progress_comment(
                        {
                            "run_started_at": iso(120),
                            "heartbeat_at": iso(45),
                        }
                    )
                }
            )
            self.assertTrue(dispatch.watchdog(api, "o/r", [issue]))

    def test_invalid_idle_limit_falls_back_to_default(self) -> None:
        with mock.patch.dict(os.environ, {"HARNESS_ACTIVE_IDLE_MINUTES": "не-число"}):
            self.assertEqual(dispatch.active_idle_limit_minutes(), 90.0)
            issue = make_issue(1, updated_minutes_ago=1)
            api = make_api(
                {
                    1: progress_comment(
                        {
                            "run_started_at": iso(120),
                            "heartbeat_at": iso(60),
                        }
                    )
                }
            )
            # 60 мин < дефолтных 90 — не трогаем.
            self.assertFalse(dispatch.watchdog(api, "o/r", [issue]))

    def test_heartbeat_used_over_run_started_at(self) -> None:
        # Heartbeat свежее run_started_at: idle считается от heartbeat.
        issue = make_issue(1, updated_minutes_ago=1)
        api = make_api(
            {
                1: progress_comment(
                    {
                        "run_started_at": iso(200),
                        "heartbeat_at": iso(10),
                    }
                )
            }
        )
        self.assertFalse(dispatch.watchdog(api, "o/r", [issue]))

    def test_unparseable_timestamps_fall_back_to_updated_at(self) -> None:
        issue = make_issue(1, updated_minutes_ago=200)
        api = make_api(
            {1: progress_comment({"run_started_at": "мусор", "heartbeat_at": "тоже"})}
        )
        self.assertTrue(dispatch.watchdog(api, "o/r", [issue]))


if __name__ == "__main__":
    unittest.main()
