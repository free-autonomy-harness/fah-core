"""Revert gate hardening (core-audit5 P2 #2).

(a) revert-версия ``merge_pr_with_gate`` обязана иметь terminal give-up guard
    (fail-closed, как publish/run.py): give-up лейбл или ошибка live-read
    блокируют merge даже при FORCE_MERGE;
(b) ``recheck_after_head_change`` обязан заново диспатчить свежий meta-review
    на новый SHA, пересобрать gate inputs (новый head + новый review_run_id),
    заново оценить premerge gate и вернуть фактический merged head.
"""
from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest import mock

from publish import revert as publish_revert
from scripts.common import HarnessError

HEAD = "a" * 40
NEW_HEAD = "d" * 40
MERGE_SHA = "b" * 40


def _ok_report() -> dict:
    return {"ok": True, "checks": [{"name": "unit-tests", "ok": True}]}


class RevertGateGiveUpTest(unittest.TestCase):
    def _call(self, core, *, force_merge: bool = False):
        gate_inputs = {
            "head_sha": HEAD,
            "force_merge": force_merge,
            "checks": [],
            "native_tests": [],
            "review_success": True,
            "finished": True,
        }
        with (
            mock.patch.object(publish_revert, "premerge_gate", return_value=(True, [])),
            mock.patch.object(
                publish_revert, "merge_pr", return_value={"sha": MERGE_SHA, "head": HEAD}
            ) as merge,
        ):
            result = publish_revert.merge_pr_with_gate(
                mock.Mock(),
                "o/target",
                9,
                HEAD,
                core=core,
                issue_repo="o/core",
                issue_number=7,
                gate_inputs=gate_inputs,
            )
        return result, merge

    def test_give_up_label_blocks_revert_merge_even_forced(self) -> None:
        for forced in (False, True):
            with self.subTest(forced=forced):
                core = mock.Mock()
                core.get_issue.return_value = {
                    "number": 7,
                    "labels": [{"name": "harness:give-up"}],
                }
                with (
                    mock.patch.object(
                        publish_revert, "premerge_gate", return_value=(True, [])
                    ),
                    mock.patch.object(publish_revert, "merge_pr") as merge,
                ):
                    with self.assertRaisesRegex(HarnessError, "merge blocked.*give-up"):
                        publish_revert.merge_pr_with_gate(
                            mock.Mock(),
                            "o/target",
                            9,
                            HEAD,
                            core=core,
                            issue_repo="o/core",
                            issue_number=7,
                            gate_inputs={
                                "head_sha": HEAD,
                                "force_merge": forced,
                                "checks": [],
                                "native_tests": [],
                                "review_success": True,
                                "finished": True,
                            },
                        )
                merge.assert_not_called()

    def test_live_label_read_failure_fails_closed(self) -> None:
        core = mock.Mock()
        core.get_issue.side_effect = HarnessError("live read unavailable")
        with (
            mock.patch.object(publish_revert, "premerge_gate", return_value=(True, [])),
            mock.patch.object(publish_revert, "merge_pr") as merge,
        ):
            with self.assertRaisesRegex(HarnessError, "merge blocked.*live labels"):
                publish_revert.merge_pr_with_gate(
                    mock.Mock(),
                    "o/target",
                    9,
                    HEAD,
                    core=core,
                    issue_repo="o/core",
                    issue_number=7,
                    gate_inputs={
                        "head_sha": HEAD,
                        "force_merge": True,
                        "checks": [],
                        "native_tests": [],
                        "review_success": True,
                        "finished": True,
                    },
                )
        merge.assert_not_called()

    def test_missing_core_context_fails_closed(self) -> None:
        with (
            mock.patch.object(publish_revert, "premerge_gate", return_value=(True, [])),
            mock.patch.object(publish_revert, "merge_pr") as merge,
        ):
            with self.assertRaisesRegex(HarnessError, "cannot verify give-up"):
                publish_revert.merge_pr_with_gate(
                    mock.Mock(),
                    "o/target",
                    9,
                    HEAD,
                    gate_inputs={
                        "head_sha": HEAD,
                        "force_merge": False,
                        "checks": [],
                        "native_tests": [],
                        "review_success": True,
                        "finished": True,
                    },
                )
        merge.assert_not_called()

    def test_clean_give_up_state_merges_and_returns_verdict(self) -> None:
        core = mock.Mock()
        core.get_issue.return_value = {"number": 7, "labels": []}
        result, merge = self._call(core)
        merge.assert_called_once()
        self.assertIn("premerge_gate", result)


class RevertRecheckFreshReviewTest(unittest.TestCase):
    """recheck на новый SHA: свежий ревью, новые gate inputs, фактический head."""

    def _run(self, *, merge_result_head: str = NEW_HEAD):
        api = mock.Mock()
        api.create_pull.return_value = {"number": 9, "html_url": "https://example/pr/9"}
        api.pull_files.return_value = [{"filename": "reverted.py"}]
        core = mock.Mock()
        core.get_issue.return_value = {"number": 7, "labels": [], "body": ""}

        events: list[tuple] = []
        review_calls: list[tuple] = []
        collect_calls: list[dict] = []
        gate_inputs_seen: list[dict] = []
        captured: dict = {}

        def fake_review(api_, verify_repo_, token_, repo_, number_, sha_, **kwargs):
            review_calls.append((sha_, kwargs))
            events.append(("review", sha_))
            return {"id": 100 + len(review_calls)}

        def fake_collect(api_, repo_, sha_, **kwargs):
            collect_calls.append({"sha": sha_, **kwargs})
            events.append(("collect", sha_))
            return {
                "head_sha": sha_,
                "checks": [],
                "native_tests": [],
                "review_success": True,
                "review_run_id": kwargs.get("review_run_id"),
                "finished": True,
                "force_merge": False,
            }

        def fake_gate(inputs):
            gate_inputs_seen.append(dict(inputs))
            events.append(("gate", inputs.get("head_sha")))
            if inputs.get("head_sha") == NEW_HEAD:
                return True, ["rebuilt-on-new-head"]
            return True, []

        recheck_result: dict = {}

        def fake_merge(api_, repo_, number_, sha_, **kwargs):
            wait = kwargs.get("wait_checks")
            recheck_result["value"] = wait(NEW_HEAD)
            events.append(("merge", sha_))
            return {"sha": MERGE_SHA, "head": merge_result_head}

        ok_checks = (True, "ok")

        with (
            mock.patch.dict(
                os.environ,
                {
                    "VERIFY_REPO": "o/verify",
                    "VERIFY_TOKEN": "verify-token",
                    "FORCE_MERGE": "false",
                },
                clear=True,
            ),
            mock.patch.object(publish_revert, "clone_target"),
            mock.patch.object(
                publish_revert, "git",
                return_value=SimpleNamespace(returncode=0, stderr=""),
            ),
            mock.patch.object(publish_revert, "head_sha", return_value=HEAD),
            mock.patch.object(publish_revert, "push_branch", return_value=HEAD),
            mock.patch.object(
                publish_revert, "verify_revert_copy", return_value=_ok_report()
            ),
            mock.patch.object(
                publish_revert, "set_status",
                side_effect=lambda *a, **kw: {"id": 1, "created_at": "2026-12-05T12:00:00Z"},
            ),
            mock.patch.object(publish_revert, "GitHub", return_value=mock.Mock()),
            mock.patch.object(
                publish_revert, "dispatch_and_wait_meta_review", side_effect=fake_review
            ),
            mock.patch.object(
                publish_revert, "collect_premerge_inputs", side_effect=fake_collect
            ),
            mock.patch.object(publish_revert, "premerge_gate", side_effect=fake_gate),
            mock.patch.object(publish_revert, "fetch_pull_changed_files", return_value=["reverted.py"]),
            mock.patch.object(publish_revert, "merge_pr", side_effect=fake_merge),
            mock.patch.object(publish_revert, "wait_for_checks", return_value=ok_checks),
        ):
            result = publish_revert.revert_merge(
                api,
                "o/target",
                "c" * 40,
                "main",
                "target-token",
                {"alias": "target", "require_external_verify": False,
                 "require_native_ci": False},
                "post-merge verify failed",
                "https://example/run/1",
                core=core,
                issue_repo="o/core",
                issue_number=7,
            )
        recheck_ok, recheck_reason = recheck_result["value"]
        return result, recheck_ok, recheck_reason, {
            "events": events,
            "review_calls": review_calls,
            "collect_calls": collect_calls,
            "gate_inputs_seen": gate_inputs_seen,
        }

    def test_recheck_dispatches_fresh_review_and_rebuilds_gate_inputs(self) -> None:
        result, ok, reason, info = self._run()
        self.assertTrue(ok, reason)
        # Первый ревью — на исходный HEAD, второй — ровно на NEW_HEAD.
        self.assertEqual([call[0] for call in info["review_calls"]], [HEAD, NEW_HEAD])
        # collect_premerge_inputs вызван повторно на NEW_HEAD с review_run_id
        # от СВЕЖЕГО ревью (второй вызов), а не от старого.
        self.assertEqual([c["sha"] for c in info["collect_calls"]], [HEAD, NEW_HEAD])
        self.assertEqual(info["collect_calls"][-1]["review_run_id"], 102)
        self.assertEqual(info["collect_calls"][-1]["finished"], True)
        # premerge_gate повторно оценён на новых inputs и результат лёг в
        # итоговый premerge_gate-вердикт merge-результата (новый head).
        self.assertEqual(info["gate_inputs_seen"][-1]["head_sha"], NEW_HEAD)
        verdict = result["merge"]["premerge_gate"]
        self.assertEqual(verdict["head_sha"], NEW_HEAD)
        self.assertTrue(verdict["ok"])
        # Фактический merged head возвращён наружу (не старый sha).
        self.assertEqual(result["sha"], NEW_HEAD)
        self.assertEqual(result["verified_sha"], HEAD)

    def test_recheck_gate_block_blocks_merge(self) -> None:
        # Если повторный gate на новом head не проходит — merge запрещён.
        api = mock.Mock()
        api.create_pull.return_value = {"number": 9}
        api.pull_files.return_value = [{"filename": "reverted.py"}]
        core = mock.Mock()
        core.get_issue.return_value = {"number": 7, "labels": [], "body": ""}
        captured: dict = {}

        def fake_merge(api_, repo_, number_, sha_, **kwargs):
            captured["wait"] = kwargs.get("wait_checks")
            return {"sha": MERGE_SHA, "head": NEW_HEAD}

        gate_results = [(True, []), (False, ["meta-review missing"])]
        with (
            mock.patch.dict(
                os.environ,
                {
                    "VERIFY_REPO": "o/verify",
                    "VERIFY_TOKEN": "verify-token",
                    "FORCE_MERGE": "false",
                },
                clear=True,
            ),
            mock.patch.object(publish_revert, "clone_target"),
            mock.patch.object(
                publish_revert, "git",
                return_value=SimpleNamespace(returncode=0, stderr=""),
            ),
            mock.patch.object(publish_revert, "head_sha", return_value=HEAD),
            mock.patch.object(publish_revert, "push_branch", return_value=HEAD),
            mock.patch.object(
                publish_revert, "verify_revert_copy", return_value=_ok_report()
            ),
            mock.patch.object(
                publish_revert, "set_status",
                side_effect=lambda *a, **kw: {"id": 1, "created_at": "2026-12-05T12:00:00Z"},
            ),
            mock.patch.object(publish_revert, "GitHub", return_value=mock.Mock()),
            mock.patch.object(
                publish_revert, "dispatch_and_wait_meta_review",
                return_value={"id": 101},
            ),
            mock.patch.object(
                publish_revert, "collect_premerge_inputs",
                side_effect=lambda api_, repo_, sha_, **kw: {
                    "head_sha": sha_, "checks": [], "native_tests": [],
                    "review_success": True, "finished": True, "force_merge": False,
                },
            ),
            mock.patch.object(
                publish_revert, "premerge_gate", side_effect=gate_results
            ),
            mock.patch.object(
                publish_revert, "fetch_pull_changed_files", return_value=["reverted.py"]
            ),
            mock.patch.object(publish_revert, "merge_pr", side_effect=fake_merge),
            mock.patch.object(publish_revert, "wait_for_checks", return_value=(True, "ok")),
        ):
            publish_revert.revert_merge(
                api, "o/target", "c" * 40, "main", "target-token",
                {"alias": "target", "require_external_verify": False},
                "post-merge verify failed", "https://example/run/1",
                core=core, issue_repo="o/core", issue_number=7,
            )
            with self.assertRaises(HarnessError):
                captured["wait"](NEW_HEAD)

    def test_result_sha_is_verified_head_when_merge_returns_no_head(self) -> None:
        # GitHub merge без поля head: возвращаем проверенный sha (не пустоту).
        result, ok, _, _ = self._run(merge_result_head="")
        self.assertTrue(ok)
        self.assertEqual(result["sha"], HEAD)


if __name__ == "__main__":
    unittest.main()
