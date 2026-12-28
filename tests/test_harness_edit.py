from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from urllib.parse import quote  # noqa: E402

from scripts.common import HarnessError  # noqa: E402
from scripts.harness_edit import (  # noqa: E402
    COMPONENT_FILES,
    PR_LABEL,
    _run_git,
    build_pr_payload,
    run_edit,
    validate_patch_text,
)


class FakeGitHub:
    def __init__(self) -> None:
        self.labels: list[tuple[str, str]] = []
        self.created: list[dict[str, Any]] = []
        self.pr_labels: list[tuple[int, list[str]]] = []

    def ensure_label(self, repo: str, name: str, **kwargs: Any) -> None:
        self.labels.append((repo, name))

    def create_pull(
        self, repo: str, title: str, head: str, base: str, body: str
    ) -> dict[str, Any]:
        self.created.append(
            {
                "repo": repo,
                "title": title,
                "head": head,
                "base": base,
                "body": body,
            }
        )
        return {"number": 7, "html_url": "https://example.invalid/fah-work/pull/7"}

    def add_labels(self, repo: str, number: int, names: list[str]) -> None:
        self.pr_labels.append((number, names))


class HarnessEditTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.work = root / "work"
        self.remote = root / "remote.git"
        self.work.mkdir()
        self._git(self.work, ["init", "-q"])
        self._git(root, ["init", "-q", "--bare", str(self.remote)])
        self._git(self.work, ["checkout", "-q", "-b", "main"])
        self._git(self.work, ["config", "user.name", "test"])
        self._git(self.work, ["config", "user.email", "test@example.invalid"])

        (self.work / "scripts").mkdir(parents=True)
        (self.work / "memory").mkdir(parents=True)
        (self.work / ".github" / "workflows").mkdir(parents=True)
        (self.work / "scripts" / "prompt.md").write_text(
            "# Prompt\n\nKeep the task focused.\n", encoding="utf-8"
        )
        (self.work / "scripts" / "model_chain.json").write_text(
            '{"routes": ["model-a"]}\n', encoding="utf-8"
        )
        (self.work / "memory" / "playbook.md").write_text(
            "# Rules\n\n- Verify before merge.\n", encoding="utf-8"
        )
        (self.work / "memory" / "EXPERIENCE.md").write_text(
            "# Experience\n\n- lesson-one → action\n", encoding="utf-8"
        )
        (self.work / "memory" / "published.json").write_text(
            json.dumps(
                {
                    "version": "test.1",
                    "lessons": [
                        {
                            "id": "lesson-one",
                            "source_run": "run-123",
                            "status": "published",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        (self.work / ".github" / "workflows" / "agent.yml").write_text(
            "name: agent\n", encoding="utf-8"
        )
        self._git(self.work, ["add", "."])
        self._git(self.work, ["commit", "-qm", "base"])
        self._git(self.work, ["remote", "add", "origin", str(self.remote)])
        self._git(self.work, ["push", "-q", "-u", "origin", "main"])
        self.gh = FakeGitHub()

    def _git(self, cwd: Path, args: list[str], *, input_text: str | None = None):
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            input=input_text,
            text=True,
            capture_output=True,
            check=True,
        )

    def _change(self, relative: str, text: str) -> None:
        path = self.work / relative
        path.write_text(text, encoding="utf-8")

    def _patch(self, *paths: str) -> str:
        result = self._git(self.work, ["diff", "--", *paths])
        return result.stdout

    def _reset(self) -> None:
        self._git(self.work, ["reset", "-q", "--hard", "HEAD"])

    def _run(
        self, patch: str, component: str = "prompt", **overrides: Any
    ) -> dict[str, Any]:
        kwargs = {
            "work_repo": "owner/fah-work",
            "work_checkout": self.work,
            "patch": patch,
            "component": component,
            "lesson_id": "lesson-one",
            "gh": self.gh,
            "token": "test-token",
            "remote_url": str(self.remote),
        }
        kwargs.update(overrides)
        return run_edit(**kwargs)  # type: ignore[arg-type]

    def test_allowlist_rejects_experience_md(self) -> None:
        self._change("memory/EXPERIENCE.md", "# Experience\n\n- changed\n")
        patch = self._patch("memory/EXPERIENCE.md")
        with self.assertRaisesRegex(HarnessError, "outside the meta-edit allow-list"):
            self._run(patch, component="prompt")
        self.assertEqual(self.gh.created, [])

    def test_allowlist_rejects_snapshot_and_chain(self) -> None:
        cases = (
            (
                "memory/published.json",
                json.dumps({"version": "test.2", "lessons": []}) + "\n",
            ),
            ("scripts/model_chain.json", '{"routes": ["changed"]}\n'),
        )
        for relative, content in cases:
            with self.subTest(relative=relative):
                self._reset()
                self._change(relative, content)
                patch = self._patch(relative)
                with self.assertRaisesRegex(HarnessError, "outside the meta-edit allow-list"):
                    self._run(patch, component="prompt")
                self.assertEqual(self.gh.created, [])

    def test_allowlist_rejects_workflow(self) -> None:
        self._change(".github/workflows/agent.yml", "name: changed\n")
        patch = self._patch(".github/workflows/agent.yml")
        with self.assertRaisesRegex(HarnessError, "outside the meta-edit allow-list"):
            self._run(patch, component="prompt")
        self.assertEqual(self.gh.created, [])

    def test_multi_file_diff_rejected(self) -> None:
        self._change("scripts/prompt.md", "# Prompt\n\nChanged once.\n")
        self._change("memory/playbook.md", "# Rules\n\n- Changed too.\n")
        patch = self._patch("scripts/prompt.md", "memory/playbook.md")
        with self.assertRaisesRegex(HarnessError, "exactly one file"):
            self._run(patch, component="prompt")
        self.assertEqual(self.gh.created, [])

    def test_single_allowed_file_creates_pr(self) -> None:
        self._change("scripts/prompt.md", "# Prompt\n\nOne allowed change.\n")
        patch = self._patch("scripts/prompt.md")
        self._reset()

        report = self._run(patch, component="prompt")

        self.assertEqual(report["file"], "work/scripts/prompt.md")
        self.assertEqual(report["labels"], [PR_LABEL])
        self.assertEqual(report["merged"], False)
        self.assertEqual(len(self.gh.created), 1)
        self.assertEqual(self.gh.labels, [("owner/fah-work", PR_LABEL)])
        self.assertEqual(self.gh.pr_labels, [(7, [PR_LABEL])])
        created = self.gh.created[0]
        self.assertEqual(created["base"], "main")
        self.assertIn(report["branch"], created["head"])
        self.assertEqual(
            set(COMPONENT_FILES.values()),
            {"work/scripts/prompt.md", "work/memory/playbook.md"},
        )

        remote_branches = self._git(
            self.remote.parent, ["--git-dir", str(self.remote), "branch", "--list"]
        ).stdout
        self.assertIn(report["branch"], remote_branches)

    def test_pr_dispatches_independent_meta_review(self) -> None:
        """P-H2.7b: PR в fah-work сам будит ревьюера в fah-verify.

        Живой блокер: pull_request в чужом репо не срабатывает, dispatch
        никто не отправлял — merger fail-closed никогда бы не получил
        check run `meta-review`.
        """
        self._change("scripts/prompt.md", "# Prompt\n\nDispatch review.\n")
        patch = self._patch("scripts/prompt.md")
        self._reset()

        verify = mock.Mock()
        with mock.patch("scripts.harness_edit.GitHub", return_value=verify):
            report = self._run(
                patch,
                verify_repo="owner/fah-verify",
                verify_token="verify-token",
            )

        self.assertEqual(report["review_dispatch"], "dispatched")
        verify.post.assert_called_once()
        path, payload = verify.post.call_args.args
        self.assertEqual(path, "/repos/owner/fah-verify/dispatches")
        self.assertEqual(payload["event_type"], "meta-review")
        self.assertEqual(payload["client_payload"]["repo"], "owner/fah-work")
        self.assertEqual(payload["client_payload"]["pr"], 7)

    def test_review_dispatch_failure_keeps_created_pr(self) -> None:
        """Сбой dispatch'а не отменяет PR, но виден в отчёте."""
        self._change("scripts/prompt.md", "# Prompt\n\nReview down.\n")
        patch = self._patch("scripts/prompt.md")
        self._reset()

        verify = mock.Mock()
        verify.post.side_effect = HarnessError("GitHub API 403")
        with mock.patch("scripts.harness_edit.GitHub", return_value=verify):
            report = self._run(
                patch,
                verify_repo="owner/fah-verify",
                verify_token="verify-token",
            )

        self.assertTrue(report["review_dispatch"].startswith("failed:"))
        self.assertEqual(len(self.gh.created), 1)
        self.assertEqual(report["pr_number"], 7)

    def test_no_verify_repo_marks_dispatch_not_configured(self) -> None:
        self._change("scripts/prompt.md", "# Prompt\n\nNo verify repo.\n")
        patch = self._patch("scripts/prompt.md")
        self._reset()

        report = self._run(patch)
        self.assertEqual(report["review_dispatch"], "not configured")

    def test_pr_body_references_lesson(self) -> None:
        payload = build_pr_payload(
            lesson_id="lesson-one",
            source_run="run-123",
            component="prompt",
            branch="harness/meta-edit/example",
            base="main",
        )
        self.assertIn("lesson-one", payload["body"])
        self.assertIn("run-123", payload["body"])
        self.assertEqual(payload["labels"], [PR_LABEL])
        self.assertFalse(payload["merge"])

    def test_run_git_redacts_percent_encoded_token_in_push_stderr(self) -> None:
        """Push URL содержит quote(token, safe=""): он тоже не должен утечь."""
        token = "ghs_secret/token+with=special"
        encoded = quote(token, safe="")
        self.assertNotEqual(token, encoded)
        url = f"https://x-access-token:{encoded}@github.com/owner/fah-work.git"
        failed = subprocess.CompletedProcess(
            ["git", "push"],
            1,
            stdout="",
            stderr=(
                f"remote: error: authentication failed for {url}\n"
                f"fatal: unable to access 'https://x-access-token:{token}@github.com/owner/fah-work.git/': 403\n"
            ),
        )
        with mock.patch("scripts.harness_edit.subprocess.run", return_value=failed):
            with self.assertRaises(HarnessError) as caught:
                _run_git(
                    ["push", url, "HEAD:refs/heads/x"],
                    cwd=self.work,
                    redact=(token, encoded, url),
                )
        message = str(caught.exception)
        self.assertNotIn(token, message)
        self.assertNotIn(encoded, message)
        self.assertIn("***", message)

    def test_run_edit_push_redaction_includes_encoded_token_and_url(self) -> None:
        """run_edit обязан передать в redact encoded token и полный URL пуша."""
        token = "ghs_secret/token+with=special"
        encoded = quote(token, safe="")
        self._change("scripts/prompt.md", "# Prompt\n\nPush redaction.\n")
        patch = self._patch("scripts/prompt.md")
        self._reset()

        seen: dict[str, Any] = {}
        real_run_git = __import__(
            "scripts.harness_edit", fromlist=["_run_git"]
        )._run_git

        def spy(args, **kwargs):
            if args and args[0] == "push":
                seen["args"] = list(args)
                seen["redact"] = kwargs.get("redact")
                raise HarnessError("git push failed: simulated")
            return real_run_git(args, **kwargs)

        with mock.patch("scripts.harness_edit._run_git", side_effect=spy):
            with self.assertRaises(HarnessError):
                self._run(patch, token=token, remote_url=None)
        redact = seen.get("redact")
        self.assertIsNotNone(redact)
        redacted = list(redact) if isinstance(redact, (list, tuple, set)) else [redact]
        self.assertIn(token, redacted)
        self.assertIn(encoded, redacted)
        self.assertTrue(
            any(
                isinstance(item, str)
                and item.startswith("https://x-access-token:")
                and encoded in item
                for item in redacted
            ),
            redacted,
        )
        # После сбоя push ветка не остаётся закоммиченной в рабочем дереве PR.
        self.assertEqual(self.gh.created, [])

    def test_run_git_success_output_is_byte_for_byte(self) -> None:
        output = "abc\n" * 10
        ok = subprocess.CompletedProcess(
            ["git", "status"], 0, stdout=output, stderr=""
        )
        with mock.patch("scripts.harness_edit.subprocess.run", return_value=ok):
            result = _run_git(
                ["status"], cwd=self.work, redact=("tok", "tok")
            )
        self.assertEqual(result, output)

    def test_patch_applies_cleanly(self) -> None:
        self._change("scripts/prompt.md", "# Prompt\n\nApplies cleanly.\n")
        patch = self._patch("scripts/prompt.md")
        self._reset()

        check = subprocess.run(
            ["git", "apply", "--check", "-"],
            cwd=self.work,
            input=patch,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertEqual(
            validate_patch_text(patch, "prompt"), "work/scripts/prompt.md"
        )


if __name__ == "__main__":
    unittest.main()
