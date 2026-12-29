"""Depends-on gate в publish: park и ранний/поздний gate (T45).

Контракт:
  * ``park_for_dependencies`` не является failure: PR не закрывается,
    ветка не удаляется, счётчик ошибок не растёт; issue получает
    ``harness:publish`` ДО снятия queue-лейблов; R1=b (владелец
    2026-12-20): ``harness:active`` снимается ПОСЛЕДНИМ; R2=a:
    ``harness:dry-run`` сохраняется (resume восстанавливает dry-run-
    парковку, см. tests/test_dispatch_deps.py); progress upsert; ошибка
    API при парковке не роняет run.
  * ранний gate срабатывает сразу после чтения issue, до artifact/PR;
  * поздний gate перечитывает тело/зависимости перед merge; ошибка
    чтения issue, отсутствующий ключ body или не-строковое body на
    позднем gate -> park (fail-closed), merge не вызывается;
  * body=None (пустое тело issue, как его отдаёт GitHub) — не ошибка
    чтения: проверка идёт по пустому телу, park-петли нет;
  * на publish-пути терпим только 404 по кросс-репо зависимости; 5xx/
    прочие ошибки кросс-репо и любые same-repo блокируют merge (park).
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publish import run as publish_run  # noqa: E402
from scripts.common import PROGRESS_MARKER, GitHubError, HarnessError  # noqa: E402
from scripts.deps import DONE_LABEL, DepRef, DepStatus  # noqa: E402

CORE = "o/core"
BOT = "free-autonomy-harness-bot[bot]"


def progress_comment(payload: dict, comment_id: int = 5) -> dict:
    return {
        "id": comment_id,
        "user": {"login": BOT},
        "body": f"## Harness: что происходит\n\n{PROGRESS_MARKER}\n```json\n"
        + json.dumps(payload)
        + "\n```\n",
    }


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


def root_issue(body: str = "Depends-on: #5", number: int = 9) -> dict:
    return {
        "number": number,
        "title": "[sandbox] test",
        "labels": [{"name": "harness:active"}, {"name": "target:sandbox"}],
        "body": body,
    }


ENV = {
    "ISSUE_REPO": CORE,
    "TARGET_REPO": "free-autonomy-harness/harness-sandbox",
    "TARGET_TOKEN": "target-token",
    "CORE_TOKEN": "core-token",
}

MANIFEST = {"repo": "free-autonomy-harness/harness-sandbox", "branch": "main"}


class ParkForDependenciesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.core = mock.Mock()
        self.status = DepStatus(state="pending", pending=[DepRef(CORE, 5)])

    def park(self, **kwargs) -> int:
        with mock.patch.object(publish_run, "upsert_progress") as self.progress:
            result = publish_run.park_for_dependencies(
                self.core, CORE, 9, self.status, **kwargs
            )
        self.progress_mock = self.progress
        return result

    def test_publish_label_first_then_queue_labels_removed(self) -> None:
        events: list[tuple[str, str]] = []
        self.core.add_labels.side_effect = lambda repo, issue, labels: events.append(
            ("add", labels[0])
        )
        self.core.remove_label.side_effect = lambda repo, issue, label: events.append(
            ("remove", label)
        )
        self.assertEqual(self.park(), 0)
        # R1=b: publish ставится первым, active снимается последним.
        self.assertEqual(events[0], ("add", "harness:publish"))
        removed = [label for kind, label in events if kind == "remove"]
        self.assertEqual(
            set(removed), {"harness:task", "harness:continue", "harness:active"}
        )
        self.assertEqual(removed[-1], "harness:active")
        self.assertNotIn("harness:publish", removed)

    def test_dry_run_label_is_preserved(self) -> None:
        # R2=a: dry-run переживает парковку, resume восстановит его и не
        # сделает forced merge.
        self.assertEqual(self.park(), 0)
        removed = [call.args[2] for call in self.core.remove_label.call_args_list]
        self.assertNotIn("harness:dry-run", removed)
        self.core.add_labels.assert_called_once_with(CORE, 9, ["harness:publish"])

    def test_progress_shows_parked_state(self) -> None:
        self.assertEqual(self.park(), 0)
        kwargs = self.progress_mock.call_args.kwargs
        self.assertEqual(kwargs["merge"]["state"], "pending")
        self.assertIn("Depends-on не выполнены", kwargs["merge"]["detail"])
        self.assertEqual(kwargs["done"]["state"], "running")
        self.assertIn("harness:publish", kwargs["done"]["detail"])

    def test_progress_write_preserves_terminal_give_up(self) -> None:
        # Гонка: give-up успел записать done=give-up между live-проверкой
        # вызывающего и парковкой. Park не перезаписывает терминал и не
        # возвращает issue в очередь лейблом harness:publish.
        self.core.issue_comments.return_value = [
            progress_comment({"done": {"state": "give-up", "detail": "причина"}})
        ]
        with mock.patch.dict(os.environ, {"HARNESS_BOT_LOGIN": BOT}, clear=False):
            result = publish_run.park_for_dependencies(
                self.core, CORE, 9, self.status
            )
        self.assertEqual(result, 0)
        self.core.update_comment.assert_not_called()
        self.core.add_labels.assert_not_called()
        self.core.comment.assert_not_called()

    def test_progress_write_requests_terminal_preservation(self) -> None:
        self.assertEqual(self.park(), 0)
        self.assertTrue(self.progress_mock.call_args.kwargs.get("preserve_terminal"))

    def test_not_parked_when_progress_was_not_written(self) -> None:
        with mock.patch.object(publish_run, "upsert_progress", return_value=False):
            result = publish_run.park_for_dependencies(
                self.core, CORE, 9, self.status
            )
        self.assertEqual(result, 0)
        self.core.add_labels.assert_not_called()
        self.core.comment.assert_not_called()

    def test_non_terminal_progress_still_parks(self) -> None:
        self.core.issue_comments.return_value = [
            progress_comment({"done": {"state": "running", "detail": "идёт"}})
        ]
        with mock.patch.dict(os.environ, {"HARNESS_BOT_LOGIN": BOT}, clear=False):
            result = publish_run.park_for_dependencies(
                self.core, CORE, 9, self.status
            )
        self.assertEqual(result, 0)
        self.core.update_comment.assert_called_once()
        self.core.add_labels.assert_called_once_with(CORE, 9, ["harness:publish"])

    def test_comment_mentions_dependencies_and_run_url(self) -> None:
        self.assertEqual(self.park(run_url="https://run.example/1"), 0)
        body = self.core.comment.call_args.args[2]
        self.assertIn("ожидаются: o/core#5", body)
        self.assertIn("PR не закрыт, ветка не удалена", body)
        self.assertIn("Run: https://run.example/1", body)

    def test_is_not_a_failure(self) -> None:
        with mock.patch.object(publish_run, "record_failure") as failure:
            self.assertEqual(self.park(), 0)
        failure.assert_not_called()
        self.core.close_issue.assert_not_called()

    def test_api_error_does_not_raise_or_record_failure(self) -> None:
        self.core.add_labels.side_effect = HarnessError("boom")
        with mock.patch.object(publish_run, "record_failure") as failure:
            self.assertEqual(self.park(), 0)
        failure.assert_not_called()
        self.core.comment.assert_not_called()

    def test_invalid_status_parks_too(self) -> None:
        self.status = DepStatus(state="invalid", invalid=["bad ref"])
        self.assertEqual(self.park(), 0)
        self.core.add_labels.assert_called_once_with(CORE, 9, ["harness:publish"])


class PublishEarlyGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.core = mock.Mock()
        self.target = mock.Mock()
        self.args = SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=9, run_id="123"
        )

    def run_publish(self, get_issue, env_extra: dict | None = None) -> int:
        env = {**ENV, **(env_extra or {})}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(
                publish_run, "GitHub", side_effect=[self.core, self.target]
            ),
            mock.patch.object(publish_run, "load_target", return_value=MANIFEST),
            mock.patch.object(publish_run, "upsert_progress") as self.progress,
            mock.patch.object(publish_run, "load_meta") as self.load_meta,
        ):
            self.core.get_issue.side_effect = get_issue
            code = publish_run.publish(self.args)
        self.load_meta = self.load_meta
        return code

    def test_pending_parks_before_artifact_and_pr(self) -> None:
        def get_issue(repo: str, number: int):
            if number == 9:
                return root_issue()
            return issue_payload(5)

        code = self.run_publish(
            get_issue, {"PUBLISH_RUN_URL": "https://run.example/9"}
        )
        self.assertEqual(code, 0)
        self.load_meta.assert_not_called()
        self.assertEqual(self.target.mock_calls, [])
        self.core.add_labels.assert_called_once_with(CORE, 9, ["harness:publish"])
        body = self.core.comment.call_args.args[2]
        self.assertIn("Run: https://run.example/9", body)

    def test_same_repo_api_error_parks_fail_closed(self) -> None:
        def get_issue(repo: str, number: int):
            if number == 9:
                return root_issue()
            raise GitHubError(502, "boom", "url")

        self.assertEqual(self.run_publish(get_issue), 0)
        self.core.add_labels.assert_called_once_with(CORE, 9, ["harness:publish"])

    def test_cross_repo_404_api_error_is_tolerated(self) -> None:
        def get_issue(repo: str, number: int):
            if number == 9:
                return root_issue("Depends-on: o/other#5")
            raise GitHubError(404, "no access", "url")

        with mock.patch.object(publish_run, "record_failure", return_value=0) as failure:
            code = self.run_publish(get_issue)
        self.assertEqual(code, 0)
        self.core.add_labels.assert_not_called()
        failure.assert_called_once()

    def test_cross_repo_500_api_error_parks_fail_closed(self) -> None:
        # P1 core-audit5: 500 по кросс-репо зависимости не должен пропускать
        # publish дальше (merge при недоказанной зависимости запрещён).
        def get_issue(repo: str, number: int):
            if number == 9:
                return root_issue("Depends-on: o/other#5")
            raise GitHubError(500, "boom", "url")

        with mock.patch.object(publish_run, "load_meta") as load_meta:
            code = self.run_publish(get_issue)
        self.assertEqual(code, 0)
        load_meta.assert_not_called()
        self.core.add_labels.assert_called_once_with(CORE, 9, ["harness:publish"])
        body = self.core.comment.call_args.args[2]
        self.assertIn("o/other#5", body)
        self.assertIn("500", body)


class PublishLateGateTest(unittest.TestCase):
    """Поздний gate перепроверяет зависимости перед merge (fail-closed)."""

    def run_publish(self, get_issue, *, mark_before_late=None):
        """Прогон publish с замоканным внешним контуром до позднего gate.

        ``mark_before_late`` вызывается из мока ``collect_premerge_inputs``
        (непосредственно перед поздним Depends-on gate). Возвращает
        ``(core, merge, success, failure)``.
        """
        core = mock.Mock()
        # D4 progress-gate читает bot-комментарии issue до позднего gate:
        # пустой список = отчёта нет, а Mock вместо списка был бы fail-closed.
        core.issue_comments.return_value = []
        target = mock.Mock()
        verify = mock.Mock()
        target.get.return_value = {"status": "behind"}
        core.get_issue.side_effect = get_issue
        args = SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=9, run_id="123"
        )
        env = {
            **ENV,
            "VERIFY_REPO": "o/verify",
            "VERIFY_TOKEN": "verify-token",
        }

        def collect_premerge_inputs(*_args, **_kwargs):
            if mark_before_late is not None:
                mark_before_late()
            return {"head_sha": "b" * 40}

        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            stack.enter_context(
                mock.patch.object(publish_run, "GitHub", side_effect=[core, target, verify])
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_meta",
                    return_value={"base_sha": "a" * 40, "route": "test"},
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "validate_meta"))
            stack.enter_context(
                mock.patch.object(publish_run, "load_patch", return_value=Path("patch.diff"))
            )
            stack.enter_context(mock.patch.object(publish_run, "load_target", return_value=MANIFEST))
            stack.enter_context(mock.patch.object(publish_run, "clone_target"))
            stack.enter_context(mock.patch.object(publish_run, "apply_patch"))
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "take_state",
                    return_value={"iteration": 2, "finished": True, "plan": []},
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "has_staged_changes", return_value=False)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "verify_in_copy", return_value={"ok": True, "checks": []}
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "find_open_pr", return_value=None)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "create_pr",
                    return_value={
                        "number": 11,
                        "html_url": "https://github.com/o/t/pull/11",
                    },
                )
            )
            pr = {"number": 11, "html_url": "https://github.com/o/t/pull/11"}
            stack.enter_context(
                mock.patch.object(
                    publish_run, "ensure_base_updated", return_value=("b" * 40, pr)
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "set_status"))
            stack.enter_context(
                mock.patch.object(publish_run, "assert_pr_head", return_value=pr)
            )
            # main: head сдвинулся при ensure_base_updated -> повторный
            # guard/verify на новом head (реальный git здесь не поднимаем).
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "recheck_updated_head",
                    return_value=(
                        {"ok": True, "files": [], "violations": []},
                        {"ok": True, "checks": []},
                    ),
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "select_review_mode", return_value="kernel"
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "dispatch_and_wait_meta_review",
                    return_value={"id": "88"},
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "wait_for_checks", return_value=(True, "ok"))
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "fetch_pull_changed_files", return_value=["src/App.tsx"]
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "collect_premerge_inputs",
                    side_effect=collect_premerge_inputs,
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "premerge_gate", return_value=(True, []))
            )
            merge = stack.enter_context(
                mock.patch.object(publish_run, "merge_pr", return_value={"sha": "c" * 40})
            )
            stack.enter_context(
                mock.patch.object(publish_run, "wait_for_ref", return_value=True)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "post_merge_verify", return_value={"ok": True, "checks": []}
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "run_deployment_gate"))
            stack.enter_context(
                mock.patch.object(publish_run, "changed_files", return_value=["src/App.tsx"])
            )
            success = stack.enter_context(
                mock.patch.object(publish_run, "record_success")
            )
            stack.enter_context(mock.patch.object(publish_run, "post_state"))
            stack.enter_context(mock.patch.object(publish_run, "upsert_progress"))
            failure = stack.enter_context(
                mock.patch.object(publish_run, "record_failure", return_value=0)
            )
            self.assertEqual(publish_run.publish(args), 0)
        return core, merge, success, failure

    def test_dependency_reopened_before_merge_parks(self) -> None:
        dep_calls = {"n": 0}

        def get_issue(repo: str, number: int):
            if number == 9:
                return root_issue()
            dep_calls["n"] += 1
            if dep_calls["n"] == 1:
                return done_payload(5)  # ранний gate: зависимость выполнена
            return issue_payload(5)  # поздний gate: снова открыта

        core, merge, success, failure = self.run_publish(get_issue)
        merge.assert_not_called()
        success.assert_not_called()
        failure.assert_not_called()
        self.assertEqual(dep_calls["n"], 2)  # кэш сброшен перед поздним gate
        core.add_labels.assert_any_call(CORE, 9, ["harness:publish"])
        core.close_issue.assert_not_called()

    def test_get_issue_error_at_late_gate_parks_fail_closed(self) -> None:
        phase = {"late": False}

        def get_issue(repo: str, number: int):
            if number == 9:
                if phase["late"]:
                    raise GitHubError(502, "boom", "url")
                return root_issue()
            return done_payload(5)

        core, merge, success, failure = self.run_publish(
            get_issue, mark_before_late=lambda: phase.__setitem__("late", True)
        )
        merge.assert_not_called()
        success.assert_not_called()
        failure.assert_not_called()
        core.add_labels.assert_any_call(CORE, 9, ["harness:publish"])
        body = core.comment.call_args.args[2]
        self.assertIn("не удалось перечитать issue #9", body)
        self.assertIn("GitHubError", body)

    def test_cross_repo_500_at_late_gate_parks_before_merge(self) -> None:
        # P1 core-audit5: ошибка API по кросс-репо зависимости между ранним
        # и поздним gate не должна пропустить merge (недоказанная зависимость).
        phase = {"late": False}

        def get_issue(repo: str, number: int):
            if number == 9:
                return root_issue("Depends-on: o/other#5")
            if phase["late"]:
                raise GitHubError(500, "boom", "url")
            raise GitHubError(404, "no access", "url")

        core, merge, success, failure = self.run_publish(
            get_issue, mark_before_late=lambda: phase.__setitem__("late", True)
        )
        merge.assert_not_called()
        success.assert_not_called()
        failure.assert_not_called()
        core.add_labels.assert_any_call(CORE, 9, ["harness:publish"])
        body = core.comment.call_args.args[2]
        self.assertIn("o/other#5", body)
        self.assertIn("500", body)

    def test_null_body_at_late_gate_is_empty_body_not_error(self) -> None:
        # GitHub отдаёт body=None для issue с пустым телом. Если считать это
        # ошибкой чтения, park -> resume -> park зацикливает publish.
        phase = {"late": False}

        def get_issue(repo: str, number: int):
            if number == 9:
                payload = root_issue()
                if phase["late"]:
                    payload["body"] = None
                return payload
            return done_payload(5)

        core, merge, success, failure = self.run_publish(
            get_issue, mark_before_late=lambda: phase.__setitem__("late", True)
        )
        merge.assert_called_once()
        success.assert_called_once()
        failure.assert_not_called()
        core.add_labels.assert_not_called()
        core.close_issue.assert_not_called()

    def test_unreadable_body_at_late_gate_parks_fail_closed(self) -> None:
        for mutate in ("body_missing", "body_not_str"):
            with self.subTest(mutate=mutate):
                phase = {"late": False}

                def get_issue(repo: str, number: int):
                    if number == 9:
                        payload = root_issue()
                        if phase["late"]:
                            if mutate == "body_missing":
                                payload.pop("body", None)
                            else:
                                payload["body"] = {"text": "Depends-on: #5"}
                        return payload
                    return done_payload(5)

                core, merge, success, failure = self.run_publish(
                    get_issue,
                    mark_before_late=lambda: phase.__setitem__("late", True),
                )
                merge.assert_not_called()
                success.assert_not_called()
                failure.assert_not_called()
                core.add_labels.assert_any_call(CORE, 9, ["harness:publish"])


if __name__ == "__main__":
    unittest.main()
