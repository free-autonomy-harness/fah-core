#!/usr/bin/env python3
"""Unit tests for scripts/check_app.py."""
from __future__ import annotations

import base64
import hashlib
import io
import os
import subprocess
import sys
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_app


def _http_error(code: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://api.github.com/test",
        code=code,
        msg="err",
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(body),
    )


class TestCheckApp(unittest.TestCase):
    def _run_main(self, env: dict[str, str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with patch.dict(os.environ, env, clear=True):
            with redirect_stdout(out), redirect_stderr(err):
                rc = check_app.main()
        return rc, out.getvalue(), err.getvalue()

    def test_empty_app_private_key_returns_1(self) -> None:
        rc, out, err = self._run_main({"APP_PRIVATE_KEY": "   ", "GH_TOKEN": "tok-secret"})
        self.assertEqual(rc, 1)
        self.assertIn("APP_PRIVATE_KEY", err)
        self.assertNotIn("tok-secret", out + err)

    def test_empty_gh_token_returns_1(self) -> None:
        rc, out, err = self._run_main({"APP_PRIVATE_KEY": "pem-secret", "GH_TOKEN": ""})
        self.assertEqual(rc, 1)
        self.assertIn("GH_TOKEN", err)
        self.assertNotIn("pem-secret", out + err)

    def test_openssl_check_failure_returns_1(self) -> None:
        secret_key = "SECRET_PRIVATE_KEY_MATERIAL"
        secret_tok = "SECRET_GH_TOKEN_MATERIAL"
        failed_check = subprocess.CompletedProcess(
            args=["openssl", "pkey"], returncode=1, stdout="", stderr="bad key"
        )
        with patch("check_app.subprocess.run", return_value=failed_check) as mock_run, patch(
            "check_app.api_get"
        ) as mock_api:
            rc, out, err = self._run_main(
                {"APP_PRIVATE_KEY": secret_key, "GH_TOKEN": secret_tok}
            )

        self.assertEqual(rc, 1)
        mock_run.assert_called_once()
        self.assertFalse(mock_run.call_args.kwargs.get("shell", False))
        mock_api.assert_not_called()
        self.assertNotIn(secret_key, out + err)
        self.assertNotIn(secret_tok, out + err)

    def test_openssl_pubkey_failure_returns_1(self) -> None:
        secret_key = "SECRET_PRIVATE_KEY_MATERIAL"
        secret_tok = "SECRET_GH_TOKEN_MATERIAL"
        ok_check = subprocess.CompletedProcess(
            args=["openssl", "pkey"], returncode=0, stdout="RSA key ok\n", stderr=""
        )
        fail_pub = subprocess.CompletedProcess(
            args=["openssl", "pkey"], returncode=2, stdout=b"", stderr=b"pub error"
        )
        with patch("check_app.subprocess.run", side_effect=[ok_check, fail_pub]) as mock_run, patch(
            "check_app.api_get"
        ) as mock_api:
            rc, out, err = self._run_main(
                {"APP_PRIVATE_KEY": secret_key, "GH_TOKEN": secret_tok}
            )

        self.assertEqual(rc, 1)
        self.assertEqual(mock_run.call_count, 2)
        for call in mock_run.call_args_list:
            self.assertFalse(call.kwargs.get("shell", False))
        mock_api.assert_not_called()
        self.assertNotIn(secret_key, out + err)
        self.assertNotIn(secret_tok, out + err)

    def test_fingerprint_computed_without_shell_and_repo_override_no_secret_leak(self) -> None:
        secret_key = "-----BEGIN RSA PRIVATE KEY-----\nSECRET_KEY_BODY\n-----END RSA PRIVATE KEY-----"
        secret_tok = "ghs_super_secret_token_value"
        der_bytes = b"\x30\x82\x01\x22mock-der-public-key"
        expected_fp = base64.b64encode(hashlib.sha256(der_bytes).digest()).decode("ascii")

        ok_check = subprocess.CompletedProcess(
            args=["openssl", "pkey"], returncode=0, stdout="RSA key ok\n", stderr=""
        )
        ok_pub = subprocess.CompletedProcess(
            args=["openssl", "pkey"], returncode=0, stdout=der_bytes, stderr=b""
        )

        api_calls: list[str] = []

        def fake_api_get(path: str, token: str) -> tuple[int, dict]:
            api_calls.append(path)
            self.assertEqual(token, secret_tok)
            if path.startswith("/installation/repositories"):
                return 200, {"repositories": [{"full_name": "custom-org/custom-repo"}]}
            return 200, {"value": "false"}

        with patch("check_app.subprocess.run", side_effect=[ok_check, ok_pub]) as mock_run, patch(
            "check_app.api_get", side_effect=fake_api_get
        ):
            rc, out, err = self._run_main(
                {
                    "APP_PRIVATE_KEY": secret_key,
                    "GH_TOKEN": secret_tok,
                    "GITHUB_REPOSITORY": "custom-org/custom-repo",
                }
            )

        self.assertEqual(rc, 0)
        self.assertEqual(mock_run.call_count, 2)
        first_args = mock_run.call_args_list[0].args[0]
        second_args = mock_run.call_args_list[1].args[0]
        self.assertIsInstance(first_args, list)
        self.assertIsInstance(second_args, list)
        self.assertEqual(first_args[:2], ["openssl", "pkey"])
        self.assertEqual(second_args[:2], ["openssl", "pkey"])
        self.assertIn("-pubout", second_args)
        self.assertIn("DER", second_args)
        for call in mock_run.call_args_list:
            self.assertFalse(call.kwargs.get("shell", False))

        self.assertIn(expected_fp, out)
        self.assertIn("/repos/custom-org/custom-repo/actions/variables/HARNESS_PAUSED", api_calls)
        self.assertNotIn(secret_key, out + err)
        self.assertNotIn("SECRET_KEY_BODY", out + err)
        self.assertNotIn(secret_tok, out + err)

    def test_invalid_github_repository_returns_1(self) -> None:
        for bad_repo in ("noslash", "../evil", "a/b/c", "org/repo?x=1"):
            with self.subTest(bad_repo=bad_repo):
                rc, out, err = self._run_main(
                    {
                        "APP_PRIVATE_KEY": "secret-key",
                        "GH_TOKEN": "secret-tok",
                        "GITHUB_REPOSITORY": bad_repo,
                    }
                )
                self.assertEqual(rc, 1)
                self.assertIn("GITHUB_REPOSITORY", err)
                self.assertNotIn("secret-key", out + err)
                self.assertNotIn("secret-tok", out + err)

    def test_default_repository_when_env_unset_or_empty(self) -> None:
        self.assertEqual(check_app.normalize_repo(None), "free-autonomy-harness/fah-core")
        self.assertEqual(check_app.normalize_repo("   "), "free-autonomy-harness/fah-core")
        self.assertEqual(check_app.normalize_repo(" /owner/repo/ "), "owner/repo")

    def test_api_get_200_403_404_and_non_json_502(self) -> None:
        resp_200 = MagicMock()
        resp_200.status = 200
        resp_200.read.return_value = b'{"value": "true"}'
        resp_200.__enter__.return_value = resp_200
        resp_200.__exit__.return_value = False

        with patch.object(check_app._HTTP_OPENER, "open", return_value=resp_200):
            status, data = check_app.api_get("/repos/o/r/actions/variables/HARNESS_PAUSED", "tok")
        self.assertEqual((status, data), (200, {"value": "true"}))

        with patch.object(
            check_app._HTTP_OPENER, "open",
            side_effect=_http_error(403, b'{"message": "Resource not accessible by integration"}'),
        ):
            status, data = check_app.api_get("/repos/o/r/actions/variables/HARNESS_PAUSED", "tok")
        self.assertEqual(status, 403)
        self.assertEqual(data.get("message"), "Resource not accessible by integration")

        with patch.object(
            check_app._HTTP_OPENER, "open",
            side_effect=_http_error(404, b""),
        ):
            status, data = check_app.api_get("/repos/o/r/actions/variables/HARNESS_PAUSED", "tok")
        self.assertEqual((status, data), (404, {}))

        with patch.object(
            check_app._HTTP_OPENER, "open",
            side_effect=_http_error(502, b"<html><body>502 Bad Gateway</body></html>"),
        ):
            status, data = check_app.api_get("/repos/o/r/actions/variables/HARNESS_PAUSED", "tok")
        self.assertEqual(status, 502)
        self.assertIn("502 Bad Gateway", data.get("raw", ""))

    def test_cross_host_redirect_drops_authorization(self) -> None:
        # 302 на другой localhost (другой порт) не должен унести Bearer-токен.
        seen: list[tuple[str, str | None]] = []

        def reply(handler: BaseHTTPRequestHandler, status: int, body: bytes = b"") -> None:
            handler.send_response(status)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            if body:
                handler.wfile.write(body)

        class Second(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                seen.append(("second", self.headers.get("Authorization")))
                reply(self, 200, b'{"value": "false"}')

            def log_message(self, *args):  # noqa: D401
                return

        second = ThreadingHTTPServer(("127.0.0.1", 0), Second)

        class First(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                seen.append(("first", self.headers.get("Authorization")))
                self.send_response(302)
                self.send_header(
                    "Location",
                    f"http://127.0.0.1:{second.server_address[1]}/target",
                )
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):  # noqa: D401
                return

        first = ThreadingHTTPServer(("127.0.0.1", 0), First)
        for srv in (first, second):
            threading.Thread(
                target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
            ).start()
        self.addCleanup(first.server_close)
        self.addCleanup(second.server_close)
        self.addCleanup(first.shutdown)
        self.addCleanup(second.shutdown)

        with patch.object(check_app, "API_BASE", f"http://127.0.0.1:{first.server_address[1]}"):
            status, data = check_app.api_get("/repos/o/r/actions/variables/HARNESS_PAUSED", "tok-secret")

        self.assertEqual(status, 200)
        self.assertEqual(data, {"value": "false"})
        self.assertEqual(
            seen,
            [("first", "Bearer tok-secret"), ("second", None)],
        )

    def test_urlerror_raises_clean_error_and_main_no_traceback(self) -> None:
        err = urllib.error.URLError("connection refused to api.github.com")
        with patch.object(check_app._HTTP_OPENER, "open", side_effect=err):
            with self.assertRaises(check_app.CheckAppError) as ctx:
                check_app.api_get("/repos/o/r/actions/variables/HARNESS_PAUSED", "tok-secret")
        self.assertIn("network error", str(ctx.exception))
        self.assertIn("connection refused", str(ctx.exception))
        self.assertNotIn("tok-secret", str(ctx.exception))

        secret_key = "SECRET_PRIVATE_KEY_MATERIAL"
        secret_tok = "SECRET_GH_TOKEN_MATERIAL"
        ok_check = subprocess.CompletedProcess(
            args=["openssl", "pkey"], returncode=0, stdout="RSA key ok\n", stderr=""
        )
        ok_pub = subprocess.CompletedProcess(
            args=["openssl", "pkey"], returncode=0, stdout=b"pub-der", stderr=b""
        )
        with patch("check_app.subprocess.run", side_effect=[ok_check, ok_pub]), patch.object(
            check_app._HTTP_OPENER, "open", side_effect=err
        ):
            rc, out, err_out = self._run_main(
                {"APP_PRIVATE_KEY": secret_key, "GH_TOKEN": secret_tok}
            )
        self.assertEqual(rc, 1)
        self.assertIn("error:", err_out)
        self.assertIn("network error", err_out)
        self.assertNotIn("Traceback", out + err_out)
        self.assertNotIn(secret_key, out + err_out)
        self.assertNotIn(secret_tok, out + err_out)

    def test_parse_json_body_fails_closed_on_json_limits(self) -> None:
        # Ответ API не доверенный: лимит цифр int и глубокая вложенность.
        payloads = [('{"a": ' * 100000 + "1" + "}" * 100000).encode()]
        if sys.get_int_max_str_digits():
            payloads.append(('{"n": ' + "9" * 5000 + "}").encode())
        for raw in payloads:
            with self.subTest(size=len(raw)):
                data = check_app._parse_json_body(raw)
                self.assertIn("raw", data)


if __name__ == "__main__":
    unittest.main()
