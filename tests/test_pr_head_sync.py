"""A-13 exact-SHA head sync publisher'а (инцидент fain PR#24).

Спека: docs/plan/EXACT_SHA_RACE_SPEC.md §5.5.  Карта кейсов:
TC1-TC6, TC8, TC9 (gate+publish), TC10, TC14 -> этот файл;
TC7 (kernel guard) -> также tests/test_kernel_auto_merge.py;
TC11 -> tests/test_push_branch_resume.py;
TC12-TC13 -> tests/test_update_branch.py.

Инцидент: после собственного push (`e0a0a7`) свежий GET /pulls вернул
pre-push head (`e4d08`), publisher затёр им только что запушенный SHA и
отправил external/meta-review на stale SHA; ревьюер корректно fail-closed,
а PR был закрыт как обычная ошибка.  Фикс: authoritative head = remote git
+ PR API (двойная стабильная читка), transient/reviewer-unavailable не
закрывают PR и не инкрементируют счётчик ошибок.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from publish import run as publish_run
from publish.merge import merge_pr
from publish.pr import (
    HeadSyncError,
    TransientHeadError,
    classify_head,
    ensure_up_to_date_branch,
    resolve_authoritative_head,
)
from scripts.common import (
    DEFAULT_BOT_LOGIN,
    GitHubError,
    HarnessError,
    state_comment,
)
from scripts.premerge_gate import (
    ReviewerUnavailableError,
    dispatch_and_wait_meta_review,
)

BRANCH = "harness/issue-294-continue"
PUBLISH_BRANCH = "harness/issue-66-continue"
PUSHED = "e0a0a7b6" + "1" * 32
STALE = "e4d08a38" + "2" * 32
TIP = "c0ffee00" + "3" * 32
REVIEW_APP = "4242"


def pull(number: int, head: str, ref: str = BRANCH, state: str = "open") -> dict:
    return {
        "number": number,
        "state": state,
        "mergeable_state": "clean",
        "head": {"sha": head, "ref": ref},
        "html_url": f"https://github.com/o/target/pull/{number}",
    }


class PullApi:
    """GET /pulls: очередь ответов (последний повторяется); compare: relation."""

    def __init__(
        self,
        heads: list[str],
        *,
        relation: str = "diverged",
        ref: str = BRANCH,
        state: str = "open",
    ) -> None:
        self.heads = list(heads)
        self.relation = relation
        self.ref = ref
        self.state = state
        self.get_calls = 0
        self.compare_calls: list[str] = []
        self.writes: list[tuple[str, dict]] = []

    def get_pull(self, repo, number):
        self.get_calls += 1
        head = self.heads.pop(0) if len(self.heads) > 1 else self.heads[0]
        return pull(number, head, self.ref, self.state)

    def get(self, path):
        self.compare_calls.append(path)
        return {"status": self.relation}

    def put(self, path, payload=None):
        self.writes.append((path, payload or {}))
        return {}

    def post(self, path, payload=None):
        self.writes.append((path, payload or {}))
        return {}


class ResolveAuthoritativeHeadTest(unittest.TestCase):
    """TC1-TC6: таксономия exact/stale/ff/rewind/diverged на уровне резолвера."""

    def test_tc1_exact_requires_two_stable_reads_without_redispatch(self) -> None:
        api = PullApi([PUSHED])
        remote = mock.Mock(return_value=PUSHED)
        head, fresh, classification = resolve_authoritative_head(
            api,
            "o/target",
            {"number": 24},
            pushed_sha=PUSHED,
            branch=BRANCH,
            timeout=1,
            poll=0,
            ls_remote=remote,
        )
        self.assertEqual(head, PUSHED)
        self.assertEqual(fresh["head"]["sha"], PUSHED)
        self.assertEqual(classification, "exact")
        # Двойная контрольная читка API и remote, а не доверие одному ответу.
        self.assertEqual(api.get_calls, 2)
        self.assertEqual(remote.call_count, 2)
        self.assertEqual(api.writes, [])
        self.assertEqual(api.compare_calls, [])

    def test_tc2_stale_api_first_response_polls_to_pushed_sha(self) -> None:
        # Инцидент-регресс: первый GET /pulls после push отдаёт pre-push head.
        api = PullApi([STALE, PUSHED, PUSHED])
        remote = mock.Mock(return_value=PUSHED)
        head, _fresh, classification = resolve_authoritative_head(
            api,
            "o/target",
            {"number": 24},
            pushed_sha=PUSHED,
            branch=BRANCH,
            timeout=1,
            poll=0,
            ls_remote=remote,
        )
        self.assertEqual(head, PUSHED)
        self.assertEqual(classification, "stale_api")
        self.assertGreaterEqual(api.get_calls, 3)
        self.assertEqual(api.writes, [])

    def test_tc3_stale_api_until_timeout_is_transient_without_side_effects(self) -> None:
        api = PullApi([STALE])
        remote = mock.Mock(return_value=PUSHED)
        with self.assertRaises(HeadSyncError) as ctx:
            resolve_authoritative_head(
                api,
                "o/target",
                {"number": 24},
                pushed_sha=PUSHED,
                branch=BRANCH,
                timeout=0.05,
                poll=0,
                ls_remote=remote,
            )
        exc = ctx.exception
        self.assertIsInstance(exc, TransientHeadError)
        self.assertEqual(exc.classification, "stale_api")
        self.assertEqual(exc.api_head, STALE)
        self.assertEqual(exc.remote_tip, PUSHED)
        # Никаких записей в ветку/PR: только чтения.
        self.assertEqual(api.writes, [])

    def test_tc4_ff_advance_returns_new_tip_after_api_catches_up(self) -> None:
        api = PullApi([PUSHED, TIP, TIP], relation="ahead")
        remote = mock.Mock(return_value=TIP)
        head, fresh, classification = resolve_authoritative_head(
            api,
            "o/target",
            {"number": 24},
            pushed_sha=PUSHED,
            branch=BRANCH,
            timeout=1,
            poll=0,
            ls_remote=remote,
        )
        self.assertEqual(head, TIP)
        self.assertEqual(fresh["head"]["sha"], TIP)
        self.assertEqual(classification, "ff_advance")
        self.assertTrue(api.compare_calls, "ancestry должна проверяться через compare")
        self.assertEqual(api.writes, [])

    def test_tc5_diverged_fails_closed_without_force(self) -> None:
        api = PullApi([TIP], relation="diverged")
        remote = mock.Mock(return_value=TIP)
        with self.assertRaises(HeadSyncError) as ctx:
            resolve_authoritative_head(
                api,
                "o/target",
                {"number": 24},
                pushed_sha=PUSHED,
                branch=BRANCH,
                timeout=1,
                poll=0,
                ls_remote=remote,
            )
        self.assertEqual(ctx.exception.classification, "diverged")
        self.assertEqual(api.writes, [])

    def test_tc6_rewind_fails_closed_without_force(self) -> None:
        # remote tip — предок pushed (ветку откатили назад).
        api = PullApi([PUSHED], relation="behind")
        remote = mock.Mock(return_value=STALE)
        with self.assertRaises(HeadSyncError) as ctx:
            resolve_authoritative_head(
                api,
                "o/target",
                {"number": 24},
                pushed_sha=PUSHED,
                branch=BRANCH,
                timeout=1,
                poll=0,
                ls_remote=remote,
            )
        self.assertEqual(ctx.exception.classification, "rewind")
        self.assertEqual(api.writes, [])

    def test_closed_pr_or_foreign_branch_fails_closed(self) -> None:
        closed = PullApi([PUSHED], state="closed")
        with self.assertRaises(HeadSyncError) as ctx:
            resolve_authoritative_head(
                closed,
                "o/target",
                {"number": 24},
                pushed_sha=PUSHED,
                branch=BRANCH,
                timeout=1,
                poll=0,
                ls_remote=mock.Mock(return_value=PUSHED),
            )
        self.assertEqual(ctx.exception.classification, "pr_closed")

        redirected = PullApi([PUSHED], ref="harness/other")
        with self.assertRaises(HeadSyncError) as ctx:
            resolve_authoritative_head(
                redirected,
                "o/target",
                {"number": 24},
                pushed_sha=PUSHED,
                branch=BRANCH,
                timeout=1,
                poll=0,
                ls_remote=mock.Mock(return_value=PUSHED),
            )
        self.assertEqual(ctx.exception.classification, "branch_mismatch")

    def test_classify_head_taxonomy_is_pure_and_fails_closed(self) -> None:
        self.assertEqual(classify_head(PUSHED, PUSHED, PUSHED), "exact")
        self.assertEqual(classify_head(PUSHED, STALE, PUSHED), "stale_api")
        self.assertEqual(
            classify_head(PUSHED, STALE, TIP, relation="ahead"), "ff_advance"
        )
        self.assertEqual(
            classify_head(PUSHED, PUSHED, STALE, relation="behind"), "rewind"
        )
        self.assertEqual(
            classify_head(PUSHED, TIP, TIP, relation="diverged"), "diverged"
        )
        # Неизвестная ancestry не может стать fast-forward.
        self.assertEqual(classify_head(PUSHED, TIP, TIP), "diverged")


class FakeVerify:
    def __init__(self) -> None:
        self.posts: list[tuple[str, dict]] = []

    def post(self, path: str, payload: dict) -> None:
        self.posts.append((path, payload))


def review_run(
    run_id: int,
    *,
    conclusion: str = "success",
    head_sha: str = "a" * 40,
    summary: str = "",
    title: str = "meta-review",
) -> dict:
    return {
        "id": run_id,
        "name": "meta-review",
        "status": "completed",
        "conclusion": conclusion,
        "head_sha": head_sha,
        "details_url": f"https://github.com/o/verify/actions/runs/{run_id}",
        "app": {"id": int(REVIEW_APP), "slug": "reviewer"},
        "output": {"title": title, "summary": summary},
    }


class GuardTarget:
    """API с get_pull: guard обязан сработать до траты review-run."""

    def __init__(
        self,
        run_sequences: list[list[dict]],
        *,
        pr_head: str = "a" * 40,
        ref: str = "harness/issue-7",
        state: str = "open",
        check_error: Exception | None = None,
    ) -> None:
        self.run_sequences = list(run_sequences)
        self.pr_head = pr_head
        self.ref = ref
        self.state = state
        self.check_error = check_error
        self.calls: list[tuple[str, str]] = []

    def get_pull(self, repo, number):
        return pull(number, self.pr_head, self.ref, self.state)

    def check_runs(self, repo, sha):
        self.calls.append((repo, sha))
        if self.check_error is not None:
            raise self.check_error
        if len(self.run_sequences) > 1:
            return self.run_sequences.pop(0)
        return self.run_sequences[0]


class GateHeadGuardTest(unittest.TestCase):
    """TC7, TC9, TC10: pre-dispatch guard и классификация review-исходов."""

    def _dispatch(self, target: GuardTarget, verify: FakeVerify, **kwargs):
        options = {
            "timeout": 1,
            "poll": 0,
            "reviewer_app_id": REVIEW_APP,
            "issue_repo": "o/target",
            "issue_number": 7,
            "head_ref": "harness/issue-7",
        }
        options.update(kwargs)
        with mock.patch("scripts.premerge_gate.GitHub", return_value=verify):
            return dispatch_and_wait_meta_review(
                target,
                "o/verify",
                "verify-token",
                "o/target",
                7,
                "a" * 40,
                **options,
            )

    def test_tc7_payload_head_not_pr_head_blocks_before_dispatch(self) -> None:
        target = GuardTarget([[]], pr_head="b" * 40)
        verify = FakeVerify()
        with self.assertRaises(HeadSyncError) as ctx:
            self._dispatch(target, verify)
        self.assertEqual(ctx.exception.classification, "stale_api")
        # Ревьюер не вызван и review-run не потрачен.
        self.assertEqual(verify.posts, [])
        self.assertEqual(target.calls, [])

    def test_tc7_closed_or_redirected_pr_blocks_before_dispatch(self) -> None:
        for target, classification in (
            (GuardTarget([[]], state="closed"), "pr_closed"),
            (GuardTarget([[]], ref="harness/other"), "branch_mismatch"),
        ):
            with self.subTest(classification=classification):
                verify = FakeVerify()
                with self.assertRaises(HeadSyncError) as ctx:
                    self._dispatch(target, verify)
                self.assertEqual(ctx.exception.classification, classification)
                self.assertEqual(verify.posts, [])
                self.assertEqual(target.calls, [])

    def test_tc9_check_run_read_failure_is_reviewer_unavailable(self) -> None:
        target = GuardTarget([[]], check_error=RuntimeError("502 bad gateway"))
        verify = FakeVerify()
        with self.assertRaises(ReviewerUnavailableError):
            self._dispatch(target, verify)
        # Недоступность до dispatch: review-run не тратится.
        self.assertEqual(verify.posts, [])

    def test_tc9_timeout_without_check_run_is_reviewer_unavailable(self) -> None:
        target = GuardTarget([[]])
        verify = FakeVerify()
        with self.assertRaisesRegex(ReviewerUnavailableError, "timeout"):
            self._dispatch(target, verify, timeout=0)

    def test_tc9_verdict_unavailable_output_is_not_a_reject(self) -> None:
        # Реальный формат fah-verify@main: title "meta-review: reviewer
        # unavailable" и summary с markdown-backticks вокруг вердикта.
        unavailable = review_run(
            11,
            conclusion="failure",
            title="meta-review: reviewer unavailable",
            summary="Verdict: `unavailable` ",
        )
        target = GuardTarget([[], [unavailable]])
        verify = FakeVerify()
        with self.assertRaises(ReviewerUnavailableError):
            self._dispatch(target, verify)
        self.assertEqual(len(verify.posts), 1)

    def test_tc9_title_only_reviewer_unavailable_is_not_a_reject(self) -> None:
        unavailable = review_run(
            11,
            conclusion="failure",
            title="meta-review: reviewer unavailable",
        )
        target = GuardTarget([[], [unavailable]])
        verify = FakeVerify()
        with self.assertRaises(ReviewerUnavailableError):
            self._dispatch(target, verify)
        self.assertEqual(len(verify.posts), 1)

    def test_tc9_legacy_unavailable_spellings_still_match(self) -> None:
        for summary in ("verdict=unavailable: no model", "verdict: unavailable"):
            with self.subTest(summary=summary):
                unavailable = review_run(
                    11, conclusion="failure", summary=summary
                )
                target = GuardTarget([[], [unavailable]])
                verify = FakeVerify()
                with self.assertRaises(ReviewerUnavailableError):
                    self._dispatch(target, verify)

    def test_tc9_non_unavailable_output_still_fails(self) -> None:
        # reject/auth/error не становятся transient: PR не должен переживать
        # настоящий отказ ревьюера как "unavailable".
        for summary in (
            "verdict: reject; reasons: bad diff",
            "auth error: bad credentials",
            "reviewer error: model returned 500",
        ):
            with self.subTest(summary=summary):
                failed = review_run(11, conclusion="failure", summary=summary)
                target = GuardTarget([[], [failed]])
                verify = FakeVerify()
                with self.assertRaises(HarnessError) as ctx:
                    self._dispatch(target, verify)
                self.assertNotIsInstance(
                    ctx.exception, ReviewerUnavailableError
                )
                self.assertIn("meta-review failed", str(ctx.exception))
                self.assertEqual(len(verify.posts), 1)

    def test_tc10_reject_on_exact_sha_is_not_retried(self) -> None:
        rejected = review_run(
            11, conclusion="failure", summary="verdict: reject; reasons: bad diff"
        )
        target = GuardTarget([[], [rejected]])
        verify = FakeVerify()
        with self.assertRaises(HarnessError) as ctx:
            self._dispatch(target, verify)
        self.assertNotIsInstance(
            ctx.exception, (HeadSyncError, ReviewerUnavailableError)
        )
        self.assertIn("meta-review failed", str(ctx.exception))
        # Cached-reject политика: ровно один dispatch, без авто-повтора.
        self.assertEqual(len(verify.posts), 1)


class PublishHeadSyncFlowTest(unittest.TestCase):
    """TC3/TC4/TC8/TC9 на уровне publish(): reuse PR, push, sync, review, merge."""

    ISSUE_REPO = "o/core"
    TARGET_REPO = "o/fain"
    BRANCH = "harness/issue-66-continue"

    def _target(self, heads: list[str]) -> mock.Mock:
        """get_pull отдаёт очередь head'ов, последний повторяется."""
        target = mock.Mock()
        target.pull_files.return_value = [{"filename": "x.py"}]
        queue = list(heads)

        def get_pull(repo, number):
            head = queue.pop(0) if len(queue) > 1 else queue[0]
            return pull(number, head, PUBLISH_BRANCH)

        target.get_pull.side_effect = get_pull
        return target

    def _publish(
        self,
        target: mock.Mock,
        *,
        existing_pr: dict,
        extra: dict | None = None,
        manifest: dict | None = None,
        env_extra: dict | None = None,
        ls_remote: str = PUSHED,
    ) -> dict[str, mock.Mock]:
        core = mock.Mock()
        core.get_variable.return_value = "0"
        core.issue_comments.return_value = []
        core.get_issue.return_value = {
            "number": 66,
            "title": "[fain] stage A",
            "body": "",
            "labels": [{"name": "harness:continue"}, {"name": "target:fain"}],
        }
        args = SimpleNamespace(
            artifact_dir="artifact", target="fain", issue=66, run_id="777"
        )
        manifest_data = {"base_sha": "a" * 40, "route": "test"}
        manifest_data.update(manifest or {})
        env = {
            "ISSUE_REPO": self.ISSUE_REPO,
            "TARGET_REPO": self.TARGET_REPO,
            "TARGET_TOKEN": "target-token",
            "CORE_TOKEN": "core-token",
        }
        env.update(env_extra or {})
        mocks: dict[str, mock.Mock] = {}
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            args.artifact_dir = tmp
            patch_file = Path(tmp) / "patch.diff"
            patch_file.write_text("diff --git a/x b/x\n", encoding="utf-8")
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            verify_client = mock.Mock(name="verify_client")
            stack.enter_context(
                mock.patch.object(
                    publish_run, "GitHub", side_effect=[core, target, verify_client]
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "load_target",
                    return_value={
                        "repo": "o/fain",
                        "branch": "main",
                        "alias": "fain",
                        **(manifest or {}),
                    },
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "load_meta", return_value=manifest_data)
            )
            stack.enter_context(mock.patch.object(publish_run, "validate_meta"))
            stack.enter_context(
                mock.patch.object(publish_run, "load_patch", return_value=patch_file)
            )
            stack.enter_context(mock.patch.object(publish_run, "clone_target"))
            stack.enter_context(mock.patch.object(publish_run, "apply_patch"))
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "take_state",
                    return_value={"iteration": 2, "finished": True, "plan": ["fix"]},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "has_staged_changes", return_value=True
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "verify_in_copy",
                    return_value={"ok": True, "checks": [{"name": "t", "ok": True}]},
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
                        "files": [],
                    },
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "find_open_pr", return_value=existing_pr)
            )
            stack.enter_context(mock.patch.object(publish_run, "commit_all"))
            stack.enter_context(
                mock.patch.object(publish_run, "head_sha", return_value=PUSHED)
            )
            stack.enter_context(
                mock.patch.object(publish_run, "push_branch", return_value=PUSHED)
            )
            stack.enter_context(mock.patch.object(publish_run, "refresh_pr_body"))
            stack.enter_context(
                mock.patch.object(publish_run, "checkout_ref", return_value=PUSHED)
            )
            # recheck_updated_head после смены head перечитывает diff через git
            # на реальном clone; в unit-тесте clone_target замокан.
            stack.enter_context(
                mock.patch.object(
                    publish_run, "git", return_value=mock.Mock(stdout="")
                )
            )
            stack.enter_context(
                mock.patch("publish.merge.git_ls_remote", return_value=ls_remote)
            )
            mocks["wait"] = stack.enter_context(
                mock.patch.object(
                    publish_run, "wait_for_checks", return_value=(True, "ok")
                )
            )
            mocks["review"] = stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "dispatch_and_wait_meta_review",
                    return_value={"id": "88"},
                )
            )
            stack.enter_context(
                mock.patch.object(publish_run, "premerge_gate", return_value=(True, []))
            )
            mocks["merge"] = stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "merge_pr",
                    return_value={"sha": "c" * 40, "merged": True},
                )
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
            stack.enter_context(
                mock.patch.object(publish_run, "run_deployment_gate", return_value={})
            )
            stack.enter_context(mock.patch.object(publish_run, "record_success"))
            stack.enter_context(mock.patch.object(publish_run, "post_state"))
            stack.enter_context(mock.patch.object(publish_run, "upsert_progress"))
            stack.enter_context(
                mock.patch.object(publish_run, "changed_files", return_value=["x.py"])
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "pr_changed_files", return_value=["x.py"]
                )
            )
            mocks["record_transient"] = stack.enter_context(
                mock.patch.object(publish_run, "record_transient", return_value=0)
            )
            mocks["record_failure"] = stack.enter_context(
                mock.patch.object(publish_run, "record_failure", return_value=1)
            )
            for path, value in (extra or {}).items():
                if isinstance(value, BaseException):
                    stack.enter_context(mock.patch(path, side_effect=value))
                elif isinstance(value, mock.Mock):
                    stack.enter_context(mock.patch(path, new=value))
                else:
                    stack.enter_context(mock.patch(path, return_value=value))
            with mock.patch("publish.pr.time.sleep"):
                mocks["rc"] = publish_run.publish(args)
        mocks.update(core=core, target=target, verify_client=verify_client)
        return mocks

    def test_tc8_replay_incident_reuse_push_stale_get(self) -> None:
        # Replay fain#24: reused PR стоит на e4d08, push e0a0a7, первый GET
        # после push отдаёт stale e4d08.  Publisher обязан синхронизироваться
        # на e0a0a7 и провести checks/review/merge именно по нему.
        target = self._target([STALE, PUSHED])
        existing = pull(24, STALE, PUBLISH_BRANCH)
        mocks = self._publish(
            target,
            existing_pr=existing,
            manifest={"require_external_verify": True},
            env_extra={"VERIFY_REPO": "o/verify", "VERIFY_TOKEN": "verify-token"},
        )

        self.assertEqual(mocks["rc"], 0)
        self.assertEqual(mocks["review"].call_args.args[5], PUSHED)
        self.assertEqual(mocks["merge"].call_args.args[3], PUSHED)
        # PR не закрыт, ветка не удалена.
        target.update_pull.assert_not_called()
        target.delete_branch.assert_not_called()
        # Все статусы harness/verify выставлены на authoritative head.
        statuses = [call.args for call in target.create_status.call_args_list]
        self.assertTrue(statuses)
        for call in statuses:
            self.assertEqual(call[1], PUSHED, call)
        # external/verify payload тоже на authoritative head.
        dispatches = [
            c.args[1]
            for c in mocks["verify_client"].post.call_args_list
            if c.args[0] == "/repos/o/verify/dispatches"
        ]
        self.assertTrue(dispatches)
        self.assertEqual(
            dispatches[0]["client_payload"]["head_sha"], PUSHED
        )
        mocks["record_transient"].assert_not_called()
        mocks["record_failure"].assert_not_called()

    def test_tc4_ff_advance_redispatches_checks_and_review_on_new_tip(self) -> None:
        target = self._target([TIP])
        target.get.return_value = {"status": "ahead"}
        existing = pull(24, PUSHED, PUBLISH_BRANCH)
        mocks = self._publish(target, existing_pr=existing, ls_remote=TIP)

        self.assertEqual(mocks["rc"], 0)
        # Проверки и review пере-диспатчены уже на новый tip.
        self.assertEqual(mocks["review"].call_args.args[5], TIP)
        self.assertEqual(mocks["merge"].call_args.args[3], TIP)
        target.update_pull.assert_not_called()

    def test_verify_budget_is_fresh_after_head_change_between_rounds(self) -> None:
        # Нить 1: первый раунд съел почти весь verify-бюджет, затем head
        # сдвинулся (post-checks sync).  Второй раунд обязан получить свежий
        # бюджет, иначе checks падают по таймауту -> record_failure -> PR
        # закрыт, ровно исход, который фикс должен предотвращать.
        clock = SimpleNamespace(now=1000.0)

        def monotonic() -> float:
            return clock.now

        fake_time = mock.Mock()
        fake_time.monotonic.side_effect = monotonic
        timeouts: list[int] = []

        def wait_checks(api, repo, sha, **kwargs):
            timeouts.append(kwargs["timeout"])
            if len(timeouts) == 1:
                clock.now += max(1, kwargs["timeout"] - 10)  # почти весь бюджет
            return True, "ok"

        target = self._target([PUSHED, PUSHED, PUSHED, TIP, TIP, TIP, TIP, TIP, TIP])
        target.get.return_value = {"status": "ahead"}
        existing = pull(24, PUSHED, PUBLISH_BRANCH)
        mocks = self._publish(
            target,
            existing_pr=existing,
            extra={
                "publish.run.time": fake_time,
                "publish.run.wait_for_checks": mock.Mock(side_effect=wait_checks),
                "publish.pr.git_ls_remote": mock.Mock(return_value=TIP),
            },
        )

        self.assertEqual(mocks["rc"], 0)
        self.assertEqual(len(timeouts), 2)
        self.assertGreaterEqual(timeouts[0], 1000)
        # Свежий бюджет, а не остаток съеденного первым раундом.
        self.assertGreaterEqual(timeouts[1], timeouts[0] - 1)
        mocks["record_failure"].assert_not_called()
        mocks["record_transient"].assert_not_called()
        target.update_pull.assert_not_called()

    def test_tc3_publish_head_sync_error_keeps_pr_and_returns_zero(self) -> None:
        target = self._target([STALE])
        existing = pull(24, STALE, PUBLISH_BRANCH)
        stale = HeadSyncError(
            "PR o/fain#24 head sync timeout (stale_api): pushed=e0a0a7 api=e4d08",
            classification="stale_api",
            head=PUSHED,
            api_head=STALE,
            remote_tip=PUSHED,
        )
        mocks = self._publish(
            target,
            existing_pr=existing,
            extra={"publish.merge.ensure_up_to_date_branch": stale},
        )

        self.assertEqual(mocks["rc"], 0)
        mocks["record_transient"].assert_called_once()
        mocks["record_failure"].assert_not_called()
        target.update_pull.assert_not_called()
        target.delete_branch.assert_not_called()

    def test_tc9_reviewer_unavailable_keeps_pr_and_returns_zero(self) -> None:
        target = self._target([PUSHED])
        existing = pull(24, PUSHED, PUBLISH_BRANCH)
        unavailable = ReviewerUnavailableError(
            "timeout waiting for fresh meta-review on e0a0a7"
        )
        mocks = self._publish(
            target,
            existing_pr=existing,
            extra={"publish.run.merge_pr": unavailable},
        )

        self.assertEqual(mocks["rc"], 0)
        mocks["record_transient"].assert_called_once()
        mocks["record_failure"].assert_not_called()
        target.update_pull.assert_not_called()
        target.delete_branch.assert_not_called()


class RecordTransientTest(unittest.TestCase):
    """TC14: transient не закрывает PR, не метит failed и не растит счётчик."""

    def test_record_transient_keeps_pr_branch_and_continue_state(self) -> None:
        core = mock.Mock()
        target = mock.Mock()
        with (
            mock.patch("publish.run.upsert_progress") as progress,
            mock.patch("publish.run.post_state") as post_state,
            mock.patch("publish.run.increment_failure") as increment,
            mock.patch("publish.run.log"),
        ):
            code = publish_run.record_transient(
                core,
                "o/core",
                9,
                "HeadSyncError: stale_api e4d08 -> e0a0a7",
                target_api=target,
                target_repo="o/fain",
                pr={"number": 24, "html_url": "https://github.com/o/fain/pull/24"},
                branch=BRANCH,
                head=PUSHED,
                state={"iteration": 3, "finished": False, "plan": ["fix"]},
                iteration=3,
                run_id="777",
            )

        self.assertEqual(code, 0)
        increment.assert_not_called()
        target.delete_branch.assert_not_called()
        target.update_pull.assert_not_called()
        # Рабочий continue-лейбл, без harness:failed.
        core.add_labels.assert_any_call("o/core", 9, ["harness:continue"])
        for call in core.add_labels.call_args_list:
            self.assertNotIn("harness:failed", call.args[2])
        removed = [call.args[2] for call in core.remove_label.call_args_list]
        self.assertIn("harness:failed", removed)
        # Честный комментарий и сохранённый continue-state.
        body = core.comment.call_args.args[2]
        self.assertIn("временная пауза", body)
        self.assertIn(PUSHED, body)
        post_state.assert_called_once()
        saved = post_state.call_args.args[3]
        self.assertTrue(str(saved.get("next") or "").startswith("Retry publish"))
        progress.assert_called()
        # PR-комментарий с объяснением, без force/rebase.
        target.post.assert_called_once()
        self.assertIn("остаётся открытым", target.post.call_args.args[1]["body"])

    def test_record_transient_preserves_published_failure_counter(self) -> None:
        # Нить 2: post_state заменяет state-комментарий целиком, поэтому
        # failures из опубликованного state обязан пережить transient-запись
        # (иначе счётчик ошибок молча сбрасывается) и не инкрементироваться.
        core = mock.Mock()
        published = state_comment({"iteration": 2, "finished": False, "failures": 1})
        core.issue_comments.return_value = [
            {"user": {"login": DEFAULT_BOT_LOGIN}, "body": published}
        ]
        with (
            mock.patch("publish.run.upsert_progress"),
            mock.patch("publish.run.post_state") as post_state,
            mock.patch("publish.run.increment_failure") as increment,
            mock.patch("publish.run.log"),
        ):
            code = publish_run.record_transient(
                core,
                "o/core",
                9,
                "HeadSyncError: reviewer unavailable",
                state={"iteration": 3, "finished": False, "plan": ["fix"]},
                iteration=3,
                run_id="777",
            )

        self.assertEqual(code, 0)
        increment.assert_not_called()
        saved = post_state.call_args.args[3]
        self.assertEqual(saved.get("failures"), 1)
        self.assertEqual(saved.get("iteration"), 3)


class FirstPrReadTest(unittest.TestCase):
    """Нить 4: пустой payload/сбой API первого чтения PR = transient HeadSyncError."""

    def test_empty_or_none_pull_payload_is_api_error_not_key_error(self) -> None:
        for payload in ({}, None):
            with self.subTest(payload=payload):
                api = mock.Mock()
                api.get_pull.return_value = payload
                with self.assertRaises(HeadSyncError) as ctx:
                    ensure_up_to_date_branch(
                        api,
                        "o/target",
                        {"number": 24, "head": {"ref": BRANCH, "sha": PUSHED}},
                        head=PUSHED,
                        timeout=1,
                        poll=0,
                    )
                self.assertEqual(ctx.exception.classification, "api_error")

    def test_pull_read_github_error_is_api_error(self) -> None:
        api = mock.Mock()
        api.get_pull.side_effect = GitHubError(
            502, "bad gateway", "/repos/o/target/pulls/24"
        )
        with self.assertRaises(HeadSyncError) as ctx:
            ensure_up_to_date_branch(
                api,
                "o/target",
                {"number": 24, "head": {"ref": BRANCH, "sha": PUSHED}},
                head=PUSHED,
                timeout=1,
                poll=0,
            )
        self.assertEqual(ctx.exception.classification, "api_error")

    def test_resolve_with_empty_pr_payload_is_api_error(self) -> None:
        with self.assertRaises(HeadSyncError) as ctx:
            resolve_authoritative_head(
                mock.Mock(),
                "o/target",
                {},
                pushed_sha=PUSHED,
                branch=BRANCH,
                timeout=1,
                poll=0,
                ls_remote=mock.Mock(return_value=PUSHED),
            )
        self.assertEqual(ctx.exception.classification, "api_error")


class LateMergeableHeadSyncTest(unittest.TestCase):
    """§3.4: поздний mergeable-поллинг не возвращает API head без сверки."""

    class Api:
        """get_pull: очередь (head, mergeable_state); get: compare relation."""

        def __init__(self, reads: list[tuple[str, str]], *, relation: str = "ahead"):
            self.reads = list(reads)
            self.relation = relation
            self.get_calls = 0
            self.compare_calls: list[str] = []

        def get_pull(self, repo, number):
            self.get_calls += 1
            head, state = (
                self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
            )
            return {**pull(number, head), "mergeable_state": state}

        def get(self, path):
            self.compare_calls.append(path)
            return {"status": self.relation}

    def test_foreign_api_head_after_mergeable_poll_is_caught(self) -> None:
        # Поллинг mergeable_state отдаёт чужой head, remote tip остался на
        # вызванном SHA: возврат TIP был бы гонкой exact-SHA.  Сверка обязана
        # классифицировать stale_api и упасть transient, ничего не записав.
        api = self.Api([(PUSHED, "unknown"), (TIP, "unknown")])
        remote = mock.Mock(return_value=PUSHED)
        with mock.patch("publish.pr.time.sleep"), self.assertRaises(
            HeadSyncError
        ) as ctx:
            ensure_up_to_date_branch(
                api,
                "o/target",
                pull(24, PUSHED),
                head=PUSHED,
                timeout=0.05,
                poll=0,
                ls_remote=remote,
            )
        exc = ctx.exception
        self.assertIsInstance(exc, TransientHeadError)
        self.assertEqual(exc.classification, "stale_api")
        self.assertEqual(exc.api_head, TIP)
        self.assertEqual(exc.remote_tip, PUSHED)
        self.assertGreaterEqual(remote.call_count, 1)
        self.assertGreater(api.get_calls, 2)

    def test_matching_remote_tip_returns_resolved_head(self) -> None:
        # API тоже показывает TIP и remote tip = TIP: сверка доказывает
        # fast-forward через compare и возвращает уже разрешённый TIP.
        api = self.Api([(PUSHED, "unknown"), (TIP, "clean")], relation="ahead")
        remote = mock.Mock(return_value=TIP)
        with mock.patch("publish.pr.time.sleep"):
            head, fresh = ensure_up_to_date_branch(
                api,
                "o/target",
                pull(24, PUSHED),
                head=PUSHED,
                timeout=1,
                poll=0,
                ls_remote=remote,
            )
        self.assertEqual(head, TIP)
        self.assertEqual(fresh["head"]["sha"], TIP)
        self.assertTrue(api.compare_calls, "ancestry доказывается compare")
        self.assertGreaterEqual(remote.call_count, 2)

    def test_unchanged_late_head_returns_without_remote_read(self) -> None:
        # Обычный путь (API head не менялся) не должен платить лишним
        # ls-remote: сверка нужна только противоречащему head.
        api = self.Api([(PUSHED, "unknown"), (PUSHED, "clean")])
        remote = mock.Mock(return_value=PUSHED)
        with mock.patch("publish.pr.time.sleep"):
            head, fresh = ensure_up_to_date_branch(
                api,
                "o/target",
                pull(24, PUSHED),
                head=PUSHED,
                timeout=1,
                poll=0,
                ls_remote=remote,
            )
        self.assertEqual(head, PUSHED)
        self.assertEqual(fresh["head"]["sha"], PUSHED)
        remote.assert_not_called()


class MergeAlreadyMergedTest(unittest.TestCase):
    """Нить 3: уже смерженный PR в merge_pr = успех, а не transient pr_closed."""

    def test_closed_and_merged_pr_returns_success(self) -> None:
        api = mock.Mock()
        api.get_pull.return_value = {
            **pull(24, PUSHED, BRANCH, state="closed"),
            "merged": True,
            "merge_commit_sha": "d" * 40,
        }
        result = merge_pr(api, "o/target", 24, PUSHED, branch=BRANCH)
        self.assertTrue(result.get("merged"))
        self.assertTrue(result.get("already_merged"))
        self.assertEqual(result.get("sha"), "d" * 40)
        api.merge_pull.assert_not_called()

    def test_closed_unmerged_pr_still_raises_head_sync(self) -> None:
        api = mock.Mock()
        api.get_pull.return_value = pull(24, PUSHED, BRANCH, state="closed")
        with self.assertRaises(HeadSyncError) as ctx:
            merge_pr(api, "o/target", 24, PUSHED, branch=BRANCH)
        self.assertEqual(ctx.exception.classification, "pr_closed")
        api.merge_pull.assert_not_called()


if __name__ == "__main__":
    unittest.main()
