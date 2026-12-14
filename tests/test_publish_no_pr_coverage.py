"""Регрессионные тесты ветки publish «state_only/finished/no-PR close».

Финальный комментарий закрытия issue без PR должен содержать видимое
evidence: отчёт агента из уже загруженного artifact («Что проверил агент»)
и информационный coverage-блок «Покрытие Done when» (эвристика, не gate).
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from publish import run as publish_run


ISSUE_BODY = (
    "## Описание\n\nПроверить production HTML/assets под base path.\n\n"
    "## Done when\n"
    "- [ ] запустить unit-тесты\n"
    "- [ ] сборка build\n"
)

CHECKS = [
    {"name": "unit", "command": "python3 -m unittest discover -s tests", "ok": True},
    {"name": "build", "command": "npm run build", "ok": True},
]

AGENT_TRANSCRIPT = (
    "Финальный отчёт: npm ci/build выполнены, production HTML отдаёт 200 "
    "без /src/main.tsx, JS/CSS 200 с корректными MIME и base path."
)


class NoPrCloseTest(unittest.TestCase):
    def _run(self, core: mock.Mock, issue_body: str, meta: dict, state: dict,
             checks: list | None = None, artifact_dir: str = "artifact") -> int:
        """Прогон publish по образцу state_only/finished/no-PR (test_flow)."""
        target = mock.Mock()
        target.get.return_value = {"status": "ahead"}
        core.get_issue.return_value = {
            "number": 9,
            "title": "[sandbox] test",
            "body": issue_body,
            "labels": [{"name": "harness:active"}, {"name": "target:sandbox"}],
        }
        args = SimpleNamespace(
            artifact_dir=artifact_dir, target="sandbox", issue=9, run_id="123"
        )
        env = {
            "ISSUE_REPO": "o/core",
            "TARGET_REPO": "free-autonomy-harness/harness-sandbox",
            "TARGET_TOKEN": "target-token",
            "CORE_TOKEN": "core-token",
            "VERIFY_REPO": "o/fah-verify",
            "VERIFY_TOKEN": "verify-token",
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(publish_run, "GitHub", side_effect=[core, target, mock.Mock()]),
            mock.patch.object(
                publish_run, "load_meta",
                return_value={"base_sha": "a" * 40, "route": "test", **meta},
            ),
            mock.patch.object(publish_run, "validate_meta"),
            mock.patch.object(publish_run, "load_patch", return_value=Path("patch.diff")),
            mock.patch.object(publish_run, "clone_target"),
            mock.patch.object(publish_run, "apply_patch"),
            mock.patch.object(publish_run, "take_state", return_value=state),
            mock.patch.object(publish_run, "has_staged_changes", return_value=False),
            mock.patch.object(
                publish_run, "verify_in_copy",
                return_value={"ok": True, "checks": CHECKS if checks is None else checks},
            ),
            mock.patch.object(publish_run, "find_open_pr", return_value=None),
            mock.patch.object(publish_run, "post_state"),
            mock.patch.object(publish_run, "upsert_progress"),
        ):
            return publish_run.publish(args)

    def _comment(self, core: mock.Mock) -> str:
        self.assertTrue(core.comment.called)
        return str(core.comment.call_args.args[2])

    def test_no_pr_close_has_agent_report_and_coverage_table(self) -> None:
        core = mock.Mock()
        meta = {"attempts": [
            {"kind": "route", "route": "glm-x", "exit": 0,
             "transcript": AGENT_TRANSCRIPT},
        ]}
        state = {"iteration": 1, "finished": True, "plan": [],
                 "summary": "Проверил production HTML/assets вручную через curl."}
        with tempfile.TemporaryDirectory() as tmp:
            rc = self._run(core, ISSUE_BODY, meta, state, artifact_dir=tmp)
        self.assertEqual(rc, 0)
        core.close_issue.assert_called_once_with("o/core", 9)
        core.add_labels.assert_any_call("o/core", 9, ["harness:done"])
        body = self._comment(core)
        # Evidence агента из meta/state попало в комментарий закрытия.
        self.assertIn("## Что проверил агент", body)
        self.assertIn(AGENT_TRANSCRIPT, body)
        self.assertIn("Проверил production HTML/assets вручную через curl.", body)
        self.assertIn("transcript route `glm-x`", body)
        # Coverage-блок с таблицей — информационный, критерии покрыты.
        self.assertIn("## Покрытие Done when", body)
        self.assertIn("| Пункт Done when |", body)
        self.assertIn("запустить unit-тесты", body)
        self.assertIn("покрыто", body)

    def test_no_pr_close_without_agent_report_says_so_honestly(self) -> None:
        core = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp:
            rc = self._run(
                core, ISSUE_BODY, meta={}, state={"iteration": 1, "finished": True},
                artifact_dir=tmp,
            )
        self.assertEqual(rc, 0)
        core.close_issue.assert_called_once_with("o/core", 9)
        body = self._comment(core)
        self.assertIn("## Что проверил агент", body)
        self.assertIn("Отчёт агента отсутствует", body)
        # Coverage по непустому Done when всё равно виден.
        self.assertIn("## Покрытие Done when", body)

    def test_no_pr_empty_done_when_keeps_old_close_behavior(self) -> None:
        core = mock.Mock()
        meta = {"attempts": [
            {"kind": "route", "route": "r", "exit": 0, "transcript": "report"},
        ]}
        rc = self._run(core, "Просто описание задачи без секций.", meta,
                       {"iteration": 1, "finished": True})
        self.assertEqual(rc, 0)
        core.close_issue.assert_called_once_with("o/core", 9)
        core.add_labels.assert_any_call("o/core", 9, ["harness:done"])
        body = self._comment(core)
        self.assertIn("## Что проверил агент", body)
        self.assertIn("report", body)
        # Критериев нет — coverage-блок не добавляется (старое поведение).
        self.assertNotIn("## Покрытие Done when", body)

    def test_no_pr_coverage_error_is_fail_soft(self) -> None:
        core = mock.Mock()
        meta = {"attempts": [
            {"kind": "route", "route": "r", "exit": 0, "transcript": "report"},
        ]}
        with mock.patch.object(
            publish_run, "build_coverage", side_effect=RuntimeError("boom")
        ):
            rc = self._run(core, ISSUE_BODY, meta, {"iteration": 1, "finished": True})
        # Publish не упал, закрытие без PR сохранилось.
        self.assertEqual(rc, 0)
        core.close_issue.assert_called_once_with("o/core", 9)
        body = self._comment(core)
        self.assertIn("Не удалось построить coverage", body)
        self.assertIn("boom", body)
        self.assertIn("## Что проверил агент", body)

    def test_agent_report_is_truncated(self) -> None:
        core = mock.Mock()
        long_transcript = "x" * 5000
        meta = {"attempts": [
            {"kind": "route", "route": "r", "exit": 0, "transcript": long_transcript},
        ]}
        rc = self._run(core, ISSUE_BODY, meta, {"iteration": 1, "finished": True})
        self.assertEqual(rc, 0)
        body = self._comment(core)
        self.assertIn("обрезано до 4000 символов", body)
        self.assertIn("… (обрезано)", body)
        self.assertNotIn(long_transcript, body)


if __name__ == "__main__":
    unittest.main()
