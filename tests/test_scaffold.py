from __future__ import annotations

import base64
import io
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

    def __init__(self, files: dict[str, str] | None = None, *, external: str = "success") -> None:
        self.files = dict(files or {})
        self.branch_files: dict[str, dict[str, str]] = {}
        self.external = external
        self.external_updated_at = ""
        self.puts: list[tuple[str, dict]] = []
        self.posts: list[tuple[str, dict]] = []
        self.statuses: list[tuple[str, str, str, str]] = []
        self.status_times: dict[tuple[str, str], str] = {}
        self.pulls: list[dict] = []
        self.merged: list[tuple[int, str]] = []
        self.merge_messages: list[str] = []
        self.deleted: list[str] = []
        self.branches = {"main": "base-sha"}
        self.commit_counter = 0
        # Check runs на head SHA (native CI + meta-review) и «свежий»
        # meta-review run, который появляется после dispatch (как в жизни:
        # до dispatch его нет — иначе gate нельзя было бы удовлетворить).
        self.checks: list[dict] = []
        self.fresh_review_sha: str = ""
        self.fresh_review_app: dict = {"id": 15368, "slug": "github-actions"}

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
        return {"commit": {"sha": f"{self.commit_counter:040x}"}}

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
        items = [
            {
                "context": context,
                "state": state,
                "description": description,
                "sha": sha,
                "creator": {"login": "free-autonomy-harness-bot[bot]"},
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
                    "sha": ref,
                    "creator": {"login": "free-autonomy-harness-bot[bot]"},
                    "updated_at": self.external_updated_at
                    or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            )
        return {"statuses": items}

    def check_runs(self, repo: str, sha: str) -> list[dict]:
        runs = list(self.checks)
        if self.fresh_review_sha and self.fresh_review_sha == sha:
            runs.append(
                {
                    "id": 99,
                    "name": "meta-review",
                    "status": "completed",
                    "conclusion": "success",
                    "head_sha": sha,
                    "details_url": "https://github.com/o/fah-verify/actions/runs/99",
                    "app": dict(self.fresh_review_app),
                }
            )
        return runs

    def pull_files(self, repo: str, number: int, *, max_pages: int = 100) -> list[dict]:
        return [{"filename": WORKFLOW_PATH}]

    def list_pulls(self, repo: str, *, state: str = "open", head: str | None = None, base: str | None = None) -> list[dict]:
        return list(self.pulls)

    def create_pull(self, repo: str, title: str, head: str, base: str, body: str) -> dict:
        pr = {"number": len(self.pulls) + 1, "head": {"ref": head}, "base": {"ref": base}, "html_url": "https://example/pr/1"}
        self.pulls.append(pr)
        return pr

    def merge_pull(self, repo: str, number: int, sha: str, **kwargs) -> dict:
        self.merged.append((number, sha))
        self.merge_messages.append(str(kwargs.get("message") or ""))
        return {"merged": True, "sha": sha}

    def delete_branch(self, repo: str, branch: str) -> None:
        self.deleted.append(branch)


class ReviewDispatcher:
    """Токен-клиент verify-репо: dispatch ставит свежий meta-review run.

    Эмулирует настоящий контур: до dispatch на SHA нет свежего вердикта,
    после — независимый ревьюер публикует check run `meta-review` на точном
    head SHA (иначе доверенный scaffold/chronicle путь deadlock'ился бы).
    """

    def __init__(self, target: FakeAPI) -> None:
        self.target = target
        self.posts: list[tuple[str, dict]] = []

    def post(self, path: str, payload: dict) -> dict:
        self.posts.append((path, payload))
        if path.endswith("/dispatches"):
            client_payload = payload.get("client_payload") or {}
            self.target.fresh_review_sha = str(client_payload.get("head_sha") or "")
        return {}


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
    def test_creates_pr_and_merges(self) -> None:
        api = FakeAPI(files())
        verify = FakeAPI(files())
        dispatcher = ReviewDispatcher(api)
        with (
            mock.patch.dict(
                os.environ,
                {
                    "VERIFY_REPO": "o/fah-verify",
                    "VERIFY_TOKEN": "verify-token",
                    "META_REVIEW_APP_ID": "15368",
                    "HARNESS_APP_ID": "15368",
                },
                clear=True,
            ),
            mock.patch(
                "scripts.premerge_gate.GitHub", return_value=dispatcher
            ) as dispatcher_client,
        ):
            result = scaffold_target(
                api,
                "sandbox",
                manifest(),
                verify_repo="o/fah-verify",
                verify_api=verify,
                poll=0,
            )
        self.assertEqual(result["action"], "create")
        self.assertEqual(result["pr"], 1)
        self.assertTrue(result["merged"])
        self.assertFalse(result["forced"])
        self.assertTrue(result["premerge_gate"]["ok"])
        path, payload = api.puts[0]
        self.assertEqual(path, f"{PREFIX}contents/{WORKFLOW_PATH}")
        self.assertEqual(payload["branch"], result["branch"])
        content = base64.b64decode(payload["content"]).decode("utf-8")
        self.assertIn(MANAGED_MARKER, content)
        self.assertIn("name: Deploy to GitHub Pages", content)
        # Статус harness/verify ставится на head коммита PR.
        self.assertTrue(any(ctx == HARNESS_CONTEXT and state == "success" for _, ctx, state, _ in api.statuses))
        # external/verify dispatched в verify-репо отдельным токеном.
        self.assertTrue(any(path.endswith("/dispatches") for path, _ in verify.posts))
        self.assertEqual(api.merged[0][0], 1)
        self.assertIn(result["branch"], api.deleted)
        # Свежий независимый вердикт запрошен на точном head SHA.
        dispatcher_client.assert_called_once()
        dispatches = [p for p, _ in dispatcher.posts if p.endswith("/dispatches")]
        self.assertEqual(len(dispatches), 1)
        self.assertEqual(dispatcher.target.fresh_review_sha, result["head_sha"])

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
        api = FakeAPI(files())
        verify = FakeAPI(files())
        result = scaffold_target(
            api,
            "sandbox",
            manifest(),
            verify_repo="o/fah-verify",
            verify_api=verify,
            merge=False,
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


class ScaffoldGateTest(unittest.TestCase):
    """Gate на merge scaffold: fresh review, блокировки, FORCE_MERGE."""

    def _merge_with_review(
        self, api: FakeAPI, env: dict[str, str] | None = None
    ) -> dict:
        dispatcher = ReviewDispatcher(api)
        full_env = {
            "VERIFY_REPO": "o/fah-verify",
            "VERIFY_TOKEN": "verify-token",
            "META_REVIEW_APP_ID": "15368",
            "HARNESS_APP_ID": "15368",
            **(env or {}),
        }
        with (
            mock.patch.dict(os.environ, full_env, clear=True),
            mock.patch("scripts.premerge_gate.GitHub", return_value=dispatcher),
        ):
            return scaffold_target(
                api,
                "sandbox",
                manifest(),
                verify_repo="o/fah-verify",
                verify_api=FakeAPI(files()),
                poll=0,
            )

    def test_scaffold_without_fresh_review_does_not_deadlock(self) -> None:
        """До dispatch свежего meta-review нет — dispatch/wait создаёт его.

        Раньше gate требовал независимый вердикт, который на доверенном
        пути никто не запрашивал: merge был возможен только через
        FORCE_MERGE (deadlock).
        """
        api = FakeAPI(files())
        self.assertFalse(api.check_runs("o/harness-sandbox", api.branches["main"]))
        result = self._merge_with_review(api)
        self.assertTrue(result["merged"])
        self.assertTrue(result["premerge_gate"]["ok"])
        # Свежий run появился именно на head SHA PR, а не был старым.
        self.assertEqual(api.fresh_review_sha, result["head_sha"])

    def test_reviewer_app_identity_is_enforced_when_configured(self) -> None:
        api = FakeAPI(files())
        with self.assertRaisesRegex(HarnessError, "reviewer app"):
            self._merge_with_review(api, env={"META_REVIEW_APP_ID": "999999"})

    def test_reviewer_app_identity_accepts_configured_app(self) -> None:
        api = FakeAPI(files())
        result = self._merge_with_review(api, env={"META_REVIEW_APP_ID": "15368"})
        self.assertTrue(result["merged"])

    def test_missing_gate_evidence_blocks_merge(self) -> None:
        api = FakeAPI(files())
        api.checks = []
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch(
                "deploy.scaffold.dispatch_and_wait_meta_review",
                return_value={"id": 44},
            ),
        ):
            with self.assertRaisesRegex(HarnessError, "premerge gate blocked merge"):
                scaffold_target(api, "sandbox", manifest(), poll=0)
        self.assertEqual(api.merged, [])
        self.assertEqual(api.deleted, [])

    def test_blocked_gate_outputs_structured_verdict(self) -> None:
        """ok/forced/reasons не теряются при блокировке: вердикт печатается
        в stderr и дублируется в сообщении HarnessError."""
        api = FakeAPI(files())
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch(
                "deploy.scaffold.dispatch_and_wait_meta_review",
                return_value={"id": 44},
            ),
            mock.patch(
                "deploy.scaffold.premerge_gate",
                return_value=(False, ["checks are missing or not successful"]),
            ),
            mock.patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            with self.assertRaises(HarnessError) as ctx:
                scaffold_target(api, "sandbox", manifest(), poll=0)
        message = str(ctx.exception)
        self.assertIn("premerge gate blocked merge", message)
        self.assertIn('"ok": false', message)
        self.assertIn('"forced": false', message)
        self.assertIn("checks are missing or not successful", message)
        self.assertIn("premerge_gate=", message)
        self.assertIn("premerge_gate=", err.getvalue())

    def test_lowercase_force_merge_is_not_a_bypass(self) -> None:
        api = FakeAPI(files())
        api.checks = []
        with (
            mock.patch.dict(os.environ, {"force_merge": "true"}, clear=True),
            mock.patch(
                "deploy.scaffold.dispatch_and_wait_meta_review",
                return_value={"id": 44},
            ),
        ):
            with self.assertRaisesRegex(HarnessError, "premerge gate blocked merge"):
                scaffold_target(api, "sandbox", manifest(), poll=0)
        self.assertEqual(api.merged, [])

    def test_force_merge_is_the_only_bypass(self) -> None:
        api = FakeAPI(files())
        api.checks = []
        with mock.patch.dict(os.environ, {"FORCE_MERGE": "true"}, clear=True):
            result = scaffold_target(api, "sandbox", manifest(), poll=0)
        self.assertTrue(result["merged"])
        self.assertTrue(result["premerge_gate"]["forced"])
        self.assertTrue(result["forced"])
        self.assertEqual(len(api.merged), 1)
        self.assertIn("FORCE_MERGE", api.merge_messages[0])


if __name__ == "__main__":
    unittest.main()
