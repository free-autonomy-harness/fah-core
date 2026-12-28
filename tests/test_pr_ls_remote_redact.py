"""core-audit5 P2 #1: git_ls_remote не должен утекать секреты в HeadSyncError.

``publish/pr.py:git_ls_remote`` кладёт stderr git и текст исключения в
``HeadSyncError`` без redaction (в отличие от publish/merge.py F5).  Тесты:
mock ls-remote с ghp_/env-токеном/токеном api в stderr → ``***`` в
HeadSyncError; нормальный вывод байт-в-байт не изменяется.
"""
from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest import mock

from publish import pr as publish_pr
from publish.pr import HeadSyncError, git_ls_remote

GHP = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
PAT = "github_pat_" + "Q1w2E3r4T5y6U7i8O9p0A1s2D3f4"
ENV_SECRET = "envsecretvalue1234567890"


class LsRemoteRedactionTest(unittest.TestCase):
    def _api(self, token: str = "") -> SimpleNamespace:
        return SimpleNamespace(token=token)

    def test_stderr_pattern_token_is_redacted(self) -> None:
        proc = SimpleNamespace(
            returncode=128,
            stdout="",
            stderr=f"fatal: Authentication failed for {GHP} {PAT}",
        )
        with mock.patch.object(publish_pr, "run", return_value=proc):
            with self.assertRaises(HeadSyncError) as ctx:
                git_ls_remote(self._api(), "o/target", "main")
        message = str(ctx.exception)
        self.assertNotIn(GHP, message)
        self.assertNotIn(PAT, message)
        self.assertIn("***", message)
        self.assertIn("cannot ls-remote", message)

    def test_stderr_env_secret_is_redacted(self) -> None:
        with mock.patch.dict(os.environ, {"GH_TOKEN": ENV_SECRET}, clear=False):
            proc = SimpleNamespace(
                returncode=128, stdout="", stderr=f"url https://x:{ENV_SECRET}@host"
            )
            with mock.patch.object(publish_pr, "run", return_value=proc):
                with self.assertRaises(HeadSyncError) as ctx:
                    git_ls_remote(self._api(), "o/target", "main")
        self.assertNotIn(ENV_SECRET, str(ctx.exception))
        self.assertIn("***", str(ctx.exception))

    def test_api_token_is_redacted_even_without_pattern(self) -> None:
        api_token = "short-but-secret-token-value"
        proc = SimpleNamespace(
            returncode=128, stdout="", stderr=f"cannot use {api_token} here"
        )
        with mock.patch.object(publish_pr, "run", return_value=proc):
            with self.assertRaises(HeadSyncError) as ctx:
                git_ls_remote(self._api(api_token), "o/target", "main")
        self.assertNotIn(api_token, str(ctx.exception))
        self.assertIn("***", str(ctx.exception))

    def test_exception_message_is_redacted(self) -> None:
        with mock.patch.object(
            publish_pr, "run", side_effect=RuntimeError(f"boom {GHP}")
        ):
            with self.assertRaises(HeadSyncError) as ctx:
                git_ls_remote(self._api(), "o/target", "main")
        self.assertNotIn(GHP, str(ctx.exception))
        self.assertIn("***", str(ctx.exception))

    def test_normal_output_is_byte_identical(self) -> None:
        sha = "a" * 40
        proc = SimpleNamespace(
            returncode=0, stdout=f"{sha}\trefs/heads/main\n", stderr=""
        )
        with mock.patch.object(publish_pr, "run", return_value=proc):
            self.assertEqual(git_ls_remote(self._api(), "o/target", "main"), sha)

    def test_clean_error_message_stays_unchanged(self) -> None:
        proc = SimpleNamespace(
            returncode=128, stdout="", stderr="fatal: repository 'x' not found"
        )
        with mock.patch.object(publish_pr, "run", return_value=proc):
            with self.assertRaises(HeadSyncError) as ctx:
                git_ls_remote(self._api(), "o/target", "main")
        self.assertEqual(
            str(ctx.exception),
            "cannot ls-remote o/target refs/heads/main: "
            "fatal: repository 'x' not found",
        )


if __name__ == "__main__":
    unittest.main()
