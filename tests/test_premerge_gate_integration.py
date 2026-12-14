"""Both publish merge paths must pass through the shared pre-merge gate."""
from __future__ import annotations

import io
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from publish import revert as publish_revert
from publish import run as publish_run
from scripts.common import HarnessError
from scripts.premerge_gate import collect_premerge_inputs, premerge_gate


SHA = "b" * 40
REVIEWER_APP_ID = "4242"


def channel_status(name: str, *, sha: str = SHA) -> dict:
    return {
        "context": name,
        "state": "success",
        "sha": sha,
        "creator": {"login": "free-autonomy-harness-bot[bot]"},
    }


def native_status(name: str, *, sha: str = SHA) -> dict:
    return {
        "context": name,
        "state": "success",
        "sha": sha,
        "creator": {"login": "github-actions[bot]"},
    }


class FakeApi:
    def combined_status(self, repo: str, sha: str) -> dict:
        return {
            "statuses": [
                channel_status("harness/verify", sha=sha),
                channel_status("external/verify", sha=sha),
            ]
        }

    def check_runs(self, repo: str, sha: str) -> list[dict]:
        return [
            {
                "id": 10,
                "name": "test",
                "status": "completed",
                "conclusion": "success",
                "head_sha": sha,
                "app": {"id": 15368, "slug": "github-actions"},
                "details_url": f"https://github.com/{repo}/actions/runs/10",
            },
            {
                "id": 11,
                "name": "meta-review",
                "status": "completed",
                "conclusion": "success",
                "head_sha": sha,
                "app": {"id": int(REVIEWER_APP_ID), "slug": "reviewer"},
                "details_url": "https://github.com/o/verify/actions/runs/11",
            },
        ]


class PremergeInputCollectionTest(unittest.TestCase):
    def test_collects_native_test_and_review_from_same_head(self) -> None:
        inputs = collect_premerge_inputs(
            FakeApi(),
            "o/target",
            "b" * 40,
            finished=True,
            force_merge=False,
            review_run_id=11,
            review_repo="o/verify",
            reviewer_app_id=REVIEWER_APP_ID,
        )
        self.assertEqual(inputs["head_sha"], "b" * 40)
        self.assertTrue(inputs["review_success"])
        self.assertEqual(len(inputs["native_tests"]), 1)
        self.assertTrue(inputs["native_tests"][0]["ok"])

    def test_manifest_flags_are_passed_through(self) -> None:
        inputs = collect_premerge_inputs(
            FakeApi(),
            "o/target",
            "b" * 40,
            finished=True,
            force_merge=False,
            review_run_id=11,
            review_repo="o/verify",
            reviewer_app_id=REVIEWER_APP_ID,
            require_native_ci=False,
            require_external=True,
        )
        self.assertFalse(inputs["require_native_ci"])
        self.assertTrue(inputs["require_external"])
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)

    def test_foreign_check_run_is_never_native_ci(self) -> None:
        """Check run чужого репозитория (verifier, mirror) не закрывает
        требование нативного CI — только нативный workflow target'а."""
        sha = "b" * 40

        class ForeignApi(FakeApi):
            def check_runs(self, repo: str, ref: str) -> list[dict]:
                return [
                    {
                        "name": "test",
                        "status": "completed",
                        "conclusion": "success",
                        "head_sha": ref,
                        "app": {"id": 15368, "slug": "github-actions"},
                        "details_url": "https://github.com/o/verify/actions/runs/1",
                    },
                ]

        inputs = collect_premerge_inputs(
            ForeignApi(), "o/target", sha, finished=True, force_merge=False
        )
        # Чужая «test»-проверка не является доверенным native-свидетельством:
        # единственная test-проверка чужая → gate блокирует.
        self.assertEqual(inputs["native_tests"], [])
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("native_tests" in reason for reason in reasons))

    def test_native_check_run_of_the_target_repo_satisfies_native_ci(self) -> None:
        sha = "b" * 40

        class NativeApi(FakeApi):
            def check_runs(self, repo: str, ref: str) -> list[dict]:
                return [
                    {
                        "name": "test",
                        "status": "completed",
                        "conclusion": "success",
                        "head_sha": ref,
                        "app": {"id": 15368, "slug": "github-actions"},
                        "details_url": f"https://github.com/{repo}/actions/runs/2",
                    },
                    {
                        "id": 11,
                        "name": "meta-review",
                        "status": "completed",
                        "conclusion": "success",
                        "head_sha": ref,
                        "app": {"id": int(REVIEWER_APP_ID), "slug": "reviewer"},
                        "details_url": "https://github.com/o/verify/actions/runs/11",
                    },
                ]

        inputs = collect_premerge_inputs(
            NativeApi(),
            "o/target",
            sha,
            finished=True,
            force_merge=False,
            review_run_id=11,
            review_repo="o/verify",
            reviewer_app_id=REVIEWER_APP_ID,
        )
        self.assertEqual(
            [check["name"] for check in inputs["native_tests"]], ["test"]
        )
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)

    def test_status_named_test_counts_as_native_evidence(self) -> None:
        """Native CI виден и в статусах: test-контекст статуса — нативное
        свидетельство (в отличие от named-каналов harness/external)."""

        class StatusApi(FakeApi):
            def combined_status(self, repo: str, sha: str) -> dict:
                return {
                    "statuses": [
                        channel_status("harness/verify"),
                        channel_status("external/verify"),
                        native_status("coverage"),
                    ]
                }

            def check_runs(self, repo: str, sha: str) -> list[dict]:
                return [
                    {
                        "id": 11,
                        "name": "meta-review",
                        "status": "completed",
                        "conclusion": "success",
                        "head_sha": sha,
                        "app": {"id": int(REVIEWER_APP_ID), "slug": "reviewer"},
                        "details_url": "https://github.com/o/verify/actions/runs/11",
                    },
                ]

        inputs = collect_premerge_inputs(
            StatusApi(),
            "o/target",
            "b" * 40,
            finished=True,
            force_merge=False,
            review_run_id=11,
            review_repo="o/verify",
            reviewer_app_id=REVIEWER_APP_ID,
        )
        self.assertEqual(
            [check["name"] for check in inputs["native_tests"]], ["coverage"]
        )
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)

    def test_immune_paths_block_merge_of_touching_pr(self) -> None:
        class KernelApi(FakeApi):
            def check_runs(self, repo: str, sha: str) -> list[dict]:
                return super().check_runs(repo, sha) + [
                    {
                        "name": "test",
                        "status": "completed",
                        "conclusion": "success",
                    }
                ]

        inputs = collect_premerge_inputs(
            KernelApi(),
            "o/target",
            "b" * 40,
            finished=True,
            force_merge=False,
            changed_files=["scripts/common.py", "manage-settings/scripts/kernel_merge.py"],
            immune_paths=["manage-settings/", "verify/"],
        )
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(
            any("immune paths touched" in reason for reason in reasons), reasons
        )


class RealisticShapeTest(unittest.TestCase):
    """Real GitHub shapes: list statuses have creator but no per-status sha;
    combined statuses have neither; check-run details_url carry /job/<id>."""

    class RealisticApi:
        def commit_statuses(self, repo: str, sha: str) -> list[dict]:
            # GET /commits/{sha}/statuses shape: creator present, sha absent.
            return [
                {
                    "context": "harness/verify",
                    "state": "success",
                    "creator": {"login": "free-autonomy-harness-bot[bot]"},
                },
                {
                    "context": "external/verify",
                    "state": "success",
                    "creator": {"login": "free-autonomy-harness-bot[bot]"},
                },
                {
                    "context": "coverage",
                    "state": "success",
                    "creator": {"login": "github-actions[bot]"},
                },
            ]

        def combined_status(self, repo: str, sha: str) -> dict:
            # Real combined shape: top-level sha only, no creator/sha per
            # status.  Collect must NOT use this when the list endpoint
            # is available — otherwise no evidence could ever be trusted.
            return {
                "sha": sha,
                "statuses": [
                    {"context": "harness/verify", "state": "success"},
                ],
            }

        def check_runs(self, repo: str, sha: str) -> list[dict]:
            return [
                {
                    "id": 10,
                    "name": "test",
                    "status": "completed",
                    "conclusion": "success",
                    "head_sha": sha,
                    "app": {"id": 15368, "slug": "github-actions"},
                    "details_url": f"https://github.com/{repo}/actions/runs/10/job/999",
                },
                {
                    "id": 11,
                    "name": "meta-review",
                    "status": "completed",
                    "conclusion": "success",
                    "head_sha": sha,
                    "app": {"id": int(REVIEWER_APP_ID), "slug": "reviewer"},
                    "details_url": (
                        "https://github.com/o/verify/actions/runs/11/job/888/attempts/1"
                    ),
                },
            ]

    def test_list_statuses_without_sha_and_job_details_urls_pass_gate(self) -> None:
        inputs = collect_premerge_inputs(
            self.RealisticApi(),
            "o/target",
            "b" * 40,
            finished=True,
            force_merge=False,
            review_run_id=11,
            review_repo="o/verify",
            reviewer_app_id=REVIEWER_APP_ID,
        )
        self.assertTrue(inputs["review_success"])
        # Native status (coverage, no per-status sha) + native check run
        # (details_url с /job/) both count, with endpoint-bound head_sha.
        self.assertEqual(
            sorted(item["name"] for item in inputs["native_tests"]),
            ["coverage", "test"],
        )
        for record in inputs["checks"] + inputs["native_tests"]:
            self.assertEqual(record.get("head_sha"), "b" * 40, record)
        ok, reasons = premerge_gate(inputs)
        self.assertTrue(ok, reasons)

    def test_list_status_without_creator_is_not_trusted(self) -> None:
        class CreatorlessApi(self.RealisticApi):
            def commit_statuses(self, repo: str, sha: str) -> list[dict]:
                # Combined-endpoint shape served by the list method: no
                # creator at all -> channel evidence must fail closed.
                return [{"context": "harness/verify", "state": "success"}]

        inputs = collect_premerge_inputs(
            CreatorlessApi(),
            "o/target",
            "b" * 40,
            finished=True,
            force_merge=False,
            review_run_id=11,
            review_repo="o/verify",
            reviewer_app_id=REVIEWER_APP_ID,
        )
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("harness/verify" in reason for reason in reasons), reasons)

    def test_incomplete_changed_files_through_collect_blocks_gate(self) -> None:
        inputs = collect_premerge_inputs(
            self.RealisticApi(),
            "o/target",
            "b" * 40,
            finished=True,
            force_merge=False,
            review_run_id=11,
            review_repo="o/verify",
            reviewer_app_id=REVIEWER_APP_ID,
            changed_files=["src/app.py"],
            changed_files_complete=False,
            immune_paths=["manage-settings/", "verify/"],
        )
        self.assertFalse(inputs["changed_files_complete"])
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(
            any("changed files are unknown" in reason for reason in reasons), reasons
        )


class NamedChannelGateTest(unittest.TestCase):
    def test_missing_harness_verify_blocks_even_with_green_checks(self) -> None:
        inputs = {
            "head_sha": "b" * 40,
            "checks": [{"name": "unit-tests", "ok": True}],
            "native_tests": [{"name": "unit-tests", "ok": True}],
            "review_success": True,
            "finished": True,
            "force_merge": False,
        }
        ok, reasons = premerge_gate(inputs)
        self.assertFalse(ok)
        self.assertTrue(any("harness/verify" in reason for reason in reasons))


class PublishMergeGateTest(unittest.TestCase):
    def test_publish_merge_is_not_called_for_a_different_head(self) -> None:
        with (
            mock.patch.object(publish_run, "premerge_gate") as gate,
            mock.patch.object(publish_run, "merge_pr") as merge,
        ):
            with self.assertRaisesRegex(HarnessError, "head_sha does not match"):
                publish_run.merge_pr_with_gate(
                    mock.Mock(),
                    "o/target",
                    7,
                    "d" * 40,
                    gate_inputs={"head_sha": "c" * 40},
                )
        gate.assert_not_called()
        merge.assert_not_called()

    def test_publish_merge_is_not_called_when_gate_blocks(self) -> None:
        with (
            mock.patch.object(
                publish_run,
                "premerge_gate",
                return_value=(False, ["review_success is not true"]),
            ),
            mock.patch.object(publish_run, "merge_pr") as merge,
            mock.patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            with self.assertRaises(HarnessError) as ctx:
                publish_run.merge_pr_with_gate(
                    mock.Mock(),
                    "o/target",
                    7,
                    "c" * 40,
                    gate_inputs={"head_sha": "c" * 40},
                )
        merge.assert_not_called()
        # Структурированный вердикт не теряется: ok/forced/reasons видны
        # и в сообщении исключения, и в stderr прогона.
        message = str(ctx.exception)
        self.assertIn("premerge gate blocked merge", message)
        self.assertIn('"ok": false', message)
        self.assertIn("review_success is not true", message)
        self.assertIn("premerge_gate=", message)
        self.assertIn("premerge_gate=", err.getvalue())

    def test_publish_merge_is_called_only_after_gate_passes(self) -> None:
        with (
            mock.patch.object(
                publish_run,
                "premerge_gate",
                return_value=(True, []),
            ) as gate,
            mock.patch.object(
                publish_run,
                "merge_pr",
                return_value={"sha": "d" * 40},
            ) as merge,
        ):
            result = publish_run.merge_pr_with_gate(
                mock.Mock(),
                "o/target",
                7,
                "c" * 40,
                gate_inputs={"head_sha": "c" * 40},
            )
        self.assertEqual(result["sha"], "d" * 40)
        gate.assert_called_once()
        merge.assert_called_once()

    def test_forced_merge_is_visible_in_the_merge_report(self) -> None:
        with mock.patch.object(
            publish_run,
            "merge_pr",
            return_value={"sha": "d" * 40},
        ) as merge:
            publish_run.merge_pr_with_gate(
                mock.Mock(),
                "o/target",
                7,
                "c" * 40,
                gate_inputs={
                    "head_sha": "c" * 40,
                    "force_merge": True,
                },
                message="ordinary report",
            )
        self.assertIn("FORCE_MERGE", merge.call_args.kwargs["message"])


class RevertMergeGateTest(unittest.TestCase):
    def test_revert_merge_is_not_called_when_gate_blocks(self) -> None:
        with (
            mock.patch.object(
                publish_revert,
                "premerge_gate",
                return_value=(False, ["native_tests are missing"]),
            ),
            mock.patch.object(publish_revert, "merge_pr") as merge,
            mock.patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            with self.assertRaises(HarnessError) as ctx:
                publish_revert.merge_pr_with_gate(
                    mock.Mock(),
                    "o/target",
                    8,
                    "e" * 40,
                    gate_inputs={"head_sha": "e" * 40},
                )
        merge.assert_not_called()
        message = str(ctx.exception)
        self.assertIn("premerge gate blocked revert merge", message)
        self.assertIn('"ok": false', message)
        self.assertIn("native_tests are missing", message)
        self.assertIn("premerge_gate=", message)
        self.assertIn("premerge_gate=", err.getvalue())

    def test_revert_merge_is_called_only_after_gate_passes(self) -> None:
        with (
            mock.patch.object(
                publish_revert,
                "premerge_gate",
                return_value=(True, []),
            ) as gate,
            mock.patch.object(
                publish_revert,
                "merge_pr",
                return_value={"sha": "f" * 40},
            ) as merge,
        ):
            result = publish_revert.merge_pr_with_gate(
                mock.Mock(),
                "o/target",
                8,
                "e" * 40,
                gate_inputs={"head_sha": "e" * 40},
            )
        self.assertEqual(result["sha"], "f" * 40)
        gate.assert_called_once()
        merge.assert_called_once()


class ForcedMergeReportTest(unittest.TestCase):
    """Bypass FORCE_MERGE обязан быть виден в issue и в progress-блоке."""

    def test_record_success_reports_force_merge(self) -> None:
        core = mock.Mock()
        pr = {"number": 7, "html_url": "https://example/pr/7"}
        with mock.patch.object(publish_run, "upsert_progress") as progress:
            publish_run.record_success(
                core,
                "o/core",
                5,
                pr=pr,
                route="default",
                files=["a.txt"],
                verify_report={"ok": True, "checks": [{"name": "unit-tests", "ok": True}]},
                external_enabled=False,
                forced=True,
            )
        self.assertIn("FORCE_MERGE", progress.call_args.kwargs["merge"]["detail"])
        body = core.comment.call_args.args[2]
        self.assertIn("обойдён FORCE_MERGE", body)

    def test_record_success_without_force_merge_has_no_bypass_marker(self) -> None:
        core = mock.Mock()
        pr = {"number": 7, "html_url": "https://example/pr/7"}
        with mock.patch.object(publish_run, "upsert_progress") as progress:
            publish_run.record_success(
                core,
                "o/core",
                5,
                pr=pr,
                route="default",
                files=["a.txt"],
                verify_report={"ok": True, "checks": [{"name": "unit-tests", "ok": True}]},
                external_enabled=False,
            )
        self.assertNotIn("FORCE_MERGE", progress.call_args.kwargs["merge"]["detail"])
        self.assertNotIn("обойдён FORCE_MERGE", core.comment.call_args.args[2])

    def test_merge_summary_block_contains_forced_line(self) -> None:
        summary = publish_run.merge_summary_block(
            issue_title="t",
            issue_body="",
            pr={"number": 7, "html_url": "https://example/pr/7"},
            route="default",
            files=["a.txt"],
            verify_report={"ok": True, "checks": []},
            external_enabled=False,
            forced=True,
        )
        self.assertIn("обойдён FORCE_MERGE", summary)

    def test_state_finished_is_fail_closed(self) -> None:
        self.assertFalse(publish_run.state_finished(None))
        self.assertFalse(publish_run.state_finished({}))
        self.assertFalse(publish_run.state_finished({"finished": "нет"}))
        self.assertFalse(publish_run.state_finished({"finished": False}))
        self.assertFalse(publish_run.state_finished({"finished": "мусор"}))
        self.assertTrue(publish_run.state_finished({"finished": True}))
        self.assertTrue(publish_run.state_finished({"finished": "true"}))

    def test_forced_revert_note_is_reported(self) -> None:
        """Revert-merge с FORCE_MERGE возвращает признак обхода вызывающему."""
        sha = "e" * 40
        api = mock.Mock()
        api.create_pull.return_value = {"number": 9, "html_url": "https://example/pr/9"}
        with (
            mock.patch.dict(os.environ, {"FORCE_MERGE": "true"}, clear=True),
            mock.patch.object(publish_revert, "clone_target"),
            mock.patch.object(
                publish_revert,
                "git",
                return_value=SimpleNamespace(returncode=0, stderr=""),
            ),
            mock.patch.object(publish_revert, "head_sha", return_value=sha),
            mock.patch.object(publish_revert, "push_branch", return_value=sha),
            mock.patch.object(
                publish_revert,
                "verify_revert_copy",
                return_value={"ok": True, "checks": [{"name": "unit-tests", "ok": True}]},
            ),
            mock.patch.object(publish_revert, "set_status"),
            mock.patch.object(
                publish_revert, "wait_for_checks", return_value=(True, "ok")
            ),
            mock.patch.object(
                publish_revert,
                "collect_premerge_inputs",
                return_value={"head_sha": sha, "finished": True, "force_merge": True},
            ),
            mock.patch.object(publish_revert, "premerge_gate", return_value=(True, [])),
            mock.patch.object(
                publish_revert, "merge_pr", return_value={"sha": "b" * 40}
            ) as merge,
        ):
            result = publish_revert.revert_merge(
                api,
                "o/target",
                "c" * 40,
                "main",
                "target-token",
                {"alias": "target", "require_external_verify": False},
                "post-merge verify failed",
            )
        self.assertTrue(result["forced"])
        self.assertTrue(result["merge"]["premerge_gate"]["forced"])
        self.assertIn("FORCE_MERGE", merge.call_args.kwargs["message"])


if __name__ == "__main__":
    unittest.main()
