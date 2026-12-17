"""Kernel PR auto-merge: dispatch независимого ревью и доверенного merge.

Контур: `guard requires_approval` → publish не ждёт человека, а dispatch'ит
`meta-review` (fah-verify) и `kernel-merge` (fah-manage-settings). Если что-то
недоступно или выключено — fail-soft к needs-approval (контур не висит молча).
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from publish import run as publish_run
from scripts.common import GIVE_UP_LABEL


def _env(**overrides: str) -> dict[str, str]:
    env = {
        "VERIFY_REPO": "o/verify",
        "VERIFY_TOKEN": "verify-token",
        "MANAGE_TOKEN": "manage-token",
        "HARNESS_MANAGE_REPO": "o/fah-manage-settings",
        "HARNESS_KERNEL_AUTO_MERGE": "true",
    }
    env.update(overrides)
    return env


class KernelAutoMergeEnabledTest(unittest.TestCase):
    def test_default_enabled(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(publish_run.kernel_auto_merge_enabled())

    def test_empty_value_falls_back_to_default(self) -> None:
        with mock.patch.dict(os.environ, {"HARNESS_KERNEL_AUTO_MERGE": ""}, clear=True):
            self.assertTrue(publish_run.kernel_auto_merge_enabled())

    def test_explicit_disable(self) -> None:
        for value in ("false", "0", "no", "off", "garbage"):
            with self.subTest(value=value):
                with mock.patch.dict(
                    os.environ, {"HARNESS_KERNEL_AUTO_MERGE": value}, clear=True
                ):
                    if value == "garbage":
                        # Любое не-truthy значение выключает контур.
                        self.assertFalse(publish_run.kernel_auto_merge_enabled())
                    else:
                        self.assertFalse(publish_run.kernel_auto_merge_enabled())


class DispatchKernelMergeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.pr = {
            "number": 59,
            "html_url": "https://github.com/o/fah-core/pull/59",
            "state": "open",
            "head": {"sha": "a" * 40, "ref": "harness/issue-7"},
        }
        self.core = mock.Mock(name="core")
        self.core.get_issue.return_value = {"number": 7, "labels": []}
        self.target_api = mock.Mock(name="target_api")
        self.target_api.get_pull.return_value = self.pr

    def _dispatch(self, env: dict[str, str], github_factory=None):
        github_factory = github_factory or (lambda token: mock.Mock(name=f"gh:{token}"))
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            publish_run, "GitHub", side_effect=github_factory
        ) as gh_cls, mock.patch.object(
            publish_run, "upsert_progress"
        ) as upsert:
            ok = publish_run.dispatch_kernel_merge(
                self.core,
                self.target_api,
                "o/fah-core",
                7,
                target_repo="o/fah-core",
                pr=self.pr,
                head="a" * 40,
                approval_paths=["publish/run.py"],
                run_url="https://run/1",
            )
        return ok, gh_cls, upsert

    def test_dispatches_review_and_merge(self) -> None:
        clients: dict[str, mock.Mock] = {}

        def factory(token: str):
            client = mock.Mock(name=f"gh:{token}")
            clients[token] = client
            return client

        ok, _gh_cls, upsert = self._dispatch(_env(), factory)
        self.assertTrue(ok)

        verify = clients["verify-token"]
        manage = clients["manage-token"]
        verify.post.assert_called_once_with(
            "/repos/o/verify/dispatches",
            {
                "event_type": "meta-review",
                "client_payload": {
                    "repo": "o/fah-core",
                    "pr": 59,
                    "head_sha": "a" * 40,
                },
            },
        )
        manage.post.assert_called_once_with(
            "/repos/o/fah-manage-settings/dispatches",
            {
                "event_type": "kernel-merge",
                "client_payload": {
                    "repo": "o/fah-core",
                    "pr": 59,
                    "head_sha": "a" * 40,
                    "issue": 7,
                    "issue_repo": "o/fah-core",
                },
            },
        )
        # PR-комментарий и комментарий в issue + progress
        self.target_api.post.assert_called_once()
        self.assertIn("trusted merge", self.target_api.post.call_args.args[1]["body"])
        self.core.comment.assert_called_once()
        body = self.core.comment.call_args.args[2]
        self.assertIn("независимый AI review", body)
        self.assertIn("trusted merge", body)
        self.assertIn("publish/run.py", body)
        upsert.assert_called()

    def test_give_up_blocks_review_and_trusted_merge_dispatch(self) -> None:
        self.core.get_issue.return_value = {
            "number": 7,
            "labels": [{"name": GIVE_UP_LABEL}],
        }

        ok, gh_cls, upsert = self._dispatch(_env())

        self.assertFalse(ok)
        gh_cls.assert_not_called()
        upsert.assert_not_called()

    def test_manage_repo_defaults_to_owner_manage_settings(self) -> None:
        env = _env()
        del env["HARNESS_MANAGE_REPO"]
        clients: dict[str, mock.Mock] = {}

        def factory(token: str):
            client = mock.Mock(name=f"gh:{token}")
            clients[token] = client
            return client

        ok, _gh_cls, _upsert = self._dispatch(env, factory)
        self.assertTrue(ok)
        clients["manage-token"].post.assert_called_once()
        self.assertIn(
            "/repos/o/fah-manage-settings/dispatches",
            clients["manage-token"].post.call_args.args[0],
        )

    def test_missing_manage_token_falls_back(self) -> None:
        env = _env()
        del env["MANAGE_TOKEN"]
        ok, gh_cls, _upsert = self._dispatch(env)
        self.assertFalse(ok)
        # Никаких dispatch'ей не произошло: fallback на needs-approval.
        gh_cls.assert_not_called()

    def test_missing_verify_repo_falls_back(self) -> None:
        env = _env()
        del env["VERIFY_REPO"]
        ok, gh_cls, _upsert = self._dispatch(env)
        self.assertFalse(ok)
        gh_cls.assert_not_called()

    def test_meta_review_dispatch_failure_falls_back(self) -> None:
        def factory(token: str):
            client = mock.Mock(name=f"gh:{token}")
            if token == "verify-token":
                client.post.side_effect = RuntimeError("boom")
            return client

        ok, _gh_cls, _upsert = self._dispatch(_env(), factory)
        self.assertFalse(ok)

    def test_kernel_merge_dispatch_failure_falls_back(self) -> None:
        clients: dict[str, mock.Mock] = {}

        def factory(token: str):
            client = mock.Mock(name=f"gh:{token}")
            if token == "manage-token":
                client.post.side_effect = RuntimeError("boom")
            clients[token] = client
            return client

        ok, _gh_cls, _upsert = self._dispatch(_env(), factory)
        self.assertFalse(ok)
        # meta-review был отправлен, но merge не будет — issue уйдёт в fallback.
        clients["verify-token"].post.assert_called_once()

    def test_exact_head_guard_blocks_both_kernel_dispatches(self) -> None:
        """TC7: payload head ≠ PR head → HeadSyncError до любых dispatch."""
        from publish.pr import HeadSyncError

        with mock.patch.dict(os.environ, _env(), clear=True), mock.patch.object(
            publish_run, "GitHub"
        ) as gh_cls:
            with self.assertRaises(HeadSyncError) as ctx:
                publish_run.dispatch_kernel_merge(
                    self.core,
                    self.target_api,
                    "o/fah-core",
                    7,
                    target_repo="o/fah-core",
                    pr=self.pr,
                    head="b" * 40,
                    approval_paths=["publish/run.py"],
                    run_url="https://run/1",
                )
        self.assertEqual(ctx.exception.classification, "stale_api")
        gh_cls.assert_not_called()


if __name__ == "__main__":
    unittest.main()
