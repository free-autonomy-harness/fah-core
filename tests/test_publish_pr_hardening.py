"""Hardening publish/pr.py по code review.

Каждый тест соответствует пункту review:
1. stale external success не разрешает merge (метка до dispatch, strict >,
   статус без created_at = stale, pending не выставился = merge запрещён);
2. выбор статуса контекста: max по created_at/id, а не first-match;
3. native CI: allowlist conclusion, skipped только осознанно, свои статусы
   исключаются по creator/app, check-runs/statuses пагинируются;
4. mergeable unknown опрашивается; merge 405/409 -> один retry-цикл;
5. update-branch на новый head без повторного verify не даёт success;
6. find_open_pr не переиспользует PR из fork'а;
7. после update-branch dirty/unknown на новом head не конфликт;
8. 409 и 405 различаются в merge.py;
9. wait_for_checks ретраит транзиентные ошибки и проверяет pr.state.
"""
from __future__ import annotations

import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from publish.merge import MergeConflictError, MergeError, merge_pr
from publish.pr import (
    CONTEXT,
    EXTERNAL_CONTEXT,
    ensure_up_to_date_branch,
    find_open_pr,
    wait_for_checks,
)
from scripts.common import GitHub, GitHubError, HarnessError

HARNESS_CREATOR = {"login": "free-autonomy-harness-bot[bot]"}
FOREIGN_CREATOR = {"login": "someone-else"}
NATIVE_CREATOR = {"login": "github-actions[bot]"}


def status(
    context: str,
    state: str,
    *,
    created_at: str | None = None,
    sid: int = 1,
    creator: dict | None = HARNESS_CREATOR,
) -> dict:
    item: dict = {"id": sid, "context": context, "state": state}
    if created_at is not None:
        item["created_at"] = created_at
    if creator is not None:
        item["creator"] = creator
    return item


def check_run(
    name: str,
    *,
    status_: str = "completed",
    conclusion: str | None = "success",
    app: dict | None = None,
    cid: int | None = None,
    completed_at: str | None = None,
) -> dict:
    item: dict = {
        "name": name,
        "status": status_,
        "conclusion": conclusion,
        "head_sha": "a" * 40,
        "details_url": "https://github.com/o/r/actions/runs/1/job/2",
    }
    if cid is not None:
        item["id"] = cid
    if completed_at is not None:
        item["completed_at"] = completed_at
    item["app"] = app if app is not None else {"id": 15368, "slug": "github-actions", "name": "GitHub Actions"}
    return item


def harness_success(sid: int = 10) -> dict:
    return status(CONTEXT, "success", sid=sid)


class FakeChecksApi:
    """Мини-стаб GitHub для wait_for_checks: статусы/чеки/состояние PR."""

    def __init__(
        self,
        *,
        statuses: list | None = None,
        checks: list | None = None,
        pr_state: str = "open",
        status_errors: list | None = None,
        check_errors: list | None = None,
    ) -> None:
        self.statuses = statuses or []
        self.checks = checks or []
        self.pr_state = pr_state
        self.status_errors = list(status_errors or [])
        self.check_errors = list(check_errors or [])
        self.pull_calls = 0

    def list_statuses(self, repo, sha):
        if self.status_errors:
            raise self.status_errors.pop(0)
        return list(self.statuses)

    def check_runs(self, repo, sha):
        if self.check_errors:
            raise self.check_errors.pop(0)
        return list(self.checks)

    def get_pull(self, repo, number):
        self.pull_calls += 1
        return {"number": number, "state": self.pr_state}


# ---------------------------------------------------------------- (1) stale external
class ExternalFreshnessTest(unittest.TestCase):
    def _wait(self, api, **kwargs):
        with mock.patch("publish.pr.time.sleep"):
            return wait_for_checks(
                api,
                "o/r",
                "a" * 40,
                require_native_ci=False,
                require_external=True,
                timeout=0.01,
                **kwargs,
            )

    def test_success_without_created_at_is_stale(self) -> None:
        api = FakeChecksApi(
            statuses=[
                harness_success(),
                status(EXTERNAL_CONTEXT, "success", sid=11),  # created_at нет
            ]
        )
        ok, message = self._wait(api, external_since="2026-12-05T12:00:58Z")
        self.assertFalse(ok)
        self.assertIn("external/verify", message)
        self.assertIn("created_at", message)

    def test_success_equal_to_marker_is_stale(self) -> None:
        api = FakeChecksApi(
            statuses=[
                harness_success(),
                status(
                    EXTERNAL_CONTEXT, "success",
                    created_at="2026-12-05T12:00:58Z", sid=11,
                ),
            ]
        )
        ok, message = self._wait(api, external_since="2026-12-05T12:00:58Z")
        self.assertFalse(ok)
        self.assertIn("external/verify", message)

    def test_success_strictly_after_marker_is_fresh(self) -> None:
        api = FakeChecksApi(
            statuses=[
                harness_success(),
                status(
                    EXTERNAL_CONTEXT, "success",
                    created_at="2026-12-05T12:00:59Z", sid=11,
                ),
            ]
        )
        ok, message = self._wait(api, external_since="2026-12-05T12:00:58Z")
        self.assertTrue(ok, message)

    def test_no_marker_means_external_never_counts(self) -> None:
        api = FakeChecksApi(
            statuses=[
                harness_success(),
                status(
                    EXTERNAL_CONTEXT, "success",
                    created_at="2026-12-05T12:01:37Z", sid=11,
                ),
            ]
        )
        ok, message = self._wait(api, external_since=None)
        self.assertFalse(ok)
        self.assertIn("no pending marker", message)

    def test_marker_captured_before_pending_and_dispatch(self) -> None:
        from publish import run as publish_run

        calls: list[str] = []
        gh = mock.Mock()
        gh.post.side_effect = lambda *a, **kw: calls.append("dispatch")
        with (
            mock.patch.object(
                publish_run, "set_status",
                side_effect=lambda *a, **kw: calls.append("pending") or {
                    "id": 1,
                    "created_at": "2026-12-05T12:00:58Z",
                },
            ),
            mock.patch.object(publish_run, "GitHub", return_value=gh),
            mock.patch.dict(os.environ, {"VERIFY_TOKEN": "t"}, clear=True),
        ):
            marker = publish_run.dispatch_external_verify(
                mock.Mock(), "o/t", "a" * 40,
                verify_repo="o/v", publish_url="u", target="t",
                run_id="1", issue=2,
            )
        # pending выставлен ДО dispatch, маркер взят из его created_at (+id)
        # (локальные часы не доказывают свежесть статуса).
        self.assertEqual(calls, ["pending", "dispatch"])
        self.assertEqual(marker, "2026-12-05T12:00:58Z#1")

    def test_marker_id_breaks_created_at_tie(self) -> None:
        # Одна секунда: success с большим id новее pending-маркера.
        api = FakeChecksApi(
            statuses=[
                harness_success(),
                status(
                    EXTERNAL_CONTEXT, "success",
                    created_at="2026-12-05T12:00:58Z", sid=12,
                ),
            ]
        )
        ok, message = self._wait(api, external_since="2026-12-05T12:00:58Z#11")
        self.assertTrue(ok, message)

    def test_pending_failure_forbids_merge(self) -> None:
        from publish import run as publish_run

        with (
            mock.patch.object(
                publish_run, "set_status", side_effect=HarnessError("boom")
            ),
            mock.patch.object(publish_run, "GitHub") as gh,
        ):
            with self.assertRaises(HarnessError) as ctx:
                publish_run.dispatch_external_verify(
                    mock.Mock(), "o/t", "a" * 40,
                    verify_repo="o/v", publish_url="u", target="t",
                    run_id="1", issue=2,
                )
        gh.assert_not_called()
        self.assertIn("merge is not allowed", str(ctx.exception))


# ------------------------------------------------------------- (2) latest status
class LatestStatusSelectionTest(unittest.TestCase):
    def test_newer_failure_wins_over_older_success(self) -> None:
        api = FakeChecksApi(
            statuses=[
                status(CONTEXT, "success", created_at="2026-12-05T12:00:00Z", sid=1),
                status(CONTEXT, "failure", created_at="2026-12-05T12:00:05Z", sid=2),
            ]
        )
        with mock.patch("publish.pr.time.sleep") as sleep:
            ok, message = wait_for_checks(
                api, "o/r", "a" * 40, require_native_ci=False
            )
        self.assertFalse(ok)
        self.assertIn("failed", message)
        sleep.assert_not_called()

    def test_id_breaks_created_at_tie(self) -> None:
        # Одинаковая секунда: новый success отличается только id.
        api = FakeChecksApi(
            statuses=[
                status(CONTEXT, "failure", created_at="2026-12-05T12:00:00Z", sid=1),
                status(CONTEXT, "success", created_at="2026-12-05T12:00:00Z", sid=2),
            ]
        )
        ok, message = wait_for_checks(api, "o/r", "a" * 40, require_native_ci=False)
        self.assertTrue(ok, message)

    def test_external_latest_pending_hides_old_success(self) -> None:
        api = FakeChecksApi(
            statuses=[
                harness_success(),
                status(
                    EXTERNAL_CONTEXT, "success",
                    created_at="2026-12-05T11:00:00Z", sid=1,
                ),
                status(
                    EXTERNAL_CONTEXT, "pending",
                    created_at="2026-12-05T12:00:59Z", sid=2,
                ),
            ]
        )
        with mock.patch("publish.pr.time.sleep"):
            ok, message = wait_for_checks(
                api, "o/r", "a" * 40,
                require_native_ci=False,
                require_external=True,
                external_since="2026-12-05T12:00:58Z",
                timeout=0.01,
            )
        self.assertFalse(ok)
        self.assertIn("external/verify", message)

    def test_newest_status_on_later_page_wins(self) -> None:
        # 101 статус: свежий success лежит последним (page 2 реального API).
        statuses = [
            status(CONTEXT, "failure", created_at="2026-12-05T12:00:00Z", sid=i)
            for i in range(1, 100)
        ]
        statuses.append(
            status(CONTEXT, "success", created_at="2026-12-05T12:01:00Z", sid=100)
        )
        statuses.append(
            status(CONTEXT, "success", created_at="2026-12-05T12:02:00Z", sid=101)
        )
        api = FakeChecksApi(statuses=statuses)
        ok, message = wait_for_checks(api, "o/r", "a" * 40, require_native_ci=False)
        self.assertTrue(ok, message)


# ------------------------------------------------------------ (3) native allowlist
class NativeAllowlistTest(unittest.TestCase):
    def _wait(self, api, **kwargs):
        kwargs.setdefault("timeout", 0.01)
        kwargs.setdefault("poll", 0)
        return wait_for_checks(api, "o/r", "a" * 40, require_native_ci=True, **kwargs)

    def test_skipped_only_fails_by_default(self) -> None:
        api = FakeChecksApi(
            statuses=[harness_success()],
            checks=[check_run("unit-test", conclusion="skipped")],
        )
        ok, message = self._wait(api)
        self.assertFalse(ok)
        self.assertIn("unit-test=skipped", message)

    def test_skipped_allowed_only_explicitly(self) -> None:
        api = FakeChecksApi(
            statuses=[harness_success()],
            checks=[check_run("unit-test", conclusion="skipped")],
        )
        ok, message = self._wait(api, allow_skipped=True)
        self.assertTrue(ok, message)

    def test_neutral_passes(self) -> None:
        api = FakeChecksApi(
            statuses=[harness_success()],
            checks=[check_run("unit-test", conclusion="neutral")],
        )
        ok, message = self._wait(api)
        self.assertTrue(ok, message)

    def test_unknown_conclusion_fails(self) -> None:
        api = FakeChecksApi(
            statuses=[harness_success()],
            checks=[check_run("unit-test", conclusion="something-new")],
        )
        ok, message = self._wait(api)
        self.assertFalse(ok)
        self.assertIn("unit-test=something-new", message)

    def test_missing_conclusion_fails(self) -> None:
        api = FakeChecksApi(
            statuses=[harness_success()],
            checks=[check_run("unit-test", conclusion=None)],
        )
        ok, message = self._wait(api)
        self.assertFalse(ok)
        self.assertIn("missing-conclusion", message)

    def test_own_status_excluded_by_creator_not_name(self) -> None:
        # Самый новый статус context'а от чужого creator'а не становится
        # harness/verify evidence: provenance важнее имени context.
        api = FakeChecksApi(
            statuses=[
                harness_success(),
                status("some/other", "failure", creator=HARNESS_CREATOR, sid=5),
                status(
                    CONTEXT, "failure", creator=FOREIGN_CREATOR,
                    created_at="2026-12-05T12:00:05Z", sid=20,
                ),
            ]
        )
        ok, message = self._wait(api)
        self.assertFalse(ok)
        self.assertIn("harness/verify", message)

    def test_native_commit_status_counts_with_creator(self) -> None:
        api = FakeChecksApi(
            statuses=[
                harness_success(),
                status("legacy/test-ci", "success", creator=NATIVE_CREATOR),
            ]
        )
        ok, message = self._wait(api)
        self.assertTrue(ok, message)

    def test_own_check_run_excluded_by_app(self) -> None:
        api = FakeChecksApi(
            statuses=[harness_success()],
            checks=[
                check_run(
                    "test-internal",
                    conclusion="failure",
                    app={"slug": "free-autonomy-harness-bot"},
                ),
                check_run("unit-test", conclusion="success"),
            ],
        )
        ok, message = self._wait(api)
        self.assertTrue(ok, message)

    def test_independent_reviewer_app_is_not_harness_owned(self) -> None:
        # App ревьюера не «наш»: его check-run нельзя исключать как harness.
        from publish.pr import is_harness_check_run

        self.assertFalse(
            is_harness_check_run(
                check_run(
                    "verify / meta-review",
                    app={"slug": "free-autonomy-harness-verify"},
                )
            )
        )
        self.assertTrue(
            is_harness_check_run(
                check_run(
                    "harness/verify",
                    app={"slug": "free-autonomy-harness-bot"},
                )
            )
        )

    def test_meta_review_failure_blocks_even_from_harness_app(self) -> None:
        # Исключение «своих» check-runs ограничено каналами: meta-review
        # публикует тот же App (free-autonomy-harness-bot), но его failure -
        # независимый гейт и обязан блокировать merge.
        api = FakeChecksApi(
            statuses=[harness_success()],
            checks=[
                check_run(
                    "meta-review",
                    conclusion="failure",
                    app={"slug": "free-autonomy-harness-bot"},
                ),
            ],
        )
        ok, message = self._wait(api)
        self.assertFalse(ok)
        self.assertIn("meta-review", message)

    def test_meta_review_latest_run_wins(self) -> None:
        # Старый failure не блокирует, если последний review успешен (retry).
        api = FakeChecksApi(
            statuses=[harness_success()],
            checks=[
                check_run("unit-test", conclusion="success"),
                check_run(
                    "meta-review",
                    conclusion="failure",
                    app={"slug": "free-autonomy-harness-bot"},
                    cid=1,
                    completed_at="2026-12-05T12:00:00Z",
                ),
                check_run(
                    "meta-review",
                    conclusion="success",
                    app={"slug": "free-autonomy-harness-bot"},
                    cid=2,
                    completed_at="2026-12-05T12:05:00Z",
                ),
            ],
        )
        ok, message = self._wait(api)
        self.assertTrue(ok, message)


# --------------------------------------------------------- (3) pagination in GH
class ApiPaginationTest(unittest.TestCase):
    def test_list_statuses_walks_all_pages(self) -> None:
        gh = GitHub(token="t")
        pages = {
            1: [{"id": i} for i in range(100)],
            2: [{"id": 100}, {"id": 101}],
        }

        def fake_get(path, **kwargs):
            page = int(path.rsplit("page=", 1)[1])
            return pages[page]

        with mock.patch.object(gh, "get", side_effect=fake_get) as get:
            result = gh.list_statuses("o/r", "a" * 40)
        self.assertEqual(len(result), 102)
        self.assertEqual(get.call_count, 2)

    def test_check_runs_walks_all_pages(self) -> None:
        gh = GitHub(token="t")
        pages = {
            1: {"total_count": 101, "check_runs": [{"id": i} for i in range(100)]},
            2: {"total_count": 101, "check_runs": [{"id": 100}]},
        }

        def fake_get(path, **kwargs):
            page = int(path.rsplit("page=", 1)[1])
            return pages[page]

        with mock.patch.object(gh, "get", side_effect=fake_get) as get:
            result = gh.check_runs("o/r", "a" * 40)
        self.assertEqual(len(result), 101)
        self.assertEqual(get.call_count, 2)


# ------------------------------------------------------ (4)/(7) mergeable states
def pull(number: int, sha: str, state: str) -> dict:
    return {
        "number": number,
        "head": {"sha": sha, "ref": "harness/issue-1-continue"},
        "base": {"ref": "main", "sha": "f" * 40},
        "mergeable_state": state,
    }


class MergeableStateTest(unittest.TestCase):
    class Api:
        def __init__(self, states: list[dict], put_error: Exception | None = None):
            self.states = list(states)
            self.put_calls: list[tuple[str, dict]] = []
            self.put_error = put_error

        def get_pull(self, repo, number):
            if len(self.states) > 1:
                return self.states.pop(0)
            return self.states[0]

        def put(self, path, data=None):
            self.put_calls.append((path, data or {}))
            if self.put_error is not None:
                raise self.put_error
            return {"message": "Updating pull request branch."}

    def test_unknown_is_polled_until_definite(self) -> None:
        api = self.Api([pull(7, "a" * 40, "unknown"), pull(7, "a" * 40, "unknown"),
                        pull(7, "a" * 40, "clean")])
        with mock.patch("publish.pr.time.sleep"):
            head, pr = ensure_up_to_date_branch(
                api, "o/t", pull(7, "a" * 40, "unknown"), head="a" * 40, poll=0
            )
        self.assertEqual(head, "a" * 40)
        self.assertEqual(api.put_calls, [])
        self.assertEqual(pr["mergeable_state"], "clean")

    def test_unknown_timeout_proceeds_to_merge_api(self) -> None:
        api = self.Api([pull(7, "a" * 40, "unknown")])
        head, _ = ensure_up_to_date_branch(
            api, "o/t", pull(7, "a" * 40, "unknown"), head="a" * 40, timeout=0
        )
        self.assertEqual(head, "a" * 40)
        self.assertEqual(api.put_calls, [])

    def test_new_head_with_unknown_state_is_not_a_conflict(self) -> None:
        api = self.Api([
            pull(7, "a" * 40, "dirty"),
            pull(7, "b" * 40, "unknown"),
        ])
        with mock.patch("publish.pr.time.sleep"):
            head, _ = ensure_up_to_date_branch(
                api, "o/t", pull(7, "a" * 40, "dirty"), head="a" * 40, poll=0
            )
        self.assertEqual(head, "b" * 40)

    def test_new_head_with_dirty_state_is_not_a_conflict(self) -> None:
        api = self.Api([
            pull(7, "a" * 40, "dirty"),
            pull(7, "b" * 40, "dirty"),
        ])
        with mock.patch("publish.pr.time.sleep"):
            head, _ = ensure_up_to_date_branch(
                api, "o/t", pull(7, "a" * 40, "dirty"), head="a" * 40, poll=0
            )
        self.assertEqual(head, "b" * 40)

    def test_force_422_is_not_a_rejection(self) -> None:
        api = self.Api(
            [pull(7, "a" * 40, "clean")],
            put_error=GitHubError(422, "Update is not allowed", "url"),
        )
        head, _ = ensure_up_to_date_branch(
            api, "o/t", pull(7, "a" * 40, "clean"),
            head="a" * 40, force=True, poll=0,
        )
        self.assertEqual(head, "a" * 40)

    def test_force_keeps_head_when_head_does_not_change(self) -> None:
        # Accepted update-branch, но head тот же: retry-цикл не должен
        # падать по таймауту, окончательный вердикт даст merge.
        api = self.Api([pull(7, "a" * 40, "clean")])
        head, _ = ensure_up_to_date_branch(
            api, "o/t", pull(7, "a" * 40, "clean"),
            head="a" * 40, force=True, timeout=0, poll=0,
        )
        self.assertEqual(head, "a" * 40)


# ------------------------------------------------------------------ (6) fork PR
class FindOpenPrTest(unittest.TestCase):
    def test_fork_pr_is_not_reused(self) -> None:
        api = mock.Mock()
        api.list_pulls.return_value = [
            {
                "number": 9,
                "head": {
                    "ref": "harness/issue-1-123",
                    "repo": {"full_name": "someone/harness-sandbox"},
                },
                "base": {"ref": "main"},
            }
        ]
        self.assertIsNone(
            find_open_pr(api, "org/harness-sandbox", head="harness/issue-1-123", base="main")
        )

    def test_same_repo_pr_is_reused_even_with_owner_prefix(self) -> None:
        api = mock.Mock()
        api.list_pulls.return_value = [
            {
                "number": 9,
                "head": {
                    "ref": "org:harness/issue-1-123",
                    "repo": {"full_name": "Org/Harness-Sandbox"},
                },
                "base": {"ref": "main"},
            }
        ]
        pr = find_open_pr(
            api, "org/harness-sandbox", head="harness/issue-1-123", base="main"
        )
        self.assertIsNotNone(pr)
        self.assertEqual(pr["number"], 9)

    def test_deleted_head_repo_is_not_reused(self) -> None:
        api = mock.Mock()
        api.list_pulls.return_value = [
            {
                "number": 9,
                "head": {"ref": "harness/issue-1-123", "repo": None},
                "base": {"ref": "main"},
            }
        ]
        self.assertIsNone(
            find_open_pr(api, "org/harness-sandbox", head="harness/issue-1-123", base="main")
        )


# ------------------------------------------------------------- (8) merge 405/409
class _MergeApi:
    """Мини-стаб GitHub для merge_pr: валидный PR + очередь ответов merge."""

    def __init__(self, merge_effects: list, *, put_error: Exception | None = None):
        self.merge_effects = list(merge_effects)
        self.put_error = put_error
        self.merge_calls = 0
        self.put_calls = 0

    def get_pull(self, repo, number):
        return {
            "number": number,
            "head": {"sha": "a" * 40, "ref": "harness/issue-1-777"},
            "base": {"ref": "main"},
            "mergeable_state": "clean",
        }

    def put(self, path, data=None):
        self.put_calls += 1
        if self.put_error is not None:
            raise self.put_error
        return {"message": "Updating pull request branch."}

    def merge_pull(self, repo, number, sha, **kwargs):
        self.merge_calls += 1
        effect = (
            self.merge_effects.pop(0)
            if len(self.merge_effects) > 1
            else self.merge_effects[0]
        )
        if isinstance(effect, Exception):
            raise effect
        return effect


class MergeErrorsTest(unittest.TestCase):
    def _merge(self, api):
        with mock.patch("publish.merge.time.sleep") as sleep:
            with self.assertRaises(MergeError) as ctx:
                merge_pr(api, "o/r", 7, "a" * 40)
        return ctx.exception, sleep

    def test_405_is_distinguished_then_main_loop_gives_up(self) -> None:
        # main-цикл делает MERGE_ATTEMPTS попыток с update-branch между ними;
        # исчерпав их, отдаёт MergeError с типизированной причиной.
        api = _MergeApi(
            [GitHubError(405, "Merge not allowed: required status check is expected", "url")],
            put_error=GitHubError(422, "branch is already up to date", "url"),
        )
        exc, sleep = self._merge(api)
        self.assertEqual(exc.status, 405)
        self.assertIn("status check", exc.reason)
        self.assertIsInstance(exc, MergeConflictError)
        self.assertEqual(api.merge_calls, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_409_is_distinguished(self) -> None:
        api = _MergeApi(
            [GitHubError(409, "Head branch was modified. Review and try the merge again.", "url")],
            put_error=GitHubError(422, "branch is already up to date", "url"),
        )
        exc, _ = self._merge(api)
        self.assertEqual(exc.status, 409)
        self.assertIn("head branch was modified", exc.reason)

    def test_405_after_partial_merge_returns_merged(self) -> None:
        # GitHub отвечает 405 и на уже смерженный PR (параллельный прогон):
        # _merged_pull обязан вернуть merge-результат, а не MergeError.
        api = _MergeApi([GitHubError(405, "Merge not allowed", "url")])
        api.get_pull = lambda repo, number: {
            "number": number,
            "state": "closed",
            "merged": True,
            "merge_commit_sha": "c" * 40,
            "head": {"sha": "a" * 40, "ref": "harness/issue-1-777"},
            "base": {"ref": "main"},
            "mergeable_state": "clean",
        }
        with mock.patch("publish.merge.time.sleep"):
            result = merge_pr(api, "o/r", 7, "a" * 40)
        self.assertTrue(result["merged"])
        self.assertTrue(result["already_merged"])
        self.assertEqual(result["sha"], "c" * 40)

    def test_422_is_fatal_without_retry(self) -> None:
        api = _MergeApi([GitHubError(422, "Validation failed", "url")])
        exc, sleep = self._merge(api)
        self.assertEqual(exc.status, 422)
        sleep.assert_not_called()
        self.assertEqual(api.merge_calls, 1)

    def test_5xx_is_retried_then_succeeds(self) -> None:
        api = _MergeApi(
            [GitHubError(502, "bad gateway", "url"), {"merged": True, "sha": "b" * 40}],
            put_error=GitHubError(422, "branch is already up to date", "url"),
        )
        with mock.patch("publish.merge.time.sleep"):
            result = merge_pr(api, "o/r", 7, "a" * 40)
        self.assertTrue(result["merged"])
        self.assertEqual(api.merge_calls, 2)


# ------------------------------------------------------ (9) transient + pr.state
class WaitTransientTest(unittest.TestCase):
    def test_transient_network_error_is_retried(self) -> None:
        api = FakeChecksApi(
            statuses=[harness_success()],
            status_errors=[HarnessError("network error for url: reset")],
        )
        with mock.patch("publish.pr.time.sleep"):
            ok, message = wait_for_checks(
                api, "o/r", "a" * 40, require_native_ci=False
            )
        self.assertTrue(ok, message)

    def test_transient_502_is_retried(self) -> None:
        api = FakeChecksApi(
            statuses=[harness_success()],
            check_errors=[GitHubError(502, "bad gateway", "url")],
        )
        with mock.patch("publish.pr.time.sleep"):
            ok, message = wait_for_checks(
                api, "o/r", "a" * 40, require_native_ci=False
            )
        self.assertTrue(ok, message)

    def test_non_transient_404_is_not_retried(self) -> None:
        api = FakeChecksApi(
            statuses=[harness_success()],
            status_errors=[GitHubError(404, "not found", "url")],
        )
        with mock.patch("publish.pr.time.sleep"):
            ok, message = wait_for_checks(
                api, "o/r", "a" * 40, require_native_ci=False
            )
        self.assertFalse(ok)
        self.assertIn("cannot read checks", message)

    def test_closed_pr_fails_fast(self) -> None:
        api = FakeChecksApi(statuses=[harness_success()], pr_state="closed")
        with mock.patch("publish.pr.time.sleep") as sleep:
            ok, message = wait_for_checks(
                api, "o/r", "a" * 40, require_native_ci=False, pr_number=7
            )
        self.assertFalse(ok)
        self.assertIn("closed", message)
        sleep.assert_not_called()
        self.assertEqual(api.pull_calls, 1)


# ------------------------------------------- (5) update-branch -> verify -> status
class PublishIntegrationTest(unittest.TestCase):
    """Сквозные сценарии publish: update-branch -> recheck -> status/merge."""

    OK_REPORT = {"ok": True, "checks": [{"name": "t", "ok": True}]}
    BAD_REPORT = {
        "ok": False,
        "checks": [{"name": "t", "ok": False, "exit_code": 1}],
    }

    def _run_publish(
        self,
        *,
        pulls: list[dict],
        verify_side_effect: list[dict],
        merge_side_effect: list,
        wait_return: tuple[bool, str] = (True, "ok"),
    ):
        from contextlib import ExitStack

        from publish import run as publish_run

        core = mock.Mock()
        core.issue_comments.return_value = []
        target = mock.Mock()
        core.get_issue.return_value = {
            "number": 66,
            "title": "[console] P6.4",
            "body": "",
            "labels": [{"name": "harness:continue"}, {"name": "target:sandbox"}],
        }
        queue = list(pulls)

        def get_pull(repo, number):
            return queue.pop(0) if len(queue) > 1 else queue[0]

        target.get_pull.side_effect = get_pull
        target.put.return_value = {"message": "Updating pull request branch."}
        target.pull_files.return_value = [{"filename": "x.py"}]

        def fake_get(path, *args, **kwargs):
            if "/compare/" in str(path):
                return {"status": "ahead"}
            return {}

        target.get.side_effect = fake_get
        args = SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=66, run_id="777"
        )
        env = {
            "ISSUE_REPO": "o/core",
            "TARGET_REPO": "free-autonomy-harness/harness-sandbox",
            "TARGET_TOKEN": "target-token",
            "CORE_TOKEN": "core-token",
        }
        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            stack.enter_context(
                mock.patch.object(publish_run, "GitHub", side_effect=[core, target])
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_meta",
                    return_value={"base_sha": "a" * 40, "route": "test"},
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "validate_meta"))
            stack.enter_context(
                mock.patch.object(
                    publish_run, "load_patch", return_value=Path("patch.diff")
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "clone_target"))
            stack.enter_context(mock.patch.object(publish_run, "apply_patch"))
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "take_state",
                    return_value={"iteration": 2, "finished": True, "plan": []},
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "has_staged_changes", return_value=False)
            )
            verify = stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "verify_in_copy",
                    side_effect=list(verify_side_effect),
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "find_open_pr", return_value=dict(pulls[0])
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "checkout_ref", return_value="b" * 40)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "git", return_value=mock.Mock(stdout="")
                )
            )
            stack.enter_context(
                mock.patch("publish.merge.git_ls_remote", return_value="b" * 40)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "guard_check",
                    return_value={
                        "ok": True,
                        "violations": [],
                        "requires_approval": False,
                        "approval_paths": [],
                        "files": [],
                    },
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "premerge_gate", return_value=(True, []))
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "dispatch_and_wait_meta_review",
                    return_value={"id": "88"},
                )
            )
            wait = stack.enter_context(
                mock.patch.object(
                    publish_run, "wait_for_checks", return_value=wait_return
                )
            )
            merge = stack.enter_context(
                mock.patch.object(publish_run, "merge_pr", side_effect=list(merge_side_effect))
            )
            stack.enter_context(
                mock.patch.object(publish_run, "wait_for_ref", return_value=True)
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "post_merge_verify",
                    return_value={"ok": True, "checks": []},
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "run_deployment_gate"))
            success = stack.enter_context(
                mock.patch.object(publish_run, "record_success")
            )
            failure = stack.enter_context(
                mock.patch.object(publish_run, "record_failure", return_value=1)
            )
            stack.enter_context(mock.patch.object(publish_run, "post_state"))
            stack.enter_context(mock.patch.object(publish_run, "upsert_progress"))
            stack.enter_context(
                mock.patch.object(publish_run, "changed_files", return_value=["x.py"])
            )
            with mock.patch("publish.pr.time.sleep"):
                result = publish_run.publish(args)
        return SimpleNamespace(
            result=result,
            verify=verify,
            wait=wait,
            merge=merge,
            success=success,
            failure=failure,
            target=target,
        )

    def test_failed_verify_on_new_head_blocks_success(self) -> None:
        # 1-й verify — до PR; 2-й — после update-branch на новом head
        # (recheck обязан упасть, success-статус не выставляется).
        outcome = self._run_publish(
            pulls=[pull(7, "a" * 40, "dirty"), pull(7, "b" * 40, "clean")],
            verify_side_effect=[self.OK_REPORT, self.BAD_REPORT],
            merge_side_effect=[{"sha": "c" * 40}],
        )
        self.assertEqual(outcome.result, 1)
        self.assertEqual(outcome.verify.call_count, 2)
        outcome.failure.assert_called_once()
        outcome.wait.assert_not_called()
        outcome.merge.assert_not_called()
        # success-статус на новый head не выставлен
        success_calls = [
            call
            for call in outcome.target.create_status.call_args_list
            if call.args[3] == "success"
        ]
        self.assertEqual(success_calls, [])

    def test_merge_405_keeps_pr_open(self) -> None:
        # MergeError (405) наследуется от MergeConflictError: publish обязан
        # оставить PR открытым, а не закрыть его как обычный сбой.
        from publish.merge import MergeError

        rejected = MergeError(
            "merge rejected (HTTP 405): required status checks are not satisfied",
            status=405,
            reason="required status checks are not satisfied",
            head="b" * 40,
        )
        outcome = self._run_publish(
            pulls=[pull(7, "a" * 40, "dirty"), pull(7, "b" * 40, "clean")],
            verify_side_effect=[self.OK_REPORT, self.OK_REPORT, self.OK_REPORT],
            merge_side_effect=[rejected],
        )
        self.assertEqual(outcome.result, 1)
        self.assertEqual(outcome.merge.call_count, 1)
        outcome.failure.assert_called_once()
        self.assertIs(outcome.failure.call_args.kwargs.get("keep_pr"), True)
        outcome.success.assert_not_called()


class EmptyPrGuardTest(unittest.TestCase):
    """A-16: empty-PR guard blocks reuse/push/merge when pr.head.sha == tip(base)."""

    def test_guard_blocks_when_head_equals_base_tip(self) -> None:
        from publish.pr import HeadSyncError, guard_non_empty_pr

        tip = "a" * 40
        api = mock.Mock()
        api.branch_sha.return_value = tip
        pr = {
            "number": 24,
            "head": {"sha": tip, "ref": "harness/issue-24-continue"},
            "base": {"ref": "main"},
        }
        with self.assertRaises(HeadSyncError) as ctx:
            guard_non_empty_pr(api, "o/target", pr, base_branch="main")
        self.assertEqual(ctx.exception.classification, "empty_pr")
        self.assertEqual(ctx.exception.head, tip)

    def test_publish_reuse_empty_pr_triggers_guard_and_never_merges(self) -> None:
        from contextlib import ExitStack
        import tempfile
        from types import SimpleNamespace

        from publish import run as publish_run

        tip = "a" * 40
        core = mock.Mock()
        core.issue_comments.return_value = []
        core.get_issue.return_value = {
            "number": 66,
            "title": "[console] P6.4",
            "body": "",
            "labels": [{"name": "harness:continue"}, {"name": "target:sandbox"}],
        }
        target = mock.Mock()
        target.branch_sha.return_value = tip
        empty_pr = {
            "number": 24,
            "head": {"sha": tip, "ref": "harness/issue-66-continue"},
            "base": {"ref": "main", "sha": tip},
            "mergeable_state": "clean",
            "html_url": "https://github.com/o/target/pull/24",
        }
        args = SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=66, run_id="777"
        )
        env = {
            "ISSUE_REPO": "o/core",
            "TARGET_REPO": "free-autonomy-harness/harness-sandbox",
            "TARGET_TOKEN": "target-token",
            "CORE_TOKEN": "core-token",
        }
        with ExitStack() as stack:
            tmpdir = stack.enter_context(tempfile.TemporaryDirectory())
            patch_file = Path(tmpdir) / "patch.diff"
            patch_file.write_text("diff --git a/x.py b/x.py\n", encoding="utf-8")
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            stack.enter_context(
                mock.patch.object(publish_run, "GitHub", side_effect=[core, target])
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_meta",
                    return_value={"base_sha": tip, "route": "test"},
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "validate_meta"))
            stack.enter_context(
                mock.patch.object(
                    publish_run, "load_patch", return_value=patch_file
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "clone_target"))
            stack.enter_context(mock.patch.object(publish_run, "apply_patch"))
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "take_state",
                    return_value={"iteration": 2, "finished": True, "plan": []},
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "has_staged_changes", return_value=True)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "changed_files", return_value=["x.py"])
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "git", return_value=mock.Mock(stdout="")
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "guard_check",
                    return_value={
                        "ok": True,
                        "violations": [],
                        "requires_approval": False,
                        "approval_paths": [],
                        "files": ["x.py"],
                    },
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "verify_in_copy",
                    return_value={"ok": True, "checks": [{"name": "t", "ok": True}]},
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "commit_all"))
            stack.enter_context(
                mock.patch.object(publish_run, "head_sha", return_value="b" * 40)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "find_open_pr", return_value=empty_pr)
            )
            push = stack.enter_context(
                mock.patch.object(publish_run, "push_branch")
            )
            merge = stack.enter_context(
                mock.patch.object(publish_run, "merge_pr")
            )
            transient = stack.enter_context(
                mock.patch.object(publish_run, "record_transient", return_value=1)
            )
            failure = stack.enter_context(
                mock.patch.object(publish_run, "record_failure", return_value=1)
            )
            result = publish_run.publish(args)

        self.assertEqual(result, 1)
        push.assert_not_called()
        merge.assert_not_called()
        failure.assert_not_called()
        transient.assert_called_once()
        self.assertIn("empty PR guard", transient.call_args.args[3])


if __name__ == "__main__":
    unittest.main()
