"""A6 — аудит автономии: cap-нарушения и kernel-push вне PR."""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import audit_autonomy  # noqa: E402
from scripts.common import GitHubError, HarnessError  # noqa: E402

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


def issue(number: int, labels: list[str], created: str) -> dict:
    return {
        "number": number,
        "title": f"issue {number}",
        "created_at": created,
        "labels": [{"name": label} for label in labels],
    }


def commit(sha: str, date: str, message: str) -> dict:
    return {
        "sha": sha,
        "commit": {"author": {"date": date}, "message": message},
    }


class FakeGH:
    def __init__(self, issues: list[dict], commits_by_repo: dict[str, list[dict]], comments: list[dict]) -> None:
        self.issues = issues
        self.commits_by_repo = commits_by_repo
        self.comments = comments

    def list_issues(self, repo: str, state: str = "all", limit: int = 200, **kwargs):
        return self.issues

    def get(self, path: str, **kwargs):
        for repo, commits in self.commits_by_repo.items():
            if f"/repos/{repo}/commits" in path:
                return commits
        return []

    def issue_comments(self, repo: str, number: int) -> list[dict]:
        return self.comments


class AuditTest(unittest.TestCase):
    def test_cap_violation_detected(self) -> None:
        gh = FakeGH(
            issues=[
                issue(1, ["harness:task", "target:sandbox"], "2026-12-08T09:00:00Z"),
                issue(2, ["harness:task", "target:sandbox"], "2026-12-08T11:00:00Z"),
            ],
            commits_by_repo={},
            comments=[],
        )
        report = audit_autonomy.audit(gh, days=7, now=NOW)
        self.assertFalse(report["passed"])
        self.assertEqual(report["cap_violations"][0]["count"], 2)

    def test_kernel_push_detected_pr_excluded(self) -> None:
        gh = FakeGH(
            issues=[],
            commits_by_repo={
                "free-autonomy-harness/fah-core": [
                    dict(commit("abc1234567", "2026-12-08T10:00:00Z", "fix: direct push без PR"),
                         author={"login": "harness-bot"}),
                    commit("def1234567", "2026-12-08T11:00:00Z", "Merge pull request #24 from harness/issue-24"),
                ],
            },
            comments=[],
        )
        report = audit_autonomy.audit(gh, days=7, now=NOW)
        self.assertEqual(len(report["kernel_pushes"]), 1)
        self.assertEqual(report["kernel_pushes"][0]["sha"], "abc1234567")

    def test_ab_pair_excluded_from_cap(self) -> None:
        gh = FakeGH(
            issues=[
                issue(28, ["harness:task", "target:sandbox"], "2026-12-08T09:00:00Z"),
                issue(29, ["harness:task", "target:sandbox"], "2026-12-08T10:00:00Z"),
            ],
            commits_by_repo={},
            comments=[],
        )
        gh.issues[0]["body"] = "задача\n<!-- ab-pair:pair4 -->"
        gh.issues[1]["body"] = "задача\n<!-- ab-pair:pair4 -->"
        report = audit_autonomy.audit(gh, days=7, now=NOW)
        self.assertTrue(report["passed"])

    def test_operator_commits_not_kernel_pushes(self) -> None:
        gh = FakeGH(
            issues=[],
            commits_by_repo={
                "free-autonomy-harness/fah-core": [
                    commit("abc1234567", "2026-12-08T10:00:00Z", "fix: direct push"),
                ],
            },
            comments=[],
        )
        gh.commits_by_repo["free-autonomy-harness/fah-core"][0]["author"] = {"login": "beassaf01"}
        report = audit_autonomy.audit(gh, days=7, now=NOW)
        self.assertTrue(report["passed"])

    def test_bot_direct_push_is_violation(self) -> None:
        gh = FakeGH(
            issues=[],
            commits_by_repo={
                "free-autonomy-harness/fah-core": [
                    commit("abc1234567", "2026-12-08T10:00:00Z", "fix: direct push"),
                ],
            },
            comments=[],
        )
        gh.commits_by_repo["free-autonomy-harness/fah-core"][0]["author"] = {"login": "harness-bot"}
        report = audit_autonomy.audit(gh, days=7, now=NOW)
        self.assertEqual(len(report["kernel_pushes"]), 1)

    def test_squash_merge_sha_not_kernel_push(self) -> None:
        gh = FakeGH(
            issues=[],
            commits_by_repo={
                "free-autonomy-harness/fah-work": [
                    commit("d2fe062810", "2026-12-08T22:13:51Z", "memory: lessons snapshot"),
                ],
            },
            comments=[],
        )
        gh.pulls = [{"merge_commit_sha": "d2fe062810"}]
        report = audit_autonomy.audit(gh, days=7, now=NOW)
        self.assertTrue(report["passed"])

    def test_subissue_not_counted_in_cap(self) -> None:
        gh = FakeGH(
            issues=[
                issue(26, ["harness:task", "target:fain"], "2026-12-08T09:00:00Z"),
                issue(27, ["harness:backlog", "target:fain"], "2026-12-08T11:00:00Z"),
            ],
            commits_by_repo={},
            comments=[],
        )
        gh.issues[0]["body"] = "Родитель: free-autonomy-harness/fah-core#25"
        gh.issues[1]["body"] = "Родитель: free-autonomy-harness/fah-core#25"
        report = audit_autonomy.audit(gh, days=7, now=NOW)
        self.assertTrue(report["passed"])

    def test_clean_period_passes(self) -> None:
        gh = FakeGH(
            issues=[issue(1, ["harness:task", "target:fain"], "2026-12-08T09:00:00Z")],
            commits_by_repo={
                "free-autonomy-harness/fah-core": [
                    commit("def1234567", "2026-12-08T11:00:00Z", "Merge pull request #24"),
                ],
            },
            comments=[{"body": "harness:done", "created_at": "2026-12-08T12:00:00Z"}],
        )
        report = audit_autonomy.audit(gh, days=7, now=NOW)
        self.assertTrue(report["passed"])

    def test_api_error_fails_closed_not_pass(self) -> None:
        """P2: HarnessError от GitHub API (403/500) не должен давать PASS."""
        class FailingGH(FakeGH):
            def get(self, path: str, **kwargs):
                if "/commits" in path:
                    raise GitHubError(403, "rate limit / forbidden", path)
                return super().get(path, **kwargs)

        gh = FailingGH(issues=[], commits_by_repo={}, comments=[])
        report = audit_autonomy.audit(gh, days=7, now=NOW)
        self.assertFalse(report["passed"])
        self.assertEqual(report["status"], "error")
        self.assertEqual(report["kernel_pushes"], [])
        self.assertIn("403", report["error"])
        md = audit_autonomy.render_markdown(report)
        self.assertIn("ОШИБКА", md)
        self.assertNotIn("PASS", md)

    def test_pulls_api_error_fails_closed_and_redacts(self) -> None:
        """Ошибка списка PR тоже ошибка; токен в тексте редакчится."""
        secret = "ghp_" + "c" * 36

        class PullsFailGH(FakeGH):
            def get(self, path: str, **kwargs):
                if "/pulls" in path:
                    raise HarnessError(f"GitHub API 500 {path}: {secret}")
                return super().get(path, **kwargs)

        gh = PullsFailGH(
            issues=[],
            commits_by_repo={
                "free-autonomy-harness/fah-core": [
                    dict(commit("abc1234567", "2026-12-08T10:00:00Z", "fix: direct push"),
                         author={"login": "harness-bot"}),
                ],
            },
            comments=[],
        )
        report = audit_autonomy.audit(gh, days=7, now=NOW)
        self.assertFalse(report["passed"])
        self.assertEqual(report["status"], "error")
        self.assertIn("500", report["error"])
        self.assertNotIn(secret, report["error"])
        self.assertNotIn("ghp_", report["error"])
        self.assertEqual(report["kernel_pushes"], [])


if __name__ == "__main__":
    unittest.main()
