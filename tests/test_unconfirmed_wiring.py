"""Тесты U6: wiring самопроверки и переходов unconfirmed-issue.

Покрывают:
  * разбор маркера (валидный/мусор/несколько/чужие классы);
  * самопроверку: здоровый PR на exact head -> reproduced=False (drop),
    смерженный PR (state=closed, merged=true/merged_at) -> reproduced=False
    (drop, без redispatch), закрытый БЕЗ merge/неясный merge-статус/
    inconsistent -> reproduced=None (keep, не confirm), сдвинутый head/
    unmergeable/падающий статус/meta-review reject -> reproduced=True
    (confirm), неизвестный mergeable/отсутствует статус/pending ->
    reproduced=None (keep), ошибка API -> keep без мутаций;
  * owner -> escalate (PR не читается), has_merge_access=False (дефолт) ->
    escalate без мутаций;
  * применение TransitionPlan: drop -> redispatch producer-complete в
    fah-manage-settings + лейблы + комментарий + closed not_planned;
    confirm -> лейблы confirmed/harness:task + комментарий, open, без
    redispatch; повторный прогон -> noop;
  * отсутствие секретов в evidence/комментариях;
  * конфиг из fah.config.yml + env-оверрайды, без литералов;
  * проводку workflow (cron, минимальные права, guard).
"""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
import sys

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import unconfirmed_triage as ut  # noqa: E402
from scripts import unconfirmed_wiring as uw  # noqa: E402
from scripts.common import GitHubError, HarnessError, load_fah_config  # noqa: E402
from scripts.unconfirmed_issue import build_marker  # noqa: E402

CORE = "free-autonomy-harness/fah-core"
PR_REPO = "free-autonomy-harness/fah-core"
MANAGE = "free-autonomy-harness/fah-manage-settings"
HEAD = "a" * 40
OTHER_HEAD = "b" * 40
BOT_CREATOR = "free-autonomy-harness-bot[bot]"
REVIEWER_APP_ID = "5919944"
VERIFY_REPO = "free-autonomy-harness/fah-verify"
TOKEN_PATTERN = "ghp_" + "A" * 30
ENV_SECRET_NAME = "FAH_TEST_U6_TOKEN"
ENV_SECRET_VALUE = "supersecretvalue-u6-token"


class FakeAPI:
    """Фейковый GitHub-клиент для U6: записывает все чтения и мутации."""

    def __init__(
        self,
        issues: list[dict] | None = None,
        *,
        list_error: Exception | None = None,
        pulls: dict[str, dict | Exception] | None = None,
        statuses: dict[str, list | Exception] | None = None,
        check_runs: dict[str, list | Exception] | None = None,
        post_error: Exception | None = None,
        comment_error: Exception | None = None,
        update_error: Exception | None = None,
        remove_label_error: Exception | None = None,
        comments: dict[int, list[dict]] | None = None,
        comments_error: Exception | None = None,
    ) -> None:
        self.issues = list(issues or [])
        self.list_error = list_error
        self.pulls = pulls or {}
        self.statuses = statuses or {}
        self.check_runs = check_runs or {}
        self.post_error = post_error
        self.comment_error = comment_error
        self.update_error = update_error
        self.remove_label_error = remove_label_error
        self.comments: dict[int, list[dict]] = comments or {}
        self.comments_error = comments_error
        self.get_paths: list[str] = []
        self.comment_pages_read: list[str] = []
        self.posts: list[tuple[str, dict]] = []
        self.updates: list[tuple[str, int, dict]] = []
        self.comments_added: list[tuple[str, int, str]] = []
        self.ensure_labels: list[tuple[str, str]] = []
        self.removed_labels: list[tuple[str, int, str]] = []
        self.added_labels: list[tuple[str, int, list[str]]] = []
        self.token = "fake-token-value-123"

    # --- чтение ---------------------------------------------------------
    def list_issues(self, repo: str, **kwargs):
        if self.list_error is not None:
            raise self.list_error
        return list(self.issues)

    def get(self, path: str, **kwargs):
        self.get_paths.append(path)
        if path.startswith("/repos/") and "/pulls/" in path:
            key = path.split("/pulls/", 1)[1]
            value = self.pulls.get(key)
            if isinstance(value, Exception):
                raise value
            if value is None:
                raise GitHubError(404, "Not Found", path)
            return value
        if "/statuses" in path:
            sha = path.split("/commits/", 1)[1].split("/statuses", 1)[0]
            value = self.statuses.get(sha, [])
            if isinstance(value, Exception):
                raise value
            return value
        if "/check-runs" in path:
            sha = path.split("/commits/", 1)[1].split("/check-runs", 1)[0]
            value = self.check_runs.get(sha, [])
            if isinstance(value, Exception):
                raise value
            if isinstance(value, dict):
                return value
            return {"total_count": len(value), "check_runs": list(value)}
        if "/issues/" in path and path.split("?", 1)[0].endswith("/comments"):
            number = int(path.split("/issues/", 1)[1].split("/comments", 1)[0])
            self.comment_pages_read.append(path)
            if self.comments_error is not None:
                raise self.comments_error
            page = 1
            for part in path.split("?", 1)[1].split("&") if "?" in path else []:
                if part.startswith("page="):
                    page = int(part.split("=", 1)[1])
            per_page = 100
            for part in path.split("?", 1)[1].split("&") if "?" in path else []:
                if part.startswith("per_page="):
                    per_page = int(part.split("=", 1)[1])
            items = list(self.comments.get(number, []))
            start = (page - 1) * per_page
            return items[start : start + per_page]
        raise AssertionError(f"unexpected GET {path}")

    def issue_comments(self, repo: str, number: int, *, max_pages: int | None = None):
        if self.comments_error is not None:
            raise self.comments_error
        items = list(self.comments.get(number, []))
        limit = None if max_pages is None else max(0, int(max_pages))
        if limit == 0:
            return []
        out: list[dict] = []
        page = 1
        while limit is None or page <= limit:
            self.comment_pages_read.append(
                f"/repos/{repo}/issues/{number}/comments?per_page=100&page={page}"
            )
            batch = items[(page - 1) * 100 : page * 100]
            out.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return out

    # --- мутации --------------------------------------------------------
    def ensure_label(self, repo: str, name: str, *args, **kwargs) -> None:
        self.ensure_labels.append((repo, name))

    def post(self, path: str, data=None, **kwargs):
        if self.post_error is not None:
            raise self.post_error
        self.posts.append((path, data))
        if "/dispatches" in path:
            return {}
        if path.endswith("/comments"):
            return {"id": len(self.comments_added) + 1}
        return {}

    def update_issue(self, repo: str, number: int, **fields):
        if self.update_error is not None:
            raise self.update_error
        self.updates.append((repo, number, dict(fields)))
        for issue in self.issues:
            if issue.get("number") == number:
                if "labels" in fields:
                    issue["labels"] = [{"name": name} for name in fields["labels"]]
                if "state" in fields:
                    issue["state"] = fields["state"]
                    issue["state_reason"] = fields.get("state_reason")
        return {}

    def comment(self, repo: str, number: int, body: str):
        if self.comment_error is not None:
            raise self.comment_error
        self.comments_added.append((repo, number, body))
        self.comments.setdefault(number, []).append({"body": body})
        return {"id": len(self.comments_added)}

    def add_labels(self, repo: str, number: int, names):
        names = list(names)
        self.added_labels.append((repo, number, names))
        return [{"name": name} for name in names]

    def remove_label(self, repo: str, number: int, name: str):
        if self.remove_label_error is not None:
            raise self.remove_label_error
        self.removed_labels.append((repo, number, name))
        return {}

    # --- помощники тестов ----------------------------------------------
    def dispatch_posts(self) -> list[tuple[str, dict]]:
        return [(path, data) for path, data in self.posts if path.endswith("/dispatches")]

    def issue_comments_posts(self) -> list[tuple[str, int, str]]:
        return list(self.comments_added)


def make_issue(
    number: int = 10,
    *,
    marker: str | None = None,
    repo: str = PR_REPO,
    pr: int = 42,
    head: str = HEAD,
    error_class: str = "infra",
    labels: tuple[str, ...] = ("unconfirmed",),
    state: str = "open",
    body_extra: str = "",
) -> dict:
    if marker is None:
        marker = build_marker(f"{repo}#{pr}", head, error_class)
    return {
        "number": number,
        "title": f"Unconfirmed merge failure: {repo}#{pr}",
        "body": f"{marker}\n\n## Unconfirmed merge failure\n{body_extra}",
        "labels": [{"name": name} for name in labels],
        "state": state,
    }


def healthy_pull(number: int = 42, sha: str = HEAD) -> dict:
    return {
        "number": number,
        "state": "open",
        "merged": False,
        "merged_at": None,
        "mergeable": True,
        "mergeable_state": "clean",
        "head": {"sha": sha, "ref": "feat/x"},
    }


def merged_pull(number: int = 42, sha: str = HEAD) -> dict:
    """PR смержен: state=closed, merged=true, merged_at заполнен (REST GitHub)."""
    return {
        "number": number,
        "state": "closed",
        "merged": True,
        "merged_at": "2026-12-22T10:00:00Z",
        "mergeable": None,
        "mergeable_state": "unknown",
        "head": {"sha": sha, "ref": "feat/x"},
    }


def closed_unmerged_pull(number: int = 42, sha: str = HEAD) -> dict:
    """PR закрыт без merge: state=closed, merged=false, merged_at=null."""
    return {
        "number": number,
        "state": "closed",
        "merged": False,
        "merged_at": None,
        "mergeable": None,
        "mergeable_state": "unknown",
        "head": {"sha": sha, "ref": "feat/x"},
    }


def bot_status(ident: int, context: str, state: str, sha: str = HEAD) -> dict:
    """Доверенный commit-status от harness-бота (creator из allowlist)."""
    return {
        "id": ident,
        "context": context,
        "state": state,
        "creator": {"login": BOT_CREATOR},
    }


def ok_statuses(sha: str = HEAD) -> list[dict]:
    return [
        bot_status(2, "external/verify", "success"),
        bot_status(1, "harness/verify", "success"),
    ]


def ok_review(sha: str = HEAD, **extra) -> list[dict]:
    run = {
        "id": 100,
        "name": "meta-review",
        "head_sha": sha,
        "status": "completed",
        "conclusion": "success",
        "app": {"id": int(REVIEWER_APP_ID), "slug": "free-autonomy-harness-bot"},
        "details_url": f"https://github.com/{VERIFY_REPO}/actions/runs/123456",
        "output": {"title": "meta-review: approve", "summary": "Verdict: approve"},
    }
    run.update(extra)
    return [run]


def config(**overrides) -> uw.UnconfirmedConfig:
    base = {
        "has_merge_access": True,
        "redispatch_target": MANAGE,
        "redispatch_event": "producer-complete",
        "max_issues": 20,
        "evidence_limit": 500,
        "status_creators": (BOT_CREATOR,),
        "reviewer_app_ids": (REVIEWER_APP_ID,),
        "review_repo": VERIFY_REPO,
    }
    base.update(overrides)
    return uw.UnconfirmedConfig(**base)


def run_wiring(api: FakeAPI, cfg: uw.UnconfirmedConfig | None = None):
    out = io.StringIO()
    with redirect_stdout(out):
        report = uw.run_cycle(api, CORE, cfg or config())
    return report, out.getvalue()


class ParseMarkerTest(unittest.TestCase):
    def test_valid_marker_parsed(self) -> None:
        body = make_issue()["body"]
        marker = uw.parse_marker(body)
        self.assertIsNotNone(marker)
        assert marker is not None
        self.assertEqual(marker.repo, PR_REPO)
        self.assertEqual(marker.pr, 42)
        self.assertEqual(marker.head_sha, HEAD)
        self.assertEqual(marker.error_class, "infra")

    def test_garbage_or_missing_marker_is_none(self) -> None:
        samples = (
            "",
            None,
            123,
            "no marker here",
            "<!-- unconfirmed:bad -->",
            "<!-- unconfirmed:#7:abc:infra -->",
            f"<!-- unconfirmed:{PR_REPO}#0:{HEAD}:infra -->",
            f"<!-- unconfirmed:{PR_REPO}#7:{'A' * 40}:infra -->",
            f"<!-- unconfirmed:{PR_REPO}#7:{HEAD}:bogus -->",
            f"<!-- unconfirmed:only-bare#7:{HEAD}:infra -->",
        )
        for body in samples:
            with self.subTest(body=body):
                self.assertIsNone(uw.parse_marker(body))

    def test_conflicting_markers_are_rejected(self) -> None:
        first = build_marker(f"{PR_REPO}#1", HEAD, "infra")
        second = build_marker(f"{PR_REPO}#2", HEAD, "infra")
        self.assertIsNone(uw.parse_marker(f"{first}\n{second}"))

    def test_duplicate_identical_marker_is_ok(self) -> None:
        m = build_marker(f"{PR_REPO}#7", HEAD, "infra")
        self.assertIsNotNone(uw.parse_marker(f"{m}\n{m}"))


class SelfCheckTest(unittest.TestCase):
    def marker(self, error_class: str = "infra"):
        return uw.parse_marker(build_marker(f"{PR_REPO}#42", HEAD, error_class))

    def check(self, api: FakeAPI, cfg: uw.UnconfirmedConfig | None = None):
        return uw.self_check(api, cfg or config(), self.marker())

    def test_healthy_pr_is_not_reproduced(self) -> None:
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: ok_review()},
        )
        verify = self.check(api)
        self.assertIs(verify["reproduced"], False)
        self.assertIs(verify["has_merge_access"], True)
        self.assertIn("healthy", verify["evidence"])
        self.assertIn("harness/verify", verify["evidence"])

    def test_merged_pr_is_not_reproduced(self) -> None:
        # PR смержен (state=closed + merged=true, как отдаёт GitHub REST):
        # проблема снята merge'ом -> reproduced=False (drop), не confirm.
        pr = healthy_pull()
        pr["state"] = "closed"
        pr["merged"] = True
        pr["merged_at"] = "2026-12-22T10:00:00Z"
        api = FakeAPI(pulls={"42": pr})
        verify = self.check(api)
        self.assertIs(verify["reproduced"], False)
        self.assertEqual(verify["pr_merge_state"], ut.PR_MERGE_MERGED)
        self.assertIn("merged", verify["evidence"])
        self.assertIn("state=closed", verify["evidence"])

    def test_merged_pr_with_only_merged_at_is_not_reproduced(self) -> None:
        # Payload без булева merged, но с непустым merged_at -> merged.
        pr = healthy_pull()
        pr["state"] = "closed"
        pr.pop("merged")
        pr["merged_at"] = "2026-12-22T10:00:00Z"
        api = FakeAPI(pulls={"42": pr})
        verify = self.check(api)
        self.assertIs(verify["reproduced"], False)
        self.assertEqual(verify["pr_merge_state"], ut.PR_MERGE_MERGED)
        self.assertIn("merged", verify["evidence"])

    def test_closed_unmerged_pr_is_keep_not_confirm(self) -> None:
        # PR закрыт БЕЗ merge: здорового открытого PR нет, но и сбой нечем
        # подтвердить -> reproduced=None (keep, без мутаций), не confirm.
        pr = healthy_pull()
        pr["state"] = "closed"
        api = FakeAPI(pulls={"42": pr})
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertEqual(verify["pr_merge_state"], ut.PR_MERGE_CLOSED_UNMERGED)
        self.assertIn("without merge", verify["evidence"])
        self.assertIn("state=closed", verify["evidence"])

    def test_closed_pr_with_unknown_merge_status_is_keep(self) -> None:
        pr = healthy_pull()
        pr["state"] = "closed"
        pr.pop("merged")
        pr.pop("merged_at", None)
        api = FakeAPI(pulls={"42": pr})
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertEqual(verify["pr_merge_state"], ut.PR_MERGE_CLOSED_UNKNOWN)
        self.assertIn("not open", verify["evidence"])

    def test_open_pr_with_merged_marker_is_inconsistent_keep(self) -> None:
        pr = healthy_pull()
        pr["merged"] = True
        api = FakeAPI(pulls={"42": pr})
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertEqual(verify["pr_merge_state"], ut.PR_MERGE_INCONSISTENT)
        self.assertIn("inconsistent", verify["evidence"])

    def test_merged_false_with_merged_at_is_keep(self) -> None:
        pr = healthy_pull()
        pr["state"] = "closed"
        pr["merged"] = False
        pr["merged_at"] = "2026-12-22T10:00:00Z"
        api = FakeAPI(pulls={"42": pr})
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertEqual(verify["pr_merge_state"], ut.PR_MERGE_CLOSED_UNKNOWN)

    def test_moved_head_without_live_health_is_keep(self) -> None:
        # Сдвиг head сам по себе больше не confirm: здоровье живого head
        # пере-оценивается, неполные данные -> keep (fail-closed).
        api = FakeAPI(pulls={"42": healthy_pull(sha=OTHER_HEAD)})
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertIn("head moved", verify["evidence"])
        self.assertIn("incomplete", verify["evidence"])

    def test_unmergeable_is_reproduced(self) -> None:
        pr = healthy_pull()
        pr["mergeable"] = False
        pr["mergeable_state"] = "dirty"
        api = FakeAPI(pulls={"42": pr})
        verify = self.check(api)
        self.assertIs(verify["reproduced"], True)
        self.assertIn("unmergeable", verify["evidence"])

    def test_failing_status_is_reproduced(self) -> None:
        statuses = ok_statuses()
        statuses[0] = bot_status(3, "external/verify", "failure")
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: statuses},
            check_runs={HEAD: ok_review()},
        )
        verify = self.check(api)
        self.assertIs(verify["reproduced"], True)
        self.assertIn("external/verify=failure", verify["evidence"])

    def test_meta_review_reject_is_reproduced(self) -> None:
        review = ok_review(conclusion="failure", output={"title": "meta-review: reject", "summary": "Verdict: reject"})
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: review},
        )
        verify = self.check(api)
        self.assertIs(verify["reproduced"], True)
        self.assertIn("meta-review conclusion=failure", verify["evidence"])

    def test_unknown_mergeable_is_keep(self) -> None:
        pr = healthy_pull()
        pr["mergeable"] = None
        pr["mergeable_state"] = "unknown"
        api = FakeAPI(pulls={"42": pr})
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])

    def test_missing_required_status_is_keep(self) -> None:
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: [bot_status(1, "harness/verify", "success")]},
            check_runs={HEAD: ok_review()},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertIn("missing", verify["evidence"])

    def test_pending_status_is_keep(self) -> None:
        statuses = ok_statuses()
        statuses[0] = bot_status(4, "external/verify", "pending")
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: statuses},
            check_runs={HEAD: ok_review()},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])

    def test_missing_meta_review_is_keep(self) -> None:
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: []},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertIn("meta-review", verify["evidence"])

    def test_pending_meta_review_is_keep(self) -> None:
        review = ok_review(status="in_progress", conclusion=None)
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: review},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])

    def test_pr_read_error_is_keep_with_error(self) -> None:
        api = FakeAPI(pulls={"42": GitHubError(503, "Service Unavailable", "url")})
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertTrue(str(verify.get("error") or "").startswith("GitHub API 503"))

    def test_statuses_read_error_is_keep(self) -> None:
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: GitHubError(500, "boom", "url")},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertTrue(verify.get("error"))

    def test_owner_and_content_skip_pr_reads(self) -> None:
        for error_class in ("owner", "content"):
            with self.subTest(error_class=error_class):
                api = FakeAPI()
                verify = uw.self_check(api, config(), self.marker(error_class))
                self.assertEqual(api.get_paths, [])
                self.assertIsNone(verify["reproduced"])

    def test_no_merge_access_skips_pr_reads(self) -> None:
        api = FakeAPI()
        verify = uw.self_check(api, config(has_merge_access=False), self.marker())
        self.assertEqual(api.get_paths, [])
        self.assertIs(verify["has_merge_access"], False)

    def test_forged_status_without_trusted_creator_is_keep(self) -> None:
        statuses = ok_statuses()
        statuses[0] = {
            "id": 6, "context": "external/verify", "state": "success",
            "creator": {"login": "attacker"},
        }
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: statuses},
            check_runs={HEAD: ok_review()},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertIn("untrusted", verify["evidence"])

    def test_status_without_creator_is_keep(self) -> None:
        statuses = ok_statuses()
        statuses[0] = {"id": 6, "context": "external/verify", "state": "success"}
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: statuses},
            check_runs={HEAD: ok_review()},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])

    def test_status_contradicting_sha_is_keep(self) -> None:
        statuses = ok_statuses()
        statuses[0] = dict(bot_status(6, "external/verify", "success"), sha=OTHER_HEAD)
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: statuses},
            check_runs={HEAD: ok_review()},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])

    def test_forged_failure_status_is_keep_not_confirm(self) -> None:
        statuses = ok_statuses()
        statuses[0] = {
            "id": 6, "context": "external/verify", "state": "failure",
            "creator": {"login": "attacker"},
        }
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: statuses},
            check_runs={HEAD: ok_review()},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])

    def test_check_run_without_app_id_is_keep(self) -> None:
        review = ok_review()
        review[0].pop("app")
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: review},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertIn("untrusted", verify["evidence"])

    def test_check_run_with_foreign_app_is_keep(self) -> None:
        review = ok_review()
        review[0]["app"] = {"id": 999999, "slug": "free-autonomy-harness-bot"}
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: review},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])

    def test_check_run_without_head_sha_is_keep(self) -> None:
        review = ok_review()
        review[0].pop("head_sha")
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: review},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])

    def test_check_run_other_sha_is_keep(self) -> None:
        review = ok_review(sha=OTHER_HEAD)
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: review},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])

    def test_check_run_foreign_details_repo_is_keep(self) -> None:
        review = ok_review()
        review[0]["details_url"] = (
            f"https://github.com/{PR_REPO}/actions/runs/123456"
        )
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: review},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])

    def test_forged_reject_check_run_is_keep_not_confirm(self) -> None:
        review = ok_review(conclusion="failure")
        review[0].pop("app")
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: review},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])

    def test_missing_reviewer_app_allowlist_is_fail_closed(self) -> None:
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: ok_review()},
        )
        verify = uw.self_check(api, config(reviewer_app_ids=()), self.marker())
        self.assertIsNone(verify["reproduced"])

    def test_evidence_masks_secrets(self) -> None:
        review = ok_review(
            conclusion="failure",
            output={
                "title": f"meta-review: reject {TOKEN_PATTERN}",
                "summary": f"Verdict: reject, leaked {ENV_SECRET_VALUE}",
            },
        )
        api = FakeAPI(
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: review},
        )
        with mock.patch.dict(os.environ, {ENV_SECRET_NAME: ENV_SECRET_VALUE}, clear=False):
            verify = self.check(api)
        self.assertIs(verify["reproduced"], True)
        self.assertNotIn(TOKEN_PATTERN, verify["evidence"])
        self.assertNotIn(ENV_SECRET_VALUE, verify["evidence"])
        self.assertNotIn(api.token, verify["evidence"])


class WiringTransitionTest(unittest.TestCase):
    def test_healthy_pr_drops_redispatches_labels_and_closes(self) -> None:
        issue = make_issue()
        api = FakeAPI(
            issues=[issue],
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: ok_review()},
        )
        report, _log = run_wiring(api)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual([o.action for o in report.outcomes], ["drop"])
        outcome = report.outcomes[0]
        self.assertTrue(outcome.mutated)
        self.assertTrue(outcome.commented)
        self.assertTrue(outcome.redispatched)

        dispatches = api.dispatch_posts()
        self.assertEqual(len(dispatches), 1)
        path, payload = dispatches[0]
        self.assertEqual(path, f"/repos/{MANAGE}/dispatches")
        self.assertEqual(payload["event_type"], "producer-complete")
        client = payload["client_payload"]
        self.assertEqual(client["pr"], 42)
        self.assertEqual(client["head_sha"], HEAD)
        self.assertEqual(client["repo"], PR_REPO)
        self.assertEqual(client["repository"], PR_REPO)

        final_labels = {item["name"] for item in issue["labels"]}
        self.assertNotIn("unconfirmed", final_labels)
        self.assertIn("harness:unconfirmed-dropped", final_labels)
        self.assertEqual(issue["state"], "closed")
        self.assertEqual(issue.get("state_reason"), "not_planned")
        self.assertEqual(len(api.comments_added), 1)
        self.assertIn("not planned", api.comments_added[0][2].lower().replace("`", ""))
        # План 1.2: на drop ярлык PR снимается (PR вернулся в merge-гейт).
        self.assertEqual(api.removed_labels, [(PR_REPO, 42, "harness:unconfirmed")])
        self.assertTrue(outcome.pr_label_removed)
        self.assertEqual(outcome.pr_label_warning, "")

    def test_merged_pr_drops_without_redispatch_and_closes_issue(self) -> None:
        # Живой баг #395: PR давно смержен, issue висело open с unconfirmed.
        # Полный цикл: process/run_cycle -> self_check(merged) -> drop ->
        # issue закрыт not_planned, unconfirmed снят, dropped поставлен,
        # redispatch НЕ делается (PR уже в main), ярлык PR снят best-effort.
        issue = make_issue(labels=("unconfirmed", "target:core"))
        issue["labels"].append({"name": "harness:failed"})
        api = FakeAPI(issues=[issue], pulls={"42": merged_pull()})
        report, _log = run_wiring(api)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual([o.action for o in report.outcomes], ["drop"])
        outcome = report.outcomes[0]
        self.assertTrue(outcome.mutated)
        self.assertTrue(outcome.commented)
        self.assertFalse(outcome.redispatched, "merged PR не возвращают в merge-гейт")
        self.assertEqual(api.dispatch_posts(), [], "redispatch для merged PR не нужен")
        self.assertEqual(api.removed_labels, [(PR_REPO, 42, "harness:unconfirmed")])
        labels = {item["name"] for item in issue["labels"]}
        self.assertNotIn("unconfirmed", labels)
        self.assertIn("harness:unconfirmed-dropped", labels)
        self.assertEqual(issue["state"], "closed")
        self.assertEqual(issue.get("state_reason"), "not_planned")
        self.assertEqual(len(api.comments_added), 1)
        comment = api.comments_added[0][2]
        self.assertIn("unconfirmed-dropped", comment)
        self.assertIn("merged", comment.lower())
        # Статусы/check-runs для merged не читаются: решение по state/merged.
        self.assertFalse(any("/statuses" in path for path in api.get_paths))
        self.assertFalse(any("/check-runs" in path for path in api.get_paths))

    def test_merged_pr_drop_is_idempotent(self) -> None:
        issue = make_issue()
        api = FakeAPI(issues=[issue], pulls={"42": merged_pull()})
        first, _ = run_wiring(api)
        self.assertEqual(first.outcomes[0].action, "drop")
        gets = len(api.get_paths)
        posts = len(api.posts)
        updates = len(api.updates)
        comments = len(api.comments_added)
        second, _ = run_wiring(api)
        self.assertEqual(second.exit_code, 0)
        self.assertEqual(second.outcomes[0].action, "noop")
        self.assertEqual(len(api.get_paths), gets)
        self.assertEqual(len(api.posts), posts)
        self.assertEqual(len(api.updates), updates)
        self.assertEqual(len(api.comments_added), comments)

    def test_closed_unmerged_pr_keeps_issue_without_mutations(self) -> None:
        # PR закрыт без merge: не confirm (нечего подтверждать) и не drop
        # (нечего мержить) -> keep, ноль мутаций/комментариев/dispatch.
        issue = make_issue()
        api = FakeAPI(issues=[issue], pulls={"42": closed_unmerged_pull()})
        report, _log = run_wiring(api)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.outcomes[0].action, "keep")
        self.assertFalse(report.outcomes[0].mutated)
        self.assertEqual(api.updates, [])
        self.assertEqual(api.posts, [])
        self.assertEqual(api.comments_added, [])
        self.assertEqual(api.removed_labels, [])
        self.assertEqual(api.dispatch_posts(), [])
        labels = {item["name"] for item in issue["labels"]}
        self.assertEqual(labels, {"unconfirmed"})
        self.assertEqual(issue["state"], "open")

    def test_closed_pr_with_unknown_merge_status_keeps_issue(self) -> None:
        pr = healthy_pull()
        pr["state"] = "closed"
        pr.pop("merged")
        api = FakeAPI(issues=[make_issue()], pulls={"42": pr})
        report, _log = run_wiring(api)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.outcomes[0].action, "keep")
        self.assertEqual(api.updates, [])
        self.assertEqual(api.posts, [])
        self.assertEqual(api.comments_added, [])

    def test_drop_pr_label_404_is_tolerated(self) -> None:
        issue = make_issue()
        api = FakeAPI(
            issues=[issue],
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: ok_review()},
            remove_label_error=GitHubError(404, "Label does not exist"),
        )
        report, _log = run_wiring(api)
        self.assertEqual(report.exit_code, 0)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.action, "drop")
        self.assertTrue(outcome.pr_label_removed)
        self.assertEqual(outcome.pr_label_warning, "")
        self.assertEqual(issue["state"], "closed")

    def test_drop_pr_label_error_is_best_effort_warning(self) -> None:
        issue = make_issue()
        api = FakeAPI(
            issues=[issue],
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: ok_review()},
            remove_label_error=GitHubError(
                500, f"boom {TOKEN_PATTERN}"
            ),
        )
        with mock.patch.dict(os.environ, {ENV_SECRET_NAME: ENV_SECRET_VALUE}, clear=False):
            report, log_text = run_wiring(api)
        self.assertEqual(report.exit_code, 0)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.action, "drop")
        self.assertTrue(outcome.mutated, "переход issue применён несмотря на ошибку ярлыка")
        self.assertTrue(outcome.redispatched)
        self.assertFalse(outcome.pr_label_removed)
        self.assertTrue(outcome.pr_label_warning)
        self.assertIn("500", outcome.pr_label_warning)
        self.assertNotIn(TOKEN_PATTERN, outcome.pr_label_warning)
        self.assertNotIn(TOKEN_PATTERN, log_text)
        self.assertNotIn(api.token, log_text)
        # Issue-мутации дошли до конца: закрыт, dropped-ярлык, комментарий.
        labels = {item["name"] for item in issue["labels"]}
        self.assertIn("harness:unconfirmed-dropped", labels)
        self.assertNotIn("unconfirmed", labels)
        self.assertEqual(issue["state"], "closed")
        self.assertEqual(len(api.comments_added), 1)
        self.assertEqual(len(api.dispatch_posts()), 1)

    def test_drop_pr_label_custom_name_from_config(self) -> None:
        issue = make_issue()
        api = FakeAPI(
            issues=[issue],
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: ok_review()},
        )
        report, _log = run_wiring(api, config(pr_unconfirmed_label="custom:pr-wait"))
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(api.removed_labels, [(PR_REPO, 42, "custom:pr-wait")])

    def test_still_failing_pr_confirms_without_redispatch(self) -> None:
        issue = make_issue()
        statuses = ok_statuses()
        statuses[0] = bot_status(5, "external/verify", "failure")
        api = FakeAPI(
            issues=[issue],
            pulls={"42": healthy_pull()},
            statuses={HEAD: statuses},
            check_runs={HEAD: ok_review()},
        )
        report, _log = run_wiring(api)
        self.assertEqual(report.exit_code, 0)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.action, "confirm")
        self.assertFalse(outcome.redispatched)
        self.assertEqual(api.dispatch_posts(), [])
        labels = {item["name"] for item in issue["labels"]}
        self.assertNotIn("unconfirmed", labels)
        self.assertIn("confirmed", labels)
        self.assertIn("harness:task", labels)
        self.assertEqual(issue["state"], "open")
        self.assertEqual(len(api.comments_added), 1)
        # Confirm ярлык PR не трогает: issue идёт штатным циклом, PR ждёт.
        self.assertEqual(api.removed_labels, [])
        self.assertEqual(api.added_labels, [])

    def test_owner_class_escalates_without_label_mutations_or_pr_read(self) -> None:
        issue = make_issue(error_class="owner")
        api = FakeAPI(issues=[issue])
        report, _log = run_wiring(api)
        self.assertEqual(report.exit_code, 0)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.action, "escalate")
        self.assertFalse(outcome.mutated)
        self.assertTrue(outcome.commented)
        self.assertTrue(api.dispatch_posts() == [])
        self.assertEqual(api.get_paths, [], "owner не должен читать PR")
        self.assertEqual(api.updates, [])
        labels = {item["name"] for item in issue["labels"]}
        self.assertIn("unconfirmed", labels)
        self.assertEqual(len(api.comments_added), 1)

    def test_owner_escalate_comment_is_deduplicated(self) -> None:
        issue = make_issue(error_class="owner")
        api = FakeAPI(issues=[issue])
        with redirect_stdout(io.StringIO()):
            first = uw.run_cycle(api, CORE, config())
            second = uw.run_cycle(api, CORE, config())
        self.assertEqual(first.outcomes[0].action, "escalate")
        self.assertTrue(first.outcomes[0].commented)
        self.assertFalse(second.outcomes[0].commented)
        self.assertEqual(len(api.comments_added), 1)

    def test_no_merge_access_escalate_dedup_second_cycle_logs_one_line(self) -> None:
        issue = make_issue()
        api = FakeAPI(issues=[issue])
        with redirect_stdout(io.StringIO()):
            first = uw.run_cycle(api, CORE, config(has_merge_access=False))
            second, log_text = run_wiring(api, config(has_merge_access=False))
        self.assertEqual(first.outcomes[0].action, "escalate")
        self.assertTrue(first.outcomes[0].commented)
        self.assertEqual(second.outcomes[0].action, "escalate")
        self.assertFalse(second.outcomes[0].commented)
        self.assertFalse(second.outcomes[0].mutated)
        self.assertEqual(second.outcomes[0].error, "")
        self.assertEqual(second.exit_code, 0)
        self.assertEqual(len(api.comments_added), 1)
        self.assertEqual(second.outcomes[0].action, "escalate")
        dedup_lines = [line for line in log_text.splitlines() if "dedup" in line]
        self.assertEqual(len(dedup_lines), 1)
        self.assertIn("пропуск", dedup_lines[0])
        self.assertNotIn(api.token, log_text)
        labels = {item["name"] for item in issue["labels"]}
        self.assertEqual(labels, {"unconfirmed"})
        self.assertEqual(api.updates, [])

    def test_changed_head_posts_new_escalate_comment(self) -> None:
        issue = make_issue(head=HEAD)
        api = FakeAPI(issues=[issue])
        with redirect_stdout(io.StringIO()):
            first = uw.run_cycle(api, CORE, config(has_merge_access=False))
        self.assertTrue(first.outcomes[0].commented)
        # Маркер issue обновился на новый head -> evidence меняется -> пост снова.
        issue["body"] = make_issue(head=OTHER_HEAD)["body"]
        with redirect_stdout(io.StringIO()):
            second = uw.run_cycle(api, CORE, config(has_merge_access=False))
        self.assertEqual(second.outcomes[0].action, "escalate")
        self.assertTrue(second.outcomes[0].commented)
        self.assertEqual(len(api.comments_added), 2)
        self.assertIn(OTHER_HEAD[:12], api.comments_added[1][2])
        self.assertNotEqual(api.comments_added[0][2], api.comments_added[1][2])

    def test_changed_error_class_posts_new_escalate_comment(self) -> None:
        issue = make_issue(error_class="owner")
        api = FakeAPI(issues=[issue])
        with redirect_stdout(io.StringIO()):
            first = uw.run_cycle(api, CORE, config(has_merge_access=False))
        self.assertTrue(first.outcomes[0].commented)
        # Тот же PR/head, но класс сменился owner -> infra (эскалация по
        # has_merge_access=false): сигнатура другая -> новый комментарий.
        issue["body"] = make_issue(error_class="infra")["body"]
        with redirect_stdout(io.StringIO()):
            second = uw.run_cycle(api, CORE, config(has_merge_access=False))
        self.assertEqual(second.outcomes[0].action, "escalate")
        self.assertTrue(second.outcomes[0].commented)
        self.assertEqual(len(api.comments_added), 2)
        self.assertNotEqual(api.comments_added[0][2], api.comments_added[1][2])

    def test_escalate_after_confirm_transition_is_unaffected(self) -> None:
        # confirm -> issue теряет unconfirmed; последующий прогон noop, а не
        # escalate-dedup: пути confirm/drop не задеты.
        issue = make_issue()
        statuses = ok_statuses()
        statuses[0] = bot_status(5, "external/verify", "failure")
        api = FakeAPI(
            issues=[issue],
            pulls={"42": healthy_pull()},
            statuses={HEAD: statuses},
            check_runs={HEAD: ok_review()},
        )
        with redirect_stdout(io.StringIO()):
            first = uw.run_cycle(api, CORE, config())
            second = uw.run_cycle(api, CORE, config())
        self.assertEqual(first.outcomes[0].action, "confirm")
        self.assertEqual(second.outcomes[0].action, "noop")
        self.assertEqual(len(api.comments_added), 1)
        self.assertEqual(api.comment_pages_read, [], "escalate-скан не должен трогаться")

    def test_drop_after_escalate_is_unaffected(self) -> None:
        issue = make_issue()
        api = FakeAPI(issues=[issue])
        with redirect_stdout(io.StringIO()):
            first = uw.run_cycle(api, CORE, config(has_merge_access=False))
        self.assertEqual(first.outcomes[0].action, "escalate")
        self.assertEqual(len(api.comments_added), 1)
        # Появился merge-доступ и здоровый PR -> drop штатно выполняется.
        api.pulls = {"42": healthy_pull()}
        api.statuses = {HEAD: ok_statuses()}
        api.check_runs = {HEAD: ok_review()}
        with redirect_stdout(io.StringIO()):
            second = uw.run_cycle(api, CORE, config())
        self.assertEqual(second.outcomes[0].action, "drop")
        self.assertTrue(second.outcomes[0].mutated)
        self.assertEqual(len(api.comments_added), 2)
        self.assertIn("not planned", api.comments_added[1][2].lower().replace("`", ""))

    def test_comments_api_error_skips_escalate_comment_fail_safe(self) -> None:
        issue = make_issue()
        api = FakeAPI(
            issues=[issue],
            comments_error=GitHubError(
                503, f"unavailable {TOKEN_PATTERN}", "url"
            ),
        )
        with mock.patch.dict(os.environ, {ENV_SECRET_NAME: ENV_SECRET_VALUE}, clear=False):
            report, log_text = run_wiring(api, config(has_merge_access=False))
        self.assertEqual(report.exit_code, 1)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.action, "escalate")
        self.assertFalse(outcome.commented)
        self.assertFalse(outcome.mutated)
        self.assertTrue(outcome.error)
        self.assertEqual(api.comments_added, [], "при сбое чтения комментарий не постится")
        self.assertEqual(api.updates, [])
        self.assertEqual(api.posts, [])
        self.assertEqual(api.dispatch_posts(), [])
        labels = {item["name"] for item in issue["labels"]}
        self.assertEqual(labels, {"unconfirmed"})
        self.assertEqual(issue["state"], "open")
        for text in (log_text, outcome.error, outcome.reason):
            self.assertNotIn(TOKEN_PATTERN, text)
            self.assertNotIn(ENV_SECRET_VALUE, text)
            self.assertNotIn(api.token, text)

    def test_escalate_comment_dedup_scan_respects_max_pages(self) -> None:
        issue = make_issue()
        api = FakeAPI(issues=[issue])
        with redirect_stdout(io.StringIO()):
            first = uw.run_cycle(api, CORE, config(has_merge_access=False))
        self.assertEqual(len(api.comments_added), 1)
        posted = api.comments_added[0][2]
        # Комментарий ушёл бы на 2-ю страницу (после 100 чужих): лимит 1
        # страницу не видит его -> пост; лимит 2 страницы видит -> пропуск.
        api.comments[10] = [{"body": "чужой"}] * 100 + [{"body": posted}]
        api.comment_pages_read.clear()
        with redirect_stdout(io.StringIO()):
            limited = uw.run_cycle(api, CORE, config(has_merge_access=False, max_pages=1))
        self.assertEqual(limited.outcomes[0].action, "escalate")
        self.assertTrue(limited.outcomes[0].commented)
        self.assertEqual(len(api.comment_pages_read), 1)
        self.assertIn("page=1", api.comment_pages_read[0])
        self.assertEqual(len(api.comments_added), 2)
        api.comment_pages_read.clear()
        with redirect_stdout(io.StringIO()):
            found = uw.run_cycle(api, CORE, config(has_merge_access=False, max_pages=2))
        self.assertEqual(found.outcomes[0].action, "escalate")
        self.assertFalse(found.outcomes[0].commented)
        self.assertEqual(len(api.comment_pages_read), 2)
        self.assertIn("page=2", api.comment_pages_read[1])
        self.assertEqual(len(api.comments_added), 2)

    def test_escalate_comment_dedup_scan_stops_at_short_page(self) -> None:
        issue = make_issue()
        api = FakeAPI(issues=[issue])
        with redirect_stdout(io.StringIO()):
            first = uw.run_cycle(api, CORE, config(has_merge_access=False))
        posted = api.comments_added[0][2]
        api.comments[10] = [{"body": "чужой"}] * 2 + [{"body": posted}]
        api.comment_pages_read.clear()
        with redirect_stdout(io.StringIO()):
            second = uw.run_cycle(api, CORE, config(has_merge_access=False, max_pages=5))
        self.assertFalse(second.outcomes[0].commented)
        self.assertEqual(len(api.comment_pages_read), 1, "короткая страница = конец истории")
        self.assertEqual(len(api.comments_added), 1)

    def test_no_merge_access_escalates_without_mutations(self) -> None:
        issue = make_issue()
        api = FakeAPI(issues=[issue], pulls={"42": healthy_pull()})
        report, _log = run_wiring(api, config(has_merge_access=False))
        self.assertEqual(report.exit_code, 0)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.action, "escalate")
        self.assertFalse(outcome.mutated)
        self.assertFalse(outcome.redispatched)
        self.assertEqual(api.updates, [])
        self.assertEqual(api.dispatch_posts(), [])
        self.assertEqual(api.get_paths, [])
        labels = {item["name"] for item in issue["labels"]}
        self.assertEqual(labels, {"unconfirmed"})

    def test_default_config_has_no_merge_access(self) -> None:
        cfg = uw.load_config(config=dict(load_fah_config(), unconfirmed={
            "redispatch": {"target": MANAGE},
        }), environ={})
        self.assertIs(cfg.has_merge_access, False)

    def test_api_error_on_pr_read_keeps_without_mutations(self) -> None:
        issue = make_issue()
        api = FakeAPI(issues=[issue], pulls={"42": GitHubError(502, "bad gateway", "url")})
        report, _log = run_wiring(api)
        self.assertEqual(report.exit_code, 1)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.action, "keep")
        self.assertFalse(outcome.mutated)
        self.assertTrue(outcome.error)
        self.assertEqual(api.updates, [])
        self.assertEqual(api.comments_added, [])
        self.assertEqual(api.dispatch_posts(), [])
        labels = {item["name"] for item in issue["labels"]}
        self.assertEqual(labels, {"unconfirmed"})

    def test_list_issues_error_is_fail_closed(self) -> None:
        api = FakeAPI(list_error=GitHubError(500, "boom", "url"))
        report, _log = run_wiring(api)
        self.assertEqual(report.exit_code, 1)
        self.assertTrue(report.fatal_error)
        self.assertEqual(report.outcomes, [])
        self.assertEqual(api.posts, [])
        self.assertEqual(api.updates, [])

    def test_redispatch_error_leaves_issue_untouched(self) -> None:
        issue = make_issue()
        api = FakeAPI(
            issues=[issue],
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: ok_review()},
            post_error=GitHubError(403, "forbidden", "url"),
        )
        report, _log = run_wiring(api)
        self.assertEqual(report.exit_code, 1)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.action, "drop")
        self.assertTrue(outcome.error)
        self.assertFalse(outcome.mutated)
        self.assertFalse(outcome.redispatched)
        self.assertEqual(api.updates, [])
        self.assertEqual(api.comments_added, [])
        labels = {item["name"] for item in issue["labels"]}
        self.assertEqual(labels, {"unconfirmed"})
        self.assertEqual(issue["state"], "open")

    def test_redispatch_disabled_drops_without_signal(self) -> None:
        issue = make_issue()
        api = FakeAPI(
            issues=[issue],
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: ok_review()},
        )
        report, _log = run_wiring(api, config(redispatch_enabled=False))
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.outcomes[0].action, "drop")
        self.assertFalse(report.outcomes[0].redispatched)
        self.assertEqual(api.dispatch_posts(), [])
        self.assertEqual(issue["state"], "closed")

    def test_forged_evidence_does_not_drop_or_close_issue(self) -> None:
        issue = make_issue()
        forged_statuses = [
            {"id": 2, "context": "external/verify", "state": "success", "creator": {"login": "attacker"}},
            {"id": 1, "context": "harness/verify", "state": "success"},
        ]
        forged_review = ok_review()
        forged_review[0].pop("app")
        api = FakeAPI(
            issues=[issue],
            pulls={"42": healthy_pull()},
            statuses={HEAD: forged_statuses},
            check_runs={HEAD: forged_review},
        )
        report, _log = run_wiring(api)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.outcomes[0].action, "keep")
        self.assertEqual(api.dispatch_posts(), [])
        self.assertEqual(api.updates, [])
        self.assertEqual(api.comments_added, [])
        labels = {item["name"] for item in issue["labels"]}
        self.assertEqual(labels, {"unconfirmed"})
        self.assertEqual(issue["state"], "open")

    def test_idempotent_second_run_is_noop(self) -> None:
        issue = make_issue()
        api = FakeAPI(
            issues=[issue],
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: ok_review()},
        )
        first, _ = run_wiring(api)
        self.assertEqual(first.outcomes[0].action, "drop")
        gets_after_first = len(api.get_paths)
        posts_after_first = len(api.posts)
        updates_after_first = len(api.updates)
        comments_after_first = len(api.comments_added)
        # Повторный проход по тому же (уже закрытому/помеченному) issue.
        second, _ = run_wiring(api)
        self.assertEqual(second.exit_code, 0)
        self.assertEqual(second.outcomes[0].action, "noop")
        self.assertEqual(len(api.get_paths), gets_after_first)
        self.assertEqual(len(api.posts), posts_after_first)
        self.assertEqual(len(api.updates), updates_after_first)
        self.assertEqual(len(api.comments_added), comments_after_first)

    def test_confirm_idempotent_repeat_is_noop(self) -> None:
        issue = make_issue()
        statuses = ok_statuses()
        statuses[0] = bot_status(5, "external/verify", "failure")
        api = FakeAPI(
            issues=[issue],
            pulls={"42": healthy_pull()},
            statuses={HEAD: statuses},
            check_runs={HEAD: ok_review()},
        )
        first, _ = run_wiring(api)
        self.assertEqual(first.outcomes[0].action, "confirm")
        second, _ = run_wiring(api)
        self.assertEqual(second.outcomes[0].action, "noop")
        self.assertEqual(len(api.dispatch_posts()), 0)
        self.assertEqual(len(api.updates), 1)
        self.assertEqual(len(api.comments_added), 1)

    def test_plan_guard_noop_before_self_check_does_not_read_pr(self) -> None:
        cases = (
            make_issue(labels=("unconfirmed", "confirmed")),
            make_issue(labels=("unconfirmed", "harness:unconfirmed-dropped")),
            make_issue(error_class="content"),
            make_issue(labels=("unconfirmed",), state="closed"),
            make_issue(labels=("harness:task",)),
        )
        for issue in cases:
            with self.subTest(labels=issue["labels"], state=issue["state"]):
                api = FakeAPI(issues=[issue], pulls={"42": healthy_pull()})
                report, _log = run_wiring(api)
                self.assertEqual(report.exit_code, 0)
                self.assertEqual(report.outcomes[0].action, "noop")
                self.assertEqual(api.get_paths, [])
                self.assertEqual(api.updates, [])
                self.assertEqual(api.posts, [])

    def test_garbage_marker_is_noop_without_mutations(self) -> None:
        issue = make_issue()
        issue["body"] = "<!-- unconfirmed:broken -->"
        api = FakeAPI(issues=[issue], pulls={"42": healthy_pull()})
        report, _log = run_wiring(api)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.outcomes[0].action, "noop")
        self.assertEqual(api.get_paths, [])
        self.assertEqual(api.updates, [])
        self.assertEqual(api.posts, [])
        self.assertEqual(api.comments_added, [])

    def test_keep_for_incomplete_verification_makes_no_mutations(self) -> None:
        issue = make_issue()
        pr = healthy_pull()
        pr["mergeable"] = None
        pr["mergeable_state"] = "unknown"
        api = FakeAPI(issues=[issue], pulls={"42": pr})
        report, _log = run_wiring(api)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.outcomes[0].action, "keep")
        self.assertEqual(api.updates, [])
        self.assertEqual(api.posts, [])
        self.assertEqual(api.comments_added, [])

    def test_no_secrets_in_comments_or_logs(self) -> None:
        review = ok_review(
            conclusion="failure",
            output={
                "title": f"meta-review: reject {TOKEN_PATTERN}",
                "summary": f"Verdict: reject, leaked {ENV_SECRET_VALUE}",
            },
        )
        issue = make_issue(body_extra=f"log {TOKEN_PATTERN}")
        api = FakeAPI(
            issues=[issue],
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: review},
        )
        with mock.patch.dict(os.environ, {ENV_SECRET_NAME: ENV_SECRET_VALUE}, clear=False):
            report, log_text = run_wiring(api)
        self.assertEqual(report.outcomes[0].action, "confirm")
        self.assertEqual(len(api.comments_added), 1)
        comment = api.comments_added[0][2]
        for text in (comment, log_text, report.outcomes[0].reason):
            self.assertNotIn(TOKEN_PATTERN, text)
            self.assertNotIn(ENV_SECRET_VALUE, text)
            self.assertNotIn(api.token, text)

    def test_comment_failure_is_reported_not_fatal_for_other_issues(self) -> None:
        # Ошибка комментария на drop -> outcome.error, но цикл продолжает.
        first_issue = make_issue(number=10)
        api = FakeAPI(
            issues=[first_issue],
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: ok_review()},
            comment_error=GitHubError(500, "boom", "url"),
        )
        report, _log = run_wiring(api)
        self.assertEqual(report.exit_code, 1)
        self.assertTrue(report.outcomes[0].error)


class ConfigTest(unittest.TestCase):
    def test_real_config_section_loads(self) -> None:
        raw = load_fah_config()
        self.assertIn("unconfirmed", raw)
        cfg = uw.load_config(raw, environ={})
        self.assertEqual(cfg.unconfirmed_label, "unconfirmed")
        self.assertEqual(cfg.confirmed_label, "confirmed")
        self.assertEqual(cfg.dropped_label, "harness:unconfirmed-dropped")
        self.assertEqual(cfg.normal_labels, ("harness:task",))
        self.assertEqual(cfg.pr_unconfirmed_label, "harness:unconfirmed")
        self.assertEqual(uw.PR_UNCONFIRMED_LABEL, "harness:unconfirmed")
        self.assertIs(cfg.has_merge_access, False)
        self.assertEqual(cfg.redispatch_target, MANAGE)
        self.assertEqual(cfg.redispatch_event, "producer-complete")
        self.assertEqual(cfg.required_statuses, ("harness/verify", "external/verify"))
        self.assertEqual(cfg.status_creators, (BOT_CREATOR,))
        self.assertEqual(cfg.reviewer_app_ids, ())
        self.assertEqual(cfg.review_repo, VERIFY_REPO)
        self.assertGreater(cfg.max_issues, 0)
        self.assertGreater(cfg.request_timeout, 0)
        self.assertGreater(cfg.max_pages, 0)
        self.assertGreater(cfg.evidence_limit, 0)

    def test_env_overrides(self) -> None:
        env = {
            "HARNESS_UNCONFIRMED_HAS_MERGE_ACCESS": "true",
            "HARNESS_UNCONFIRMED_MAX_ISSUES": "3",
            "HARNESS_UNCONFIRMED_REQUEST_TIMEOUT": "7",
            "HARNESS_UNCONFIRMED_EVIDENCE_LIMIT": "128",
            "HARNESS_UNCONFIRMED_REQUIRED_STATUSES": "harness/verify",
            "HARNESS_UNCONFIRMED_META_REVIEW_CHECK": "review-x",
            "HARNESS_UNCONFIRMED_REDISPATCH_EVENT": "custom-event",
            "HARNESS_UNCONFIRMED_REDISPATCH_ENABLED": "false",
            "HARNESS_UNCONFIRMED_LABEL": "wait",
            "HARNESS_UNCONFIRMED_CONFIRMED_LABEL": "ok",
            "HARNESS_UNCONFIRMED_DROPPED_LABEL": "gone",
            "HARNESS_UNCONFIRMED_NORMAL_LABELS": "a,b",
            "HARNESS_UNCONFIRMED_PR_LABEL": "custom:pr-unconfirmed",
            "HARNESS_UNCONFIRMED_REDISPATCH_TARGET": "o/custom-manage",
            "HARNESS_STATUS_CREATOR": "trusted-bot[bot]",
            "META_REVIEW_APP_ID": "4242",
            "VERIFY_REPO": "o/verify-x",
        }
        cfg = uw.load_config(load_fah_config(), environ=env)
        self.assertEqual(cfg.status_creators, ("trusted-bot[bot]",))
        self.assertEqual(cfg.reviewer_app_ids, ("4242",))
        self.assertEqual(cfg.review_repo, "o/verify-x")
        self.assertIs(cfg.has_merge_access, True)
        self.assertEqual(cfg.max_issues, 3)
        self.assertEqual(cfg.request_timeout, 7)
        self.assertEqual(cfg.evidence_limit, 128)
        self.assertEqual(cfg.required_statuses, ("harness/verify",))
        self.assertEqual(cfg.meta_review_check, "review-x")
        self.assertEqual(cfg.redispatch_event, "custom-event")
        self.assertIs(cfg.redispatch_enabled, False)
        self.assertEqual(cfg.unconfirmed_label, "wait")
        self.assertEqual(cfg.confirmed_label, "ok")
        self.assertEqual(cfg.dropped_label, "gone")
        self.assertEqual(cfg.normal_labels, ("a", "b"))
        self.assertEqual(cfg.pr_unconfirmed_label, "custom:pr-unconfirmed")
        self.assertEqual(cfg.redispatch_target, "o/custom-manage")

    def test_pr_label_config_override_and_default(self) -> None:
        raw = load_fah_config()
        raw = dict(raw, unconfirmed=dict(raw["unconfirmed"], labels=dict(
            raw["unconfirmed"]["labels"], pr_unconfirmed="cfg:pr-wait"
        )))
        cfg = uw.load_config(raw, environ={})
        self.assertEqual(cfg.pr_unconfirmed_label, "cfg:pr-wait")
        # Без ключа в конфиге и env -> константа PR_UNCONFIRMED_LABEL.
        from scripts.unconfirmed_issue import (
            PR_UNCONFIRMED_LABEL,
            resolve_pr_unconfirmed_label,
        )
        self.assertEqual(PR_UNCONFIRMED_LABEL, "harness:unconfirmed")
        self.assertEqual(resolve_pr_unconfirmed_label({}, {}), PR_UNCONFIRMED_LABEL)
        self.assertEqual(
            resolve_pr_unconfirmed_label(
                {"unconfirmed": {"labels": {"pr_unconfirmed": "  "}}}, {}
            ),
            PR_UNCONFIRMED_LABEL,
        )
        self.assertEqual(
            resolve_pr_unconfirmed_label(
                {"unconfirmed": {"labels": {"pr_unconfirmed": "cfg:x"}}},
                {"HARNESS_UNCONFIRMED_PR_LABEL": "env:y"},
            ),
            "env:y",
        )

    def test_garbage_env_falls_back_to_config(self) -> None:
        env = {
            "HARNESS_UNCONFIRMED_HAS_MERGE_ACCESS": "maybe",
            "HARNESS_UNCONFIRMED_MAX_ISSUES": "-5",
            "HARNESS_UNCONFIRMED_REQUEST_TIMEOUT": "abc",
            "HARNESS_UNCONFIRMED_EVIDENCE_LIMIT": "5",
            "META_REVIEW_APP_ID": "not-a-number-slug",
        }
        cfg = uw.load_config(load_fah_config(), environ=env)
        self.assertEqual(cfg.reviewer_app_ids, ())
        self.assertIs(cfg.has_merge_access, False)
        self.assertEqual(cfg.max_issues, uw.DEFAULT_MAX_ISSUES)
        self.assertEqual(cfg.request_timeout, uw.DEFAULT_REQUEST_TIMEOUT)
        self.assertEqual(cfg.evidence_limit, uw.DEFAULT_EVIDENCE_LIMIT)

    def test_invalid_redispatch_target_raises(self) -> None:
        with self.assertRaises(HarnessError):
            uw.load_config(
                {"owner": "o", "repos": {"manage": "m"}},
                environ={"HARNESS_UNCONFIRMED_REDISPATCH_TARGET": "../evil"},
            )

    def test_no_hardcoded_repo_literals_in_module(self) -> None:
        text = (ROOT / "scripts" / "unconfirmed_wiring.py").read_text(encoding="utf-8")
        self.assertNotIn("free-autonomy-harness/", text)
        self.assertNotIn("fah-manage-settings", text)


class MainTest(unittest.TestCase):
    def test_main_runs_cycle_with_env_repo(self) -> None:
        api = FakeAPI(
            issues=[make_issue()],
            pulls={"42": healthy_pull()},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: ok_review()},
        )
        env = {
            "GITHUB_REPOSITORY": CORE,
            "HARNESS_UNCONFIRMED_HAS_MERGE_ACCESS": "true",
            "HARNESS_UNCONFIRMED_REDISPATCH_TARGET": MANAGE,
            "META_REVIEW_APP_ID": REVIEWER_APP_ID,
        }
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            uw, "GitHub", return_value=api
        ), redirect_stdout(out):
            code = uw.main()
        self.assertEqual(code, 0)
        self.assertEqual(len(api.dispatch_posts()), 1)
        self.assertIn("scanned=1", out.getvalue())

    def test_main_fails_closed_without_repo(self) -> None:
        err = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(io.StringIO()):
            from contextlib import redirect_stderr

            with redirect_stderr(err):
                code = uw.main()
        self.assertEqual(code, 1)


class WorkflowTest(unittest.TestCase):
    WF = ROOT / ".github" / "workflows" / "unconfirmed.yml"

    def setUp(self) -> None:
        self.doc = yaml.safe_load(self.WF.read_text(encoding="utf-8"))
        self.on = self.doc.get("on", self.doc.get(True, {}))
        self.job = self.doc["jobs"]["unconfirmed"]

    def test_triggers_include_cron_and_manual(self) -> None:
        self.assertTrue(self.on.get("schedule"))
        self.assertIn("workflow_dispatch", self.on)

    def test_job_guarded_on_main_for_dispatch(self) -> None:
        condition = str(self.job.get("if") or "")
        self.assertIn("github.ref == 'refs/heads/main'", condition)
        self.assertIn("github.event_name != 'workflow_dispatch'", condition)

    def test_step_passes_trust_env_for_statuses_and_review(self) -> None:
        steps = self.job["steps"]
        runs = [s for s in steps if "scripts/unconfirmed_wiring.py" in (s.get("run") or "")]
        self.assertEqual(len(runs), 1)
        env = runs[0]["env"]
        self.assertEqual(env["HARNESS_BOT_LOGIN"], BOT_CREATOR)
        self.assertIn("META_REVIEW_APP_ID", env)
        self.assertIn("REVIEWER_APP_ID", env["META_REVIEW_APP_ID"])
        self.assertIn("VERIFY_REPO", env)

    def test_permissions_minimal_and_scoped_to_job(self) -> None:
        self.assertEqual(self.doc["permissions"], {"contents": "read"})
        self.assertEqual(
            self.job["permissions"], {"contents": "read", "issues": "write"}
        )

    def test_step_runs_wiring_script_with_token_and_env(self) -> None:
        steps = self.job["steps"]
        runs = [s for s in steps if "scripts/unconfirmed_wiring.py" in (s.get("run") or "")]
        self.assertEqual(len(runs), 1)
        env = runs[0]["env"]
        self.assertEqual(env["GH_TOKEN"], "${{ steps.app.outputs.token }}")
        self.assertEqual(env["GITHUB_REPOSITORY"], "${{ github.repository }}")
        # Никаких секретов провайдеров/LLM в этом workflow.
        text = self.WF.read_text(encoding="utf-8")
        self.assertNotIn("NVIDIA_API_KEY", text)
        self.assertNotIn("SUBQ_API_KEY", text)
        self.assertNotIn("toJSON(secrets)", text)


if __name__ == "__main__":
    unittest.main()
