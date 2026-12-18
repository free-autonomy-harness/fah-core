"""Дополнительные фиксы dispatch по глубокому ревью (ветка dispatch-extra).

Каждый класс привязан к пункту ревью: коллизия alias, ложные create_repo,
stale-снимок очереди после watchdog, promote саб-ишью, пустые choices triage,
резерв дневного капа, окно после active, подтверждение репо, repo/branch при
файловом манифесте, порядок линковки родителя, регистрация target, rescue
watermark, порядок лейблов команды, CONTRIBUTOR-переключатель и мелочи.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import common, dispatch  # noqa: E402
from scripts.common import (  # noqa: E402
    PROGRESS_MARKER,
    CommentPage,
    GitHubError,
    HarnessError,
)

BOT = "free-autonomy-harness-bot[bot]"


def make_issue(
    number: int,
    labels: list[str],
    *,
    title: str | None = None,
    body: str = "",
    association: str = "OWNER",
) -> dict:
    return {
        "number": number,
        "title": title if title is not None else f"[sandbox] задача {number}",
        "body": body,
        "created_at": f"2026-12-{number:02d}T09:00:00Z",
        "updated_at": "2026-12-09T09:00:00Z",
        "author_association": association,
        "user": {"login": "alice"},
        "labels": [{"name": name} for name in labels],
        "state": "open",
    }


def marked(marker: str, payload: dict) -> str:
    return f"text\n\n{marker}\n```json\n{json.dumps(payload)}\n```\n"


def progress_comment(payload: dict, *, bot: str = BOT) -> dict:
    return {
        "id": 1,
        "user": {"login": bot},
        "body": marked(PROGRESS_MARKER, payload),
    }


def run_main(
    api: mock.Mock,
    issues_by_label: dict[str, list[dict]] | None = None,
    *,
    env: dict[str, str] | None = None,
    comments: dict[int, list[dict]] | None = None,
    manifest: dict | None = None,
    list_issues_fn=None,
) -> tuple[int, mock.Mock, mock.Mock]:
    """dispatch.main() на mock-API; возвращает (code, upsert_progress, upsert_state)."""
    issues_by_label = issues_by_label or {}
    comments = comments or {}

    def list_issues(repo, labels=None, state="open", **kwargs):
        items = list(issues_by_label.get(labels, []))
        wanted = {"open": {"open"}, "closed": {"closed"}, "all": {"open", "closed"}}.get(
            state, {"open"}
        )
        return [item for item in items if item.get("state", "open") in wanted]

    api.list_issues.side_effect = list_issues_fn or list_issues
    variables: dict[tuple[str, str], str] = {}

    def get_variable(repo: str, name: str) -> str | None:
        if (repo, name) in variables:
            return variables[(repo, name)]
        return "false" if name == "HARNESS_PAUSED" else None

    def set_variable(repo: str, name: str, value: str) -> None:
        variables[(repo, name)] = value

    api.get_variable.side_effect = get_variable
    api.set_variable.side_effect = set_variable
    api.variable_store = variables
    if api.get_issue.side_effect is None and isinstance(api.get_issue.return_value, mock.Mock):
        # #298: live-read лейблов перед мутациями. Обычный issue, если тест не
        # задал свой ответ; тесты гонок переопределяют get_issue явно.
        api.get_issue.side_effect = lambda repo, number: make_issue(
            number, ["harness:task"]
        )
    api.issue_comments.side_effect = lambda repo, number: list(comments.get(number, []))
    api.default_branch.return_value = "main"
    api.branch_sha.return_value = "a" * 40
    api.get_repo.return_value = {"default_branch": "main"}

    env_all = {"GITHUB_REPOSITORY": "o/r"}
    env_all.update(env or {})
    with ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ, env_all, clear=True))
        stack.enter_context(mock.patch.object(dispatch, "GitHub", return_value=api))
        stack.enter_context(
            mock.patch.object(
                dispatch,
                "load_target",
                return_value=manifest or {"repo": "o/harness-sandbox", "branch": "main"},
            )
        )
        progress = stack.enter_context(mock.patch.object(dispatch, "upsert_progress"))
        state = stack.enter_context(mock.patch.object(dispatch, "upsert_state", return_value="created"))
        code = dispatch.main()
    return code, progress, state


class CreateRepoAliasCollisionTest(unittest.TestCase):
    """(1) alias занят target'ом/репо → clarify с другим именем, без dispatch."""

    def setUp(self) -> None:
        self.api = mock.MagicMock()
        self.api.list_issues.return_value = []
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "5",
        }.get(name)
        self.decision = {
            "action": "create_repo",
            "target": "",
            "repo_name": "sandbox",
            "labels": [],
        }

    def _create(self):
        return dispatch._triage_create_repo(
            self.api, "o/core", 7, self.decision, "LLM", issue_body="template: vite"
        )

    def test_existing_manifest_alias_clarifies_before_gates(self) -> None:
        result = self._create()
        self.assertIsNone(result)
        self.api.dispatch_workflow.assert_not_called()
        body = self.api.comment.call_args[0][2]
        self.assertIn("уже занято", body)
        self.assertIn("другое имя", body)
        # Гейт template/cap не дошли: repo-new не запускался.
        self.api.set_variable.assert_not_called()

    def test_existing_bridge_alias_clarifies(self) -> None:
        self.decision["repo_name"] = "notes"
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "5",
            "HARNESS_TARGET_NOTES": json.dumps({"repo": "o/other-notes"}),
        }.get(name)
        result = self._create()
        self.assertIsNone(result)
        self.api.dispatch_workflow.assert_not_called()
        self.assertIn("уже занято", self.api.comment.call_args[0][2])

    def test_same_alias_same_repo_is_not_collision(self) -> None:
        # Повторный triage того же issue: alias указывает на этот же репо.
        self.decision["repo_name"] = "notes"
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "5",
            "HARNESS_TARGET_NOTES": json.dumps({"repo": "o/notes"}),
        }.get(name)
        self.api.list_pulls.return_value = []
        self.api.branch_sha.side_effect = GitHubError(404, "Not Found", "u")
        result = self._create()
        self.assertEqual(result, "notes")

    def test_target_register_workflow_refuses_existing_manifest(self) -> None:
        text = (ROOT / ".github" / "workflows" / "target-register.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn('if [ -f "targets/$ALIAS.yml" ]', text)
        self.assertIn("не перезаписываю", text)


class WatchdogQueueRecheckTest(unittest.TestCase):
    """(3) после watchdog снимок очереди перечитывается перед dispatch."""

    def test_watchdog_reset_issue_is_not_redispatched(self) -> None:
        stale = (datetime.now(timezone.utc) - timedelta(minutes=9999)).isoformat(
            timespec="seconds"
        )
        comments = {
            1: [
                {
                    "id": 1,
                    "user": {"login": BOT},
                    "body": marked(PROGRESS_MARKER, {"run_started_at": stale}),
                }
            ]
        }
        api = mock.Mock()
        api.get_variable.side_effect = lambda repo, name: (
            "false" if name == "HARNESS_PAUSED" else None
        )
        active = [make_issue(1, ["harness:active", "harness:task"])]
        # Снимок очереди прочитан ДО watchdog: #1 всё ещё выглядит queued.
        tasks = [make_issue(1, ["harness:active", "harness:task"]), make_issue(2, ["harness:task"])]

        def list_issues(repo, labels=None, state="open", **kwargs):
            if labels == "harness:active":
                return active if not api.active_freed else []
            if labels == "harness:task":
                return tasks
            return []

        api.active_freed = False
        api.issue_comments.side_effect = lambda repo, number: comments.get(number, [])
        api.get_issue.side_effect = lambda repo, number: (
            {"number": 1, "labels": [{"name": "harness:failed"}]}
            if number == 1
            else make_issue(2, ["harness:task"])
        )

        original_watchdog = dispatch.watchdog

        def watchdog(api_, repo, actives):
            result = original_watchdog(api_, repo, actives)
            api.active_freed = True
            return result

        with mock.patch.object(dispatch, "watchdog", side_effect=watchdog):
            code, _, _ = run_main(api, comments=comments, list_issues_fn=list_issues)
        self.assertEqual(code, 0)
        dispatched = [call.args[3]["issue"] for call in api.dispatch_workflow.call_args_list]
        self.assertEqual(dispatched, [2])
        api.get_issue.assert_any_call("o/r", 1)


class AutocreatePendingCapTest(unittest.TestCase):
    """Резерв капа не блокирует собственную pending-попытку (ревью-блокер 1)."""

    def setUp(self) -> None:
        self.api = mock.MagicMock()
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "1",
        }.get(name)
        self.api.default_branch.return_value = "main"
        self.decision = {
            "action": "create_repo",
            "target": "",
            "repo_name": "notes",
            "labels": [],
        }
        self.env = mock.patch.dict(os.environ, {"HARNESS_MANAGE_REPO": "o/fah-manage-settings"})
        self.env.start()
        self.addCleanup(self.env.stop)
        # Резерв самого issue #7 виден в списке по метке (кап=1).
        reserved = {"number": 7, "created_at": "2020-01-01T00:00:00Z"}
        self.api.list_issues.side_effect = lambda repo, labels=None, **kw: (
            [reserved] if labels == dispatch.AUTO_CREATED_RESERVED_LABEL else []
        )

    def _marker(self, **extra) -> None:
        at = datetime.now(timezone.utc) - timedelta(minutes=10)
        self.api.issue_comments.return_value = [
            progress_comment(
                {
                    "repo_create": {
                        "state": "pending",
                        "repo": "o/notes",
                        "at": at.isoformat(timespec="seconds"),
                        "attempts": 1,
                        **extra,
                    }
                }
            )
        ]

    def _create(self):
        return dispatch._triage_create_repo(
            self.api, "o/core", 7, self.decision, "LLM", issue_body="template: vite"
        )

    def _comment_bodies(self) -> list[str]:
        return [call.args[2] for call in self.api.comment.call_args_list]

    def test_pending_with_existing_repo_is_confirmed_not_cap_blocked(self) -> None:
        self._marker(run_id=9)
        finished = (
            datetime.now(timezone.utc) - timedelta(minutes=10)
        ).isoformat(timespec="seconds")
        self.api.get_workflow_run.return_value = {
            "id": 9,
            "status": "completed",
            "conclusion": "success",
            "updated_at": finished,
        }
        # С #193 success подтверждается create/exists-артефактом нужного репо.
        self.api.find_artifact.return_value = {"id": 1}

        def download(repo, run_id, name, dest):
            Path(dest).mkdir(parents=True, exist_ok=True)
            (Path(dest) / "bootstrap-result.json").write_text(
                json.dumps({"repo": "o/notes", "repo_status": "created"}),
                encoding="utf-8",
            )

        self.api.download_artifact_named.side_effect = download
        self.api.get_repo.return_value = {"default_branch": "main"}
        self.api.get_issue.return_value = {
            "labels": [{"name": dispatch.AUTO_CREATED_RESERVED_LABEL}]
        }
        self.api.list_pulls.return_value = []
        self.api.branch_sha.side_effect = GitHubError(404, "Not Found", "u")

        result = self._create()

        self.assertEqual(result, "notes")
        self.assertFalse(any("кап" in body for body in self._comment_bodies()))
        self.api.remove_label.assert_any_call(
            "o/core", 7, dispatch.AUTO_CREATED_RESERVED_LABEL
        )

    def test_pending_without_repo_is_deferred_not_cap_blocked(self) -> None:
        self._marker(run_id=9)
        self.api.get_workflow_run.return_value = {
            "id": 9,
            "status": "in_progress",
            "run_started_at": dispatch.utcnow(),
        }
        self.api.get_repo.side_effect = GitHubError(404, "Not Found", "u")

        result = self._create()

        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.assertFalse(any("кап" in body for body in self._comment_bodies()))


def window_comment(comment_id: int, created: datetime, body: str) -> dict:
    return {
        "id": comment_id,
        "body": body,
        "created_at": created.isoformat(timespec="seconds"),
        "user": {"login": "alice", "type": "User"},
        "author_association": "OWNER",
        "issue_url": "https://api.github.com/repos/o/r/issues/5",
    }


class TruncatedBootstrapWindowTest(unittest.TestCase):
    """Усечённый bootstrap не опускает watermark ниже rescue-окна (блокер 2)."""

    def _comments(self) -> list[dict]:
        now = datetime.now(timezone.utc)
        return [
            window_comment(120, now - timedelta(minutes=2), "/harness retry"),
            window_comment(50, now - timedelta(days=30), "/harness publish"),
        ]

    def test_watermark_not_lowered_below_window(self) -> None:
        api = mock.MagicMock()
        api.get_variable.return_value = None
        page = CommentPage(self._comments())
        page.truncated = True
        page.oldest_id = 50
        api.repo_issue_comments.return_value = page
        with mock.patch.object(dispatch, "apply_scanned_comment") as apply:
            dispatch.rescue_comment_commands(api, "o/r")
        apply.assert_not_called()
        # Ниже самого старого комментария ВНУТРИ окна (120), а не oldest_id=50.
        api.set_variable.assert_called_once_with(
            "o/r", dispatch.COMMENT_WATERMARK_VAR, "119"
        )

    def test_next_run_does_not_replay_old_publish(self) -> None:
        api = mock.MagicMock()
        api.get_variable.return_value = "119"
        api.repo_issue_comments.return_value = CommentPage(self._comments())
        applied: list[int] = []

        def fake_apply(api_, repo, comment):
            applied.append(int(comment["id"]))
            return True

        with mock.patch.object(dispatch, "apply_scanned_comment", side_effect=fake_apply):
            dispatch.rescue_comment_commands(api, "o/r")
        # 30-дневный publish (id 50) не переигрывается.
        self.assertEqual(applied, [120])


class TargetAliasTakenFailClosedTest(unittest.TestCase):
    """Ошибка чтения variable не должна открывать путь к перезаписи target'а."""

    def test_variable_error_is_treated_as_taken(self) -> None:
        api = mock.MagicMock()
        api.get_variable.side_effect = GitHubError(500, "boom", "u")
        with mock.patch.object(dispatch, "known_targets", return_value=[]):
            self.assertTrue(
                dispatch.target_alias_taken(api, "o/core", "ghost", repo="o/ghost")
            )


class CallTriageModelChoicesTest(unittest.TestCase):
    """(5) пустые choices → HarnessError, а не IndexError."""

    def test_empty_choices_raise_harness_error(self) -> None:
        with mock.patch.object(dispatch, "_nim_post", return_value={"choices": []}):
            with self.assertRaises(HarnessError):
                dispatch.call_triage_model("Задача", model="m", api_key="k")

    def test_non_dict_choice_raises_harness_error(self) -> None:
        with mock.patch.object(dispatch, "_nim_post", return_value={"choices": ["oops"]}):
            with self.assertRaises(HarnessError):
                dispatch.call_triage_model("Задача", model="m", api_key="k")

    def test_non_dict_message_raises_harness_error(self) -> None:
        with mock.patch.object(
            dispatch, "_nim_post", return_value={"choices": [{"message": "oops"}]}
        ):
            with self.assertRaises(HarnessError):
                dispatch.call_triage_model("Задача", model="m", api_key="k")


class AutocreateReservationTest(unittest.TestCase):
    """(6) резерв дневного капа ставится ДО repo-new и снимается при сбое/успехе."""

    def setUp(self) -> None:
        self.api = mock.MagicMock()
        self.api.list_issues.return_value = []
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "5",
        }.get(name)
        self.api.default_branch.return_value = "main"
        self.api.get_repo.side_effect = GitHubError(404, "Not Found", "u")
        # #298: live re-check лейблов перед repo-new.
        self.api.get_issue.return_value = {
            "number": 7,
            "labels": [{"name": "harness:task"}],
        }
        self.decision = {
            "action": "create_repo",
            "target": "",
            "repo_name": "notes",
            "labels": [],
        }
        self.env = mock.patch.dict(os.environ, {"HARNESS_MANAGE_REPO": "o/fah-manage-settings"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def _create(self):
        return dispatch._triage_create_repo(
            self.api, "o/core", 7, self.decision, "LLM", issue_body="template: vite"
        )

    def test_reservation_happens_before_repo_new_dispatch(self) -> None:
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        names = [call[0] for call in self.api.mock_calls]
        reserve = next(
            i
            for i, call in enumerate(self.api.mock_calls)
            if call[0] == "add_labels"
            and dispatch.AUTO_CREATED_RESERVED_LABEL in call.args[2]
        )
        repo_new = next(
            i
            for i, call in enumerate(self.api.mock_calls)
            if call[0] == "dispatch_workflow" and call.args[1] == dispatch.REPO_NEW_WORKFLOW
        )
        self.assertLess(reserve, repo_new)
        self.assertTrue(names)

    def test_reservation_released_when_dispatch_fails(self) -> None:
        self.api.dispatch_workflow.side_effect = HarnessError("no permission")
        result = self._create()
        self.assertIsNone(result)
        self.api.remove_label.assert_any_call(
            "o/core", 7, dispatch.AUTO_CREATED_RESERVED_LABEL
        )

    def test_reservation_released_when_repo_confirmed(self) -> None:
        self.api.get_repo.side_effect = None
        self.api.get_repo.return_value = {"default_branch": "main"}
        self.api.get_issue.return_value = {
            "labels": [{"name": dispatch.AUTO_CREATED_RESERVED_LABEL}]
        }
        self.api.list_pulls.return_value = []
        self.api.branch_sha.side_effect = GitHubError(404, "Not Found", "u")
        result = self._create()
        self.assertEqual(result, "notes")
        self.api.remove_label.assert_any_call(
            "o/core", 7, dispatch.AUTO_CREATED_RESERVED_LABEL
        )


class AttachParentOrderTest(unittest.TestCase):
    """(10) родительские операции выполняются ДО маркера."""

    def test_marker_written_after_parent_operations(self) -> None:
        api = mock.MagicMock()
        api.list_sub_issues.return_value = []
        issue = {
            "number": 63,
            "title": "task",
            "body": "Сделать фичу",
            "id": 5063,
            "labels": [{"name": "harness:task"}],
        }
        with mock.patch.object(
            dispatch,
            "load_target",
            return_value={"repo": "o/fain", "branch": "main", "founding_issue": 25},
        ):
            dispatch.attach_to_project_parent(api, "o/core", issue, "fain")
        order = [
            call[0]
            for call in api.mock_calls
            if call[0] in {"add_sub_issue", "ensure_label", "add_labels", "update_issue"}
        ]
        self.assertEqual(order[-1], "update_issue")
        self.assertIn("add_labels", order)
        self.assertLess(order.index("add_labels"), order.index("update_issue"))


class RepoReadyAndBranchTest(unittest.TestCase):
    """(8)/(9) repo готов и ветка есть; поведение одинаково для bridge и file."""

    def _api(self) -> mock.Mock:
        api = mock.Mock()
        # #298: live-read лейблов в fail_issue/dispatch.
        api.get_issue.side_effect = lambda repo, number: make_issue(
            number, ["harness:task"]
        )
        return api

    def _run_file(self, api: mock.Mock):
        task = make_issue(5, ["harness:task", "target:sandbox"])
        return run_main(api, {"harness:task": [task]})

    def test_repo_missing_defers_with_progress_for_file_manifest(self) -> None:
        api = self._api()
        api.get_repo.side_effect = GitHubError(404, "Not Found", "u")
        code, progress, _ = self._run_file(api)
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        details = [
            call.kwargs["queued"]["detail"]
            for call in progress.call_args_list
            if "queued" in call.kwargs
        ]
        self.assertTrue(any("ещё не готов" in detail for detail in details), details)

    def test_missing_branch_fails_with_progress_for_file_manifest(self) -> None:
        api = self._api()
        api.get_repo.return_value = {"default_branch": "main"}
        api.branch_sha.side_effect = GitHubError(404, "Not Found", "u")
        code, _, _ = self._run_file(api)
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        # fail_issue: active/task/continue сняты, failed поставлен.
        removed = [call.args[2] for call in api.remove_label.call_args_list]
        self.assertIn("harness:task", removed)
        api.add_labels.assert_any_call("o/r", 5, ["harness:failed"])
        bodies = [call.args[2] for call in api.comment.call_args_list]
        self.assertTrue(any("не найдена" in body for body in bodies), bodies)

    def test_repo_missing_defers_with_progress_for_bridge_manifest(self) -> None:
        api = self._api()
        api.get_repo.side_effect = GitHubError(404, "Not Found", "u")
        task = make_issue(5, ["harness:task", "target:ghost"])
        code, progress, _ = run_main(api, {"harness:task": [task]})
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        details = [
            call.kwargs["queued"]["detail"]
            for call in progress.call_args_list
            if "queued" in call.kwargs
        ]
        self.assertTrue(any("ещё не готов" in detail for detail in details), details)


class ResumePublishBridgeTest(unittest.TestCase):
    """(15) resume_publish резолвит target через variable-мост."""

    def test_bridge_target_is_resumed(self) -> None:
        api = mock.MagicMock()
        manifest = {"alias": "notes", "repo": "o/harness-notes", "branch": "main"}
        api.get_variable.side_effect = lambda repo, name: (
            json.dumps(manifest) if name == "HARNESS_TARGET_NOTES" else None
        )
        api.list_issues.return_value = [
            make_issue(5, ["harness:publish", "target:notes"])
        ]
        api.list_pulls.return_value = [
            {"number": 12, "head": {"ref": "harness/issue-5-777"}, "created_at": "2026-12-01"}
        ]
        api.default_branch.return_value = "main"
        # #298: resume_publish перед мутациями перечитывает live-лейблы.
        api.get_issue.side_effect = lambda repo, number: make_issue(
            number, ["harness:publish", "target:notes"]
        )

        calls: list[str] = []

        def fake_load_target(alias, bridge=None):
            if bridge is None:
                raise HarnessError("file manifest not found")
            calls.append(bridge("HARNESS_TARGET_NOTES"))
            return json.loads(calls[-1])

        with mock.patch.object(dispatch, "load_target", side_effect=fake_load_target):
            resumed = dispatch.resume_publish(api, "o/core", "o/fah-work")
        self.assertEqual(resumed, 1)
        self.assertEqual(
            api.dispatch_workflow.call_args.args[3]["run_id"], "777"
        )
        self.assertEqual(api.dispatch_workflow.call_args.args[3]["target"], "notes")


class FindRepoNewRunArtifactTest(unittest.TestCase):
    """(15) поиск прогона — по времени marker'а, без присвоения по артефакту.

    С #193 артефакт в поиске не участвует: у running/cancelled/failed его
    может ещё или уже не быть, а завершённый чужой прогон не присваивается
    по одному времени. Соответствие target и create/exists отдельно
    проверяет ``_repo_new_attempt_state``; нечитаемый ``since`` не выбирает
    древний чужой прогон вовсе.
    """

    def _api(self) -> mock.MagicMock:
        api = mock.MagicMock()
        api.get.return_value = {
            "workflow_runs": [
                {"id": 10, "status": "completed", "conclusion": "success", "created_at": "2026-12-14T10:00:00Z"},
                {"id": 11, "status": "in_progress", "created_at": "2026-12-14T10:05:00Z"},
            ]
        }
        return api

    def test_without_timestamp_no_foreign_run_is_claimed(self) -> None:
        api = self._api()
        with mock.patch.object(dispatch, "_repo_new_run_artifact") as artifact:
            self.assertIsNone(
                dispatch._find_repo_new_run(api, "o/manage", "o/target", None)
            )
        artifact.assert_not_called()

    def test_earliest_run_after_since_wins_without_artifact(self) -> None:
        api = self._api()
        with mock.patch.object(dispatch, "_repo_new_run_artifact") as artifact:
            run = dispatch._find_repo_new_run(
                api, "o/manage", "o/target",
                datetime(2026, 12, 14, 10, 4, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(run["id"], 11)
        artifact.assert_not_called()

    def test_artifact_payload_not_dict_returns_none(self) -> None:
        api = mock.MagicMock()
        api.find_artifact.return_value = {"id": 1}

        def download(repo, run_id, name, dest):
            Path(dest).mkdir(parents=True, exist_ok=True)
            (Path(dest) / "bootstrap-result.json").write_text("[1, 2]", encoding="utf-8")
            return dest

        api.download_artifact_named.side_effect = download
        self.assertIsNone(
            dispatch._repo_new_run_artifact_repo(api, "o/manage", {"id": 10})
        )


class ReleaseSlotLeaseHolderTest(unittest.TestCase):
    """(15) holder пробрасывается в release_slot_lease."""

    def test_holder_is_passed(self) -> None:
        api = mock.MagicMock()
        with mock.patch.object(dispatch, "release_slot_lease") as release:
            dispatch._release_slot_lease(api, "o/r", 5, "ctx", holder="run-holder")
        release.assert_called_once_with(api, "o/r", 5, holder="run-holder")

    def test_no_holder_still_releases_by_issue(self) -> None:
        api = mock.MagicMock()
        with mock.patch.object(dispatch, "release_slot_lease") as release:
            dispatch._release_slot_lease(api, "o/r", 5, "fail_issue")
        release.assert_called_once_with(api, "o/r", 5, holder=None)


class TitleTargetLowerTest(unittest.TestCase):
    """(15) [CORE] из title резолвится нижним регистром."""

    def test_title_alias_is_lowercased(self) -> None:
        api = mock.Mock()
        task = make_issue(5, ["harness:task"], title="[SANDBOX] починить")
        run_main(api, {"harness:task": [task]})
        api.add_labels.assert_any_call("o/r", 5, ["target:sandbox"])
        dispatched = [call.args[3]["issue"] for call in api.dispatch_workflow.call_args_list]
        self.assertEqual(dispatched, [5])


class QueueLoopDoneTest(unittest.TestCase):
    """(15) done в цикле очереди: прогресс done, без dispatch."""

    def test_done_issue_is_not_dispatched(self) -> None:
        api = mock.Mock()
        task = make_issue(5, ["harness:task", "harness:done"])
        _, progress, _ = run_main(api, {"harness:task": [task]})
        api.dispatch_workflow.assert_not_called()
        details = [
            call.kwargs["queued"]["detail"]
            for call in progress.call_args_list
            if "queued" in call.kwargs
        ]
        self.assertTrue(any("завершён" in detail for detail in details), details)


class WatchdogPerIssueTest(unittest.TestCase):
    """(15) сбой одного active не мешает watchdog снять остальные."""

    def test_error_on_one_issue_keeps_processing(self) -> None:
        stale = (datetime.now(timezone.utc) - timedelta(minutes=9999)).isoformat(
            timespec="seconds"
        )
        api = mock.Mock()

        def issue_comments(repo, number):
            if number == 1:
                raise GitHubError(500, "boom", "url")
            return [
                {
                    "id": 2,
                    "user": {"login": BOT},
                    "body": marked(PROGRESS_MARKER, {"run_started_at": stale}),
                }
            ]

        api.issue_comments.side_effect = issue_comments
        # #298: watchdog перечитывает live-лейблы issue.
        api.get_issue.side_effect = lambda repo, number: make_issue(
            number, ["harness:active"]
        )
        reset = dispatch.watchdog(
            api, "o/r", [make_issue(1, ["harness:active"]), make_issue(2, ["harness:active"])]
        )
        self.assertTrue(reset)
        removed = [call.args[1] for call in api.remove_label.call_args_list]
        self.assertNotIn(1, removed)
        self.assertIn(2, removed)


class BootstrapRescueTruncatedTest(unittest.TestCase):
    """(15) bootstrap-скан без watermark: усечение не двигает watermark."""

    def test_repo_issue_comments_marks_bootstrap_truncation(self) -> None:
        gh = common.GitHub(token="t")
        pages = [
            [
                {"id": 1000 - page * 100 - i, "body": "x"}
                for i in range(100)
            ]
            for page in range(2)
        ]
        with mock.patch.object(gh, "get", side_effect=pages):
            comments = gh.repo_issue_comments("o/r", max_pages=2)
        self.assertTrue(comments.truncated)

    def test_truncated_bootstrap_defers_and_moves_watermark_below_scan(self) -> None:
        api = mock.MagicMock()
        api.get_variable.return_value = None
        page = CommentPage(
            [
                {
                    "id": 130,
                    "body": "/harness run",
                    "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                }
            ]
        )
        page.oldest_id = 120
        page.truncated = True
        api.repo_issue_comments.return_value = page
        with mock.patch.object(dispatch, "apply_scanned_comment") as apply:
            dispatch.rescue_comment_commands(api, "o/r")
        # Неполное окно не применяем; следующий прогон дочитает вглубь.
        apply.assert_not_called()
        api.set_variable.assert_called_once_with(
            "o/r", dispatch.COMMENT_WATERMARK_VAR, "129"
        )

    def test_truncated_scan_with_watermark_applies_nothing(self) -> None:
        api = mock.MagicMock()
        api.get_variable.return_value = "100"
        page = CommentPage([{"id": 130, "body": "/harness publish"}])
        page.oldest_id = 120
        page.truncated = True
        api.repo_issue_comments.return_value = page
        with mock.patch.object(dispatch, "apply_scanned_comment") as apply:
            dispatch.rescue_comment_commands(api, "o/r")
        # Publish не переигрывается: watermark не двигаем и команды не трогаем.
        apply.assert_not_called()
        api.set_variable.assert_not_called()


class RescueNoReplayTest(unittest.TestCase):
    """(12) после временного сбоя более новые команды не переигрываются."""

    def test_later_commands_not_applied_after_failure(self) -> None:
        api = mock.MagicMock()
        api.get_variable.return_value = "100"
        api.repo_issue_comments.return_value = [
            {"id": 110, "body": "/harness publish"},
            {"id": 111, "body": "/harness retry"},
            {"id": 112, "body": "/harness publish"},
        ]
        seen: list[int] = []

        def apply(api_, repo, comment):
            seen.append(int(comment["id"]))
            if comment["id"] == 111:
                raise GitHubError(502, "bad gateway", "url")
            return True

        with mock.patch.object(dispatch, "apply_scanned_comment", side_effect=apply):
            rescued = dispatch.rescue_comment_commands(api, "o/r")
        self.assertEqual(rescued, 1)
        self.assertEqual(seen, [110, 111])
        # 110 успешен → watermark 110; 112 не применён.
        api.set_variable.assert_called_once_with("o/r", dispatch.COMMENT_WATERMARK_VAR, "110")


class ContributorSwitchTest(unittest.TestCase):
    """(14) CONTRIBUTOR разрешён по умолчанию, HARNESS_ALLOW_CONTRIBUTOR=0 ужесточает."""

    def test_default_allows_contributor(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(dispatch.author_allowed("CONTRIBUTOR"))

    def test_env_can_deny_contributor(self) -> None:
        for value in ("0", "false", "no"):
            with self.subTest(value=value), mock.patch.dict(
                os.environ, {dispatch.ALLOW_CONTRIBUTOR_ENV: value}
            ):
                self.assertFalse(dispatch.author_allowed("CONTRIBUTOR"))

    def test_env_explicit_allow_and_other_associations(self) -> None:
        with mock.patch.dict(os.environ, {dispatch.ALLOW_CONTRIBUTOR_ENV: "1"}):
            self.assertTrue(dispatch.author_allowed("CONTRIBUTOR"))
        with mock.patch.dict(os.environ, {dispatch.ALLOW_CONTRIBUTOR_ENV: "0"}):
            self.assertTrue(dispatch.author_allowed("MEMBER"))

    def test_comment_command_respects_switch(self) -> None:
        comment = {
            "body": "/harness run",
            "author_association": "CONTRIBUTOR",
            "user": {"login": "alice", "type": "User"},
        }
        with mock.patch.dict(os.environ, {dispatch.ALLOW_CONTRIBUTOR_ENV: "0"}):
            self.assertIsNone(dispatch.command_from_comment(comment))
        with mock.patch.dict(os.environ, {dispatch.ALLOW_CONTRIBUTOR_ENV: "1"}):
            self.assertEqual(
                dispatch.command_from_comment(comment), "harness:task"
            )


class EventParseTest(unittest.TestCase):
    """(15) битый event-файл не роняет dispatch."""

    def test_malformed_event_json_is_ignored(self) -> None:
        api = mock.Mock()
        api.get_variable.side_effect = lambda repo, name: (
            "false" if name == "HARNESS_PAUSED" else None
        )
        with tempfile.TemporaryDirectory() as tmp:
            event_path = Path(tmp) / "event.json"
            event_path.write_text("not json", encoding="utf-8")
            code, _, _ = run_main(
                api,
                env={
                    "GITHUB_EVENT_NAME": "issue_comment",
                    "GITHUB_EVENT_PATH": str(event_path),
                },
            )
        self.assertEqual(code, 0)


class ActiveWindowTest(unittest.TestCase):
    """(7) сбой подготовки после active: fail_issue, run_started_at раньше state."""

    def test_setup_failure_after_active_fails_issue_and_continues(self) -> None:
        api = mock.Mock()
        variables: dict[tuple[str, str], str] = {}

        def get_variable(repo, name):
            if (repo, name) in variables:
                return variables[(repo, name)]
            return "false" if name == "HARNESS_PAUSED" else None

        def set_variable(repo, name, value):
            variables[(repo, name)] = value

        api.get_variable.side_effect = get_variable
        api.set_variable.side_effect = set_variable
        task = make_issue(5, ["harness:task", "target:sandbox"])
        api.list_issues.side_effect = lambda repo, labels=None, state="open", **kw: (
            [task] if labels == "harness:task" else []
        )
        api.issue_comments.return_value = []
        api.default_branch.return_value = "main"
        api.branch_sha.return_value = "a" * 40
        api.get_repo.return_value = {"default_branch": "main"}
        # #298: live-read лейблов перед lease/fail_issue.
        api.get_issue.side_effect = lambda repo, number: make_issue(
            number, ["harness:task", "target:sandbox"]
        )

        events: list[str] = []

        def progress_record(*args, **kwargs):
            events.append("progress")

        def state_fail(*args, **kwargs):
            events.append("state")
            raise HarnessError("state down")

        with ExitStack() as stack:
            stack.enter_context(
                mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True)
            )
            stack.enter_context(mock.patch.object(dispatch, "GitHub", return_value=api))
            stack.enter_context(
                mock.patch.object(
                    dispatch,
                    "load_target",
                    return_value={"repo": "o/harness-sandbox", "branch": "main"},
                )
            )
            stack.enter_context(
                mock.patch.object(dispatch, "upsert_progress", side_effect=progress_record)
            )
            stack.enter_context(
                mock.patch.object(dispatch, "upsert_state", side_effect=state_fail)
            )
            code = dispatch.main()

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        # Ранний run_started_at записан ДО чтения/записи state.
        self.assertLess(events.index("progress"), events.index("state"))
        removed = [call.args[2] for call in api.remove_label.call_args_list]
        self.assertIn("harness:active", removed)
        self.assertIn("harness:task", removed)
        api.add_labels.assert_any_call("o/r", 5, ["harness:failed"])
        bodies = [call.args[2] for call in api.comment.call_args_list]
        self.assertTrue(any("Не удалось подготовить" in body for body in bodies), bodies)


class QueuedAfterDispatchTest(unittest.TestCase):
    """(15) после успешного dispatch queued явно закрывается."""

    def test_final_queued_is_done(self) -> None:
        api = mock.Mock()
        task = make_issue(5, ["harness:task", "target:sandbox"])
        _, progress, _ = run_main(api, {"harness:task": [task]})
        queued = [
            call.kwargs["queued"]
            for call in progress.call_args_list
            if "queued" in call.kwargs
        ]
        self.assertEqual(queued[-1]["state"], "done")
        self.assertIn("dispatch выполнен", queued[-1]["detail"])


if __name__ == "__main__":
    unittest.main()
