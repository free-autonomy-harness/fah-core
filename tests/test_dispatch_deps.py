"""Depends-on gate в dispatch: defer/fail и resume_publish (T45).

Покрывается контракт:
  * pending/error -> defer: progress ``queued.pending``, queue-лейблы
    (task/continue, а в resume — и harness:publish) сохраняются, issue не
    фейлится;
  * invalid -> терминальный ``fail_issue`` + комментарий; в resume-пути
    дополнительно снимается ``harness:publish`` (иначе цикл resume<->fail);
  * dry-run issue скипается до deps-gate (лейблы не трогаются); при resume
    dry-run восстанавливается (R2=a): forced merge не диспатчится,
    publish-запрос снимается, queue-лейбл task возвращается;
  * успешная проверка не меняет обычный dispatch.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import dispatch  # noqa: E402
from scripts.common import GitHubError  # noqa: E402
from scripts.deps import DONE_LABEL, DepRef, DepStatus  # noqa: E402

CORE = "o/r"


def issue_payload(
    number: int,
    *,
    state: str = "open",
    labels: tuple[str, ...] = (),
    body: str = "",
) -> dict:
    return {
        "number": number,
        "state": state,
        "labels": [{"name": label} for label in labels],
        "body": body,
    }


def done_payload(number: int, body: str = "") -> dict:
    return issue_payload(number, state="closed", labels=(DONE_LABEL,), body=body)


def make_issue(number: int, labels: list[str], *, body: str = "") -> dict:
    return {
        "number": number,
        "title": f"[sandbox] задача {number}",
        "created_at": "2026-12-17T09:00:00Z",
        "updated_at": "2026-12-17T09:00:00Z",
        "author_association": "OWNER",
        "user": {"login": "alice"},
        "labels": [{"name": name} for name in labels],
        "body": body,
    }


class HandleDependencyStatusTest(unittest.TestCase):
    def setUp(self) -> None:
        self.api = mock.Mock()

    def handle(self, status: DepStatus, **kwargs) -> bool:
        return dispatch.handle_dependency_status(
            self.api, CORE, 7, status, **kwargs
        )

    def test_ok_returns_false_without_mutations(self) -> None:
        with mock.patch.object(dispatch, "upsert_progress") as up:
            self.assertFalse(self.handle(DepStatus()))
        up.assert_not_called()
        self.assertEqual(self.api.mock_calls, [])

    def test_pending_defers_and_keeps_queue_labels(self) -> None:
        status = DepStatus(state="pending", pending=[DepRef(CORE, 5)])
        with (
            mock.patch.object(dispatch, "upsert_progress") as up,
            mock.patch.object(dispatch, "fail_issue") as fail,
        ):
            self.assertTrue(self.handle(status))
        fail.assert_not_called()
        self.api.remove_label.assert_not_called()
        self.api.add_labels.assert_not_called()
        self.api.comment.assert_not_called()
        self.assertEqual(
            up.call_args.kwargs["queued"],
            {"state": "pending", "detail": "Depends-on: ожидаются: o/r#5"},
        )

    def test_error_defers_like_pending(self) -> None:
        status = DepStatus(state="error", errors=["o/r#5: boom"])
        with (
            mock.patch.object(dispatch, "upsert_progress") as up,
            mock.patch.object(dispatch, "fail_issue") as fail,
        ):
            self.assertTrue(self.handle(status))
        fail.assert_not_called()
        self.assertIn("Depends-on:", up.call_args.kwargs["queued"]["detail"])
        self.assertIn("ошибка API", up.call_args.kwargs["queued"]["detail"])

    def test_invalid_fails_issue_with_comment(self) -> None:
        status = DepStatus(state="invalid", invalid=["bad ref"])
        with (
            mock.patch.object(dispatch, "upsert_progress") as up,
            mock.patch.object(dispatch, "fail_issue") as fail,
        ):
            self.assertTrue(self.handle(status))
        up.assert_not_called()
        fail.assert_called_once()
        self.assertIn("Depends-on invalid", fail.call_args.args[3])
        comment = self.api.comment.call_args.args[2]
        self.assertIn("некорректные зависимости", comment)
        self.assertIn("bad ref", comment)
        self.api.remove_label.assert_not_called()

    def test_invalid_in_resume_removes_publish_before_fail(self) -> None:
        status = DepStatus(state="invalid", invalid=["bad ref"])
        with mock.patch.object(dispatch, "fail_issue") as fail:
            self.assertTrue(self.handle(status, remove_publish_label=True))
        self.assertEqual(
            [call.args[2] for call in self.api.remove_label.call_args_list],
            ["harness:publish"],
        )
        self.assertLess(
            self.api.mock_calls.index(
                mock.call.remove_label(CORE, 7, "harness:publish")
            ),
            self.api.mock_calls.index(mock.call.comment(CORE, 7, mock.ANY)),
        )
        fail.assert_called_once()

    def test_pending_in_resume_keeps_publish_label(self) -> None:
        status = DepStatus(state="pending", pending=[DepRef(CORE, 5)])
        with mock.patch.object(dispatch, "upsert_progress"):
            self.assertTrue(self.handle(status, remove_publish_label=True))
        self.api.remove_label.assert_not_called()


class DependencyStatusHelperTest(unittest.TestCase):
    def test_reads_body_from_issue_snapshot(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = done_payload(5)
        status = dispatch.dependency_status(
            api, CORE, 7, {"number": 7, "body": "Depends-on: #5"}
        )
        self.assertTrue(status.ok)
        api.get_issue.assert_called_once_with(CORE, 5)


class ResumePublishDepsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.api = mock.Mock()
        self.api.default_branch.return_value = "main"
        self.issue = make_issue(66, ["harness:publish", "target:sandbox"], body="")
        self.api.list_issues.return_value = [self.issue]
        self.deps: dict[int, object] = {}
        self.api.get_issue.side_effect = self.get_issue

    def get_issue(self, repo: str, number: int):
        # main: live-read лейблов issue 66 + Depends-on проверка зависимостей.
        if number == 66:
            return self.issue
        value = self.deps[number]
        if isinstance(value, Exception):
            raise value
        return value

    def run_resume(self) -> int:
        with (
            mock.patch.object(
                dispatch,
                "load_target",
                return_value={"repo": "o/target", "branch": "main"},
            ),
            mock.patch.object(dispatch, "upsert_progress") as self.progress,
        ):
            return dispatch.resume_publish(self.api, CORE, "o/work")

    def test_pending_defers_and_keeps_publish_label(self) -> None:
        self.api.list_issues.return_value[0]["body"] = "Depends-on: #5"
        self.deps[5] = issue_payload(5)
        self.assertEqual(self.run_resume(), 0)
        self.api.dispatch_workflow.assert_not_called()
        self.api.remove_label.assert_not_called()
        self.assertEqual(
            self.progress.call_args.kwargs["queued"]["state"], "pending"
        )

    def test_error_defers_and_keeps_publish_label(self) -> None:
        self.api.list_issues.return_value[0]["body"] = "Depends-on: #5"
        self.deps[5] = GitHubError(502, "boom", "url")
        self.assertEqual(self.run_resume(), 0)
        self.api.dispatch_workflow.assert_not_called()
        self.api.remove_label.assert_not_called()

    def test_invalid_fails_and_removes_publish_label(self) -> None:
        self.api.list_issues.return_value[0]["body"] = "Depends-on: garbage"
        self.assertEqual(self.run_resume(), 0)
        self.api.dispatch_workflow.assert_not_called()
        self.api.remove_label.assert_any_call(CORE, 66, "harness:publish")
        self.api.add_labels.assert_called_once_with(CORE, 66, ["harness:failed"])
        self.api.comment.assert_called_once()

    def test_ok_marks_resumed_and_dispatches(self) -> None:
        self.deps[5] = done_payload(5)
        self.api.list_issues.return_value[0]["body"] = "Depends-on: #5"
        self.api.list_pulls.return_value = [
            {
                "number": 7,
                "head": {"ref": "harness/issue-66-777"},
                "base": {"ref": "main"},
                "created_at": "2026-12-10T10:00:00Z",
            }
        ]
        self.assertEqual(self.run_resume(), 1)
        self.api.dispatch_workflow.assert_called_once()
        # Обычный resume (нет dry-run) по-прежнему форсирует merge.
        self.assertEqual(
            self.api.dispatch_workflow.call_args.args[3]["force_merge"], "true"
        )
        self.api.remove_label.assert_any_call(CORE, 66, "harness:publish")

    def test_dry_run_is_restored_and_not_forced(self) -> None:
        # R2=a: park сохранил harness:dry-run; resume не имеет права
        # обойти его force_merge'ом. Dry-run остаётся, task возвращается
        # (dispatch пропустит его до снятия dry-run), publish снимается.
        self.api.list_issues.return_value[0]["labels"] = [
            {"name": "harness:publish"},
            {"name": "harness:dry-run"},
            {"name": "target:sandbox"},
        ]
        self.api.list_issues.return_value[0]["body"] = "Depends-on: #5"
        self.deps[5] = done_payload(5)
        # Валидный открытый PR: если dry-run-ветка пропадёт, resume дойдёт
        # до force_merge dispatch, и assert_not_called ниже поймает это по
        # существу, а не случайной ошибкой мока на list_pulls.
        self.api.list_pulls.return_value = [
            {
                "number": 7,
                "head": {"ref": "harness/issue-66-777"},
                "base": {"ref": "main"},
                "created_at": "2026-12-10T10:00:00Z",
            }
        ]
        self.assertEqual(self.run_resume(), 0)
        self.api.dispatch_workflow.assert_not_called()
        self.api.add_labels.assert_called_once_with(
            CORE, 66, ["harness:dry-run", "harness:task"]
        )
        self.api.remove_label.assert_called_once_with(CORE, 66, "harness:publish")
        self.assertEqual(
            self.progress.call_args.kwargs["queued"],
            {"state": "pending", "detail": dispatch.DRY_RUN_PENDING_DETAIL},
        )


class DispatchMainDepsTest(unittest.TestCase):
    """dispatch.main: deps-gate до target-логики, после failed-skip."""

    def _api(self, issues: list[dict], deps: dict | None = None) -> mock.Mock:
        api = mock.Mock()
        variables: dict[tuple[str, str], str] = {}

        def get_variable(repo: str, name: str) -> str | None:
            if (repo, name) in variables:
                return variables[(repo, name)]
            return "false" if name == "HARNESS_PAUSED" else None

        def set_variable(repo: str, name: str, value: str) -> None:
            variables[(repo, name)] = value

        api.get_variable.side_effect = get_variable
        api.set_variable.side_effect = set_variable
        api.list_issues.side_effect = lambda repo, labels=None, **kwargs: (
            issues if labels == "harness:task" else []
        )
        deps = deps or {}
        by_number = {int(issue["number"]): issue for issue in issues}

        def get_issue(repo: str, number: int):
            if (repo, number) in deps:
                value = deps[(repo, number)]
                if isinstance(value, Exception):
                    raise value
                return value
            if repo == CORE and int(number) in by_number:
                # main: live-read лейблов issue перед lease/active/dispatch.
                return by_number[int(number)]
            raise AssertionError(f"unexpected get_issue({repo}, {number})")

        api.get_issue.side_effect = get_issue
        api.issue_comments.return_value = []
        api.default_branch.return_value = "main"
        api.branch_sha.return_value = "a" * 40
        return api

    def _run(self, api: mock.Mock):
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": CORE}, clear=True),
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

    def test_pending_defers_without_dispatch_or_fail(self) -> None:
        api = self._api(
            [make_issue(7, ["harness:task", "target:sandbox"], body="Depends-on: #5")],
            {(CORE, 5): issue_payload(5)},
        )
        code, progress = self._run(api)
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        api.add_labels.assert_not_called()
        api.remove_label.assert_not_called()
        details = [
            call.kwargs["queued"]["detail"]
            for call in progress.call_args_list
            if "queued" in call.kwargs
        ]
        self.assertTrue(any("Depends-on" in detail for detail in details))

    def test_error_defers_without_fail(self) -> None:
        api = self._api(
            [make_issue(7, ["harness:task", "target:sandbox"], body="Depends-on: #5")],
            {(CORE, 5): GitHubError(500, "boom", "url")},
        )
        code, progress = self._run(api)
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        api.add_labels.assert_not_called()
        details = [
            call.kwargs["queued"]["detail"]
            for call in progress.call_args_list
            if "queued" in call.kwargs
        ]
        self.assertTrue(any("ошибка API" in detail for detail in details))

    def test_invalid_fails_issue(self) -> None:
        api = self._api(
            [make_issue(7, ["harness:task", "target:sandbox"], body="Depends-on: 294")]
        )
        code, _ = self._run(api)
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        api.add_labels.assert_called_once_with(CORE, 7, ["harness:failed"])
        api.remove_label.assert_any_call(CORE, 7, "harness:task")
        api.comment.assert_called_once()
        self.assertIn("Depends-on", api.comment.call_args.args[2])

    def test_ok_dispatches_normally(self) -> None:
        api = self._api(
            [make_issue(7, ["harness:task", "target:sandbox"], body="Depends-on: #5")],
            {(CORE, 5): done_payload(5)},
        )
        code, _ = self._run(api)
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_called_once()
        api.add_labels.assert_any_call(CORE, 7, ["harness:active"])

    def test_dry_run_skipped_before_deps_gate(self) -> None:
        api = self._api(
            [
                make_issue(
                    7,
                    ["harness:task", "harness:dry-run", "target:sandbox"],
                    body="Depends-on: #5",
                )
            ]
        )
        code, progress = self._run(api)
        self.assertEqual(code, 0)
        api.get_issue.assert_not_called()
        api.dispatch_workflow.assert_not_called()
        details = [
            call.kwargs["queued"]["detail"]
            for call in progress.call_args_list
            if "queued" in call.kwargs
        ]
        self.assertEqual(details, [dispatch.DRY_RUN_PENDING_DETAIL])


if __name__ == "__main__":
    unittest.main()
