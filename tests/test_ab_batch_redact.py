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

        real_read_text = ab_batch._read_bounded_text

        def fake_read_text(path, *args, **kwargs):
            if Path(path).name == failing_name:
                raise OSError(5, message)
            return real_read_text(path, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"FAKE_BATCH_TOKEN": secrets["ENV_TOKEN"]}), \
                    mock.patch.object(ab_batch, "_read_bounded_text", fake_read_text):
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


class OpensslStderrRedactTest(unittest.TestCase):
    """P3-15/16: stderr openssl → HarnessError без секрета (redact ДО [:300])."""

    def _run_with_openssl_stderr(self, stderr_text: str):
        class FailingProc:
            returncode = 1
            stderr = stderr_text

        with mock.patch.object(
            ab_batch.subprocess, "run", return_value=FailingProc()
        ):
            source = ab_batch.AppTokenSource(
                "1", "not a pem key", [CORE], signer=None
            )
            with self.assertRaises(HarnessError) as ctx:
                source._sign_rs256(b"data")
        return str(ctx.exception)

    def test_openssl_stderr_with_secret_is_redacted(self):
        secrets = runtime_secrets()
        # Секрет стоит после 300-го символа и пересекает границу усечения:
        # редакция обязана идти ДО [:300], иначе хвост секрета утечёт.
        prefix = "openssl: " + ("x" * 286)
        stderr_text = (
            prefix + f" {secrets['PAT']} {secrets['ENV_TOKEN']} {secrets['SK']}"
        )
        with mock.patch.dict(os.environ, {"FAKE_BATCH_TOKEN": secrets["ENV_TOKEN"]}):
            message = self._run_with_openssl_stderr(stderr_text)
        self.assertIn("openssl", message)
        self.assertIn("***", message)
        self.assertLessEqual(len(message), 300 + 90)
        for raw in secrets.values():
            self.assertNotIn(raw, message)
        # Частичный секрет на границе усечения тоже не должен остаться.
        self.assertNotIn(secrets["PAT"][:20], message)

    def test_openssl_stderr_normal_text_kept(self):
        message = self._run_with_openssl_stderr("could not load private key")
        self.assertIn("could not load private key", message)
        self.assertNotIn("***", message)


class MetaFieldsRedactTest(unittest.TestCase):
    """P3-15/16: поля внешнего meta.json в отчёте без секретов."""

    class Downloading:
        def __init__(self, files):
            self.files = files

        def get_variable(self, repo, name):
            return None

        def list_issues(self, repo, **kwargs):
            return []

        def download_artifact_named(self, repo, run_id, name, dest):
            dest = Path(dest)
            dest.mkdir(parents=True, exist_ok=True)
            for filename, content in self.files.items():
                (dest / filename).write_text(content, encoding="utf-8")
            return dest

        def get(self, path, **kwargs):
            return {"workflow_runs": []}

        def dispatch_workflow(self, repo, workflow, ref, inputs):
            raise AssertionError("не должно диспатчиться")

    def _report_with_meta(self, meta: dict, tmp: str, secrets):
        files = {"meta.json": json.dumps(meta)}
        report_path = Path(tmp) / "ab_batch_report.json"
        with mock.patch.dict(os.environ, {"FAKE_BATCH_TOKEN": secrets["ENV_TOKEN"]}):
            batch = ab_batch.Batch(self.Downloading(files), make_config(tmp, pairs=[]))
            metrics = batch.collect_metrics(123)
            batch.report["probe_metrics"] = metrics
            batch._flush()
        return metrics, report_path.read_text(encoding="utf-8")

    def test_meta_fields_with_secret_masked_in_report_file(self):
        secrets = runtime_secrets()
        meta = {
            "status": "success",
            "attempts": [{"kind": "route", "duration_s": 1.0}],
            "merge_sha": f"deadbeef {secrets['PAT']}",
            "retries": 1,
            "retry_reason": f"verify failed: {secrets['SK']}",
            "patch_files": [f"src/{secrets['ENV_TOKEN']}.py", "src/ok.py"],
            "scope_files": ["src/ok.py"],
        }
        with tempfile.TemporaryDirectory() as tmp:
            metrics, on_disk = self._report_with_meta(meta, tmp, secrets)
        on_disk_json = json.loads(on_disk)
        stored = on_disk_json["probe_metrics"]
        for raw in secrets.values():
            self.assertNotIn(raw, on_disk)
            self.assertNotIn(raw, json.dumps(metrics, ensure_ascii=False))
            self.assertNotIn(raw, json.dumps(stored, ensure_ascii=False))
        self.assertIn("***", metrics["merge_sha"])
        self.assertIn("***", metrics["retry_reason"])
        self.assertIn("***", metrics["patch_files"][0])
        self.assertEqual(len(metrics["regression_files"]), 1)
        self.assertIn("***", metrics["regression_files"][0])
        # Факт/структура не потеряны.
        self.assertIn("deadbeef", metrics["merge_sha"])
        self.assertIn("verify failed", metrics["retry_reason"])
        self.assertEqual(metrics["patch_files"][1], "src/ok.py")

    def test_meta_fields_normal_values_unchanged(self):
        secrets = runtime_secrets()
        meta = {
            "status": "success",
            "attempts": [{"kind": "route", "duration_s": 1.0}],
            "merge_sha": "a" * 40,
            "retries": 2,
            "retry_reason": "429 rate limit",
            "patch_files": ["src/a.py", "tests/test_a.py"],
            "scope_files": ["src/", "tests/"],
        }
        with tempfile.TemporaryDirectory() as tmp:
            metrics, on_disk = self._report_with_meta(meta, tmp, secrets)
        self.assertEqual(metrics["merge_sha"], "a" * 40)
        self.assertEqual(metrics["retry_reason"], "429 rate limit")
        self.assertEqual(metrics["patch_files"], ["src/a.py", "tests/test_a.py"])
        self.assertEqual(metrics["regression_files"], [])
        self.assertNotIn("***", on_disk)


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
