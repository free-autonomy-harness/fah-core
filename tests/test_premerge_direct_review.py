"""Direct merges require a fresh independent review on the exact head SHA."""
from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest import mock

from publish import revert as publish_revert
from publish.pr import CONTEXT, EXTERNAL_CONTEXT, wait_for_checks
from scripts.common import HarnessError
from scripts.premerge_gate import (
    collect_premerge_inputs,
    dispatch_and_wait_meta_review,
    premerge_gate,
)


HEAD = "a" * 40
REVIEWER_APP_ID = "4242"
LEGACY_CONTEXT = {
    "issue_repo": "o/target",
    "issue_number": 7,
    "head_ref": "harness/issue-7",
}
REVIEW_CONTEXT = {
    "reviewer_app_id": REVIEWER_APP_ID,
    **LEGACY_CONTEXT,
}


def review_run(
    run_id: int,
    *,
    conclusion: str = "success",
    head_sha: str = HEAD,
    verify_repo: str = "o/verify",
    app: dict | None = None,
    include_app: bool = True,
) -> dict:
    run = {
        "id": run_id,
        "name": "meta-review",
        "status": "completed",
        "conclusion": conclusion,
        "head_sha": head_sha,
        "details_url": f"https://github.com/{verify_repo}/actions/runs/{run_id}",
    }
    if include_app:
        run["app"] = app or {"id": int(REVIEWER_APP_ID), "slug": "reviewer"}
    return run


class SequenceTarget:
    def __init__(self, run_sequences: list[list[dict]]) -> None:
        self.run_sequences = list(run_sequences)
        self.calls: list[tuple[str, str]] = []

    def check_runs(self, repo: str, sha: str) -> list[dict]:
        self.calls.append((repo, sha))
        if len(self.run_sequences) > 1:
            return self.run_sequences.pop(0)
        return self.run_sequences[0]


class FakeVerify:
    def __init__(self) -> None:
        self.posts: list[tuple[str, dict]] = []

    def post(self, path: str, payload: dict) -> None:
        self.posts.append((path, payload))


class FreshMetaReviewTest(unittest.TestCase):
    def test_dispatches_exact_sha_and_waits_for_new_completed_run(self) -> None:
        old = review_run(10)
        fresh = review_run(11)
        target = SequenceTarget([[old], [old, fresh]])
        verify = FakeVerify()

        with mock.patch("scripts.premerge_gate.GitHub", return_value=verify):
            result = dispatch_and_wait_meta_review(
                target,
                "o/verify",
                "verify-token",
                "o/target",
                7,
                HEAD,
                timeout=1,
                poll=0,
                **REVIEW_CONTEXT,
            )

        self.assertEqual(result["id"], 11)
        self.assertEqual(target.calls, [("o/target", HEAD), ("o/target", HEAD)])
        self.assertEqual(len(verify.posts), 1)
        path, payload = verify.posts[0]
        self.assertEqual(path, "/repos/o/verify/dispatches")
        self.assertEqual(
            payload,
            {
                "event_type": "meta-review",
                "client_payload": {
                    "repo": "o/target",
                    "pr": 7,
                    "head_sha": HEAD,
                    "issue_repo": "o/target",
                    "issue_number": 7,
                },
            },
        )

    def test_old_success_does_not_satisfy_new_review_request(self) -> None:
        old = review_run(10)
        target = SequenceTarget([[old], [old]])
        verify = FakeVerify()

        with mock.patch("scripts.premerge_gate.GitHub", return_value=verify):
            with self.assertRaisesRegex(HarnessError, "timeout waiting for fresh meta-review"):
                dispatch_and_wait_meta_review(
                    target,
                    "o/verify",
                    "verify-token",
                    "o/target",
                    7,
                    HEAD,
                    timeout=0,
                    poll=0,
                    **REVIEW_CONTEXT,
                )

        self.assertEqual(len(verify.posts), 1)

    def test_fresh_failure_blocks_merge(self) -> None:
        failed = review_run(11, conclusion="failure")
        target = SequenceTarget([[], [failed]])
        verify = FakeVerify()

        with mock.patch("scripts.premerge_gate.GitHub", return_value=verify):
            with self.assertRaisesRegex(HarnessError, "meta-review failed"):
                dispatch_and_wait_meta_review(
                    target,
                    "o/verify",
                    "verify-token",
                    "o/target",
                    7,
                    HEAD,
                    timeout=1,
                    poll=0,
                    **REVIEW_CONTEXT,
                )

    def test_run_from_another_repository_is_not_independent_review(self) -> None:
        forged = review_run(11, verify_repo="o/target")
        target = SequenceTarget([[], [forged]])
        verify = FakeVerify()

        with mock.patch("scripts.premerge_gate.GitHub", return_value=verify):
            with self.assertRaisesRegex(HarnessError, "not from the configured verifier"):
                dispatch_and_wait_meta_review(
                    target,
                    "o/verify",
                    "verify-token",
                    "o/target",
                    7,
                    HEAD,
                    timeout=1,
                    poll=0,
                    **REVIEW_CONTEXT,
                )

    def test_run_of_foreign_app_is_rejected_when_app_id_configured(self) -> None:
        """Identity ревьюера доказывается App ID, а не только URL: чужое
        приложение не может опубликовать «независимый» вердикт."""
        forged = review_run(11, app={"id": 42, "slug": "someone-else"})
        target = SequenceTarget([[], [forged]])
        verify = FakeVerify()

        with mock.patch("scripts.premerge_gate.GitHub", return_value=verify):
            with self.assertRaisesRegex(HarnessError, "reviewer app"):
                dispatch_and_wait_meta_review(
                    target,
                    "o/verify",
                    "verify-token",
                    "o/target",
                    7,
                    HEAD,
                    timeout=1,
                    poll=0,
                    reviewer_app_id="15368",
                    **LEGACY_CONTEXT,
                )

    def test_run_without_app_info_is_rejected_when_app_id_configured(self) -> None:
        """Без app-поля личность ревьюера недоказуема — fail-closed."""
        anonymous = review_run(11, include_app=False)
        target = SequenceTarget([[], [anonymous]])
        verify = FakeVerify()

        with mock.patch("scripts.premerge_gate.GitHub", return_value=verify):
            with self.assertRaisesRegex(HarnessError, "reviewer app"):
                dispatch_and_wait_meta_review(
                    target,
                    "o/verify",
                    "verify-token",
                    "o/target",
                    7,
                    HEAD,
                    timeout=1,
                    poll=0,
                    reviewer_app_id=15368,
                    **LEGACY_CONTEXT,
                )

    def test_reviewer_identity_uses_numeric_app_id_only(self) -> None:
        """Slug не является identity; совпадающий slug при другом app.id
        также не принимается.  Только точное числовое app.id допустимо."""
        mismatched = review_run(11, app={"id": 7, "slug": "github-actions"})
        target = SequenceTarget([[], [mismatched]])
        verify = FakeVerify()
        with mock.patch("scripts.premerge_gate.GitHub", return_value=verify):
            with self.assertRaisesRegex(HarnessError, "numeric reviewer app"):
                dispatch_and_wait_meta_review(
                    target,
                    "o/verify",
                    "verify-token",
                    "o/target",
                    7,
                    HEAD,
                    timeout=1,
                    poll=0,
                    reviewer_app_id="4242",
                    **LEGACY_CONTEXT,
                )

        with mock.patch("scripts.premerge_gate.GitHub", return_value=verify):
            with self.assertRaisesRegex(HarnessError, "numeric app.id"):
                dispatch_and_wait_meta_review(
                    target,
                    "o/verify",
                    "verify-token",
                    "o/target",
                    7,
                    HEAD,
                    timeout=1,
                    poll=0,
                    reviewer_app_id="github-actions",
                    **LEGACY_CONTEXT,
                )

    def test_reviewer_app_id_defaults_to_env(self) -> None:
        """Без аргумента identity берётся из META_REVIEW_APP_ID."""
        forged = review_run(11, app={"id": 42, "slug": "someone-else"})
        target = SequenceTarget([[], [forged]])
        verify = FakeVerify()

        with mock.patch("scripts.premerge_gate.GitHub", return_value=verify):
            with mock.patch.dict(os.environ, {"META_REVIEW_APP_ID": "15368"}):
                with self.assertRaisesRegex(HarnessError, "reviewer app"):
                    dispatch_and_wait_meta_review(
                        target,
                        "o/verify",
                        "verify-token",
                        "o/target",
                        7,
                        HEAD,
                        timeout=1,
                        poll=0,
                        **LEGACY_CONTEXT,
                    )

    def test_app_id_is_mandatory_when_not_configured(self) -> None:
        """Без META_REVIEW_APP_ID reviewer не запускается: identity недоказуема."""
        fresh = review_run(11)
        target = SequenceTarget([[], [fresh]])
        verify = FakeVerify()

        with mock.patch("scripts.premerge_gate.GitHub", return_value=verify):
            with mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaisesRegex(HarnessError, "numeric app.id"):
                    dispatch_and_wait_meta_review(
                        target,
                        "o/verify",
                        "verify-token",
                        "o/target",
                        7,
                        HEAD,
                        timeout=1,
                        poll=0,
                        **LEGACY_CONTEXT,
                    )
        self.assertEqual(verify.posts, [])

    def test_gate_uses_only_the_fresh_review_run(self) -> None:
        class Api:
            def combined_status(self, repo: str, sha: str) -> dict:
                return {
                    "statuses": [
                        {
                            "context": "harness/verify",
                            "state": "success",
                            "sha": HEAD,
                            "creator": {"login": "free-autonomy-harness-bot[bot]"},
                        },
                        {
                            "context": "external/verify",
                            "state": "success",
                            "sha": HEAD,
                            "creator": {"login": "free-autonomy-harness-bot[bot]"},
                        },
                    ]
                }

            def check_runs(self, repo: str, sha: str) -> list[dict]:
                return [
                    review_run(10, conclusion="failure"),
                    review_run(11),
                    {
                        "id": 12,
                        "name": "test",
                        "status": "completed",
                        "conclusion": "success",
                        "head_sha": HEAD,
                        "app": {"id": 15368, "slug": "github-actions"},
                        "details_url": "https://github.com/o/target/actions/runs/12",
                    },
                ]

        inputs = collect_premerge_inputs(
            Api(),
            "o/target",
            HEAD,
            finished=True,
            force_merge=False,
            review_run_id=11,
            review_repo="o/verify",
            reviewer_app_id=REVIEWER_APP_ID,
        )
        self.assertTrue(inputs["review_success"])
        self.assertEqual(len(inputs["native_tests"]), 1)
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)

    def test_wait_ignores_review_runs_when_counting_native_ci(self) -> None:
        class Api:
            def combined_status(self, repo: str, sha: str) -> dict:
                return {
                    "statuses": [
                        {
                            "context": "harness/verify",
                            "state": "success",
                            "sha": HEAD,
                            "creator": {"login": "free-autonomy-harness-bot[bot]"},
                        },
                        {
                            "context": "external/verify",
                            "state": "success",
                            "sha": HEAD,
                            "creator": {"login": "free-autonomy-harness-bot[bot]"},
                            "created_at": "2026-12-05T12:01:37Z",
                        },
                    ]
                }

            def check_runs(self, repo: str, sha: str) -> list[dict]:
                return [
                    review_run(10, conclusion="failure"),
                    review_run(11),
                    {
                        "id": 12,
                        "name": "test",
                        "status": "completed",
                        "conclusion": "success",
                        "head_sha": HEAD,
                        "app": {"id": 15368, "slug": "github-actions"},
                        "details_url": "https://github.com/o/target/actions/runs/12",
                    },
                ]

        ok, reason = wait_for_checks(
            Api(),
            "o/target",
            HEAD,
            require_native_ci=True,
            require_external=True,
            external_since="2026-12-05T12:00:58Z",
            timeout=0.01,
        )
        self.assertTrue(ok, reason)

    def test_meta_review_alone_does_not_satisfy_native_ci(self) -> None:
        class Api:
            def combined_status(self, repo: str, sha: str) -> dict:
                return {
                    "statuses": [
                        {
                            "context": "harness/verify",
                            "state": "success",
                            "sha": HEAD,
                            "creator": {"login": "free-autonomy-harness-bot[bot]"},
                        }
                    ]
                }

            def check_runs(self, repo: str, sha: str) -> list[dict]:
                return [review_run(11)]

        ok, reason = wait_for_checks(
            Api(),
            "o/target",
            HEAD,
            require_native_ci=True,
            timeout=0.01,
        )
        self.assertFalse(ok)
        self.assertIn("native CI", reason)


class RevertDirectReviewTest(unittest.TestCase):
    def _patches(self, events: list[str], report: dict, *, force_merge: bool = False):
        sha = HEAD
        api = mock.Mock()
        api.create_pull.return_value = {"number": 9, "html_url": "https://example/pr/9"}
        api.pull_files.return_value = [{"filename": "reverted.py"}]
        core = mock.Mock()
        core.get_issue.return_value = {"number": 7, "labels": [], "body": ""}
        return (
            mock.patch.dict(
                os.environ,
                {
                    "VERIFY_REPO": "o/verify",
                    "VERIFY_TOKEN": "verify-token",
                    "FORCE_MERGE": "true" if force_merge else "false",
                },
                clear=True,
            ),
            mock.patch.object(publish_revert, "clone_target"),
            mock.patch.object(
                publish_revert,
                "git",
                return_value=SimpleNamespace(returncode=0, stderr=""),
            ),
            mock.patch.object(publish_revert, "head_sha", return_value=sha),
            mock.patch.object(
                publish_revert,
                "push_branch",
                side_effect=lambda *args, **kwargs: events.append("push") or sha,
            ),
            mock.patch.object(
                publish_revert,
                "verify_revert_copy",
                side_effect=lambda *args, **kwargs: events.append("verify") or report,
            ),
            mock.patch.object(
                publish_revert,
                "set_status",
                side_effect=lambda *args, **kwargs: events.append("status"),
            ),
            mock.patch.object(
                publish_revert,
                "dispatch_and_wait_meta_review",
                side_effect=lambda *args, **kwargs: events.append("review")
                or {"id": 44},
            ),
            mock.patch.object(
                publish_revert,
                "wait_for_checks",
                side_effect=lambda *args, **kwargs: events.append("checks")
                or (True, "ok"),
            ),
            mock.patch.object(
                publish_revert,
                "collect_premerge_inputs",
                side_effect=lambda *args, **kwargs: events.append("collect")
                or {
                    "head_sha": sha,
                    "checks": [],
                    "native_tests": [],
                    "review_success": True,
                    "finished": True,
                    "force_merge": False,
                },
            ),
            mock.patch.object(
                publish_revert,
                "premerge_gate",
                side_effect=lambda *args, **kwargs: events.append("gate") or (True, []),
            ),
            mock.patch.object(
                publish_revert,
                "merge_pr",
                side_effect=lambda *args, **kwargs: events.append("merge")
                or {"sha": "b" * 40},
            ),
            api,
            core,
        )

    def test_revert_runs_real_verify_then_review_then_gate_then_merge(self) -> None:
        events: list[str] = []
        report = {"ok": True, "checks": [{"name": "unit-tests", "ok": True}]}
        patches = self._patches(events, report)
        (
            env_patch,
            clone_patch,
            git_patch,
            head_patch,
            push_patch,
            verify_patch,
            status_patch,
            review_patch,
            checks_patch,
            collect_patch,
            gate_patch,
            merge_patch,
            api,
            core,
        ) = patches

        with (
            env_patch,
            clone_patch,
            git_patch,
            head_patch,
            push_patch,
            verify_patch as verify_mock,
            status_patch as status_mock,
            review_patch as review_mock,
            checks_patch,
            collect_patch as collect_mock,
            gate_patch,
            merge_patch as merge_mock,
        ):
            result = publish_revert.revert_merge(
                api,
                "o/target",
                "c" * 40,
                "main",
                "target-token",
                {"alias": "target", "require_external_verify": False},
                "post-merge verify failed",
                "https://example/run/1",
                core=core,
                issue_repo="o/core",
                issue_number=7,
            )

        self.assertEqual(result["sha"], HEAD)
        self.assertEqual(
            events,
            ["verify", "push", "status", "review", "checks", "collect", "gate", "merge"],
        )
        verify_mock.assert_called_once()
        self.assertEqual(status_mock.call_args.args[3], "success")
        self.assertEqual(review_mock.call_args.args[5], HEAD)
        self.assertEqual(collect_mock.call_args.kwargs["review_run_id"], 44)
        self.assertEqual(merge_mock.call_args.args[3], HEAD)

    def test_failed_or_empty_real_verify_never_creates_success_status(self) -> None:
        for report in (
            {"ok": False, "checks": [{"name": "unit-tests", "ok": False}]},
            {"ok": False, "checks": [{"name": "unit-tests", "ok": True}]},
            {"ok": True, "checks": []},
        ):
            with self.subTest(report=report):
                events: list[str] = []
                patches = self._patches(events, report)
                (
                    env_patch,
                    clone_patch,
                    git_patch,
                    head_patch,
                    push_patch,
                    verify_patch,
                    status_patch,
                    review_patch,
                    checks_patch,
                    collect_patch,
                    gate_patch,
                    merge_patch,
                    api,
                    core,
                ) = patches
                with (
                    env_patch,
                    clone_patch,
                    git_patch,
                    head_patch,
                    push_patch,
                    verify_patch,
                    status_patch as status_mock,
                    review_patch as review_mock,
                    checks_patch,
                    collect_patch,
                    gate_patch,
                    merge_patch as merge_mock,
                ):
                    with self.assertRaisesRegex(HarnessError, "revert verify failed"):
                        publish_revert.revert_merge(
                            api,
                            "o/target",
                            "c" * 40,
                            "main",
                            "target-token",
                            {"alias": "target", "require_external_verify": False},
                            "post-merge verify failed",
                            core=core,
                            issue_repo="o/core",
                            issue_number=7,
                        )

                self.assertEqual(status_mock.call_args.args[3], "failure")
                self.assertFalse(
                    any(call.args[3] == "success" for call in status_mock.call_args_list)
                )
                review_mock.assert_not_called()
                merge_mock.assert_not_called()

    def test_verification_exception_publishes_failure_and_blocks_merge(self) -> None:
        events: list[str] = []
        report = {"ok": True, "checks": [{"name": "unit-tests", "ok": True}]}
        patches = self._patches(events, report)
        (
            env_patch,
            clone_patch,
            git_patch,
            head_patch,
            push_patch,
            verify_patch,
            status_patch,
            review_patch,
            checks_patch,
            collect_patch,
            gate_patch,
            merge_patch,
            api,
            core,
        ) = patches

        with (
            env_patch,
            clone_patch,
            git_patch,
            head_patch,
            push_patch,
            verify_patch as verify_mock,
            status_patch as status_mock,
            review_patch as review_mock,
            checks_patch,
            collect_patch,
            gate_patch,
            merge_patch as merge_mock,
        ):
            verify_mock.side_effect = RuntimeError("verify crashed")
            with self.assertRaisesRegex(HarnessError, "revert verify failed"):
                publish_revert.revert_merge(
                    api,
                    "o/target",
                    "c" * 40,
                    "main",
                    "target-token",
                    {"alias": "target", "require_external_verify": False},
                    "post-merge verify failed",
                    core=core,
                    issue_repo="o/core",
                    issue_number=7,
                )

        verify_mock.assert_called_once()
        self.assertEqual(status_mock.call_args.args[3], "failure")
        review_mock.assert_not_called()
        merge_mock.assert_not_called()

    def test_force_merge_skips_review_but_still_requires_real_verify(self) -> None:
        events: list[str] = []
        report = {"ok": True, "checks": [{"name": "unit-tests", "ok": True}]}
        patches = self._patches(events, report, force_merge=True)
        (
            env_patch,
            clone_patch,
            git_patch,
            head_patch,
            push_patch,
            verify_patch,
            status_patch,
            review_patch,
            checks_patch,
            collect_patch,
            gate_patch,
            merge_patch,
            api,
            core,
        ) = patches

        with (
            env_patch,
            clone_patch,
            git_patch,
            head_patch,
            push_patch,
            verify_patch as verify_mock,
            status_patch,
            review_patch as review_mock,
            checks_patch,
            collect_patch as collect_mock,
            gate_patch,
            merge_patch as merge_mock,
        ):
            result = publish_revert.revert_merge(
                api,
                "o/target",
                "c" * 40,
                "main",
                "target-token",
                {"alias": "target", "require_external_verify": False},
                "post-merge verify failed",
                core=core,
                issue_repo="o/core",
                issue_number=7,
            )

        verify_mock.assert_called_once()
        review_mock.assert_not_called()
        self.assertTrue(collect_mock.call_args.kwargs["force_merge"])
        merge_mock.assert_called_once()
        # Признак обхода возвращается вызывающему: тот обязан показать
        # FORCE_MERGE в отчёте issue/progress.
        self.assertTrue(result["forced"])


NEW_HEAD = "d" * 40


class RevertRecheckExternalTest(unittest.TestCase):
    """B1: recheck после смены head обязан обновить pending-маркер external.

    Без свежего маркера ``wait_for_checks`` не может доказать, что
    external/verify=success относится к новой проверке, и уходит в timeout
    («cannot be proven fresh: no pending marker»).
    """

    def _run_recheck(self, pending_for_new_head: dict):
        api = mock.Mock()
        api.create_pull.return_value = {
            "number": 9,
            "html_url": "https://example/pr/9",
        }
        api.pull_files.return_value = [{"filename": "reverted.py"}]
        api.get_pull.return_value = {"number": 9, "state": "open"}
        api.check_runs.return_value = []

        def harness_status() -> dict:
            return {
                "context": CONTEXT,
                "state": "success",
                "creator": {"login": "free-autonomy-harness-bot[bot]"},
            }

        def external_status(created_at: str) -> dict:
            return {
                "id": 22,
                "context": EXTERNAL_CONTEXT,
                "state": "success",
                "created_at": created_at,
                "creator": {"login": "free-autonomy-harness-bot[bot]"},
            }

        statuses = {
            HEAD: [harness_status(), external_status("2026-12-05T12:00:01Z")],
            NEW_HEAD: [harness_status(), external_status("2026-12-05T12:00:59Z")],
        }
        api.commit_statuses.side_effect = lambda repo, sha: statuses.get(sha, [])

        events: list[tuple] = []

        def fake_set_status(
            api_, repo_, sha_, state_, description_, url_=None, *, context=None
        ):
            events.append(("status", sha_, state_, context))
            if state_ != "pending":
                return {"id": 19, "created_at": "2026-12-05T11:59:59Z"}
            if sha_ == NEW_HEAD:
                return pending_for_new_head
            return {"id": 20, "created_at": "2026-12-05T12:00:00Z"}

        class RecordingVerify(FakeVerify):
            def post(self, path: str, payload: dict) -> None:
                events.append(
                    ("dispatch", payload["client_payload"]["head_sha"])
                )
                super().post(path, payload)

        captured: dict = {}
        core = mock.Mock()
        core.get_issue.return_value = {"number": 7, "labels": [], "body": ""}

        def fake_merge(api_, repo_, number_, sha_, **kwargs):
            captured["wait_checks"] = kwargs["wait_checks"]
            return {"sha": "b" * 40, "head": sha_}

        with (
            mock.patch.dict(
                os.environ,
                {
                    "VERIFY_REPO": "o/verify",
                    "VERIFY_TOKEN": "verify-token",
                    "FORCE_MERGE": "false",
                    "REVERT_WAIT_SECONDS": "1",
                },
                clear=True,
            ),
            mock.patch("publish.pr.time.sleep"),
            mock.patch.object(publish_revert, "clone_target"),
            mock.patch.object(
                publish_revert,
                "git",
                return_value=SimpleNamespace(returncode=0, stderr=""),
            ),
            mock.patch.object(publish_revert, "head_sha", return_value=HEAD),
            mock.patch.object(publish_revert, "push_branch", return_value=HEAD),
            mock.patch.object(
                publish_revert,
                "verify_revert_copy",
                return_value={
                    "ok": True,
                    "checks": [{"name": "unit-tests", "ok": True}],
                },
            ),
            mock.patch.object(
                publish_revert, "set_status", side_effect=fake_set_status
            ),
            mock.patch.object(
                publish_revert, "GitHub", return_value=RecordingVerify()
            ),
            mock.patch.object(
                publish_revert,
                "dispatch_and_wait_meta_review",
                return_value={"id": 45},
            ),
            mock.patch.object(
                publish_revert,
                "collect_premerge_inputs",
                side_effect=lambda api_, repo_, sha_, **kwargs: {
                    "head_sha": sha_,
                    "checks": [],
                    "native_tests": [],
                    "review_success": True,
                    "review_run_id": kwargs.get("review_run_id"),
                    "finished": True,
                    "force_merge": False,
                },
            ),
            mock.patch.object(
                publish_revert, "premerge_gate", return_value=(True, [])
            ),
            mock.patch.object(publish_revert, "merge_pr", side_effect=fake_merge),
        ):
            publish_revert.revert_merge(
                api,
                "o/target",
                "c" * 40,
                "main",
                "target-token",
                {
                    "alias": "target",
                    "require_external_verify": True,
                    "require_native_ci": False,
                },
                "post-merge verify failed",
                "https://example/run/1",
                core=core,
                issue_repo="o/core",
                issue_number=7,
            )
            result = captured["wait_checks"](NEW_HEAD)
        return result, events

    def test_recheck_after_head_change_sets_pending_marker_on_new_head(self) -> None:
        (ok, reason), events = self._run_recheck(
            {"id": 21, "created_at": "2026-12-05T12:00:58Z"}
        )
        self.assertTrue(ok, reason)
        # pending на новый head выставлен ДО dispatch verify-ref.
        tail = [event for event in events if event[1] == NEW_HEAD][-2:]
        self.assertEqual(
            tail,
            [
                ("status", NEW_HEAD, "pending", EXTERNAL_CONTEXT),
                ("dispatch", NEW_HEAD),
            ],
        )

    def test_recheck_after_head_change_without_marker_fails_closed(self) -> None:
        # pending без created_at: маркер недоказуем -> external не засчитывается.
        (ok, reason), _ = self._run_recheck({"id": 21})
        self.assertFalse(ok)
        self.assertIn("no pending marker", reason)


if __name__ == "__main__":
    unittest.main()
