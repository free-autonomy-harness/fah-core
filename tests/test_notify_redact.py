"""scripts/notify.py: raw stderr и progress-detail не должны светить секреты.

Публичный progress-комментарий issue и логи Actions видит любой читатель
репозитория, поэтому любая ошибка API (текст исключения HarnessError может
содержать токен из ответа/запроса — `ghp_...` — или значение env-секрета)
проходит через redact_text до print и до upsert_progress.
"""
from __future__ import annotations

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import notify  # noqa: E402
from scripts.common import GIVE_UP_LABEL, HarnessError  # noqa: E402

BOT = "free-autonomy-harness-bot[bot]"
# 20+ символов после ghp_: паттерн redact_secret_values.
GHP = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
ENV_SECRET = "envsecretvalue1234567890"


def make_issue(labels: list[str] | None = None) -> dict:
    return {"number": 9, "labels": [{"name": n} for n in (labels or [])]}


class NotifyRedactTest(unittest.TestCase):
    ARGS = [
        "--repo", "o/core",
        "--target", "sandbox",
        "--issue", "9",
        "--run-id", "123",
        "--work-repo", "o/work",
    ]

    def _run(self, api: mock.Mock) -> tuple[int, str, str]:
        api.issue_comments.return_value = []
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(notify, "GitHub", return_value=api):
            with redirect_stdout(out), redirect_stderr(err):
                code = notify.main(self.ARGS)
        return code, out.getvalue(), err.getvalue()

    def test_default_branch_error_redacts_token_on_stderr(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = make_issue()
        api.default_branch.side_effect = HarnessError(f"GitHub API 403: {GHP}")

        code, _out, err = self._run(api)

        self.assertEqual(code, 1)
        self.assertIn("cannot resolve default branch for publish", err)
        self.assertIn("***", err)
        self.assertNotIn(GHP, err)
        api.dispatch_workflow.assert_not_called()

    def test_default_branch_error_redacts_env_secret_on_stderr(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = make_issue()
        api.default_branch.side_effect = HarnessError(f"403 token={ENV_SECRET}")
        with mock.patch.dict(os.environ, {"GH_TOKEN": ENV_SECRET}, clear=False):
            code, _out, err = self._run(api)

        self.assertEqual(code, 1)
        self.assertNotIn(ENV_SECRET, err)
        self.assertIn("***", err)

    def test_live_read_error_redacts_token_on_stderr(self) -> None:
        api = mock.Mock()
        api.get_issue.side_effect = HarnessError(f"GitHub API 403: {GHP}")

        code, _out, err = self._run(api)

        self.assertEqual(code, 1)
        self.assertIn("cannot verify give-up state", err)
        self.assertNotIn(GHP, err)
        self.assertIn("***", err)

    def test_dispatch_failure_progress_detail_and_stderr_redacted(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = make_issue(["harness:active"])
        api.default_branch.return_value = "main"
        api.dispatch_workflow.side_effect = HarnessError(f"GH 422: {GHP}")
        api.issue_comments.return_value = []

        with mock.patch.dict(os.environ, {"HARNESS_BOT_LOGIN": BOT}, clear=False):
            code, _out, err = self._run(api)

        self.assertEqual(code, 1)
        self.assertNotIn(GHP, err)
        self.assertIn("***", err)
        bodies = [c.args[-1] for c in api.comment.call_args_list]
        bodies += [c.args[-1] for c in api.update_comment.call_args_list]
        self.assertTrue(bodies, "progress comment должен быть записан")
        leaked = [b for b in bodies if GHP in b]
        self.assertEqual(leaked, [])
        progress = [
            b
            for b in bodies
            if '"verify"' in b and '"failed"' in b and '"detail"' in b
        ]
        self.assertTrue(progress, "failed-verify progress не найден")
        self.assertIn("***", progress[-1])
        self.assertNotIn(GHP, progress[-1])

    def test_label_update_error_stderr_redacted(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = make_issue(["harness:active"])
        api.default_branch.return_value = "main"
        api.dispatch_workflow.side_effect = HarnessError(f"boom {GHP}")
        api.remove_label.side_effect = HarnessError(f"labels 403: {GHP}")
        api.issue_comments.return_value = []

        with mock.patch.dict(os.environ, {"HARNESS_BOT_LOGIN": BOT}, clear=False):
            code, _out, err = self._run(api)

        self.assertEqual(code, 1)
        self.assertIn("cannot update issue labels", err)
        self.assertNotIn(GHP, err)
        self.assertIn("***", err)

    def test_dispatch_recheck_error_redacts_token_on_stderr(self) -> None:
        api = mock.Mock()
        api.get_issue.side_effect = [
            make_issue(),
            make_issue(),
            make_issue(),
            HarnessError(f"recheck 403: {GHP}"),
        ]
        api.default_branch.return_value = "main"
        api.dispatch_workflow.side_effect = HarnessError("boom")

        code, _out, err = self._run(api)

        self.assertEqual(code, 1)
        self.assertIn("after publish dispatch error", err)
        self.assertNotIn(GHP, err)
        self.assertIn("***", err)

    def test_post_dispatch_recheck_error_redacts_token_on_stdout(self) -> None:
        api = mock.Mock()
        api.get_issue.side_effect = [
            make_issue(),
            make_issue(),
            make_issue(),
            HarnessError(f"post 403: {GHP}"),
        ]
        api.default_branch.return_value = "main"
        api.issue_comments.return_value = []

        with mock.patch.dict(os.environ, {"HARNESS_BOT_LOGIN": BOT}, clear=False):
            code, out, err = self._run(api)

        self.assertEqual(code, 0)
        self.assertNotIn(GHP, out)
        self.assertIn("***", out)
        self.assertNotIn(GHP, err)


if __name__ == "__main__":
    unittest.main()
