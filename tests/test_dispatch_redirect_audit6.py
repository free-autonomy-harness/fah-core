"""Cross-host 302 не уносит Bearer-ключ в dispatch (core-audit6, нит 5).

P2-контраст с #469/#482: ``_nim_post``/``call_triage_model`` ходили через
``urllib.request.urlopen`` (default opener), который на 302 на другой хост
сохраняет ``Authorization``. Теперь используется opener с
CrossHostRedirectHandler-контрактом (same-host redirect токен сохраняет,
cross-host — снимает).
"""
from __future__ import annotations

import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import dispatch  # noqa: E402

SECRET = "secret-token-do-not-leak-0123456789"


class _RedirectNet:
    """Два localhost-сервера: first отвечает 302 на second (или same-host)."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str, str | None]] = []
        outer = self

        class Second(BaseHTTPRequestHandler):
            def _handle(self) -> None:
                outer.seen.append(
                    ("second", self.path, self.headers.get("Authorization"))
                )
                if self.path == "/steal":
                    body = b"{}"
                else:
                    # Нормальный ответ chat-completions (same-host и без редиректа).
                    body = (
                        b'{"choices":[{"message":{"content":"ok"}}]}'
                    )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            do_GET = _handle
            do_POST = _handle

            def log_message(self, *args):  # noqa: D401
                return

        second = ThreadingHTTPServer(("127.0.0.1", 0), Second)

        class First(BaseHTTPRequestHandler):
            def _handle(self) -> None:
                outer.seen.append(("first", self.path, self.headers.get("Authorization")))
                if self.path == "/cross":
                    location = f"http://127.0.0.1:{second.server_address[1]}/steal"
                elif self.path == "/same":
                    location = f"http://127.0.0.1:{first.server_address[1]}/ok"
                else:
                    body = b'{"choices":[{"message":{"content":"ok"}}]}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(body)
                    return
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = _handle
            do_POST = _handle

            def log_message(self, *args):  # noqa: D401
                return

        first = ThreadingHTTPServer(("127.0.0.1", 0), First)
        for srv in (first, second):
            threading.Thread(
                target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
            ).start()
        self.first = first
        self.second = second
        self.first_url = f"http://127.0.0.1:{first.server_address[1]}"

    def close(self) -> None:
        for srv in (self.first, self.second):
            try:
                srv.shutdown()
            finally:
                srv.server_close()


class DispatchRedirectTest(unittest.TestCase):
    def setUp(self) -> None:
        self.net = _RedirectNet()
        self.addCleanup(self.net.close)
        self.headers = {"Authorization": f"Bearer {SECRET}", "Content-Type": "application/json"}

    def test_cross_host_redirect_drops_authorization(self) -> None:
        data = dispatch._nim_post(
            self.net.first_url + "/cross", {"x": 1}, dict(self.headers), 5
        )
        self.assertEqual(data, {})
        self.assertEqual(len(self.net.seen), 2, self.net.seen)
        self.assertEqual(self.net.seen[0][2], f"Bearer {SECRET}")
        self.assertIsNone(
            self.net.seen[1][2], "302 унёс Authorization на чужой хост (cross-host)"
        )

    def test_same_host_redirect_keeps_authorization(self) -> None:
        data = dispatch._nim_post(
            self.net.first_url + "/same", {"x": 1}, dict(self.headers), 5
        )
        self.assertEqual(data["choices"][0]["message"]["content"], "ok")
        self.assertEqual(len(self.net.seen), 2, self.net.seen)
        self.assertEqual(self.net.seen[0][2], f"Bearer {SECRET}")
        self.assertEqual(self.net.seen[1][2], f"Bearer {SECRET}")

    def test_normal_call_without_redirect_works(self) -> None:
        data = dispatch._nim_post(
            self.net.first_url + "/ok", {"x": 1}, dict(self.headers), 5
        )
        self.assertEqual(data["choices"][0]["message"]["content"], "ok")
        self.assertEqual(len(self.net.seen), 1, self.net.seen)
        self.assertEqual(self.net.seen[0][2], f"Bearer {SECRET}")

    def test_call_triage_model_cross_host_redirect_drops_bearer_key(self) -> None:
        with mock.patch.object(
            dispatch, "NVIDIA_TRIAGE_URL", self.net.first_url + "/cross"
        ):
            with self.assertRaises(dispatch.HarnessError):
                dispatch.call_triage_model(
                    "Задача", model="m", api_key=SECRET, timeout=5
                )
        self.assertEqual(len(self.net.seen), 2, self.net.seen)
        self.assertEqual(self.net.seen[0][2], f"Bearer {SECRET}")
        self.assertIsNone(
            self.net.seen[1][2], "302 унёс Bearer-ключ triage на чужой хост"
        )


if __name__ == "__main__":
    unittest.main()
