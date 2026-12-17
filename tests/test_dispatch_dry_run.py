"""harness:dry-run вне очереди dispatch (A/B-эксперимент, issues 18–23).

Живая ситуация 2026-12-07: publish в dry-run ставит issue лейбл
`harness:dry-run` (PR создан, merge ждёт решения оператора), но
`harness:task` остаётся, а рядом часто висит `harness:failed`. Как только
оператор снимает HARNESS_PAUSED, dispatch начинает гонять по ним обычные
shadow-прогоны (task+failed выглядит как ручной retry) и ломает
эксперимент/бенчмарк.

Контракт после фикса:
- dry-run issue не выбирается в очередь и не мутируется dispatch'ом;
- dry-run+failed не ретраится и не показывается как «готов к retry»;
- progress-комментарий объясняет, что PR ждёт решения оператора;
- лейблы не снимаются — issue остаётся видна в watchdog/health-обзорах
  (плюс явная группа dry-run в core / health);
- снятие `harness:dry-run` (оператором или `core / resume`) возвращает
  задачу в обычную очередь.
"""
from __future__ import annotations

import io
import os
import sys
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import dispatch, health, resume  # noqa: E402


def make_issue(number: int, labels: list[str], *, association: str = "OWNER") -> dict:
    return {
        "number": number,
        "title": f"[sandbox] A/B задача {number}",
        "created_at": "2026-12-07T09:00:00Z",
        "updated_at": "2026-12-07T09:00:00Z",
        "author_association": association,
        "user": {"login": "alice"},
        "labels": [{"name": name} for name in labels],
    }


class DispatchDryRunTest(unittest.TestCase):
    """dispatch.main с мок-AP: dry-run issue не доходит до work/agent."""

    def _api(self, issues_by_label: dict[str, list[dict]]) -> mock.Mock:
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
        api.list_issues.side_effect = lambda repo, labels=None, **kwargs: list(
            issues_by_label.get(labels, [])
        )
        api.issue_comments.return_value = []

        def get_issue(repo: str, number: int) -> dict:
            for items in issues_by_label.values():
                for item in items:
                    if int(item["number"]) == number:
                        return item
            return make_issue(number, ["harness:task", "target:sandbox"])

        api.get_issue.side_effect = get_issue
        api.default_branch.return_value = "main"
        api.branch_sha.return_value = "a" * 40
        return api

    def _run_dispatch(self, api: mock.Mock, *, real_progress: bool = False):
        """Прогнать dispatch.main; вернуть (код, upsert_progress-мок | None)."""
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
            if real_progress:
                # Живой upsert_progress пишет через мок-AP: проверяем сам
                # текст progress-комментария, а не только kwargs вызова.
                stack.enter_context(
                    mock.patch.object(dispatch, "upsert_state", return_value="created")
                )
                progress_mock = None
            else:
                progress_mock = stack.enter_context(
                    mock.patch.object(dispatch, "upsert_progress")
                )
                stack.enter_context(
                    mock.patch.object(dispatch, "upsert_state", return_value="created")
                )
            code = dispatch.main()
        return code, progress_mock

    def _queued_details(self, progress_mock: mock.Mock) -> list[dict]:
        return [
            call.kwargs["queued"]
            for call in progress_mock.call_args_list
            if "queued" in call.kwargs
        ]

    def test_dry_run_issue_is_not_selected(self) -> None:
        """(a) dry-run issue не выбирается в очередь: без dispatch и мутаций."""
        api = self._api(
            {
                "harness:task": [
                    make_issue(18, ["harness:task", "harness:dry-run", "target:sandbox"])
                ]
            }
        )
        code, up = self._run_dispatch(api)
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        # Ни один лейбл не тронут: issue остаётся в обзорах health/watchdog.
        api.add_labels.assert_not_called()
        api.remove_label.assert_not_called()
        api.comment.assert_not_called()
        # Единственный queued-статус — dry-run, а не «ожидает dispatch».
        self.assertEqual(
            self._queued_details(up),
            [{"state": "pending", "detail": dispatch.DRY_RUN_PENDING_DETAIL}],
        )

    def test_dry_run_skipped_before_author_gate(self) -> None:
        """Скип раньше author-gate: dry-run issue не уходит в harness:failed."""
        api = self._api(
            {
                "harness:task": [
                    make_issue(
                        22,
                        ["harness:task", "harness:dry-run", "target:sandbox"],
                        association="NONE",
                    )
                ]
            }
        )
        code, _ = self._run_dispatch(api)
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        api.comment.assert_not_called()  # нет «Задача отклонена»
        api.add_labels.assert_not_called()

    def test_dry_run_with_failed_is_not_retried(self) -> None:
        """(c) dry-run+failed: ни retry, ни «готов к retry» в прогрессе."""
        api = self._api(
            {
                "harness:task": [
                    make_issue(
                        18,
                        [
                            "harness:task",
                            "harness:dry-run",
                            "harness:failed",
                            "target:sandbox",
                        ],
                    )
                ]
            }
        )
        code, up = self._run_dispatch(api)
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        # harness:failed НЕ снят: acknowledge_manual_retry не вызывался,
        # issue по-прежнему видна в health-группе failed.
        api.remove_label.assert_not_called()
        api.add_labels.assert_not_called()
        details = self._queued_details(up)
        self.assertEqual(len(details), 1)
        self.assertEqual(details[0]["detail"], dispatch.DRY_RUN_PENDING_DETAIL)
        self.assertNotIn("retry", details[0]["detail"])

    def test_comment_retry_on_dry_run_issue_is_ignored(self) -> None:
        """/harness retry на dry-run issue не мутирует лейблы и не обещает run."""
        api = mock.Mock()
        api.get_issue.return_value = {
            "number": 18,
            "labels": [
                {"name": "harness:task"},
                {"name": "harness:dry-run"},
                {"name": "harness:failed"},
            ],
        }
        event = {
            "issue": {"number": 18},
            "comment": {
                "body": "/harness retry",
                "author_association": "OWNER",
                "user": {"login": "alice", "type": "User"},
            },
        }
        with mock.patch.object(dispatch, "upsert_progress") as up:
            self.assertTrue(dispatch.apply_comment_command(api, "o/r", event))
        api.remove_label.assert_not_called()  # harness:failed не снят
        api.add_labels.assert_not_called()
        self.assertEqual(
            up.call_args.kwargs["queued"],
            {"state": "pending", "detail": dispatch.DRY_RUN_PENDING_DETAIL},
        )

    def test_task_failed_without_dry_run_still_retries(self) -> None:
        """Регресс-граница: task+failed БЕЗ dry-run — прежний ручной retry."""
        api = self._api(
            {
                "harness:task": [
                    make_issue(20, ["harness:task", "harness:failed", "target:sandbox"])
                ]
            }
        )
        code, _ = self._run_dispatch(api)
        self.assertEqual(code, 0)
        api.remove_label.assert_any_call("o/r", 20, "harness:failed")
        api.dispatch_workflow.assert_called_once()

    def test_removed_dry_run_label_returns_issue_to_queue(self) -> None:
        """(b) после снятия лейбла оператором задача снова выбирается."""
        api = self._api(
            {
                "harness:task": [make_issue(19, ["harness:task", "target:sandbox"])]
            }
        )
        code, _ = self._run_dispatch(api)
        self.assertEqual(code, 0)
        api.add_labels.assert_any_call("o/r", 19, ["harness:active"])
        api.remove_label.assert_any_call("o/r", 19, "harness:task")
        api.dispatch_workflow.assert_called_once()
        call = api.dispatch_workflow.call_args
        self.assertEqual(call.args[1], "agent.yml")
        payload = call.args[3]
        self.assertEqual(payload["issue"], 19)
        self.assertEqual(payload["target"], "sandbox")

    def test_progress_comment_explains_dry_run(self) -> None:
        """(d) живой progress-комментарий получает пояснение про dry-run."""
        api = self._api(
            {
                "harness:task": [
                    make_issue(
                        18,
                        ["harness:task", "harness:dry-run", "harness:failed"],
                    )
                ]
            }
        )
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True),
            mock.patch.object(dispatch, "GitHub", return_value=api),
        ):
            code = dispatch.main()
        self.assertEqual(code, 0)
        bodies = [call.args[2] for call in api.comment.call_args_list]
        self.assertTrue(
            any(dispatch.DRY_RUN_PENDING_DETAIL in body for body in bodies),
            f"нет пояснения dry-run в progress-комментарии: {bodies}",
        )


class HealthDryRunTest(unittest.TestCase):
    """dry-run issues не теряются из health-обзора."""

    def test_health_lists_dry_run_group(self) -> None:
        api = mock.Mock()
        api.get_variable.side_effect = lambda repo, name: {
            "HARNESS_PAUSED": "false",
            "HARNESS_FAILURES": "0",
            "HARNESS_DRY_RUN": "true",
        }[name]
        api.list_issues.side_effect = lambda repo, labels, **kwargs: (
            [{"number": 18}] if labels == "harness:dry-run" else []
        )
        api.issue_comments.return_value = []
        output = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True),
            mock.patch.object(health, "GitHub", return_value=api),
            redirect_stdout(output),
        ):
            self.assertEqual(health.main(), 0)
        self.assertIn("dry-run: 1 #18", output.getvalue())
        # dry-run входит и в state/plan-обзор, как blocked/failed.
        self.assertIn("issue #18", output.getvalue())


class ResumeDryRunTest(unittest.TestCase):
    """core / resume снимает harness:dry-run и возвращает задачу в очередь."""

    def _api(self, issues_by_label: dict[str, list[dict]]) -> mock.Mock:
        api = mock.Mock()
        api.default_branch.return_value = "main"
        api.list_issues.side_effect = lambda repo, labels, **kwargs: list(
            issues_by_label.get(labels, [])
        )
        api.issue_comments.return_value = []
        api.get_issue.side_effect = lambda repo, number: {
            "number": number,
            "labels": [],
        }
        return api

    def _run_resume(self, api: mock.Mock) -> int:
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True),
            mock.patch.object(resume, "GitHub", return_value=api),
        ):
            return resume.main()

    def test_resume_requeues_dry_run_only_issue(self) -> None:
        api = self._api(
            {"harness:dry-run": [make_issue(21, ["harness:dry-run", "target:sandbox"])]}
        )
        self.assertEqual(self._run_resume(api), 0)
        api.remove_label.assert_any_call("o/r", 21, "harness:dry-run")
        api.add_labels.assert_called_once_with("o/r", 21, ["harness:task"])
        # После requeue resume будит dispatch.
        api.dispatch_workflow.assert_called_once_with("o/r", "dispatch.yml", "main", {})

    def test_resume_clears_failed_and_dry_run_together(self) -> None:
        """Живые 18–23: failed + dry-run + task снимаются атомарно."""
        api = self._api(
            {
                "harness:failed": [
                    make_issue(
                        18,
                        [
                            "harness:failed",
                            "harness:dry-run",
                            "harness:task",
                            "target:sandbox",
                        ],
                    )
                ],
                "harness:dry-run": [
                    make_issue(
                        18,
                        [
                            "harness:failed",
                            "harness:dry-run",
                            "harness:task",
                            "target:sandbox",
                        ],
                    )
                ],
            }
        )
        self.assertEqual(self._run_resume(api), 0)
        removed = {call.args[2] for call in api.remove_label.call_args_list}
        self.assertIn("harness:dry-run", removed)
        self.assertIn("harness:failed", removed)
        self.assertNotIn("harness:task", removed)  # queue-label остаётся
        api.add_labels.assert_called_once_with("o/r", 18, ["harness:task"])


if __name__ == "__main__":
    unittest.main()
