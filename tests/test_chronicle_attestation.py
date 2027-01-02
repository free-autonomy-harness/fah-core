"""Аттестация harness/verify для auto-merge хроники (merge_chronicle_pr).

Контракт (зеркало scaffold):
- harness/verify — аттестация sync-коммита, а НЕ decoration;
- статус ставится ТОЛЬКО после свежего успешного meta-review на exact head
  SHA (review_success подтверждён сбором evidence по exact review_run_id);
- без подтверждения статус не постится, gate блокирует merge (fail-closed);
- FORCE_MERGE — bypass без dispatch, без evidence и без аттестации;
- workflow chronicle.yml даёт chronicle-token право statuses: write.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import chronicle  # noqa: E402
from scripts.common import HarnessError  # noqa: E402
from scripts.premerge_gate import (  # noqa: E402
    HARNESS_CONTEXT,
    ReviewerUnavailableError,
)

HEAD = "a" * 40
REPO = "o/fah-chronicle"
VERIFY_REPO = "o/fah-verify"
REVIEWER_APP_ID = "12345"
BOT_LOGIN = "free-autonomy-harness-bot[bot]"
REVIEW_RUN_ID = 4242


def fresh_review_run(**overrides: Any) -> dict[str, Any]:
    run: dict[str, Any] = {
        "id": REVIEW_RUN_ID,
        "name": "meta-review",
        "status": "completed",
        "conclusion": "success",
        "head_sha": HEAD,
        "details_url": f"https://github.com/{VERIFY_REPO}/actions/runs/777",
        "app": {"id": int(REVIEWER_APP_ID)},
    }
    run.update(overrides)
    return run


class AttestGitHub:
    """Минимальный GitHub-двойник для реального collect_premerge_inputs."""

    def __init__(self, check_runs: list[dict[str, Any]] | None = None) -> None:
        self.statuses: list[dict[str, Any]] = []
        self._check_runs = list(check_runs or [])
        self.status_calls: list[tuple[str, str, str, str, str]] = []
        self.merges: list[tuple[str, int, str]] = []
        self.call_log: list[str] = []

    # ---------------------------------------------------------------- read
    def check_runs(self, repo: str, sha: str) -> list[dict[str, Any]]:
        self.call_log.append("check_runs")
        return [dict(run) for run in self._check_runs]

    def commit_statuses(self, repo: str, sha: str) -> list[dict[str, Any]]:
        self.call_log.append("commit_statuses")
        return [dict(status) for status in self.statuses]

    # --------------------------------------------------------------- write
    def create_status(
        self,
        repo: str,
        sha: str,
        context: str,
        state: str,
        description: str = "",
        target_url: str | None = None,
    ) -> dict[str, Any]:
        self.call_log.append("create_status")
        self.status_calls.append((repo, sha, context, state, description))
        payload = {
            "context": context,
            "state": state,
            "description": description[:140],
            "creator": {"login": BOT_LOGIN},
            "sha": sha,
        }
        self.statuses.append(payload)
        return payload

    def merge_pull(self, repo: str, number: int, sha: str, **kwargs: Any) -> Any:
        self.call_log.append("merge_pull")
        self.merges.append((repo, int(number), sha))
        return {"merged": True, "sha": sha}


class AttestationTest(unittest.TestCase):
    ENV = {
        "VERIFY_REPO": VERIFY_REPO,
        "VERIFY_TOKEN": "verify-token",
        "REVIEWER_APP_ID": REVIEWER_APP_ID,
        "META_REVIEW_APP_ID": REVIEWER_APP_ID,
        "HARNESS_APP_ID": "99999",
        "HARNESS_BOT_LOGIN": BOT_LOGIN,
    }

    def _run(self, gh: AttestGitHub, env: dict[str, str] | None = None, **kwargs: Any):
        merged_env = dict(self.ENV)
        if env is not None:
            merged_env = env
        with mock.patch.dict(os.environ, merged_env, clear=True):
            return chronicle.merge_chronicle_pr(gh, REPO, 128, HEAD, **kwargs)

    def test_successful_fresh_review_attests_before_gate_and_merges(self) -> None:
        gh = AttestGitHub(check_runs=[fresh_review_run()])
        order: list[str] = []
        import scripts.chronicle as mod

        real_gate = mod.premerge_gate

        def spy_gate(inputs: dict[str, Any]):
            order.extend(gh.call_log)
            order.append("gate")
            return real_gate(inputs)

        with mock.patch.object(
            chronicle,
            "dispatch_and_wait_meta_review",
            return_value=fresh_review_run(),
        ) as dispatch, mock.patch.object(chronicle, "premerge_gate", side_effect=spy_gate):
            result = self._run(gh)

        dispatch.assert_called_once()
        self.assertEqual(
            gh.status_calls,
            [
                (
                    REPO,
                    HEAD,
                    HARNESS_CONTEXT,
                    "success",
                    chronicle.CHRONICLE_ATTEST_DESCRIPTION,
                )
            ],
        )
        self.assertEqual(len(gh.status_calls[0][4]), len(chronicle.CHRONICLE_ATTEST_DESCRIPTION))
        self.assertIn("meta-review", gh.status_calls[0][4])
        # Статус поставлен ДО оценки gate; gate увидел его в evidence.
        self.assertIn("create_status", order)
        self.assertIn("gate", order)
        self.assertLess(order.index("create_status"), order.index("gate"))
        self.assertEqual(gh.merges, [(REPO, 128, HEAD)])
        self.assertTrue(result["merged"])
        self.assertTrue(result["harness_verify_attested"])
        self.assertTrue(result["premerge_gate"]["ok"])
        self.assertEqual(result["premerge_gate"]["head_sha"], HEAD)

    def test_failed_review_does_not_attest_and_blocks_merge(self) -> None:
        gh = AttestGitHub(check_runs=[fresh_review_run()])
        with mock.patch.object(
            chronicle,
            "dispatch_and_wait_meta_review",
            side_effect=HarnessError("meta-review failed for PR"),
        ):
            with self.assertRaises(HarnessError):
                self._run(gh)
        self.assertEqual(gh.status_calls, [])
        self.assertEqual(gh.merges, [])

    def test_unavailable_reviewer_does_not_attest_and_blocks_merge(self) -> None:
        gh = AttestGitHub(check_runs=[fresh_review_run()])
        with mock.patch.object(
            chronicle,
            "dispatch_and_wait_meta_review",
            side_effect=ReviewerUnavailableError("reviewer unavailable"),
        ):
            with self.assertRaises(HarnessError):
                self._run(gh)
        self.assertEqual(gh.status_calls, [])
        self.assertEqual(gh.merges, [])

    def test_review_success_false_does_not_attest_and_gate_blocks(self) -> None:
        # Dispatch вернул run, но evidence его не подтверждает (например,
        # check_runs не содержит валидного run'а этого review_run_id) —
        # review_success=False → статус НЕ ставится, gate блокирует.
        gh = AttestGitHub(check_runs=[])
        with mock.patch.object(
            chronicle,
            "dispatch_and_wait_meta_review",
            return_value=fresh_review_run(),
        ):
            with self.assertRaises(HarnessError):
                self._run(gh)
        self.assertEqual(gh.status_calls, [])
        self.assertEqual(gh.merges, [])

    def test_foreign_creator_status_does_not_satisfy_channel(self) -> None:
        # Если бы статус был поставлен чужим creator'ом (не из
        # channel_creators), gate обязан заблокировать merge.
        gh = AttestGitHub(check_runs=[fresh_review_run()])
        gh.statuses.append(
            {
                "context": HARNESS_CONTEXT,
                "state": "success",
                "creator": {"login": "someone-else[bot]"},
                "sha": HEAD,
            }
        )
        real_collect = chronicle.collect_premerge_inputs
        calls = {"n": 0}

        def fake_collect(api, repo, sha, **kwargs):
            inputs = real_collect(api, repo, sha, **kwargs)
            # Имитируем «статус не появился»: выкидываем harness/verify,
            # чтобы проверить, что gate без него fail-closed.
            calls["n"] += 1
            if calls["n"] == 1:
                inputs = dict(inputs)
                inputs["review_success"] = True
            else:
                inputs = dict(inputs)
                inputs["checks"] = [
                    check
                    for check in inputs.get("checks", [])
                    if check.get("name") != HARNESS_CONTEXT
                ]
            return inputs

        with mock.patch.object(
            chronicle,
            "dispatch_and_wait_meta_review",
            return_value=fresh_review_run(),
        ), mock.patch.object(chronicle, "collect_premerge_inputs", side_effect=fake_collect):
            with self.assertRaises(HarnessError) as ctx:
                self._run(gh)
        self.assertIn(HARNESS_CONTEXT, str(ctx.exception))
        self.assertEqual(gh.merges, [])

    def test_force_merge_skips_dispatch_attestation_and_merges(self) -> None:
        gh = AttestGitHub(check_runs=[])
        env = dict(self.ENV)
        env["FORCE_MERGE"] = "true"
        with mock.patch.object(chronicle, "dispatch_and_wait_meta_review") as dispatch:
            result = self._run(gh, env=env)
        dispatch.assert_not_called()
        self.assertEqual(gh.status_calls, [])
        self.assertEqual(gh.merges, [(REPO, 128, HEAD)])
        self.assertTrue(result["merged"])
        self.assertFalse(result["harness_verify_attested"])
        self.assertTrue(result["premerge_gate"]["forced"])

    def test_no_gate_config_does_not_attest_and_fails_closed(self) -> None:
        gh = AttestGitHub(check_runs=[fresh_review_run()])
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(HarnessError):
                chronicle.merge_chronicle_pr(gh, REPO, 128, HEAD)
        self.assertEqual(gh.status_calls, [])
        self.assertEqual(gh.merges, [])

    def test_missing_create_status_method_fails_closed(self) -> None:
        class NoStatusGitHub(AttestGitHub):
            create_status = None  # type: ignore[assignment]

        gh = NoStatusGitHub(check_runs=[fresh_review_run()])
        with mock.patch.object(
            chronicle,
            "dispatch_and_wait_meta_review",
            return_value=fresh_review_run(),
        ):
            with self.assertRaises(HarnessError):
                self._run(gh)
        self.assertEqual(gh.merges, [])


class ChronicleWorkflowAttestPermissionTest(unittest.TestCase):
    def test_chronicle_token_can_write_statuses(self) -> None:
        data = yaml.safe_load(
            (ROOT / ".github" / "workflows" / "chronicle.yml").read_text(
                encoding="utf-8"
            )
        )
        steps = data["jobs"]["chronicle"]["steps"]
        chronicle_token = next(
            step for step in steps if step.get("name") == "Chronicle write token"
        )
        self.assertEqual(chronicle_token["with"]["permission-statuses"], "write")
        # verify-token остаётся только для dispatch в verify-репо.
        verify_token = next(
            step for step in steps if step.get("name") == "Verify token (dispatch meta-review)"
        )
        self.assertNotIn("permission-statuses", verify_token["with"])


if __name__ == "__main__":
    unittest.main()
