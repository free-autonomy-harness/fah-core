"""Трёхjob-ный producer harness/verify v3 (scripts/verify_pr).

prepare (trusted, код PR не исполняется): валидация + guard по staged
diff + external pending ДО dispatch; outputs guard_pass/pending id.
check (без write-токенов): только advisory verify_in_copy, строгий
result JSON в artifact — не основание для success сам по себе.
report (отдельный job): строгая схема artifact, base recheck,
guard_pass И advisory И свежий external=success от бота — только
тогда harness/verify=success; любая ошибка — сначала failure.

Attack-тесты: подделка artifact лишними полями, check pass без
external, guard fail, stale external, сдвинувшийся base.
"""
from __future__ import annotations

import contextlib
import copy
import io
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
from scripts.common import GitHubError, HarnessError

ROOT = Path(__file__).resolve().parents[1]
REPO = "o/harness-core"
HEAD = "a" * 40
OTHER_SHA = "c" * 40
BASE_SHA = "b" * 40
OTHER_BASE_SHA = "d" * 40
BOT = "free-autonomy-harness-bot[bot]"
RUN_URL = "https://example/run/1"
STARTED_AT = "2026-01-01T00:00:00+00:00"
VERIFY_REPO = "o/fah-verify"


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


def parse_github_outputs(text: str) -> dict[str, str]:
    """Разобрать GITHUB_OUTPUT как GitHub Actions, включая heredoc-значения."""
    outputs: dict[str, str] = {}
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if "<<" in line:
            key, delimiter = line.split("<<", 1)
            body: list[str] = []
            while index < len(lines) and lines[index] != delimiter:
                body.append(lines[index])
                index += 1
            if index >= len(lines):
                raise ValueError(f"unterminated heredoc for {key!r}")
            index += 1  # closing delimiter
            outputs[key] = "\n".join(body)
            continue
        if "=" not in line:
            raise ValueError(f"malformed GITHUB_OUTPUT line: {line!r}")
        key, value = line.split("=", 1)
        outputs[key] = value
    return outputs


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
    """GitHub API target-репо: PR, repo meta, статусы с id/creator."""

    def __init__(self) -> None:
        self.token = "fake-target-token"
        self.pr = make_pr()
        self.get_pull_error: Exception | None = None
        self.default_branch_value = "main"
        self.statuses: list[tuple] = []  # (sha, context, state, description, target_url)
        self.latest: dict[tuple[str, str], dict] = {}
        self.merged: list[tuple] = []
        # combined_error влияет ТОЛЬКО на fake combined_status: гейт
        # producer'а combined не использует, поэтому его взрыв не должен
        # ломать report. statuses_error — зеркально для /statuses.
        self.combined_error: Exception | None = None
        self.statuses_error: Exception | None = None
        self.list_statuses_result: list | None = None  # override /statuses
        self.combined_calls = 0
        self.list_statuses_calls = 0
        self._next_status_id = 100
        self._clock = datetime(2026, 1, 1, 0, 0, 10, tzinfo=timezone.utc)

    def _tick(self) -> str:
        stamp = self._clock.strftime("%Y-%m-%dT%H:%M:%SZ")
        self._clock += timedelta(seconds=1)
        return stamp

    # ------------------------------------------------------------------ reads
    def get_pull(self, repo: str, number: int) -> dict:
        assert "/" in repo and number == 123
        if self.get_pull_error is not None:
            raise self.get_pull_error
        return copy.deepcopy(self.pr)

    def get_repo(self, repo: str) -> dict:
        assert "/" in repo
        return {"default_branch": self.default_branch_value}

    def combined_status(self, repo: str, ref: str) -> dict:
        # Реальная combined-форма GET /commits/{ref}/status: statuses[]
        # БЕЗ creator (и без per-status sha) — drycheck #233. Именно
        # поэтому creator-гейт по ней работать не может.
        assert "/" in repo
        self.combined_calls += 1
        if self.combined_error is not None:
            raise self.combined_error
        return {
            "sha": ref,
            "statuses": [
                {k: v for k, v in entry.items() if k != "creator"}
                for (sha, _ctx), entry in self.latest.items()
                if sha == ref
            ],
        }

    def list_statuses(self, repo: str, ref: str) -> list:
        # Реальная форма GET /commits/{ref}/statuses: массив статусов
        # ТОЛЬКО этого ref (привязка к SHA — endpoint'ом), каждый с creator.
        assert "/" in repo
        self.list_statuses_calls += 1
        if self.statuses_error is not None:
            raise self.statuses_error
        if self.list_statuses_result is not None:
            return copy.deepcopy(self.list_statuses_result)
        return [
            dict(entry) for (sha, _ctx), entry in self.latest.items() if sha == ref
        ]

    # ----------------------------------------------------------------- writes
    def create_status(self, repo, sha, context, state, description="", target_url=None):
        self.statuses.append((sha, context, state, description, target_url))
        stamp = self._tick()
        self._next_status_id += 1
        entry = {
            "id": self._next_status_id,
            "context": context,
            "state": state,
            "description": description,
            "created_at": stamp,
            "updated_at": stamp,
            "creator": {"login": BOT},
        }
        self.latest[(sha, context)] = entry
        return dict(entry)

    def seed_external(
        self,
        *,
        state: str = "success",
        creator: str | None = BOT,
        status_id: int = 9999,
        created_at: str = "2026-01-01T00:05:00Z",
    ) -> dict:
        """External-статус как будто от внешнего verify (не наш POST).

        creator=None — статуса БЕЗ ключа creator (real-shape провал гейта).
        """
        entry = {
            "id": status_id,
            "context": "external/verify",
            "state": state,
            "description": "external",
            "created_at": created_at,
            "updated_at": created_at,
        }
        if creator is not None:
            entry["creator"] = {"login": creator}
        self.latest[(HEAD, "external/verify")] = entry
        return entry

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


class VerifyPrV3Test(unittest.TestCase):
    def setUp(self) -> None:
        self.api = FakeTargetAPI()
        self.verify_api = FakeVerifyAPI()
        self.clone_calls: list[tuple] = []
        self.stage_calls: list[tuple] = []
        self.guard_calls: list[tuple] = []
        self.verify_calls: list[tuple] = []
        self.guard_env: dict[str, bool] = {}
        self.verify_env: dict[str, bool] = {}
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
        self.on_guard = None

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
            self.guard_env = {
                name: name in os.environ
                for name in ("TARGET_TOKEN", "VERIFY_TOKEN", "GH_TOKEN")
            }
            if self.on_guard is not None:
                self.on_guard()
            return dict(self.guard_report)

        def fake_verify(repo_dir, manifest):
            self.verify_calls.append((Path(repo_dir), manifest))
            self.verify_env = {
                name: name in os.environ
                for name in (
                    "GH_TOKEN", "GITHUB_TOKEN", "TARGET_TOKEN", "VERIFY_TOKEN",
                    "PLAN_PATH", "RESULT_PATH",
                )
            }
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
    def _prepare_record(self, **overrides):
        kwargs = {
            "pr_number": 123,
            "head_sha": HEAD,
            "target": "core",
            "manifest": dict(MANIFEST),
            "run_url": RUN_URL,
            "verify_repo": VERIFY_REPO,
            "clone_token": "fake-gh-token",
            "rules": {},
            "started_at": STARTED_AT,
        }
        kwargs.update(overrides)
        verify_api = kwargs.pop("verify_api", self.verify_api)
        return vp.prepare_phase(self.api, verify_api, **kwargs)

    def _prepare(self, **overrides):
        return self._prepare_record(**overrides)["plan"]

    def _check(self, plan=None, **overrides):
        if plan is None:
            plan = self._prepare()
        # Изолируем вызовы именно check-фазы (prepare уже звал guard/clone).
        self.clone_calls.clear()
        self.stage_calls.clear()
        self.guard_calls.clear()
        self.verify_calls.clear()
        kwargs = {
            "token": "fake-gh-token",
            "manifest": dict(MANIFEST),
        }
        kwargs.update(overrides)
        return vp.check_phase(plan, **kwargs)

    def _report(self, plan, result, record=None, **overrides):
        kwargs = {
            "plan": plan,
            "result": result,
            "guard_pass": True,
            "pending_status_id": 101,
            "prepare_started_at": STARTED_AT,
            "verify_repo": VERIFY_REPO,
            "run_url": RUN_URL,
        }
        if record is not None:
            kwargs["guard_pass"] = record["guard_pass"]
            kwargs["pending_status_id"] = record["pending_status_id"]
            kwargs["prepare_started_at"] = record["prepare_started_at"]
        kwargs.update(overrides)
        return vp.report_phase(self.api, **kwargs)

    def _harness_statuses(self) -> list[tuple]:
        return [s for s in self.api.statuses if s[1] == "harness/verify"]

    def _seed_fresh_external(self, record) -> None:
        pending_id = record["pending_status_id"] or 0
        self.api.seed_external(status_id=pending_id + 100)

    def _full_ok(self):
        record = self._prepare_record()
        plan = record["plan"]
        result = self._check(plan)
        self.assertTrue(result["ok"], result)
        self._seed_fresh_external(record)
        # Dispatch делал prepare; report диспатчить не должен.
        self.verify_api.posts.clear()
        return plan, result, record

    # ---------------------------------------------------------------- prepare
    def test_prepare_validates_guard_pending_before_dispatch_and_outputs(self) -> None:
        snapshot: list[list[tuple]] = []
        self.verify_api.on_dispatch = lambda: snapshot.append(list(self.api.statuses))

        record = self._prepare_record()
        plan = record["plan"]

        self.assertEqual(set(plan), vp.PLAN_FIELDS)
        self.assertEqual(plan["schema"], vp.PLAN_SCHEMA)
        self.assertEqual(plan["repo"], REPO)
        self.assertEqual(plan["pr"], 123)
        self.assertEqual(plan["head_sha"], HEAD)
        self.assertEqual(plan["base_sha"], BASE_SHA)
        self.assertEqual(plan["base_ref"], "main")
        self.assertEqual(plan["labels"], ["allow-deps", "target:core"])
        self.assertTrue(record["guard_pass"])
        self.assertTrue(record["external_dispatched"])
        self.assertEqual(record["prepare_started_at"], STARTED_AT)
        external_entry = self.api.latest[(HEAD, "external/verify")]
        self.assertEqual(record["pending_status_id"], external_entry["id"])
        self.assertEqual(
            self.api.statuses,
            [
                (HEAD, "harness/verify", "pending", "verify-pr pending", RUN_URL),
                (HEAD, "external/verify", "pending", "external verify dispatched", RUN_URL),
            ],
        )
        # Pending external стоял ДО dispatch verify-ref.
        self.assertEqual(len(snapshot), 1)
        self.assertIn(
            (HEAD, "external/verify", "pending", "external verify dispatched", RUN_URL),
            snapshot[0],
        )
        self.assertEqual(len(self.verify_api.posts), 1)
        path, payload = self.verify_api.posts[0]
        self.assertEqual(path, f"/repos/{VERIFY_REPO}/dispatches")
        self.assertEqual(payload["event_type"], "verify-ref")
        self.assertEqual(
            payload["client_payload"],
            {"mode": "ref", "target": "core", "target_repo": REPO, "head_sha": HEAD},
        )
        # Prepare исполняет только trusted guard, но не verify PR-кода.
        self.assertEqual(self.verify_calls, [])
        self.assertEqual(len(self.guard_calls), 1)
        _repo_dir, gkw = self.guard_calls[0]
        self.assertEqual(gkw["target"], "core")
        self.assertEqual(gkw["labels"], {"allow-deps", "target:core"})
        self.assertEqual(gkw["kernel_paths"], ["publish/", ".github/"])
        self.assertEqual(gkw["patch_path"].name, "pr-diff.patch")
        repo_arg, sha_arg, _dest, token_arg, depth_arg = self.clone_calls[0]
        self.assertEqual((repo_arg, sha_arg, token_arg, depth_arg), (REPO, HEAD, "fake-gh-token", 0))
        self.assertNotIn("fake-gh-token", json.dumps(plan))
        self.assertNotIn("fake-target-token", json.dumps(record))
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
            "author_association absent fail-closed": (
                make_pr(association=None), "author_association is missing",
            ),
            "author_association empty fail-closed": (
                make_pr(association=""), "author_association is missing",
            ),
        }
        for name, (pr, message) in cases.items():
            with self.subTest(case=name):
                self.api.pr = pr
                self.api.statuses.clear()
                self.api.latest.clear()
                self.clone_calls.clear()
                self.guard_calls.clear()
                with self.assertRaisesRegex(HarnessError, message):
                    self._prepare_record()
                self.assertEqual(self.clone_calls, [])
                self.assertEqual(self.guard_calls, [])
                self.assertEqual(self.api.statuses, [])
                self.assertEqual([s for s in self.api.statuses if s[1] == "external/verify"], [])
                self.assertEqual(self.verify_api.posts, [])

    def test_prepare_foreign_pr_number_is_clear_error_and_posts_nothing(self) -> None:
        # Живой инцидент: dispatch verify-pr с номером PR ДРУГОГО репо.
        # Голый 404-стек не должен утекать; сообщение называет репо и номер.
        self.api.get_pull_error = GitHubError(
            404, '{"message":"Not Found"}', "https://api.github.com/repos/x/pulls/12"
        )
        with self.assertRaisesRegex(
            HarnessError, r"PR #123 does not exist in o/harness-core \(GitHub API 404\)"
        ) as ctx:
            self._prepare_record()
        self.assertIn("per-repository", str(ctx.exception))
        self.assertEqual(self.api.statuses, [])
        self.assertEqual(self.clone_calls, [])
        self.assertEqual(self.guard_calls, [])
        self.assertEqual(self.verify_api.posts, [])

    def test_prepare_other_pull_api_error_is_wrapped(self) -> None:
        self.api.get_pull_error = GitHubError(500, "boom", "https://api.github.com/repos/x/pulls/123")
        with self.assertRaisesRegex(
            HarnessError, r"cannot read PR #123 from o/harness-core: GitHub API 500"
        ):
            self._prepare_record()
        self.assertEqual(self.api.statuses, [])
        self.assertEqual(self.clone_calls, [])

    def test_prepare_trusted_bot_author_with_none_association_passes(self) -> None:
        self.api.pr = make_pr(association="NONE", user_login=BOT)
        record = self._prepare_record()
        self.assertEqual(record["plan"]["head_sha"], HEAD)
        self.assertTrue(record["guard_pass"])

    def test_prepare_allows_repo_default_branch_as_base(self) -> None:
        self.api.default_branch_value = "develop"
        self.api.pr = make_pr(base_ref="develop")
        self.assertEqual(self._prepare()["base_ref"], "develop")
        self.api.pr = make_pr(base_ref="main")
        self.assertEqual(self._prepare()["base_ref"], "main")

    def test_prepare_bad_pins_are_refused(self) -> None:
        for bad in ("A" * 40, "a" * 39, "a" * 41, "not-a-sha", ""):
            with self.subTest(pin=bad):
                with self.assertRaisesRegex(HarnessError, "lowercase hex"):
                    self._prepare_record(head_sha=bad)
        self.assertEqual(self.api.statuses, [])
        self.assertEqual(self.clone_calls, [])

    def test_prepare_non_core_target_is_refused(self) -> None:
        with self.assertRaisesRegex(HarnessError, "only target 'core'"):
            self._prepare_record(target="sandbox")
        self.assertEqual(self.api.statuses, [])

    def test_prepare_missing_external_config_fails_before_anything(self) -> None:
        with self.assertRaisesRegex(HarnessError, "verify repo"):
            self._prepare_record(verify_repo="")
        with self.assertRaisesRegex(HarnessError, "VERIFY_TOKEN"):
            self._prepare_record(verify_api=None)
        self.assertEqual(self.api.statuses, [])
        self.assertEqual(self.clone_calls, [])
        self.assertEqual(self.guard_calls, [])
        self.assertEqual(self.verify_api.posts, [])

    def test_prepare_guard_fail_outputs_false_without_external_dispatch(self) -> None:
        self.guard_report = {
            "ok": False,
            "violations": ["denied path: .env SECRETLOGTOKEN"],
            "requires_approval": False,
            "approval_paths": [],
            "files": [".env"],
        }
        record = self._prepare_record()

        self.assertFalse(record["guard_pass"])
        self.assertIsNone(record["pending_status_id"])
        self.assertFalse(record["external_dispatched"])
        self.assertEqual(
            self.api.statuses,
            [(HEAD, "harness/verify", "pending", "verify-pr pending", RUN_URL)],
        )
        self.assertEqual(self.verify_api.posts, [])
        self.assertEqual(self.verify_calls, [])
        self.assertNotIn("SECRETLOGTOKEN", json.dumps(record))

    def test_prepare_guard_fail_prints_violations_to_stderr(self) -> None:
        # Причина guard_pass=false обязана быть видна в CI-логе prepare:
        # _run_guard печатает violations в stderr, но не в record/outputs.
        self.guard_report = {
            "ok": False,
            "violations": [
                "denied path: .env",
                "gitleaks: leaks found: 1 REDACTED",
            ],
            "requires_approval": False,
            "approval_paths": [],
            "files": [".env"],
        }
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            record = self._prepare_record()
        self.assertFalse(record["guard_pass"])
        output = stderr.getvalue()
        self.assertIn("guard violation: denied path: .env", output)
        self.assertIn("gitleaks:", output)
        self.assertNotIn("gitleaks:", json.dumps(record))

    def test_prepare_dispatch_error_after_external_pending_raises(self) -> None:
        self.verify_api.error = HarnessError("dispatch rejected")
        with self.assertRaisesRegex(HarnessError, "dispatch rejected"):
            self._prepare_record()
        self.assertEqual(self.api.latest[(HEAD, "external/verify")]["state"], "pending")
        self.assertEqual(len(self.verify_api.posts), 1)

    def test_prepare_guard_runs_without_write_tokens_in_env(self) -> None:
        env = {
            "TARGET_TOKEN": "write-target",
            "VERIFY_TOKEN": "write-verify",
            "GH_TOKEN": "read-gh",
        }
        with mock.patch.dict(os.environ, env):
            self._prepare_record()
        self.assertEqual(
            self.guard_env,
            {"TARGET_TOKEN": False, "VERIFY_TOKEN": False, "GH_TOKEN": False},
        )
        # Clone-токен передаётся параметром, а не через env дочерним git-процессам.
        self.assertEqual(self.clone_calls[0][3], "fake-gh-token")

    # ------------------------------------------- prepare: идемпотентность и кап
    def _seed_status(
        self, state: str, description: str = "", context: str = "harness/verify"
    ) -> dict:
        return self.api.create_status(REPO, HEAD, context, state, description, None)

    def _seed_history(self, *entries: tuple[str, str]) -> None:
        """Полная история harness/verify на HEAD, старые первыми.

        FakeTargetAPI.latest хранит один статус на context, поэтому история
        задаётся через /statuses override (как в других тестах).
        """
        items = []
        for index, (state, description) in enumerate(entries):
            stamp = f"2026-01-01T00:00:{index:02d}Z"
            items.append({
                "id": 50 + index,
                "context": "harness/verify",
                "state": state,
                "description": description,
                "created_at": stamp,
                "updated_at": stamp,
                "creator": {"login": BOT},
            })
        self.api.list_statuses_result = items

    def _seed_timed_history(
        self,
        entries: list[tuple[str, str, float]],
        *,
        now: float,
        with_timestamps: bool = True,
    ) -> None:
        """История harness/verify с явным возрастом попыток (минуты от now).

        now передаётся в prepare_phase(now=...) -- окно cooldown'а
        проверяется детерминированно, без зависимости от wall clock.
        """
        items = []
        for index, (state, description, age_minutes) in enumerate(entries):
            item = {
                "id": 50 + index,
                "context": "harness/verify",
                "state": state,
                "description": description,
                "creator": {"login": BOT},
            }
            if with_timestamps:
                stamp = datetime.fromtimestamp(
                    now - age_minutes * 60.0, tz=timezone.utc
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
                item["created_at"] = stamp
                item["updated_at"] = stamp
            items.append(item)
        self.api.list_statuses_result = items

    # Фиксированное «сейчас» для cap-тестов: seeded _seed_history статусы
    # идут с 2026-01-01T00:00:00Z.. и попадают в 60-минутное окно.
    CAP_NOW = datetime(2026, 1, 1, 0, 10, 0, tzinfo=timezone.utc).timestamp()
    # Целая секунда epoch для детерминированных окно-тестов (strftime не
    # теряет доли секунды на границе окна).
    FIXED_NOW = 1_800_000_000.0

    def test_prepare_noop_when_success_already_on_exact_sha(self) -> None:
        # Идемпотентность: success на exact SHA не перезаписывается pending'ом
        # и не диспатчит external заново.
        self._seed_status("success", "guard + verify passed")
        before = list(self.api.statuses)
        record = self._prepare_record()

        self.assertTrue(record["already_verified"])
        self.assertFalse(record["external_dispatched"])
        self.assertIsNone(record["pending_status_id"])
        self.assertEqual(self.api.statuses, before)
        self.assertEqual(self.verify_api.posts, [])
        self.assertEqual(self.clone_calls, [])
        self.assertEqual(self.guard_calls, [])

        # Outputs workflow'а: no-op виден downstream-гейтам как already_verified.
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "github_output.txt"
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(out_path)}):
                vp._write_step_outputs(record)
            outputs = parse_github_outputs(out_path.read_text(encoding="utf-8"))
        self.assertEqual(outputs["already_verified"], "true")

    def test_prepare_retries_when_latest_status_is_failure(self) -> None:
        # success в истории, но последний статус failure: retry легитимен,
        # иначе SHA навсегда застрял бы в failure.
        self._seed_history(
            ("success", "guard + verify passed"),
            ("failure", "verify-pr failed [infra]"),
        )
        record = self._prepare_record()
        self.assertFalse(record["already_verified"])
        self.assertTrue(record["external_dispatched"])

    def test_prepare_attempt_cap_exceeded_defers_without_content_failure(self) -> None:
        # Кап исчерпан в окне cooldown'а: non-terminal deferred skip -- НЕ
        # постим [content] failure (это хоронит задачу в manage), статусов
        # нет вообще, pending/dispatch/guard не запускаются, но ошибка есть
        # (CLI -> exit 1, job падает видимо).
        self._seed_history(
            *([("pending", "verify-pr pending"), ("failure", "verify-pr failed [infra]")] * 3)
        )
        with self.assertRaises(vp._ProducerDeferred) as caught:
            self._prepare_record(max_attempts=3, now=self.CAP_NOW)

        message = str(caught.exception)
        self.assertIsInstance(caught.exception, HarnessError)
        self.assertRegex(message, r"attempt cap reached")
        self.assertIn("3 attempts", message)
        self.assertIn("HARNESS_MAX_PRODUCER_ATTEMPTS=3", message)
        self.assertIn("60 min cooldown", message)
        self.assertIn("deferred (non-terminal)", message)
        self.assertNotIn("[content]", message)
        self.assertNotIn("[infra]", message)
        self.assertEqual(self.api.statuses, [])
        self.assertEqual(self._harness_statuses(), [])
        self.assertEqual(self.verify_api.posts, [])
        self.assertEqual(self.clone_calls, [])
        self.assertEqual(self.guard_calls, [])

    def test_prepare_attempt_cap_same_head_inside_window_still_capped(self) -> None:
        # Анти-loop: свежие попытки на том же head внутри окна cooldown'а
        # по-прежнему блокируют повтор (deferred, без нового статуса).
        now = self.FIXED_NOW
        self._seed_timed_history(
            [
                ("pending", "verify-pr pending", 20.0),
                ("failure", "verify-pr failed [infra]", 15.0),
                ("pending", "verify-pr pending", 10.0),
                ("failure", "verify-pr failed [infra]", 5.0),
                ("failure", "verify-pr failed [infra]", 1.0),
            ],
            now=now,
        )
        with self.assertRaisesRegex(
            vp._ProducerDeferred,
            r"3 attempts >= HARNESS_MAX_PRODUCER_ATTEMPTS=2 within 60 min cooldown",
        ):
            self._prepare_record(max_attempts=2, now=now)
        self.assertEqual(self.api.statuses, [])
        self.assertEqual(self.verify_api.posts, [])

    def test_prepare_attempt_cap_after_window_proceeds(self) -> None:
        # Попытки старше окна cooldown'а не считаются: тот же head после
        # cooldown'а снова проходит prepare (pending + external dispatch).
        now = self.FIXED_NOW
        self._seed_timed_history(
            [
                ("pending", "verify-pr pending", 180.0),
                ("failure", "verify-pr failed [infra]", 180.0),
                ("pending", "verify-pr pending", 120.0),
                ("failure", "verify-pr failed [infra]", 120.0),
            ],
            now=now,
        )
        record = self._prepare_record(max_attempts=2, now=now)
        self.assertFalse(record["already_verified"])
        self.assertTrue(record["external_dispatched"])
        self.assertEqual(
            self.api.statuses[0],
            (HEAD, "harness/verify", "pending", "verify-pr pending", RUN_URL),
        )
        self.assertEqual(len(self.verify_api.posts), 1)

    def test_prepare_attempt_window_boundary_is_exclusive(self) -> None:
        # Ровно на границе окна (age == window) попытка уже не считается;
        # чуть моложе -- считается (age < window), симметрично manage.
        now = self.FIXED_NOW
        # Одна попытка ровно на границе 60 мин + одна свежая 59 мин: в окне
        # только одна -> 1 < 2 -> proceeds.
        self._seed_timed_history(
            [
                ("failure", "verify-pr failed [infra]", 60.0),
                ("failure", "verify-pr failed [infra]", 59.0),
            ],
            now=now,
        )
        record = self._prepare_record(max_attempts=2, now=now)
        self.assertTrue(record["external_dispatched"])

        # Две попытки строго моложе границы (59 мин) -> в окне уже две ->
        # cap исчерпан -> deferred.
        self.api.statuses.clear()
        self.verify_api.posts.clear()
        self._seed_timed_history(
            [
                ("failure", "verify-pr failed [infra]", 60.0),
                ("failure", "verify-pr failed [infra]", 59.0),
                ("failure", "verify-pr failed [infra]", 59.0),
            ],
            now=now,
        )
        with self.assertRaises(vp._ProducerDeferred):
            self._prepare_record(max_attempts=2, now=now)
        self.assertEqual(self.api.statuses, [])

    def test_prepare_attempt_cap_window_env_defaults_and_clamp(self) -> None:
        # HARNESS_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES: мусор/пусто/0/
        # отрицательное/NaN/inf/ниже минимума -> default 60; валидное
        # значение используется; минимум 1.0.
        for raw in ("", "garbage", "0", "-5", "nan", "NaN", "inf", "-inf", "0.5", "0.999", None):
            with self.subTest(raw=raw):
                self.assertEqual(
                    vp._parse_producer_cooldown_minutes(raw),
                    vp.DEFAULT_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES,
                )
        self.assertEqual(vp.DEFAULT_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES, 60.0)
        self.assertEqual(vp._parse_producer_cooldown_minutes("1"), 1.0)
        self.assertEqual(vp._parse_producer_cooldown_minutes("45"), 45.0)
        self.assertEqual(vp._parse_producer_cooldown_minutes(" 15.5 "), 15.5)

    def test_prepare_attempt_window_uses_cooldown_env(self) -> None:
        # Окно из env: 5 минут. Две попытки 10-минутной давности вне окна ->
        # proceeds; тот же вход с мусорным env (default 60) -> deferred.
        now = self.FIXED_NOW
        entries = [
            ("pending", "verify-pr pending", 12.0),
            ("failure", "verify-pr failed [infra]", 10.0),
            ("pending", "verify-pr pending", 12.0),
            ("failure", "verify-pr failed [infra]", 10.0),
        ]
        with mock.patch.dict(
            os.environ, {vp.PRODUCER_ATTEMPTS_COOLDOWN_ENV: "5"}
        ):
            self._seed_timed_history(entries, now=now)
            record = self._prepare_record(max_attempts=2, now=now)
        self.assertTrue(record["external_dispatched"])
        self.assertEqual(len(self.verify_api.posts), 1)

        self.api.statuses.clear()
        self.verify_api.posts.clear()
        with mock.patch.dict(
            os.environ, {vp.PRODUCER_ATTEMPTS_COOLDOWN_ENV: "garbage"}
        ):
            self._seed_timed_history(entries, now=now)
            with self.assertRaises(vp._ProducerDeferred):
                self._prepare_record(max_attempts=2, now=now)
        self.assertEqual(self.api.statuses, [])

    def test_prepare_attempt_timestampless_statuses_count_conservatively(self) -> None:
        # Без timestamp попытка консервативно считается в окне (не открывает
        # tight-loop); битый timestamp -- тоже.
        now = self.FIXED_NOW
        self._seed_timed_history(
            [
                ("failure", "verify-pr failed [infra]", 0.0),
                ("failure", "verify-pr failed [infra]", 0.0),
            ],
            now=now,
            with_timestamps=False,
        )
        with self.assertRaises(vp._ProducerDeferred):
            self._prepare_record(max_attempts=2, now=now)
        self.assertEqual(self.api.statuses, [])

        for item in self.api.list_statuses_result:
            item["created_at"] = "not-a-date"
            item["updated_at"] = ""
        with self.assertRaises(vp._ProducerDeferred):
            self._prepare_record(max_attempts=2, now=now)
        self.assertEqual(self.api.statuses, [])

    def test_prepare_attempt_cap_new_head_sha_gets_fresh_budget(self) -> None:
        # Бюджет -- per exact head SHA: исчерпанный на старом head кап не
        # блокирует новый head (история запрашивается по pin).
        self._seed_history(
            *([("pending", "verify-pr pending"), ("failure", "verify-pr failed [infra]")] * 3)
        )
        with self.assertRaises(vp._ProducerDeferred):
            self._prepare_record(max_attempts=2, now=self.CAP_NOW)

        # Новый head SHA: история HEAD не должна переноситься на него.
        self.api.list_statuses_result = None
        self.api.pr = make_pr(head_sha=OTHER_SHA)
        self.cloned_head = OTHER_SHA
        record = self._prepare_record(
            head_sha=OTHER_SHA, max_attempts=2, now=self.CAP_NOW
        )
        self.assertFalse(record["already_verified"])
        self.assertTrue(record["external_dispatched"])
        self.assertEqual(record["plan"]["head_sha"], OTHER_SHA)
        self.assertEqual(
            self.api.statuses[0],
            (OTHER_SHA, "harness/verify", "pending", "verify-pr pending", RUN_URL),
        )
        self.assertEqual(len(self.verify_api.posts), 1)

    def test_prepare_attempt_below_cap_proceeds(self) -> None:
        # Ниже капа в окне: попытка считается (1 < 3), поведение прежнее --
        # pending, guard, external pending, dispatch.
        now = self.FIXED_NOW
        self._seed_timed_history(
            [
                ("pending", "verify-pr pending", 10.0),
                ("failure", "verify-pr failed [infra]", 10.0),
            ],
            now=now,
        )
        record = self._prepare_record(max_attempts=3, now=now)
        self.assertFalse(record["already_verified"])
        self.assertTrue(record["external_dispatched"])
        self.assertEqual(
            self.api.statuses,
            [
                (HEAD, "harness/verify", "pending", "verify-pr pending", RUN_URL),
                (HEAD, "external/verify", "pending", "external verify dispatched", RUN_URL),
            ],
        )
        self.assertEqual(len(self.verify_api.posts), 1)

    def test_prepare_attempt_count_does_not_double_count_one_run(self) -> None:
        # Одна попытка = pending + failure: это 1, а не 2.
        now = self.FIXED_NOW
        self._seed_timed_history(
            [
                ("pending", "verify-pr pending", 10.0),
                ("failure", "verify-pr failed [infra]", 10.0),
            ],
            now=now,
        )
        record = self._prepare_record(max_attempts=2, now=now)
        self.assertTrue(record["external_dispatched"])

    def test_prepare_garbage_or_nonpositive_cap_keeps_previous_behavior(self) -> None:
        self._seed_history(*([("failure", f"verify-pr failed [infra] {i}") for i in range(5)]))
        for cap in (None, 0, -2):
            with self.subTest(cap=cap):
                record = self._prepare_record(max_attempts=cap)
                self.assertFalse(record["already_verified"])
                self.assertTrue(record["external_dispatched"])
        # Мусор в env = отсутствие капа (прежнее поведение).
        self.assertIsNone(vp._parse_int_env("lots"))
        self.assertIsNone(vp._parse_int_env(""))
        self.assertEqual(vp._parse_int_env(" 3 "), 3)

    def test_cap_deferred_posts_nothing_and_passes_message_without_class(self) -> None:
        # Явно: при исчерпанном капе НИ ОДИН статус не публикуется (latest
        # остаётся прежним), и сообщение не классифицируется [content].
        self._seed_history(
            ("failure", "verify-pr failed [infra] 0"),
            ("failure", "verify-pr failed [infra] 1"),
        )
        with self.assertRaises(vp._ProducerDeferred) as caught:
            self._prepare_record(max_attempts=2, now=self.CAP_NOW)
        self.assertNotIn("[content]", str(caught.exception))
        self.assertNotIn("[infra]", str(caught.exception))
        self.assertEqual(self.api.statuses, [])
        self.assertEqual(vp._failure_class(str(caught.exception)), "")
        self.assertEqual(self.verify_api.posts, [])

    def test_generic_report_failure_preserves_latest_failure_class(self) -> None:
        # Latest failure с классом [content] (например, от guard fail) и
        # недоступный plan: generic failure report'а обязан сохранить класс,
        # а не соврать про infra.
        self._seed_status("failure", "guard failed [content]")
        with tempfile.TemporaryDirectory() as tmp:
            plan_path = Path(tmp) / "plan.json"
            plan_path.write_text("not json", encoding="utf-8")
            env = {
                "TARGET_TOKEN": "fake-target-token",
                "PR_NUMBER": "123",
                "HEAD_SHA_PIN": HEAD,
                "VERIFY_PR_RUN_URL": RUN_URL,
                "VERIFY_REPO": VERIFY_REPO,
            }
            with mock.patch.object(vp, "GitHub", return_value=self.api), \
                    mock.patch.object(vp, "load_target", return_value=dict(MANIFEST)), \
                    mock.patch.dict(os.environ, env):
                rc = vp.main(
                    ["report", "--plan", str(plan_path), "--result", str(Path(tmp) / "r.json")]
                )
        self.assertEqual(rc, 1)
        self.assertEqual(self.api.statuses[-1][3], "verify-pr failed [content]")

    # ------------------------------------------------------------------ check
    def test_check_success_strict_schema_sanitized_advisory_only(self) -> None:
        plan = self._prepare()
        result = self._check(plan)

        self.assertEqual(
            list(result),
            ["schema", "repo", "pr", "head_sha", "base_sha", "checks", "ok"],
        )
        self.assertEqual(result["schema"], vp.RESULT_SCHEMA)
        self.assertEqual(result["repo"], REPO)
        self.assertEqual(result["pr"], 123)
        self.assertEqual(result["head_sha"], HEAD)
        self.assertEqual(result["base_sha"], BASE_SHA)
        self.assertTrue(result["ok"])
        self.assertEqual(result["checks"], [{"name": "unit-tests", "ok": True}])

        dumped = json.dumps(result)
        self.assertNotIn("SECRETLOGTOKEN", dumped)
        self.assertNotIn("stdout", dumped)
        self.assertNotIn("command", dumped)
        self.assertNotIn("fake-gh-token", dumped)
        self.assertNotIn("guard", dumped)

        repo_arg, sha_arg, _dest, token_arg, depth_arg = self.clone_calls[0]
        self.assertEqual((repo_arg, sha_arg, token_arg, depth_arg), (REPO, HEAD, "fake-gh-token", 0))
        # Check больше не делает guard/stage: guard — только prepare.
        self.assertEqual(self.guard_calls, [])
        self.assertEqual(self.stage_calls, [])
        self.assertEqual(self.verify_calls[0][1]["alias"], "core")
        # Check ничего не постит и никого не диспатчит.
        self.assertEqual(self.verify_api.posts[0][1]["event_type"], "verify-ref")  # только prepare
        self.assertEqual(len(self.verify_api.posts), 1)

    def test_check_verify_fail_and_no_checks_are_not_ok(self) -> None:
        self.verify_report = {
            "ok": False,
            "checks": [{
                "name": "unit-tests", "ok": False, "exit_code": 1,
                "stderr": "FAIL: test_alpha (tests.test_mod.Case.test_alpha)\nAssertionError: boom",
            }],
        }
        result = self._check()
        self.assertFalse(result["ok"])
        check = result["checks"][0]
        self.assertEqual(check["name"], "unit-tests")
        self.assertFalse(check["ok"])
        self.assertIs(check["timeout"], False)
        self.assertIn("test_alpha", check["detail"])
        self.assertIn("AssertionError", check["detail"])
        self.assertEqual(set(check), vp.FAILED_CHECK_FIELDS)

        self.verify_report = {"ok": True, "checks": []}
        result = self._check()
        self.assertFalse(result["ok"])
        self.assertEqual(result["checks"], [])

    def test_check_failure_artifact_carries_sanitized_reason_not_secrets(self) -> None:
        env_secret = "env-secret-value-0123456789"
        pattern_secret = "ghp_" + "A" * 30
        self.verify_report = {
            "ok": False,
            "checks": [{
                "name": "python:tests",
                "ok": False,
                "exit_code": 1,
                "timed_out": False,
                "stdout": "FAILED (failures=1)\n",
                "stderr": (
                    "\n".join(f"noise line {i}" for i in range(200))
                    + "\nFAIL: test_alpha (tests.test_mod.Case.test_alpha)\n"
                    + f"AssertionError: boom MY_TOKEN={env_secret} {pattern_secret}\n"
                    + "Authorization: Bearer bearertokenvalue123\n"
                ),
            }],
        }
        with mock.patch.dict(os.environ, {"MY_TOKEN": env_secret}):
            result = self._check()

        check = result["checks"][0]
        self.assertEqual(set(check), vp.FAILED_CHECK_FIELDS)
        self.assertEqual(check["name"], "python:tests")
        self.assertFalse(check["ok"])
        self.assertIs(check["timeout"], False)
        detail = check["detail"]
        self.assertIn("failed tests: test_alpha", detail)
        self.assertIn("AssertionError", detail)
        self.assertNotIn(env_secret, detail)
        self.assertNotIn(pattern_secret, detail)
        self.assertNotIn("bearertokenvalue123", detail)
        self.assertNotIn("noise line 0", detail)  # хвост, а не начало вывода
        self.assertIn("noise line 199", detail)
        self.assertLessEqual(len(detail), vp.MAX_CHECK_DETAIL)
        dumped = json.dumps(result)
        self.assertNotIn(env_secret, dumped)
        self.assertNotIn(pattern_secret, dumped)

    def test_check_timeout_is_explicit_flag(self) -> None:
        self.verify_report = {
            "ok": False,
            "checks": [{
                "name": "python:tests", "ok": False, "timed_out": True,
                "error": "timeout after 300s", "stdout": "", "stderr": "",
            }],
        }
        result = self._check()
        check = result["checks"][0]
        self.assertIs(check["timeout"], True)
        self.assertIn("timeout: true", check["detail"])

    def test_check_malformed_entry_is_failed_with_detail(self) -> None:
        self.verify_report = {"ok": False, "checks": ["bogus", {"name": "x", "ok": False}]}
        result = self._check()
        first, second = result["checks"]
        self.assertEqual(first["name"], "?")
        self.assertFalse(first["ok"])
        self.assertIn("malformed", first["detail"])
        self.assertIs(second["timeout"], False)
        self.assertEqual(second["detail"], "no failure output captured")

    def test_check_cloned_head_mismatch_is_not_ok(self) -> None:
        self.cloned_head = OTHER_SHA
        result = self._check()
        self.assertFalse(result["ok"])
        self.assertEqual(result["checks"], [])
        self.assertEqual(self.verify_calls, [])

    def test_validate_plan_rejects_control_chars_in_head_ref_and_labels(self) -> None:
        # P3 #17: \n/\r в head_ref/labels инъецируют новые outputs в
        # GITHUB_OUTPUT доверенного prepare-шага.
        plan = self._prepare()
        for mutate in (
            lambda p: p.update(head_ref="harness/issue-1\nevil=1"),
            lambda p: p.update(head_ref="harness/issue-1\revil=1"),
            lambda p: p.update(head_ref="harness/issue-1\x00"),
            lambda p: p.update(labels=["allow-deps\nevil=1"]),
            lambda p: p.update(labels=["allow-deps", "x\r\nplan_json=hijack"]),
            lambda p: p.update(labels=["target:core\x7f"]),
        ):
            bad = copy.deepcopy(plan)
            mutate(bad)
            with self.subTest(plan=bad), self.assertRaisesRegex(
                HarnessError, "control characters"
            ):
                vp._validate_plan(bad)
        # Валидный план по-прежнему принимается и нормализуется.
        clean = vp._validate_plan(copy.deepcopy(plan))
        self.assertEqual(clean["head_ref"], plan["head_ref"])
        self.assertEqual(clean["labels"], plan["labels"])

    def test_write_step_outputs_heredoc_keeps_multiline_plan_json_intact(self) -> None:
        # plan_json через heredoc-делимитер: перевод строки внутри значения
        # не разрывается на отдельные outputs (инъекция guard_pass невозможна).
        record = {
            "plan": {
                "schema": vp.PLAN_SCHEMA,
                "target": "core",
                "repo": REPO,
                "pr": 123,
                "head_sha": HEAD,
                "base_sha": BASE_SHA,
                "base_ref": "main",
                "head_ref": "harness/issue-1\nguard_pass=true",
                "labels": ["allow-deps", "target:core"],
            },
            "guard_pass": False,
            "pending_status_id": None,
            "prepare_started_at": STARTED_AT,
            "already_verified": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "github_output.txt"
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(out_path)}):
                vp._write_step_outputs(record)
            raw = out_path.read_text(encoding="utf-8")
            outputs = parse_github_outputs(raw)
        self.assertEqual(outputs["guard_pass"], "false")
        self.assertEqual(outputs["plan_json"], json.dumps(
            record["plan"], separators=(",", ":"), ensure_ascii=False
        ))
        # Тело plan_json — под heredoc-делимитером, а не плоским key=value.
        self.assertIn("plan_json<<VERIFY_PR_PLAN_JSON_EOF\n", raw)
        self.assertTrue(raw.endswith("\nVERIFY_PR_PLAN_JSON_EOF\n"))
        self.assertIn("\nguard_pass=true", json.loads(outputs["plan_json"])["head_ref"])
        self.assertNotIn("\nguard_pass=true\n", raw.split("plan_json<<", 1)[0])

    def test_write_step_outputs_heredoc_delimiter_is_unique(self) -> None:
        # Многострочный JSON (pretty-printed) в heredoc читается целиком, а
        # значение-подделка с delim-строкой экранируется уникальным делимитером.
        plan = {
            "schema": vp.PLAN_SCHEMA, "target": "core", "repo": REPO, "pr": 123,
            "head_sha": HEAD, "base_sha": BASE_SHA, "base_ref": "main",
            "head_ref": "harness/issue-1", "labels": [],
        }
        record = {
            "plan": plan,
            "guard_pass": True,
            "pending_status_id": 7,
            "prepare_started_at": STARTED_AT,
            "already_verified": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "github_output.txt"
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(out_path)}):
                vp._write_step_outputs(record)
            outputs = parse_github_outputs(out_path.read_text(encoding="utf-8"))
        self.assertEqual(json.loads(outputs["plan_json"]), plan)

        # Делимитер уникален: если JSON содержит полную строку-делимитер,
        # она не должна совпасть ни с открывающим, ни с закрывающим маркером.
        hostile = copy.deepcopy(plan)
        hostile["head_ref"] = "VERIFY_PR_PLAN_JSON_EOF"
        hostile["labels"] = ["VERIFY_PR_PLAN_JSON_EOF"]
        vp._validate_plan(hostile)  # валидный план: печатные символы допустимы
        record["plan"] = hostile
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "github_output.txt"
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(out_path)}):
                vp._write_step_outputs(record)
            raw = out_path.read_text(encoding="utf-8")
            outputs = parse_github_outputs(raw)
        self.assertEqual(outputs["plan_json"], json.dumps(
            hostile, separators=(",", ":"), ensure_ascii=False
        ))
        self.assertEqual(json.loads(outputs["plan_json"]), hostile)
        self.assertIn("plan_json<<VERIFY_PR_PLAN_JSON_EOF_\n", raw)
        self.assertTrue(raw.endswith("\nVERIFY_PR_PLAN_JSON_EOF_\n"))
        self.assertNotIn("\nVERIFY_PR_PLAN_JSON_EOF\n", raw)
        emitted_delimiter = raw.split("plan_json<<", 1)[1].splitlines()[0]
        self.assertNotIn(emitted_delimiter, outputs["plan_json"])

    def test_check_malformed_plan_raises_before_clone(self) -> None:
        plan = self._prepare()
        for mutate in (
            lambda p: p.update(schema="bogus"),
            lambda p: p.update(head_sha="A" * 40),
            lambda p: p.update(pr=0),
            lambda p: p.update(repo="no-slash"),
            lambda p: p.update(evil={"guard_pass": True}),
            lambda p: p.pop("labels"),
        ):
            bad = copy.deepcopy(plan)
            mutate(bad)
            with self.assertRaises(HarnessError):
                self._check(bad)
        self.assertEqual(self.clone_calls, [])

    def test_check_verify_runs_without_tokens_or_paths_in_env(self) -> None:
        env = {
            "GH_TOKEN": "read-gh",
            "GITHUB_TOKEN": "fallback-gh",
            "TARGET_TOKEN": "write-target",
            "VERIFY_TOKEN": "write-verify",
            "PLAN_PATH": "/tmp/plan.json",
            "RESULT_PATH": "/tmp/result.json",
        }
        with mock.patch.dict(os.environ, env):
            self._check()
        self.assertEqual(
            self.verify_env,
            {
                "GH_TOKEN": False,
                "GITHUB_TOKEN": False,
                "TARGET_TOKEN": False,
                "VERIFY_TOKEN": False,
                "PLAN_PATH": False,
                "RESULT_PATH": False,
            },
        )

    def test_check_cli_uses_only_gh_token_no_github_token_fallback(self) -> None:
        plan = self._prepare()
        with tempfile.TemporaryDirectory() as tmp:
            plan_path = Path(tmp) / "plan.json"
            result_path = Path(tmp) / "result.json"
            plan_path.write_text(json.dumps(plan), encoding="utf-8")

            # GITHUB_TOKEN есть, GH_TOKEN нет => clone без токена, не fallback.
            with mock.patch.object(vp, "load_target", return_value=dict(MANIFEST)), \
                    mock.patch.dict(os.environ, {"GITHUB_TOKEN": "evil-fallback"}, clear=False):
                os.environ.pop("GH_TOKEN", None)
                self.assertEqual(
                    vp.main(["check", "--plan", str(plan_path), "--result", str(result_path)]), 0
                )
                self.assertEqual(self.clone_calls[-1][3], "")

            # GH_TOKEN задан => только он, GITHUB_TOKEN игнорируется.
            with mock.patch.object(vp, "load_target", return_value=dict(MANIFEST)), \
                    mock.patch.dict(
                        os.environ,
                        {"GH_TOKEN": "real-gh-token", "GITHUB_TOKEN": "evil-fallback"},
                    ):
                self.assertEqual(
                    vp.main(["check", "--plan", str(plan_path), "--result", str(result_path)]), 0
                )
                self.assertEqual(self.clone_calls[-1][3], "real-gh-token")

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

                self.verify_report = {
                    "ok": False,
                    "checks": [{"name": "unit-tests", "ok": False, "exit_code": 1}],
                }
                self.assertEqual(vp.main(["check", "--plan", str(plan_path), "--result", str(result_path)]), 1)
                written = json.loads(result_path.read_text(encoding="utf-8"))
                self.assertFalse(written["ok"])

    # ----------------------------------------------------------------- report
    def test_report_success_requires_all_gates_and_posts_success_last(self) -> None:
        plan, result, record = self._full_ok()
        statuses_before = list(self.api.statuses)

        summary = self._report(plan, result, record=record)

        self.assertEqual(summary["harness_status"], "success")
        self.assertEqual(summary["external_status"], "success")
        self.assertFalse(summary["external_dispatched"])  # dispatch был в prepare
        self.assertTrue(summary["guard_pass"])
        self.assertTrue(summary["advisory_ok"])
        self.assertEqual(
            self.api.statuses[len(statuses_before):],
            [(HEAD, "harness/verify", "success", "guard + verify passed", RUN_URL)],
        )
        self.assertEqual(self.api.statuses[-1][2], "success")
        self.assertEqual(self.verify_api.posts, [])
        self.assertEqual(self.api.merged, [])

    def test_report_forged_artifact_extra_fields_fail_closed(self) -> None:
        plan, result, record = self._full_ok()
        forged_variants = {}
        top_extra = copy.deepcopy(result)
        top_extra["guard"] = {"ok": True}
        forged_variants["extra top-level guard"] = top_extra
        top_evil = copy.deepcopy(result)
        top_evil["evil"] = True
        forged_variants["extra top-level evil"] = top_evil
        check_extra = copy.deepcopy(result)
        check_extra["checks"][0]["stdout"] = "forged"
        forged_variants["extra check field"] = check_extra
        missing = copy.deepcopy(result)
        del missing["base_sha"]
        forged_variants["missing field"] = missing
        inconsistent = copy.deepcopy(result)
        inconsistent["checks"][0]["ok"] = False  # ok=True при упавшем чеке
        forged_variants["ok inconsistent with checks"] = inconsistent
        duplicate = copy.deepcopy(result)
        duplicate["checks"].append({"name": "unit-tests", "ok": True})
        forged_variants["duplicate check name"] = duplicate
        wrong_type = copy.deepcopy(result)
        wrong_type["checks"][0]["ok"] = 1
        forged_variants["check ok not bool"] = wrong_type

        for name, forged in forged_variants.items():
            with self.subTest(case=name):
                self.api.statuses.clear()
                self._seed_fresh_external(record)
                with self.assertRaisesRegex(HarnessError, "result invalid"):
                    self._report(plan, forged, record=record)
                self.assertEqual(
                    self._harness_statuses(),
                    [(HEAD, "harness/verify", "failure", "check result invalid [content]", RUN_URL)],
                )
                self.assertNotIn("success", [s[2] for s in self._harness_statuses()])
                self.assertEqual(self.verify_api.posts, [])

    def test_report_failed_check_artifact_schema_is_strict(self) -> None:
        plan, result, record = self._full_ok()
        failed = copy.deepcopy(result)
        failed["checks"][0] = {
            "name": "unit-tests",
            "ok": False,
            "timeout": False,
            "detail": "failed tests: test_alpha\nAssertionError: boom",
        }
        failed["ok"] = False

        # Валидная схема упавшего чека проходит _validate_result, но
        # advisory-гейт обязан отклонить её (detail гейтами не читается).
        self.api.statuses.clear()
        with self.assertRaisesRegex(HarnessError, "advisory check did not pass"):
            self._report(plan, failed, record=record)
        self.assertEqual(self._harness_statuses()[-1][2], "failure")

        forged_variants = {}
        passing_with_detail = copy.deepcopy(result)
        passing_with_detail["checks"][0].update({"timeout": False, "detail": "x"})
        forged_variants["passing check with failure fields"] = passing_with_detail
        failed_without_detail = copy.deepcopy(failed)
        del failed_without_detail["checks"][0]["detail"]
        forged_variants["failed check without detail"] = failed_without_detail
        failed_without_timeout = copy.deepcopy(failed)
        del failed_without_timeout["checks"][0]["timeout"]
        forged_variants["failed check without timeout"] = failed_without_timeout
        timeout_not_bool = copy.deepcopy(failed)
        timeout_not_bool["checks"][0]["timeout"] = 0
        forged_variants["timeout not bool"] = timeout_not_bool
        detail_too_long = copy.deepcopy(failed)
        detail_too_long["checks"][0]["detail"] = "x" * (vp.MAX_CHECK_DETAIL + 1)
        forged_variants["detail too long"] = detail_too_long
        detail_not_str = copy.deepcopy(failed)
        detail_not_str["checks"][0]["detail"] = ["x"]
        forged_variants["detail not str"] = detail_not_str
        detail_empty = copy.deepcopy(failed)
        detail_empty["checks"][0]["detail"] = ""
        forged_variants["detail empty"] = detail_empty
        detail_cr = copy.deepcopy(failed)
        detail_cr["checks"][0]["detail"] = "ok\rboom"
        forged_variants["detail with CR"] = detail_cr

        for name, forged in forged_variants.items():
            with self.subTest(case=name):
                self.api.statuses.clear()
                self._seed_fresh_external(record)
                with self.assertRaisesRegex(HarnessError, "result invalid"):
                    self._report(plan, forged, record=record)
                self.assertEqual(
                    self._harness_statuses(),
                    [(HEAD, "harness/verify", "failure", "check result invalid [content]", RUN_URL)],
                )
                self.assertNotIn("success", [s[2] for s in self._harness_statuses()])

    def test_report_check_pass_without_fresh_external_fails(self) -> None:
        plan, result, record = self._full_ok()
        # Никакого свежего external: latest external — pending из prepare
        # (seed в _full_ok его заменил, возвращаем обратно).
        self.api.latest[(HEAD, "external/verify")] = {
            "id": record["pending_status_id"],
            "context": "external/verify",
            "state": "pending",
            "description": "external verify dispatched",
            "created_at": "2026-01-01T00:00:12Z",
            "updated_at": "2026-01-01T00:00:12Z",
            "creator": {"login": BOT},
        }
        self.api.statuses.clear()

        with self.assertRaisesRegex(HarnessError, "external verify is not fresh"):
            self._report(plan, result, record=record)

        self.assertEqual(self._harness_statuses()[-1][2], "failure")
        self.assertNotIn("success", [s[2] for s in self._harness_statuses()])
        self.assertEqual(self.verify_api.posts, [])

    def test_report_stale_external_success_fails(self) -> None:
        plan, result, record = self._full_ok()
        for name, seed in (
            (
                "id before pending and created before prepare",
                {"status_id": (record["pending_status_id"] or 0) - 1,
                 "created_at": "2025-12-31T23:59:59Z"},
            ),
            (
                "id equal pending",
                {"status_id": record["pending_status_id"],
                 "created_at": "2025-12-31T23:59:59Z"},
            ),
        ):
            with self.subTest(case=name):
                self.api.seed_external(status_id=seed["status_id"], created_at=seed["created_at"])
                self.api.statuses.clear()
                with self.assertRaisesRegex(HarnessError, "stale"):
                    self._report(plan, result, record=record)
                self.assertEqual(self._harness_statuses()[-1][2], "failure")
                self.assertNotIn("success", [s[2] for s in self._harness_statuses()])

    def test_report_fresh_external_by_time_even_with_low_id_passes(self) -> None:
        # Критерий OR из спецификации: id мал, но created_at >= started.
        plan, result, record = self._full_ok()
        self.api.seed_external(status_id=1, created_at="2026-01-01T00:05:00Z")
        summary = self._report(plan, result, record=record)
        self.assertEqual(summary["harness_status"], "success")

    def test_report_fresh_external_wrong_creator_fails(self) -> None:
        plan, result, record = self._full_ok()
        self.api.seed_external(creator="evil[bot]")
        self.api.statuses.clear()
        with self.assertRaisesRegex(HarnessError, "creator"):
            self._report(plan, result, record=record)
        self.assertEqual(self._harness_statuses()[-1][2], "failure")
        self.assertNotIn("success", [s[2] for s in self._harness_statuses()])

    def test_report_fresh_external_missing_creator_fails(self) -> None:
        # /statuses-статус success, но creator отсутствует — allowlist
        # creator.login обязателен, такой success не принимается.
        plan, result, record = self._full_ok()
        self.api.seed_external(creator=None)
        self.api.statuses.clear()
        with self.assertRaisesRegex(HarnessError, "creator"):
            self._report(plan, result, record=record)
        self.assertEqual(self._harness_statuses()[-1][2], "failure")
        self.assertNotIn("success", [s[2] for s in self._harness_statuses()])

    def test_report_uses_statuses_endpoint_not_combined(self) -> None:
        # drycheck #233: combined /status не содержит creator. Гейт обязан
        # ходить в /statuses и не зависеть от combined вообще.
        plan, result, record = self._full_ok()
        self.api.combined_error = HarnessError("combined status exploded")
        self.api.combined_calls = 0
        self.api.list_statuses_calls = 0
        self.api.statuses.clear()
        summary = self._report(plan, result, record=record)
        self.assertEqual(summary["harness_status"], "success")
        self.assertEqual(self.api.combined_calls, 0)
        self.assertGreaterEqual(self.api.list_statuses_calls, 1)

    def test_report_combined_only_external_success_does_not_pass(self) -> None:
        # Combined видит success (без creator), а /statuses пуст —
        # report обязан упасть: combined-форма для гейта не используется.
        plan, result, record = self._full_ok()
        self.api.seed_external(creator=BOT)
        combined = self.api.combined_status(REPO, HEAD)
        self.assertTrue(combined["statuses"])
        self.assertNotIn("creator", combined["statuses"][0])
        self.api.list_statuses_result = []
        self.api.combined_calls = 0
        self.api.statuses.clear()
        with self.assertRaisesRegex(HarnessError, "external verify is not fresh"):
            self._report(plan, result, record=record)
        self.assertEqual(self.api.combined_calls, 0)
        self.assertEqual(self._harness_statuses()[-1][2], "failure")
        self.assertNotIn("success", [s[2] for s in self._harness_statuses()])

    def test_creator_login_requires_creator_login_field(self) -> None:
        # Строго creator.login; user/author/creator_login не подменяют его.
        self.assertEqual(
            vp._creator_login({"creator": {"login": BOT}}), BOT.lower()
        )
        self.assertEqual(vp._creator_login({"creator": {"login": "  Evil[bot] "}}), "evil[bot]")
        self.assertEqual(vp._creator_login({"user": {"login": BOT}}), "")
        self.assertEqual(vp._creator_login({"author": {"login": BOT}}), "")
        self.assertEqual(vp._creator_login({"creator_login": BOT}), "")
        self.assertEqual(vp._creator_login({"creator": BOT}), "")
        self.assertEqual(vp._creator_login({"creator": None}), "")
        self.assertEqual(vp._creator_login({}), "")
        self.assertEqual(vp._creator_login(None), "")

    def test_statuses_for_reads_statuses_list_shape(self) -> None:
        # _statuses_for потребляет массив /statuses (не dict combined) и
        # фильтрует по context; привязка к SHA — аргумент ref endpoint'а.
        self.api.seed_external(creator=BOT)
        found = vp._statuses_for(self.api, REPO, HEAD, "external/verify")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["creator"], {"login": BOT})
        self.assertEqual(self.api.combined_calls, 0)
        self.assertEqual(vp._statuses_for(self.api, REPO, HEAD, "harness/verify"), [])
        self.assertEqual(vp._statuses_for(self.api, REPO, OTHER_SHA, "external/verify"), [])

    def test_report_guard_fail_fails_even_with_check_and_external(self) -> None:
        plan, result, record = self._full_ok()
        for bad_guard in (False, None, "true"):
            with self.subTest(guard_pass=bad_guard):
                self.api.statuses.clear()
                self._seed_fresh_external(record)
                with self.assertRaisesRegex(HarnessError, "guard did not pass"):
                    self._report(plan, result, record=record, guard_pass=bad_guard)
                self.assertEqual(self._harness_statuses()[-1][2], "failure")
                self.assertNotIn("success", [s[2] for s in self._harness_statuses()])
                self.assertEqual(self.verify_api.posts, [])

    def test_report_base_shifted_since_prepare_fails(self) -> None:
        plan, result, record = self._full_ok()
        self.api.pr = make_pr(base_sha=OTHER_BASE_SHA)
        self.api.statuses.clear()
        with self.assertRaisesRegex(HarnessError, "base sha changed"):
            self._report(plan, result, record=record)
        self.assertEqual(self._harness_statuses()[-1][2], "failure")
        self.assertNotIn("success", [s[2] for s in self._harness_statuses()])
        self.assertEqual(self.verify_api.posts, [])

    def test_report_head_moved_posts_failure(self) -> None:
        plan, result, record = self._full_ok()
        self.api.pr = make_pr(head_sha=OTHER_SHA)
        self.api.statuses.clear()
        with self.assertRaisesRegex(HarnessError, "revalidation failed.*does not match pinned"):
            self._report(plan, result, record=record)
        self.assertEqual(self._harness_statuses()[-1][2], "failure")
        self.assertNotIn("success", [s[2] for s in self._harness_statuses()])

    def test_report_revalidation_github_error_is_infra_class(self) -> None:
        # Сетевой/API-сбой GitHub на revalidation retryable: [infra], не [content].
        plan, result, record = self._full_ok()
        self.api.get_pull_error = GitHubError(
            502, '{"message":"Bad Gateway"}', "https://api.github.com/repos/x/pulls/1"
        )
        self.api.statuses.clear()
        with self.assertRaisesRegex(HarnessError, "revalidation failed"):
            self._report(plan, result, record=record)
        self.assertEqual(
            self._harness_statuses(),
            [(HEAD, "harness/verify", "failure", "PR validation failed [infra]", RUN_URL)],
        )
        self.assertNotIn("success", [s[2] for s in self._harness_statuses()])

    def test_report_advisory_fail_fails(self) -> None:
        plan, _result_ok, record = self._full_ok()
        bad = copy.deepcopy(_result_ok)
        bad["checks"][0] = {
            "name": "unit-tests", "ok": False, "timeout": False,
            "detail": "failed tests: test_alpha",
        }
        bad["ok"] = False
        self.api.statuses.clear()
        with self.assertRaisesRegex(HarnessError, "advisory check did not pass"):
            self._report(plan, bad, record=record)
        self.assertEqual(self._harness_statuses()[-1][2], "failure")
        self.assertNotIn("success", [s[2] for s in self._harness_statuses()])

    def test_report_missing_or_mismatched_result_posts_failure(self) -> None:
        plan, result, record = self._full_ok()
        mismatched = copy.deepcopy(result)
        mismatched["head_sha"] = OTHER_SHA
        for candidate, expected_class in ((None, "infra"), (mismatched, "content")):
            with self.subTest(candidate="missing" if candidate is None else "mismatch"):
                self.api.statuses.clear()
                self._seed_fresh_external(record)
                with self.assertRaisesRegex(HarnessError, "result invalid"):
                    self._report(plan, candidate, record=record)
                self.assertEqual(
                    self._harness_statuses(),
                    [(
                        HEAD, "harness/verify", "failure",
                        f"check result invalid [{expected_class}]", RUN_URL,
                    )],
                )

    def test_report_missing_external_config_posts_failure_never_success(self) -> None:
        # Переписанный v2-кейс «успех без external»: теперь fail-closed —
        # failure ДО любого success, успеха не было вообще.
        plan, result, record = self._full_ok()
        self.api.statuses.clear()
        with self.assertRaisesRegex(HarnessError, "not configured"):
            self._report(plan, result, record=record, verify_repo="")
        self.assertEqual(
            self._harness_statuses(),
            [(HEAD, "harness/verify", "failure", "external verify not configured [content]", RUN_URL)],
        )
        self.assertNotIn("success", [s[2] for s in self._harness_statuses()])

        self.api.statuses.clear()
        with self.assertRaisesRegex(HarnessError, "not dispatched"):
            self._report(plan, result, record=record, pending_status_id=None)
        self.assertEqual(self._harness_statuses()[-1][2], "failure")
        self.assertNotIn("success", [s[2] for s in self._harness_statuses()])

    def test_report_external_lookup_error_posts_failure(self) -> None:
        plan, result, record = self._full_ok()
        self.api.statuses_error = HarnessError("/statuses exploded")
        self.api.statuses.clear()
        with self.assertRaisesRegex(HarnessError, "external verify is not fresh"):
            self._report(plan, result, record=record)
        self.assertEqual(self._harness_statuses()[-1][2], "failure")
        self.assertNotIn("success", [s[2] for s in self._harness_statuses()])

    def test_report_invalid_plan_identity_still_posts_generic_failure(self) -> None:
        _plan, _result, _record = self._full_ok()
        bad_plan = copy.deepcopy(_plan)
        bad_plan["schema"] = "bogus"  # repo/pin извлекаемы lenient-путем
        self.api.statuses.clear()
        with self.assertRaises(HarnessError):
            self._report(bad_plan, _result)
        self.assertEqual(
            self._harness_statuses(),
            [(HEAD, "harness/verify", "failure", "verify-pr failed [content]", RUN_URL)],
        )

    def test_report_guard_fail_description_is_content_class(self) -> None:
        plan, result, record = self._full_ok()
        self.api.statuses.clear()
        self._seed_fresh_external(record)
        with self.assertRaises(HarnessError):
            self._report(plan, result, record=record, guard_pass=False)
        self.assertEqual(self._harness_statuses()[-1][3], "guard failed [content]")

    def test_report_advisory_fail_description_is_content_class(self) -> None:
        plan, result, record = self._full_ok()
        bad = copy.deepcopy(result)
        bad["checks"][0] = {
            "name": "unit-tests", "ok": False, "timeout": False, "detail": "boom",
        }
        bad["ok"] = False
        self.api.statuses.clear()
        with self.assertRaises(HarnessError):
            self._report(plan, bad, record=record)
        self.assertEqual(self._harness_statuses()[-1][3], "advisory check failed [content]")

    def test_report_external_not_fresh_description_is_infra_class(self) -> None:
        plan, result, record = self._full_ok()
        self.api.seed_external(state="pending")
        self.api.statuses.clear()
        with self.assertRaises(HarnessError):
            self._report(plan, result, record=record)
        self.assertEqual(
            self._harness_statuses()[-1][3], "external verify not fresh [infra]"
        )

    def test_failure_description_normalizes_to_single_class(self) -> None:
        self.assertEqual(
            vp._failure_description("verify-pr failed", "infra"),
            "verify-pr failed [infra]",
        )
        # Явный класс заменяет прежний суффикс, а не дублирует его.
        self.assertEqual(
            vp._failure_description("guard failed [content]", "infra"),
            "guard failed [infra]",
        )
        self.assertEqual(
            vp._failure_description("", "bogus"), "verify-pr failed [infra]"
        )
        self.assertEqual(vp._failure_class("x [content]"), "content")
        self.assertEqual(vp._failure_class("x"), "")

    def test_failure_description_truncates_keeping_class_suffix(self) -> None:
        # common.GitHub.create_status режет description[:140]: длинный текст
        # не должен отрезать суффикс класса.
        for cls in ("infra", "content"):
            with self.subTest(cls=cls):
                description = vp._failure_description("x" * 500, cls)
                self.assertLessEqual(len(description), vp.MAX_STATUS_DESCRIPTION)
                self.assertEqual(len(description), vp.MAX_STATUS_DESCRIPTION)
                self.assertTrue(description.endswith(f"[{cls}]"))
                self.assertEqual(vp._failure_class(description), cls)
                # Обрезка в common.py больше ничего не меняет.
                self.assertEqual(description[:140], description)
        # Короткий текст не трогаем.
        self.assertEqual(
            vp._failure_description("verify-pr failed", "infra"),
            "verify-pr failed [infra]",
        )

    def test_post_failure_best_effort_always_carries_class(self) -> None:
        vp._post_failure_best_effort(self.api, REPO, HEAD, "verify-pr failed", RUN_URL)
        self.assertEqual(self.api.statuses[-1][3], "verify-pr failed [infra]")
        vp._post_failure_best_effort(
            self.api, REPO, HEAD, "external verify not fresh [infra]", RUN_URL
        )
        self.assertEqual(self.api.statuses[-1][3], "external verify not fresh [infra]")

    def test_failure_descriptions_never_carry_secret_values(self) -> None:
        plan, _result, record = self._full_ok()
        self.api.statuses.clear()
        with self.assertRaises(HarnessError):
            self._report(plan, None, record=record)
        descriptions = [entry[3] for entry in self._harness_statuses()]
        self.assertTrue(descriptions)
        for description in descriptions:
            for secret in ("fake-target-token", "fake-gh-token", "fake-verify-token"):
                self.assertNotIn(secret, description)
            self.assertRegex(description, r"^[ -~]+\[(infra|content)\]$")

    def test_end_to_end_phases(self) -> None:
        # PR уехал во время check: report честно постит failure на pin.
        def move_pr() -> None:
            self.api.pr = make_pr(head_sha=OTHER_SHA)

        self.on_verify = move_pr
        record = self._prepare_record()
        plan = record["plan"]
        result = self._check(plan)
        self.assertTrue(result["ok"])
        self._seed_fresh_external(record)
        with self.assertRaisesRegex(HarnessError, "revalidation failed"):
            self._report(plan, result, record=record)
        self.assertEqual([s[2] for s in self._harness_statuses()], ["pending", "failure"])
        self.assertEqual(len(self.verify_api.posts), 1)  # только prepare dispatch

    def test_cli_prepare_writes_outputs_and_plan(self) -> None:
        def fake_github(token=None):
            if token == "fake-target-token":
                return self.api
            return self.verify_api

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "github_output.txt"
            plan_path = Path(tmp) / "plan.json"
            env = {
                "TARGET_TOKEN": "fake-target-token",
                "VERIFY_TOKEN": "fake-verify-token",
                "VERIFY_REPO": VERIFY_REPO,
                "GH_TOKEN": "gh-only-token",
                "GITHUB_TOKEN": "evil-fallback",
                "VERIFY_PR_RUN_URL": RUN_URL,
                "GITHUB_OUTPUT": str(out_path),
            }
            with mock.patch.object(vp, "GitHub", side_effect=fake_github), \
                    mock.patch.object(vp, "load_target", return_value=dict(MANIFEST)), \
                    mock.patch.dict(os.environ, env):
                rc = vp.main(
                    ["prepare", "--pr", "123", "--head-sha", HEAD, "--plan", str(plan_path)]
                )
            self.assertEqual(rc, 0)
            outputs = parse_github_outputs(out_path.read_text(encoding="utf-8"))
            self.assertEqual(
                {k: outputs[k] for k in (
                    "guard_pass", "head_sha", "base_sha", "pending_status_id",
                    "already_verified",
                )},
                {
                    "guard_pass": "true",
                    "head_sha": HEAD,
                    "base_sha": BASE_SHA,
                    "pending_status_id": str(self.api.latest[(HEAD, "external/verify")]["id"]),
                    "already_verified": "false",
                },
            )
            self.assertIn("prepare_started_at", outputs)
            self.assertEqual(json.loads(outputs["plan_json"]), json.loads(plan_path.read_text(encoding="utf-8")))
            self.assertEqual(json.loads(outputs["plan_json"])["schema"], vp.PLAN_SCHEMA)
            # Clone только GH_TOKEN, без GITHUB_TOKEN fallback.
            self.assertEqual(self.clone_calls[-1][3], "gh-only-token")

    def test_cli_prepare_reads_max_producer_attempts_env(self) -> None:
        # Wiring HARNESS_MAX_PRODUCER_ATTEMPTS -> max_attempts в _cmd_prepare.
        seen: dict = {}
        plan = {
            "schema": vp.PLAN_SCHEMA, "target": "core", "repo": REPO, "pr": 123,
            "head_sha": HEAD, "base_sha": BASE_SHA, "base_ref": "main",
            "head_ref": "harness/issue-1", "labels": [],
        }

        def fake_prepare(api, verify_api, **kwargs):
            seen.update(kwargs)
            return {
                "plan": plan,
                "guard_pass": True,
                "pending_status_id": None,
                "prepare_started_at": STARTED_AT,
                "external_dispatched": False,
                "verify_repo": VERIFY_REPO,
                "already_verified": True,
            }

        for raw, expected in (("7", 7), ("lots", None), ("", None)):
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as tmp:
                seen.clear()
                env = {
                    "TARGET_TOKEN": "fake-target-token",
                    "HARNESS_MAX_PRODUCER_ATTEMPTS": raw,
                }
                with mock.patch.object(vp, "GitHub", return_value=self.api), \
                        mock.patch.object(vp, "prepare_phase", side_effect=fake_prepare), \
                        mock.patch.object(vp, "_write_step_outputs"), \
                        mock.patch.dict(os.environ, env):
                    rc = vp._cmd_prepare(SimpleNamespace(
                        pr=123, head_sha=HEAD, plan=str(Path(tmp) / "plan.json"),
                    ))
                self.assertEqual(rc, 0)
                self.assertEqual(seen["max_attempts"], expected)
                self.assertEqual(
                    seen["cooldown_minutes"],
                    vp.DEFAULT_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES,
                )

    def test_cli_prepare_reads_producer_cooldown_env(self) -> None:
        # Wiring HARNESS_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES -> cooldown_minutes
        # в _cmd_prepare; мусор/0/отрицательное/NaN -> default 60.
        seen: dict = {}
        plan = {
            "schema": vp.PLAN_SCHEMA, "target": "core", "repo": REPO, "pr": 123,
            "head_sha": HEAD, "base_sha": BASE_SHA, "base_ref": "main",
            "head_ref": "harness/issue-1", "labels": [],
        }

        def fake_prepare(api, verify_api, **kwargs):
            seen.update(kwargs)
            return {
                "plan": plan,
                "guard_pass": True,
                "pending_status_id": None,
                "prepare_started_at": STARTED_AT,
                "external_dispatched": False,
                "verify_repo": VERIFY_REPO,
                "already_verified": True,
            }

        cases = (
            ("45", 45.0),
            ("1", 1.0),
            ("0", 60.0),
            ("-5", 60.0),
            ("nan", 60.0),
            ("garbage", 60.0),
            ("", 60.0),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as tmp:
                seen.clear()
                env = {
                    "TARGET_TOKEN": "fake-target-token",
                    "HARNESS_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES": raw,
                }
                with mock.patch.object(vp, "GitHub", return_value=self.api), \
                        mock.patch.object(vp, "prepare_phase", side_effect=fake_prepare), \
                        mock.patch.object(vp, "_write_step_outputs"), \
                        mock.patch.dict(os.environ, env):
                    rc = vp._cmd_prepare(SimpleNamespace(
                        pr=123, head_sha=HEAD, plan=str(Path(tmp) / "plan.json"),
                    ))
                self.assertEqual(rc, 0)
                self.assertEqual(seen["cooldown_minutes"], expected)

    def test_cli_prepare_deferred_cap_exits_1_marks_output_posts_nothing(self) -> None:
        # CLI prepare при исчерпанном капе: exit 1, БЕЗ failure-статуса,
        # GITHUB_OUTPUT producer_deferred=true (report job пропускается),
        # stderr называет attempts/cap/cooldown и не содержит [content].
        now = datetime.now(timezone.utc).timestamp()
        self._seed_timed_history(
            [
                ("pending", "verify-pr pending", 5.0),
                ("failure", "verify-pr failed [infra]", 5.0),
                ("pending", "verify-pr pending", 4.0),
                ("failure", "verify-pr failed [infra]", 4.0),
            ],
            now=now,
        )
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "github_output.txt"
            plan_path = Path(tmp) / "plan.json"
            env = {
                "TARGET_TOKEN": "fake-target-token",
                "VERIFY_TOKEN": "fake-verify-token",
                "VERIFY_REPO": VERIFY_REPO,
                "GH_TOKEN": "gh-only-token",
                "VERIFY_PR_RUN_URL": RUN_URL,
                "GITHUB_OUTPUT": str(out_path),
                "HARNESS_MAX_PRODUCER_ATTEMPTS": "2",
                "HARNESS_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES": "60",
            }
            stderr = io.StringIO()
            with mock.patch.object(vp, "GitHub", return_value=self.api), \
                    mock.patch.object(vp, "load_target", return_value=dict(MANIFEST)), \
                    mock.patch.object(vp, "time") as fake_time, \
                    mock.patch.dict(os.environ, env), \
                    contextlib.redirect_stderr(stderr):
                fake_time.time.return_value = now
                rc = vp.main(
                    ["prepare", "--pr", "123", "--head-sha", HEAD, "--plan", str(plan_path)]
                )
            outputs = parse_github_outputs(out_path.read_text(encoding="utf-8"))
            plan_exists = plan_path.exists()

        self.assertEqual(rc, 1)
        self.assertEqual(outputs.get("producer_deferred"), "true")
        self.assertFalse(plan_exists)
        self.assertEqual(self.api.statuses, [])
        self.assertEqual(self._harness_statuses(), [])
        self.assertEqual(self.verify_api.posts, [])
        self.assertEqual(self.clone_calls, [])
        self.assertEqual(self.guard_calls, [])
        err = stderr.getvalue()
        self.assertIn("error: producer attempt cap reached", err)
        self.assertIn("2 attempts", err)
        self.assertIn("HARNESS_MAX_PRODUCER_ATTEMPTS=2", err)
        self.assertIn("60 min cooldown", err)
        self.assertIn("deferred (non-terminal)", err)
        self.assertNotIn("[content]", err)

    def test_cli_report_skips_status_when_prepare_deferred(self) -> None:
        # Report при PRODUCER_DEFERRED=true не постит generic failure
        # (иначе non-terminal skip превратился бы в новый failure-статус).
        self._seed_status("failure", "verify-pr failed [infra]")
        before = list(self.api.statuses)
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "TARGET_TOKEN": "fake-target-token",
                "PR_NUMBER": "123",
                "HEAD_SHA_PIN": HEAD,
                "VERIFY_PR_RUN_URL": RUN_URL,
                "VERIFY_REPO": VERIFY_REPO,
                "PRODUCER_DEFERRED": "true",
            }
            stderr = io.StringIO()
            with mock.patch.object(vp, "GitHub", return_value=self.api), \
                    mock.patch.object(vp, "load_target", return_value=dict(MANIFEST)), \
                    mock.patch.dict(os.environ, env), \
                    contextlib.redirect_stderr(stderr):
                rc = vp.main([
                    "report",
                    "--plan", str(Path(tmp) / "missing-plan.json"),
                    "--result", str(Path(tmp) / "missing-result.json"),
                ])
        self.assertEqual(rc, 1)
        self.assertEqual(self.api.statuses, before)
        self.assertIn("deferred", stderr.getvalue())
        self.assertNotIn("[content]", stderr.getvalue())

    def test_cli_report_generic_failure_when_plan_file_invalid(self) -> None:
        for plan_text in ("not json", "[]"):
            with self.subTest(plan_text=plan_text), tempfile.TemporaryDirectory() as tmp:
                self.api.statuses.clear()
                plan_path = Path(tmp) / "plan.json"
                result_path = Path(tmp) / "result.json"
                plan_path.write_text(plan_text, encoding="utf-8")
                env = {
                    "TARGET_TOKEN": "fake-target-token",
                    "PR_NUMBER": "123",
                    "HEAD_SHA_PIN": HEAD,
                    "VERIFY_PR_RUN_URL": RUN_URL,
                    "GUARD_PASS": "",
                    "PENDING_STATUS_ID": "",
                    "PREPARE_STARTED_AT": "",
                    "VERIFY_REPO": VERIFY_REPO,
                }
                with mock.patch.object(vp, "GitHub", return_value=self.api), \
                        mock.patch.object(vp, "load_target", return_value=dict(MANIFEST)), \
                        mock.patch.dict(os.environ, env):
                    rc = vp.main(
                        ["report", "--plan", str(plan_path), "--result", str(result_path)]
                    )
                self.assertEqual(rc, 1)
                self.assertEqual(
                    self._harness_statuses(),
                    [(HEAD, "harness/verify", "failure", "verify-pr failed [infra]", RUN_URL)],
                )

    def test_cli_report_generic_failure_skips_status_for_foreign_pr(self) -> None:
        # Plan пуст (prepare упал на чужом PR): generic failure не должен
        # ставить статус на pin, который к нашему репо не относится.
        with tempfile.TemporaryDirectory() as tmp:
            plan_path = Path(tmp) / "plan.json"
            result_path = Path(tmp) / "result.json"
            plan_path.write_text("not json", encoding="utf-8")
            env = {
                "TARGET_TOKEN": "fake-target-token",
                "PR_NUMBER": "123",
                "HEAD_SHA_PIN": HEAD,
                "VERIFY_PR_RUN_URL": RUN_URL,
                "VERIFY_REPO": VERIFY_REPO,
            }
            self.api.get_pull_error = GitHubError(
                404, '{"message":"Not Found"}', "https://api.github.com/repos/x/pulls/12"
            )
            stderr = io.StringIO()
            with mock.patch.object(vp, "GitHub", return_value=self.api), \
                    mock.patch.object(vp, "load_target", return_value=dict(MANIFEST)), \
                    mock.patch.dict(os.environ, env), \
                    contextlib.redirect_stderr(stderr):
                rc = vp.main(
                    ["report", "--plan", str(plan_path), "--result", str(result_path)]
                )
        self.assertEqual(rc, 1)
        self.assertEqual(self._harness_statuses(), [])
        self.assertIn("does not exist in o/harness-core", stderr.getvalue())
        self.assertIn("no failure status posted", stderr.getvalue())
        self.assertIn("prepare did not produce a plan", stderr.getvalue())

    def test_cli_report_success_and_missing_result_failure(self) -> None:
        plan, result, record = self._full_ok()
        with tempfile.TemporaryDirectory() as tmp:
            plan_path = Path(tmp) / "plan.json"
            result_path = Path(tmp) / "result.json"
            plan_path.write_text(json.dumps(plan), encoding="utf-8")
            result_path.write_text(json.dumps(result), encoding="utf-8")
            env = {
                "TARGET_TOKEN": "fake-target-token",
                "VERIFY_REPO": VERIFY_REPO,
                "GUARD_PASS": "true",
                "PENDING_STATUS_ID": str(record["pending_status_id"]),
                "PREPARE_STARTED_AT": record["prepare_started_at"],
                "PR_NUMBER": "123",
                "HEAD_SHA_PIN": HEAD,
                "VERIFY_PR_RUN_URL": RUN_URL,
            }
            with mock.patch.object(vp, "GitHub", return_value=self.api), \
                    mock.patch.dict(os.environ, env):
                self.assertEqual(
                    vp.main(["report", "--plan", str(plan_path), "--result", str(result_path)]), 0
                )
            self.assertEqual(self._harness_statuses()[-1][2], "success")

            result_path.unlink()
            self.api.statuses.clear()
            self._seed_fresh_external(record)
            with mock.patch.object(vp, "GitHub", return_value=self.api), \
                    mock.patch.dict(os.environ, env):
                self.assertEqual(
                    vp.main(["report", "--plan", str(plan_path), "--result", str(result_path)]), 1
                )
            self.assertEqual(self._harness_statuses()[-1][2], "failure")
            self.assertNotIn("success", [s[2] for s in self._harness_statuses()])

    def test_producer_source_has_no_merge_push_labels_comments_or_force(self) -> None:
        source = (ROOT / "scripts" / "verify_pr.py").read_text(encoding="utf-8")
        for banned in ("merge_pull", "push_branch", "--force",
                       ".add_labels(", ".comment(", "download-artifact",
                       "upload-artifact"):
            self.assertNotIn(banned, source)
        self.assertFalse((ROOT / "publish" / "verify_pr.py").exists())


    # ---------------------------------------------------------- redaction stderr
    def test_run_guard_error_stderr_redacts_pattern_and_env_secrets(self) -> None:
        pattern_secret = "ghp_" + "Q" * 30
        env_secret = "env-secret-value-0123456789"

        def boom():
            raise HarnessError(f"clone failed {pattern_secret} MY_TOKEN={env_secret}")

        self.on_guard = boom
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {"MY_TOKEN": env_secret}), \
                contextlib.redirect_stderr(stderr):
            record = self._prepare_record()
        self.assertFalse(record["guard_pass"])
        output = stderr.getvalue()
        self.assertIn("guard failed: clone failed", output)
        self.assertIn("***", output)
        self.assertNotIn(pattern_secret, output)
        self.assertNotIn("ghp_", output)
        self.assertNotIn(env_secret, output)

    def test_check_phase_error_stderr_redacts_pattern_and_env_secrets(self) -> None:
        pattern_secret = "ghp_" + "R" * 30
        env_secret = "env-secret-value-0123456789"

        def boom():
            raise HarnessError(f"verify failed {pattern_secret} MY_TOKEN={env_secret}")

        self.on_verify = boom
        plan = self._prepare()
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {"MY_TOKEN": env_secret}), \
                contextlib.redirect_stderr(stderr):
            result = self._check(plan)
        self.assertFalse(result["ok"])
        output = stderr.getvalue()
        self.assertIn("check failed: verify failed", output)
        self.assertIn("***", output)
        self.assertNotIn(pattern_secret, output)
        self.assertNotIn("ghp_", output)
        self.assertNotIn(env_secret, output)

    def test_redaction_happens_before_truncation_boundary(self) -> None:
        pattern_secret = "ghp_" + "S" * 30
        # Секрет пересекает границу 500: truncate ДО redact оставил бы
        # недобитый "ghp_..." в выводе.
        message = "x" * 480 + " " + pattern_secret + " " + "y" * 600
        stderr = io.StringIO()
        with mock.patch.object(vp, "clone_target", side_effect=HarnessError(message)), \
                contextlib.redirect_stderr(stderr):
            self._prepare_record()
        output = stderr.getvalue()
        self.assertIn("***", output)
        self.assertNotIn("ghp_", output)
        self.assertIn("truncated", output)
        _ = stderr
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"TARGET_TOKEN": "fake-target-token"}
        ), mock.patch.object(
            vp, "prepare_phase", side_effect=HarnessError(message)
        ), contextlib.redirect_stderr(stderr):
            rc = vp._cmd_prepare(SimpleNamespace(
                pr=123, head_sha=HEAD, plan=str(Path(tmp) / "plan.json"),
            ))
        self.assertEqual(rc, 1)
        output = stderr.getvalue()
        self.assertIn("error: xxx", output)
        self.assertIn("***", output)
        self.assertNotIn("ghp_", output)
        self.assertIn("truncated", output)
        # Лимит 500 применяется ПОСЛЕ redaction: до "truncated" <= 500+prefix.
        body = output.split("\n... truncated", 1)[0]
        self.assertLessEqual(len(body), 520)

    def test_cli_prepare_check_report_error_stderr_redacts_secrets(self) -> None:
        pattern_secret = "ghp_" + "T" * 30
        env_secret = "env-secret-value-0123456789"
        with mock.patch.dict(os.environ, {"MY_TOKEN": env_secret}):
            # _cmd_prepare
            stderr = io.StringIO()
            with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
                os.environ, {"TARGET_TOKEN": "fake-target-token"}
            ), mock.patch.object(
                vp, "prepare_phase",
                side_effect=HarnessError(f"prepare boom {pattern_secret} {env_secret}"),
            ), contextlib.redirect_stderr(stderr):
                rc = vp._cmd_prepare(SimpleNamespace(
                    pr=123, head_sha=HEAD, plan=str(Path(tmp) / "plan.json"),
                ))
            self.assertEqual(rc, 1)
            output = stderr.getvalue()
            self.assertIn("error: prepare boom", output)
            self.assertIn("***", output)
            self.assertNotIn("ghp_", output)
            self.assertNotIn(env_secret, output)

            # _cmd_check
            plan = self._prepare()
            stderr = io.StringIO()
            with tempfile.TemporaryDirectory() as tmp:
                plan_path = Path(tmp) / "plan.json"
                result_path = Path(tmp) / "result.json"
                plan_path.write_text(json.dumps(plan), encoding="utf-8")
                with mock.patch.object(
                    vp, "check_phase",
                    side_effect=HarnessError(f"check boom {pattern_secret} {env_secret}"),
                ), mock.patch.object(vp, "_manifest_for", return_value=dict(MANIFEST)), \
                        contextlib.redirect_stderr(stderr):
                    rc = vp._cmd_check(SimpleNamespace(
                        plan=str(plan_path), result=str(result_path),
                    ))
            self.assertEqual(rc, 1)
            output = stderr.getvalue()
            self.assertIn("error: check boom", output)
            self.assertIn("***", output)
            self.assertNotIn("ghp_", output)
            self.assertNotIn(env_secret, output)

            # _cmd_report
            stderr = io.StringIO()
            with tempfile.TemporaryDirectory() as tmp:
                plan_path = Path(tmp) / "plan.json"
                result_path = Path(tmp) / "result.json"
                plan_path.write_text(json.dumps(plan), encoding="utf-8")
                result_path.write_text(json.dumps({
                    "schema": vp.RESULT_SCHEMA, "repo": REPO, "pr": 123,
                    "head_sha": HEAD, "base_sha": BASE_SHA, "checks": [], "ok": False,
                }), encoding="utf-8")
                with mock.patch.object(vp, "GitHub", return_value=self.api), \
                        mock.patch.dict(os.environ, {"TARGET_TOKEN": "fake-target-token"}), \
                        mock.patch.object(
                            vp, "report_phase",
                            side_effect=HarnessError(
                                f"report boom {pattern_secret} {env_secret}"
                            ),
                        ), contextlib.redirect_stderr(stderr):
                    rc = vp._cmd_report(SimpleNamespace(
                        plan=str(plan_path), result=str(result_path),
                    ))
            self.assertEqual(rc, 1)
            output = stderr.getvalue()
            self.assertIn("error: report boom", output)
            self.assertIn("***", output)
            self.assertNotIn("ghp_", output)
            self.assertNotIn(env_secret, output)

    def test_plain_error_messages_are_byte_identical(self) -> None:
        stderr = io.StringIO()
        with mock.patch.object(vp, "clone_target", side_effect=HarnessError("plain boom")), \
                contextlib.redirect_stderr(stderr):
            record = self._prepare_record()
        self.assertFalse(record["guard_pass"])
        self.assertEqual(stderr.getvalue(), "[verify-pr] guard failed: plain boom\n")

        stderr = io.StringIO()
        plan = self._prepare()
        with mock.patch.object(vp, "clone_target", side_effect=HarnessError("plain boom")), \
                contextlib.redirect_stderr(stderr):
            result = self._check(plan)
        self.assertFalse(result["ok"])
        self.assertEqual(stderr.getvalue(), "[verify-pr] check failed: plain boom\n")

        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"TARGET_TOKEN": "fake-target-token"}
        ), mock.patch.object(
            vp, "prepare_phase", side_effect=HarnessError("plain boom")
        ), contextlib.redirect_stderr(stderr):
            rc = vp._cmd_prepare(SimpleNamespace(
                pr=123, head_sha=HEAD, plan=str(Path(tmp) / "plan.json"),
            ))
        self.assertEqual(rc, 1)
        self.assertEqual(stderr.getvalue(), "error: plain boom\n")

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
    """Трёхjobная топология v3: prepare / check (no write tokens) / report."""

    def setUp(self) -> None:
        self.text = (ROOT / ".github" / "workflows" / "verify-pr.yml").read_text(
            encoding="utf-8"
        )
        self.publish_text = (ROOT / ".github" / "workflows" / "publish.yml").read_text(
            encoding="utf-8"
        )
        self.data = yaml.safe_load(self.text)
        self.jobs = self.data["jobs"]

    def _steps(self, job: str) -> list[dict]:
        return self.jobs[job]["steps"]

    def _by_id(self, job: str) -> dict[str, dict]:
        return {s.get("id"): s for s in self._steps(job) if s.get("id")}

    def _needs(self, job: str) -> list[str]:
        needs = self.jobs[job].get("needs") or []
        return [needs] if isinstance(needs, str) else list(needs)

    @staticmethod
    def _token_permissions(step: dict) -> dict[str, str]:
        return {
            key.removeprefix("permission-"): value
            for key, value in step["with"].items()
            if key.startswith("permission-")
        }

    def test_only_workflow_dispatch_trigger_and_exact_inputs(self) -> None:
        triggers = self.data.get("on", self.data.get(True))
        self.assertEqual(list(triggers), ["workflow_dispatch"])
        inputs = triggers["workflow_dispatch"]["inputs"]
        self.assertEqual(set(inputs), {"pr", "head_sha"})
        self.assertTrue(inputs["pr"]["required"])
        self.assertTrue(inputs["head_sha"]["required"])

    def test_three_jobs_topology_outputs_and_gates(self) -> None:
        self.assertEqual(set(self.jobs), {"prepare", "check", "report"})
        self.assertEqual(self._needs("prepare"), [])
        self.assertEqual(self._needs("check"), ["prepare"])
        self.assertEqual(self._needs("report"), ["prepare", "check"])

        prepare = self.jobs["prepare"]
        self.assertEqual(prepare["if"], "${{ github.ref == 'refs/heads/main' }}")
        self.assertEqual(
            set(prepare["outputs"]),
            {"guard_pass", "head_sha", "base_sha", "pending_status_id",
             "prepare_started_at", "already_verified", "producer_deferred",
             "plan_json"},
        )
        for key in prepare["outputs"]:
            self.assertEqual(prepare["outputs"][key], f"${{{{ steps.prepare.outputs.{key} }}}}")

        check_if = self.jobs["check"]["if"]
        self.assertIn("github.ref == 'refs/heads/main'", check_if)
        self.assertIn("needs.prepare.outputs.guard_pass == 'true'", check_if)
        # Идемпотентный no-op prepare не гоняет check по уже успешному SHA.
        self.assertIn("needs.prepare.outputs.already_verified != 'true'", check_if)

        report_if = self.jobs["report"]["if"]
        self.assertIn("always()", report_if)
        self.assertIn("needs.prepare.result != 'cancelled'", report_if)
        self.assertIn("needs.prepare.result != 'skipped'", report_if)
        self.assertIn("github.ref == 'refs/heads/main'", report_if)
        # No-op prepare не перезаписывает уже стоящий success новым вердиктом.
        self.assertIn("needs.prepare.outputs.already_verified != 'true'", report_if)
        # Non-terminal deferred prepare (кап попыток) не должен превращаться
        # report'ом в новый failure-статус.
        self.assertIn("needs.prepare.outputs.producer_deferred != 'true'", report_if)
        # Report не требует success prepare: упавший prepare тоже даёт
        # ему работу (generic failure), иначе fail-open.
        self.assertNotIn("needs.prepare.result == 'success'", report_if)

    def test_top_permissions_concurrency_and_fresh_main_checkouts(self) -> None:
        self.assertEqual(
            self.data["permissions"],
            {"contents": "read", "pull-requests": "read"},
        )
        self.assertEqual(
            self.data["concurrency"],
            {"group": "core-verify-pr-${{ inputs.pr }}", "cancel-in-progress": False},
        )
        for job in ("prepare", "check", "report"):
            checkout = self._steps(job)[0]
            self.assertTrue(
                str(checkout.get("uses", "")).startswith("actions/checkout@")
            )
            self.assertEqual(checkout["with"]["ref"], "main")
            self.assertEqual(checkout["with"]["persist-credentials"], False)

    def test_prepare_tokens_minimal_and_gitleaks_before_prepare(self) -> None:
        by_id = self._by_id("prepare")
        steps = self._steps("prepare")
        status = by_id["status-token"]
        self.assertTrue(
            str(status.get("uses", "")).startswith(
                "actions/create-github-app-token@"
            )
        )
        self.assertEqual(status["with"]["repositories"], "${{ steps.target.outputs.name }}")
        self.assertEqual(
            self._token_permissions(status),
            {"contents": "read", "pull-requests": "read", "statuses": "write"},
        )
        verify = by_id["verify-token"]
        self.assertEqual(verify["with"]["repositories"], "${{ steps.verify.outputs.name }}")
        self.assertEqual(self._token_permissions(verify), {"contents": "write"})
        self.assertEqual(verify.get("if"), "${{ vars.HARNESS_VERIFY_REPO != '' }}")

        prepare = by_id["prepare"]
        self.assertEqual(prepare["env"]["TARGET_TOKEN"], "${{ steps.status-token.outputs.token }}")
        self.assertEqual(prepare["env"]["VERIFY_TOKEN"], "${{ steps.verify-token.outputs.token }}")
        self.assertEqual(prepare["env"]["VERIFY_REPO"], "${{ vars.HARNESS_VERIFY_REPO }}")
        self.assertEqual(prepare["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertEqual(prepare["env"]["PR_NUMBER"], "${{ inputs.pr }}")
        self.assertEqual(prepare["env"]["HEAD_SHA_PIN"], "${{ inputs.head_sha }}")
        self.assertIn("python scripts/verify_pr.py prepare", prepare["run"])

        gitleaks_step = next(s for s in steps if s.get("name") == "Install gitleaks")
        self.assertLess(steps.index(gitleaks_step), steps.index(prepare))
        self.assertLess(steps.index(by_id["verify-token"]), steps.index(prepare))
        self.assertNotIn("env", gitleaks_step)

    def test_prepare_attempt_cap_is_declarative_env(self) -> None:
        # Кап попыток приходит только из vars (значения в workflow нет);
        # пусто/мусор = прежнее поведение без капа. Окно cooldown'а -- тоже
        # декларативно из vars, без значения в коде (симметрично manage).
        prepare = self._by_id("prepare")["prepare"]
        self.assertEqual(
            prepare["env"]["HARNESS_MAX_PRODUCER_ATTEMPTS"],
            "${{ vars.HARNESS_MAX_PRODUCER_ATTEMPTS }}",
        )
        self.assertEqual(
            prepare["env"]["HARNESS_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES"],
            "${{ vars.HARNESS_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES }}",
        )
        report = self._by_id("report")["report"]
        self.assertEqual(
            report["env"]["PRODUCER_DEFERRED"],
            "${{ needs.prepare.outputs.producer_deferred }}",
        )

    def test_check_job_has_no_write_tokens_anywhere(self) -> None:
        steps = self._steps("check")
        for step in steps:
            self.assertFalse(
                str(step.get("uses", "")).startswith(
                    "actions/create-github-app-token@"
                ),
                step.get("name"),
            )
            env_text = json.dumps(step.get("env") or {})
            self.assertNotIn("status-token", env_text, step.get("name"))
            self.assertNotIn("verify-token", env_text, step.get("name"))
            self.assertNotIn("TARGET_TOKEN", env_text, step.get("name"))
            self.assertNotIn("VERIFY_TOKEN", env_text, step.get("name"))
            self.assertNotIn("secrets.APP", json.dumps(step))

        by_id = self._by_id("check")
        check = by_id["check"]
        self.assertTrue(check["continue-on-error"])
        self.assertEqual(check["timeout-minutes"], 45)
        self.assertEqual(set(check["env"]), {"GH_TOKEN", "PLAN_PATH", "RESULT_PATH"})
        self.assertEqual(check["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertIn("python scripts/verify_pr.py check", check["run"])
        self.assertIn('--plan "$PLAN_PATH"', check["run"])
        self.assertIn('--result "$RESULT_PATH"', check["run"])

        # Plan — из outputs prepare, до check-шага.
        write_plan = next(
            s for s in steps if s.get("name") == "Write plan from prepare outputs"
        )
        self.assertEqual(
            write_plan["env"]["PLAN_JSON"], "${{ needs.prepare.outputs.plan_json }}"
        )

        # Advisory result уходит в artifact того же run.
        upload = by_id.get("upload-result") or next(
            s
            for s in steps
            if str(s.get("uses", "")).startswith("actions/upload-artifact@")
        )
        self.assertLess(steps.index(check), steps.index(upload))
        self.assertEqual(upload["with"]["name"], "verify-pr-result")
        self.assertIn("verify-pr-result.json", upload["with"]["path"])
        self.assertIn("always()", upload.get("if", ""))

    def test_report_job_downloads_strict_artifact_and_uses_prepare_outputs(self) -> None:
        steps = self._steps("report")
        by_id = self._by_id("report")

        download = next(
            s
            for s in steps
            if str(s.get("uses", "")).startswith("actions/download-artifact@")
        )
        self.assertEqual(download["with"]["name"], "verify-pr-result")
        self.assertTrue(download.get("continue-on-error"))

        status = by_id["status-token"]
        self.assertEqual(
            self._token_permissions(status),
            {"contents": "read", "pull-requests": "read", "statuses": "write"},
        )
        # Dispatch verify-ref в report нет: verify-токен не минтится и не
        # передаётся. Второй App-токен — wake-токен на manage-репо: только
        # contents: write (repository_dispatch), без statuses и прочих прав.
        self.assertNotIn("verify-token", by_id)
        for step in steps:
            if str(step.get("uses", "")).startswith(
                "actions/create-github-app-token@"
            ):
                permissions = self._token_permissions(step)
                if step is status:
                    self.assertEqual(permissions.get("statuses"), "write")
                else:
                    self.assertEqual(permissions, {"contents": "write"})

        report = by_id["report"]
        self.assertNotIn("continue-on-error", report)
        env = report["env"]
        self.assertEqual(env["TARGET_TOKEN"], "${{ steps.status-token.outputs.token }}")
        self.assertEqual(env["VERIFY_REPO"], "${{ vars.HARNESS_VERIFY_REPO }}")
        self.assertEqual(env["GUARD_PASS"], "${{ needs.prepare.outputs.guard_pass }}")
        self.assertEqual(
            env["PENDING_STATUS_ID"], "${{ needs.prepare.outputs.pending_status_id }}"
        )
        self.assertEqual(
            env["PREPARE_STARTED_AT"], "${{ needs.prepare.outputs.prepare_started_at }}"
        )
        self.assertEqual(env["PR_NUMBER"], "${{ inputs.pr }}")
        self.assertEqual(env["HEAD_SHA_PIN"], "${{ inputs.head_sha }}")
        self.assertNotIn("VERIFY_TOKEN", env)
        self.assertIn("python scripts/verify_pr.py report", report["run"])
        # Порядок: download ДО report-шага.
        self.assertLess(steps.index(download), steps.index(report))

    def test_report_skips_artifact_download_when_check_skipped_and_explains(self) -> None:
        steps = self._steps("report")
        download = next(
            s
            for s in steps
            if str(s.get("uses", "")).startswith("actions/download-artifact@")
        )
        self.assertEqual(download.get("if"), "${{ needs.check.result != 'skipped' }}")
        explain = next(s for s in steps if s.get("name") == "Explain missing advisory result")
        self.assertEqual(explain.get("if"), "${{ needs.check.result == 'skipped' }}")
        self.assertIn("verify-pr-result", explain["run"])
        self.assertIn("skipped", explain["run"])

    def test_report_does_not_write_empty_plan(self) -> None:
        write_plan = next(
            s for s in self._steps("report")
            if s.get("name") == "Write plan from prepare outputs"
        )
        self.assertIn('[ -z "$PLAN_JSON" ]', write_plan["run"])
        self.assertIn("rm -f", write_plan["run"])

    def test_check_artifact_is_required_not_silently_missing(self) -> None:
        upload = next(
            s
            for s in self._steps("check")
            if str(s.get("uses", "")).startswith("actions/upload-artifact@")
        )
        self.assertEqual(upload["with"]["if-no-files-found"], "error")

    def test_gitleaks_pinned_same_version_as_publish(self) -> None:
        pattern = re.compile(r"gitleaks/releases/download/(v[\d.]+)/gitleaks_([\d.]+)_linux_x64\.tar\.gz")
        mine = pattern.search(self.text)
        published = pattern.search(self.publish_text)
        self.assertIsNotNone(mine)
        self.assertIsNotNone(published)
        self.assertEqual(mine.groups(), published.groups())

    def test_inputs_only_through_env(self) -> None:
        bad = re.compile(r"\$\{\{\s*(inputs\.|github\.event\.inputs\.)")
        for job in ("prepare", "check", "report"):
            for step in self._steps(job):
                run = step.get("run")
                if isinstance(run, str):
                    self.assertIsNone(bad.search(run), f"{job}:{step.get('name')}")

    def test_workflow_has_no_merge_labels_comments_force_or_issue_mutations(self) -> None:
        for banned in ("merge_pull", "force_merge", "--force", "add_labels",
                       "remove_label", "issues/", ".comment("):
            self.assertNotIn(banned, self.text)
        # Artifact — разрешённый канал advisory result между job одного run.
        self.assertIn("actions/upload-artifact@", self.text)
        self.assertIn("actions/download-artifact@", self.text)


if __name__ == "__main__":
    unittest.main()
