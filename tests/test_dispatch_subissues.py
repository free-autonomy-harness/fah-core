"""Саб-ишью в dispatch: promote тест-юзера (P4.8) и линковка к родителю проекта.

Маркер — строка ``Родитель: owner/repo#N`` в теле ишью (пишет
``work/scripts/test_user.py:task_body`` и ``attach_to_project_parent``).
Остальной backlog (новые идеи) остаётся на дневном капе. Выбор задачи —
по created_at (старейшая первой).

Родитель проекта (umbrella = ``founding_issue`` из targets/<alias>.yml)
получает лейбл ``harness:project`` и никогда не dispatch'ится.
"""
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
from scripts.common import PARENT_MARK, PROJECT_LABEL, GitHubError  # noqa: E402

CORE_REPO = "o/r"


def issue(number: int, body: str = "", labels: list[str] | None = None) -> dict:
    return {
        "number": number,
        "title": f"task {number}",
        "body": body,
        "labels": [{"name": name} for name in (labels or [])],
    }


def child_issue(number: int, body: str = "Сделать фичу") -> dict:
    """Рабочая задача с id (REST list_issues) — кандидат на линковку."""
    return {
        "number": number,
        "title": f"task {number}",
        "body": body,
        "id": 5000 + number,
        "state": "open",
        "labels": [{"name": "harness:task"}, {"name": "target:fain"}],
    }


class PromoteSubissuesTest(unittest.TestCase):
    def test_promotes_only_marked_subissues(self) -> None:
        api = mock.MagicMock()
        api.list_issues.return_value = [
            issue(27, "Сделать X\n\nРодитель: free-autonomy-harness/fah-core#25\n\n", ["harness:backlog"]),
            issue(36, "Просто идея без родителя", ["harness:backlog"]),
            issue(38, "Родитель: free-autonomy-harness/fah-core#16", ["harness:backlog"]),
        ]
        promoted = dispatch.promote_subissues(api, "o/core")
        self.assertEqual(promoted, [27, 38])
        # Атомарно: set-labels PUT ставит task и снимает backlog одним запросом.
        api.put.assert_any_call(
            "/repos/o/core/issues/27/labels", {"labels": ["harness:task"]}
        )
        api.put.assert_any_call(
            "/repos/o/core/issues/38/labels", {"labels": ["harness:task"]}
        )
        self.assertEqual(api.put.call_count, 2)
        api.ensure_label.assert_any_call(
            "o/core", "harness:task", "fbca04", "задача в очереди dispatch"
        )

    def test_no_subissues_no_promotions(self) -> None:
        api = mock.MagicMock()
        api.list_issues.return_value = [issue(36, "Просто идея")]
        promoted = dispatch.promote_subissues(api, "o/core")
        self.assertEqual(promoted, [])
        api.post.assert_not_called()

    def test_active_subissue_not_promoted(self) -> None:
        """Инцидент #180: backlog+active+task не возвращается в очередь."""
        api = mock.MagicMock()
        api.list_issues.return_value = [
            issue(
                180,
                "Задача от тестирующего юзера.\n\nРодитель: o/r#48",
                labels=["harness:backlog", "harness:active", "harness:task"],
            )
        ]
        self.assertEqual(dispatch.promote_subissues(api, "o/core"), [])
        api.post.assert_not_called()

    def test_terminal_subissue_not_promoted(self) -> None:
        for terminal in ("harness:done", "harness:failed", "harness:blocked", "harness:dry-run"):
            with self.subTest(terminal=terminal):
                api = mock.MagicMock()
                api.list_issues.return_value = [
                    issue(7, "Задача\n\nРодитель: o/r#1", labels=["harness:backlog", terminal])
                ]
                self.assertEqual(dispatch.promote_subissues(api, "o/core"), [])
                api.post.assert_not_called()

    def test_backlog_subissue_without_queue_labels_is_promoted(self) -> None:
        api = mock.MagicMock()
        api.list_issues.return_value = [
            issue(36, "Задача\n\nРодитель: o/r#1", labels=["harness:backlog", "target:fain"])
        ]
        self.assertEqual(dispatch.promote_subissues(api, "o/core"), [36])
        api.put.assert_called_once_with(
            "/repos/o/core/issues/36/labels",
            {"labels": ["target:fain", "harness:task"]},
        )

    def test_paused_does_not_touch_labels(self) -> None:
        api = mock.MagicMock()
        api.list_issues.return_value = [
            issue(36, "Задача\n\nРодитель: o/r#1", labels=["harness:backlog"])
        ]
        self.assertEqual(dispatch.promote_subissues(api, "o/core", paused=True), [])
        api.put.assert_not_called()

    def test_project_parent_subissue_not_promoted(self) -> None:
        api = mock.MagicMock()
        api.list_issues.return_value = [
            issue(48, "Умбрелла\n\nРодитель: o/r#1", labels=["harness:backlog", PROJECT_LABEL])
        ]
        self.assertEqual(dispatch.promote_subissues(api, "o/core"), [])
        api.put.assert_not_called()

    def test_one_broken_issue_does_not_stop_others(self) -> None:
        api = mock.MagicMock()
        api.list_issues.return_value = [
            issue(10, "Первая\n\nРодитель: o/r#1", labels=["harness:backlog"]),
            issue(11, "Вторая\n\nРодитель: o/r#1", labels=["harness:backlog"]),
        ]

        def put(path, data):
            if path.endswith("/10/labels"):
                raise GitHubError(502, "bad gateway", "url")
            return {}

        api.put.side_effect = put
        self.assertEqual(dispatch.promote_subissues(api, "o/core"), [11])


class ProjectParentTest(unittest.TestCase):
    """project_parent: founding_issue из реальных манифестов targets/*.yml."""

    def test_live_manifests(self) -> None:
        self.assertEqual(dispatch.project_parent("fain"), 25)
        self.assertEqual(dispatch.project_parent("console"), 48)

    def test_unknown_or_without_founding(self) -> None:
        self.assertIsNone(dispatch.project_parent("no-such-target"))
        # core.yml без founding_issue -> None.
        self.assertIsNone(dispatch.project_parent("core"))


class AttachToProjectParentTest(unittest.TestCase):
    """attach_to_project_parent: маркер + native sub_issue + лейбл родителя."""

    def _api(self, *, children: list[dict] | None = None, parent: dict | None = None) -> mock.Mock:
        api = mock.MagicMock()
        api.list_sub_issues.return_value = list(children or [])
        api.get_issue.return_value = parent or {"number": 25, "state": "open"}
        return api

    def _run(self, api: mock.Mock, issue_data: dict, target: str = "fain") -> None:
        with mock.patch.object(
            dispatch, "load_target", return_value={"repo": "o/fain", "branch": "main", "founding_issue": 25}
        ):
            dispatch.attach_to_project_parent(api, CORE_REPO, issue_data, target)

    def test_attaches_marker_subissue_and_label(self) -> None:
        api = self._api()
        self._run(api, child_issue(63))
        # Native-связь по внутреннему id (5000+63), не по номеру.
        api.add_sub_issue.assert_called_once_with(CORE_REPO, 25, 5063)
        # Маркер дописан к существующему body.
        api.update_issue.assert_called_once_with(
            CORE_REPO, 63, body=f"Сделать фичу\n\n{PARENT_MARK}{CORE_REPO}#25\n"
        )
        api.ensure_label.assert_any_call(
            CORE_REPO,
            PROJECT_LABEL,
            dispatch.PROJECT_LABEL_COLOR,
            dispatch.PROJECT_LABEL_DESCRIPTION,
        )
        api.add_labels.assert_called_once_with(CORE_REPO, 25, [PROJECT_LABEL])

    def test_parent_alive_check_runs_on_attach(self) -> None:
        """CV80: после линковки родитель проверен на «жив, пока есть дети»."""
        api = self._api(children=[{"number": 63, "state": "open"}])
        api.get_issue.return_value = {"number": 25, "state": "open"}
        self._run(api, child_issue(63))
        api.get_issue.assert_any_call(CORE_REPO, 25)

    def test_idempotent_marker_means_noop(self) -> None:
        api = self._api()
        self._run(api, child_issue(63, body=f"Сделать фичу\n\n{PARENT_MARK}{CORE_REPO}#25\n"))
        # Ни одного запроса: быстрый выход по маркеру.
        api.add_sub_issue.assert_not_called()
        api.update_issue.assert_not_called()
        api.list_sub_issues.assert_not_called()

    def test_ab_pair_excluded(self) -> None:
        api = self._api()
        self._run(api, child_issue(64, body="Прогон B\n\n<!-- ab-pair: 11 -->"))
        api.add_sub_issue.assert_not_called()
        api.update_issue.assert_not_called()
        api.list_sub_issues.assert_not_called()

    def test_parent_is_not_attached_to_itself(self) -> None:
        api = self._api()
        self._run(api, child_issue(25))
        api.add_sub_issue.assert_not_called()
        api.update_issue.assert_not_called()

    def test_already_linked_skips_post_but_writes_marker(self) -> None:
        """Связь есть (частичный сбой прошлого прогона) — маркер доставляется."""
        api = self._api(children=[{"number": 63, "state": "open"}])
        self._run(api, child_issue(63))
        api.add_sub_issue.assert_not_called()
        api.update_issue.assert_called_once()

    def test_fail_soft_on_api_error(self) -> None:
        api = self._api()
        api.list_sub_issues.side_effect = GitHubError(500, "boom", "url")
        # Не роняет вызов: dispatch обязан продолжить работу.
        self._run(api, child_issue(63))
        api.update_issue.assert_not_called()

    def test_no_founding_issue_means_noop(self) -> None:
        api = self._api()
        with mock.patch.object(dispatch, "load_target", return_value={"repo": "o/x", "branch": "main"}):
            dispatch.attach_to_project_parent(api, CORE_REPO, child_issue(63), "core")
        api.add_sub_issue.assert_not_called()
        api.update_issue.assert_not_called()

    def test_issue_without_id_is_refetched(self) -> None:
        """GraphQL-добор list_issues не отдаёт id — полный issue дочитывается."""
        api = self._api()
        api.get_issue.return_value = child_issue(63)
        bare = {"number": 63, "body": "Сделать фичу", "labels": [{"name": "harness:task"}, {"name": "target:fain"}]}
        self._run(api, bare)
        api.get_issue.assert_called_once_with(CORE_REPO, 63)
        api.update_issue.assert_called_once_with(
            CORE_REPO, 63, body=f"Сделать фичу\n\n{PARENT_MARK}{CORE_REPO}#25\n"
        )
        api.add_sub_issue.assert_called_once_with(CORE_REPO, 25, 5063)

    def test_reopens_closed_parent(self) -> None:
        api = self._api(parent={"number": 25, "state": "closed"})
        # ensure_parent_alive видит открытого ребёнка и переоткрывает родителя.
        api.list_sub_issues.return_value = [{"number": 63, "state": "open"}]
        self._run(api, child_issue(63))
        api.reopen_issue.assert_called_once_with(CORE_REPO, 25)


class QueueParentGuardTest(unittest.TestCase):
    """Guard: umbrella-родитель (harness:project) никогда не dispatch'ится."""

    def _queue_issue(self, number: int, labels: list[str], **extra) -> dict:
        data = {
            "number": number,
            "title": f"issue {number}",
            "body": extra.get("body", ""),
            "id": 5000 + number,
            "created_at": "2026-12-12T09:00:00Z",
            "author_association": "OWNER",
            "user": {"login": "alice"},
            "labels": [{"name": name} for name in labels],
        }
        data.update({k: v for k, v in extra.items() if k != "body"})
        return data

    def _run_main(self, api: mock.Mock) -> int:
        with ExitStack() as stack:
            stack.enter_context(
                mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": CORE_REPO}, clear=True)
            )
            stack.enter_context(mock.patch.object(dispatch, "GitHub", return_value=api))
            stack.enter_context(mock.patch.object(dispatch, "upsert_progress"))
            stack.enter_context(mock.patch.object(dispatch, "upsert_state", return_value="created"))
            code = dispatch.main()
        return code

    def _api(self, issues_by_label: dict[str, list[dict]]) -> mock.Mock:
        api = mock.MagicMock()
        variables: dict[tuple[str, str], str] = {}

        def get_variable(repo: str, name: str) -> str | None:
            if (repo, name) in variables:
                return variables[(repo, name)]
            return "false" if name == "HARNESS_PAUSED" else None

        def set_variable(repo: str, name: str, value: str) -> None:
            variables[(repo, name)] = value

        api.get_variable.side_effect = get_variable
        api.set_variable.side_effect = set_variable
        api.list_issues.side_effect = lambda repo, labels=None, **kwargs: list(
            issues_by_label.get(labels, [])
        )
        api.issue_comments.return_value = []
        api.default_branch.return_value = "main"
        api.branch_sha.return_value = "a" * 40
        api.list_sub_issues.return_value = []
        api.get_issue.return_value = {"number": 63, "id": 5063, "body": "Сделать фичу"}
        return api

    def test_project_parent_is_never_dispatched(self) -> None:
        parent = self._queue_issue(
            48, ["harness:task", "harness:project", "target:console"], body="Умбрелла консоли"
        )
        api = self._api({"harness:task": [parent]})
        code = self._run_main(api)
        self.assertEqual(code, 0)
        # Родитель не dispatch'ится и не мутируется вовсе.
        api.dispatch_workflow.assert_not_called()
        api.add_labels.assert_not_called()
        api.remove_label.assert_not_called()
        api.update_issue.assert_not_called()
        api.add_sub_issue.assert_not_called()
        api.list_sub_issues.assert_not_called()

    def test_guard_keeps_normal_task_working_and_links_it(self) -> None:
        """Рядом с родителем обычная задача идёт штатно и линкуется к нему."""
        parent = self._queue_issue(
            48, ["harness:task", "harness:project", "target:console"], body="Умбрелла"
        )
        task = self._queue_issue(63, ["harness:task", "target:fain"], body="Сделать фичу")
        api = self._api({"harness:task": [task, parent]})
        with mock.patch.object(
            dispatch,
            "load_target",
            return_value={"repo": "o/fain", "branch": "main", "founding_issue": 25},
        ):
            code = self._run_main(api)
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_called_once()
        self.assertEqual(api.dispatch_workflow.call_args.args[3]["issue"], 63)
        # Задача привязана к родителю проекта прямо в dispatch.
        api.add_sub_issue.assert_called_once_with(CORE_REPO, 25, 5063)
        api.update_issue.assert_called_once_with(
            CORE_REPO, 63, body=f"Сделать фичу\n\n{PARENT_MARK}{CORE_REPO}#25\n"
        )
        api.add_labels.assert_any_call(CORE_REPO, 25, [PROJECT_LABEL])
        # А родитель — нет.
        api.dispatch_workflow.assert_called_once()


if __name__ == "__main__":
    unittest.main()
