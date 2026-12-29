from __future__ import annotations

import base64
import json
import os
import unittest
from datetime import datetime, timezone
from unittest import mock

from deploy.scaffold import (
    HARNESS_CONTEXT,
    MANAGED_MARKER,
    WORKFLOW_PATH,
    build_commands,
    plan_scaffold,
    render_workflow,
    scaffold_target,
    wait_for_statuses,
)
from scripts.common import GitHubError, HarnessError

PACKAGE = {
    "scripts": {
        "typecheck": "tsc --noEmit",
        "test:coverage": "vitest run --coverage",
        "build": "tsc --noEmit && vite build",
    }
}

PREFIX = "/repos/o/harness-sandbox/"


class FakeAPI:
    """Минимальный contents/git/pr API: файлы в словаре, sha считаем сами."""

    def __init__(
        self,
        files: dict[str, str] | None = None,
        *,
        external: str = "success",
        external_creator: str = "free-autonomy-harness-bot[bot]",
    ) -> None:
        self.files = dict(files or {})
        self.branch_files: dict[str, dict[str, str]] = {}
        self.external = external
        self.external_creator = external_creator
        self.external_updated_at = ""
        self.puts: list[tuple[str, dict]] = []
        self.posts: list[tuple[str, dict]] = []
        self.statuses: list[tuple[str, str, str, str]] = []
        self.status_times: dict[tuple[str, str], str] = {}
        self.pulls: list[dict] = []
        self.merged: list[tuple[int, str]] = []
        self.deleted: list[str] = []
        self.branches = {"main": "base-sha"}
        self.commit_counter = 0

    # ------------------------------------------------------------------ read
    def get(self, path: str) -> object:
        if path.startswith(PREFIX + "contents/"):
            name = path[len(PREFIX + "contents/"):].split("?")[0]
            query = path.split("?ref=", 1)[1] if "?ref=" in path else ""
            source = self.branch_files.get(query, self.files) if query else self.files
            if name not in source:
                raise GitHubError(404, "Not Found", path)
            return {
                "content": base64.b64encode(source[name].encode("utf-8")).decode("ascii"),
                "sha": f"sha-{name}",
            }
        if path.startswith(PREFIX + "git/ref/heads/"):
            branch = path[len(PREFIX + "git/ref/heads/"):]
            if branch not in self.branches:
                raise GitHubError(404, "Not Found", path)
            return {"object": {"sha": self.branches[branch]}}
        raise AssertionError(f"unexpected path {path}")

    # ----------------------------------------------------------------- write
    def put(self, path: str, data: dict) -> object:
        self.puts.append((path, data))
        self.commit_counter += 1
        return {"commit": {"sha": f"commit-{self.commit_counter}"}}

    def post(self, path: str, data: dict) -> object:
        self.posts.append((path, data))
        if path.endswith("/git/refs"):
            ref = str(data.get("ref") or "")
            self.branches[ref.rsplit("/", 1)[-1]] = str(data.get("sha") or "")
        return {}

    # ------------------------------------------------------------------ git
    def create_status(self, repo: str, sha: str, context: str, state: str, description: str = "") -> dict:
        self.statuses.append((sha, context, state, description))
        self.status_times[(sha, context)] = datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        return {}

    def combined_status(self, repo: str, ref: str) -> dict:
        # combined-ответ не содержит creator: scaffold обязан его не принимать.
        items = [
            {
                "context": context,
                "state": state,
                "description": description,
                "updated_at": self.status_times.get((sha, context), ""),
            }
            for sha, context, state, description in self.statuses
            if sha == ref
        ]
        if self.external != "none":
            items.append(
                {
                    "context": "external/verify",
                    "state": self.external,
                    "description": "external",
                    "updated_at": self.external_updated_at
                    or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            )
        return {"statuses": items}

    def commit_statuses(self, repo: str, ref: str) -> list[dict]:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        creator = {"login": "free-autonomy-harness-bot[bot]"}
        items = [
            {
                "context": context,
                "state": state,
                "description": description,
                "created_at": self.status_times.get((sha, context)) or now,
                "updated_at": self.status_times.get((sha, context)) or now,
                "creator": creator,
            }
            for sha, context, state, description in self.statuses
            if sha == ref
        ]
        if self.external != "none":
            stamp = self.external_updated_at or now
            items.append(
                {
                    "context": "external/verify",
                    "state": self.external,
                    "description": "external",
                    "created_at": stamp,
                    "updated_at": stamp,
                    "creator": {"login": self.external_creator},
                }
            )
        return items

    def list_pulls(self, repo: str, *, state: str = "open", head: str | None = None, base: str | None = None) -> list[dict]:
        return list(self.pulls)

    def create_pull(self, repo: str, title: str, head: str, base: str, body: str) -> dict:
        pr = {"number": len(self.pulls) + 1, "head": {"ref": head}, "base": {"ref": base}, "html_url": "https://example/pr/1"}
        self.pulls.append(pr)
        return pr

    def merge_pull(self, repo: str, number: int, sha: str, **kwargs) -> dict:
        self.merged.append((number, sha))
        return {"merged": True, "sha": sha}

    def pull_files(self, repo: str, number: int, **kwargs) -> list[dict]:
        return [{"filename": WORKFLOW_PATH}]

    def delete_branch(self, repo: str, branch: str) -> None:
        self.deleted.append(branch)


def manifest(**deployment) -> dict:
    base = {
        "kind": "github-pages",
        "url": "https://o.github.io/harness-sandbox/",
        "workflow_names": ["Deploy to GitHub Pages"],
    }
    base.update(deployment)
    return {
        "alias": "sandbox",
        "repo": "o/harness-sandbox",
        "branch": "main",
        "deployment": base,
    }


def files() -> dict[str, str]:
    return {
        "package.json": json.dumps(PACKAGE),
        "package-lock.json": "{}",
    }


class BuildCommandsTest(unittest.TestCase):
    def test_commands_follow_package_scripts(self) -> None:
        self.assertEqual(
            build_commands(PACKAGE),
            [
                "npm ci --no-audit --no-fund",
                "npm run typecheck",
                "npm run test:coverage",
                "npm run build",
            ],
        )

    def test_plain_test_script_is_accepted(self) -> None:
        package = {"scripts": {"type-check": "tsc", "test": "vitest run", "build": "vite build"}}
        self.assertEqual(
            build_commands(package),
            [
                "npm ci --no-audit --no-fund",
                "npm run type-check",
                "npm run test",
                "npm run build",
            ],
        )

    def test_missing_scripts_fail_closed(self) -> None:
        for missing in ("typecheck", "test:coverage", "build"):
            package = json.loads(json.dumps(PACKAGE))
            package["scripts"].pop(missing, None)
            with self.assertRaises(HarnessError):
                build_commands(package)

    def test_plain_test_only_is_not_enough_without_coverage(self) -> None:
        package = {"scripts": {"typecheck": "tsc", "build": "vite build"}}
        with self.assertRaises(HarnessError):
            build_commands(package)


class RenderTest(unittest.TestCase):
    def test_template_is_marked_and_checks_bundle(self) -> None:
        text = render_workflow(commands=build_commands(PACKAGE))
        self.assertIn(MANAGED_MARKER, text)
        self.assertIn("name: Deploy to GitHub Pages", text)
        self.assertIn("run: npm run build", text)
        self.assertIn("branches: [main]", text)
        self.assertIn("/src/main.tsx", text)
        self.assertIn("actions/deploy-pages@v4", text)
        self.assertIn("actions/upload-pages-artifact@v3", text)
        # Новый target без созданного сайта: workflow сам включает Pages.
        self.assertIn("actions/configure-pages@v5", text)
        self.assertIn("enablement: true", text)
        # build_type=workflow переключить из workflow нельзя (PUT /pages от
        # GITHUB_TOKEN — 403, живой run 47558712228): этим занимается
        # manage / settings после первого scaffold.
        self.assertIn("manage / settings", text)

    def test_custom_names_are_applied(self) -> None:
        text = render_workflow(
            name="Deploy site",
            branch="prod",
            commands=["npm ci"],
            artifact_dir="public",
            node_version="20",
        )
        self.assertIn("name: Deploy site", text)
        self.assertIn("branches: [prod]", text)
        self.assertIn("public/index.html", text)
        self.assertIn('node-version: "20"', text)

    def test_base_path_check_is_present_when_configured(self) -> None:
        text = render_workflow(commands=["npm ci"], base_path="/harness-sandbox/")
        self.assertIn("does not use the Pages base path /harness-sandbox/", text)
        self.assertIn('grep -q "/harness-sandbox/" dist/index.html', text)

    def test_base_path_check_is_skipped_for_root_sites(self) -> None:
        text = render_workflow(commands=["npm ci"], base_path="/")
        self.assertNotIn("does not use the Pages base path", text)


class RenderPermissionsTest(unittest.TestCase):
    """Least-privilege: workflow/build read-only, pages/id-token только в deploy."""

    def _jobs(self, text: str) -> tuple[str, str]:
        jobs = text.partition("jobs:")[2]
        build, _, deploy = jobs.partition("  deploy:")
        return build, deploy

    def test_workflow_level_permissions_are_read_only(self) -> None:
        text = render_workflow(commands=build_commands(PACKAGE))
        header = text.partition("jobs:")[0]
        self.assertIn("permissions:\n  contents: read\n", header)
        self.assertNotIn("pages: write", header)
        self.assertNotIn("id-token: write", header)

    def test_build_job_is_read_only_and_has_no_pages_steps(self) -> None:
        build, _ = self._jobs(render_workflow(commands=build_commands(PACKAGE)))
        self.assertIn("    permissions:\n      contents: read\n", build)
        self.assertNotIn("pages: write", build)
        self.assertNotIn("id-token: write", build)
        self.assertNotIn("actions/configure-pages@v5", build)

    def test_deploy_job_owns_pages_permissions_and_environment(self) -> None:
        _, deploy = self._jobs(render_workflow(commands=build_commands(PACKAGE)))
        self.assertIn("    permissions:\n      pages: write\n      id-token: write\n", deploy)
        self.assertIn("    environment:\n      name: github-pages", deploy)
        self.assertIn("actions/configure-pages@v5", deploy)
        self.assertIn("enablement: true", deploy)

    def test_dispatch_guard_on_build_and_deploy(self) -> None:
        text = render_workflow(commands=build_commands(PACKAGE))
        guard = "if: github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/main'"
        self.assertEqual(text.count(guard), 2)
        build, deploy = self._jobs(text)
        self.assertIn(guard, build)
        self.assertIn(guard, deploy)

    def test_dispatch_guard_follows_custom_branch(self) -> None:
        text = render_workflow(commands=["npm ci"], branch="prod")
        guard = "if: github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/prod'"
        self.assertEqual(text.count(guard), 2)


class PlanTest(unittest.TestCase):
    def test_create_when_missing(self) -> None:
        api = FakeAPI(files())
        self.assertEqual(plan_scaffold(api, "o/harness-sandbox", "x")["action"], "create")

    def test_unchanged_when_equal(self) -> None:
        api = FakeAPI(files())
        api.files[WORKFLOW_PATH] = "content\n"
        self.assertEqual(plan_scaffold(api, "o/harness-sandbox", "content\n")["action"], "unchanged")

    def test_update_when_managed(self) -> None:
        api = FakeAPI(files())
        api.files[WORKFLOW_PATH] = f"# {MANAGED_MARKER}\nold\n"
        self.assertEqual(plan_scaffold(api, "o/harness-sandbox", "new\n")["action"], "update")

    def test_conflict_when_foreign(self) -> None:
        api = FakeAPI(files())
        api.files[WORKFLOW_PATH] = "name: чужой workflow\n"
        self.assertEqual(plan_scaffold(api, "o/harness-sandbox", "new\n")["action"], "conflict")


class WaitStatusesTest(unittest.TestCase):
    def test_success_when_all_green(self) -> None:
        api = FakeAPI(files())
        api.statuses.append(("sha", HARNESS_CONTEXT, "success", "ok"))
        ok, reason = wait_for_statuses(api, "o/harness-sandbox", "sha", [HARNESS_CONTEXT], timeout=5, poll=1)
        self.assertTrue(ok, reason)

    def test_failure_is_reported(self) -> None:
        api = FakeAPI(files(), external="failure")
        api.statuses.append(("sha", HARNESS_CONTEXT, "success", "ok"))
        ok, reason = wait_for_statuses(
            api, "o/harness-sandbox", "sha", [HARNESS_CONTEXT, "external/verify"], timeout=5, poll=1
        )
        self.assertFalse(ok)
        self.assertIn("external/verify failed", reason)

    def test_timeout_when_status_missing(self) -> None:
        api = FakeAPI(files(), external="none")
        ok, reason = wait_for_statuses(api, "o/harness-sandbox", "sha", [HARNESS_CONTEXT], timeout=1, poll=1)
        self.assertFalse(ok)
        self.assertIn("timeout", reason)

    def test_untrusted_creator_is_ignored(self) -> None:
        """P2: external/verify от чужого creator'а не засчитывается."""
        api = FakeAPI(files(), external="success", external_creator="someone-else")
        ok, reason = wait_for_statuses(
            api, "o/harness-sandbox", "sha", ["external/verify"], timeout=1, poll=1
        )
        self.assertFalse(ok)
        self.assertIn("timeout", reason)

    def test_combined_status_without_creator_is_rejected(self) -> None:
        """P2: combined-статус (без creator) не проходит fail-closed."""
        class CombinedOnly:
            def combined_status(self, repo, ref):
                return {
                    "statuses": [
                        {
                            "context": "external/verify",
                            "state": "success",
                            "updated_at": "2026-12-02T00:00:05Z",
                            # реальный combined-ответ не содержит creator
                        }
                    ]
                }
        ok, reason = wait_for_statuses(
            CombinedOnly(), "o/harness-sandbox", "sha", ["external/verify"],
            timeout=1, poll=1,
        )
        self.assertFalse(ok)
        self.assertIn("timeout", reason)

    def test_empty_timestamp_fails_closed(self) -> None:
        """P2: статус без updated_at/created_at не пропускает stale-проверку."""
        class EmptyStampAPI:
            def commit_statuses(self, repo, ref):
                return [
                    {
                        "context": "external/verify",
                        "state": "success",
                        "created_at": "",
                        "updated_at": "",
                        "creator": {
                            "login": "free-autonomy-harness-bot[bot]"
                        },
                    }
                ]
        ok, reason = wait_for_statuses(
            EmptyStampAPI(), "o/harness-sandbox", "sha", ["external/verify"],
            timeout=1, poll=1,
        )
        self.assertFalse(ok)
        self.assertIn("missing-timestamp", reason)

    def test_status_for_other_sha_is_rejected(self) -> None:
        """P2: per-status sha, не совпадающий с head SHA, не засчитывается."""
        class ForeignShaAPI:
            def get(self, path):
                return None
            def commit_statuses(self, repo, ref):
                return [
                    {
                        "context": "external/verify",
                        "state": "success",
                        "sha": "other-sha",
                        "created_at": "2026-12-02T00:00:05Z",
                        "creator": {
                            "login": "free-autonomy-harness-bot[bot]"
                        },
                    }
                ]
        ok, reason = wait_for_statuses(
            ForeignShaAPI(), "o/harness-sandbox", "sha", ["external/verify"],
            timeout=1, poll=1,
        )
        self.assertFalse(ok)

    def test_stale_failure_is_ignored(self) -> None:
        api = FakeAPI(files(), external="failure")
        api.external_updated_at = "2026-12-02T00:00:00Z"
        api.statuses.append(("sha", HARNESS_CONTEXT, "success", "ok"))
        # since новее статуса: старый failure не должен ронять свежий dispatch.
        ok, reason = wait_for_statuses(
            api,
            "o/harness-sandbox",
            "sha",
            [HARNESS_CONTEXT, "external/verify"],
            timeout=1,
            poll=1,
            since="2026-12-02T00:00:01Z",
        )
        self.assertFalse(ok)
        self.assertNotIn("failed", reason)
        self.assertIn("timeout", reason)


class ScaffoldTargetTest(unittest.TestCase):
    def _gate_mocks(self, *, gate_result=(True, [])):
        """Моки свежего meta-review/collect/gate на уровне deploy.scaffold."""
        review = mock.patch(
            "deploy.scaffold.dispatch_and_wait_meta_review",
            return_value={"id": 777},
        )
        collect = mock.patch(
            "deploy.scaffold.collect_premerge_inputs",
            return_value={"head_sha": "commit-1", "force_merge": False},
        )
        gate = mock.patch(
            "deploy.scaffold.premerge_gate", return_value=gate_result
        )
        return review, collect, gate

    def test_creates_pr_and_merges(self) -> None:
        api = FakeAPI(files())
        verify = FakeAPI(files())
        review_patch, collect_patch, gate_patch = self._gate_mocks()
        with review_patch as review, collect_patch as collect, gate_patch as gate:
            result = scaffold_target(
                api, "sandbox", manifest(), verify_repo="o/fah-verify",
                verify_api=verify, verify_token="verify-token",
            )
        self.assertEqual(result["action"], "create")
        self.assertEqual(result["pr"], 1)
        self.assertTrue(result["merged"])
        self.assertTrue(result["premerge_gate"]["ok"])
        path, payload = api.puts[0]
        self.assertEqual(path, f"{PREFIX}contents/{WORKFLOW_PATH}")
        self.assertEqual(payload["branch"], result["branch"])
        content = base64.b64decode(payload["content"]).decode("utf-8")
        self.assertIn(MANAGED_MARKER, content)
        self.assertIn("name: Deploy to GitHub Pages", content)
        # harness/verify ставится на exact head коммита PR — только после
        # external verify и свежего meta-review.
        self.assertTrue(any(ctx == HARNESS_CONTEXT and state == "success" for _, ctx, state, _ in api.statuses))
        self.assertEqual(review.call_args.args[5], result["head_sha"])
        self.assertEqual(review.call_args.kwargs["channel_id"], "sandbox")
        collect.assert_called_once()
        self.assertEqual(collect.call_args.args[2], result["head_sha"])
        gate.assert_called_once()
        # external/verify dispatched в verify-репо отдельным токеном.
        self.assertTrue(any(path.endswith("/dispatches") for path, _ in verify.posts))
        # Merge pinned по exact head SHA.
        self.assertEqual(api.merged, [(1, result["head_sha"])])
        self.assertIn(result["branch"], api.deleted)

    def test_dry_run_writes_nothing(self) -> None:
        api = FakeAPI(files())
        result = scaffold_target(api, "sandbox", manifest(), dry_run=True)
        self.assertEqual(result["action"], "create")
        self.assertTrue(result["dry_run"])
        self.assertEqual(api.puts, [])
        self.assertEqual(api.merged, [])

    def test_foreign_workflow_is_not_overwritten(self) -> None:
        data = files()
        data[WORKFLOW_PATH] = "name: чужой\n"
        api = FakeAPI(data)
        with self.assertRaisesRegex(HarnessError, "not harness-managed"):
            scaffold_target(api, "sandbox", manifest())
        self.assertEqual(api.puts, [])

    def test_missing_lockfile_stops(self) -> None:
        api = FakeAPI({"package.json": json.dumps(PACKAGE)})
        with self.assertRaisesRegex(HarnessError, "package-lock.json"):
            scaffold_target(api, "sandbox", manifest())

    def test_target_without_deployment_is_refused(self) -> None:
        api = FakeAPI(files())
        with self.assertRaisesRegex(HarnessError, "no deployment section"):
            scaffold_target(api, "sandbox", {"alias": "sandbox", "repo": "o/harness-sandbox"})

    def test_base_path_defaults_to_repo_name(self) -> None:
        api = FakeAPI(files())
        result = scaffold_target(api, "sandbox", manifest(), merge=False)
        self.assertEqual(result["base_path"], "/harness-sandbox/")
        content = base64.b64decode(api.puts[0][1]["content"]).decode("utf-8")
        self.assertIn("does not use the Pages base path /harness-sandbox/", content)

    def test_failed_external_verify_blocks_merge(self) -> None:
        api = FakeAPI(files(), external="failure")
        verify = FakeAPI(files())
        with self.assertRaisesRegex(HarnessError, "not mergeable"):
            scaffold_target(
                api, "sandbox", manifest(), verify_repo="o/fah-verify", verify_api=verify
            )
        self.assertEqual(api.merged, [])

    def test_existing_file_is_updated(self) -> None:
        data = files()
        data[WORKFLOW_PATH] = f"# {MANAGED_MARKER}\nстарая версия\n"
        api = FakeAPI(data)
        result = scaffold_target(api, "sandbox", manifest(), merge=False)
        self.assertEqual(result["action"], "update")
        payload = api.puts[0][1]
        self.assertEqual(payload["sha"], f"sha-{WORKFLOW_PATH}")
        content = base64.b64decode(payload["content"]).decode("utf-8")
        self.assertIn(MANAGED_MARKER, content)

    def test_status_is_posted_after_the_since_mark(self) -> None:
        # Регрессия: свой статус harness/verify ставился ДО метки since и
        # выглядел «старым» — ожидание статусов не завершалось никогда.
        # Теперь harness/verify постится только после external verify и
        # meta-review — тем более не раньше since.
        api = FakeAPI(files())
        verify = FakeAPI(files())
        review_patch, collect_patch, gate_patch = self._gate_mocks()
        with review_patch, collect_patch, gate_patch:
            result = scaffold_target(
                api, "sandbox", manifest(), verify_repo="o/fah-verify",
                verify_api=verify, verify_token="verify-token",
            )
        since = result["since"]
        status_time = api.status_times[(result["head_sha"], HARNESS_CONTEXT)]
        self.assertGreaterEqual(status_time, since)

    def test_existing_branch_file_is_not_committed_twice(self) -> None:
        api = FakeAPI(files())
        branch = "harness/scaffold-pages-deploy-base-sha"
        api.branches[branch] = "branch-tip"
        api.branch_files[branch] = {
            WORKFLOW_PATH: render_workflow(
                name="Deploy to GitHub Pages",
                branch="main",
                commands=build_commands(PACKAGE),
                artifact_dir="dist",
                node_version="22",
                base_path="/harness-sandbox/",
            )
        }
        result = scaffold_target(api, "sandbox", manifest(), merge=False)
        self.assertEqual(result["head_sha"], "branch-tip")
        self.assertEqual(api.puts, [])

    def test_merge_without_gate_config_fails_closed(self) -> None:
        # Нет verify_repo/token/META_REVIEW_APP_ID — gate недоступен: merge
        # запрещён, harness/verify=success сам не ставится.
        api = FakeAPI(files())
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(HarnessError, "premerge gate unavailable"):
                scaffold_target(api, "sandbox", manifest(), verify_repo="")
        self.assertEqual(api.merged, [])
        self.assertFalse(
            any(
                ctx == HARNESS_CONTEXT and state == "success"
                for _, ctx, state, _ in api.statuses
            )
        )

    def test_gate_block_prevents_merge(self) -> None:
        api = FakeAPI(files())
        verify = FakeAPI(files())
        review_patch, collect_patch, gate_patch = self._gate_mocks(
            gate_result=(False, ["review_success is not true"])
        )
        with review_patch, collect_patch, gate_patch:
            with self.assertRaisesRegex(HarnessError, "premerge gate blocked"):
                scaffold_target(
                    api, "sandbox", manifest(), verify_repo="o/fah-verify",
                    verify_api=verify, verify_token="verify-token",
                )
        self.assertEqual(api.merged, [])

    def test_no_merge_skips_meta_review_but_attests_after_external(self) -> None:
        api = FakeAPI(files())
        verify = FakeAPI(files())
        with mock.patch(
            "deploy.scaffold.dispatch_and_wait_meta_review"
        ) as review:
            result = scaffold_target(
                api, "sandbox", manifest(), merge=False,
                verify_repo="o/fah-verify", verify_api=verify,
                verify_token="verify-token",
            )
        review.assert_not_called()
        self.assertFalse(result["merged"])
        self.assertEqual(api.merged, [])
        self.assertTrue(result["external_verified"])
        self.assertTrue(
            any(
                ctx == HARNESS_CONTEXT and state == "success"
                for _, ctx, state, _ in api.statuses
            )
        )

    def test_forced_merge_with_immune_paths(self) -> None:
        # FORCE_MERGE + configured immune: чистый полный список файлов —
        # forced merge проходит с пометкой; immune-файл — blocked.
        clean = manifest()
        clean["immune_paths"] = ["verify/"]
        api = FakeAPI(files())
        with mock.patch.dict(os.environ, {"FORCE_MERGE": "true"}, clear=True):
            result = scaffold_target(api, "sandbox", clean, verify_repo="")
        self.assertTrue(result["merged"])
        self.assertTrue(result["premerge_gate"]["forced"])
        self.assertTrue(result["premerge_gate"]["ok"])

        class ImmuneAPI(FakeAPI):
            def pull_files(self, repo: str, number: int, **kwargs) -> list[dict]:
                return [{"filename": "verify/evil.py"}]

        dirty = manifest()
        dirty["immune_paths"] = ["verify/"]
        api2 = ImmuneAPI(files())
        with mock.patch.dict(os.environ, {"FORCE_MERGE": "true"}, clear=True):
            with self.assertRaisesRegex(HarnessError, "immune paths touched"):
                scaffold_target(api2, "sandbox", dirty, verify_repo="")
        self.assertEqual(api2.merged, [])


if __name__ == "__main__":
    unittest.main()
