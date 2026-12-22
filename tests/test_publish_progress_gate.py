"""D4: publish не мержит при противоречивом progress/state.

Валидатор ``progress_check`` раньше только комментировал противоречия из
health. Теперь publish перед kernel-dispatch/merge собирает блокеры по
живым комментариям issue и останавливается с явной причиной; PR и ветка
сохраняются (``keep_pr``), потому что чинить нужно отчёт, а не терять
накопленную работу.
"""
from __future__ import annotations

import os
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import mock

from publish import run as publish_run
from scripts.common import HarnessError, render_progress, state_comment

BOT = "free-autonomy-harness-bot[bot]"


def bot_comment(body: str, comment_id: int = 1) -> dict:
    return {"id": comment_id, "body": body, "user": {"login": BOT}}


class MergeProgressBlockersTest(unittest.TestCase):
    """Сбор блокеров из живых комментариев issue (без новых GET внутри)."""

    def api(self, comments):
        api = mock.Mock()
        api.issue_comments.return_value = comments
        return api

    def test_failed_stage_with_finished_is_blocker(self):
        comments = [
            bot_comment(render_progress({"merge": {"state": "failed"}}), 1),
            bot_comment(state_comment({"iteration": 2, "finished": True}), 2),
        ]
        blockers = publish_run.merge_progress_blockers(self.api(comments), "o/core", 9)
        self.assertEqual(len(blockers), 1)
        self.assertIn("Merge", blockers[0])

    def test_normal_final_progress_has_no_blockers(self):
        comments = [
            bot_comment(
                render_progress(
                    {"pr": {"state": "done"}, "merge": {"state": "pending"}}
                ),
                1,
            ),
            bot_comment(state_comment({"iteration": 2, "finished": True}), 2),
        ]
        self.assertEqual(
            publish_run.merge_progress_blockers(self.api(comments), "o/core", 9), []
        )

    def test_api_error_is_not_swallowed(self):
        """«Не смогли проверить» не равно «противоречий нет» (fail-closed).

        Ошибка чтения оборачивается в ProgressContradictionError: publish
        сохранит PR и ветку (keep_pr), а не удалит накопленную работу.
        """
        api = mock.Mock()
        api.issue_comments.side_effect = HarnessError("network down")
        with self.assertRaises(publish_run.ProgressContradictionError) as caught:
            publish_run.merge_progress_blockers(api, "o/core", 9)
        self.assertIn("network down", str(caught.exception))

    def test_malformed_comments_response_is_fail_closed(self):
        """Не-список вместо комментариев блокирует merge, а не считается чистотой."""
        api = mock.Mock()
        api.issue_comments.return_value = {"message": "unexpected"}
        with self.assertRaises(publish_run.ProgressContradictionError):
            publish_run.merge_progress_blockers(api, "o/core", 9)

    def test_infinite_counters_are_blocker_not_crash(self):
        """Infinity в state JSON: блокер, а не OverflowError из int()."""
        comments = [
            bot_comment(
                state_comment(
                    {
                        "iteration": 2,
                        "finished": True,
                        "subagents": {"calls": float("inf"), "failed": 1},
                    }
                ),
                1,
            ),
        ]
        blockers = publish_run.merge_progress_blockers(self.api(comments), "o/core", 9)
        self.assertEqual(len(blockers), 1)
        self.assertIn("calls=inf", blockers[0])


class PublishMergeGateTest(unittest.TestCase):
    """Сквозная проверка: блокер останавливает publish до merge_pr."""

    def run_publish(self, *, comments=None, comments_error=None, labels=None):
        core = mock.Mock()
        target = mock.Mock()
        core.get_issue.return_value = {
            "number": 9,
            "title": "[sandbox] test",
            # Поздний Depends-on gate (T45) перечитывает тело issue: пустое
            # тело = зависимостей нет, а не ошибка API.
            "body": "",
            "labels": [
                {"name": name}
                for name in (labels or ["harness:active", "target:sandbox"])
            ],
        }
        core.issue_comments.return_value = comments if comments is not None else []
        if comments_error is not None:
            core.issue_comments.side_effect = comments_error
        core.get_variable.return_value = "0"
        args = SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=9, run_id="123"
        )
        env = {
            "ISSUE_REPO": "o/core",
            "TARGET_REPO": "free-autonomy-harness/harness-sandbox",
            "TARGET_TOKEN": "target-token",
            "CORE_TOKEN": "core-token",
        }
        pr = {
            "number": 11,
            "html_url": "https://github.com/o/t/pull/11",
            "state": "open",
            "head": {"sha": "b" * 40, "ref": "harness/issue-9-123"},
        }
        target.get_pull.return_value = pr
        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            stack.enter_context(
                mock.patch.object(publish_run, "GitHub", side_effect=[core, target])
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_meta",
                    return_value={"base_sha": "a" * 40, "route": "test"},
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "validate_meta"))
            patch_file = mock.Mock()
            patch_file.stat.return_value.st_size = 12
            stack.enter_context(
                mock.patch.object(publish_run, "load_patch", return_value=patch_file)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_target",
                    return_value={
                        "repo": "free-autonomy-harness/harness-sandbox",
                        "branch": "main",
                        "alias": "sandbox",
                        "require_external_verify": False,
                        "require_native_ci": False,
                    },
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "clone_target"))
            stack.enter_context(mock.patch.object(publish_run, "apply_patch"))
            stack.enter_context(
                mock.patch.object(publish_run, "take_state", return_value=None)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "verify_in_copy",
                    return_value={"ok": True, "checks": []},
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "load_rules", return_value={})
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
                mock.patch.object(publish_run, "create_pr", return_value=pr)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "ensure_base_updated", return_value=("b" * 40, pr)
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "set_status"))
            stack.enter_context(
                mock.patch.object(
                    publish_run, "changed_files", return_value=["src/App.tsx"]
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
                mock.patch.object(
                    publish_run,
                    "fetch_pull_changed_files",
                    return_value=["src/App.tsx"],
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "collect_premerge_inputs",
                    return_value={"head_sha": "b" * 40},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "premerge_gate", return_value=(True, [])
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "wait_for_checks", return_value=(True, "ok")
                )
            )
            merge_pr = stack.enter_context(
                mock.patch.object(
                    publish_run, "merge_pr", return_value={"sha": "c" * 40}
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "wait_for_ref", return_value=True)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "post_merge_verify",
                    return_value={"ok": True, "checks": []},
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "post_state"))
            stack.enter_context(mock.patch.object(publish_run, "upsert_progress"))
            success = stack.enter_context(
                mock.patch.object(publish_run, "record_success")
            )
            failure = stack.enter_context(
                mock.patch.object(publish_run, "record_failure", return_value=1)
            )
            result = publish_run.publish(args)
        return SimpleNamespace(
            result=result, merge_pr=merge_pr, success=success, failure=failure
        )

    def contradictory_comments(self):
        return [
            bot_comment(render_progress({"merge": {"state": "failed"}}), 1),
            bot_comment(state_comment({"iteration": 2, "finished": True}), 2),
        ]

    def clean_comments(self):
        return [
            bot_comment(
                render_progress({"pr": {"state": "done"}, "merge": {"state": "pending"}}),
                1,
            ),
            bot_comment(state_comment({"iteration": 2, "finished": True}), 2),
        ]

    def test_contradiction_blocks_merge_and_keeps_pr(self):
        out = self.run_publish(comments=self.contradictory_comments())
        self.assertEqual(out.result, 1)
        out.merge_pr.assert_not_called()
        out.success.assert_not_called()
        out.failure.assert_called_once()
        reason = out.failure.call_args.args[3]
        self.assertIn("merge запрещён", reason)
        self.assertIn("finished: true", reason)
        self.assertIn("Merge", reason)
        self.assertTrue(out.failure.call_args.kwargs.get("keep_pr"))

    def test_clean_progress_reaches_merge(self):
        out = self.run_publish(comments=self.clean_comments())
        self.assertEqual(out.result, 0)
        out.merge_pr.assert_called_once()
        out.failure.assert_not_called()

    def test_api_error_before_merge_keeps_pr(self):
        """Ошибка чтения комментариев: merge не идёт, но PR и ветка сохраняются."""
        out = self.run_publish(comments_error=HarnessError("network down"))
        self.assertEqual(out.result, 1)
        out.merge_pr.assert_not_called()
        out.failure.assert_called_once()
        self.assertIn("network down", out.failure.call_args.args[3])
        self.assertTrue(out.failure.call_args.kwargs.get("keep_pr"))

    def test_failed_label_from_issue_blocks_merge(self):
        """Лейблы issue доходят до гейта: harness:failed + finished: true = блокер."""
        out = self.run_publish(
            comments=[bot_comment(state_comment({"iteration": 2, "finished": True}), 1)],
            labels=["harness:active", "target:sandbox", "harness:failed"],
        )
        self.assertEqual(out.result, 1)
        out.merge_pr.assert_not_called()
        self.assertIn("harness:failed", out.failure.call_args.args[3])
        self.assertTrue(out.failure.call_args.kwargs.get("keep_pr"))

    def test_infinite_counters_block_merge_and_keep_pr(self):
        """Неконечные счётчики: отказ до merge с сохранением PR и ветки."""
        out = self.run_publish(
            comments=[
                bot_comment(
                    state_comment(
                        {
                            "iteration": 2,
                            "finished": True,
                            "subagents": {"calls": float("inf")},
                        }
                    ),
                    1,
                )
            ]
        )
        self.assertEqual(out.result, 1)
        out.merge_pr.assert_not_called()
        out.success.assert_not_called()
        out.failure.assert_called_once()
        self.assertIn("merge запрещён", out.failure.call_args.args[3])
        self.assertTrue(out.failure.call_args.kwargs.get("keep_pr"))


if __name__ == "__main__":
    unittest.main()
