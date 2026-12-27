"""Deterministic pre-merge gate: every mandatory signal is fail-closed."""
from __future__ import annotations

import io
import os
import unittest
from unittest import mock

from scripts import premerge_gate as premerge_gate_module
from scripts.common import HarnessError
from scripts.premerge_gate import (
    ReviewerUnavailableError,
    check_run_source_repo,
    dispatch_and_wait_meta_review,
    fetch_pull_changed_files,
    gate_block_error,
    gate_verdict,
    premerge_gate,
)


def valid_inputs() -> dict:
    return {
        "head_sha": "a" * 40,
        "checks": [
            {"name": "harness/verify", "ok": True},
            {"name": "external/verify", "ok": True},
        ],
        "native_tests": [
            {"name": "test", "status": "completed", "conclusion": "success"},
        ],
        "review_success": True,
        "finished": True,
        "force_merge": False,
    }


class PremergeGateTest(unittest.TestCase):
    def test_all_evidence_passes(self) -> None:
        ok, reasons = premerge_gate(valid_inputs())
        self.assertTrue(ok)
        self.assertEqual(reasons, [])

    def test_missing_head_sha_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["head_sha"] = ""
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("head_sha" in reason for reason in reasons))

    def test_missing_checks_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["checks"] = []
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("checks" in reason for reason in reasons))

    def test_failed_check_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["checks"] = [{"name": "harness/verify", "ok": False}]
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("checks" in reason for reason in reasons))

    def test_missing_native_tests_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["native_tests"] = []
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("native_tests" in reason for reason in reasons))

    def test_skipped_native_test_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["native_tests"] = [
            {"name": "test", "status": "completed", "conclusion": "skipped"}
        ]
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("native_tests" in reason for reason in reasons))

    def test_missing_review_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["review_success"] = False
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("review_success" in reason for reason in reasons))

    def test_unfinished_task_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["finished"] = False
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("finished" in reason for reason in reasons))

    def test_force_merge_is_the_only_bypass_and_is_reported(self) -> None:
        inputs = valid_inputs()
        inputs.update(
            {
                "head_sha": "",
                "checks": [],
                "native_tests": [],
                "review_success": False,
                "finished": False,
                "force_merge": True,
            }
        )
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok)
        self.assertTrue(any("forced" in reason.lower() for reason in reasons))

    def test_check_name_to_state_mapping_is_supported(self) -> None:
        inputs = valid_inputs()
        inputs["checks"] = {
            "harness/verify": "success",
            "external/verify": "success",
        }
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)


class NamedChannelTest(unittest.TestCase):
    def test_missing_harness_verify_channel_blocks(self) -> None:
        inputs = valid_inputs()
        # Только посторонние зелёные проверки: named-канал отсутствует.
        inputs["checks"] = [{"name": "unit-tests", "ok": True}]
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(
            any("harness/verify" in reason for reason in reasons),
            reasons,
        )

    def test_failed_harness_verify_channel_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["checks"] = [{"name": "harness/verify", "ok": False}]
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("harness/verify" in reason for reason in reasons))

    def test_external_verify_required_only_when_requested(self) -> None:
        inputs = valid_inputs()
        inputs["checks"] = [{"name": "harness/verify", "ok": True}]
        # require_external не запрошен — external/verify не обязателен.
        ok, _ = premerge_gate(inputs)
        self.assertTrue(ok)
        inputs["require_external"] = True
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("external/verify" in reason for reason in reasons))
        inputs["checks"].append({"name": "external/verify", "ok": True})
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)

    def test_native_ci_not_required_when_disabled(self) -> None:
        inputs = valid_inputs()
        inputs["native_tests"] = []
        inputs["require_native_ci"] = False
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)

    def test_native_ci_required_by_default(self) -> None:
        inputs = valid_inputs()
        inputs.pop("native_tests")
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("native_tests" in reason for reason in reasons))


class ImmunePathsTest(unittest.TestCase):
    def test_immune_path_touched_blocks(self) -> None:
        inputs = valid_inputs()
        inputs["changed_files"] = ["docs/readme.md", "manage-settings/scripts/x.py"]
        inputs["immune_paths"] = ["manage-settings/", "verify/"]
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(
            any("immune paths touched" in reason for reason in reasons), reasons
        )
        self.assertTrue(any("manage-settings/scripts/x.py" in reason for reason in reasons))

    def test_clean_changed_files_pass(self) -> None:
        inputs = valid_inputs()
        inputs["changed_files"] = ["docs/readme.md", "src/app.py"]
        inputs["immune_paths"] = ["manage-settings/", "verify/"]
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)

    def test_unknown_changed_files_block_when_immune_paths_configured(self) -> None:
        inputs = valid_inputs()
        inputs["immune_paths"] = ["verify/"]
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(
            any("changed files are unknown" in reason for reason in reasons), reasons
        )

    def test_immune_paths_ignored_when_not_configured(self) -> None:
        inputs = valid_inputs()
        inputs["changed_files"] = None
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)

    def test_explicit_incomplete_changed_files_block_even_when_list_looks_clean(
        self,
    ) -> None:
        # changed_files_complete=False: список может выглядеть чистым, но
        # неполнота перечня делает это доказательство недействительным.
        inputs = valid_inputs()
        inputs["changed_files"] = ["docs/readme.md", "src/app.py"]
        inputs["changed_files_complete"] = False
        inputs["immune_paths"] = ["manage-settings/", "verify/"]
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(
            any("changed files are unknown" in reason for reason in reasons), reasons
        )

    def test_forced_merge_still_blocks_on_immune_path_touched(self) -> None:
        # FORCE_MERGE не bypass'ит immune-пути: forced merge, трогающий
        # control-plane каталог, обязан блокироваться до forced-return.
        inputs = valid_inputs()
        inputs.update(
            {
                "force_merge": True,
                "changed_files": ["docs/readme.md", "verify/run.py"],
                "changed_files_complete": True,
                "immune_paths": ["manage-settings/", "verify/"],
            }
        )
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(
            any("immune paths touched" in reason for reason in reasons), reasons
        )
        self.assertTrue(any("verify/run.py" in reason for reason in reasons))

    def test_forced_merge_blocks_when_changed_files_unknown(self) -> None:
        # Incomplete evidence при configured immune — fail-closed даже при
        # FORCE_MERGE (call-sites не должны пропускать fetch при force).
        inputs = valid_inputs()
        inputs.update(
            {
                "force_merge": True,
                "changed_files": None,
                "changed_files_complete": False,
                "immune_paths": ["manage-settings/", "verify/"],
            }
        )
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(
            any("changed files are unknown" in reason for reason in reasons), reasons
        )

    def test_forced_merge_passes_with_complete_clean_files_and_marker(self) -> None:
        inputs = valid_inputs()
        inputs.update(
            {
                "force_merge": True,
                "head_sha": "",
                "checks": [],
                "changed_files": ["docs/readme.md", "src/app.py"],
                "changed_files_complete": True,
                "immune_paths": ["manage-settings/", "verify/"],
            }
        )
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)
        self.assertTrue(any("forced" in reason.lower() for reason in reasons))


class CheckRunSourceRepoTest(unittest.TestCase):
    def _source(self, url: str) -> str:
        return check_run_source_repo({"details_url": url})

    def test_real_job_details_url_is_accepted(self) -> None:
        # Реальный shape GitHub: .../actions/runs/<id>/job/<job-id> (7 сегментов).
        self.assertEqual(
            self._source("https://github.com/o/target/actions/runs/123/job/456"),
            "o/target",
        )

    def test_bare_run_and_attempt_tails_are_accepted(self) -> None:
        for url in (
            "https://github.com/o/target/actions/runs/123",
            "https://github.com/o/target/actions/runs/123/attempts/2",
            "https://github.com/o/target/actions/runs/123/job/456/attempts/2",
            "https://github.com/o/target/actions/runs/123/attempts/2/job/456",
        ):
            with self.subTest(url=url):
                self.assertEqual(self._source(url), "o/target")

    def test_malformed_details_urls_are_rejected(self) -> None:
        for url in (
            "",
            "http://github.com/o/target/actions/runs/123/job/456",
            "https://example.com/o/target/actions/runs/123/job/456",
            "https://github.com/o/target/actions/runs/abc/job/456",
            "https://github.com/o/target/actions/runs/0/job/456",
            "https://github.com/o/target/actions/runs/123/job/abc",
            "https://github.com/o/target/actions/runs/123/job",
            "https://github.com/o/target/actions/runs/123/job/456/extra/1",
            "https://github.com/o/target/actions/runs/123/job/456/job/789",
            "https://github.com/o/target/actions/runs/123?foo=bar",
            "https://github.com/o/target/tree/main",
        ):
            with self.subTest(url=url):
                self.assertEqual(self._source(url), "")


class GateVerdictTest(unittest.TestCase):
    def test_verdict_carries_ok_forced_and_reasons(self) -> None:
        inputs = valid_inputs()
        verdict = gate_verdict(inputs)
        self.assertTrue(verdict["ok"])
        self.assertFalse(verdict["forced"])
        self.assertEqual(verdict["reasons"], [])
        self.assertEqual(verdict["head_sha"], "a" * 40)

        inputs["finished"] = False
        verdict = gate_verdict(inputs)
        self.assertFalse(verdict["ok"])
        self.assertIn("finished is not true", verdict["reasons"])

    def test_verdict_marks_forced_merge(self) -> None:
        inputs = valid_inputs()
        inputs["force_merge"] = True
        verdict = gate_verdict(inputs)
        self.assertTrue(verdict["ok"])
        self.assertTrue(verdict["forced"])

    def test_block_error_keeps_structured_verdict_visible(self) -> None:
        """Вердикт не теряется при блокировке: печатается в stderr и
        дублируется в сообщении исключения."""
        inputs = valid_inputs()
        inputs["finished"] = False
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            error = gate_block_error("merge", inputs)
        message = str(error)
        self.assertIn("premerge gate blocked merge", message)
        self.assertIn('"ok": false', message)
        self.assertIn('"forced": false', message)
        self.assertIn("finished is not true", message)
        self.assertIn("premerge_gate=", message)
        self.assertIn("premerge_gate=", err.getvalue())


class DispatchStreamSelectionTest(unittest.TestCase):
    """Stream selection in dispatch is fail-closed and separately reported."""

    HEAD = "c" * 40

    class TargetAPI:
        def __init__(self, head: str) -> None:
            self.head = head
            self.calls = 0

        def check_runs(self, repo: str, head_sha: str) -> list[dict]:
            self.calls += 1
            if self.calls == 1:
                return []
            return [
                {
                    "id": 501,
                    "name": "meta-review",
                    "head_sha": self.head,
                    "status": "completed",
                    "conclusion": "success",
                    "details_url": (
                        "https://github.com/o/fah-verify/actions/runs/1/job/2"
                    ),
                    "app": {"id": 4242},
                }
            ]

    class VerifyClient:
        def __init__(self) -> None:
            self.payloads: list[dict] = []

        def post(self, path: str, data: dict) -> None:
            self.payloads.append(data)

    def _dispatch(self, verify: "DispatchStreamSelectionTest.VerifyClient") -> dict:
        with mock.patch.object(
            premerge_gate_module, "GitHub", return_value=verify
        ):
            return dispatch_and_wait_meta_review(
                self.TargetAPI(self.HEAD),
                "o/fah-verify",
                "verify-token",
                "o/fah-core",
                309,
                self.HEAD,
                timeout=5,
                poll=1,
                reviewer_app_id=4242,
                issue_repo="o/fah-core",
                issue_number=309,
                head_ref="harness/issue-309",
            )

    def test_payload_carries_stream_metadata(self) -> None:
        verify = self.VerifyClient()
        with mock.patch.object(
            premerge_gate_module,
            "select_review_stream",
            return_value=(2, [1], "1,3,4,5,6"),
        ):
            run = self._dispatch(verify)
        self.assertEqual(run["id"], 501)
        payload = verify.payloads[0]["client_payload"]
        self.assertEqual(payload["stream"], 2)
        self.assertEqual(payload["assumed_busy"], "1")
        self.assertEqual(payload["fallback_streams"], "1,3,4,5,6")

    def test_selection_exception_is_reported_as_selection_error(self) -> None:
        verify = self.VerifyClient()
        with mock.patch.object(
            premerge_gate_module,
            "select_review_stream",
            side_effect=RuntimeError("boom"),
        ):
            with self.assertRaises(ReviewerUnavailableError) as raised:
                self._dispatch(verify)
        message = str(raised.exception)
        self.assertIn("cannot select meta-review stream", message)
        self.assertNotIn("cannot dispatch meta-review", message)
        self.assertEqual(verify.payloads, [])

    def test_malformed_selection_is_fail_closed(self) -> None:
        for selection in (
            None,
            (2,),
            (1, 2, 3, 4),
            "2,3",
            (0, [], None),
            (True, [], None),
            (1, "1,2", None),
            (1, [0], "2,3"),
            (1, [True], "2,3"),
            (1, [1], ["2", "3"]),
        ):
            with self.subTest(selection=selection):
                verify = self.VerifyClient()
                with mock.patch.object(
                    premerge_gate_module,
                    "select_review_stream",
                    return_value=selection,
                ):
                    with self.assertRaises(ReviewerUnavailableError) as raised:
                        self._dispatch(verify)
                self.assertIn("malformed data", str(raised.exception))
                self.assertEqual(verify.payloads, [])

    def test_api_error_selection_is_logged_distinctly(self) -> None:
        verify = self.VerifyClient()
        with mock.patch.object(
            premerge_gate_module,
            "select_review_stream",
            return_value=(None, None, None),
        ), mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            run = self._dispatch(verify)
        self.assertEqual(run["id"], 501)
        self.assertIn("verify API unavailable", err.getvalue())
        self.assertNotIn("streams exhausted", err.getvalue())
        payload = verify.payloads[0]["client_payload"]
        for field in ("stream", "fallback_streams", "assumed_busy"):
            self.assertNotIn(field, payload)

    def test_exhausted_selection_is_logged_distinctly(self) -> None:
        verify = self.VerifyClient()
        with mock.patch.object(
            premerge_gate_module,
            "select_review_stream",
            return_value=(None, [1, 2, 3, 4], None),
        ), mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            run = self._dispatch(verify)
        self.assertEqual(run["id"], 501)
        self.assertIn("streams exhausted (busy=[1, 2, 3, 4])", err.getvalue())
        self.assertNotIn("API unavailable", err.getvalue())
        payload = verify.payloads[0]["client_payload"]
        for field in ("stream", "fallback_streams", "assumed_busy"):
            self.assertNotIn(field, payload)


class PremergeRedactTest(unittest.TestCase):
    """P2 #9: gate и reviewer-вывод не утекают секретами в ошибки/stderr."""

    PAT = "ghp_" + "Y" * 24
    ENV_SECRET = "env-secret-value-abcdef"
    HEAD = "d" * 40
    VERIFY_REPO = "o/fah-verify"

    def test_gate_block_error_redacts_reasons_in_message_and_stderr(self) -> None:
        inputs = valid_inputs()
        inputs["checks"] = [
            {"name": f"check-{self.PAT}", "ok": False},
            {"name": f"token-{self.ENV_SECRET}", "ok": False},
        ]
        with mock.patch.dict(os.environ, {"DEMO_API_KEY": self.ENV_SECRET}), mock.patch(
            "sys.stderr", new_callable=io.StringIO
        ) as err:
            error = gate_block_error("merge", inputs)
        message = str(error)
        stderr = err.getvalue()
        self.assertIn("premerge gate blocked merge", message)
        self.assertIn("premerge_gate=", message)
        self.assertIn("***", message)
        self.assertNotIn(self.PAT, message)
        self.assertNotIn(self.ENV_SECRET, message)
        self.assertIn("***", stderr)
        self.assertNotIn(self.PAT, stderr)
        self.assertNotIn(self.ENV_SECRET, stderr)

    def test_gate_block_error_normal_reasons_unchanged(self) -> None:
        inputs = valid_inputs()
        inputs["finished"] = False
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            error = gate_block_error("merge", inputs)
        self.assertIn("finished is not true", str(error))
        self.assertIn("finished is not true", err.getvalue())
        self.assertNotIn("***", str(error))

    def _run_with_output(self, output: dict, description: str = "") -> Exception:
        head_sha = self.HEAD

        class Target:
            def __init__(self) -> None:
                self.calls = 0

            def check_runs(self, repo: str, sha: str) -> list[dict]:
                self.calls += 1
                if self.calls == 1:
                    return []
                return [
                    {
                        "id": 777,
                        "name": "meta-review",
                        "head_sha": head_sha,
                        "status": "completed",
                        "conclusion": "failure",
                        "details_url": (
                            "https://github.com/o/fah-verify/actions/runs/1/job/2"
                        ),
                        "app": {"id": 4242},
                        "output": output,
                        "description": description,
                    }
                ]

        class Verify:
            def post(self, path: str, data: dict) -> None:
                return None

        with mock.patch.object(
            premerge_gate_module, "GitHub", return_value=Verify()
        ):
            with self.assertRaises(HarnessError) as raised:
                dispatch_and_wait_meta_review(
                    Target(),
                    self.VERIFY_REPO,
                    "verify-token",
                    "o/fah-core",
                    309,
                    head_sha,
                    timeout=2,
                    poll=0,
                    reviewer_app_id=4242,
                    issue_repo="o/fah-core",
                    issue_number=309,
                    head_ref="harness/issue-309",
                )
        return raised.exception

    def test_reviewer_output_secret_redacted_before_800_cut(self) -> None:
        prefix = "Verdict: `unavailable`\n"
        # Заголовок "reviewer\n" (9) + prefix + x-паддинг = 770 символов до
        # секрета: без redact ДО обрезки в [:800] попал бы "ghp_YYY...".
        pad = 770 - 9 - len(prefix)
        text = prefix + "x" * pad + self.PAT
        with mock.patch.dict(os.environ, {"DEMO_API_KEY": self.ENV_SECRET}):
            error = self._run_with_output(
                {"title": "reviewer", "summary": text},
                description=f"leak {self.ENV_SECRET}",
            )
        message = str(error)
        self.assertIn("meta-review unavailable", message)
        self.assertIn("***", message)
        self.assertNotIn("ghp_", message)
        self.assertNotIn(self.PAT, message)
        self.assertNotIn(self.ENV_SECRET, message)
        self.assertNotIn(self.ENV_SECRET[:8], message)

    def test_reviewer_output_normal_content_not_distorted(self) -> None:
        text = "Verdict: `unavailable`\nreviewer said: clean diff, no findings"
        error = self._run_with_output({"title": "meta-review", "summary": text})
        message = str(error)
        self.assertIn("meta-review unavailable", message)
        self.assertIn("clean diff, no findings", message)
        self.assertNotIn("***", message)

    def test_api_error_in_dispatch_is_redacted(self) -> None:
        pat = self.PAT
        env_secret = self.ENV_SECRET
        head_sha = self.HEAD

        class Target:
            def check_runs(self, repo: str, sha: str) -> list[dict]:
                raise RuntimeError(
                    f"api failed {pat} token={env_secret}"
                )

        class Verify:
            def post(self, path: str, data: dict) -> None:
                return None

        with mock.patch.dict(os.environ, {"DEMO_API_KEY": self.ENV_SECRET}), \
                mock.patch.object(premerge_gate_module, "GitHub", return_value=Verify()):
            with self.assertRaises(ReviewerUnavailableError) as raised:
                dispatch_and_wait_meta_review(
                    Target(),
                    self.VERIFY_REPO,
                    "verify-token",
                    "o/fah-core",
                    309,
                    head_sha,
                    timeout=1,
                    poll=0,
                    reviewer_app_id=4242,
                    issue_repo="o/fah-core",
                    issue_number=309,
                    head_ref="harness/issue-309",
                )
        message = str(raised.exception)
        self.assertIn("cannot inspect existing meta-review runs", message)
        self.assertIn("***", message)
        self.assertNotIn(self.PAT, message)
        self.assertNotIn(self.ENV_SECRET, message)

    def test_changed_files_api_error_is_redacted(self) -> None:
        pat = self.PAT
        env_secret = self.ENV_SECRET

        class Api:
            def pull_files(self, repo: str, pr: int, max_pages: int = 100) -> list:
                raise RuntimeError(f"boom {pat} token={env_secret}")

        with mock.patch.dict(os.environ, {"DEMO_API_KEY": self.ENV_SECRET}):
            with self.assertRaises(HarnessError) as raised:
                fetch_pull_changed_files(Api(), "o/fah-core", 1)
        message = str(raised.exception)
        self.assertIn("cannot enumerate changed files", message)
        self.assertIn("***", message)
        self.assertNotIn(self.PAT, message)
        self.assertNotIn(self.ENV_SECRET, message)


if __name__ == "__main__":
    unittest.main()
