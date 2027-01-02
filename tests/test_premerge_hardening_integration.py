"""Integration coverage for the hardened pre-merge gate.

These tests exercise the contracts shared by publish, scaffold, chronicle and
revert: reviewer mode/identity, evidence provenance, complete PR-file
pagination, workflow permissions, and durable FORCE_MERGE reporting.
"""
from __future__ import annotations

import os
import re
import unittest
from pathlib import Path
from unittest import mock

import yaml

from publish import run as publish_run
from scripts.common import GitHub, HarnessError
from scripts.premerge_gate import (
    HARNESS_CONTEXT,
    REVIEW_MODE_LEGACY,
    REVIEW_MODE_MANUAL_CHANNEL,
    collect_premerge_inputs,
    dispatch_and_wait_meta_review,
    fetch_pull_changed_files,
    premerge_gate,
    select_review_mode,
)

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40
REVIEWER_APP_ID = "4242"
HARNESS_APP_ID = "777"


def channel_status(
    name: str = HARNESS_CONTEXT,
    *,
    sha: str = SHA,
    creator: str = "free-autonomy-harness-bot[bot]",
) -> dict:
    return {
        "context": name,
        "state": "success",
        "sha": sha,
        "creator": {"login": creator},
    }


def native_check(name: str = "test", *, repo: str = "o/target", sha: str = SHA) -> dict:
    return {
        "id": 10,
        "name": name,
        "status": "completed",
        "conclusion": "success",
        "head_sha": sha,
        "app": {"id": 15368, "slug": "github-actions"},
        "details_url": f"https://github.com/{repo}/actions/runs/10",
    }


def review_check(run_id: int = 11, *, repo: str = "o/verify", sha: str = SHA) -> dict:
    return {
        "id": run_id,
        "name": "meta-review",
        "status": "completed",
        "conclusion": "success",
        "head_sha": sha,
        "app": {"id": int(REVIEWER_APP_ID), "slug": "reviewer"},
        "details_url": f"https://github.com/{repo}/actions/runs/{run_id}",
    }


class EvidenceApi:
    def __init__(self, *, statuses: list[dict] | None = None, checks: list[dict] | None = None):
        self.statuses = statuses or []
        self.checks = checks or []

    def combined_status(self, repo: str, sha: str) -> dict:
        return {"statuses": list(self.statuses)}

    def check_runs(self, repo: str, sha: str) -> list[dict]:
        return list(self.checks)


class ReviewTarget:
    def __init__(self, sequences: list[list[dict]]) -> None:
        self.sequences = list(sequences)

    def check_runs(self, repo: str, sha: str) -> list[dict]:
        if len(self.sequences) > 1:
            return self.sequences.pop(0)
        return self.sequences[0]


class ReviewVerify:
    def __init__(self) -> None:
        self.posts: list[tuple[str, dict]] = []

    def post(self, path: str, payload: dict) -> None:
        self.posts.append((path, payload))


class ReviewContractTest(unittest.TestCase):
    def test_local_kernel_branch_keeps_legacy_contract(self) -> None:
        self.assertEqual(
            select_review_mode(
                issue_repo="o/core",
                target_repo="o/core",
                branch="harness/issue-42",
                issue_number=42,
            ),
            REVIEW_MODE_LEGACY,
        )

    def test_cross_repo_leaf_and_non_kernel_branches_use_manual_channel(self) -> None:
        cases = [
            ("o/core", "o/leaf", "harness/issue-42"),
            ("o/core", "o/core", "harness/issue-42-extra"),
            ("o/core", "o/core", "harness/scaffold-pages"),
        ]
        for issue_repo, target_repo, branch in cases:
            with self.subTest(issue_repo=issue_repo, target_repo=target_repo, branch=branch):
                self.assertEqual(
                    select_review_mode(
                        issue_repo=issue_repo,
                        target_repo=target_repo,
                        branch=branch,
                        issue_number=42,
                    ),
                    REVIEW_MODE_MANUAL_CHANNEL,
                )

    def test_manual_channel_dispatch_has_explicit_context(self) -> None:
        target = ReviewTarget([[], [review_check()]])
        verify = ReviewVerify()
        with mock.patch("scripts.premerge_gate.GitHub", return_value=verify):
            result = dispatch_and_wait_meta_review(
                target,
                "o/verify",
                "verify-token",
                "o/leaf",
                9,
                SHA,
                timeout=1,
                poll=0,
                reviewer_app_id=REVIEWER_APP_ID,
                mode=REVIEW_MODE_MANUAL_CHANNEL,
                channel_id="leaf",
                issue_repo="o/core",
                issue_number=42,
                head_ref="harness/issue-42",
            )
        self.assertEqual(result["id"], 11)
        self.assertEqual(
            verify.posts[0][1]["client_payload"],
            {
                "repo": "o/leaf",
                "pr": 9,
                "head_sha": SHA,
                "mode": REVIEW_MODE_MANUAL_CHANNEL,
                "channel_id": "leaf",
                "issue_repo": "o/core",
                "issue_number": 42,
            },
        )

    def test_legacy_contract_rejects_non_exact_kernel_branch(self) -> None:
        verify = ReviewVerify()
        with mock.patch("scripts.premerge_gate.GitHub", return_value=verify):
            with self.assertRaisesRegex(HarnessError, "exact harness/issue"):
                dispatch_and_wait_meta_review(
                    ReviewTarget([[]]),
                    "o/verify",
                    "verify-token",
                    "o/core",
                    7,
                    SHA,
                    timeout=0,
                    poll=0,
                    reviewer_app_id=REVIEWER_APP_ID,
                    mode=REVIEW_MODE_LEGACY,
                    issue_repo="o/core",
                    issue_number=7,
                    head_ref="harness/issue-7-extra",
                )
        self.assertEqual(verify.posts, [])

    def test_manual_channel_rejects_uppercase_channel_id(self) -> None:
        verify = ReviewVerify()
        with mock.patch("scripts.premerge_gate.GitHub", return_value=verify):
            with self.assertRaisesRegex(HarnessError, "strict lowercase channel_id"):
                dispatch_and_wait_meta_review(
                    ReviewTarget([[]]),
                    "o/verify",
                    "verify-token",
                    "o/leaf",
                    9,
                    SHA,
                    timeout=0,
                    poll=0,
                    reviewer_app_id=REVIEWER_APP_ID,
                    mode=REVIEW_MODE_MANUAL_CHANNEL,
                    channel_id="Leaf",
                    head_ref="harness/leaf",
                )
        self.assertEqual(verify.posts, [])


class MergeGiveUpGuardTest(unittest.TestCase):
    def test_direct_forced_merge_cannot_bypass_give_up(self) -> None:
        core = mock.Mock()
        core.get_issue.return_value = {"labels": [{"name": "harness:give-up"}]}
        with (
            mock.patch.object(publish_run, "premerge_gate", return_value=(True, [])),
            mock.patch.object(publish_run, "merge_pr") as merge,
        ):
            with self.assertRaisesRegex(HarnessError, "merge blocked.*give-up"):
                publish_run.merge_pr_with_gate(
                    mock.Mock(),
                    "o/target",
                    7,
                    SHA,
                    core=core,
                    issue_repo="o/core",
                    issue_number=42,
                    gate_inputs={"head_sha": SHA, "force_merge": True},
                )
        merge.assert_not_called()

    def test_direct_merge_live_label_read_failure_is_fail_closed(self) -> None:
        core = mock.Mock()
        core.get_issue.side_effect = HarnessError("live read unavailable")
        with (
            mock.patch.object(publish_run, "premerge_gate", return_value=(True, [])),
            mock.patch.object(publish_run, "merge_pr") as merge,
        ):
            with self.assertRaisesRegex(HarnessError, "merge blocked.*live labels"):
                publish_run.merge_pr_with_gate(
                    mock.Mock(),
                    "o/target",
                    7,
                    SHA,
                    core=core,
                    issue_repo="o/core",
                    issue_number=42,
                    gate_inputs={"head_sha": SHA, "force_merge": False},
                )
        merge.assert_not_called()


class ProvenanceTest(unittest.TestCase):
    def test_untrusted_named_status_cannot_satisfy_channel(self) -> None:
        api = EvidenceApi(
            statuses=[channel_status(creator="attacker[bot]")],
            checks=[native_check()],
        )
        inputs = collect_premerge_inputs(
            api,
            "o/target",
            SHA,
            finished=True,
            force_merge=False,
        )
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any(HARNESS_CONTEXT in reason for reason in reasons), reasons)

    def test_status_for_another_sha_cannot_satisfy_channel(self) -> None:
        api = EvidenceApi(statuses=[channel_status(sha="b" * 40)], checks=[native_check()])
        inputs = collect_premerge_inputs(
            api,
            "o/target",
            SHA,
            finished=True,
            force_merge=False,
        )
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any(HARNESS_CONTEXT in reason for reason in reasons), reasons)

    def test_native_actions_app_cannot_impersonate_named_channel(self) -> None:
        api = EvidenceApi(
            checks=[
                native_check(HARNESS_CONTEXT),
                native_check("test"),
            ]
        )
        with mock.patch.dict(os.environ, {"HARNESS_APP_ID": HARNESS_APP_ID}, clear=True):
            inputs = collect_premerge_inputs(
                api,
                "o/target",
                SHA,
                finished=True,
                force_merge=False,
            )
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any(HARNESS_CONTEXT in reason for reason in reasons), reasons)
        self.assertEqual([item["name"] for item in inputs["native_tests"]], ["test"])

    def test_explicit_harness_app_can_publish_named_channel_check(self) -> None:
        harness_check = {
            "id": 12,
            "name": HARNESS_CONTEXT,
            "status": "completed",
            "conclusion": "success",
            "head_sha": SHA,
            "app": {"id": int(HARNESS_APP_ID), "slug": "harness-bot"},
            "details_url": "https://github.com/o/target/actions/runs/12",
        }
        api = EvidenceApi(checks=[harness_check, native_check(), review_check()])
        with mock.patch.dict(os.environ, {"HARNESS_APP_ID": HARNESS_APP_ID}, clear=True):
            inputs = collect_premerge_inputs(
                api,
                "o/target",
                SHA,
                finished=True,
                force_merge=False,
                review_run_id=11,
                review_repo="o/verify",
                reviewer_app_id=REVIEWER_APP_ID,
            )
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)

    def test_foreign_source_check_is_not_native_evidence(self) -> None:
        api = EvidenceApi(checks=[native_check(repo="o/other")])
        inputs = collect_premerge_inputs(
            api,
            "o/target",
            SHA,
            finished=True,
            force_merge=False,
        )
        self.assertEqual(inputs["native_tests"], [])
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("native_tests" in reason for reason in reasons), reasons)

    def test_skipped_optional_native_job_is_not_required(self) -> None:
        register = native_check("register")
        register["conclusion"] = "skipped"
        api = EvidenceApi(
            statuses=[channel_status()],
            checks=[register, native_check("test"), review_check()],
        )
        inputs = collect_premerge_inputs(
            api,
            "o/target",
            SHA,
            finished=True,
            force_merge=False,
            review_run_id=11,
            review_repo="o/verify",
            reviewer_app_id=REVIEWER_APP_ID,
        )
        self.assertNotIn("register", [item["name"] for item in inputs["checks"]])
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)

    def test_skipped_native_test_still_blocks(self) -> None:
        skipped_test = native_check("test")
        skipped_test["conclusion"] = "skipped"
        api = EvidenceApi(statuses=[channel_status()], checks=[skipped_test])
        inputs = collect_premerge_inputs(
            api,
            "o/target",
            SHA,
            finished=True,
            force_merge=False,
        )
        self.assertEqual(
            [item["conclusion"] for item in inputs["native_tests"]], ["skipped"]
        )
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(
            any("native_tests" in reason for reason in reasons), reasons
        )

    def test_skipped_harness_channel_still_blocks(self) -> None:
        harness_check = {
            "id": 12,
            "name": HARNESS_CONTEXT,
            "status": "completed",
            "conclusion": "skipped",
            "head_sha": SHA,
            "app": {"id": int(HARNESS_APP_ID), "slug": "harness-bot"},
            "details_url": "https://github.com/o/target/actions/runs/12",
        }
        api = EvidenceApi(checks=[harness_check, native_check()])
        with mock.patch.dict(os.environ, {"HARNESS_APP_ID": HARNESS_APP_ID}, clear=True):
            inputs = collect_premerge_inputs(
                api,
                "o/target",
                SHA,
                finished=True,
                force_merge=False,
            )
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(
            any(HARNESS_CONTEXT in reason for reason in reasons), reasons
        )

    def test_reviewer_run_with_wrong_app_id_is_not_review_success(self) -> None:
        wrong = review_check()
        wrong["app"] = {"id": 999, "slug": "reviewer"}
        api = EvidenceApi(checks=[wrong, native_check()])
        inputs = collect_premerge_inputs(
            api,
            "o/target",
            SHA,
            finished=True,
            force_merge=False,
            review_run_id=11,
            review_repo="o/verify",
            reviewer_app_id=REVIEWER_APP_ID,
        )
        self.assertFalse(inputs["review_success"])
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("review_success" in reason for reason in reasons), reasons)


class PaginationTest(unittest.TestCase):
    class PagedGitHub(GitHub):
        def __init__(self, pages: list[object]) -> None:
            self.pages = pages
            self.paths: list[str] = []

        def get(self, path: str, **kwargs: object) -> object:
            self.paths.append(path)
            match = re.search(r"[?&]page=(\d+)", path)
            page = int(match.group(1)) if match else 1
            return self.pages[page - 1]

    def test_pull_files_reads_every_page(self) -> None:
        first = [{"filename": f"file-{index}.txt"} for index in range(100)]
        second = [{"filename": "file-100.txt"}]
        api = self.PagedGitHub([first, second])
        files = api.pull_files("o/target", 7)
        self.assertEqual(len(files), 101)
        self.assertEqual(len(api.paths), 2)
        self.assertIn("per_page=100&page=1", api.paths[0])
        self.assertIn("per_page=100&page=2", api.paths[1])

    def test_pull_files_fails_when_page_budget_is_exhausted(self) -> None:
        api = self.PagedGitHub([[{"filename": f"file-{index}.txt"} for index in range(100)]])
        with self.assertRaisesRegex(HarnessError, "pagination exceeded"):
            api.pull_files("o/target", 7, max_pages=1)

    def test_fetch_rejects_count_mismatch_duplicate_and_empty_lists(self) -> None:
        class FilesApi:
            def __init__(self, files: list[dict]) -> None:
                self.files = files

            def pull_files(self, repo: str, number: int, *, max_pages: int = 100) -> list[dict]:
                return self.files

        with self.assertRaisesRegex(HarnessError, "incomplete"):
            fetch_pull_changed_files(
                FilesApi([{"filename": "a.py"}]),
                "o/target",
                7,
                expected_count=2,
            )
        with self.assertRaisesRegex(HarnessError, "duplicates"):
            fetch_pull_changed_files(
                FilesApi([{"filename": "a.py"}, {"filename": "a.py"}]),
                "o/target",
                7,
            )
        with self.assertRaisesRegex(HarnessError, "no provable changed files"):
            fetch_pull_changed_files(FilesApi([]), "o/target", 7)


class WorkflowContractTest(unittest.TestCase):
    def _workflow(self, name: str) -> dict:
        return yaml.safe_load(
            (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        )

    def _step(self, workflow: dict, name: str) -> dict:
        steps = next(iter(workflow["jobs"].values()))["steps"]
        return next(step for step in steps if step.get("name") == name)

    def _assert_runtime_contract(
        self,
        workflow: dict,
        *,
        target_step: str,
        verify_step: str,
        run_step: str,
    ) -> None:
        target = self._step(workflow, target_step)["with"]
        self.assertEqual(target["permission-checks"], "read")
        self.assertEqual(target["permission-actions"], "read")
        verify = self._step(workflow, verify_step)["with"]
        self.assertEqual(verify["permission-contents"], "write")
        runtime = self._step(workflow, run_step)["env"]
        self.assertEqual(
            runtime["META_REVIEW_APP_ID"],
            "${{ secrets.REVIEWER_APP_ID || secrets.APP_ID }}",
        )
        self.assertEqual(runtime["HARNESS_APP_ID"], "${{ secrets.APP_ID }}")
        self.assertEqual(runtime["META_REVIEW_WAIT_SECONDS"], "1800")

    def test_publish_wires_reviewer_identity_permissions_and_budget(self) -> None:
        workflow = self._workflow("publish.yml")
        self.assertEqual(
            next(iter(workflow["jobs"].values()))["timeout-minutes"], 150
        )
        self._assert_runtime_contract(
            workflow,
            target_step="Target token (write, PR, statuses)",
            verify_step="Verify token (dispatch external check and meta-review)",
            run_step="Publish",
        )

    def test_scaffold_wires_reviewer_and_check_read_permissions(self) -> None:
        workflow = self._workflow("scaffold.yml")
        self.assertEqual(
            next(iter(workflow["jobs"].values()))["timeout-minutes"], 75
        )
        self._assert_runtime_contract(
            workflow,
            target_step="Target token (contents write)",
            verify_step="Verify token (dispatch external check and meta-review)",
            run_step="Scaffold",
        )

    def test_chronicle_wires_reviewer_and_check_read_permissions(self) -> None:
        workflow = self._workflow("chronicle.yml")
        self.assertEqual(
            next(iter(workflow["jobs"].values()))["timeout-minutes"], 15
        )
        target = self._step(workflow, "Chronicle write token")["with"]
        self.assertEqual(target["permission-contents"], "write")
        self.assertEqual(target["permission-pull-requests"], "write")
        self.assertEqual(target["permission-checks"], "read")
        # statuses: write — аттестация harness/verify после свежего
        # успешного meta-review (scripts/chronicle.py merge_chronicle_pr).
        self.assertEqual(target["permission-statuses"], "write")
        self.assertNotIn("permission-actions", target)
        verify = self._step(workflow, "Verify token (dispatch meta-review)")["with"]
        self.assertEqual(verify["permission-contents"], "write")
        runtime = self._step(workflow, "Publish to chronicle repo (branch + PR)")["env"]
        self.assertEqual(
            runtime["META_REVIEW_APP_ID"],
            "${{ secrets.REVIEWER_APP_ID || secrets.APP_ID }}",
        )
        self.assertEqual(runtime["HARNESS_APP_ID"], "${{ secrets.APP_ID }}")
        self.assertEqual(runtime["META_REVIEW_WAIT_SECONDS"], "600")


class ForceReportingTest(unittest.TestCase):
    def test_original_and_revert_force_evidence_are_both_retained(self) -> None:
        issue_notes, stage_notes = publish_run.forced_merge_evidence(
            merge_forced=True,
            forced_revert=True,
        )
        self.assertEqual(len(issue_notes), 2)
        self.assertIn("исходный merge", issue_notes[0])
        self.assertIn("revert merge", issue_notes[1])
        self.assertEqual(len(stage_notes), 2)

    def test_failure_report_keeps_force_evidence_in_issue_and_progress(self) -> None:
        issue_notes, stage_notes = publish_run.forced_merge_evidence(
            merge_forced=True,
            forced_revert=True,
        )
        # Production puts bypass notes before the (possibly truncated) failure
        # reason, so a long error cannot erase the evidence.
        reason = "\n".join([*issue_notes, "post-merge verify failed", "x" * 7000])
        core = mock.Mock()
        core.get_variable.return_value = "0"
        # #298: record_failure перечитывает live-лейблы (give-up guard).
        core.get_issue.return_value = {
            "number": 5,
            "labels": [{"name": "harness:publish"}],
        }
        with mock.patch.object(publish_run, "upsert_progress") as progress, mock.patch.object(
            publish_run, "increment_failure", return_value=1
        ):
            publish_run.record_failure(
                core,
                "o/core",
                5,
                reason,
                stage_detail="; ".join(stage_notes),
            )
        progress_detail = progress.call_args.kwargs["merge"]["detail"]
        self.assertIn("FORCE_MERGE", progress_detail)
        bodies = [call.args[2] for call in core.comment.call_args_list]
        failure_body = next(body for body in bodies if "Harness: ошибка" in body)
        self.assertIn("исходный merge", failure_body)
        self.assertIn("revert merge", failure_body)


if __name__ == "__main__":
    unittest.main()
