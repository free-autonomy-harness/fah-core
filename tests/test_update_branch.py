"""update-branch при mergeable_state == "dirty" (инцидент #66, PR#7).

GitHub update-branch (merge-upstream) подтягивает base в ветку PR, когда
main уехал вперёд. Проверяем: dirty → PUT update-branch → дожидаемся нового
head → checks/merge идут уже на нём; отказ GitHub → внятная ошибка оператору.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publish import run as publish_run  # noqa: E402
from publish.pr import HeadSyncError, ensure_up_to_date_branch  # noqa: E402
from scripts.common import GitHubError, HarnessError  # noqa: E402


def pull(number: int, sha: str, state: str) -> dict:
    return {
        "number": number,
        "head": {"sha": sha, "ref": "harness/issue-66-continue"},
        "base": {"ref": "main"},
        "mergeable_state": state,
        "html_url": f"https://github.com/o/target/pull/{number}",
    }


class FakeApi:
    """Мини-стаб GitHub: get_pull отдаёт очередь состояний, put фиксирует вызовы."""

    def __init__(self, states: list[dict], put_error: Exception | None = None):
        self.states = list(states)
        self.put_calls: list[tuple[str, dict]] = []
        self.put_error = put_error
        self.get_calls = 0

    def get_pull(self, repo, number):
        self.get_calls += 1
        if len(self.states) > 1:
            return self.states.pop(0)
        return self.states[0]

    def put(self, path, data=None):
        self.put_calls.append((path, data or {}))
        if self.put_error is not None:
            raise self.put_error
        return {"message": "Updating pull request branch."}

    def get(self, path):
        # a...b is a fast-forward for the synthetic SHAs used by these tests.
        return {"status": "ahead"}


class EnsureUpToDateBranchTest(unittest.TestCase):
    def test_clean_pr_is_untouched(self) -> None:
        api = FakeApi([pull(7, "a" * 40, "clean")])
        head, pr = ensure_up_to_date_branch(api, "o/target", pull(7, "a" * 40, "clean"), head="a" * 40)
        self.assertEqual(head, "a" * 40)
        self.assertEqual(api.put_calls, [])

    def test_clean_pr_returns_actual_head(self) -> None:
        # Внешний push мог сдвинуть head уже после прогона checks: merge обязан
        # идти по фактическому head PR, а не по переданному ожидаемому.
        api = FakeApi([pull(7, "b" * 40, "clean")])
        head, _ = ensure_up_to_date_branch(
            api,
            "o/target",
            pull(7, "a" * 40, "clean"),
            head="a" * 40,
            ls_remote=lambda _api, _repo, _branch: "b" * 40,
        )
        self.assertEqual(head, "b" * 40)
        self.assertEqual(api.put_calls, [])

    def test_dirty_pr_update_branch_called_and_new_head_returned(self) -> None:
        api = FakeApi([
            pull(7, "a" * 40, "dirty"),   # первый get_pull: грязно
            pull(7, "b" * 40, "clean"),   # после update-branch: новый head, чистый
        ])
        with mock.patch("publish.pr.time.sleep"):
            head, pr = ensure_up_to_date_branch(
                api, "o/target", pull(7, "a" * 40, "dirty"), head="a" * 40, poll=0
            )
        self.assertEqual(head, "b" * 40)
        self.assertEqual(api.put_calls, [
            ("/repos/o/target/pulls/7/update-branch", {"expected_head_sha": "a" * 40})
        ])

    def test_dirty_pr_202_then_waits_for_new_head(self) -> None:
        # update-branch принят (202), head появляется не сразу: первый опрос
        # ещё отдаёт старый head — цикл обязан дождаться нового.
        api = FakeApi([
            pull(7, "a" * 40, "dirty"),   # первичный get_pull
            pull(7, "a" * 40, "dirty"),   # ещё не применился
            pull(7, "a" * 40, "unknown"),
            pull(7, "b" * 40, "unstable"),  # свежий head, checks бегут — мержить можно
        ])
        with mock.patch("publish.pr.time.sleep"):
            head, _ = ensure_up_to_date_branch(
                api, "o/target", pull(7, "a" * 40, "dirty"), head="a" * 40, poll=0
            )
        self.assertEqual(head, "b" * 40)

    def test_update_branch_202_head_is_checked_against_remote_tip(self) -> None:
        api = FakeApi([
            pull(7, "a" * 40, "dirty"),
            pull(7, "b" * 40, "clean"),
            pull(7, "b" * 40, "clean"),
            pull(7, "b" * 40, "clean"),
        ])
        remote = mock.Mock(return_value="b" * 40)
        with mock.patch("publish.pr.time.sleep"):
            head, _ = ensure_up_to_date_branch(
                api,
                "o/target",
                pull(7, "a" * 40, "dirty"),
                head="a" * 40,
                poll=0,
                ls_remote=remote,
            )
        self.assertEqual(head, "b" * 40)
        self.assertGreaterEqual(remote.call_count, 2)
        self.assertEqual(api.put_calls, [
            ("/repos/o/target/pulls/7/update-branch", {"expected_head_sha": "a" * 40})
        ])

    def test_update_branch_422_requires_stable_caller_head_double_read(self) -> None:
        api = FakeApi(
            [pull(7, "a" * 40, "dirty"), pull(7, "a" * 40, "clean")],
            put_error=GitHubError(
                422, '{"message":"branch is already up to date"}', "url"
            ),
        )
        remote = mock.Mock(return_value="a" * 40)
        head, _ = ensure_up_to_date_branch(
            api,
            "o/target",
            pull(7, "a" * 40, "dirty"),
            head="a" * 40,
            ls_remote=remote,
        )
        self.assertEqual(head, "a" * 40)
        self.assertEqual(api.get_calls, 2)
        remote.assert_not_called()

    def test_update_branch_403_gives_operator_reason(self) -> None:
        api = FakeApi(
            [pull(7, "a" * 40, "dirty")],
            put_error=GitHubError(403, "Resource not accessible by integration", "url"),
        )
        with self.assertRaises(HarnessError) as ctx:
            ensure_up_to_date_branch(api, "o/target", pull(7, "a" * 40, "dirty"), head="a" * 40)
        message = str(ctx.exception)
        self.assertIn("update-branch", message)
        self.assertIn("403", message)
        self.assertIn("вручную", message)

    def test_update_branch_stays_dirty_times_out_with_reason(self) -> None:
        api = FakeApi([pull(7, "a" * 40, "dirty")])  # ветка так и не обновилась
        with mock.patch("publish.pr.time.sleep"):
            with self.assertRaises(HarnessError) as ctx:
                ensure_up_to_date_branch(
                    api, "o/target", pull(7, "a" * 40, "dirty"),
                    head="a" * 40, timeout=0, poll=0,
                )
        self.assertIn("dirty", str(ctx.exception))

    def test_poll_mergeable_500_retries_until_success(self) -> None:
        responses = [
            pull(7, "a" * 40, "unknown"),
            GitHubError(500, "internal server error", "url"),
            pull(7, "a" * 40, "clean"),
        ]

        class PollApi(FakeApi):
            def get_pull(self, repo, number):
                self.get_calls += 1
                item = responses.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item

        api = PollApi([])
        with mock.patch("publish.pr.time.sleep"):
            head, pr = ensure_up_to_date_branch(
                api, "o/target", pull(7, "a" * 40, "unknown"),
                head="a" * 40, timeout=5, poll=1,
            )
        self.assertEqual(head, "a" * 40)
        self.assertEqual(pr["mergeable_state"], "clean")
        self.assertEqual(api.get_calls, 3)

    def test_poll_updated_head_500_retries_until_success(self) -> None:
        responses = [
            pull(7, "a" * 40, "dirty"),
            GitHubError(500, "internal server error", "url"),
            pull(7, "b" * 40, "clean"),
        ]

        class PollApi(FakeApi):
            def get_pull(self, repo, number):
                self.get_calls += 1
                item = responses.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item

        api = PollApi([])
        with mock.patch("publish.pr.time.sleep"):
            head, pr = ensure_up_to_date_branch(
                api, "o/target", pull(7, "a" * 40, "dirty"),
                head="a" * 40, timeout=5, poll=1,
            )
        self.assertEqual(head, "b" * 40)
        self.assertEqual(pr["mergeable_state"], "clean")
        self.assertEqual(api.get_calls, 3)

    def test_poll_502_for_entire_deadline_raises_harness_error_without_closing_pr(self) -> None:
        class Failing502Api(FakeApi):
            def __init__(self):
                super().__init__([])
                self.update_pull_calls = 0

            def get_pull(self, repo, number):
                self.get_calls += 1
                if self.get_calls == 1:
                    return pull(7, "a" * 40, "unknown")
                raise GitHubError(502, "bad gateway", "url")

            def update_pull(self, *args, **kwargs):
                self.update_pull_calls += 1
                return {}

        api = Failing502Api()
        with mock.patch("publish.pr.time.sleep"), mock.patch(
            "publish.pr.time.monotonic", side_effect=[0.0, 0.5, 1.0, 2.5]
        ):
            with self.assertRaises(HarnessError) as ctx:
                ensure_up_to_date_branch(
                    api, "o/target", pull(7, "a" * 40, "unknown"),
                    head="a" * 40, timeout=2, poll=1,
                )
        self.assertNotIsInstance(ctx.exception, GitHubError)
        self.assertIsInstance(ctx.exception, HeadSyncError)
        self.assertEqual(api.update_pull_calls, 0)

    def test_poll_404_raises_harness_error_immediately(self) -> None:
        responses = [
            pull(7, "a" * 40, "unknown"),
            GitHubError(404, "Not Found", "url"),
            pull(7, "a" * 40, "clean"),
        ]

        class PollApi(FakeApi):
            def get_pull(self, repo, number):
                self.get_calls += 1
                item = responses.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item

        api = PollApi([])
        with mock.patch("publish.pr.time.sleep"):
            with self.assertRaises(HarnessError) as ctx:
                ensure_up_to_date_branch(
                    api, "o/target", pull(7, "a" * 40, "unknown"),
                    head="a" * 40, timeout=10, poll=1,
                )
        self.assertNotIsInstance(ctx.exception, GitHubError)
        self.assertNotIsInstance(ctx.exception, HeadSyncError)
        self.assertEqual(api.get_calls, 2)
        self.assertIn("404", str(ctx.exception))

    def test_poll_429_secondary_rate_limit_and_timeout_retry(self) -> None:
        responses = [
            pull(7, "a" * 40, "unknown"),
            GitHubError(429, "rate limit", "url"),
            GitHubError(403, "You have exceeded a secondary rate limit", "url"),
            TimeoutError("read timed out"),
            pull(7, "a" * 40, "clean"),
        ]

        class PollApi(FakeApi):
            def get_pull(self, repo, number):
                self.get_calls += 1
                item = responses.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item

        api = PollApi([])
        with mock.patch("publish.pr.time.sleep"):
            head, pr = ensure_up_to_date_branch(
                api, "o/target", pull(7, "a" * 40, "unknown"),
                head="a" * 40, timeout=10, poll=1,
            )
        self.assertEqual(head, "a" * 40)
        self.assertEqual(pr["mergeable_state"], "clean")
        self.assertEqual(api.get_calls, 5)


class DirtyPrFlowTest(unittest.TestCase):
    """Сквозной сценарий: dirty PR → update-branch → checks → merge по новому head."""

    def test_dirty_pr_is_updated_and_merged_on_new_head(self) -> None:
        from types import SimpleNamespace

        core = mock.Mock()
        core.issue_comments.return_value = []
        target = mock.Mock()
        target.pull_files.return_value = [{"filename": "x.py"}]
        core.get_issue.return_value = {
            "number": 66,
            "title": "[console] P6.4",
            "body": "",
            "labels": [{"name": "harness:continue"}, {"name": "target:sandbox"}],
        }
        # Последовательность ответов get_pull: dirty → (после update) clean@new head.
        pr_dirty = pull(7, "a" * 40, "dirty")
        pr_clean = pull(7, "b" * 40, "clean")
        target.get_pull.side_effect = [pr_dirty] + [pr_clean] * 8
        target.put.return_value = {"message": "Updating pull request branch."}
        args = SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=66, run_id="777"
        )
        env = {
            "ISSUE_REPO": "o/core",
            "TARGET_REPO": "free-autonomy-harness/harness-sandbox",
            "TARGET_TOKEN": "target-token",
            "CORE_TOKEN": "core-token",
        }
        from contextlib import ExitStack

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
            stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "verify_in_copy",
                    return_value={"ok": True, "checks": [{"name": "t", "ok": True}]},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "find_open_pr", return_value=dict(pr_dirty)
                )
            )
            stack.enter_context(mock.patch.object(publish_run, "checkout_ref", return_value="b" * 40))
            stack.enter_context(
                mock.patch("publish.merge.git_ls_remote", return_value="b" * 40)
            )
            # update-branch сменил head: publish обязан перегнать guard/verify.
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
                        "files": [],
                    },
                )
            )
            wait = stack.enter_context(
                mock.patch.object(
                    publish_run, "wait_for_checks", return_value=(True, "ok")
                )
            )

            def fake_merge(*args, **kwargs):
                # merge_pr обязан получить callback повторного gate: если он
                # сдвинет head, checks должны быть перепройдены до merge.
                target.get_pull.side_effect = None
                target.get_pull.return_value = pull(7, "d" * 40, "clean")
                callback = kwargs.get("wait_checks")
                self.assertIsNotNone(callback)
                ok, _ = callback("d" * 40)
                self.assertTrue(ok)
                return {"sha": "c" * 40}

            review = stack.enter_context(
                mock.patch.object(
                    publish_run,
                    "dispatch_and_wait_meta_review",
                    return_value={"id": "88"},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    publish_run, "premerge_gate", return_value=(True, [])
                )
            )
            merge = stack.enter_context(
                mock.patch.object(publish_run, "merge_pr", side_effect=fake_merge)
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
            stack.enter_context(mock.patch.object(publish_run, "record_success"))
            stack.enter_context(mock.patch.object(publish_run, "post_state"))
            stack.enter_context(mock.patch.object(publish_run, "upsert_progress"))
            stack.enter_context(
                mock.patch.object(publish_run, "changed_files", return_value=["x.py"])
            )
            with mock.patch("publish.pr.time.sleep"):
                result = publish_run.publish(args)

        self.assertEqual(result, 0)
        # update-branch вызван с ожидаемым head
        target.put.assert_called_once_with(
            "/repos/free-autonomy-harness/harness-sandbox/pulls/7/update-branch",
            {"expected_head_sha": "a" * 40},
        )
        # checks и merge ушли на НОВЫЙ head, а не на старый; повторный gate
        # callback'а merge_pr относится уже к сдвинутому head.
        self.assertEqual(
            [call.args[2] for call in wait.call_args_list], ["b" * 40, "d" * 40]
        )
        self.assertEqual(review.call_count, 2)
        self.assertEqual(review.call_args_list[0].args[5], "b" * 40)
        self.assertEqual(review.call_args.args[5], "d" * 40)
        self.assertEqual(merge.call_args.args[2], 7)
        self.assertEqual(merge.call_args.args[3], "b" * 40)
        self.assertIsNotNone(merge.call_args.kwargs.get("wait_checks"))


if __name__ == "__main__":
    unittest.main()
