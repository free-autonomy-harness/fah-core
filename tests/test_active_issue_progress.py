"""Активная issue не откатывается в очередь после dispatch (инцидент #180)."""
from __future__ import annotations

import os
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import dispatch  # noqa: E402
from scripts.common import (  # noqa: E402
    PROGRESS_MARKER,
    extract_marked_json,
    render_progress,
    upsert_progress,
)

BOT = "free-autonomy-harness-bot[bot]"


def make_issue(number: int, labels: list[str]) -> dict:
    return {
        "number": number,
        "title": "[console] Активная задача",
        "created_at": "2026-12-13T10:00:00Z",
        "updated_at": "2026-12-13T10:00:00Z",
        "author_association": "OWNER",
        "user": {"login": "alice"},
        "labels": [{"name": name} for name in labels],
    }


class ProgressApi:
    def __init__(self, progress: dict) -> None:
        self.body = render_progress(progress)
        self.comment_id = 501
        self.updated: list[str] = []

    def issue_comments(self, repo: str, number: int) -> list[dict]:
        return [{"id": self.comment_id, "body": self.body, "user": {"login": BOT}}]

    def update_comment(self, repo: str, comment_id: int, body: str) -> dict:
        self.body = body
        self.updated.append(body)
        return {"id": comment_id}

    def progress(self) -> dict:
        return extract_marked_json(self.body, PROGRESS_MARKER) or {}


class ActiveIssueProgressTest(unittest.TestCase):
    def test_agent_heartbeat_repairs_stale_queued_stage(self) -> None:
        """Точное состояние #180: dispatch/agent живы, queued ошибочно running."""
        api = ProgressApi(
            {
                "queued": {"state": "running", "detail": "ожидает свободный dispatch"},
                "dispatch": {"state": "done", "detail": "work/agent dispatch'ован"},
                "agent": {"state": "running", "detail": "агент выполняется"},
            }
        )

        upsert_progress(
            api,
            "o/r",
            180,
            agent={"state": "running", "detail": "агент выполняется ~74 мин"},
        )

        progress = api.progress()
        self.assertEqual(progress["queued"]["state"], "done")
        self.assertEqual(progress["queued"]["detail"], "dispatch выполнен, issue в работе")
        self.assertEqual(progress["dispatch"]["state"], "done")
        self.assertEqual(progress["agent"]["detail"], "агент выполняется ~74 мин")

    def test_final_done_heartbeat_repairs_stale_queued_stage(self) -> None:
        """Финальный merge/done тоже закрывает queued, как в реальном #180."""
        api = ProgressApi(
            {
                "queued": {"state": "running", "detail": "ожидает свободный dispatch"},
                "dispatch": {"state": "done"},
                "agent": {"state": "done"},
                "merge": {"state": "pending"},
                "done": {"state": "pending"},
            }
        )

        upsert_progress(
            api,
            "o/r",
            180,
            merge={"state": "done", "detail": "PR #16 замержен"},
            done={"state": "done", "detail": "issue закрыта после merge"},
        )

        progress = api.progress()
        self.assertEqual(progress["queued"]["state"], "done")
        self.assertEqual(progress["merge"]["state"], "done")
        self.assertEqual(progress["done"]["state"], "done")

    def test_dispatch_does_not_mark_active_issue_as_queued(self) -> None:
        issue = make_issue(180, ["harness:task", "harness:active", "target:console"])
        api = mock.Mock()
        api.get_variable.return_value = "false"
        api.list_issues.side_effect = lambda repo, labels=None, **kwargs: {
            "harness:task": [issue],
            "harness:continue": [],
            "harness:active": [issue],
        }.get(labels, [])
        api.issue_comments.return_value = []

        with ExitStack() as stack:
            stack.enter_context(
                mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True)
            )
            stack.enter_context(mock.patch.object(dispatch, "GitHub", return_value=api))
            progress = stack.enter_context(mock.patch.object(dispatch, "upsert_progress"))
            self.assertEqual(dispatch.main(), 0)

        queued = [
            call.kwargs["queued"]
            for call in progress.call_args_list
            if "queued" in call.kwargs
        ]
        self.assertEqual(
            queued,
            [{"state": "done", "detail": "dispatch выполнен, issue в работе"}],
        )
        api.dispatch_workflow.assert_not_called()

    def test_pending_issue_without_dispatch_stays_queued(self) -> None:
        api = ProgressApi({"queued": {"state": "pending"}})

        upsert_progress(
            api,
            "o/r",
            181,
            queued={"state": "running", "detail": "ожидает свободный dispatch"},
        )

        self.assertEqual(api.progress()["queued"]["state"], "running")

    def test_explicit_pending_states_survive_stale_dispatch(self) -> None:
        """dry-run/failed/blocked не наследуют dispatch предыдущего прогона."""
        for detail in (
            "PR ждёт решения оператора (harness:dry-run)",
            "continue после failed требует retry или core / resume",
            "ожидает core / resume: harness:blocked",
        ):
            with self.subTest(detail=detail):
                api = ProgressApi(
                    {
                        "queued": {"state": "done"},
                        "dispatch": {"state": "done"},
                        "agent": {"state": "running"},
                    }
                )
                upsert_progress(
                    api,
                    "o/r",
                    182,
                    queued={"state": "pending", "detail": detail},
                )
                queued = api.progress()["queued"]
                self.assertEqual(queued["state"], "pending")
                self.assertEqual(queued["detail"], detail)

    def test_explicit_retry_survives_stale_dispatch(self) -> None:
        api = ProgressApi(
            {
                "queued": {"state": "done"},
                "dispatch": {"state": "done"},
                "agent": {"state": "running"},
            }
        )
        retry = {"state": "running", "detail": "ручной retry по `harness:task`"}

        upsert_progress(api, "o/r", 183, queued=retry)

        self.assertEqual(api.progress()["queued"], retry)

    def test_unrelated_update_does_not_rewrite_queue(self) -> None:
        api = ProgressApi(
            {
                "queued": {"state": "running", "detail": "ожидает свободный dispatch"},
                "dispatch": {"state": "done"},
            }
        )

        upsert_progress(api, "o/r", 184, patch={"state": "pending"})

        self.assertEqual(api.progress()["queued"]["state"], "running")


if __name__ == "__main__":
    unittest.main()
