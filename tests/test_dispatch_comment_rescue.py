"""Rescue-скан `/harness …`-команд в dispatch (инцидент #48, 2026-12-09).

`/harness retry` пришёл, пока dispatch-прогон уже работал: issue_comment-прогон
был отменён конкуренси, и команда исчезла навсегда — повторного события не
бывает, а schedule/workflow_dispatch/issues-прогоны комментарии не сканировали.
Ишью застряло в `harness:failed`, пока оператор не перепостил комментарий.

Контракт после фикса:
- ЛЮБОЙ прогон dispatch (schedule, workflow_dispatch, issues, issue_comment)
  перед проходом очереди дособирает свежие `/harness …`-команды сканом
  комментариев всего репо (`scripts/dispatch.py:rescue_comment_commands`);
- watermark — repo variable `HARNESS_COMMENT_WATERMARK` (id последнего
  обработанного комментария): команда применяется ровно один раз, повторный
  скан её не дублирует;
- бот/посторонние/PR-комментарии игнорируются — петли нет;
- падение variables-API не роняет dispatch и не теряет применённые команды.
"""
from __future__ import annotations

import os
import sys
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import GitHubError, HarnessError  # noqa: E402
from scripts import dispatch  # noqa: E402

WATERMARK_VAR = "HARNESS_COMMENT_WATERMARK"


def repo_comment(
    comment_id: int,
    number: int,
    body: str,
    *,
    login: str = "alice",
    user_type: str = "User",
    association: str = "OWNER",
    created: str = "2026-12-11T12:00:00Z",
) -> dict:
    """Комментарий в формате GET /repos/{repo}/issues/comments."""
    return {
        "id": comment_id,
        "issue_url": f"https://api.github.com/repos/o/r/issues/{number}",
        "body": body,
        "created_at": created,
        "author_association": association,
        "user": {"login": login, "type": user_type},
    }


def make_issue(number: int, labels: list[str], *, association: str = "OWNER") -> dict:
    return {
        "number": number,
        "title": f"[core] задача {number}",
        "created_at": "2026-12-10T09:00:00Z",
        "updated_at": "2026-12-10T09:00:00Z",
        "author_association": association,
        "user": {"login": "alice"},
        "labels": [{"name": name} for name in labels],
    }


def iso(minutes_ago: int) -> str:
    moment = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class RescueCommentCommandsTest(unittest.TestCase):
    """rescue_comment_commands: применение, watermark, фильтры авторов."""

    def setUp(self) -> None:
        self.api = mock.Mock()
        self.api.issue_comments.return_value = []

    def test_lost_retry_is_applied_by_next_run(self) -> None:
        """(a) `/harness retry` после отменённого прогона применяется сканом."""
        self.api.get_variable.return_value = "120"  # watermark прошлого прогона
        self.api.repo_issue_comments.return_value = [
            repo_comment(130, 48, "/harness retry")
        ]
        self.api.get_issue.return_value = {
            "number": 48,
            "labels": [{"name": "harness:failed"}, {"name": "target:core"}],
        }
        rescued = dispatch.rescue_comment_commands(self.api, "o/r")
        self.assertEqual(rescued, 1)
        # Терминальный failed снят ДО постановки в очередь, как в event-пути.
        self.api.remove_label.assert_any_call("o/r", 48, "harness:failed")
        self.api.add_labels.assert_any_call("o/r", 48, ["harness:task"])
        self.api.set_variable.assert_called_once_with("o/r", WATERMARK_VAR, "130")

    def test_command_is_not_applied_twice_after_watermark(self) -> None:
        """(b) повторный скан с продвинутым watermark не дублирует команду."""
        self.api.get_variable.return_value = "130"
        self.api.repo_issue_comments.return_value = [
            repo_comment(130, 48, "/harness retry")
        ]
        rescued = dispatch.rescue_comment_commands(self.api, "o/r")
        self.assertEqual(rescued, 0)
        self.api.get_issue.assert_not_called()
        self.api.add_labels.assert_not_called()
        self.api.remove_label.assert_not_called()
        # Watermark не переписывается и не откатывается.
        self.api.set_variable.assert_not_called()

    def test_publish_command_applied_once_across_runs(self) -> None:
        """`/harness publish` не должен переигрываться повторными прогонами."""
        self.api.get_variable.return_value = "100"
        self.api.repo_issue_comments.return_value = [
            repo_comment(105, 30, "/harness publish")
        ]
        self.api.get_issue.return_value = {
            "number": 30,
            "labels": [{"name": "target:core"}],
        }
        self.assertEqual(dispatch.rescue_comment_commands(self.api, "o/r"), 1)
        self.api.add_labels.assert_any_call("o/r", 30, ["harness:publish"])
        # Второй прогон: тот же комментарий уже за watermark — тишина.
        self.api.get_variable.return_value = "105"
        self.api.add_labels.reset_mock()
        self.assertEqual(dispatch.rescue_comment_commands(self.api, "o/r"), 0)
        self.api.add_labels.assert_not_called()

    def test_bootstrap_does_not_replay_old_commands(self) -> None:
        """Первый прогон (без watermark) не проигрывает месячную историю."""
        self.api.get_variable.return_value = None
        self.api.repo_issue_comments.return_value = [
            repo_comment(95, 49, "/harness publish", created=iso(5)),
            repo_comment(90, 48, "/harness retry", created=iso(3 * 60)),
        ]
        self.api.get_issue.return_value = {
            "number": 49,
            "labels": [{"name": "target:core"}],
        }
        rescued = dispatch.rescue_comment_commands(self.api, "o/r")
        self.assertEqual(rescued, 1)
        # get_issue зовётся только для свежей команды (#49), старая (#48) — нет.
        targets = {call.args[1] for call in self.api.get_issue.call_args_list}
        self.assertEqual(targets, {49})
        # Watermark прыгает на самый свежий комментарий: старый не вернётся.
        self.api.set_variable.assert_called_once_with("o/r", WATERMARK_VAR, "95")

    def test_bootstrap_window_is_configurable(self) -> None:
        self.api.get_variable.return_value = ""
        self.api.repo_issue_comments.return_value = [
            repo_comment(95, 49, "/harness run", created=iso(90)),
        ]
        self.api.get_issue.return_value = {
            "number": 49,
            "labels": [{"name": "target:core"}],
        }
        with mock.patch.dict(
            os.environ, {dispatch.RESCUE_MINUTES_ENV: "120"}, clear=True
        ):
            rescued = dispatch.rescue_comment_commands(self.api, "o/r")
        self.assertEqual(rescued, 1)
        # Команда применилась к #49 (get_issue зовётся и сканом, и apply).
        targets = {call.args[1] for call in self.api.get_issue.call_args_list}
        self.assertEqual(targets, {49})

    def test_bot_and_foreign_and_plain_comments_are_ignored(self) -> None:
        """Боты, посторонние и обычные комментарии не применяются."""
        self.api.get_variable.return_value = "100"
        self.api.repo_issue_comments.return_value = [
            repo_comment(
                101,
                48,
                "/harness retry",
                login="free-autonomy-harness-bot[bot]",
                user_type="Bot",
                association="NONE",
            ),
            repo_comment(102, 48, "/harness retry", association="NONE"),
            repo_comment(103, 48, "обычный вопрос, не команда"),
        ]
        rescued = dispatch.rescue_comment_commands(self.api, "o/r")
        self.assertEqual(rescued, 0)
        self.api.get_issue.assert_not_called()
        self.api.add_labels.assert_not_called()
        # Watermark движется мимо неприменимых комментариев — без повторов.
        self.api.set_variable.assert_called_once_with("o/r", WATERMARK_VAR, "103")

    def test_pr_comment_command_is_skipped(self) -> None:
        """Команда в треде PR не применяется (как в event-пути)."""
        self.api.get_variable.return_value = "100"
        self.api.repo_issue_comments.return_value = [
            repo_comment(104, 7, "/harness run")
        ]
        self.api.get_issue.return_value = {
            "number": 7,
            "pull_request": {"url": "https://github.com/o/r/pull/7"},
            "labels": [],
        }
        rescued = dispatch.rescue_comment_commands(self.api, "o/r")
        self.assertEqual(rescued, 0)
        self.api.add_labels.assert_not_called()
        self.api.set_variable.assert_called_once_with("o/r", WATERMARK_VAR, "104")

    def test_rescue_survives_variable_write_failure(self) -> None:
        """Отказ записи watermark не теряет применённую команду."""
        self.api.get_variable.return_value = "100"
        self.api.repo_issue_comments.return_value = [
            repo_comment(130, 48, "/harness retry")
        ]
        self.api.get_issue.return_value = {
            "number": 48,
            "labels": [{"name": "harness:failed"}, {"name": "target:core"}],
        }
        self.api.set_variable.side_effect = GitHubError(
            403, "no variables write", "url"
        )
        self.assertEqual(dispatch.rescue_comment_commands(self.api, "o/r"), 1)
        self.api.add_labels.assert_any_call("o/r", 48, ["harness:task"])

    def test_rescue_survives_unreadable_watermark_and_api_failure(self) -> None:
        """Чтение watermark/списка упало — fail-soft, dispatch не задет."""
        self.api.get_variable.side_effect = GitHubError(403, "forbidden", "url")
        self.api.repo_issue_comments.side_effect = GitHubError(502, "bad", "url")
        self.assertEqual(dispatch.rescue_comment_commands(self.api, "o/r"), 0)
        self.api.get_issue.assert_not_called()

    def test_bad_comment_is_skipped_rest_still_applies(self) -> None:
        """Один битый комментарий не отменяет остальные команды скана."""
        self.api.get_variable.return_value = "100"
        self.api.repo_issue_comments.return_value = [
            repo_comment(110, 404, "/harness run"),  # issue не существует
            repo_comment(111, 49, "/harness continue"),
        ]
        def get_issue(repo: str, number: int) -> dict:
            if number == 404:
                raise GitHubError(404, "not found", "url")
            return {"number": number, "labels": [{"name": "target:core"}]}

        self.api.get_issue.side_effect = get_issue
        rescued = dispatch.rescue_comment_commands(self.api, "o/r")
        self.assertEqual(rescued, 1)
        self.api.add_labels.assert_any_call("o/r", 49, ["harness:continue"])
        # 404 — перманентный пропуск: watermark идёт вперёд.
        self.api.set_variable.assert_called_once_with("o/r", WATERMARK_VAR, "111")

    def test_transient_failure_stops_scan_before_replay(self) -> None:
        """502/таймаут не теряет команду и не переигрывает более новые.

        Временный сбой на 110 останавливает скан: 111 не применяется в этом
        прогоне, watermark остаётся на 100, следующий прогон начнёт с 110.
        """
        self.api.get_variable.return_value = "100"
        self.api.repo_issue_comments.return_value = [
            repo_comment(110, 48, "/harness retry"),
            repo_comment(111, 49, "/harness continue"),
        ]

        def get_issue(repo: str, number: int) -> dict:
            if number == 48:
                raise GitHubError(502, "bad gateway", "url")
            return {"number": number, "labels": [{"name": "target:core"}]}

        self.api.get_issue.side_effect = get_issue
        rescued = dispatch.rescue_comment_commands(self.api, "o/r")
        self.assertEqual(rescued, 0)
        self.api.add_labels.assert_not_called()
        # Watermark не сдвинут: 110 будет повторён, 111 не переигран.
        self.api.set_variable.assert_not_called()

    def test_permanent_and_transient_mix_stops_at_transient(self) -> None:
        self.api.get_variable.return_value = "100"
        self.api.repo_issue_comments.return_value = [
            repo_comment(110, 404, "/harness run"),   # перманентный 404
            repo_comment(111, 48, "/harness retry"),  # временный 503
            repo_comment(112, 49, "/harness continue"),
        ]

        def get_issue(repo: str, number: int) -> dict:
            if number == 404:
                raise GitHubError(404, "not found", "url")
            if number == 48:
                raise GitHubError(503, "unavailable", "url")
            return {"number": number, "labels": [{"name": "target:core"}]}

        self.api.get_issue.side_effect = get_issue
        rescued = dispatch.rescue_comment_commands(self.api, "o/r")
        self.assertEqual(rescued, 0)
        # 404 обработан навсегда, 111 отложен: watermark = 110.
        self.api.set_variable.assert_called_once_with("o/r", WATERMARK_VAR, "110")


class MainRunsRescueTest(unittest.TestCase):
    """dispatch.main: rescue выполняется на ЛЮБОМ событии, сбой — fail-soft."""

    def _queued_api(self, watermark: str) -> mock.Mock:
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
        api.list_issues.side_effect = lambda repo, labels=None, **kwargs: {
            "harness:backlog": [],
            "harness:task": [make_issue(48, ["harness:task", "target:core"])],
            "harness:continue": [],
            "harness:active": [],
            "harness:publish": [],
        }.get(labels, [])
        api.default_branch.return_value = "main"
        api.branch_sha.return_value = "a" * 40
        api.get_issue.return_value = make_issue(
            48, ["harness:task", "target:core"]
        )
        # Прогон очереди читает комментарии issue (state/progress-апсертки).
        api.issue_comments.return_value = []
        return api

    def _run_main(self, api: mock.Mock, *, event_name: str = "schedule") -> int:
        with ExitStack() as stack:
            stack.enter_context(
                mock.patch.dict(
                    os.environ,
                    {"GITHUB_REPOSITORY": "o/r", "GITHUB_EVENT_NAME": event_name},
                    clear=True,
                )
            )
            stack.enter_context(mock.patch.object(dispatch, "GitHub", return_value=api))
            stack.enter_context(
                mock.patch.object(
                    dispatch,
                    "load_target",
                    return_value={"repo": "o/fah-core", "branch": "main"},
                )
            )
            stack.enter_context(mock.patch.object(dispatch, "upsert_progress"))
            stack.enter_context(
                mock.patch.object(dispatch, "upsert_state", return_value="created")
            )
            return dispatch.main()

    def test_lost_retry_applied_on_schedule_run_and_dispatched(self) -> None:
        """(Done when) retry во время активного прогона догоняет следующим."""
        api = self._queued_api("120")
        api.repo_issue_comments.return_value = [
            repo_comment(130, 48, "/harness retry")
        ]
        api.get_issue.return_value = {
            "number": 48,
            "labels": [{"name": "harness:failed"}, {"name": "target:core"}],
        }
        api.issue_comments.return_value = []
        self.assertEqual(self._run_main(api), 0)
        # Команда применена rescue-сканом…
        api.remove_label.assert_any_call("o/r", 48, "harness:failed")
        # …и issue dispatch'нута этим же прогоном без ручного перепоста.
        api.dispatch_workflow.assert_called_once()
        payload = api.dispatch_workflow.call_args.args[3]
        self.assertEqual(payload["issue"], 48)
        # Watermark продвинут — следующий прогон команду не повторит.
        api.set_variable.assert_any_call("o/r", WATERMARK_VAR, "130")

    def test_rescue_runs_on_workflow_dispatch_and_issues_events(self) -> None:
        for event_name in ("workflow_dispatch", "issues"):
            with self.subTest(event=event_name):
                api = self._queued_api("120")
                api.repo_issue_comments.return_value = [
                    repo_comment(130, 48, "/harness retry")
                ]
                api.get_issue.return_value = {
                    "number": 48,
                    "labels": [{"name": "harness:failed"}, {"name": "target:core"}],
                }
                api.issue_comments.return_value = []
                self.assertEqual(self._run_main(api, event_name=event_name), 0)
                api.remove_label.assert_any_call("o/r", 48, "harness:failed")
                api.set_variable.assert_any_call(
                    "o/r", WATERMARK_VAR, "130"
                )

    def test_rescue_failure_does_not_break_queue_pass(self) -> None:
        """Скан упал целиком — очередь всё равно идёт (страховка, не критично)."""
        api = self._queued_api("120")
        api.repo_issue_comments.side_effect = HarnessError("api down")
        self.assertEqual(self._run_main(api), 0)
        api.dispatch_workflow.assert_called_once()
        payload = api.dispatch_workflow.call_args.args[3]
        self.assertEqual(payload["issue"], 48)

    def test_empty_scan_keeps_queue_flow(self) -> None:
        """Нет комментариев — скан тихий, watermark не трогается."""
        api = self._queued_api("120")
        api.repo_issue_comments.return_value = []
        self.assertEqual(self._run_main(api), 0)
        self.assertFalse(
            any(
                call.args[1] == WATERMARK_VAR
                for call in api.set_variable.call_args_list
            )
        )


class CommentParsingSharedTest(unittest.TestCase):
    """command_from_comment — общий парсер event-пути и rescue-скана."""

    def test_event_path_unchanged(self) -> None:
        event = {
            "issue": {"number": 9},
            "comment": {
                "body": "/harness continue\nпояснение",
                "author_association": "OWNER",
                "user": {"login": "alice", "type": "User"},
            },
        }
        self.assertEqual(dispatch.comment_label(event), "harness:continue")
        self.assertIsNone(dispatch.comment_label({"issue": {}, "comment": {}}))

    def test_scanned_comment_requires_issue_url(self) -> None:
        comment = repo_comment(130, 48, "/harness retry")
        del comment["issue_url"]
        self.assertIsNone(dispatch.issue_number_from_comment(comment))
        comment["issue_url"] = "https://api.github.com/repos/o/r/pulls/5"
        self.assertIsNone(dispatch.issue_number_from_comment(comment))


if __name__ == "__main__":
    unittest.main()
