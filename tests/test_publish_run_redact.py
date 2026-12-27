"""Аудит fah-core P1 #2+#3: единый redaction publish/run.py.

№3: ``log()`` печатал переданный текст (в т.ч. ``GitHubError.__str__`` с
телом API до 800Б и ``HarnessError``) без редактирования → сырой токен в
stdout-логе Actions. Теперь ``log()`` прогоняет сообщение через канон
``redact_text`` (env-значения + паттерны ghp_/github_pat_/sk-...).

№2: progress/comment/body использовали только ``redact_secrets`` (без
паттернов) либо не редактировали вовсе, а в нескольких местах усечение шло
ДО redaction — секрет на границе среза оставлял сырой префикс. Теперь везде
``truncate(redact_text(text), limit)``.
"""
from __future__ import annotations

import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publish import run as publish_run  # noqa: E402
from scripts.common import (  # noqa: E402
    GitHubError,
    HarnessError,
    redact_text,
)
from scripts.deps import DepStatus  # noqa: E402

CORE = "o/core"
GHP = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
PAT = "github_pat_" + "Q1w2E3r4T5y6U7i8O9p0A1s2D3f4"
SK = "sk-" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6"
ENV_SECRET = "envsecretvalue1234567890"


def _core_no_give_up() -> mock.Mock:
    core = mock.Mock()
    core.get_issue.return_value = {
        "number": 9,
        "labels": [],
        "body": "",
    }
    core.issue_comments.return_value = []
    return core


class LogRedactTest(unittest.TestCase):
    def _log(self, message: object) -> str:
        out = io.StringIO()
        with redirect_stdout(out):
            publish_run.log(str(message))
        return out.getvalue()

    def test_log_redacts_patterns(self) -> None:
        for secret in (GHP, PAT, SK):
            out = self._log(f"cannot do thing: {secret} in body")
            self.assertNotIn(secret, out)
            self.assertIn("[publish]", out)
            self.assertIn("***", out)

    def test_log_redacts_env_secret(self) -> None:
        with mock.patch.dict(os.environ, {"CORE_TOKEN": ENV_SECRET}, clear=True):
            out = self._log(f"token leaked: {ENV_SECRET}")
        self.assertNotIn(ENV_SECRET, out)
        self.assertIn("***", out)

    def test_log_redacts_harness_and_github_error(self) -> None:
        # GitHubError редактирует body в конструкторе, но паттерн, пришедший
        # в HarnessError из другого места, обязан отсечься именно в log().
        err = HarnessError(f"API 500: body {GHP} env-нет")
        out = self._log(f"cannot update issue: {err}")
        self.assertNotIn(GHP, out)
        self.assertIn("cannot update issue:", out)
        out2 = self._log(GitHubError(502, f"bad gateway {PAT}", "https://api"))
        self.assertNotIn(PAT, out2)

    def test_log_normal_lines_are_byte_identical(self) -> None:
        lines = [
            "issue #9: verify skipped because give-up is terminal",
            "external verify dispatched: o/verify @ abcdef123456",
            "https://github.com/o/core/issues/9",
            "путь /tmp/opencode/wt-core/tests/test_x.py: 10 passed",
            "PR #11 head sync: exact (a1b2c3d4e5f6)",
        ]
        for line in lines:
            self.assertEqual(self._log(line), f"[publish] {line}\n")

    def test_no_legacy_redact_calls_or_raw_stderr_prints_left(self) -> None:
        src = (ROOT / "publish" / "run.py").read_text(encoding="utf-8")
        self.assertEqual(src.count("redact_secrets("), 0)
        self.assertEqual(src.count("redact_secret_values("), 0)
        self.assertIn("redact_text(", src)
        # Единственный print в stderr — fatal в main(), уже через redact_text.
        stderr_prints = [
            line.strip()
            for line in src.splitlines()
            if "print(" in line and "file=sys.stderr" in line
        ]
        self.assertEqual(len(stderr_prints), 1)
        self.assertIn("fatal:", stderr_prints[0])


class ProgressCommentBodyRedactTest(unittest.TestCase):
    def test_record_failure_progress_and_comment_redact_patterns_before_truncate(self) -> None:
        core = _core_no_give_up()
        # Секрет пересекает границу среза 180: при truncate-до-redact
        # остался бы сырой префикс ghp_... (частичный паттерн не матчится).
        reason = "x" * 160 + GHP + " tail"
        with (
            mock.patch.object(publish_run, "upsert_progress") as progress,
            mock.patch.object(publish_run, "increment_failure", return_value=1),
        ):
            rc = publish_run.record_failure(core, CORE, 9, reason)
        self.assertEqual(rc, 1)
        detail = progress.call_args.kwargs["patch"]["detail"]
        self.assertNotIn("ghp_", detail)
        self.assertIn("***", detail)
        self.assertLessEqual(len(detail.split("\n... truncated")[0]), 180)
        body = core.comment.call_args.args[2]
        self.assertNotIn(GHP, body)
        self.assertNotIn("ghp_", body)
        self.assertIn("***", body)

    def test_record_failure_pr_comment_redacts_before_truncate(self) -> None:
        core = _core_no_give_up()
        target = mock.Mock()
        reason = "m" * 2994 + GHP
        with mock.patch.object(publish_run, "upsert_progress"):
            publish_run.record_failure(
                core,
                CORE,
                9,
                reason,
                target_api=target,
                target_repo="o/t",
                pr={"number": 7},
                keep_pr=True,
            )
        body = target.post.call_args.args[1]["body"]
        self.assertNotIn("ghp_", body)
        self.assertIn("***", body)

    def test_record_transient_body_and_progress_redact(self) -> None:
        core = _core_no_give_up()
        target = mock.Mock()
        # Секрет пересекает границу среза 150: без redact-до-truncate
        # остался бы сырой префикс github_pat_...
        reason = "t" * 130 + PAT
        with (
            mock.patch.object(publish_run, "upsert_progress") as progress,
            mock.patch.object(publish_run, "post_state"),
        ):
            rc = publish_run.record_transient(
                core,
                CORE,
                9,
                reason,
                target_api=target,
                target_repo="o/t",
                pr={"number": 7, "html_url": "https://x/pr/7"},
                branch="harness/issue-9-1",
                head="a" * 40,
                state={"iteration": 1, "finished": False, "plan": []},
                iteration=1,
                run_id="1",
            )
        self.assertEqual(rc, 0)
        merge_detail = progress.call_args.kwargs["merge"]["detail"]
        self.assertNotIn("github_pat_", merge_detail)
        self.assertNotIn("Q1w2E3", merge_detail)
        self.assertIn("***", merge_detail)
        self.assertNotIn(PAT, core.comment.call_args.args[2])
        self.assertNotIn(PAT, target.post.call_args.args[1]["body"])
        self.assertIn("***", core.comment.call_args.args[2])

    def test_record_needs_labels_progress_and_comment_redact(self) -> None:
        core = _core_no_give_up()
        # Секрет пересекает границу среза 180.
        reason = "r" * 160 + SK
        with mock.patch.object(publish_run, "upsert_progress") as progress:
            publish_run.record_needs_labels(
                core, CORE, 9, reason, needed=["allow-tests"], run_id="1", run_url=None
            )
        patch_detail = progress.call_args.kwargs["patch"]["detail"]
        self.assertNotIn("sk-", patch_detail)
        self.assertNotIn(SK, patch_detail)
        body = core.comment.call_args.args[2]
        self.assertNotIn(SK, body)
        self.assertIn("***", body)

    def test_park_for_dependencies_progress_and_comment_redact(self) -> None:
        core = _core_no_give_up()
        status = DepStatus(state="error", errors=[f"API 403 {GHP}"])
        with mock.patch.object(publish_run, "upsert_progress") as progress:
            rc = publish_run.park_for_dependencies(core, CORE, 9, status)
        self.assertEqual(rc, 0)
        detail = progress.call_args.kwargs["merge"]["detail"]
        self.assertNotIn(GHP, detail)
        self.assertNotIn("ghp_", detail)
        self.assertIn("***", detail)
        body = core.comment.call_args.args[2]
        self.assertNotIn(GHP, body)
        self.assertNotIn("ghp_", body)

    def test_give_up_reason_redacts_all_patterns_before_truncate(self) -> None:
        core = _core_no_give_up()
        reason = "g" * 5990 + GHP
        with (
            mock.patch.object(publish_run, "upsert_progress", return_value=True) as progress,
            mock.patch.object(publish_run, "release_slot_lease"),
        ):
            rc = publish_run.give_up_issue(core, CORE, 9, reason)
        self.assertEqual(rc, 0)
        body = core.comment.call_args.args[2]
        self.assertNotIn("ghp_", body)
        self.assertNotIn(GHP, body)
        self.assertIn("***", body)
        done_detail = progress.call_args.kwargs["done"]["detail"]
        self.assertNotIn("ghp_", done_detail)

    def test_record_deploy_escalation_progress_and_comment_redact(self) -> None:
        core = _core_no_give_up()
        reason = "d" * 290 + GHP
        with mock.patch.object(publish_run, "upsert_progress") as progress:
            publish_run.record_deploy_escalation(
                core, CORE, 9, pr={"number": 7}, reason=reason
            )
        deploy_detail = progress.call_args.kwargs["deploy"]["detail"]
        self.assertNotIn("ghp_", deploy_detail)
        self.assertIn("***", deploy_detail)
        body = core.comment.call_args.args[2]
        self.assertNotIn("ghp_", body)
        self.assertIn("***", body)

    def test_agent_report_and_coverage_error_redact(self) -> None:
        meta = {
            "attempts": [
                {"kind": "route", "route": "r", "exit": 0, "transcript": f"done {GHP}"}
            ]
        }
        block = publish_run.agent_report_block(meta, None, Path("/nonexistent"))
        self.assertNotIn(GHP, block)
        self.assertNotIn("ghp_", block)
        self.assertIn("***", block)

        with mock.patch.object(
            publish_run, "build_coverage", side_effect=RuntimeError("boom " + SK)
        ):
            cov = publish_run.done_when_coverage_block("## Done when\n- [ ] x", {"checks": []})
        self.assertNotIn(SK, cov)
        self.assertNotIn("sk-Z9", cov)
        self.assertIn("***", cov)

    def test_normal_text_is_byte_identical(self) -> None:
        core = _core_no_give_up()
        reason = "verify failed:\n- unit: exit=1\n  stderr: assertion failed"
        with (
            mock.patch.object(publish_run, "upsert_progress") as progress,
            mock.patch.object(publish_run, "increment_failure", return_value=1),
        ):
            publish_run.record_failure(core, CORE, 9, reason)
        self.assertEqual(
            progress.call_args.kwargs["verify"]["detail"], reason
        )
        body = core.comment.call_args.args[2]
        self.assertIn(reason, body)
        self.assertEqual(redact_text(reason), reason)


if __name__ == "__main__":
    unittest.main()
