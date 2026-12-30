"""Bounded reads в infra-скриптах: target_register/done_when_coverage/nvidia_key/
subissues/check_app.

Каждый внешний файл/тело ответа читается с капом; превышение уходит в
существующий путь ошибки сайта (HarnessError / OSError -> «Ошибка ввода» rc=2 /
ValueError -> «not readable» rc=2 / SubissueError / CheckAppError), а не в OOM.
Файл ровно в лимит читается байт-в-байт как раньше.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import (  # noqa: E402
    check_app,
    done_when_coverage,
    nvidia_key,
    subissues,
    target_register,
)
from scripts.common import HarnessError  # noqa: E402

TARGET_MANIFEST = 'alias: notes\nrepo: "o/old-notes"\nbranch: "main"\n'


class TargetRegisterBoundsTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_oversized_manifest_rejected_without_read(self) -> None:
        path = self.tmp / "notes.yml"
        path.write_text(TARGET_MANIFEST, encoding="utf-8")
        with mock.patch.object(target_register, "MAX_MANIFEST_BYTES", 16), \
                mock.patch.object(Path, "open", side_effect=AssertionError("opened")):
            with self.assertRaises(HarnessError) as ctx:
                target_register._read_manifest(path, "notes")
        self.assertIn("файл слишком большой", str(ctx.exception))

    def test_at_limit_manifest_is_identical(self) -> None:
        path = self.tmp / "notes.yml"
        path.write_text(TARGET_MANIFEST, encoding="utf-8")
        raw_len = len(TARGET_MANIFEST.encode("utf-8"))
        with mock.patch.object(target_register, "MAX_MANIFEST_BYTES", raw_len):
            manifest = target_register._read_manifest(path, "notes")
        self.assertEqual(
            manifest,
            {"alias": "notes", "repo": "o/old-notes", "branch": "main"},
        )

    def test_growth_past_cap_after_fstat_is_rejected(self) -> None:
        path = self.tmp / "notes.yml"
        path.write_text(TARGET_MANIFEST, encoding="utf-8")
        real_fstat = os.fstat

        def small_fstat(fd):
            st = real_fstat(fd)
            return os.stat_result((
                st.st_mode, st.st_ino, st.st_dev, st.st_nlink,
                st.st_uid, st.st_gid, 1,
                st.st_atime, st.st_mtime, st.st_ctime,
            ))

        with mock.patch.object(
            target_register, "MAX_MANIFEST_BYTES", len(TARGET_MANIFEST) - 1
        ), mock.patch.object(target_register.os, "fstat", side_effect=small_fstat):
            with self.assertRaises(HarnessError) as ctx:
                target_register._read_manifest(path, "notes")
        self.assertIn("файл слишком большой", str(ctx.exception))

    def test_plan_manifest_rename_does_not_use_unbounded_read_text(self) -> None:
        path = self.tmp / "notes.yml"
        path.write_text(TARGET_MANIFEST, encoding="utf-8")
        with mock.patch.object(
            Path, "read_text", side_effect=AssertionError("read_text used")
        ):
            plan = target_register.plan_manifest_rename(path, "o/new-notes")
        self.assertIn('repo: "o/new-notes"', plan["text"])
        self.assertEqual(plan["old_repo"], "o/old-notes")


class DoneWhenCoverageBoundsTest(unittest.TestCase):
    def _run_cli(self, args: list[str]) -> tuple[int, str, str]:
        import contextlib
        import io

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = done_when_coverage.main(args)
        return code, out.getvalue(), err.getvalue()

    def test_oversized_issue_body_is_input_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "issue.md"
            path.write_text("## Done when\n- npm run build\n", encoding="utf-8")
            with mock.patch.object(done_when_coverage, "MAX_ISSUE_BODY_BYTES", 8):
                code, out, err = self._run_cli(
                    ["--issue-body-file", str(path), "--json"]
                )
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("Ошибка ввода", err)
        self.assertIn("file too large", err)

    def test_at_limit_issue_body_is_identical(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "issue.md"
            body = "## Done when\n- npm run build\n"
            path.write_text(body, encoding="utf-8")
            with mock.patch.object(
                done_when_coverage, "MAX_ISSUE_BODY_BYTES", len(body.encode("utf-8"))
            ):
                code, out, err = self._run_cli(
                    [
                        "--issue-body-file", str(path),
                        "--checks", "npm run build", "--json",
                    ]
                )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["summary"]["covered"], 1)
        self.assertIn("все 1 пунктов покрыты", err)


class NvidiaKeyConfigBoundsTest(unittest.TestCase):
    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        import contextlib
        import io

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["nvidia_key.py", *argv]), \
                mock.patch.dict(os.environ, {"ALL_SECRETS_JSON": "{}"}, clear=True), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = nvidia_key.main()
        return code, out.getvalue(), err.getvalue()

    def test_oversized_config_fails_closed_without_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text(
                "providers:\n  nvidia:\n    queue: issue\n    secret: LEAKME\n",
                encoding="utf-8",
            )
            with mock.patch.object(nvidia_key, "MAX_CONFIG_BYTES", 8):
                code, out, err = self._run(
                    ["--queue", "issue", "--config", str(path)]
                )
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("not readable", err)
        self.assertNotIn("LEAKME", out + err)

    def test_at_limit_config_is_identical(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            text = "providers:\n  nvidia:\n    queue: issue\n"
            path.write_text(text, encoding="utf-8")
            with mock.patch.object(
                nvidia_key, "MAX_CONFIG_BYTES", len(text.encode("utf-8"))
            ):
                code, out, err = self._run(
                    ["--queue", "issue", "--config", str(path)]
                )
        self.assertEqual(code, 2)
        self.assertIn("no available NVIDIA secret", err)


class SubissuesResponseBoundsTest(unittest.TestCase):
    def _response(self, payload: bytes):
        resp = mock.MagicMock()
        resp.__enter__.return_value = resp
        resp.read.return_value = payload
        return resp

    def test_oversized_response_is_subissue_error(self) -> None:
        payload = json.dumps({"state": "open", "pad": "a" * 128}).encode("utf-8")
        resp = self._response(payload)
        gh = subissues.GitHub(token="")
        with mock.patch.object(subissues, "MAX_RESPONSE_BYTES", 32), \
                mock.patch.object(subissues._HTTP_OPENER, "open", return_value=resp):
            with self.assertRaises(subissues.SubissueError) as ctx:
                gh.get_issue("o/r", 1)
        self.assertIn("exceeds 32 bytes", str(ctx.exception))
        resp.read.assert_called_once_with(33)

    def test_at_limit_response_is_parsed_identically(self) -> None:
        payload = json.dumps({"state": "open"}).encode("utf-8")
        resp = self._response(payload)
        gh = subissues.GitHub(token="")
        with mock.patch.object(subissues, "MAX_RESPONSE_BYTES", len(payload)), \
                mock.patch.object(subissues._HTTP_OPENER, "open", return_value=resp):
            self.assertEqual(gh.get_issue("o/r", 1), {"state": "open"})


class CheckAppResponseBoundsTest(unittest.TestCase):
    def _response(self, payload: bytes, status: int = 200):
        resp = mock.MagicMock()
        resp.status = status
        resp.read.return_value = payload
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    def test_oversized_response_is_check_app_error_without_body(self) -> None:
        payload = b'{"value": "' + b"a" * 128 + b'"}'
        resp = self._response(payload)
        with mock.patch.object(check_app, "MAX_RESPONSE_BYTES", 32), \
                mock.patch.object(check_app._HTTP_OPENER, "open", return_value=resp):
            with self.assertRaises(check_app.CheckAppError) as ctx:
                check_app.api_get("/x", "tok")
        self.assertIn("exceeds 32 bytes", str(ctx.exception))
        resp.read.assert_called_once_with(33)

    def test_oversized_http_error_body_is_not_parsed(self) -> None:
        err = urllib_error(500, b"x" * 200)
        with mock.patch.object(check_app, "MAX_RESPONSE_BYTES", 32), \
                mock.patch.object(check_app._HTTP_OPENER, "open", side_effect=err):
            status, data = check_app.api_get("/x", "tok")
        self.assertEqual((status, data), (500, {}))

    def test_at_limit_response_is_identical(self) -> None:
        payload = b'{"value": "true"}'
        resp = self._response(payload)
        with mock.patch.object(check_app, "MAX_RESPONSE_BYTES", len(payload)), \
                mock.patch.object(check_app._HTTP_OPENER, "open", return_value=resp):
            status, data = check_app.api_get("/x", "tok")
        self.assertEqual((status, data), (200, {"value": "true"}))


def urllib_error(code: int, body: bytes):
    import io
    import urllib.error

    return urllib.error.HTTPError(
        url="https://api.github.com/x",
        code=code,
        msg="err",
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(body),
    )


if __name__ == "__main__":
    unittest.main()
