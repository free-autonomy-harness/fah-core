from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]

from scripts.ab_download_reports import download_reports, main
from scripts.common import GitHubError, HarnessError


class FakeGitHub:
    def __init__(self, runs):
        self.runs = runs
        self.downloads = []

    def get(self, path):
        assert "ab-batch.yml/runs" in path
        return {"workflow_runs": self.runs}

    def download_artifact_named(self, repo, run_id, name, target):
        assert name == "ab-batch-report"
        if run_id == 404:
            raise HarnessError("missing")
        target.mkdir(parents=True, exist_ok=True)
        (target / "ab_batch_report.json").write_text(
            json.dumps({"pairs": [], "status": "completed"}), encoding="utf-8"
        )
        self.downloads.append(run_id)
        return target


class AbDownloadReportsTest(unittest.TestCase):
    def test_downloads_and_skips_existing_and_missing(self) -> None:
        api = FakeGitHub([{"id": 101}, {"id": 404}, {"id": 102}])
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            first = download_reports(api, "o/core", "ab-batch.yml", out)
            self.assertEqual(first["downloaded"], [101, 102])
            self.assertEqual(first["missing_artifact"], [404])
            second = download_reports(api, "o/core", "ab-batch.yml", out)
        self.assertEqual(second["downloaded"], [])
        self.assertEqual(second["existing"], [101, 102])
        self.assertEqual(second["missing_artifact"], [404])
        self.assertEqual(api.downloads, [101, 102])

    def test_ignores_malformed_run_entries(self) -> None:
        api = FakeGitHub([None, {}, {"id": 101}])
        with tempfile.TemporaryDirectory() as tmp:
            result = download_reports(api, "o/core", "ab-batch.yml", Path(tmp))
        self.assertEqual(result["reports"], 1)

    def test_auth_errors_fail_closed_in_download_artifact(self) -> None:
        for status in (401, 403):
            with self.subTest(status=status):
                api = FakeGitHub([{"id": 101}])

                def fail_auth(repo, run_id, name, target, _status=status):
                    raise GitHubError(_status, "forbidden", f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/artifacts")

                api.download_artifact_named = fail_auth  # type: ignore[method-assign]
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(GitHubError) as ctx:
                        download_reports(api, "o/core", "ab-batch.yml", Path(tmp))
                self.assertEqual(ctx.exception.status, status)

    def test_auth_errors_fail_closed_in_list_workflow_runs(self) -> None:
        for status in (401, 403):
            with self.subTest(status=status):
                api = FakeGitHub([])

                def fail_get(path, _status=status):
                    raise GitHubError(_status, "unauthorized", f"https://api.github.com{path}")

                api.get = fail_get  # type: ignore[method-assign]
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(GitHubError) as ctx:
                        download_reports(api, "o/core", "ab-batch.yml", Path(tmp))
                self.assertEqual(ctx.exception.status, status)

    def test_main_auth_error_returns_nonzero_and_redacts_token(self) -> None:
        secret = "custom-secret-token-xyz"
        for status in (401, 403):
            with self.subTest(status=status):
                api = FakeGitHub([{"id": 101}])
                api.token = secret  # type: ignore[attr-defined]

                def fail_auth(repo, run_id, name, target, _status=status):
                    raise GitHubError(_status, f"bad token {secret}", "https://api.github.com/test")

                api.download_artifact_named = fail_auth  # type: ignore[method-assign]
                stdout = io.StringIO()
                stderr = io.StringIO()
                with tempfile.TemporaryDirectory() as tmp:
                    with mock.patch("scripts.ab_download_reports.GitHub", return_value=api):
                        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                            rc = main(["--repo", "o/core", "--out", tmp])
                self.assertEqual(rc, 1)
                self.assertEqual(stdout.getvalue(), "")
                self.assertIn(f"GitHub API {status}", stderr.getvalue())
                self.assertNotIn(secret, stderr.getvalue())
                self.assertIn("***", stderr.getvalue())

    def test_runs_as_direct_script(self) -> None:
        # Workflow вызывает `python scripts/ab_download_reports.py`, поэтому
        # `scripts.common` должен импортироваться и при прямом запуске файла
        # (не только через `python -m unittest` с корнем репо в sys.path).
        proc = subprocess.run(
            [sys.executable, "scripts/ab_download_reports.py", "--help"],
            cwd=REPO,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--repo", proc.stdout)


if __name__ == "__main__":
    unittest.main()
