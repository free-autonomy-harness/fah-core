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
from scripts.common import GIVE_UP_LABEL, PROGRESS_MARKER, GitHubError  # noqa: E402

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


def make_api(
    comments_by_issue: dict[int, list[dict]],
    runs: list[dict] | None = None,
    jobs: dict[int, list[dict]] | None = None,
) -> mock.Mock:
    api = mock.Mock()
    api.issue_comments.side_effect = lambda repo, number: comments_by_issue.get(number, [])
    api.get_issue.side_effect = lambda repo, number: {
        "number": number,
        "labels": [{"name": "harness:active"}],
    }
    jobs = jobs or {}

    def fake_get(path: str, **kwargs):
        if path.endswith("/actions/runs?per_page=100"):
            return {"workflow_runs": runs or []}
        marker = "/actions/runs/"
        if marker in path and path.endswith("/jobs?per_page=100"):
            run_id = int(path.split(marker, 1)[1].split("/", 1)[0])
            return {"jobs": jobs.get(run_id, [])}
        raise AssertionError(f"unexpected GET {path}")

    api.get.side_effect = fake_get
    return api


def work_run(
    number: int,
    *,
    run_id: int = 500,
    status: str = "in_progress",
    conclusion: str | None = None,
    created_minutes_ago: float = 167,
    updated_minutes_ago: float = 130,
) -> dict:
    return {
        "id": run_id,
        "display_title": f"agent sandbox issue-{number}",
        "status": status,
        "conclusion": conclusion,
        "created_at": iso(created_minutes_ago),
        "run_started_at": iso(created_minutes_ago),
        "updated_at": iso(updated_minutes_ago),
    }


def job(
    *,
    status: str = "in_progress",
    name: str = "agent",
    started_minutes_ago: float = 135,
) -> dict:
    return {
        "name": name,
        "status": status,
        "started_at": iso(started_minutes_ago),
    }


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
        os.environ.pop("HARNESS_AGENT_TIMEOUT_MINUTES", None)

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

    def test_live_agent_job_suppresses_idle_reset(self) -> None:
        # Живой кейс #304: heartbeat молчит 167 мин, но work/agent job
        # in_progress 135 мин при бюджете 360 — прогон жив, failed ставить нельзя.
        issue = make_issue(1, updated_minutes_ago=1)
        api = make_api(
            {
                1: progress_comment(
                    {
                        "run_started_at": iso(167),
                        "heartbeat_at": iso(167),
                    }
                )
            },
            runs=[work_run(1)],
            jobs={500: [job(started_minutes_ago=135)]},
        )
        self.assertFalse(dispatch.watchdog(api, "o/r", [issue]))
        api.remove_label.assert_not_called()
        api.add_labels.assert_not_called()

    def test_agent_job_past_budget_resets_active(self) -> None:
        # Job ещё in_progress, но 400 мин > HARNESS_AGENT_TIMEOUT_MINUTES (360):
        # бюджеты исчерпаны, fail-closed сброс сохраняется.
        issue = make_issue(1, updated_minutes_ago=1)
        api = make_api(
            {
                1: progress_comment(
                    {
                        "run_started_at": iso(420),
                        "heartbeat_at": iso(400),
                    }
                )
            },
            runs=[work_run(1, created_minutes_ago=420, updated_minutes_ago=400)],
            jobs={500: [job(started_minutes_ago=400)]},
        )
        self.assertTrue(dispatch.watchdog(api, "o/r", [issue]))
        api.add_labels.assert_called_once_with("o/r", 1, ["harness:failed"])

    def test_agent_timeout_from_env_is_used(self) -> None:
        # Порог живого job'а берётся из HARNESS_AGENT_TIMEOUT_MINUTES, не из 90.
        issue = make_issue(1, updated_minutes_ago=1)
        api = make_api(
            {
                1: progress_comment(
                    {
                        "run_started_at": iso(200),
                        "heartbeat_at": iso(200),
                    }
                )
            },
            runs=[work_run(1, created_minutes_ago=200, updated_minutes_ago=180)],
            jobs={500: [job(started_minutes_ago=150)]},
        )
        with mock.patch.dict(os.environ, {"HARNESS_AGENT_TIMEOUT_MINUTES": "120"}):
            self.assertTrue(dispatch.watchdog(api, "o/r", [issue]))
        api.add_labels.assert_called_once_with("o/r", 1, ["harness:failed"])

    def test_completed_cancelled_work_run_still_resets_active(self) -> None:
        # Реально умерший прогон (cancelled) не спасает от idle-сброса.
        issue = make_issue(1, updated_minutes_ago=1)
        api = make_api(
            {
                1: progress_comment(
                    {
                        "run_started_at": iso(167),
                        "heartbeat_at": iso(167),
                    }
                )
            },
            runs=[work_run(1, status="completed", conclusion="cancelled")],
        )
        self.assertTrue(dispatch.watchdog(api, "o/r", [issue]))
        api.add_labels.assert_called_once_with("o/r", 1, ["harness:failed"])

    def test_queued_work_run_suppresses_idle_reset(self) -> None:
        # Run в очереди за слотом ещё не имеет job'а, но он жив: не сбрасываем.
        issue = make_issue(1, updated_minutes_ago=1)
        api = make_api(
            {
                1: progress_comment(
                    {
                        "run_started_at": iso(167),
                        "heartbeat_at": iso(167),
                    }
                )
            },
            runs=[work_run(1, status="queued", created_minutes_ago=167)],
        )
        self.assertFalse(dispatch.watchdog(api, "o/r", [issue]))
        api.add_labels.assert_not_called()

    def test_unavailable_work_runs_api_defers_reset(self) -> None:
        # Не смогли прочитать статус run'а — не доказываем смерть: ждём
        # hard limit, а не ставим failed по одному старому heartbeat.
        issue = make_issue(1, updated_minutes_ago=1)
        api = make_api(
            {
                1: progress_comment(
                    {
                        "run_started_at": iso(167),
                        "heartbeat_at": iso(167),
                    }
                )
            }
        )
        api.get.side_effect = GitHubError(500, "boom", "https://api.github.com/x")
        self.assertFalse(dispatch.watchdog(api, "o/r", [issue]))
        api.add_labels.assert_not_called()

    def test_unparseable_timestamps_fall_back_to_updated_at(self) -> None:
        issue = make_issue(1, updated_minutes_ago=200)
        api = make_api(
            {1: progress_comment({"run_started_at": "мусор", "heartbeat_at": "тоже"})}
        )
        self.assertTrue(dispatch.watchdog(api, "o/r", [issue]))


if __name__ == "__main__":
    unittest.main()
