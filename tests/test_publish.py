from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from publish.apply import apply_patch, commit_all, has_staged_changes, take_state
from publish.pr import find_open_pr, pr_body, wait_for_checks
from publish.prepare import load_meta, load_patch, validate_meta
from publish.run import external_verify_enabled, post_state
from scripts.health import heartbeat
from scripts.common import (
    HarnessError,
    PROGRESS_MARKER,
    parse_state_comment,
    previous_run_snapshot,
    state_comment,
    render_prompt,
    state_comment,
    render_progress,
)


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        text=True,
        capture_output=True,
        check=True,
    )


class PublishTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.name", "test")
        git(self.repo, "config", "user.email", "test@local")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_apply_and_commit(self) -> None:
        (self.repo / "README.md").write_text("changed\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        diff = git(self.repo, "diff", "--cached", "--binary").stdout
        git(self.repo, "reset", "--hard", "HEAD")
        patch = Path(self.tmp.name) / "patch.diff"
        patch.write_text(diff, encoding="utf-8")

        apply_patch(self.repo, patch)
        sha = commit_all(self.repo, "harness: test")
        self.assertEqual(len(sha), 40)
        self.assertEqual((self.repo / "README.md").read_text(encoding="utf-8"), "changed\n")

    def test_empty_patch_rejected(self) -> None:
        patch = Path(self.tmp.name) / "empty.diff"
        patch.write_text("", encoding="utf-8")
        with self.assertRaises(HarnessError):
            apply_patch(self.repo, patch)

    def test_meta_validation(self) -> None:
        artifact = Path(self.tmp.name) / "artifact"
        artifact.mkdir()
        meta = {
            "status": "success",
            "target": "sandbox",
            "issue": 7,
            "base_sha": "a" * 40,
            "route": "glm-5.3-flash-cloudflare",
        }
        (artifact / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        (artifact / "patch.diff").write_text("diff\n", encoding="utf-8")
        loaded = load_meta(artifact)
        validate_meta(loaded, target="sandbox", issue=7)
        self.assertEqual(load_patch(artifact).name, "patch.diff")

        with self.assertRaises(HarnessError):
            validate_meta(loaded, target="core", issue=7)
        with self.assertRaises(HarnessError):
            validate_meta({**loaded, "status": "failed"}, target="sandbox", issue=7)
        (artifact / "meta.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(HarnessError):
            load_meta(artifact)

    def test_render_prompt(self) -> None:
        text = render_prompt("{{TITLE}}\n{{BODY}}", {"TITLE": "t", "BODY": "b"})
        self.assertEqual(text, "t\nb")

    def test_external_verify_enabled_needs_all_inputs(self) -> None:
        from publish.run import external_verify_config

        manifest = {"require_external_verify": True}
        with mock.patch.dict(os.environ, {}, clear=True):
            # Fail-closed: required external без конфига — ошибка, не skip.
            with self.assertRaises(HarnessError):
                external_verify_enabled(manifest)
            with self.assertRaises(HarnessError):
                external_verify_config(manifest)
        with mock.patch.dict(
            os.environ,
            {"VERIFY_REPO": "o/verify", "VERIFY_TOKEN": "t"},
            clear=True,
        ):
            self.assertTrue(external_verify_enabled(manifest))
            self.assertEqual(external_verify_config(manifest), (True, "ожидаем external/verify"))
            self.assertFalse(external_verify_enabled({"require_external_verify": False}))
            self.assertEqual(
                external_verify_config({"require_external_verify": False}),
                (False, "выключена манифестом"),
            )

    def test_health_heartbeat_refreshes_running_agent(self) -> None:
        api = mock.Mock()
        body = render_progress({"agent": {"state": "running", "detail": "old", "url": "u"}})
        api.issue_comments.return_value = [
            {"id": 7, "body": body, "user": {"login": "free-autonomy-harness-bot[bot]"}}
        ]
        heartbeat(
            api,
            "o/r",
            [{"number": 9, "updated_at": "2026-11-30T15:00:00Z"}],
        )
        updated = api.update_comment.call_args.args[2]
        self.assertIn("агент выполняется", updated)
        self.assertIn("мин", updated)
        self.assertIn("\"url\": \"u\"", updated)

    def test_resume_requeues_failed_as_continue_when_state_unfinished(self) -> None:
        from scripts import resume

        api = mock.Mock()
        api.list_issues.side_effect = lambda repo, labels: (
            [{"number": 9, "labels": [{"name": "harness:failed"}]}]
            if labels == "harness:failed"
            else []
        )
        api.issue_comments.return_value = [
            {
                "user": {"login": "free-autonomy-harness-bot[bot]"},
                "body": state_comment(
                    {"iteration": 2, "finished": False, "plan": ["step"]}
                ),
            }
        ]
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True),
            mock.patch.object(resume, "GitHub", return_value=api),
        ):
            resume.main()
        api.add_labels.assert_called_once_with("o/r", 9, ["harness:continue"])

    def test_resume_clears_pause_and_dry_run(self) -> None:
        from scripts import resume

        api = mock.Mock()
        api.list_issues.return_value = []
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True),
            mock.patch.object(resume, "GitHub", return_value=api),
        ):
            resume.main()
        names = [call.args[1] for call in api.set_variable.call_args_list]
        self.assertIn("HARNESS_PAUSED", names)
        self.assertIn("HARNESS_FAILURES", names)
        self.assertIn("HARNESS_DRY_RUN", names)

    def test_previous_run_is_rendered_inside_live_progress(self) -> None:
        previous = {
            "agent": {
                "state": "done",
                "detail": "route=x",
                "url": "https://github.com/o/r/actions/runs/123",
            },
            "patch": {"state": "failed", "detail": "guard failed: allow-deps"},
            "verify": {"state": "pending"},
        }
        snapshot = previous_run_snapshot(previous)
        self.assertNotIn("verify", snapshot)
        body = render_progress(
            {
                **snapshot,
                "agent": {"state": "running", "detail": "current run"},
                "previous_run": snapshot,
            }
        )
        self.assertIn("<details><summary>Предыдущий прогон", body)
        self.assertIn("allow-deps", body)
        self.assertIn("actions/runs/123", body)
        self.assertIn("current run", body)
        self.assertNotIn("журнал прогонов", body)

    def test_wait_for_checks_fails_fast_on_bad_status(self) -> None:
        api = mock.Mock()
        api.combined_status.return_value = {
            "statuses": [{"context": "harness/verify", "state": "failure"}]
        }
        api.check_runs.return_value = []
        with mock.patch("publish.pr.time.sleep") as sleep:
            ok, message = wait_for_checks(
                api, "org/repo", "abc", require_native_ci=False
            )
        self.assertFalse(ok)
        self.assertIn("harness/verify", message)
        sleep.assert_not_called()

    def test_wait_for_checks_requires_external_status(self) -> None:
        api = mock.Mock()
        api.combined_status.return_value = {
            "statuses": [{"context": "harness/verify", "state": "success"}]
        }
        api.check_runs.return_value = []
        with mock.patch("publish.pr.time.sleep"):
            ok, message = wait_for_checks(
                api,
                "org/repo",
                "abc",
                require_native_ci=False,
                require_external=True,
                timeout=0.01,
            )
        self.assertFalse(ok)
        self.assertIn("external/verify", message)

    def test_wait_for_checks_ignores_stale_external_success(self) -> None:
        """Retry того же SHA: старый external success не должен закрывать merge."""
        api = mock.Mock()
        api.combined_status.return_value = {
            "statuses": [
                {"context": "harness/verify", "state": "success"},
                {
                    "context": "external/verify",
                    "state": "success",
                    "created_at": "2026-12-05T11:58:25Z",
                },
            ]
        }
        api.check_runs.return_value = []
        with mock.patch("publish.pr.time.sleep"):
            ok, message = wait_for_checks(
                api,
                "org/repo",
                "abc",
                require_native_ci=False,
                require_external=True,
                external_since="2026-12-05T12:00:58Z",
                timeout=0.01,
            )
        self.assertFalse(ok)
        self.assertIn("external/verify", message)

    def test_wait_for_checks_accepts_fresh_external_success(self) -> None:
        api = mock.Mock()
        api.combined_status.return_value = {
            "statuses": [
                {"context": "harness/verify", "state": "success"},
                {
                    "context": "external/verify",
                    "state": "success",
                    "created_at": "2026-12-05T12:01:37Z",
                },
            ]
        }
        api.check_runs.return_value = []
        ok, message = wait_for_checks(
            api,
            "org/repo",
            "abc",
            require_native_ci=False,
            require_external=True,
            external_since="2026-12-05T12:00:58Z",
        )
        self.assertTrue(ok, message)

    def test_wait_for_checks_stale_external_equal_timestamp_is_ignored(self) -> None:
        """created_at == external_since — это старый статус (<=), не новый."""
        api = mock.Mock()
        api.combined_status.return_value = {
            "statuses": [
                {"context": "harness/verify", "state": "success"},
                {
                    "context": "external/verify",
                    "state": "success",
                    "created_at": "2026-12-05T12:00:58Z",
                },
            ]
        }
        api.check_runs.return_value = []
        with mock.patch("publish.pr.time.sleep"):
            ok, message = wait_for_checks(
                api,
                "org/repo",
                "abc",
                require_native_ci=False,
                require_external=True,
                external_since="2026-12-05T12:00:58Z",
                timeout=0.01,
            )
        self.assertFalse(ok)
        self.assertIn("external/verify", message)

    def test_wait_for_checks_ignores_external_failure_when_not_expected(self) -> None:
        api = mock.Mock()
        api.combined_status.return_value = {
            "statuses": [
                {"context": "harness/verify", "state": "success"},
                {"context": "external/verify", "state": "failure"},
            ]
        }
        api.check_runs.return_value = []
        ok, message = wait_for_checks(api, "org/repo", "abc", require_native_ci=False)
        self.assertTrue(ok, message)

    def test_wait_for_checks_ignores_old_native_failure_after_retry(self) -> None:
        """Retry того же SHA: старый failed run не валит новый успешный."""
        api = mock.Mock()
        api.combined_status.return_value = {
            "statuses": [{"context": "harness/verify", "state": "success"}]
        }
        api.check_runs.return_value = [
            {
                "id": 1,
                "name": "unit",
                "status": "completed",
                "conclusion": "failure",
                "started_at": "2026-12-05T11:00:00Z",
            },
            {
                "id": 2,
                "name": "unit",
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-12-05T12:00:00Z",
            },
        ]
        ok, message = wait_for_checks(api, "org/repo", "abc", require_native_ci=True)
        self.assertTrue(ok, message)

    def test_wait_for_checks_latest_native_run_wins_even_if_failed(self) -> None:
        api = mock.Mock()
        api.combined_status.return_value = {
            "statuses": [{"context": "harness/verify", "state": "success"}]
        }
        api.check_runs.return_value = [
            {
                "id": 1,
                "name": "unit",
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-12-05T11:00:00Z",
            },
            {
                "id": 2,
                "name": "unit",
                "status": "completed",
                "conclusion": "failure",
                "started_at": "2026-12-05T12:00:00Z",
            },
        ]
        ok, message = wait_for_checks(api, "org/repo", "abc", require_native_ci=True)
        self.assertFalse(ok)
        self.assertIn("unit", message)

    def test_find_open_pr_reuses_same_head_and_base(self) -> None:
        api = mock.Mock()
        api.list_pulls.return_value = [
            {"number": 1, "head": {"ref": "harness/issue-2-999"}, "base": {"ref": "main"}},
            {"number": 7, "head": {"ref": "harness/issue-1-123"}, "base": {"ref": "main"}},
        ]
        pr = find_open_pr(
            api, "org/harness-sandbox", head="harness/issue-1-123", base="main"
        )
        self.assertIsNotNone(pr)
        self.assertEqual(pr["number"], 7)
        api.list_pulls.assert_called_once_with(
            "org/harness-sandbox", state="open", base="main"
        )

    def test_state_marker_roundtrip(self) -> None:
        state = {"iteration": 2, "finished": False, "plan": ["a", "b"]}
        parsed = parse_state_comment(state_comment(state))
        self.assertEqual(parsed, state)
        self.assertIsNone(parse_state_comment("обычный комментарий"))

    def test_validate_meta_accepts_partial_with_files(self) -> None:
        meta = {
            "target": "sandbox",
            "issue": 13,
            "status": "partial",
            "base_sha": "a" * 40,
            "files": ["api/chat.ts"],
        }
        validate_meta(meta, target="sandbox", issue=13)

    def test_validate_meta_rejects_partial_without_files(self) -> None:
        meta = {
            "target": "sandbox",
            "issue": 13,
            "status": "partial",
            "base_sha": "a" * 40,
        }
        with self.assertRaises(HarnessError):
            validate_meta(meta, target="sandbox", issue=13)

    def test_validate_meta_still_rejects_failed(self) -> None:
        meta = {
            "target": "sandbox",
            "issue": 13,
            "status": "failed",
            "base_sha": "a" * 40,
        }
        with self.assertRaises(HarnessError):
            validate_meta(meta, target="sandbox", issue=13)

    def test_pr_body_marks_partial_result(self) -> None:
        body = pr_body(
            issue_repo="org/harness-core",
            issue=13,
            target="sandbox",
            route="mistral-large-4-nvidia",
            model="mistralai/mistral-large-4-1t-a52b",
            attempts=2,
            base_sha="a" * 40,
            head="b" * 40,
            partial=True,
        )
        self.assertIn("partial", body)
        self.assertIn("не мержится автоматически", body)
        plain = pr_body(
            issue_repo="org/harness-core",
            issue=13,
            target="sandbox",
            route="r",
            model="m",
            attempts=1,
            base_sha="a" * 40,
        )
        self.assertNotIn("partial", plain)

    def test_progress_render_shows_current_stage(self) -> None:
        text = render_progress(
            {
                "queued": {"state": "done"},
                "dispatch": {"state": "done"},
                "agent": {"state": "running", "detail": "route=nemotron"},
            }
        )
        self.assertIn(PROGRESS_MARKER, text)
        self.assertIn("Агент и модель", text)
        self.assertIn("route=nemotron", text)
        self.assertIn("Pull request", text)

    def test_post_state_upserts_and_shows_plan(self) -> None:
        core = mock.Mock()
        core.issue_comments.return_value = []
        state = {"iteration": 1, "finished": True, "plan": ["a", "b"], "pr": "old"}
        post_state(core, "org/harness-core", 3, state, 2, pr_url="new")

        args, _ = core.comment.call_args
        self.assertEqual(args[:2], ("org/harness-core", 3))
        body = args[2]
        self.assertIn("1. a", body)
        self.assertIn("2. b", body)
        posted = parse_state_comment(body)
        self.assertEqual(posted["iteration"], 2)
        self.assertTrue(posted["finished"])
        self.assertEqual(posted["verify"], "ok")
        self.assertEqual(posted["pr"], "new")

        # Повторный вызов обновляет тот же комментарий, а не создаёт новый.
        core.issue_comments.return_value = [
            {
                "id": 55,
                "user": {"login": "free-autonomy-harness-bot[bot]"},
                "body": body,
            }
        ]
        post_state(core, "org/harness-core", 3, state, 2, pr_url="new")
        core.update_comment.assert_called_once()
        self.assertEqual(core.comment.call_count, 1)

    def test_post_state_preserves_failures_counter(self) -> None:
        """post_state не должен затирать failures: иначе increment_failure
        всегда читает 1 и harness:blocked не наступает."""
        bot = "free-autonomy-harness-bot[bot]"
        core = mock.Mock()
        core.issue_comments.return_value = [
            {
                "id": 55,
                "user": {"login": bot},
                "body": state_comment({"iteration": 1, "finished": False, "failures": 2}),
            }
        ]
        with mock.patch.dict(os.environ, {"HARNESS_BOT_LOGIN": bot}, clear=False):
            post_state(
                core, "org/harness-core", 3,
                {"iteration": 2, "finished": False}, 2,
            )
        updated = core.update_comment.call_args.args[2]
        self.assertEqual(parse_state_comment(updated)["failures"], 2)

    def test_has_staged_changes(self) -> None:
        self.assertFalse(has_staged_changes(self.repo))
        (self.repo / "NEW.md").write_text("new\n", encoding="utf-8")
        git(self.repo, "add", "NEW.md")
        self.assertTrue(has_staged_changes(self.repo))

    def test_take_state_removes_file_from_patch(self) -> None:
        (self.repo / "README.md").write_text("changed\n", encoding="utf-8")
        (self.repo / "harness-state.json").write_text(
            '{"iteration": 1, "finished": false, "plan": ["a"]}\n', encoding="utf-8"
        )
        git(self.repo, "add", "-A")
        diff = git(self.repo, "diff", "--cached", "--binary").stdout
        git(self.repo, "reset", "--hard", "HEAD")
        patch = Path(self.tmp.name) / "with-state.diff"
        patch.write_text(diff, encoding="utf-8")

        apply_patch(self.repo, patch)
        state = take_state(self.repo)
        self.assertIsNotNone(state)
        self.assertEqual(state["iteration"], 1)
        self.assertFalse((self.repo / "harness-state.json").exists())
        status = git(self.repo, "status", "--porcelain").stdout
        self.assertIn("README.md", status)
        self.assertNotIn("harness-state.json", status)

    def test_find_open_pr_ignores_other_base(self) -> None:
        api = mock.Mock()
        api.list_pulls.return_value = [
            {"number": 3, "head": {"ref": "harness/issue-1-123"}, "base": {"ref": "dev"}},
        ]
        self.assertIsNone(
            find_open_pr(api, "org/repo", head="harness/issue-1-123", base="main")
        )


if __name__ == "__main__":
    unittest.main()


class DryRunLabelsTest(unittest.TestCase):
    """Dry-run publish: PR создан — terminal-failed больше не описывает задачу.

    Живой факт 2026-12-07: issues 18–23 после повторного publish остались
    с harness:failed рядом с harness:dry-run.
    """

    def test_dry_run_labels_add_dry_run_remove_active_and_failed(self) -> None:
        calls: list[tuple[str, int, str]] = []

        class FakeCore:
            def add_labels(self, repo: str, number: int, names: list[str]) -> None:
                for name in names:
                    calls.append(("add", number, name))

            def remove_label(self, repo: str, number: int, name: str) -> None:
                calls.append(("remove", number, name))

        from publish.run import apply_dry_run_labels

        apply_dry_run_labels(FakeCore(), "o/core", 18)
        self.assertIn(("add", 18, "harness:dry-run"), calls)
        self.assertIn(("remove", 18, "harness:active"), calls)
        self.assertIn(("remove", 18, "harness:failed"), calls)
