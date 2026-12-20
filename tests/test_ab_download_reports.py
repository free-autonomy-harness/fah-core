from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

from scripts.ab_download_reports import download_reports
from scripts.common import HarnessError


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
