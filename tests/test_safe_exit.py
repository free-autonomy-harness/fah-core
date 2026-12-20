"""Минимальный safe exit: терминальный harness:give-up.

Контракт:
- give-up никогда не dispatch'ится, даже если на issue остались task/failed;
- автоматический retry не обходит give-up: очередь восстанавливается только
  после ручного снятия лейбла оператором;
- give_up_issue фиксирует причину, снимает queue-лейблы и пишет
  done.state="give-up".
"""
from __future__ import annotations

import json
import os
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from publish import run as publish_run
from scripts import bootstrap_labels, dispatch, notify, resume
from scripts.common import (
    GIVE_UP_DETAIL,
    GIVE_UP_LABEL,
    STATE_MARKER,
    GitHub,
    HarnessError,
    render_progress,
)
from scripts.slot_lease import SlotLease


def make_issue(number: int, labels: list[str]) -> dict:
    return {
        "number": number,
        "title": f"[sandbox] задача {number}",
        "created_at": "2026-12-13T09:00:00Z",
        "updated_at": "2026-12-13T09:00:00Z",
        "author_association": "OWNER",
        "user": {"login": "alice"},
        "labels": [{"name": name} for name in labels],
        "state": "open",
    }


class GiveUpDispatchTest(unittest.TestCase):
    def _api(self, issue: dict) -> mock.Mock:
        api = mock.Mock()
        variables: dict[tuple[str, str], str] = {}

        def get_variable(repo: str, name: str) -> str | None:
            if name == "HARNESS_PAUSED":
                return "false"
            if name == dispatch.COMMENT_WATERMARK_VAR:
                return "1000"
            return variables.get((repo, name))

        def set_variable(repo: str, name: str, value: str) -> None:
            variables[(repo, name)] = value

        api.get_variable.side_effect = get_variable
        api.set_variable.side_effect = set_variable
        api.repo_issue_comments.return_value = []
        api.issue_comments.return_value = []
        api.get_issue.return_value = issue
        api.list_issues.side_effect = lambda repo, labels=None, **kwargs: (
            [issue] if labels == "harness:task" else []
        )
        api.default_branch.return_value = "main"
        api.branch_sha.return_value = "a" * 40
        return api

    def _run_dispatch(self, api: mock.Mock) -> tuple[int, mock.Mock]:
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True),
            mock.patch.object(dispatch, "GitHub", return_value=api),
            mock.patch.object(
                dispatch,
                "load_target",
                return_value={"repo": "o/harness-sandbox", "branch": "main"},
            ),
            mock.patch.object(dispatch, "upsert_progress") as progress,
            mock.patch.object(dispatch, "upsert_state", return_value="created"),
        ):
            code = dispatch.main()
        return code, progress

    def test_give_up_issue_is_not_dispatched(self) -> None:
        issue = make_issue(
            9,
            ["harness:task", "harness:failed", GIVE_UP_LABEL, "target:sandbox"],
        )
        api = self._api(issue)

        code, progress = self._run_dispatch(api)

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        api.add_labels.assert_not_called()
        api.remove_label.assert_not_called()
        queued = [
            call.kwargs["queued"]
            for call in progress.call_args_list
            if "queued" in call.kwargs
        ]
        self.assertEqual(queued, [{"state": "done", "detail": GIVE_UP_DETAIL}])

    def test_manual_retry_cannot_bypass_give_up(self) -> None:
        api = mock.Mock()
        labels = ["harness:task", "harness:failed", GIVE_UP_LABEL]

        with mock.patch.object(dispatch, "upsert_progress") as progress:
            result = dispatch.acknowledge_manual_retry(api, "o/r", 9, labels)

        self.assertEqual(result, labels)
        api.remove_label.assert_not_called()
        api.add_labels.assert_not_called()
        progress.assert_not_called()

    def test_comment_retry_is_ignored_while_give_up_exists(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = {
            "number": 9,
            "labels": [{"name": GIVE_UP_LABEL}],
        }
        event = {
            "issue": {"number": 9},
            "comment": {
                "body": "/harness retry",
                "author_association": "OWNER",
                "user": {"login": "alice", "type": "User"},
            },
        }

        with mock.patch.object(dispatch, "upsert_progress") as progress:
            self.assertTrue(dispatch.apply_comment_command(api, "o/r", event))

        api.add_labels.assert_not_called()
        api.remove_label.assert_not_called()
        self.assertEqual(
            progress.call_args.kwargs["queued"],
            {"state": "done", "detail": GIVE_UP_DETAIL},
        )

    def test_retry_works_after_operator_removes_give_up(self) -> None:
        issue = make_issue(
            10,
            ["harness:task", "harness:failed", "target:sandbox"],
        )
        api = self._api(issue)

        code, _ = self._run_dispatch(api)

        self.assertEqual(code, 0)
        api.remove_label.assert_any_call("o/r", 10, "harness:failed")
        api.dispatch_workflow.assert_called_once()
        self.assertEqual(api.dispatch_workflow.call_args.args[3]["issue"], 10)

    def test_live_read_failure_after_dispatch_does_not_give_up(self) -> None:
        # Регрессия #269: после успешного dispatch_workflow live-read больше не
        # нужен. Ошибка чтения на этом этапе НЕ означает give-up (#200): нельзя
        # писать done=give-up и повторно снимать active/lease у уже запущенного
        # run, иначе dispatch не засчитывается (dispatched += 1 пропущен) и слот
        # освобождается под живым агентом.
        issue = make_issue(10, ["harness:task", "harness:failed", "target:sandbox"])
        api = self._api(issue)
        started = {"value": False}

        def get_issue(repo: str, number: int) -> dict:
            if started["value"]:
                raise RuntimeError("live labels read failed (simulated)")
            return issue

        api.get_issue.side_effect = get_issue
        api.dispatch_workflow.side_effect = lambda *a, **k: started.update(value=True)

        with mock.patch.object(dispatch, "_release_slot_lease") as release:
            code, progress = self._run_dispatch(api)

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_called_once()
        release.assert_not_called()
        api.remove_label.assert_any_call("o/r", 10, "harness:task")
        for call in api.remove_label.call_args_list:
            self.assertNotEqual(call.args[2], "harness:active")
        give_up_writes = [
            call
            for call in progress.call_args_list
            if (call.kwargs.get("done") or {}).get("state") == "give-up"
        ]
        self.assertEqual(give_up_writes, [])

    def test_resume_does_not_requeue_give_up(self) -> None:
        issue = make_issue(
            11,
            ["harness:failed", GIVE_UP_LABEL, "target:sandbox"],
        )
        api = mock.Mock()
        api.list_issues.side_effect = lambda repo, labels, **kwargs: (
            [issue]
            if labels in {"harness:failed", GIVE_UP_LABEL}
            else []
        )
        api.issue_comments.return_value = []
        api.default_branch.return_value = "main"

        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True),
            mock.patch.object(resume, "GitHub", return_value=api),
        ):
            code = resume.main()

        self.assertEqual(code, 0)
        api.add_labels.assert_not_called()
        api.remove_label.assert_not_called()
        api.dispatch_workflow.assert_not_called()

    def test_resume_live_read_blocks_stale_failed_snapshot(self) -> None:
        stale = make_issue(12, ["harness:failed", "target:sandbox"])
        api = mock.Mock()
        api.list_issues.side_effect = lambda repo, labels, **kwargs: (
            [stale] if labels == "harness:failed" else []
        )
        api.get_issue.return_value = make_issue(12, [GIVE_UP_LABEL])
        api.issue_comments.return_value = []
        api.default_branch.return_value = "main"

        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True),
            mock.patch.object(resume, "GitHub", return_value=api),
        ):
            code = resume.main()

        self.assertEqual(code, 0)
        api.add_labels.assert_not_called()
        api.remove_label.assert_not_called()
        api.dispatch_workflow.assert_not_called()


def _core_no_give_up() -> mock.Mock:
    core = mock.Mock()
    core.get_issue.return_value = {"number": 9, "labels": []}
    return core


class GiveUpIssueTest(unittest.TestCase):
    def test_give_up_issue_records_reason_and_terminal_state(self) -> None:
        core = _core_no_give_up()

        with mock.patch.object(publish_run, "upsert_progress") as progress:
            code = publish_run.give_up_issue(
                core,
                "o/core",
                9,
                "внешний шаг невозможен без решения оператора",
            )

        self.assertEqual(code, 0)
        core.add_labels.assert_called_once_with("o/core", 9, [GIVE_UP_LABEL])
        for label in ("harness:active", "harness:task", "harness:continue"):
            core.remove_label.assert_any_call("o/core", 9, label)
        body = core.comment.call_args.args[2]
        self.assertIn("внешний шаг невозможен без решения оператора", body)
        self.assertIn(GIVE_UP_LABEL, body)
        done = progress.call_args.kwargs["done"]
        self.assertEqual(done["state"], "give-up")
        self.assertEqual(
            progress.call_args.kwargs["queued"],
            {"state": "done", "detail": GIVE_UP_DETAIL},
        )

    def test_exit_contract_success_zero_failure_one(self) -> None:
        # Нит ревью #298: успешный give-up и идемпотентный no-op — не ошибка
        # пайплайна, они возвращают 0; откат транзакции остаётся 1.
        core = _core_no_give_up()
        with (
            mock.patch.object(publish_run, "upsert_progress", return_value=True),
            mock.patch.object(publish_run, "release_slot_lease"),
        ):
            self.assertEqual(publish_run.give_up_issue(core, "o/core", 9, "ok"), 0)

        already = mock.Mock()
        already.get_issue.return_value = {
            "number": 9,
            "labels": [{"name": GIVE_UP_LABEL}],
        }
        with (
            mock.patch.object(publish_run, "upsert_progress"),
            mock.patch.object(publish_run, "release_slot_lease"),
        ):
            self.assertEqual(publish_run.give_up_issue(already, "o/core", 9, "noop"), 0)

        failing = _core_no_give_up()
        failing.comment.side_effect = HarnessError("comment boom")
        with (
            mock.patch.object(publish_run, "upsert_progress"),
            mock.patch.object(publish_run, "release_slot_lease"),
        ):
            self.assertEqual(publish_run.give_up_issue(failing, "o/core", 9, "fail"), 1)

    def test_canonical_give_up_label_is_ensured_before_add(self) -> None:
        core = _core_no_give_up()

        with (
            mock.patch.object(publish_run, "upsert_progress", return_value=True),
            mock.patch.object(publish_run, "release_slot_lease"),
        ):
            code = publish_run.give_up_issue(core, "o/core", 9, "причина")

        self.assertEqual(code, 0)
        core.ensure_label.assert_called_once_with(
            "o/core",
            GIVE_UP_LABEL,
            "B60205",
            publish_run.GIVE_UP_LABEL_DESCRIPTION,
        )
        mutations = [
            call[0]
            for call in core.method_calls
            if call[0] in {"ensure_label", "add_labels"}
        ]
        self.assertEqual(mutations, ["ensure_label", "add_labels"])

    def test_ensure_label_failure_aborts_before_add_labels(self) -> None:
        core = _core_no_give_up()
        core.ensure_label.side_effect = HarnessError("labels endpoint down")

        with (
            mock.patch.object(publish_run, "upsert_progress") as progress,
            mock.patch.object(publish_run, "release_slot_lease") as release,
        ):
            code = publish_run.give_up_issue(core, "o/core", 9, "причина")

        self.assertEqual(code, 1)
        core.add_labels.assert_not_called()
        progress.assert_not_called()
        release.assert_called_once_with(core, "o/core", 9)

    def test_record_stagnation_uses_give_up(self) -> None:
        core = mock.Mock()

        with mock.patch.object(
            publish_run, "give_up_issue", return_value=0
        ) as give_up:
            code = publish_run.record_stagnation(
                core,
                "o/core",
                9,
                6,
                2,
                "live-проверка на проде",
                None,
            )

        self.assertEqual(code, 0)
        give_up.assert_called_once()
        args = give_up.call_args.args
        self.assertEqual(args[:3], (core, "o/core", 9))
        self.assertIn("Код не менялся 2 итерации подряд", args[3])
        self.assertIn("live-проверка на проде", give_up.call_args.args[3])

    def test_record_stagnation_forwards_cancel_clients_only(self) -> None:
        # Slice 3: специализированные клиенты доходят до give_up_issue
        # ровно как cancel_clients; основной core не подменяется.
        core = mock.Mock()
        clients = {"o/work": mock.Mock(), "o/fah-manage-settings": mock.Mock()}

        with mock.patch.object(
            publish_run, "give_up_issue", return_value=0
        ) as give_up:
            code = publish_run.record_stagnation(
                core, "o/core", 9, 6, 2, "live-проверка", None,
                cancel_clients=clients,
            )

        self.assertEqual(code, 0)
        self.assertIs(give_up.call_args.args[0], core)
        self.assertIs(give_up.call_args.kwargs["cancel_clients"], clients)


class GiveUpTransactionTest(unittest.TestCase):
    """Terminal валиден только вместе с причиной; ошибки записи fail-closed."""

    def test_blank_reason_is_rejected_without_mutation(self) -> None:
        core = mock.Mock()

        for reason in ("", "   ", "\n\t"):
            with self.subTest(reason=reason):
                with self.assertRaises(ValueError):
                    publish_run.give_up_issue(core, "o/core", 9, reason)

        core.add_labels.assert_not_called()
        core.comment.assert_not_called()
        core.remove_label.assert_not_called()

    def test_reason_comment_failure_rolls_back_terminal_label(self) -> None:
        core = _core_no_give_up()
        core.comment.side_effect = HarnessError("comment failed")

        with (
            mock.patch.object(publish_run, "upsert_progress") as progress,
            mock.patch.object(publish_run, "release_slot_lease") as release,
        ):
            code = publish_run.give_up_issue(core, "o/core", 9, "нет доступа к OAuth")

        self.assertEqual(code, 1)
        progress.assert_not_called()
        core.add_labels.assert_called_once_with("o/core", 9, [GIVE_UP_LABEL])
        self.assertIn(
            mock.call.remove_label("o/core", 9, GIVE_UP_LABEL),
            core.remove_label.call_args_list,
        )
        release.assert_called_once_with(core, "o/core", 9)

    def test_progress_failure_rolls_back_terminal_label(self) -> None:
        core = _core_no_give_up()

        with (
            mock.patch.object(publish_run, "upsert_progress", return_value=False),
            mock.patch.object(publish_run, "release_slot_lease"),
        ):
            code = publish_run.give_up_issue(core, "o/core", 9, "внешний ресурс недоступен")

        self.assertEqual(code, 1)
        core.comment.assert_called_once()
        self.assertIn(
            mock.call.remove_label("o/core", 9, GIVE_UP_LABEL),
            core.remove_label.call_args_list,
        )

    def test_cleanup_removes_stale_lifecycle_labels_and_releases_slot(self) -> None:
        core = _core_no_give_up()

        with (
            mock.patch.object(publish_run, "upsert_progress", return_value=True),
            mock.patch.object(publish_run, "release_slot_lease") as release,
        ):
            code = publish_run.give_up_issue(core, "o/core", 9, "нужна ручная проверка")

        self.assertEqual(code, 0)
        removed = {call.args[2] for call in core.remove_label.call_args_list}
        self.assertTrue(
            {
                "harness:active",
                "harness:task",
                "harness:continue",
                "harness:failed",
                "harness:dry-run",
                "harness:needs-labels",
                "harness:publish",
            }.issubset(removed)
        )
        release.assert_called_once_with(core, "o/core", 9)

    def test_slot_release_fallback_runs_when_active_label_removal_fails(self) -> None:
        core = _core_no_give_up()

        def remove_label(repo: str, number: int, label: str) -> None:
            if label == "harness:active":
                raise HarnessError("label endpoint failed")

        core.remove_label.side_effect = remove_label
        with (
            mock.patch.object(publish_run, "upsert_progress", return_value=True),
            mock.patch.object(publish_run, "release_slot_lease") as release,
        ):
            code = publish_run.give_up_issue(core, "o/core", 9, "ошибка инфраструктуры")

        self.assertEqual(code, 0)
        release.assert_called_once_with(core, "o/core", 9)

    def test_second_call_is_idempotent_no_second_comment_or_progress(self) -> None:
        core = mock.Mock()
        core.get_issue.return_value = {
            "number": 9,
            "labels": [{"name": GIVE_UP_LABEL}],
        }

        with (
            mock.patch.object(publish_run, "upsert_progress") as progress,
            mock.patch.object(publish_run, "release_slot_lease") as release,
        ):
            code = publish_run.give_up_issue(core, "o/core", 9, "повторная причина")

        self.assertEqual(code, 0)
        core.add_labels.assert_not_called()
        core.comment.assert_not_called()
        progress.assert_not_called()
        # Lifecycle-остаток всё равно дочищается, slot освобождается.
        core.remove_label.assert_any_call("o/core", 9, "harness:task")
        release.assert_called_once_with(core, "o/core", 9)

    def test_live_read_failure_aborts_without_mutation(self) -> None:
        core = mock.Mock()
        core.get_issue.side_effect = HarnessError("network down")

        with (
            mock.patch.object(publish_run, "upsert_progress") as progress,
            mock.patch.object(publish_run, "release_slot_lease") as release,
        ):
            code = publish_run.give_up_issue(core, "o/core", 9, "причина")

        self.assertEqual(code, 1)
        core.add_labels.assert_not_called()
        core.comment.assert_not_called()
        core.remove_label.assert_not_called()
        progress.assert_not_called()
        release.assert_not_called()


BOT_LOGIN = "free-autonomy-harness-bot[bot]"


def _state_comment(run_id: int) -> dict:
    state = {"iteration": 2, "run_id": str(run_id), "finished": False}
    return {
        "id": 1,
        "user": {"login": BOT_LOGIN},
        "body": f"text\n\n{STATE_MARKER}\n```json\n{json.dumps(state)}\n```\n",
    }


def _progress_comment() -> dict:
    progress = {
        "dispatch": {
            "state": "done",
            "url": "https://github.com/o/core/actions/runs/901",
        },
        "agent": {
            "state": "running",
            "url": "https://github.com/o/work/actions/runs/555",
        },
        "verify": {
            "state": "running",
            "url": "https://github.com/o/core/actions/runs/902",
        },
        "repo_create": {
            "state": "pending",
            "repo": "o/harness-notes",
            "attempts": 1,
            "run_id": 700,
        },
    }
    return {"id": 2, "user": {"login": BOT_LOGIN}, "body": render_progress(progress)}


class GitHubWorkflowRunClientTest(unittest.TestCase):
    """Endpoints отмены/списка runs (slice 2): actions cancel по контракту API."""

    def test_cancel_and_list_workflow_runs_endpoints(self) -> None:
        gh = GitHub(token="t")
        gh.post = mock.Mock()
        gh.get = mock.Mock(return_value={"workflow_runs": [{"id": 1}, {"id": 2}]})
        gh.cancel_workflow_run("o/work", 555)
        gh.post.assert_called_once_with("/repos/o/work/actions/runs/555/cancel", None)
        runs = gh.list_workflow_runs("o/work")
        gh.get.assert_called_once_with("/repos/o/work/actions/runs?per_page=100")
        self.assertEqual([run["id"] for run in runs], [1, 2])


class GiveUpCancelLiveRunsTest(unittest.TestCase):
    """Slice 2: после подтверждённого give-up отменяются только активные
    runs этого issue; ошибки отмены не откатывают terminal; повторный
    give-up отмену не дублирует."""

    ENV = {"HARNESS_MANAGE_REPO": "o/fah-manage-settings"}

    def _core(self, *, dispatch_status: str = "completed") -> mock.Mock:
        core = mock.Mock()
        core.get_issue.return_value = {"number": 9, "labels": []}
        core.issue_comments.return_value = [_state_comment(555), _progress_comment()]
        listed = {
            "o/core": [
                {"id": 777, "status": "in_progress", "head_branch": "harness/issue-9-777"},
                {"id": 778, "status": "completed", "conclusion": "success",
                 "head_branch": "harness/issue-9-778"},
                {"id": 779, "status": "in_progress", "head_branch": "main"},
            ],
            "o/work": [
                {"id": 556, "status": "in_progress", "head_branch": "harness/issue-12-556"},
            ],
            "o/fah-manage-settings": [],
        }
        core.list_workflow_runs.side_effect = lambda repo, **kwargs: listed.get(repo, [])
        statuses = {
            ("o/work", 555): {"id": 555, "status": "in_progress", "head_branch": "main"},
            ("o/core", 901): {
                "id": 901, "status": dispatch_status,
                "conclusion": "success" if dispatch_status == "completed" else None,
            },
            ("o/core", 902): {"id": 902, "status": "completed", "conclusion": "success"},
            ("o/fah-manage-settings", 700): {"id": 700, "status": "queued"},
        }
        core.get_workflow_run.side_effect = lambda repo, rid: statuses[(repo, int(rid))]
        return core

    def _give_up(self, core: mock.Mock):
        with (
            mock.patch.dict(os.environ, self.ENV, clear=True),
            mock.patch.object(publish_run, "upsert_progress", return_value=True) as progress,
            mock.patch.object(publish_run, "release_slot_lease"),
        ):
            code = publish_run.give_up_issue(core, "o/core", 9, "стоп, внешний блокер")
        return code, progress

    @staticmethod
    def _cancelled(core: mock.Mock) -> set[tuple[str, int]]:
        return {(call.args[0], call.args[1]) for call in core.cancel_workflow_run.call_args_list}

    def test_active_runs_cancelled_completed_and_unrelated_skipped(self) -> None:
        core = self._core()
        code, progress = self._give_up(core)

        self.assertEqual(code, 0)
        core.add_labels.assert_called_once_with("o/core", 9, [GIVE_UP_LABEL])
        core.comment.assert_called_once()
        # Активные и связанные с issue: state run 555 (work), repo_create run
        # 700 (manage), branch run 777 (core). Завершённые (901/902/778),
        # чужой issue (556) и main-run (779) — не трогаем.
        self.assertEqual(
            self._cancelled(core),
            {("o/work", 555), ("o/fah-manage-settings", 700), ("o/core", 777)},
        )
        self.assertNotIn(
            mock.call.remove_label("o/core", 9, GIVE_UP_LABEL),
            core.remove_label.call_args_list,
        )
        # Итог отмены дописан в progress вторым upsert'ом done=give-up.
        self.assertEqual(progress.call_count, 2)
        detail = progress.call_args_list[1].kwargs["done"]["detail"]
        self.assertEqual(progress.call_args_list[1].kwargs["done"]["state"], "give-up")
        for run_id in ("555", "700", "777"):
            self.assertIn(run_id, detail)

    def test_cancel_error_does_not_roll_back_give_up(self) -> None:
        core = self._core()
        core.cancel_workflow_run.side_effect = HarnessError("cancel boom")
        code, progress = self._give_up(core)

        self.assertEqual(code, 0)
        self.assertEqual(
            self._cancelled(core),
            {("o/work", 555), ("o/fah-manage-settings", 700), ("o/core", 777)},
        )
        core.add_labels.assert_called_once_with("o/core", 9, [GIVE_UP_LABEL])
        self.assertNotIn(
            mock.call.remove_label("o/core", 9, GIVE_UP_LABEL),
            core.remove_label.call_args_list,
        )
        core.comment.assert_called_once()
        detail = progress.call_args_list[1].kwargs["done"]["detail"]
        self.assertIn("ошибки отмены runs", detail)
        self.assertIn("cancel boom", detail)

    def test_repeat_give_up_does_not_duplicate_cancel(self) -> None:
        core = self._core()
        with (
            mock.patch.dict(os.environ, self.ENV, clear=True),
            mock.patch.object(publish_run, "upsert_progress", return_value=True) as progress,
            mock.patch.object(publish_run, "release_slot_lease"),
        ):
            self.assertEqual(
                publish_run.give_up_issue(core, "o/core", 9, "стоп"), 0
            )
            core.cancel_workflow_run.reset_mock()
            comments_after_first = core.comment.call_count
            progress_after_first = progress.call_count
            core.get_issue.return_value = {
                "number": 9,
                "labels": [{"name": GIVE_UP_LABEL}],
            }
            self.assertEqual(
                publish_run.give_up_issue(core, "o/core", 9, "повтор"), 0
            )

        core.cancel_workflow_run.assert_not_called()
        self.assertEqual(core.comment.call_count, comments_after_first)
        self.assertEqual(progress.call_count, progress_after_first)

    def _state_only_core(self, run_id: int, listed: dict) -> mock.Mock:
        core = mock.Mock()
        core.get_issue.return_value = {"number": 9, "labels": []}
        core.issue_comments.return_value = [_state_comment(run_id)]
        core.list_workflow_runs.side_effect = (
            lambda repo, **kwargs: listed.get(repo, [])
        )
        return core

    def test_state_only_agent_run_cancelled_via_work_repo_env(self) -> None:
        core = self._state_only_core(
            888,
            {
                "o/work": [
                    {
                        "id": 888,
                        "status": "in_progress",
                        "head_branch": "main",
                        "name": "work / agent",
                        "path": ".github/workflows/agent.yml",
                    }
                ],
                "o/core": [],
            },
        )
        env = {**self.ENV, "WORK_RUN_REPO": "o/work"}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(publish_run, "upsert_progress", return_value=True),
            mock.patch.object(publish_run, "release_slot_lease"),
        ):
            code = publish_run.give_up_issue(core, "o/core", 9, "стоп")

        self.assertEqual(code, 0)
        self.assertEqual(self._cancelled(core), {("o/work", 888)})

    def test_state_only_unconfirmed_run_not_cancelled(self) -> None:
        # Голый state run_id без URL-привязки: repo угадан (issue-репо), а
        # run по этому id там — чужой publish. Отмена запрещена, give-up валиден.
        core = self._state_only_core(
            999,
            {
                "o/core": [
                    {
                        "id": 999,
                        "status": "in_progress",
                        "head_branch": "main",
                        "name": "core / publish",
                        "path": ".github/workflows/publish.yml",
                    }
                ],
            },
        )
        code, _progress = self._give_up(core)

        self.assertEqual(code, 0)
        core.cancel_workflow_run.assert_not_called()
        core.add_labels.assert_called_once_with("o/core", 9, [GIVE_UP_LABEL])
        core.comment.assert_called_once()

    def test_own_run_is_never_cancelled(self) -> None:
        core = self._core(dispatch_status="in_progress")
        env = {**self.ENV, "GITHUB_REPOSITORY": "o/core", "GITHUB_RUN_ID": "901"}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(publish_run, "upsert_progress", return_value=True),
            mock.patch.object(publish_run, "release_slot_lease"),
        ):
            code = publish_run.give_up_issue(core, "o/core", 9, "стоп")

        self.assertEqual(code, 0)
        self.assertNotIn(("o/core", 901), self._cancelled(core))
        self.assertIn(("o/work", 555), self._cancelled(core))


class GiveUpCancelClientsTest(unittest.TestCase):
    """Slice 3: cross-repo cancel идёт специализированными токенами.

    Основной ``core``-клиент этими клиентами не расширяется: он
    по-прежнему обслуживает только issue-репо, а work/manage runs
    list/get/cancel выполняет клиент своего репозитория. 403 на
    cross-repo отмене — честная деградация в progress, terminal не
    откатывается; ownership-проверки slice 2 (чужая ветка, неподтверждённый
    голый run_id) специализированным клиентом не ослабляются.
    """

    ENV = {"HARNESS_MANAGE_REPO": "o/fah-manage-settings"}

    def _clients(self):
        core = mock.Mock()
        core.get_issue.return_value = {"number": 9, "labels": []}
        core.issue_comments.return_value = [_state_comment(555), _progress_comment()]
        core.list_workflow_runs.side_effect = lambda repo, **kwargs: {
            "o/core": [
                {"id": 777, "status": "in_progress", "head_branch": "harness/issue-9-777"},
                {"id": 779, "status": "in_progress", "head_branch": "main"},
            ]
        }.get(repo, [])
        core.get_workflow_run.side_effect = lambda repo, rid: {
            ("o/core", 901): {"id": 901, "status": "completed", "conclusion": "success"},
            ("o/core", 902): {"id": 902, "status": "completed", "conclusion": "success"},
        }[(repo, int(rid))]

        work = mock.Mock()
        work.list_workflow_runs.return_value = [
            {"id": 556, "status": "in_progress", "head_branch": "harness/issue-12-556"}
        ]
        work.get_workflow_run.return_value = {
            "id": 555, "status": "in_progress", "head_branch": "main"
        }

        manage = mock.Mock()
        manage.list_workflow_runs.return_value = []
        manage.get_workflow_run.return_value = {"id": 700, "status": "queued"}

        clients = {"o/work": work, "o/fah-manage-settings": manage}
        return core, work, manage, clients

    def _give_up(self, core, clients):
        with (
            mock.patch.dict(os.environ, self.ENV, clear=True),
            mock.patch.object(publish_run, "upsert_progress", return_value=True) as progress,
            mock.patch.object(publish_run, "release_slot_lease"),
        ):
            code = publish_run.give_up_issue(
                core, "o/core", 9, "стоп, внешний блокер",
                cancel_clients=clients,
            )
        return code, progress

    @staticmethod
    def _cancelled(client: mock.Mock) -> set[tuple[str, int]]:
        return {(call.args[0], call.args[1]) for call in client.cancel_workflow_run.call_args_list}

    def test_cross_repo_runs_cancelled_with_dedicated_clients(self) -> None:
        core, work, manage, clients = self._clients()
        code, progress = self._give_up(core, clients)

        self.assertEqual(code, 0)
        self.assertEqual(self._cancelled(work), {("o/work", 555)})
        self.assertEqual(self._cancelled(manage), {("o/fah-manage-settings", 700)})
        self.assertEqual(self._cancelled(core), {("o/core", 777)})
        # Основной клиент cross-repo runs не листал и не отменял.
        self.assertEqual(
            [c.args[0] for c in core.list_workflow_runs.call_args_list], ["o/core"]
        )
        self.assertEqual(
            [c.args[0] for c in work.list_workflow_runs.call_args_list], ["o/work"]
        )
        self.assertEqual(
            [c.args[0] for c in manage.list_workflow_runs.call_args_list],
            ["o/fah-manage-settings"],
        )
        # Чужой issue (556, ветка harness/issue-12) не тронут.
        self.assertNotIn(("o/work", 556), self._cancelled(work))
        # Terminal стоит, отката лейбла нет.
        core.add_labels.assert_called_once_with("o/core", 9, [GIVE_UP_LABEL])
        self.assertNotIn(
            mock.call.remove_label("o/core", 9, GIVE_UP_LABEL),
            core.remove_label.call_args_list,
        )
        detail = progress.call_args_list[1].kwargs["done"]["detail"]
        for run_id in ("555", "700", "777"):
            self.assertIn(run_id, detail)

    def test_cross_repo_403_does_not_roll_back_terminal(self) -> None:
        core, work, manage, clients = self._clients()
        work.cancel_workflow_run.side_effect = HarnessError(
            "403 Forbidden: Resource not accessible by integration"
        )
        code, progress = self._give_up(core, clients)

        self.assertEqual(code, 0)
        # Отмена запрошена именно work-клиентом; остальные кандидаты
        # (manage/core) от ошибки соседа не пострадали.
        self.assertEqual(self._cancelled(work), {("o/work", 555)})
        self.assertEqual(self._cancelled(manage), {("o/fah-manage-settings", 700)})
        self.assertEqual(self._cancelled(core), {("o/core", 777)})
        core.add_labels.assert_called_once_with("o/core", 9, [GIVE_UP_LABEL])
        core.comment.assert_called_once()
        self.assertNotIn(
            mock.call.remove_label("o/core", 9, GIVE_UP_LABEL),
            core.remove_label.call_args_list,
        )
        self.assertEqual(progress.call_args_list[1].kwargs["done"]["state"], "give-up")
        detail = progress.call_args_list[1].kwargs["done"]["detail"]
        self.assertIn("ошибки отмены runs", detail)
        self.assertIn("403", detail)

    def test_unconfirmed_state_run_not_cancelled_even_with_client(self) -> None:
        # Голый state run_id, угаданный work-репо: без agent/branch
        # подтверждения специализированный клиент отмену не выполняет.
        core, work, _manage, _clients = self._clients()
        core.issue_comments.return_value = [_state_comment(999)]
        core.list_workflow_runs.side_effect = lambda repo, **kwargs: []
        work.list_workflow_runs.return_value = [
            {
                "id": 999,
                "status": "in_progress",
                "head_branch": "main",
                "name": "o / publish",
                "path": ".github/workflows/publish.yml",
            }
        ]
        env = {**self.ENV, "WORK_RUN_REPO": "o/work"}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(publish_run, "upsert_progress", return_value=True),
            mock.patch.object(publish_run, "release_slot_lease"),
        ):
            code = publish_run.give_up_issue(
                core, "o/core", 9, "стоп",
                cancel_clients={"o/work": work},
            )

        self.assertEqual(code, 0)
        work.cancel_workflow_run.assert_not_called()
        core.cancel_workflow_run.assert_not_called()
        core.add_labels.assert_called_once_with("o/core", 9, [GIVE_UP_LABEL])
        core.comment.assert_called_once()


class BuildGiveUpCancelClientsTest(unittest.TestCase):
    """Slice 3: сборка клиентов из env publish job — только заданные токены."""

    def test_builds_work_and_manage_clients_from_env_tokens(self) -> None:
        env = {
            "WORK_CANCEL_TOKEN": "work-cancel-token",
            "WORK_REPO": "o/work",
            "MANAGE_TOKEN": "manage-token",
            "MANAGE_REPO": "o/fah-manage-settings",
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(
                publish_run, "GitHub", side_effect=lambda token=None: f"client:{token}"
            ),
        ):
            clients = publish_run.build_give_up_cancel_clients("o/core", "o/target")

        self.assertEqual(
            clients,
            {
                "o/work": "client:work-cancel-token",
                "o/fah-manage-settings": "client:manage-token",
            },
        )

    def test_manage_repo_derived_from_target_owner_like_kernel_merge(self) -> None:
        with (
            mock.patch.dict(os.environ, {"MANAGE_TOKEN": "manage-token"}, clear=True),
            mock.patch.object(
                publish_run, "GitHub", side_effect=lambda token=None: f"client:{token}"
            ),
        ):
            clients = publish_run.build_give_up_cancel_clients("o/core", "x/target")

        self.assertEqual(clients, {"x/fah-manage-settings": "client:manage-token"})

    def test_empty_tokens_build_nothing_and_never_fall_back_to_gh_token(self) -> None:
        # GitHub("") подхватил бы GH_TOKEN основного потока — пустые
        # cancel-токены обязаны давать None без создания клиентов.
        with (
            mock.patch.dict(
                os.environ,
                {
                    "GH_TOKEN": "core-token",
                    "WORK_CANCEL_TOKEN": "",
                    "WORK_REPO": "o/work",
                    "MANAGE_TOKEN": "",
                    "MANAGE_REPO": "o/fah-manage-settings",
                },
                clear=True,
            ),
            mock.patch.object(publish_run, "GitHub") as github_cls,
        ):
            self.assertIsNone(
                publish_run.build_give_up_cancel_clients("o/core", "o/target")
            )
        github_cls.assert_not_called()


class GiveUpRepoEnvNamesTest(unittest.TestCase):
    """Единая нормализация env-имён репозиториев give-up-пути.

    До неё discovery читал только ``WORK_RUN_REPO``/``HARNESS_MANAGE_REPO``,
    а сборка cancel-клиентов и self-refs — по-разному; publish.yml при этом
    задаёт ``WORK_REPO``/``MANAGE_REPO``. Тесты фиксируют один приоритет:
    основное имя первым, legacy-алиас вторым.
    """

    def test_canonical_repo_env_precedence(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "WORK_RUN_REPO": "o/run",
                "WORK_REPO": "o/work",
                "HARNESS_MANAGE_REPO": "o/manage",
                "MANAGE_REPO": "o/legacy",
            },
            clear=True,
        ):
            self.assertEqual(
                publish_run._repo_env(publish_run.WORK_REPO_ENVS), "o/run"
            )
            self.assertEqual(
                publish_run._repo_env(publish_run.MANAGE_REPO_ENVS), "o/manage"
            )

    def test_state_run_repo_uses_work_repo_alias(self) -> None:
        core = mock.Mock()
        core.get_issue.return_value = {"number": 9, "labels": []}
        core.issue_comments.return_value = [_state_comment(888)]
        core.list_workflow_runs.side_effect = lambda repo, **kwargs: (
            [
                {
                    "id": 888,
                    "status": "in_progress",
                    "head_branch": "main",
                    "name": "work / agent",
                    "path": ".github/workflows/agent.yml",
                }
            ]
            if repo == "o/work"
            else []
        )

        with (
            mock.patch.dict(os.environ, {"WORK_REPO": "o/work"}, clear=True),
            mock.patch.object(publish_run, "upsert_progress", return_value=True),
            mock.patch.object(publish_run, "release_slot_lease"),
        ):
            code = publish_run.give_up_issue(core, "o/core", 9, "стоп")

        self.assertEqual(code, 0)
        core.cancel_workflow_run.assert_called_once_with("o/work", 888)

    def test_repo_create_marker_uses_manage_repo_alias(self) -> None:
        core = mock.Mock()
        core.get_issue.return_value = {"number": 9, "labels": []}
        core.issue_comments.return_value = [
            {
                "id": 2,
                "user": {"login": BOT_LOGIN},
                "body": render_progress(
                    {"repo_create": {"state": "pending", "run_id": 700}}
                ),
            }
        ]
        core.list_workflow_runs.side_effect = lambda repo, **kwargs: (
            [{"id": 700, "status": "queued"}]
            if repo == "o/fah-manage-settings"
            else []
        )

        with (
            mock.patch.dict(
                os.environ, {"MANAGE_REPO": "o/fah-manage-settings"}, clear=True
            ),
            mock.patch.object(publish_run, "upsert_progress", return_value=True),
            mock.patch.object(publish_run, "release_slot_lease"),
        ):
            code = publish_run.give_up_issue(core, "o/core", 9, "стоп")

        self.assertEqual(code, 0)
        core.cancel_workflow_run.assert_called_once_with(
            "o/fah-manage-settings", 700
        )


class TerminalFailureTest(unittest.TestCase):
    def test_record_failure_does_not_overwrite_give_up(self) -> None:
        core = mock.Mock()
        core.get_issue.return_value = {
            "number": 9,
            "labels": [{"name": GIVE_UP_LABEL}],
        }
        target = mock.Mock()

        with (
            mock.patch.object(publish_run, "upsert_progress") as progress,
            mock.patch.object(publish_run, "close_pr") as close_pr,
            mock.patch.object(publish_run, "set_status") as set_status,
        ):
            code = publish_run.record_failure(
                core,
                "o/core",
                9,
                "verify failed",
                target_api=target,
                target_repo="o/target",
                head="a" * 40,
                pr={"number": 7},
                branch="harness/issue-9-123",
            )

        self.assertEqual(code, 1)
        progress.assert_not_called()
        close_pr.assert_not_called()
        set_status.assert_not_called()
        core.add_labels.assert_not_called()
        core.remove_label.assert_not_called()
        core.comment.assert_not_called()

    def test_record_failure_live_read_error_fails_closed(self) -> None:
        core = mock.Mock()
        core.get_issue.side_effect = HarnessError("network down")
        target = mock.Mock()

        with (
            mock.patch.object(publish_run, "upsert_progress") as progress,
            mock.patch.object(publish_run, "close_pr") as close_pr,
            mock.patch.object(publish_run, "set_status") as set_status,
        ):
            code = publish_run.record_failure(
                core,
                "o/core",
                9,
                "verify failed",
                target_api=target,
                target_repo="o/target",
                head="a" * 40,
                pr={"number": 7},
                branch="harness/issue-9-123",
            )

        self.assertEqual(code, 1)
        progress.assert_not_called()
        close_pr.assert_not_called()
        set_status.assert_not_called()
        core.add_labels.assert_not_called()
        core.remove_label.assert_not_called()
        core.comment.assert_not_called()

    def test_dispatch_failed_transition_does_not_overwrite_give_up(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = make_issue(9, [GIVE_UP_LABEL])

        with mock.patch.object(dispatch, "upsert_progress") as progress:
            dispatch.fail_issue(api, "o/r", 9, "boom")

        api.remove_label.assert_not_called()
        api.add_labels.assert_not_called()
        api.comment.assert_not_called()
        progress.assert_not_called()

    def test_transient_failure_stays_failed_and_does_not_create_give_up(self) -> None:
        core = mock.Mock()
        core.get_issue.return_value = {"number": 9, "labels": []}
        core.get_variable.return_value = "0"

        with (
            mock.patch.object(publish_run, "upsert_progress"),
            mock.patch.object(publish_run, "increment_failure", return_value=1),
        ):
            code = publish_run.record_failure(core, "o/core", 9, "network timeout")

        self.assertEqual(code, 1)
        core.add_labels.assert_any_call("o/core", 9, ["harness:failed"])
        self.assertNotIn(
            mock.call.add_labels("o/core", 9, [GIVE_UP_LABEL]),
            core.add_labels.call_args_list,
        )


class ResumePublishTerminalTest(unittest.TestCase):
    def _api(self, live_issues: list[dict]) -> mock.Mock:
        api = mock.Mock()
        api.list_issues.return_value = [make_issue(9, ["harness:publish"])]
        api.get_issue.side_effect = lambda repo, number: live_issues.pop(0)
        api.list_pulls.return_value = [
            {
                "number": 7,
                "head": {"ref": "harness/issue-9-777"},
                "base": {"ref": "main"},
                "created_at": "2026-12-13T10:00:00Z",
            }
        ]
        api.issue_comments.return_value = []
        api.default_branch.return_value = "main"
        return api

    def test_give_up_with_publish_request_never_resumes(self) -> None:
        api = self._api(
            [make_issue(9, ["harness:publish", GIVE_UP_LABEL])]
        )

        with (
            mock.patch.object(
                dispatch, "load_target", return_value={"repo": "o/target", "branch": "main"}
            ),
            mock.patch.object(dispatch, "upsert_progress"),
        ):
            resumed = dispatch.resume_publish(api, "o/core", "o/work")

        self.assertEqual(resumed, 0)
        api.dispatch_workflow.assert_not_called()
        api.remove_label.assert_any_call("o/core", 9, "harness:publish")

    def test_give_up_appearing_during_resume_blocks_final_dispatch(self) -> None:
        api = self._api(
            [
                make_issue(9, ["harness:publish"]),
                make_issue(9, ["harness:publish", GIVE_UP_LABEL]),
            ]
        )

        with (
            mock.patch.object(
                dispatch, "load_target", return_value={"repo": "o/target", "branch": "main"}
            ),
            mock.patch.object(dispatch, "upsert_progress"),
        ):
            resumed = dispatch.resume_publish(api, "o/core", "o/work")

        self.assertEqual(resumed, 0)
        api.dispatch_workflow.assert_not_called()

    def test_live_read_error_fails_closed(self) -> None:
        api = mock.Mock()
        api.list_issues.return_value = [make_issue(9, ["harness:publish"])]
        api.get_issue.side_effect = HarnessError("network down")

        with mock.patch.object(dispatch, "upsert_progress"):
            resumed = dispatch.resume_publish(api, "o/core", "o/work")

        self.assertEqual(resumed, 0)
        api.dispatch_workflow.assert_not_called()

    def test_give_up_after_resume_dispatch_skips_progress(self) -> None:
        api = self._api(
            [
                make_issue(9, ["harness:publish", "target:sandbox"]),
                make_issue(9, ["harness:publish", "target:sandbox"]),
                make_issue(9, ["harness:publish", "target:sandbox", GIVE_UP_LABEL]),
            ]
        )

        with (
            mock.patch.object(
                dispatch, "load_target", return_value={"repo": "o/target", "branch": "main"}
            ),
            mock.patch.object(dispatch, "upsert_progress") as progress,
        ):
            resumed = dispatch.resume_publish(api, "o/core", "o/work")

        # Dispatch уже состоялся (publish его увидит и остановится сам),
        # но progress/comment поверх terminal не записываем.
        self.assertEqual(resumed, 1)
        api.dispatch_workflow.assert_called_once()
        progress.assert_not_called()
        api.comment.assert_not_called()
        api.remove_label.assert_any_call("o/core", 9, "harness:publish")



class DispatchGiveUpRaceTest(unittest.TestCase):
    def _api(self, issue: dict) -> mock.Mock:
        api = mock.Mock()
        variables: dict[tuple[str, str], str] = {}

        def get_variable(repo: str, name: str) -> str | None:
            if name == "HARNESS_PAUSED":
                return "false"
            if name == dispatch.COMMENT_WATERMARK_VAR:
                return "1000"
            return variables.get((repo, name))

        api.get_variable.side_effect = get_variable
        api.set_variable.side_effect = lambda repo, name, value: variables.__setitem__(
            (repo, name), value
        )
        api.repo_issue_comments.return_value = []
        api.issue_comments.return_value = []
        api.get_issue.return_value = issue
        api.list_issues.side_effect = lambda repo, labels=None, **kwargs: (
            [issue] if labels == "harness:task" else []
        )
        api.default_branch.return_value = "main"
        api.branch_sha.return_value = "a" * 40
        return api

    def _run_dispatch(self, api: mock.Mock) -> int:
        code, _progress = self._run_dispatch_with_progress(api)
        return code

    def _run_dispatch_with_progress(
        self, api: mock.Mock
    ) -> tuple[int, mock.Mock]:
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True),
            mock.patch.object(dispatch, "GitHub", return_value=api),
            mock.patch.object(
                dispatch,
                "load_target",
                return_value={"repo": "o/harness-sandbox", "branch": "main"},
            ),
            mock.patch.object(dispatch, "upsert_progress") as progress,
            mock.patch.object(dispatch, "upsert_state", return_value="created"),
        ):
            code = dispatch.main()
        return code, progress

    def test_give_up_after_lease_releases_slot_before_active(self) -> None:
        issue = make_issue(9, ["harness:task", "target:sandbox"])
        api = self._api(issue)
        api.get_issue.side_effect = [
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", GIVE_UP_LABEL, "target:sandbox"]),
        ]
        lease = SlotLease("dispatch:test", 9, "2026-12-13T10:00:00+00:00", 5400)

        with (
            mock.patch.object(dispatch, "acquire_slot_lease", return_value=lease) as acquire,
            mock.patch.object(dispatch, "lease_is_owned", return_value=True),
            mock.patch.object(dispatch, "release_slot_lease") as release,
        ):
            code = self._run_dispatch(api)

        self.assertEqual(code, 0)
        acquire.assert_called_once()
        release.assert_called_once()
        self.assertNotIn(
            mock.call("o/r", 9, ["harness:active"]),
            api.add_labels.call_args_list,
        )
        api.dispatch_workflow.assert_not_called()

    def test_give_up_after_active_rolls_back_before_workflow(self) -> None:
        issue = make_issue(9, ["harness:task", "target:sandbox"])
        api = self._api(issue)
        api.get_issue.side_effect = [
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", GIVE_UP_LABEL, "target:sandbox"]),
        ]
        lease = SlotLease("dispatch:test", 9, "2026-12-13T10:00:00+00:00", 5400)

        with (
            mock.patch.object(dispatch, "acquire_slot_lease", return_value=lease),
            mock.patch.object(dispatch, "lease_is_owned", return_value=True),
            mock.patch.object(dispatch, "release_slot_lease"),
        ):
            code = self._run_dispatch(api)

        self.assertEqual(code, 0)
        self.assertIn(
            mock.call("o/r", 9, ["harness:active"]),
            api.add_labels.call_args_list,
        )
        api.remove_label.assert_any_call("o/r", 9, "harness:active")
        api.dispatch_workflow.assert_not_called()

    def test_give_up_after_state_update_rolls_back_before_workflow(self) -> None:
        issue = make_issue(9, ["harness:task", "target:sandbox"])
        api = self._api(issue)
        api.get_issue.side_effect = [
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", GIVE_UP_LABEL, "target:sandbox"]),
        ]
        lease = SlotLease("dispatch:test", 9, "2026-12-13T10:00:00+00:00", 5400)

        with (
            mock.patch.object(dispatch, "acquire_slot_lease", return_value=lease),
            mock.patch.object(dispatch, "lease_is_owned", return_value=True),
            mock.patch.object(dispatch, "release_slot_lease"),
        ):
            code = self._run_dispatch(api)

        self.assertEqual(code, 0)
        api.remove_label.assert_any_call("o/r", 9, "harness:active")
        api.dispatch_workflow.assert_not_called()

    def test_live_read_failure_before_workflow_is_fail_closed_not_give_up(self) -> None:
        """failed live-read перед workflow: без лейбла done=give-up запрещён.

        Issue должна вернуться в очередь (harness:task восстановлен), а не
        потеряться после снятия task при постановке active.
        """
        issue = make_issue(9, ["harness:task", "target:sandbox"])
        api = self._api(issue)
        api.get_issue.side_effect = [
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", "target:sandbox"]),
            HarnessError("network down"),
        ]
        lease = SlotLease("dispatch:test", 9, "2026-12-13T10:00:00+00:00", 5400)

        with (
            mock.patch.object(dispatch, "acquire_slot_lease", return_value=lease),
            mock.patch.object(dispatch, "lease_is_owned", return_value=True),
            mock.patch.object(dispatch, "release_slot_lease") as release,
        ):
            code, progress = self._run_dispatch_with_progress(api)

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        api.remove_label.assert_any_call("o/r", 9, "harness:active")
        api.add_labels.assert_any_call("o/r", 9, ["harness:task"])
        release.assert_called_once()
        done_states = [
            call.kwargs["done"].get("state")
            for call in progress.call_args_list
            if isinstance(call.kwargs.get("done"), dict)
        ]
        self.assertNotIn("give-up", done_states)

    def test_live_read_failure_after_active_restores_queue_without_give_up(self) -> None:
        issue = make_issue(9, ["harness:task", "target:sandbox"])
        api = self._api(issue)
        api.get_issue.side_effect = [
            make_issue(9, ["harness:task", "target:sandbox"]),
            make_issue(9, ["harness:task", "target:sandbox"]),
            HarnessError("network down"),
        ]
        lease = SlotLease("dispatch:test", 9, "2026-12-13T10:00:00+00:00", 5400)

        with (
            mock.patch.object(dispatch, "acquire_slot_lease", return_value=lease),
            mock.patch.object(dispatch, "lease_is_owned", return_value=True),
            mock.patch.object(dispatch, "release_slot_lease") as release,
        ):
            code, progress = self._run_dispatch_with_progress(api)

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        api.add_labels.assert_any_call("o/r", 9, ["harness:task"])
        release.assert_called_once()
        done_states = [
            call.kwargs["done"].get("state")
            for call in progress.call_args_list
            if isinstance(call.kwargs.get("done"), dict)
        ]
        self.assertNotIn("give-up", done_states)


class PublishTerminalGuardTest(unittest.TestCase):
    ENV = {
        "ISSUE_REPO": "o/core",
        "TARGET_REPO": "o/target",
        "TARGET_TOKEN": "target-token",
        "CORE_TOKEN": "core-token",
    }

    def _args(self) -> SimpleNamespace:
        return SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=9, run_id="123"
        )

    def _issue(self, labels: list[str]) -> dict:
        return {
            "number": 9,
            "title": "[sandbox] test",
            "body": "",
            "labels": [{"name": label} for label in labels],
        }

    def test_publish_stops_before_artifact_and_verify_when_give_up_exists(self) -> None:
        core = mock.Mock()
        core.get_issue.return_value = self._issue([GIVE_UP_LABEL])
        target = mock.Mock()

        with (
            mock.patch.dict(os.environ, self.ENV, clear=True),
            mock.patch.object(publish_run, "GitHub", side_effect=[core, target]),
            mock.patch.object(
                publish_run,
                "load_target",
                return_value={"repo": "o/target", "branch": "main"},
            ),
            mock.patch.object(publish_run, "load_meta") as load_meta,
            mock.patch.object(publish_run, "verify_in_copy") as verify,
            mock.patch.object(publish_run, "merge_pr") as merge,
            mock.patch.object(publish_run, "record_failure") as failure,
        ):
            code = publish_run.publish(self._args())

        self.assertEqual(code, 0)
        load_meta.assert_not_called()
        verify.assert_not_called()
        merge.assert_not_called()
        failure.assert_not_called()

    def test_publish_rechecks_give_up_before_verify(self) -> None:
        core = mock.Mock()
        core.get_issue.side_effect = [
            self._issue(["harness:active"]),
            self._issue(["harness:active", GIVE_UP_LABEL]),
        ]
        core.issue_comments.return_value = []
        target = mock.Mock()

        with (
            mock.patch.dict(os.environ, self.ENV, clear=True),
            mock.patch.object(publish_run, "GitHub", side_effect=[core, target]),
            mock.patch.object(
                publish_run,
                "load_target",
                return_value={"repo": "o/target", "branch": "main"},
            ),
            mock.patch.object(
                publish_run,
                "load_meta",
                return_value={"base_sha": "a" * 40, "route": "test", "status": "success"},
            ),
            mock.patch.object(publish_run, "validate_meta"),
            mock.patch.object(publish_run, "load_patch", return_value=Path("patch.diff")),
            mock.patch.object(publish_run, "clone_target"),
            mock.patch.object(publish_run, "apply_patch"),
            mock.patch.object(publish_run, "take_state", return_value=None),
            mock.patch.object(publish_run, "upsert_progress"),
            mock.patch.object(publish_run, "verify_in_copy") as verify,
            mock.patch.object(publish_run, "merge_pr") as merge,
            mock.patch.object(publish_run, "record_failure") as failure,
        ):
            code = publish_run.publish(self._args())

        self.assertEqual(code, 0)
        verify.assert_not_called()
        merge.assert_not_called()
        failure.assert_not_called()

    def test_publish_rechecks_give_up_immediately_before_merge(self) -> None:
        core = mock.Mock()
        core.issue_comments.return_value = []
        core.get_variable.return_value = ""
        terminal = {"give_up": False}

        def get_issue(repo: str, number: int) -> dict:
            labels = [GIVE_UP_LABEL] if terminal["give_up"] else ["harness:active"]
            return {
                "number": number,
                "title": "[sandbox] test",
                "body": "",
                "labels": [{"name": label} for label in labels],
            }

        core.get_issue.side_effect = get_issue
        target = mock.Mock()
        pr = {"number": 7, "html_url": "https://example.invalid/pr/7"}
        head = "b" * 40

        def checks_ready(*args: object, **kwargs: object) -> tuple[bool, str]:
            terminal["give_up"] = True
            return True, "ok"

        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, self.ENV, clear=True))
            stack.enter_context(
                mock.patch.object(publish_run, "GitHub", side_effect=[core, target])
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_target",
                    return_value={"repo": "o/target", "branch": "main"},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_meta",
                    return_value={
                        "base_sha": "a" * 40,
                        "route": "test",
                        "status": "success",
                    },
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "validate_meta"))
            stack.enter_context(
                mock.patch.object(publish_run, "load_patch", return_value=Path(__file__))
            )
            stack.enter_context(mock.patch.object(publish_run, "clone_target"))
            stack.enter_context(mock.patch.object(publish_run, "apply_patch"))
            stack.enter_context(
                mock.patch.object(publish_run, "take_state", return_value=None)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "has_staged_changes", return_value=True)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "guard_check",
                    return_value={
                        "ok": True,
                        "violations": [],
                        "requires_approval": False,
                        "approval_paths": [],
                        "files": [],
                    },
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "verify_in_copy",
                    return_value={"ok": True, "checks": []},
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "commit_all"))
            stack.enter_context(
                mock.patch.object(publish_run, "head_sha", return_value=head)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "find_open_pr", return_value=None)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "push_branch", return_value=head)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "create_pr", return_value=pr)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "pr_body", return_value="body")
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "ensure_base_updated",
                    return_value=(head, pr),
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "set_status"))
            stack.enter_context(
                mock.patch.object(publish_run, "pr_changed_files", return_value=[])
            )
            stack.enter_context(mock.patch.object(publish_run, "upsert_progress"))
            stack.enter_context(
                mock.patch.object(
                    publish_run, "wait_for_checks", side_effect=checks_ready
                )
            )
            merge = stack.enter_context(mock.patch.object(publish_run, "merge_pr"))
            failure = stack.enter_context(
                mock.patch.object(publish_run, "record_failure")
            )
            code = publish_run.publish(self._args())

        self.assertEqual(code, 0)
        merge.assert_not_called()
        failure.assert_not_called()

    def test_publish_stops_before_status_when_give_up_during_commit(self) -> None:
        # Mid-run: оператор ставит give-up, пока publish коммитит/пушит.
        # PR мог успеть создаться, но success-статус и merge запрещены.
        core = mock.Mock()
        core.issue_comments.return_value = []
        core.get_variable.return_value = ""
        terminal = {"give_up": False}

        def get_issue(repo: str, number: int) -> dict:
            labels = [GIVE_UP_LABEL] if terminal["give_up"] else ["harness:active"]
            return {
                "number": number,
                "title": "[sandbox] test",
                "body": "",
                "labels": [{"name": label} for label in labels],
            }

        def commit_flips(*args: object, **kwargs: object) -> None:
            terminal["give_up"] = True

        core.get_issue.side_effect = get_issue
        target = mock.Mock()
        pr = {"number": 7, "html_url": "https://example.invalid/pr/7"}
        head = "b" * 40

        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, self.ENV, clear=True))
            stack.enter_context(
                mock.patch.object(publish_run, "GitHub", side_effect=[core, target])
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_target",
                    return_value={"repo": "o/target", "branch": "main"},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_meta",
                    return_value={
                        "base_sha": "a" * 40,
                        "route": "test",
                        "status": "success",
                    },
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "validate_meta"))
            stack.enter_context(
                mock.patch.object(publish_run, "load_patch", return_value=Path(__file__))
            )
            stack.enter_context(mock.patch.object(publish_run, "clone_target"))
            stack.enter_context(mock.patch.object(publish_run, "apply_patch"))
            stack.enter_context(
                mock.patch.object(publish_run, "take_state", return_value=None)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "has_staged_changes", return_value=True)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "guard_check",
                    return_value={
                        "ok": True,
                        "violations": [],
                        "requires_approval": False,
                        "approval_paths": [],
                        "files": [],
                    },
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "verify_in_copy",
                    return_value={"ok": True, "checks": []},
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "commit_all", side_effect=commit_flips)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "head_sha", return_value=head)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "find_open_pr", return_value=None)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "push_branch", return_value=head)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "create_pr", return_value=pr)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "pr_body", return_value="body")
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "ensure_base_updated",
                    return_value=(head, pr),
                )
            )
            set_status = stack.enter_context(mock.patch.object(publish_run, "set_status"))
            stack.enter_context(mock.patch.object(publish_run, "upsert_progress"))
            merge = stack.enter_context(mock.patch.object(publish_run, "merge_pr"))
            failure = stack.enter_context(
                mock.patch.object(publish_run, "record_failure")
            )
            code = publish_run.publish(self._args())

        self.assertEqual(code, 0)
        set_status.assert_not_called()
        merge.assert_not_called()
        failure.assert_not_called()



class NotifyTerminalGuardTest(unittest.TestCase):
    ARGS = [
        "--repo", "o/core",
        "--target", "sandbox",
        "--issue", "9",
        "--run-id", "123",
        "--work-repo", "o/work",
    ]

    def test_notify_does_not_dispatch_publish_for_give_up(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = {
            "number": 9,
            "labels": [{"name": GIVE_UP_LABEL}],
        }

        with (
            mock.patch.object(notify, "GitHub", return_value=api),
            mock.patch.object(notify, "upsert_progress") as progress,
        ):
            code = notify.main(self.ARGS)

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        progress.assert_not_called()

    def test_notify_rechecks_give_up_immediately_before_publish_dispatch(self) -> None:
        api = mock.Mock()
        api.get_issue.side_effect = [
            {"number": 9, "labels": []},
            {"number": 9, "labels": []},
            {"number": 9, "labels": [{"name": GIVE_UP_LABEL}]},
        ]

        with (
            mock.patch.object(notify, "GitHub", return_value=api),
            mock.patch.object(notify, "upsert_progress"),
        ):
            code = notify.main(self.ARGS)

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()

    def test_notify_live_read_error_fails_closed(self) -> None:
        api = mock.Mock()
        api.get_issue.side_effect = HarnessError("network down")

        with mock.patch.object(notify, "GitHub", return_value=api):
            code = notify.main(self.ARGS)

        self.assertEqual(code, 1)
        api.dispatch_workflow.assert_not_called()
        api.add_labels.assert_not_called()

    def test_notify_dispatch_failure_does_not_overwrite_give_up(self) -> None:
        api = mock.Mock()
        api.get_issue.side_effect = [
            {"number": 9, "labels": []},
            {"number": 9, "labels": []},
            {"number": 9, "labels": []},
            {"number": 9, "labels": [{"name": GIVE_UP_LABEL}]},
        ]
        api.dispatch_workflow.side_effect = HarnessError("boom")

        with (
            mock.patch.object(notify, "GitHub", return_value=api),
            mock.patch.object(notify, "upsert_progress"),
        ):
            code = notify.main(self.ARGS)

        self.assertEqual(code, 0)
        api.add_labels.assert_not_called()

    def test_notify_give_up_after_dispatch_skips_final_progress(self) -> None:
        api = mock.Mock()
        api.get_issue.side_effect = [
            {"number": 9, "labels": []},
            {"number": 9, "labels": []},
            {"number": 9, "labels": []},
            {"number": 9, "labels": [{"name": GIVE_UP_LABEL}]},
        ]

        with (
            mock.patch.object(notify, "GitHub", return_value=api),
            mock.patch.object(notify, "upsert_progress") as progress,
        ):
            code = notify.main(self.ARGS)

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_called_once()
        # Только pre-dispatch progress; финальный поверх terminal — нет.
        self.assertEqual(progress.call_count, 1)



class GiveUpBootstrapTest(unittest.TestCase):
    def test_give_up_label_is_bootstrapped(self) -> None:
        # Терминальный лейбл создаётся bootstrap'ом наравне с queue-лейблами,
        # иначе give-up не найти на чистом репозитории.
        self.assertIn(GIVE_UP_LABEL, bootstrap_labels.LABELS)
        self.assertTrue(bootstrap_labels.LABELS[GIVE_UP_LABEL].strip())


class OperatorGiveUpCommandTest(unittest.TestCase):
    """`/harness give-up <причина>` — операторный trigger терминальной остановки."""

    def _comment(
        self,
        body: str,
        *,
        association: str = "OWNER",
        login: str = "alice",
        user_type: str = "User",
    ) -> dict:
        return {
            "body": body,
            "author_association": association,
            "user": {"login": login, "type": user_type},
        }

    def _event(self, body: str, **kwargs: object) -> dict:
        return {
            "issue": {"number": 9},
            "comment": self._comment(body, **kwargs),  # type: ignore[arg-type]
        }

    def test_trusted_give_up_parses_reason_preserving_case(self) -> None:
        comment = self._comment(
            "/harness give-up Нужен OAuth-доступ\nподробности второй строкой"
        )
        self.assertEqual(dispatch.command_from_comment(comment), GIVE_UP_LABEL)
        self.assertEqual(
            dispatch.give_up_reason_from_comment(comment),
            "Нужен OAuth-доступ\nподробности второй строкой",
        )
        self.assertEqual(
            dispatch.COMMENT_COMMANDS["/harness give-up"], GIVE_UP_LABEL
        )

    def test_untrusted_bot_and_lookalike_give_up_rejected(self) -> None:
        for comment in (
            self._comment("/harness give-up причина", association="NONE"),
            self._comment("/harness give-up причина", user_type="Bot"),
            self._comment("/harness give-up причина", login="some-bot[bot]"),
            self._comment(
                "/harness give-up причина",
                login="free-autonomy-harness-bot[bot]",
            ),
            self._comment("/harness give-upxyz причина"),
        ):
            with self.subTest(comment=comment):
                self.assertIsNone(dispatch.command_from_comment(comment))
                self.assertEqual(dispatch.give_up_reason_from_comment(comment), "")

    def test_empty_reason_refused_without_any_mutation(self) -> None:
        for body in ("/harness give-up", "/harness give-up   ", "/harness give-up\n  "):
            api = mock.Mock()
            api.get_issue.return_value = make_issue(
                9, ["harness:active", "harness:task"]
            )
            with mock.patch.object(dispatch, "upsert_progress") as progress:
                self.assertTrue(
                    dispatch.apply_comment_command(api, "o/r", self._event(body))
                )
            api.add_labels.assert_not_called()
            api.remove_label.assert_not_called()
            api.comment.assert_not_called()
            progress.assert_not_called()

    def test_trusted_give_up_during_active_delegates_to_transaction(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = make_issue(
            9,
            [
                "harness:active",
                "harness:task",
                "harness:failed",
                "harness:publish",
                "harness:blocked",
            ],
        )
        with mock.patch.object(
            publish_run, "give_up_issue", return_value=0
        ) as give_up:
            self.assertTrue(
                dispatch.apply_comment_command(
                    api, "o/r", self._event("/harness give-up внешний сервис недоступен")
                )
            )
        give_up.assert_called_once_with(api, "o/r", 9, "внешний сервис недоступен")
        api.add_labels.assert_not_called()

    def test_trusted_give_up_during_active_full_cleanup(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = make_issue(
            9,
            [
                "harness:active",
                "harness:task",
                "harness:continue",
                "harness:failed",
                "harness:publish",
                "harness:blocked",
                "target:sandbox",
            ],
        )
        with (
            mock.patch.object(
                publish_run, "upsert_progress", return_value=True
            ) as progress,
            mock.patch.object(publish_run, "release_slot_lease") as release,
        ):
            self.assertTrue(
                dispatch.apply_comment_command(
                    api, "o/r", self._event("/harness give-up нужна ручная проверка")
                )
            )

        api.add_labels.assert_called_once_with("o/r", 9, [GIVE_UP_LABEL])
        removed = {call.args[2] for call in api.remove_label.call_args_list}
        self.assertTrue(
            {
                "harness:active",
                "harness:task",
                "harness:continue",
                "harness:failed",
                "harness:publish",
                "harness:blocked",
            }.issubset(removed)
        )
        self.assertIn("нужна ручная проверка", api.comment.call_args.args[2])
        self.assertEqual(progress.call_args.kwargs["done"]["state"], "give-up")
        release.assert_called_once_with(api, "o/r", 9)

    def test_rescue_scanned_give_up_applies_and_empty_reason_refused(self) -> None:
        def scanned(body: str) -> dict:
            return {
                "id": 5,
                "body": body,
                "author_association": "OWNER",
                "user": {"login": "alice", "type": "User"},
                "issue_url": "https://api.github.com/repos/o/r/issues/9",
            }

        api = mock.Mock()
        api.get_issue.return_value = make_issue(9, ["harness:active"])
        with mock.patch.object(
            publish_run, "give_up_issue", return_value=0
        ) as give_up:
            self.assertTrue(dispatch.apply_scanned_comment(api, "o/r", scanned("/harness give-up причина оператора")))
        give_up.assert_called_once_with(api, "o/r", 9, "причина оператора")

        api_empty = mock.Mock()
        api_empty.get_issue.return_value = make_issue(9, ["harness:active"])
        with mock.patch.object(publish_run, "give_up_issue") as give_up_empty:
            self.assertTrue(
                dispatch.apply_scanned_comment(api_empty, "o/r", scanned("/harness give-up"))
            )
        give_up_empty.assert_not_called()
        api_empty.add_labels.assert_not_called()

    def test_give_up_command_on_terminal_issue_is_noop(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = make_issue(9, [GIVE_UP_LABEL])
        with (
            mock.patch.object(publish_run, "give_up_issue") as give_up,
            mock.patch.object(dispatch, "upsert_progress"),
        ):
            self.assertTrue(
                dispatch.apply_comment_command(
                    api, "o/r", self._event("/harness give-up повторная причина")
                )
            )
        give_up.assert_not_called()
        api.add_labels.assert_not_called()

    def test_acknowledge_manual_retry_live_give_up_blocks(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = make_issue(9, [GIVE_UP_LABEL])
        with mock.patch.object(dispatch, "upsert_progress") as progress:
            result = dispatch.acknowledge_manual_retry(
                api, "o/r", 9, ["harness:task", "harness:failed"]
            )
        self.assertIn(GIVE_UP_LABEL, result)
        api.remove_label.assert_not_called()
        api.add_labels.assert_not_called()
        progress.assert_not_called()


class PublishWriterTerminalGuardTest(unittest.TestCase):
    """Каждый publish-писатель обязан останавливаться на live give-up."""

    def _core(self, labels: list[str]) -> mock.Mock:
        core = mock.Mock()
        core.get_issue.return_value = {"number": 9, "labels": [{"name": n} for n in labels]}
        return core

    def test_dispatch_next_iteration_skips_give_up_and_unknown(self) -> None:
        core = self._core([GIVE_UP_LABEL])
        with mock.patch.object(publish_run, "upsert_progress") as progress:
            publish_run.dispatch_next_iteration(core, "o/core", 9, 2)
        core.dispatch_workflow.assert_not_called()
        progress.assert_not_called()

        core_unknown = mock.Mock()
        core_unknown.get_issue.side_effect = HarnessError("network down")
        with mock.patch.object(publish_run, "upsert_progress") as progress_unknown:
            publish_run.dispatch_next_iteration(core_unknown, "o/core", 9, 2)
        core_unknown.dispatch_workflow.assert_not_called()
        progress_unknown.assert_not_called()

    def test_transition_to_continue_skips_give_up(self) -> None:
        core = self._core([GIVE_UP_LABEL])
        self.assertFalse(publish_run.transition_to_continue(core, "o/core", 9))
        core.add_labels.assert_not_called()
        core.remove_label.assert_not_called()

    def test_post_state_and_dry_run_labels_skip_give_up(self) -> None:
        core = self._core([GIVE_UP_LABEL])
        core.issue_comments.return_value = []
        publish_run.post_state(core, "o/core", 9, {"finished": False}, 1)
        core.comment.assert_not_called()
        core.update_comment.assert_not_called()

        core_dry = self._core([GIVE_UP_LABEL])
        publish_run.apply_dry_run_labels(core_dry, "o/core", 9)
        core_dry.add_labels.assert_not_called()
        core_dry.remove_label.assert_not_called()

    def test_record_success_second_check_blocks_done_and_close(self) -> None:
        core = mock.Mock()
        core.get_issue.side_effect = [
            {"number": 9, "labels": []},
            {"number": 9, "labels": [{"name": GIVE_UP_LABEL}]},
        ]
        core.issue_comments.return_value = []
        with mock.patch.object(publish_run, "upsert_progress"):
            publish_run.record_success(
                core,
                "o/core",
                9,
                pr={"number": 5, "html_url": "https://example.invalid/pr/5"},
                route="test",
                files=[],
                verify_report={"checks": []},
                external_enabled=False,
            )
        core.add_labels.assert_not_called()
        core.close_issue.assert_not_called()

    def test_record_needs_labels_and_approval_skip_give_up(self) -> None:
        core = self._core([GIVE_UP_LABEL])
        with mock.patch.object(publish_run, "upsert_progress") as progress:
            code = publish_run.record_needs_labels(
                core, "o/core", 9, "guard", needed=["allow-deps"], run_id="1", run_url=None
            )
        self.assertEqual(code, 0)
        progress.assert_not_called()
        core.add_labels.assert_not_called()

        core_approval = self._core([GIVE_UP_LABEL])
        with mock.patch.object(publish_run, "upsert_progress") as progress_approval:
            publish_run.record_approval(
                core_approval,
                "o/core",
                9,
                pr={"number": 5, "html_url": "https://example.invalid/pr/5"},
                approval_paths=["publish/run.py"],
                run_url=None,
            )
        progress_approval.assert_not_called()
        core_approval.add_labels.assert_not_called()



if __name__ == "__main__":
    unittest.main()
