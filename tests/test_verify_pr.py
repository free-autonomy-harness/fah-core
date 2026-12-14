"""Трёхфазный producer harness/verify (scripts/verify_pr).

Фазы тестируются на fake GitHub по отдельности:
prepare (валидация + pending, без clone/guard), check (result JSON без
логов/секретов, guard fail не даёт ok), report (перепроверка head,
provenance creator allowlist, pending external ДО dispatch). Плюс
интеграция реального stage_pr_diff с git и guard.check и wiring-тесты
workflow (token separation: у check нет App-токенов в env).
"""
from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

import scripts.verify_pr as vp
from guard.check import check as real_guard_check, load_rules
from scripts.common import HarnessError

ROOT = Path(__file__).resolve().parents[1]
REPO = "o/harness-core"
HEAD = "a" * 40
OTHER_SHA = "c" * 40
BASE_SHA = "b" * 40
BOT = "free-autonomy-harness-bot[bot]"
RUN_URL = "https://example/run/1"


def make_pr(
    *,
    state: str = "open",
    draft: bool = False,
    base_ref: str = "main",
    base_repo: str = REPO,
    head_repo: str | None = REPO,
    head_sha: str = HEAD,
    base_sha: str = BASE_SHA,
    association: str | None = "OWNER",
    user_login: str = "owner",
    labels: list | None = None,
) -> dict:
    pr: dict = {
        "number": 123,
        "state": state,
        "draft": draft,
        "user": {"login": user_login},
        "labels": labels if labels is not None else [{"name": "allow-deps"}, {"name": "target:core"}],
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
    if association is not None:
        pr["author_association"] = association
    return pr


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
    """GitHub API target-репо: PR, repo meta, статусы с creator."""

    def __init__(self) -> None:
        self.token = "fake-target-token"
        self.pr = make_pr()
        self.default_branch_value = "main"
        self.statuses: list[tuple] = []  # (sha, context, state, description, target_url)
        self.latest: dict[tuple[str, str], dict] = {}
        self.merged: list[tuple] = []
        # Кем выглядит creator harness/verify=success (provenance-тест
        # подставляет чужого бота, остальные статусы — всегда наш бот).
        self.success_creator = BOT
        self._clock = datetime(2026, 1, 1, 0, 0, 10, tzinfo=timezone.utc)

    def _tick(self) -> str:
        stamp = self._clock.strftime("%Y-%m-%dT%H:%M:%SZ")
        self._clock += timedelta(seconds=1)
        return stamp

    # ------------------------------------------------------------------ reads
    def get_pull(self, repo: str, number: int) -> dict:
        assert "/" in repo and number == 123
        return copy.deepcopy(self.pr)

    def get_repo(self, repo: str) -> dict:
        assert "/" in repo
        return {"default_branch": self.default_branch_value}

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
        creator = self.success_creator if (context == "harness/verify" and state == "success") else BOT
        entry = {
            "context": context,
            "state": state,
            "description": description,
            "created_at": stamp,
            "updated_at": stamp,
            "creator": {"login": creator},
        }
        self.latest[(sha, context)] = entry
        return dict(entry)

    def merge_pull(self, *args, **kwargs):  # producer не должен мержить никогда
        self.merged.append((args, kwargs))
        return {"merged": True}


class FakeVerifyAPI:
    def __init__(self) -> None:
        self.posts: list[tuple[str, dict]] = []
        self.on_dispatch = None
        self.error: Exception | None = None

    def post(self, path: str, data: dict) -> dict:
        self.posts.append((path, data))
        if self.on_dispatch is not None:
            self.on_dispatch()
        if self.error is not None:
            raise self.error
        return {}


class VerifyPrPhasedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.api = FakeTargetAPI()
        self.verify_api = FakeVerifyAPI()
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
            "checks": [{
                "name": "unit-tests", "ok": True, "exit_code": 0,
                "command": "python -m unittest SECRETLOGTOKEN",
                "stdout": "SECRETLOGTOKEN stdout", "stderr": "",
            }],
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
            return copy.deepcopy(self.verify_report)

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

    # ---------------------------------------------------------------- helpers
    def _prepare(self, **overrides):
        kwargs = {
            "pr_number": 123,
            "head_sha": HEAD,
            "target": "core",
            "manifest": dict(MANIFEST),
            "run_url": RUN_URL,
        }
        kwargs.update(overrides)
        return vp.prepare_phase(self.api, **kwargs)

    def _check(self, plan=None, **overrides):
        if plan is None:
            plan = self._prepare()
        kwargs = {
            "token": "fake-gh-token",
            "manifest": dict(MANIFEST),
            "rules": {},
        }
        kwargs.update(overrides)
        return vp.check_phase(plan, **kwargs)

    def _report(self, plan, result, **overrides):
        kwargs = {
            "plan": plan,
            "result": result,
            "verify_repo": "o/fah-verify",
            "run_url": RUN_URL,
        }
        kwargs.update(overrides)
        verify_api = kwargs.pop("verify_api", self.verify_api)
        return vp.report_phase(self.api, verify_api, **kwargs)

    def _harness_statuses(self) -> list[tuple]:
        return [s for s in self.api.statuses if s[1] == "harness/verify"]

    def _full_ok(self):
        plan = self._prepare()
        result = self._check(plan)
        self.assertTrue(result["ok"], result)
        return plan, result

    # ---------------------------------------------------------------- prepare
    def test_prepare_validates_posts_pending_and_returns_plan_without_secrets(self) -> None:
        plan = self._prepare()

        self.assertEqual(plan["schema"], vp.PLAN_SCHEMA)
        self.assertEqual(plan["repo"], REPO)
        self.assertEqual(plan["pr"], 123)
        self.assertEqual(plan["head_sha"], HEAD)
        self.assertEqual(plan["base_sha"], BASE_SHA)
        self.assertEqual(plan["base_ref"], "main")
        self.assertEqual(plan["labels"], ["allow-deps", "target:core"])
        self.assertEqual(
            self.api.statuses,
            [(HEAD, "harness/verify", "pending", "verify-pr pending", RUN_URL)],
        )
        # Никакого исполнения кода PR и внешних вызовов в prepare нет.
        self.assertEqual(self.clone_calls, [])
        self.assertEqual(self.guard_calls, [])
        self.assertEqual(self.verify_calls, [])
        self.assertEqual(self.verify_api.posts, [])
        self.assertNotIn("fake-target-token", json.dumps(plan))
        self.assertEqual(self.api.merged, [])

    def test_prepare_refusals_post_nothing(self) -> None:
        cases = {
            "stale sha": (make_pr(head_sha=OTHER_SHA), "does not match pinned"),
            "fork head": (make_pr(head_repo="someone/harness-core"), "fork PRs are refused"),
            "deleted fork head": (make_pr(head_repo=None), "fork PRs are refused"),
            "wrong base repo": (make_pr(base_repo="someone/harness-core"), "base repo is"),
            "wrong base ref": (make_pr(base_ref="develop"), "base ref is"),
            "draft": (make_pr(draft=True), "draft PRs are not verified"),
            "closed": (make_pr(state="closed"), "expected 'open'"),
            "untrusted author": (
                make_pr(association="NONE", user_login="stranger"), "author association",
            ),
            "first timer author": (
                make_pr(association="FIRST_TIMER", user_login="newbie"), "author association",
            ),
        }
        for name, (pr, message) in cases.items():
            with self.subTest(case=name):
                self.api.pr = pr
                self.api.statuses.clear()
                self.clone_calls.clear()
                with self.assertRaisesRegex(HarnessError, message):
                    self._prepare()
                self.assertEqual(self.clone_calls, [])
                self.assertEqual(self.api.statuses, [])
                self.assertEqual(self.verify_api.posts, [])

    def test_prepare_trusted_bot_author_with_none_association_passes(self) -> None:
        self.api.pr = make_pr(association="NONE", user_login=BOT)
        plan = self._prepare()
        self.assertEqual(plan["head_sha"], HEAD)
        self.assertEqual(len(self._harness_statuses()), 1)

    def test_prepare_author_association_absent_when_not_applicable(self) -> None:
        # «Если применимо»: payload без поля не блокируем (реальный REST
        # GitHub поле отдаёт всегда, и тогда проверка выше работает).
        self.api.pr = make_pr(association=None)
        self.assertNotIn("author_association", self.api.pr)
        plan = self._prepare()
        self.assertEqual(plan["head_sha"], HEAD)

    def test_prepare_allows_repo_default_branch_as_base(self) -> None:
        self.api.default_branch_value = "develop"
        self.api.pr = make_pr(base_ref="develop")
        plan = self._prepare()
        self.assertEqual(plan["base_ref"], "develop")
        # main остаётся разрешённым и при default != main.
        self.api.pr = make_pr(base_ref="main")
        self.assertEqual(self._prepare()["base_ref"], "main")

    def test_prepare_bad_pins_are_refused(self) -> None:
        for bad in ("A" * 40, "a" * 39, "a" * 41, "not-a-sha", ""):
            with self.subTest(pin=bad):
                with self.assertRaisesRegex(HarnessError, "lowercase hex"):
                    self._prepare(head_sha=bad)
        self.assertEqual(self.api.statuses, [])
        self.assertEqual(self.clone_calls, [])

    def test_prepare_non_core_target_is_refused(self) -> None:
        with self.assertRaisesRegex(HarnessError, "only target 'core'"):
            self._prepare(target="sandbox")
        self.assertEqual(self.api.statuses, [])

    # ------------------------------------------------------------------ check
    def test_check_success_result_schema_is_sanitized(self) -> None:
        plan = self._prepare()
        result = self._check(plan)

        self.assertEqual(
            list(result),
            ["schema", "repo", "pr", "head_sha", "base_sha", "guard", "verify", "ok"],
        )
        self.assertEqual(result["schema"], vp.RESULT_SCHEMA)
        self.assertEqual(result["repo"], REPO)
        self.assertEqual(result["pr"], 123)
        self.assertEqual(result["head_sha"], HEAD)
        self.assertEqual(result["base_sha"], BASE_SHA)
        self.assertTrue(result["ok"])
        self.assertTrue(result["guard"]["ok"])
        self.assertTrue(result["guard"]["requires_approval"])
        self.assertEqual(result["guard"]["approval_paths"], ["publish/verify_pr.py"])
        self.assertEqual(result["verify"], {"ok": True, "checks": [{"name": "unit-tests", "ok": True}]})

        dumped = json.dumps(result)
        self.assertNotIn("SECRETLOGTOKEN", dumped)
        self.assertNotIn("stdout", dumped)
        self.assertNotIn("command", dumped)
        self.assertNotIn("fake-gh-token", dumped)
        self.assertNotIn("violations", dumped)

        # Clone exact head полным fetch только read-only токеном фазы.
        repo_arg, sha_arg, _dest, token_arg, depth_arg = self.clone_calls[0]
        self.assertEqual((repo_arg, sha_arg, token_arg, depth_arg), (REPO, HEAD, "fake-gh-token", 0))
        # Guard: trusted main labels/kernel_paths из plan и манифеста.
        self.assertEqual(self.stage_calls[0][1], "main")
        _repo_dir, gkw = self.guard_calls[0]
        self.assertEqual(gkw["target"], "core")
        self.assertEqual(gkw["labels"], {"allow-deps", "target:core"})
        self.assertEqual(gkw["kernel_paths"], ["publish/", ".github/"])
        self.assertEqual(gkw["patch_path"].name, "pr-diff.patch")
        self.assertGreater(gkw["patch_bytes"], 0)
        self.assertEqual(self.verify_calls[0][1]["alias"], "core")
        # Check ничего не постит и никого не диспатчит.
        self.assertEqual(len(self.api.statuses), 1)  # только pending из prepare
        self.assertEqual(self.verify_api.posts, [])

    def test_check_guard_fail_result_not_ok_and_verify_not_run(self) -> None:
        self.guard_report = {
            "ok": False,
            "violations": ["denied path: .env SECRETLOGTOKEN"],
            "requires_approval": False,
            "approval_paths": [],
            "files": [".env"],
        }
        result = self._check()
        self.assertFalse(result["ok"])
        self.assertFalse(result["guard"]["ok"])
        self.assertEqual(result["verify"], {"ok": False, "checks": []})
        self.assertEqual(self.verify_calls, [])
        self.assertNotIn("SECRETLOGTOKEN", json.dumps(result))
        self.assertNotIn("violations", json.dumps(result))

    def test_check_verify_fail_and_no_checks_are_not_ok(self) -> None:
        self.verify_report = {
            "ok": False,
            "checks": [{"name": "unit-tests", "ok": False, "exit_code": 1, "stdout": "SECRETLOGTOKEN"}],
        }
        result = self._check()
        self.assertFalse(result["ok"])
        self.assertTrue(result["guard"]["ok"])
        self.assertFalse(result["verify"]["ok"])
        self.assertNotIn("SECRETLOGTOKEN", json.dumps(result))

        self.verify_report = {"ok": True, "checks": []}
        result = self._check()
        self.assertFalse(result["ok"])
        self.assertFalse(result["verify"]["ok"])

    def test_check_cloned_head_mismatch_is_not_ok(self) -> None:
        self.cloned_head = OTHER_SHA
        result = self._check()
        self.assertFalse(result["ok"])
        self.assertEqual(self.guard_calls, [])
        self.assertEqual(self.verify_calls, [])

    def test_check_malformed_plan_raises_before_clone(self) -> None:
        plan = self._prepare()
        for mutate in (
            lambda p: p.update(schema="bogus"),
            lambda p: p.update(head_sha="A" * 40),
            lambda p: p.update(pr=0),
            lambda p: p.update(repo="no-slash"),
        ):
            bad = copy.deepcopy(plan)
            mutate(bad)
            with self.assertRaises(HarnessError):
                self._check(bad)
        self.assertEqual(self.clone_calls, [])

    def test_check_cli_writes_result_file_and_exit_codes(self) -> None:
        plan = self._prepare()
        with tempfile.TemporaryDirectory() as tmp:
            plan_path = Path(tmp) / "plan.json"
            result_path = Path(tmp) / "result.json"
            plan_path.write_text(json.dumps(plan), encoding="utf-8")
            with mock.patch.object(vp, "load_target", return_value=dict(MANIFEST)), \
                    mock.patch.dict(os.environ, {"GH_TOKEN": "fake-gh-token"}):
                self.assertEqual(vp.main(["check", "--plan", str(plan_path), "--result", str(result_path)]), 0)
                written = json.loads(result_path.read_text(encoding="utf-8"))
                self.assertTrue(written["ok"])
                self.assertEqual(self.clone_calls[-1][3], "fake-gh-token")

                self.guard_report = {
                    "ok": False, "violations": ["denied path: .env"],
                    "requires_approval": False, "approval_paths": [], "files": [".env"],
                }
                self.assertEqual(vp.main(["check", "--plan", str(plan_path), "--result", str(result_path)]), 1)
                written = json.loads(result_path.read_text(encoding="utf-8"))
                self.assertFalse(written["ok"])

    # ----------------------------------------------------------------- report
    def test_report_success_pending_external_before_dispatch(self) -> None:
        plan, result = self._full_ok()
        snapshot: list[list[tuple]] = []
        self.verify_api.on_dispatch = lambda: snapshot.append(list(self.api.statuses))

        summary = self._report(plan, result)

        self.assertEqual(summary["harness_status"], "success")
        self.assertEqual(summary["external_status"], "pending")
        self.assertTrue(summary["external_dispatched"])
        self.assertEqual(
            self.api.statuses,
            [
                (HEAD, "harness/verify", "pending", "verify-pr pending", RUN_URL),
                (HEAD, "harness/verify", "success", "guard + verify passed", RUN_URL),
                (HEAD, "external/verify", "pending", "external verify dispatched", RUN_URL),
            ],
        )
        # На момент dispatch pending external уже стоял.
        self.assertEqual(len(snapshot), 1)
        self.assertIn(
            (HEAD, "external/verify", "pending", "external verify dispatched", RUN_URL),
            snapshot[0],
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

    def test_report_guard_fail_posts_failure_not_success(self) -> None:
        self.guard_report = {
            "ok": False, "violations": ["denied path: .env"],
            "requires_approval": False, "approval_paths": [], "files": [".env"],
        }
        plan = self._prepare()
        result = self._check(plan)
        self.assertFalse(result["ok"])

        with self.assertRaisesRegex(HarnessError, "guard/verify did not pass"):
            self._report(plan, result)

        self.assertEqual(
            self._harness_statuses()[-1],
            (HEAD, "harness/verify", "failure", "guard + verify failed", RUN_URL),
        )
        self.assertNotIn("success", [s[2] for s in self._harness_statuses()])
        self.assertEqual([s for s in self.api.statuses if s[1] == "external/verify"], [])
        self.assertEqual(self.verify_api.posts, [])
        self.assertEqual(self.api.merged, [])

    def test_report_head_moved_posts_failure_and_does_not_dispatch(self) -> None:
        plan, result = self._full_ok()
        self.api.pr = make_pr(head_sha=OTHER_SHA)

        with self.assertRaisesRegex(HarnessError, "revalidation failed.*does not match pinned"):
            self._report(plan, result)

        self.assertEqual(self._harness_statuses()[-1][2], "failure")
        self.assertNotIn("success", [s[2] for s in self._harness_statuses()])
        self.assertEqual([s for s in self.api.statuses if s[1] == "external/verify"], [])
        self.assertEqual(self.verify_api.posts, [])

    def test_report_foreign_provenance_creator_blocks_dispatch(self) -> None:
        plan, result = self._full_ok()
        self.api.success_creator = "evil[bot]"

        with self.assertRaisesRegex(HarnessError, "provenance check failed.*not allowlisted"):
            self._report(plan, result)

        # Наш corrective failure — финальное состояние, external не тронут.
        latest = self.api.latest[(HEAD, "harness/verify")]
        self.assertEqual(latest["state"], "failure")
        self.assertEqual(latest["creator"]["login"], BOT)
        self.assertEqual([s for s in self.api.statuses if s[1] == "external/verify"], [])
        self.assertEqual(self.verify_api.posts, [])

    def test_report_missing_or_mismatched_result_posts_failure(self) -> None:
        plan, result = self._full_ok()
        mismatched = copy.deepcopy(result)
        mismatched["head_sha"] = OTHER_SHA
        for candidate in (None, mismatched):
            with self.subTest(candidate="missing" if candidate is None else "mismatch"):
                self.api.statuses.clear()
                with self.assertRaisesRegex(HarnessError, "result invalid"):
                    self._report(plan, candidate)
                self.assertEqual(
                    self._harness_statuses(),
                    [(HEAD, "harness/verify", "failure", "check result invalid", RUN_URL)],
                )
                self.assertEqual(self.verify_api.posts, [])

    def test_report_missing_external_config_raises_after_success_without_dispatch(self) -> None:
        plan, result = self._full_ok()
        with self.assertRaisesRegex(HarnessError, "verify repo"):
            self._report(plan, result, verify_repo="", verify_api=None)
        self.assertEqual(self._harness_statuses()[-1][2], "success")
        self.assertEqual(self.verify_api.posts, [])

    def test_report_dispatch_error_propagates_with_external_pending(self) -> None:
        plan, result = self._full_ok()
        self.verify_api.error = HarnessError("dispatch rejected")
        with self.assertRaisesRegex(HarnessError, "dispatch rejected"):
            self._report(plan, result)
        self.assertEqual(self._harness_statuses()[-1][2], "success")
        self.assertEqual(self.api.latest[(HEAD, "external/verify")]["state"], "pending")
        self.assertEqual(len(self.verify_api.posts), 1)

    def test_end_to_end_phases(self) -> None:
        # PR уехал во время check: prepare pending стоит, report честно
        # постит failure на pin и ничего не диспатчит.
        def move_pr() -> None:
            self.api.pr = make_pr(head_sha=OTHER_SHA)

        self.on_verify = move_pr
        plan = self._prepare()
        result = self._check(plan)
        self.assertTrue(result["ok"])
        with self.assertRaisesRegex(HarnessError, "revalidation failed"):
            self._report(plan, result)
        self.assertEqual([s[2] for s in self._harness_statuses()], ["pending", "failure"])
        self.assertEqual(self.verify_api.posts, [])

    def test_producer_source_has_no_merge_push_labels_comments_or_force(self) -> None:
        source = (ROOT / "scripts" / "verify_pr.py").read_text(encoding="utf-8")
        for banned in ("merge_pull", "push_branch", "--force", "download-artifact",
                       "upload-artifact", ".add_labels(", ".comment("):
            self.assertNotIn(banned, source)
        self.assertFalse((ROOT / "publish" / "verify_pr.py").exists())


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

        vp._restore_head(self.repo, self.head)
        self.assertEqual(self._git("rev-parse", "HEAD").stdout.strip(), self.head)
        self.assertEqual(self._git("status", "--porcelain").stdout.strip(), "")


class VerifyPrWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = (ROOT / ".github" / "workflows" / "verify-pr.yml").read_text(
            encoding="utf-8"
        )
        self.publish_text = (ROOT / ".github" / "workflows" / "publish.yml").read_text(
            encoding="utf-8"
        )
        self.data = yaml.safe_load(self.text)
        self.job = self.data["jobs"]["verify-pr"]
        self.steps = self.job["steps"]
        self.by_id = {s.get("id"): s for s in self.steps if s.get("id")}
        self.names = [step.get("name") for step in self.steps]

    def _token_permissions(self, step_id: str) -> dict[str, str]:
        step_with = self.by_id[step_id]["with"]
        return {
            key.removeprefix("permission-"): value
            for key, value in step_with.items()
            if key.startswith("permission-")
        }

    def test_only_workflow_dispatch_trigger_and_exact_inputs(self) -> None:
        triggers = self.data.get("on", self.data.get(True))
        self.assertEqual(list(triggers), ["workflow_dispatch"])
        inputs = triggers["workflow_dispatch"]["inputs"]
        self.assertEqual(set(inputs), {"pr", "head_sha"})
        self.assertTrue(inputs["pr"]["required"])
        self.assertTrue(inputs["head_sha"]["required"])

    def test_job_gate_permissions_checkout_and_concurrency(self) -> None:
        self.assertEqual(self.job["if"], "${{ github.ref == 'refs/heads/main' }}")
        self.assertEqual(self.job["timeout-minutes"], 60)
        self.assertEqual(
            self.data["permissions"],
            {"contents": "read", "pull-requests": "read"},
        )
        self.assertEqual(
            self.data["concurrency"],
            {"group": "core-verify-pr-${{ inputs.pr }}", "cancel-in-progress": False},
        )
        checkout = self.steps[0]
        self.assertEqual(checkout["uses"], "actions/checkout@v4")
        self.assertEqual(checkout["with"]["ref"], "main")
        self.assertEqual(checkout["with"]["persist-credentials"], False)

    def test_token_permissions_and_repo_scopes_are_minimal(self) -> None:
        status = self.by_id["status-token"]
        self.assertEqual(status["uses"], "actions/create-github-app-token@v2")
        self.assertEqual(status["with"]["repositories"], "${{ steps.target.outputs.name }}")
        self.assertEqual(
            self._token_permissions("status-token"),
            {"contents": "read", "pull-requests": "read", "statuses": "write"},
        )
        verify = self.by_id["verify-token"]
        self.assertEqual(verify["uses"], "actions/create-github-app-token@v2")
        self.assertEqual(verify["with"]["repositories"], "${{ steps.verify.outputs.name }}")
        self.assertEqual(self._token_permissions("verify-token"), {"contents": "write"})

    def test_check_step_has_no_app_tokens_and_is_continue_on_error(self) -> None:
        check = self.by_id["check"]
        self.assertTrue(check["continue-on-error"])
        self.assertEqual(check["timeout-minutes"], 45)
        env = check["env"]
        self.assertEqual(set(env), {"GH_TOKEN", "PLAN_PATH", "RESULT_PATH"})
        self.assertEqual(env["GH_TOKEN"], "${{ github.token }}")
        env_text = json.dumps(env)
        self.assertNotIn("status-token", env_text)
        self.assertNotIn("verify-token", env_text)
        self.assertNotIn("TARGET_TOKEN", env_text)
        self.assertNotIn("VERIFY_TOKEN", env_text)
        self.assertIn("python scripts/verify_pr.py check", check["run"])
        self.assertIn('--plan "$PLAN_PATH"', check["run"])
        self.assertIn('--result "$RESULT_PATH"', check["run"])

        # Gitleaks установлен до check и без токенов в env.
        gitleaks_step = next(s for s in self.steps if s.get("name") == "Install gitleaks")
        self.assertLess(self.steps.index(gitleaks_step), self.steps.index(check))
        self.assertNotIn("env", gitleaks_step)

    def test_prepare_and_report_token_wiring_and_order(self) -> None:
        names = self.names
        prepare = self.by_id["prepare"]
        report = self.by_id["report"]
        check = self.by_id["check"]

        self.assertEqual(prepare["env"]["TARGET_TOKEN"], "${{ steps.status-token.outputs.token }}")
        self.assertNotIn("VERIFY_TOKEN", prepare["env"])
        self.assertEqual(prepare["env"]["PR_NUMBER"], "${{ inputs.pr }}")
        self.assertEqual(prepare["env"]["HEAD_SHA_PIN"], "${{ inputs.head_sha }}")
        self.assertIn("python scripts/verify_pr.py prepare", prepare["run"])

        self.assertEqual(report["env"]["TARGET_TOKEN"], "${{ steps.status-token.outputs.token }}")
        self.assertEqual(report["env"]["VERIFY_TOKEN"], "${{ steps.verify-token.outputs.token }}")
        self.assertIn("always()", report["if"])
        self.assertIn("steps.prepare.outcome == 'success'", report["if"])
        self.assertNotIn("continue-on-error", report)
        self.assertIn("python scripts/verify_pr.py report", report["run"])

        # Порядок: status-token -> prepare -> check -> verify-token -> report.
        order = [self.steps.index(self.by_id[s]) for s in ("status-token", "prepare", "check", "verify-token", "report")]
        self.assertEqual(order, sorted(order))
        self.assertLess(names.index("Prepare (validate PR, pending harness/verify)"), names.index("Check PR (guard + verify, no write tokens)"))
        self.assertLess(names.index("Check PR (guard + verify, no write tokens)"), names.index("Report (final harness/verify status, external dispatch)"))

    def test_gitleaks_pinned_same_version_as_publish(self) -> None:
        pattern = re.compile(r"gitleaks/releases/download/(v[\d.]+)/gitleaks_([\d.]+)_linux_x64\.tar\.gz")
        mine = pattern.search(self.text)
        published = pattern.search(self.publish_text)
        self.assertIsNotNone(mine)
        self.assertIsNotNone(published)
        self.assertEqual(mine.groups(), published.groups())

    def test_inputs_only_through_env(self) -> None:
        bad = re.compile(r"\$\{\{\s*(inputs\.|github\.event\.inputs\.)")
        for step in self.steps:
            run = step.get("run")
            if isinstance(run, str):
                self.assertIsNone(bad.search(run), step.get("name"))

    def test_workflow_has_no_merge_labels_comments_force_or_artifacts(self) -> None:
        for banned in ("merge_pull", "force_merge", "--force", "download-artifact",
                       "upload-artifact", "add_labels", "issues/", "remove_label"):
            self.assertNotIn(banned, self.text)


if __name__ == "__main__":
    unittest.main()
