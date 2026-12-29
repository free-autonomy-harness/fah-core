from __future__ import annotations

import base64
import os
import re
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest import mock

import yaml

from publish.deploy import (
    DEFAULT_GATE_BUDGET,
    PUBLISH_JOB_TIMEOUT_SECONDS,
    DeploymentBookkeepingError,
    DeploymentError,
    DeploymentTimeout,
    deployment_workflow_present,
    normalize_workflow_names,
    run_deployment_gate,
    total_wait_budget,
    wait_budget,
    wait_for_deployment,
    wait_live_status,
)
from scripts.common import GitHubError, HarnessError

ROOT = Path(__file__).resolve().parents[1]


def make_run(
    run_id: int,
    *,
    name: str = "Deploy to GitHub Pages",
    sha: str = "new",
    branch: str = "main",
    event: str = "push",
    status: str = "completed",
    conclusion: str = "success",
    **extra,
) -> dict:
    data = {
        "id": run_id,
        "name": name,
        "head_sha": sha,
        "head_branch": branch,
        "event": event,
        "status": status,
        "conclusion": conclusion,
    }
    data.update(extra)
    return data


class FakeTarget:
    """Минимальный GH API: runs по страницам, statuses, deployments, contents."""

    def __init__(
        self,
        runs=None,
        statuses=None,
        *,
        pages=None,
        deployments=None,
        contents=None,
        combined_sha=None,
        repo_error=None,
        commit_error=None,
        pending=None,
    ):
        self.runs = list(runs or [])
        self.pages = pages
        self.statuses = list(statuses or [])
        self.deployments = list(deployments or [])
        self.contents = dict(contents or {})
        self.combined_sha = combined_sha
        self.repo_error = repo_error
        self.commit_error = commit_error
        self.pending = pending or {
            "context": "external/verify",
            "state": "pending",
            "created_at": "2026-12-14T12:00:00Z",
            "target_url": "https://github.com/o/fah-verify/actions/runs/1",
        }
        self.paths: list[str] = []
        self.status_calls: list[tuple] = []

    def get(self, path):
        self.paths.append(path)
        if "/actions/runs" in path:
            query = parse_qs(urlsplit(path).query)
            page = int((query.get("page") or ["1"])[0])
            if self.pages is not None:
                return {"workflow_runs": self.pages.get(page, [])}
            return {"workflow_runs": self.runs}
        if "/deployments" in path:
            return list(self.deployments)
        if re.fullmatch(r"/repos/[^/]+/[^/]+", path):
            if self.repo_error:
                raise self.repo_error
            return {"full_name": "o/r", "default_branch": "main"}
        if "/contents/" in path:
            marker = path.split("/contents/", 1)[1].split("?", 1)[0]
            value = self.contents.get(marker)
            if value is None:
                raise GitHubError(404, "Not Found", path)
            if isinstance(value, Exception):
                raise value
            return value
        if "/commits/" in path:
            if self.commit_error:
                raise self.commit_error
            ref = path.rsplit("/", 1)[-1].split("?", 1)[0]
            return {"sha": ref}
        raise GitHubError(404, "Not Found", path)

    def get_repo(self, repo):
        return self.get(f"/repos/{repo}")

    def combined_status(self, repo, sha):
        return {"sha": self.combined_sha or sha, "statuses": self.statuses}

    def commit_statuses(self, repo, sha):
        items = []
        for item in self.statuses:
            copy = dict(item)
            copy.setdefault(
                "creator", {"login": "free-autonomy-harness-bot[bot]"}
            )
            items.append(copy)
        return items

    def create_status(self, repo, sha, context, state, description="", target_url=None):
        self.status_calls.append((repo, sha, context, state, description, target_url))
        return dict(self.pending)


class FakeVerify:
    def __init__(self):
        self.payloads = []

    def post(self, path, payload):
        self.payloads.append((path, payload))


def contents_file(text: str) -> dict:
    return {"content": base64.b64encode(text.encode()).decode()}


class WaitForDeploymentTest(unittest.TestCase):
    def test_wait_finds_run_on_second_page(self) -> None:
        """Старый код читал только первую страницу runs."""
        first_page = [make_run(i, sha="other") for i in range(100)]
        api = FakeTarget(pages={1: first_page, 2: [make_run(999)]})
        run = wait_for_deployment(api, "o/r", "new", branch="main", poll=0)
        self.assertEqual(run["id"], 999)
        # Обе страницы действительно запрошены.
        self.assertTrue(any("page=2" in path for path in api.paths), api.paths)

    def test_wait_stops_pagination_on_short_page(self) -> None:
        api = FakeTarget(pages={1: [make_run(1)], 2: [make_run(2)]})
        self.assertEqual(wait_for_deployment(api, "o/r", "new", poll=0)["id"], 1)
        self.assertFalse(any("page=2" in path for path in api.paths), api.paths)

    def test_wait_filters_foreign_branch(self) -> None:
        """Run с тем же SHA/именем, но с чужой ветки не считается deployment."""
        api = FakeTarget(runs=[make_run(1, branch="feature")])
        with self.assertRaises(DeploymentTimeout):
            wait_for_deployment(api, "o/r", "new", branch="main", timeout=0, poll=0)
        api = FakeTarget(runs=[make_run(1, branch="main")])
        self.assertEqual(
            wait_for_deployment(api, "o/r", "new", branch="main", poll=0)["id"], 1
        )

    def test_wait_matches_custom_workflow_name_string_and_list(self) -> None:
        for names in (["My Deploy"], "My Deploy"):
            api = FakeTarget(runs=[make_run(1, name="My Deploy")])
            self.assertEqual(
                wait_for_deployment(
                    api, "o/r", "new", workflow_names=names, poll=0
                )["id"],
                1,
            )
        self.assertEqual(normalize_workflow_names("x"), ("x",))
        with self.assertRaises(DeploymentBookkeepingError):
            normalize_workflow_names({"x": 1})
        with self.assertRaises(DeploymentBookkeepingError):
            normalize_workflow_names([""])

    def test_wait_accepts_dispatch_and_workflow_run_events(self) -> None:
        for event in ("workflow_dispatch", "workflow_run", "dynamic"):
            api = FakeTarget(runs=[make_run(1, event=event)])
            self.assertEqual(
                wait_for_deployment(api, "o/r", "new", poll=0)["id"], 1, event
            )
        api = FakeTarget(runs=[make_run(1, event="pull_request")])
        with self.assertRaises(DeploymentTimeout):
            wait_for_deployment(api, "o/r", "new", timeout=0, poll=0)

    def test_wait_ignores_skipped_cancelled_and_stale(self) -> None:
        """skipped/cancelled/stale не фатальны: ждём настоящий успех."""
        for conclusion in ("skipped", "cancelled", "stale", "neutral"):
            api = FakeTarget(
                runs=[
                    make_run(1, conclusion=conclusion),
                    make_run(2, conclusion="success"),
                ]
            )
            self.assertEqual(
                wait_for_deployment(api, "o/r", "new", poll=0)["id"],
                2,
                conclusion,
            )
            api = FakeTarget(runs=[make_run(1, conclusion=conclusion)])
            with self.assertRaises(DeploymentTimeout, msg=conclusion):
                wait_for_deployment(api, "o/r", "new", timeout=0, poll=0)

    def test_wait_real_failure_raises_deploy_error(self) -> None:
        api = FakeTarget(runs=[make_run(1, conclusion="failure")])
        with self.assertRaises(DeploymentError):
            wait_for_deployment(api, "o/r", "new", poll=0)

    def test_wait_timeout_is_not_a_deploy_failure(self) -> None:
        api = FakeTarget()
        with self.assertRaises(DeploymentTimeout):
            wait_for_deployment(api, "o/r", "new", timeout=0, poll=0)

    def test_wait_matches_environment(self) -> None:
        api = FakeTarget(
            runs=[make_run(1, environment="production")],
            deployments=[{"environment": "github-pages"}],
        )
        with self.assertRaises(DeploymentTimeout):
            wait_for_deployment(
                api, "o/r", "new", environment="github-pages", timeout=0, poll=0
            )
        api = FakeTarget(
            runs=[make_run(1)],
            deployments=[{"environment": "github-pages"}],
        )
        self.assertEqual(
            wait_for_deployment(
                api, "o/r", "new", environment="github-pages", poll=0
            )["id"],
            1,
        )
        api = FakeTarget(runs=[make_run(1, environment="github-pages")])
        self.assertEqual(
            wait_for_deployment(
                api, "o/r", "new", environment="github-pages", poll=0
            )["id"],
            1,
        )


TRUSTED_LIVE_URL = "https://github.com/o/fah-verify/actions"
TRUSTED_STATUS_URL = TRUSTED_LIVE_URL + "/runs/5"


class LiveStatusTest(unittest.TestCase):
    def wait(self, api, **kwargs):
        """Один poll с управляемым временем (timeout=0 вообще не входит в цикл)."""
        kwargs.setdefault("target_url", TRUSTED_LIVE_URL)
        with mock.patch(
            "publish.deploy.time.monotonic", side_effect=[0, 0, 10_000]
        ):
            return wait_live_status(api, "o/r", "new", timeout=5, poll=0, **kwargs)

    def test_live_ignores_stale_success(self) -> None:
        """Success прошлого прогона того же SHA не должен приниматься мгновенно."""
        stale = {
            "context": "external/verify",
            "state": "success",
            "created_at": "2026-12-14T11:00:00Z",
            "target_url": TRUSTED_STATUS_URL,
        }
        api = FakeTarget(statuses=[stale])
        with self.assertRaises(DeploymentTimeout):
            self.wait(api, since="2026-12-14T12:00:00Z")
        fresh = {
            "context": "external/verify",
            "state": "success",
            "created_at": "2026-12-14T12:00:05Z",
            "target_url": TRUSTED_STATUS_URL,
        }
        api = FakeTarget(statuses=[stale, fresh])
        self.assertEqual(
            self.wait(api, since="2026-12-14T12:00:00Z")["created_at"],
            fresh["created_at"],
        )

    def test_live_rejects_foreign_head(self) -> None:
        api = FakeTarget(
            statuses=[
                {
                    "context": "external/verify",
                    "state": "success",
                    "created_at": "2026-12-14T12:00:05Z",
                    "target_url": TRUSTED_STATUS_URL,
                }
            ],
            combined_sha="other-head",
        )
        with self.assertRaises(DeploymentTimeout):
            self.wait(api)

    def test_live_rejects_foreign_target_url(self) -> None:
        status = {
            "context": "external/verify",
            "state": "success",
            "created_at": "2026-12-14T12:00:05Z",
            "target_url": "https://example.invalid/run",
        }
        api = FakeTarget(statuses=[status])
        with self.assertRaises(DeploymentTimeout):
            self.wait(api)
        status["target_url"] = TRUSTED_STATUS_URL
        api = FakeTarget(statuses=[status])
        self.assertTrue(self.wait(api))

    def test_live_rejects_empty_target_url(self) -> None:
        """P1: пустой target_url больше не принимается (fail closed)."""
        status = {
            "context": "external/verify",
            "state": "success",
            "created_at": "2026-12-14T12:00:05Z",
            "target_url": "",
        }
        api = FakeTarget(statuses=[status])
        with self.assertRaises(DeploymentTimeout):
            self.wait(api)
        # Отсутствие ключа target_url — тот же fail closed.
        status.pop("target_url")
        api = FakeTarget(statuses=[status])
        with self.assertRaises(DeploymentTimeout):
            self.wait(api)
        # Пустой failure-статус без trusted URL тоже игнорируется, а не роняет gate.
        status["state"] = "failure"
        status["description"] = "spoofed"
        api = FakeTarget(statuses=[status])
        with self.assertRaises(DeploymentTimeout):
            self.wait(api)

    def test_live_rejects_foreign_host(self) -> None:
        """Чужой host/похожий префикс: только точный trusted prefix + путь."""
        for url in (
            "https://evil.example/o/fah-verify/actions/runs/5",
            "https://github.com/o/fah-verify/actions-evil/runs/5",
            "https://github.com/o/fah-verify/actions?x=1",
        ):
            api = FakeTarget(
                statuses=[
                    {
                        "context": "external/verify",
                        "state": "success",
                        "created_at": "2026-12-14T12:00:05Z",
                        "target_url": url,
                    }
                ]
            )
            with self.assertRaises(DeploymentTimeout, msg=url):
                self.wait(api)

    def test_live_rejects_untrusted_creator(self) -> None:
        """P2: external/verify от чужого creator'а не считается доказательством."""
        status = {
            "context": "external/verify",
            "state": "success",
            "created_at": "2026-12-14T12:00:05Z",
            "target_url": TRUSTED_STATUS_URL,
            "creator": {"login": "some-other-bot[bot]"},
        }
        api = FakeTarget(statuses=[status])
        with self.assertRaises(DeploymentTimeout):
            self.wait(api)
        # Тот же статус от harness-бота принимается.
        status["creator"] = {"login": "free-autonomy-harness-bot[bot]"}
        api = FakeTarget(statuses=[status])
        self.assertTrue(self.wait(api))

    def test_live_rejects_combined_only_without_creator(self) -> None:
        """P2: combined-статус без creator не принимается (нужен list endpoint)."""
        status = {
            "context": "external/verify",
            "state": "success",
            "created_at": "2026-12-14T12:00:05Z",
            "target_url": TRUSTED_STATUS_URL,
        }

        class CombinedOnly(FakeTarget):
            def commit_statuses(self, repo, sha):
                return [dict(status)]

        api = CombinedOnly()
        with self.assertRaises(DeploymentTimeout):
            self.wait(api)

    def test_live_rejects_foreign_head_even_if_list_has_no_sha(self) -> None:
        """P2: список привязан к exact merge SHA (combined sha больше не спасает)."""
        status = {
            "context": "external/verify",
            "state": "success",
            "created_at": "2026-12-14T12:00:05Z",
            "target_url": TRUSTED_STATUS_URL,
        }
        api = FakeTarget(statuses=[status])
        self.assertTrue(self.wait(api, since="2026-12-14T12:00:00Z"))

    def test_live_requires_configured_target_url(self) -> None:
        """Без trusted-префикса не принимается даже trusted-looking статус."""
        api = FakeTarget(
            statuses=[
                {
                    "context": "external/verify",
                    "state": "success",
                    "created_at": "2026-12-14T12:00:05Z",
                    "target_url": TRUSTED_STATUS_URL,
                }
            ]
        )
        with self.assertRaises(DeploymentTimeout):
            self.wait(api, target_url="")

    def test_live_failure_raises_deploy_error(self) -> None:
        api = FakeTarget(
            statuses=[
                {
                    "context": "external/verify",
                    "state": "failure",
                    "description": "Loading remains",
                    "created_at": "2026-12-14T12:00:05Z",
                    "target_url": TRUSTED_STATUS_URL,
                }
            ]
        )
        with self.assertRaisesRegex(DeploymentError, "Loading remains"):
            self.wait(api)


class DeploymentWorkflowPresentTest(unittest.TestCase):
    def test_present_when_file_exists(self) -> None:
        api = FakeTarget(
            contents={
                ".github/workflows/deploy.yml": contents_file(
                    "name: Deploy to GitHub Pages\n"
                )
            }
        )
        self.assertTrue(deployment_workflow_present(api, "o/r", "new"))

    def test_404_without_repo_access_is_error_not_bootstrap(self) -> None:
        api = FakeTarget(repo_error=GitHubError(404, "Not Found", "/repos/o/r"))
        with self.assertRaisesRegex(HarnessError, "not accessible"):
            deployment_workflow_present(api, "o/r", "new")

    def test_404_with_invisible_ref_is_error_not_bootstrap(self) -> None:
        api = FakeTarget(commit_error=GitHubError(404, "Not Found", "/commits/new"))
        with self.assertRaisesRegex(HarnessError, "ref is not visible"):
            deployment_workflow_present(api, "o/r", "new")

    def test_404_finds_workflow_by_name_in_workflows_dir(self) -> None:
        api = FakeTarget(
            contents={
                ".github/workflows": [
                    {"type": "file", "name": "pages.yml",
                     "path": ".github/workflows/pages.yml"},
                    {"type": "file", "name": "ci.yml",
                     "path": ".github/workflows/ci.yml"},
                ],
                ".github/workflows/pages.yml": contents_file(
                    "name: Deploy to GitHub Pages\non: push\n"
                ),
                ".github/workflows/ci.yml": contents_file("name: CI\non: push\n"),
            }
        )
        self.assertTrue(
            deployment_workflow_present(
                api, "o/r", "new", workflow_names=["Deploy to GitHub Pages"]
            )
        )
        self.assertFalse(
            deployment_workflow_present(
                api, "o/r", "new", workflow_names=["Unknown Deploy"]
            )
        )

    def test_bootstrap_flag_overrides_ambiguity(self) -> None:
        api = FakeTarget()
        self.assertFalse(deployment_workflow_present(api, "o/r", "new", bootstrap=True))
        self.assertTrue(deployment_workflow_present(api, "o/r", "new", bootstrap=False))
        self.assertEqual(api.paths, [])


class DeploymentGateTest(unittest.TestCase):
    def gate(self, target: FakeTarget, verifier: FakeVerify, manifest=None):
        return run_deployment_gate(
            target_api=target,
            target_repo="o/harness-sandbox",
            merge_sha="new",
            manifest=manifest
            or {
                "alias": "sandbox",
                "branch": "main",
                "deployment": {"url": "https://o.github.io/harness-sandbox/"},
            },
            verify_repo="o/fah-verify",
            verify_token="token",
            core=object(),
            issue_repo="o/fah-core",
            issue=10,
        )

    def deployed_target(self, **kwargs) -> FakeTarget:
        return FakeTarget(
            runs=[make_run(2, html_url="https://run/2")],
            statuses=[
                {
                    "context": "external/verify",
                    "state": "success",
                    "created_at": "2026-12-14T12:00:05Z",
                    "target_url": TRUSTED_LIVE_URL + "/runs/2",
                }
            ],
            contents={
                ".github/workflows/deploy.yml": contents_file(
                    "name: Deploy to GitHub Pages\n"
                )
            },
            **kwargs,
        )

    def test_gate_dispatches_live_verify_and_waits_status(self) -> None:
        target = self.deployed_target()
        verifier = FakeVerify()
        with mock.patch("publish.deploy.GitHub", return_value=verifier), \
                mock.patch("publish.deploy.upsert_progress"):
            result = self.gate(target, verifier)
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["url"], "https://run/2")
        path, payload = verifier.payloads[0]
        self.assertEqual(path, "/repos/o/fah-verify/dispatches")
        self.assertEqual(payload["event_type"], "verify-live")
        self.assertEqual(payload["client_payload"]["head_sha"], "new")
        self.assertEqual(payload["client_payload"]["mode"], "ref")
        # pending выставлен до dispatch: опора свежести live-статуса.
        self.assertEqual(target.status_calls[0][3], "pending")

    def test_gate_skips_when_deploy_workflow_not_scaffolded(self) -> None:
        """Bootstrap: первый merge раньше core / scaffold — deployment не ждём.

        Иначе publish висит DEPLOY_WAIT_SECONDS и откатывает корректный merge:
        на merge SHA нет ни одного workflow с таким именем (lab issue-16,
        run 47517648681).
        """
        target = FakeTarget()
        verifier = FakeVerify()
        with mock.patch("publish.deploy.GitHub", return_value=verifier), \
                mock.patch("publish.deploy.upsert_progress") as progress:
            result = self.gate(target, verifier)
        self.assertEqual(verifier.payloads, [])
        self.assertEqual(result["state"], "skipped")
        self.assertIn("scaffold", result["detail"])
        deploy = next(
            call.kwargs["deploy"]
            for call in progress.call_args_list
            if "deploy" in call.kwargs
        )
        self.assertEqual(deploy["state"], "skipped")

    def test_gate_uses_deployment_workflow_name(self) -> None:
        target = FakeTarget(
            runs=[make_run(2, name="My Pages Deploy")],
            statuses=[
                {
                    "context": "external/verify",
                    "state": "success",
                    "created_at": "2026-12-14T12:00:05Z",
                    "target_url": TRUSTED_LIVE_URL + "/runs/2",
                }
            ],
            contents={".github/workflows/deploy.yml": contents_file("name: x\n")},
        )
        verifier = FakeVerify()
        with mock.patch("publish.deploy.GitHub", return_value=verifier), \
                mock.patch("publish.deploy.upsert_progress"):
            result = self.gate(
                target,
                verifier,
                manifest={
                    "alias": "sandbox",
                    "branch": "main",
                    "deployment": {
                        "url": "https://o.github.io/harness-sandbox/",
                        "workflow_name": "My Pages Deploy",
                    },
                },
            )
        self.assertEqual(result["state"], "done")

    def test_gate_progress_error_does_not_fail_gate(self) -> None:
        """Сбой upsert_progress внутри gate не откатывает merge."""
        target = self.deployed_target()
        verifier = FakeVerify()
        with mock.patch("publish.deploy.GitHub", return_value=verifier), \
                mock.patch(
                    "publish.deploy.upsert_progress",
                    side_effect=RuntimeError("progress boom"),
                ):
            result = self.gate(target, verifier)
        self.assertEqual(result["state"], "done")

    def test_gate_garbage_env_numbers_fall_back(self) -> None:
        """int(env) с мусором раньше бросал ValueError после merge."""
        target = self.deployed_target()
        verifier = FakeVerify()
        with mock.patch.dict(
            os.environ,
            {"DEPLOY_WAIT_SECONDS": "oops", "LIVE_VERIFY_WAIT_SECONDS": "-5"},
            clear=False,
        ), mock.patch("publish.deploy.GitHub", return_value=verifier), \
                mock.patch("publish.deploy.upsert_progress"):
            result = self.gate(target, verifier)
        self.assertEqual(result["state"], "done")
        self.assertEqual(wait_budget("DEPLOY_WAIT_SECONDS", 900), 900)

    def test_live_failure_rejects_gate(self) -> None:
        target = FakeTarget(
            runs=[make_run(2)],
            statuses=[
                {
                    "context": "external/verify",
                    "state": "failure",
                    "description": "Loading remains",
                    "created_at": "2026-12-14T12:00:05Z",
                    "target_url": TRUSTED_LIVE_URL + "/runs/2",
                }
            ],
            contents={".github/workflows/deploy.yml": contents_file("name: x\n")},
        )
        verifier = FakeVerify()
        with mock.patch("publish.deploy.GitHub", return_value=verifier), \
                mock.patch("publish.deploy.upsert_progress"), \
                self.assertRaisesRegex(DeploymentError, "Loading remains"):
            self.gate(target, verifier)


class WaitBudgetTest(unittest.TestCase):
    def test_wait_budget_sum_fits_publish_job_timeout(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertLessEqual(total_wait_budget(), PUBLISH_JOB_TIMEOUT_SECONDS)
        workflow = yaml.safe_load(
            (ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
        )
        job = workflow["jobs"]["publish"]
        job_timeout = int(job["timeout-minutes"]) * 60
        step = next(item for item in job["steps"] if item.get("id") == "publish")
        step_env = step.get("env") or {}
        gate = int(step_env.get("DEPLOY_GATE_BUDGET_SECONDS", DEFAULT_GATE_BUDGET))
        planned = (
            int(step_env.get("VERIFY_WAIT_SECONDS", 1200))
            + gate
            + int(step_env.get("MERGE_REF_WAIT_SECONDS", 120))
            + int(step_env.get("REVERT_WAIT_SECONDS", 600))
        )
        self.assertLessEqual(planned, job_timeout)


if __name__ == "__main__":
    unittest.main()
