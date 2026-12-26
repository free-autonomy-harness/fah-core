"""Редакция секретов в текстах исключений ab_batch (F1+F2 P3-аудит).

GitHubError.__str__ несёт сырое тело API-ответа (до 800 байт), а
ab_batch_report.json уезжает в артефакт и step summary (ab-batch.yml) —
всё публично. Тексты исключений в report["error"], metrics["error"] и
stderr должны проходить через redact_secrets + redact_secret_values:
секреты маскируются, факт/статус ошибки не меняются. Секреты в тестах
генерируются в рантайме, литеральных токенов нет.
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
import uuid
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ab_batch  # noqa: E402
from scripts.common import GitHubError, HarnessError  # noqa: E402

CORE = "o/fah-core"
WORK = "o/fah-work"
TARGET_REPO = "o/fain"


def runtime_secrets() -> dict[str, str]:
    """Секретоподобные строки, которых нет в литералах теста."""
    return {
        "PAT": "github_pat_" + uuid.uuid4().hex + uuid.uuid4().hex,
        "ENV_TOKEN": uuid.uuid4().hex + uuid.uuid4().hex,
        "SK": "sk-" + uuid.uuid4().hex + uuid.uuid4().hex,
    }


class RaisingGitHub:
    """Минимальный фейк: set_variable падает GitHubError с телом-секретом."""

    def __init__(self, body: str) -> None:
        self.body = body

    def list_issues(self, repo, **kwargs):
        return []

    def get_variable(self, repo, name):
        return None

    def set_variable(self, repo, name, value):
        raise GitHubError(
            403,
            self.body,
            f"https://api.github.com/repos/{repo}/actions/variables/{name}",
        )

    def delete_variable(self, repo, name):
        pass


def make_config(tmpdir: str, pairs, **overrides):
    cfg = {
        "pairs": pairs,
        "target": "fain",
        "target_repo": TARGET_REPO,
        "issue_repo": CORE,
        "work_repo": WORK,
        "model_route": ab_batch.DEFAULT_CHAIN[0],
        "chain": list(ab_batch.DEFAULT_CHAIN),
        "dry_run": True,
        "max_pairs": None,
        "report": str(Path(tmpdir) / "ab_batch_report.json"),
        "poll_interval": 0,
        "run_timeout": 60,
        "publish_timeout": 60,
        "preflight_timeout": 60,
        "skip_preflight": True,
    }
    cfg.update(overrides)
    return cfg


class ReportErrorRedactTest(unittest.TestCase):
    """F1: GitHubError из set_variable → report["error"] и файл отчёта без секрета."""

    def test_github_error_body_masked_in_report_and_artifact_file(self):
        secrets = runtime_secrets()
        body = (
            f"Validation Failed: {'PAT=' + secrets['PAT']} "
            f"token {secrets['ENV_TOKEN']} sk {secrets['SK']}"
        )
        with tempfile.TemporaryDirectory() as tmp:
            api = RaisingGitHub(body)
            report_path = Path(tmp) / "ab_batch_report.json"
            with mock.patch.dict(os.environ, {"FAKE_BATCH_TOKEN": secrets["ENV_TOKEN"]}):
                report = ab_batch.Batch(api, make_config(tmp, pairs=[])).run()

            self.assertEqual(report["status"], "failed")
            error = report["error"]
            self.assertIn("***", error)
            for raw in secrets.values():
                self.assertNotIn(raw, error)
            # Файл отчёта — то, что уезжает в артефакт и step summary.
            on_disk = report_path.read_text(encoding="utf-8")
            self.assertIn("***", on_disk)
            for raw in secrets.values():
                self.assertNotIn(raw, on_disk)
            # Факт ошибки не потерян.
            self.assertIn("GitHub API 403", error)


class MetricsErrorRedactTest(unittest.TestCase):
    """F2: ошибка скачивания артефакта → metrics["error"] без секрета."""

    def test_artifact_download_error_masked(self):
        secrets = runtime_secrets()
        message = f"artifact download failed: {secrets['SK']} {secrets['ENV_TOKEN']}"

        class FailingDownload:
            def get_variable(self, repo, name):
                return None

            def download_artifact_named(self, repo, run_id, name, dest):
                raise HarnessError(message)

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"FAKE_BATCH_TOKEN": secrets["ENV_TOKEN"]}):
                batch = ab_batch.Batch(FailingDownload(), make_config(tmp, pairs=[]))
                metrics = batch.collect_metrics(123)

        self.assertIn("artifact:", metrics["error"])
        self.assertIn("***", metrics["error"])
        for raw in secrets.values():
            self.assertNotIn(raw, metrics["error"])

    def _collect_with_read_text_error(self, failing_name: str, secrets):
        """Артефакт с файлом, чтение которого падает OSError с секретом."""
        message = f"read failed {secrets['SK']} {secrets['ENV_TOKEN']}"

        class Downloading:
            def get_variable(self, repo, name):
                return None

            def download_artifact_named(self, repo, run_id, name, dest):
                dest = Path(dest)
                dest.mkdir(parents=True, exist_ok=True)
                (dest / "meta.json").write_text("{}", encoding="utf-8")
                (dest / "memory.json").write_text("{}", encoding="utf-8")

        real_read_text = Path.read_text

        def fake_read_text(path_self, *args, **kwargs):
            if path_self.name == failing_name:
                raise OSError(5, message)
            return real_read_text(path_self, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"FAKE_BATCH_TOKEN": secrets["ENV_TOKEN"]}), \
                    mock.patch.object(Path, "read_text", fake_read_text):
                batch = ab_batch.Batch(Downloading(), make_config(tmp, pairs=[]))
                return batch.collect_metrics(123)

    def test_meta_json_oserror_masked(self):
        secrets = runtime_secrets()
        metrics = self._collect_with_read_text_error("meta.json", secrets)
        error = metrics["error"]
        self.assertIsNotNone(error)
        self.assertIn("artifact: meta.json:", error)
        self.assertIn("***", error)
        for raw in secrets.values():
            self.assertNotIn(raw, error)

    def test_memory_json_oserror_masked(self):
        secrets = runtime_secrets()
        metrics = self._collect_with_read_text_error("memory.json", secrets)
        error = metrics["error"]
        self.assertIsNotNone(error)
        self.assertIn("artifact: memory.json:", error)
        self.assertIn("***", error)
        for raw in secrets.values():
            self.assertNotIn(raw, error)


class StderrRedactTest(unittest.TestCase):
    """F2: wait_only печатает в stderr ошибку GitHub без секрета."""

    def test_wait_only_stderr_masked(self):
        secrets = runtime_secrets()
        body = f"Server error: {secrets['PAT']} {secrets['ENV_TOKEN']}"

        class FailingWait:
            def list_issues(self, repo, **kwargs):
                return []

            def get_variable(self, repo, name):
                return None

        api = FailingWait()
        stderr = io.StringIO()
        with mock.patch.object(ab_batch, "GitHub", lambda: api), \
                mock.patch.object(
                    ab_batch, "wait_for_free_slot",
                    side_effect=GitHubError(500, body, "https://api.github.com/x"),
                ), \
                mock.patch.dict(os.environ, {"FAKE_BATCH_TOKEN": secrets["ENV_TOKEN"]}):
            with redirect_stderr(stderr):
                rc = ab_batch.main(["--wait-only", "--slot-wait-seconds", "0",
                                    "--issue-repo", CORE])

        self.assertEqual(rc, 2)
        out = stderr.getvalue()
        self.assertIn("ошибка:", out)
        self.assertIn("***", out)
        for raw in secrets.values():
            self.assertNotIn(raw, out)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
