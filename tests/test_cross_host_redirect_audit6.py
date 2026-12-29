"""Cross-host 302 не уносит Bearer-токен/ключ в decision_model и daily (core-audit6).

P2-контраст с #469 (subissues/check_app): оба клиента ходили через
``urllib.request.urlopen`` (default opener), который на 302 на другой хост
сохраняет ``Authorization``. Теперь оба используют opener с
CrossHostRedirectHandler-контрактом (same-host redirect токен сохраняет,
cross-host — снимает).
"""
from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import daily, decision_model  # noqa: E402

SECRET = "secret-token-do-not-leak-0123456789"


class _RedirectNet:
    """Два localhost-сервера: first отвечает 302 на second, оба пишут seen."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str | None]] = []
        outer = self

        class Second(BaseHTTPRequestHandler):
            def _handle(self) -> None:
                outer.seen.append(("second", self.headers.get("Authorization")))
                body = b"{}"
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
                outer.seen.append(("first", self.headers.get("Authorization")))
                self.send_response(302)
                self.send_header(
                    "Location",
                    f"http://127.0.0.1:{second.server_address[1]}/steal",
                )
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


class DecisionModelRedirectTest(unittest.TestCase):
    def setUp(self) -> None:
        self.net = _RedirectNet()
        self.addCleanup(self.net.close)
        self._saved = {
            k: os.environ.get(k)
            for k in (
                "NVIDIA_API_KEY",
                "NVIDIA_API_KEY_1",
                "NVIDIA_API_KEY_2",
                "HARNESS_DECISION_BASE_URL",
                "HARNESS_DECISION_MODEL",
                "HARNESS_DECISION_TIMEOUT",
            )
        }

        def restore() -> None:
            for k, v in self._saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        self.addCleanup(restore)
        for k in self._saved:
            os.environ.pop(k, None)
        os.environ["NVIDIA_API_KEY"] = SECRET
        os.environ["HARNESS_DECISION_BASE_URL"] = self.net.first_url + "/v1"

    def test_cross_host_redirect_drops_bearer_key(self) -> None:
        with mock.patch.object(
            decision_model, "CONFIG_PATH", Path("/nonexistent-fah-config.yml")
        ), mock.patch.object(decision_model, "_sleep"):
            with self.assertRaises(decision_model.DecisionModelError):
                decision_model.decide("s", [{"name": "q", "type": "noul"}])
        self.assertEqual(len(self.net.seen), 2, self.net.seen)
        self.assertEqual(self.net.seen[0][1], f"Bearer {SECRET}")
        self.assertIsNone(self.net.seen[1][1], "302 унёс Bearer-ключ на чужой хост")


class DailyRedirectTest(unittest.TestCase):
    def setUp(self) -> None:
        self.net = _RedirectNet()
        self.addCleanup(self.net.close)

    def test_cross_host_redirect_drops_authorization(self) -> None:
        gh = daily.GitHub(token=SECRET, api=self.net.first_url)
        with mock.patch.object(daily, "API_URL", self.net.first_url):
            result = gh._request("GET", "/repos/o/r/issues/1")
        self.assertEqual(result, {})
        self.assertEqual(len(self.net.seen), 2, self.net.seen)
        self.assertEqual(self.net.seen[0][1], f"Bearer {SECRET}")
        self.assertIsNone(self.net.seen[1][1], "302 унёс Authorization на чужой хост")

    def test_redirect_location_not_leaked_as_auth_header(self) -> None:
        gh = daily.GitHub(token="", api=self.net.first_url)
        with mock.patch.object(daily, "API_URL", self.net.first_url):
            gh._request("GET", "/x")
        self.assertEqual(self.net.seen[0][1], None)
        self.assertEqual(self.net.seen[1][1], None)


if __name__ == "__main__":
    unittest.main()
