"""Trusted producer harness/verify для существующего PR (publish/verify_pr).

Unit-тесты на фейках API/clone/guard/verify (успех, stale SHA, fork/base
mismatch, guard fail без статуса, external timeout) плюс интеграция
реального `stage_pr_diff` с настоящим git и guard.check, и wiring-тесты
workflow (только workflow_dispatch с main, inputs только через env).
"""
from __future__ import annotations

import copy
import re
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

import publish.verify_pr as vp
from guard.check import check as real_guard_check, load_rules
from scripts.common import HarnessError

ROOT = Path(__file__).resolve().parents[1]
REPO = "o/harness-core"
HEAD = "a" * 40
OTHER_SHA = "c" * 40
BASE_SHA = "b" * 40


def make_pr(
    *,
    state: str = "open",
    draft: bool = False,
    base_ref: str = "main",
    base_repo: str = REPO,
    head_repo: str | None = REPO,
    head_sha: str = HEAD,
    base_sha: str = BASE_SHA,
) -> dict:
    return {
        "number": 123,
        "state": state,
        "draft": draft,
        "base": {
            "ref": base_ref,
            "sha": base_sha,
            "repo": {"full_name": base_repo} if base_repo else None,
        },
        "head": {
            "ref": "harness/issue-1",
            "sha": head_sha,
            "repo": {"full_name": head_repo} if head_repo else None,
        },
    }


MANIFEST = {
    "alias": "core",
    "repo": REPO,
    "branch": "main",
    "kernel_paths": ["publish/", ".github/"],
    "allow_guard_paths": [],
    "require_external_verify": True,
    "verify": [{"name": "unit-tests", "run": "python -m unittest discover -s tests"}],
}


class FakeTargetAPI:
    """GitHub API target-репо: PR, issue, статусы (latest по контексту)."""

    def __init__(self) -> None:
        self.token = "fake-target-token"
        self.pr = make_pr()
        self.issue = {"labels": [{"name": "allow-deps"}]}
        self.statuses: list[tuple] = []  # (sha, context, state, description, target_url)
        self.latest: dict[tuple[str, str], dict] = {}
        self.merged: list[tuple] = []
        self.external_on_dispatch = True
        self._clock = datetime(2026, 1, 1, 0, 0, 10, tzinfo=timezone.utc)

    def _tick(self) -> str:
        stamp = self._clock.strftime("%Y-%m-%dT%H:%M:%SZ")
        self._clock += timedelta(seconds=1)
        return stamp

    def seed_old_external_success(self) -> None:
        self.latest[(HEAD, "external/verify")] = {
            "context": "external/verify",
            "state": "success",
            "description": "old external success from a previous run",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }

    def mark_external_fresh_success(self) -> None:
        if not self.external_on_dispatch:
            return
        stamp = self._tick()
        self.latest[(HEAD, "external/verify")] = {
            "context": "external/verify",
            "state": "success",
            "description": "fresh external success",
            "created_at": stamp,
            "updated_at": stamp,
        }

    # ------------------------------------------------------------------ reads
    def get_pull(self, repo: str, number: int) -> dict:
        assert "/" in repo and number == 123
        return copy.deepcopy(self.pr)

    def get_issue(self, repo: str, number: int) -> dict:
        assert repo == REPO and number == 7
        return copy.deepcopy(self.issue)

    def combined_status(self, repo: str, ref: str) -> dict:
        assert "/" in repo
        return {
            "statuses": [
                dict(entry) for (sha, _ctx), entry in self.latest.items() if sha == ref
            ]
        }

    # ----------------------------------------------------------------- writes
    def create_status(self, repo, sha, context, state, description="", target_url=None):
        self.statuses.append((sha, context, state, description, target_url))
        stamp = self._tick()
        entry = {
            "context": context,
            "state": state,
            "description": description,
            "created_at": stamp,
            "updated_at": stamp,
        }
        self.latest[(sha, context)] = entry
        return dict(entry)

    def merge_pull(self, *args, **kwargs):  # producer не должен мержить никогда
        self.merged.append((args, kwargs))
        return {"merged": True}


class FakeVerifyAPI:
    def __init__(self, on_dispatch=None) -> None:
        self.posts: list[tuple[str, dict]] = []
        self.on_dispatch = on_dispatch

    def post(self, path: str, data: dict) -> dict:
        self.posts.append((path, data))
        if self.on_dispatch is not None:
            self.on_dispatch()
        return {}


class VerifyPrTest(unittest.TestCase):
    def setUp(self) -> None:
        self.api = FakeTargetAPI()
        self.verify_api = FakeVerifyAPI(on_dispatch=self.api.mark_external_fresh_success)
        self.clone_calls: list[tuple] = []
        self.stage_calls: list[tuple] = []
        self.guard_calls: list[tuple] = []
        self.verify_calls: list[tuple] = []
        self.cloned_head = HEAD
        self.guard_report = {
            "ok": True,
            "violations": [],
            "requires_approval": True,
            "approval_paths": ["publish/verify_pr.py"],
            "files": ["publish/verify_pr.py"],
        }
        self.verify_report = {
            "ok": True,
            "checks": [{"name": "unit-tests", "ok": True, "exit_code": 0}],
        }
        self.on_verify = None

        def fake_clone(repo, sha, dest, token, depth=1):
            self.clone_calls.append((repo, sha, Path(dest), token, depth))
            Path(dest).mkdir(parents=True, exist_ok=True)
            (Path(dest) / "README.md").write_text("head\n", encoding="utf-8")
            return Path(dest)

        def fake_stage(repo_dir, base_ref="main"):
            self.stage_calls.append((Path(repo_dir), base_ref))
            patch = Path(repo_dir).parent / "pr-diff.patch"
            patch.write_text("diff --git a/x b/x\n+change\n", encoding="utf-8")
            return patch

        def fake_guard(repo_dir, **kwargs):
            self.guard_calls.append((Path(repo_dir), kwargs))
            return dict(self.guard_report)

        def fake_verify(repo_dir, manifest):
            self.verify_calls.append((Path(repo_dir), manifest))
            if self.on_verify is not None:
                self.on_verify()
            return dict(self.verify_report)

        def fake_git(repo_dir, *args, **_kwargs):
            if args[:2] == ("rev-parse", "HEAD"):
                return SimpleNamespace(stdout=self.cloned_head + "\n", stderr="", returncode=0)
            return SimpleNamespace(stdout="", stderr="", returncode=0)

        for target, replacement in (
            ("clone_target", fake_clone),
            ("stage_pr_diff", fake_stage),
            ("guard_check", fake_guard),
            ("verify_in_copy", fake_verify),
            ("git", fake_git),
        ):
            patcher = mock.patch.object(vp, target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _run(self, **overrides):
        kwargs = {
            "pr_number": 123,
            "head_sha": HEAD,
            "target": "core",
            "issue": None,
            "verify_repo": "o/fah-verify",
            "run_url": "https://example/run/1",
            "token": "fake-target-token",
            "timeout": 5,
            "poll": 1,
            "manifest": dict(MANIFEST),
            "rules": {},
        }
        kwargs.update(overrides)
        return vp.verify_pr(self.api, self.verify_api, **kwargs)

    def _harness_statuses(self) -> list[tuple]:
        return [s for s in self.api.statuses if s[1] == "harness/verify"]

    # ------------------------------------------------------------------ success
    def test_success_posts_status_and_dispatches_external_ref(self) -> None:
        result = self._run(issue=7)

        self.assertEqual(result["head_sha"], HEAD)
        self.assertEqual(result["base_sha"], BASE_SHA)
        self.assertEqual(result["harness_status"], "success")
        self.assertEqual(result["external_status"], "success")
        self.assertTrue(result["guard_requires_approval"])

        # Clone exact head по pin, полным fetch (depth=0 — нужен merge-base).
        self.assertEqual(len(self.clone_calls), 1)
        repo_arg, sha_arg, _dest, token_arg, depth_arg = self.clone_calls[0]
        self.assertEqual((repo_arg, sha_arg, token_arg, depth_arg),
                         (REPO, HEAD, "fake-target-token", 0))

        # Guard: diff main...head через stage_pr_diff, kernel_paths и labels issue.
        self.assertEqual(self.stage_calls[0][1], "main")
        _repo_dir, gkw = self.guard_calls[0]
        self.assertEqual(gkw["target"], "core")
        self.assertEqual(gkw["labels"], {"allow-deps"})
        self.assertEqual(gkw["kernel_paths"], ["publish/", ".github/"])
        self.assertEqual(gkw["patch_path"].name, "pr-diff.patch")
        self.assertGreater(gkw["patch_bytes"], 0)

        # Verify на копии head дерева с манифестом core.
        self.assertEqual(self.verify_calls[0][1]["alias"], "core")

        # harness/verify=success на exact head, затем pending external и dispatch.
        self.assertEqual(
            self._harness_statuses(),
            [(HEAD, "harness/verify", "success", "guard + verify passed",
              "https://example/run/1")],
        )
        contexts = [(s[1], s[2]) for s in self.api.statuses]
        self.assertIn(("external/verify", "pending"), contexts)
        self.assertLess(
            contexts.index(("harness/verify", "success")),
            contexts.index(("external/verify", "pending")),
        )
        self.assertEqual(len(self.verify_api.posts), 1)
        path, payload = self.verify_api.posts[0]
        self.assertEqual(path, "/repos/o/fah-verify/dispatches")
        self.assertEqual(payload["event_type"], "verify-ref")
        self.assertEqual(
            payload["client_payload"],
            {"mode": "ref", "target": "core", "target_repo": REPO, "head_sha": HEAD},
        )
        self.assertEqual(self.api.merged, [])

    def test_issue_labels_empty_when_issue_omitted(self) -> None:
        self._run()
        _repo_dir, gkw = self.guard_calls[0]
        self.assertEqual(gkw["labels"], set())

    def test_manifest_defaults_to_targets_core_yml(self) -> None:
        real_repo = "free-autonomy-harness/harness-core"
        self.api.pr = make_pr(base_repo=real_repo, head_repo=real_repo)
        result = self._run(manifest=None)
        _repo_dir, gkw = self.guard_calls[0]
        self.assertIn("publish/", gkw["kernel_paths"])
        self.assertEqual(result["repo"], "free-autonomy-harness/harness-core")

    # --------------------------------------------------------------- fail-closed
    def test_stale_sha_is_refused_before_clone(self) -> None:
        with self.assertRaisesRegex(HarnessError, "does not match pinned"):
            self._run(head_sha=OTHER_SHA)
        self.assertEqual(self.clone_calls, [])
        self.assertEqual(self.api.statuses, [])
        self.assertEqual(self.verify_api.posts, [])

    def test_fork_base_and_draft_mismatches_are_refused(self) -> None:
        cases = {
            "fork head": (make_pr(head_repo="someone/harness-core"), "fork PRs are refused"),
            "deleted fork head": (make_pr(head_repo=None), "fork PRs are refused"),
            "wrong base repo": (make_pr(base_repo="someone/harness-core"), "base repo is"),
            "wrong base ref": (make_pr(base_ref="develop"), "base ref is"),
            "draft": (make_pr(draft=True), "draft PRs are not verified"),
            "closed": (make_pr(state="closed"), "expected 'open'"),
        }
        for name, (pr, message) in cases.items():
            with self.subTest(case=name):
                self.api.pr = pr
                self.api.statuses.clear()
                self.clone_calls.clear()
                with self.assertRaisesRegex(HarnessError, message):
                    self._run()
                self.assertEqual(self.clone_calls, [])
                self.assertEqual(self.api.statuses, [])
                self.assertEqual(self.verify_api.posts, [])

    def test_guard_fail_posts_no_status(self) -> None:
        self.guard_report = {
            "ok": False,
            "violations": ["denied path: .env"],
            "requires_approval": False,
            "approval_paths": [],
            "files": [".env"],
        }
        with self.assertRaisesRegex(HarnessError, "guard failed.*denied path: .env"):
            self._run()
        self.assertEqual(self.api.statuses, [])
        self.assertEqual(self.verify_calls, [])
        self.assertEqual(self.verify_api.posts, [])
        self.assertEqual(self.api.merged, [])

    def test_verify_fail_posts_no_status(self) -> None:
        self.verify_report = {
            "ok": False,
            "checks": [{"name": "unit-tests", "ok": False, "exit_code": 1}],
        }
        with self.assertRaisesRegex(HarnessError, "verify failed.*unit-tests"):
            self._run()
        self.assertEqual(self._harness_statuses(), [])
        self.assertEqual(self.verify_api.posts, [])

    def test_verify_without_checks_posts_no_status(self) -> None:
        self.verify_report = {"ok": True, "checks": []}
        with self.assertRaisesRegex(HarnessError, "no checks"):
            self._run()
        self.assertEqual(self.api.statuses, [])

    def test_cloned_head_mismatch_posts_no_status(self) -> None:
        self.cloned_head = OTHER_SHA
        with self.assertRaisesRegex(HarnessError, "cloned HEAD"):
            self._run()
        self.assertEqual(self.guard_calls, [])
        self.assertEqual(self.api.statuses, [])

    def test_pr_moving_during_verify_posts_no_status(self) -> None:
        def move_pr() -> None:
            self.api.pr = make_pr(head_sha=OTHER_SHA)

        self.on_verify = move_pr
        with self.assertRaisesRegex(HarnessError, "does not match pinned"):
            self._run()
        self.assertEqual(self._harness_statuses(), [])
        self.assertEqual(self.verify_api.posts, [])

    def test_external_timeout_does_not_accept_old_success(self) -> None:
        self.api.external_on_dispatch = False
        self.api.seed_old_external_success()
        with self.assertRaisesRegex(HarnessError, "external verify.*did not pass.*timeout"):
            self._run(timeout=2, poll=1)
        # Внутренние проверки прошли честно: harness статус уже стоит, но
        # producer упал; свежий external остался pending, старый success
        # не принят и не перезаписан успехом.
        self.assertEqual(len(self._harness_statuses()), 1)
        latest_external = self.api.latest[(HEAD, "external/verify")]
        self.assertEqual(latest_external["state"], "pending")
        self.assertEqual(len(self.verify_api.posts), 1)
        self.assertEqual(self.api.merged, [])

    def test_missing_verify_config_fails_before_any_status(self) -> None:
        with self.assertRaisesRegex(HarnessError, "verify repo"):
            self._run(verify_repo="")
        with self.assertRaisesRegex(HarnessError, "verify API client"):
            vp.verify_pr(
                self.api, None, pr_number=123, head_sha=HEAD,
                verify_repo="o/fah-verify", manifest=dict(MANIFEST), rules={},
            )
        self.assertEqual(self.clone_calls, [])
        self.assertEqual(self.api.statuses, [])

    def test_non_core_target_and_bad_pin_are_refused(self) -> None:
        with self.assertRaisesRegex(HarnessError, "only target 'core'"):
            self._run(target="sandbox")
        with self.assertRaises(HarnessError):
            self._run(head_sha="not-a-sha")
        self.assertEqual(self.api.statuses, [])

    def test_producer_source_has_no_merge_or_push(self) -> None:
        source = (ROOT / "publish" / "verify_pr.py").read_text(encoding="utf-8")
        self.assertNotIn("merge_pull", source)
        self.assertNotIn("push_branch", source)
        self.assertNotIn("--force", source)


class StagePrDiffIntegrationTest(unittest.TestCase):
    """stage_pr_diff на настоящем git: staged diff = main...head для guard."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "clone"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.name", "test")
        self._git("config", "user.email", "test@local")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-qm", "base")
        base = self._git("rev-parse", "HEAD").stdout.strip()
        self._git("update-ref", "refs/remotes/origin/main", base)
        (self.repo / "README.md").write_text("head change\n", encoding="utf-8")
        pub = self.repo / "publish"
        pub.mkdir()
        (pub / "x.py").write_text("x = 1\n", encoding="utf-8")
        # Запрещённый guard'ом файл не кладём: интеграция проверяет staging.
        self._git("add", "-A")
        self._git("commit", "-qm", "head change")
        self.head = self._git("rev-parse", "HEAD").stdout.strip()

    def _git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            text=True, capture_output=True, check=True,
        )

    def test_staged_diff_is_main_dotdotdot_head(self) -> None:
        patch = vp.stage_pr_diff(self.repo)

        self.assertTrue(patch.exists())
        self.assertIn("head change", patch.read_text(encoding="utf-8"))

        rules = load_rules(ROOT / "guard" / "rules.yml")
        report = real_guard_check(
            self.repo,
            target="core",
            labels=set(),
            rules=rules,
            patch_bytes=patch.stat().st_size,
            kernel_paths=["publish/"],
            use_gitleaks=False,
            patch_path=patch,
        )
        self.assertTrue(report["ok"], report["violations"])
        self.assertEqual(sorted(report["files"]), ["README.md", "publish/x.py"])
        self.assertIn("publish/x.py", report["approval_paths"])

        # Восстановление head для verify_in_copy: HEAD снова exact head, чисто.
        vp._restore_head(self.repo, self.head)
        self.assertEqual(self._git("rev-parse", "HEAD").stdout.strip(), self.head)
        self.assertEqual(self._git("status", "--porcelain").stdout.strip(), "")


class VerifyPrWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = (ROOT / ".github" / "workflows" / "verify-pr.yml").read_text(
            encoding="utf-8"
        )
        self.data = yaml.safe_load(self.text)
        self.steps = self.data["jobs"]["verify-pr"]["steps"]
        self.names = [step.get("name") for step in self.steps]

    def _step(self, name: str) -> dict:
        return next(step for step in self.steps if step.get("name") == name)

    def test_only_workflow_dispatch_trigger(self) -> None:
        triggers = self.data.get("on", self.data.get(True))
        self.assertEqual(list(triggers), ["workflow_dispatch"])

    def test_inputs_shape(self) -> None:
        triggers = self.data.get("on", self.data.get(True))
        inputs = triggers["workflow_dispatch"]["inputs"]
        self.assertEqual(set(inputs), {"pr", "target", "head_sha", "issue"})
        self.assertTrue(inputs["pr"]["required"])
        self.assertTrue(inputs["head_sha"]["required"])
        self.assertEqual(inputs["target"]["default"], "core")
        self.assertFalse(inputs["issue"]["required"])
        self.assertEqual(inputs["issue"].get("default"), "")

    def test_checkout_is_trusted_main(self) -> None:
        checkout = self.steps[0]
        self.assertEqual(checkout["uses"], "actions/checkout@v4")
        self.assertEqual(checkout["with"]["ref"], "main")
        self.assertEqual(checkout["with"]["persist-credentials"], False)

    def test_permissions_are_read_only_by_default(self) -> None:
        self.assertEqual(self.data["permissions"], {"contents": "read"})

    def test_inputs_only_through_env(self) -> None:
        bad = re.compile(r"\$\{\{\s*(inputs\.|github\.event\.inputs\.)")
        for step in self.steps:
            run = step.get("run")
            if isinstance(run, str):
                self.assertIsNone(bad.search(run), step.get("name"))
        env = self._step("Verify PR")["env"]
        self.assertEqual(env["PR_NUMBER"], "${{ inputs.pr }}")
        self.assertEqual(env["TARGET_ALIAS"], "${{ inputs.target }}")
        self.assertEqual(env["HEAD_SHA_PIN"], "${{ inputs.head_sha }}")
        self.assertEqual(env["ISSUE_NUMBER"], "${{ inputs.issue }}")
        run = self._step("Verify PR")["run"]
        self.assertIn('python publish/verify_pr.py "${ARGS[@]}"', run)
        self.assertIn('--head-sha "$HEAD_SHA_PIN"', run)

    def test_app_token_permissions_are_minimal(self) -> None:
        target = self._step("Target token (statuses write)")["with"]
        self.assertEqual(target["permission-contents"], "read")
        self.assertEqual(target["permission-pull-requests"], "read")
        self.assertEqual(target["permission-issues"], "read")
        self.assertEqual(target["permission-statuses"], "write")
        self.assertNotIn("permission-workflows", target)
        verify = self._step("Verify token (dispatch external check)")["with"]
        self.assertEqual(verify["permission-contents"], "write")
        self.assertNotIn("permission-statuses", verify)
        self.assertNotIn("permission-actions", verify)

    def test_workflow_has_no_force_or_merge_calls(self) -> None:
        self.assertNotIn("merge_pull", self.text)
        self.assertNotIn("force_merge", self.text)
        self.assertNotIn("--force", self.text)
        self.assertNotIn("download-artifact", self.text)


if __name__ == "__main__":
    unittest.main()
