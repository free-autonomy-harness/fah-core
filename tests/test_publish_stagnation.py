"""Стоп-гард publish: стагнация итераций и core-счётчик итераций.

Дедлок issue #65: Done when требует live-проверку после деплоя, а деплой —
после merge, merge — только при finished=true. Агент крутит ре-верификации без
изменений кода, publish каждый раз ставил harness:continue и диспатчил новую
итерацию. Здесь проверяется, что две пустые итерации подряд (verify зелёный,
finished=false) переводят issue в терминальный harness:give-up без dispatch,
а номер итерации считает core по опубликованному state, а не по самоотчёту
модели.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from publish import run as publish_run
from scripts.common import normalize_state, state_comment

ISSUE_REPO = "o/core"
TARGET_REPO = "free-autonomy-harness/harness-sandbox"


def state_comment_of(state: dict, *, login: str = "free-autonomy-harness-bot[bot]") -> dict:
    return {"user": {"login": login}, "body": state_comment(state)}


class StagnationTest(unittest.TestCase):
    def _run(
        self,
        *,
        previous: dict | None,
        state: dict,
        has_changes: bool,
        target: mock.Mock | None = None,
    ) -> tuple[int, mock.Mock, mock.Mock]:
        core = mock.Mock()
        target = target or mock.Mock()
        target.get_pull.return_value = {
            "number": 7,
            "state": "open",
            "mergeable_state": "clean",
            "head": {"sha": "b" * 40, "ref": "harness/issue-9-continue"},
        }
        core.default_branch.return_value = "main"
        core.get_issue.return_value = {
            "number": 9,
            "title": "[sandbox] test",
            "body": "## Done when\n- [ ] deploy and live check\n",
            "labels": [{"name": "harness:active"}, {"name": "target:sandbox"}],
        }
        core.issue_comments.return_value = (
            [state_comment_of(previous)] if previous is not None else []
        )
        args = SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=9, run_id="123"
        )
        env = {
            "ISSUE_REPO": ISSUE_REPO,
            "TARGET_REPO": TARGET_REPO,
            "TARGET_TOKEN": "target-token",
            "CORE_TOKEN": "core-token",
        }
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            args.artifact_dir = tmp
            patch = Path(tmp) / "patch.diff"
            patch.write_text("diff --git a/x b/x\n", encoding="utf-8")
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            stack.enter_context(
                mock.patch.object(publish_run, "GitHub", side_effect=[core, target])
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_meta",
                    return_value={"base_sha": "a" * 40, "route": "test", "model": "m"},
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "validate_meta"))
            stack.enter_context(
                mock.patch.object(publish_run, "load_patch", return_value=patch)
            )
            stack.enter_context(mock.patch.object(publish_run, "clone_target"))
            stack.enter_context(mock.patch.object(publish_run, "apply_patch"))
            stack.enter_context(
                mock.patch.object(publish_run, "take_state", return_value=state)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "has_staged_changes", return_value=has_changes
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
                mock.patch.object(publish_run, "find_open_pr", return_value=None)
            )
            stack.enter_context(mock.patch.object(publish_run, "commit_all"))
            stack.enter_context(
                mock.patch.object(publish_run, "head_sha", return_value="b" * 40)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "push_branch", return_value="b" * 40)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "create_pr",
                    return_value={
                        "number": 7,
                        "html_url": "https://example.invalid/pr/7",
                        "head": {"sha": "b" * 40},
                    },
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "set_status"))
            stack.enter_context(mock.patch.object(publish_run, "reset_failures"))
            stack.enter_context(
                mock.patch.object(publish_run, "pr_changed_files", return_value=[])
            )
            post_state = stack.enter_context(
                mock.patch.object(publish_run, "post_state")
            )
            stack.enter_context(mock.patch.object(publish_run, "upsert_progress"))
            rc = publish_run.publish(args)
        return rc, core, post_state

    def test_second_nochange_iteration_gives_up_without_dispatch(self) -> None:
        previous = {
            "iteration": 5,
            "finished": False,
            "nochange_streak": 1,
            "run_id": "prev-run",
            "next": "live-проверка на проде после деплоя",
        }
        rc, core, post_state = self._run(
            previous=previous,
            state={"iteration": 1, "finished": False, "plan": ["проверить прод"]},
            has_changes=False,
        )

        self.assertEqual(rc, 0)
        # Issue не закрыт и не помечен failed: внешний пункт решает оператор.
        core.close_issue.assert_not_called()
        core.add_labels.assert_any_call(ISSUE_REPO, 9, ["harness:give-up"])
        self.assertFalse(
            any(
                call.args[2] == ["harness:blocked"]
                for call in core.add_labels.call_args_list
            ),
            "give-up не должен подменяться старым blocked",
        )
        self.assertFalse(
            any(
                call.args[2] == ["harness:continue"]
                for call in core.add_labels.call_args_list
            ),
            "стагнация не должна ставить harness:continue",
        )
        core.dispatch_workflow.assert_not_called()
        body = core.comment.call_args.args[2]
        self.assertIn("Код не менялся 2 итерации подряд", body)
        self.assertIn("live-проверка на проде после деплоя", body)

        # Core-счётчик: в state модели iteration=1, но опубликовано 5+1=6.
        args, kwargs = post_state.call_args
        self.assertEqual(args[4], 6)
        self.assertEqual(args[3]["nochange_streak"], 2)
        self.assertIn("stagnation", kwargs["verify"])

    def test_first_nochange_iteration_still_continues(self) -> None:
        # Старый state без nochange_streak (совместимость) => первая пустая
        # итерация легальна: продолжаем и записываем streak=1.
        previous = {
            "iteration": 2,
            "finished": False,
            "run_id": "prev-run",
        }
        rc, core, post_state = self._run(
            previous=previous,
            state={"iteration": 1, "finished": False, "plan": ["проверить"]},
            has_changes=False,
        )

        self.assertEqual(rc, 0)
        core.dispatch_workflow.assert_called_once_with(
            ISSUE_REPO, "dispatch.yml", "main", {}
        )
        core.add_labels.assert_any_call(ISSUE_REPO, 9, ["harness:continue"])
        self.assertFalse(
            any(
                call.args[2] == ["harness:blocked"]
                for call in core.add_labels.call_args_list
            )
        )
        args, _ = post_state.call_args
        self.assertEqual(args[4], 3)
        self.assertEqual(args[3]["nochange_streak"], 1)

    def test_code_change_resets_streak_and_continues(self) -> None:
        previous = {
            "iteration": 3,
            "finished": False,
            "nochange_streak": 1,
            "run_id": "prev-run",
        }
        rc, core, post_state = self._run(
            previous=previous,
            state={"iteration": 1, "finished": False, "plan": ["починить код"]},
            has_changes=True,
        )

        self.assertEqual(rc, 0)
        core.dispatch_workflow.assert_called_once_with(
            ISSUE_REPO, "dispatch.yml", "main", {}
        )
        self.assertFalse(
            any(
                call.args[2] == ["harness:blocked"]
                for call in core.add_labels.call_args_list
            )
        )
        # Прогресс кода сбрасывает серию пустых итераций.
        args, _ = post_state.call_args
        self.assertEqual(args[3]["nochange_streak"], 0)
        self.assertEqual(args[4], 4)


class IterationCounterTest(unittest.TestCase):
    def test_core_increments_previous_published_iteration(self) -> None:
        # Модель пишет iteration=1 в каждом state — core не должен верить.
        state, warnings = normalize_state(
            {"iteration": 1, "finished": False}, previous_iteration=4
        )
        self.assertEqual(state["iteration"], 5)
        self.assertEqual(warnings, [])

    def test_old_call_without_previous_keeps_model_iteration(self) -> None:
        state, _ = normalize_state({"iteration": "2.0"})
        self.assertEqual(state["iteration"], 2)

    def test_dispatch_seed_is_not_a_finished_iteration(self) -> None:
        seed = {"iteration": 1, "finished": False, "plan": []}
        self.assertEqual(publish_run.previous_iteration_of(seed), 0)
        published = {"iteration": 1, "finished": False, "run_id": "run-1"}
        self.assertEqual(publish_run.previous_iteration_of(published), 1)
        self.assertIsNone(publish_run.previous_iteration_of(None))


class IntOrInfinityTest(unittest.TestCase):
    """Infinity/NaN из внешнего JSON: int() бросает OverflowError, не ValueError."""

    def test_int_or_falls_back_on_non_finite(self) -> None:
        for value in (float("inf"), float("-inf"), float("nan")):
            self.assertEqual(publish_run._int_or(value, 7), 7, value)

    def test_previous_iteration_of_infinite_is_zero(self) -> None:
        self.assertEqual(
            publish_run.previous_iteration_of({"iteration": float("inf")}), 0
        )

    def test_previous_nochange_streak_infinite_is_zero(self) -> None:
        self.assertEqual(
            publish_run.previous_nochange_streak({"nochange_streak": float("inf")}),
            0,
        )

    def test_state_iteration_non_finite_and_zero_are_first(self) -> None:
        # Прежнее int(x or 1): 0 и False тоже первая итерация, мусор/Infinity — 1.
        for value in (0, False, float("inf"), float("nan"), "мусор"):
            self.assertEqual(publish_run.state_iteration({"iteration": value}), 1, value)
        self.assertEqual(publish_run.state_iteration({"iteration": 3}), 3)

    def test_subagents_calls_count_non_finite_is_zero(self) -> None:
        for value in (float("inf"), float("nan")):
            self.assertEqual(
                publish_run.subagents_calls_count({"calls": value}), 0, value
            )
        self.assertEqual(publish_run.subagents_calls_count({"calls": 3}), 3)
        self.assertEqual(publish_run.subagents_calls_count("мусор"), 0)


if __name__ == "__main__":
    unittest.main()
