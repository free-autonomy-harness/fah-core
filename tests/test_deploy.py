from __future__ import annotations

import unittest
from unittest import mock

from publish.deploy import (
    deployment_preflight,
    run_deployment_gate,
    wait_for_deployment,
)
from scripts.common import GitHubError, HarnessError


class FakeTarget:
    def __init__(self, runs=None, statuses=None):
        self.runs = list(runs or [])
        self.statuses = list(statuses or [])
        self.calls = 0

    def get(self, path):
        self.calls += 1
        return {"workflow_runs": self.runs}

    def combined_status(self, repo, sha):
        return {"statuses": self.statuses}


class FakeVerify:
    def __init__(self):
        self.payloads = []

    def post(self, path, payload):
        self.payloads.append((path, payload))


class DeployTest(unittest.TestCase):
    def test_wait_requires_merge_sha_and_success(self) -> None:
        api = FakeTarget([
            {"id": 1, "name": "Deploy to GitHub Pages", "head_sha": "old", "status": "completed", "conclusion": "success"},
            {"id": 2, "name": "Deploy to GitHub Pages", "head_sha": "new", "status": "completed", "conclusion": "success"},
        ])
        run = wait_for_deployment(api, "o/r", "new", poll=0)
        self.assertEqual(run["id"], 2)

    def test_failed_deployment_is_terminal(self) -> None:
        api = FakeTarget([
            {"id": 3, "name": "Deploy to GitHub Pages", "head_sha": "new", "status": "completed", "conclusion": "failure"},
        ])
        with self.assertRaisesRegex(HarnessError, "failure"):
            wait_for_deployment(api, "o/r", "new", poll=0)

    def test_wait_uses_latest_run_per_workflow(self) -> None:
        # Первая попытка упала, потом rerun успешен: старый failure не валит.
        api = FakeTarget([
            {"id": 1, "name": "Deploy to GitHub Pages", "head_sha": "new",
             "status": "completed", "conclusion": "failure",
             "created_at": "2026-12-14T10:00:00Z"},
            {"id": 2, "name": "Deploy to GitHub Pages", "head_sha": "new",
             "status": "completed", "conclusion": "success",
             "created_at": "2026-12-14T10:05:00Z"},
        ])
        run = wait_for_deployment(api, "o/r", "new", poll=0)
        self.assertEqual(run["id"], 2)

    def test_preflight_requires_workflow_name_when_deploy_yml_present(self) -> None:
        api = FakeTarget()
        manifest = {
            "alias": "sandbox",
            "deployment": {"url": "https://o.github.io/harness-sandbox/"},
        }
        with self.assertRaisesRegex(HarnessError, "workflow_name"):
            deployment_preflight(
                api, "o/harness-sandbox", "abc", manifest,
                verify_repo="o/fah-verify", verify_token="token",
            )

    def test_preflight_skips_without_deploy_yml(self) -> None:
        class NoWorkflow:
            def get(self, path):
                raise GitHubError(404, "Not Found", path)

        deployment_preflight(
            NoWorkflow(), "o/harness-sandbox", "abc",
            {"alias": "sandbox", "deployment": {"url": "https://o.github.io/x/"}},
            verify_repo="", verify_token="",
        )

    def test_preflight_requires_verify_config_when_deploy_yml_present(self) -> None:
        api = FakeTarget()
        manifest = {
            "alias": "sandbox",
            "deployment": {
                "url": "https://o.github.io/harness-sandbox/",
                "workflow_name": "Deploy to GitHub Pages",
            },
        }
        with self.assertRaisesRegex(HarnessError, "VERIFY_REPO"):
            deployment_preflight(
                api, "o/harness-sandbox", "abc", manifest,
                verify_repo="", verify_token="",
            )

    def test_gate_dispatches_live_verify_and_waits_status(self) -> None:
        target = FakeTarget(
            [{"id": 2, "name": "Deploy to GitHub Pages", "head_sha": "new", "status": "completed", "conclusion": "success", "html_url": "https://run/2"}],
            [{"context": "external/verify", "state": "success"}],
        )
        verifier = FakeVerify()
        with mock.patch("publish.deploy.GitHub", return_value=verifier), mock.patch("publish.deploy.upsert_progress"):
            result = run_deployment_gate(
                target_api=target,
                target_repo="o/harness-sandbox",
                merge_sha="new",
                manifest={
                    "alias": "sandbox",
                    "deployment": {"url": "https://o.github.io/harness-sandbox/", "workflow_name": "Deploy to GitHub Pages"},
                },
                verify_repo="o/fah-verify",
                verify_token="token",
                core=object(),
                issue_repo="o/harness-core",
                issue=10,
            )
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["url"], "https://run/2")
        path, payload = verifier.payloads[0]
        self.assertEqual(path, "/repos/o/fah-verify/dispatches")
        self.assertEqual(payload["event_type"], "verify-live")
        self.assertEqual(payload["client_payload"]["head_sha"], "new")
        self.assertEqual(payload["client_payload"]["mode"], "ref")

    def test_gate_skips_when_deploy_workflow_not_scaffolded(self) -> None:
        """Bootstrap: первый merge раньше core / scaffold — deployment не ждём.

        Иначе publish висит DEPLOY_WAIT_SECONDS и откатывает корректный merge:
        на merge SHA нет ни одного workflow с таким именем (lab issue-16,
        run 47517648681).
        """
        target = FakeTarget()
        verifier = FakeVerify()
        progress = mock.Mock()
        with (
            mock.patch("publish.deploy.GitHub", return_value=verifier),
            mock.patch("publish.deploy.upsert_progress", progress),
            mock.patch("publish.deploy.deployment_workflow_present", return_value=False),
        ):
            result = run_deployment_gate(
                target_api=target,
                target_repo="o/harness-lab",
                merge_sha="new",
                manifest={
                    "alias": "lab",
                    "deployment": {"url": "https://o.github.io/harness-lab/"},
                },
                verify_repo="o/fah-verify",
                verify_token="token",
                core=object(),
                issue_repo="o/harness-core",
                issue=16,
            )
        self.assertEqual(verifier.payloads, [])
        self.assertEqual(result["state"], "skipped")
        self.assertIn("scaffold", result["detail"])
        deploy = next(
            call.kwargs["deploy"] for call in progress.call_args_list if "deploy" in call.kwargs
        )
        self.assertEqual(deploy["state"], "skipped")
        self.assertIn("scaffold", deploy["detail"])

    def test_live_failure_rejects_gate(self) -> None:
        target = FakeTarget(
            [{"id": 2, "name": "Deploy to GitHub Pages", "head_sha": "new", "status": "completed", "conclusion": "success"}],
            [{"context": "external/verify", "state": "failure", "description": "Loading remains"}],
        )
        with mock.patch("publish.deploy.GitHub", return_value=FakeVerify()), mock.patch("publish.deploy.upsert_progress"), self.assertRaisesRegex(HarnessError, "Loading remains"):
            run_deployment_gate(
                target_api=target,
                target_repo="o/harness-sandbox",
                merge_sha="new",
                manifest={"alias": "sandbox", "deployment": {"url": "https://o.github.io/harness-sandbox/", "workflow_name": "Deploy to GitHub Pages"}},
                verify_repo="o/fah-verify",
                verify_token="token",
                core=object(), issue_repo="o/harness-core", issue=10,
            )


if __name__ == "__main__":
    unittest.main()
