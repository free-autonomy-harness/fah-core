"""Core audit8: origin-redirect (scheme+host+port, запрет https->http downgrade)
в common/daily/repo_new/project_report и deep/big-int JSON в daily/project_report/ab_*.

Контракт как в subissues #486: Bearer остаётся только при точном совпадении
origin; смена scheme/host/port или downgrade https->http снимает заголовок.
"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ab_compare, ab_quality, common, daily, project_report, repo_new  # noqa: E402

SECRET = "secret-token-do-not-leak-0123456789"


def _handlers():
    return [
        ("common", common.CrossHostRedirectHandler()),
        ("daily", daily._CrossHostRedirectHandler()),
        ("repo_new", repo_new.CrossHostRedirectHandler()),
        ("project_report", project_report.CrossHostRedirectHandler()),
    ]


class RedirectOriginAudit8Test(unittest.TestCase):
    def _redirect(self, handler, url: str, newurl: str):
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {SECRET}"})
        return handler.redirect_request(req, None, 302, "Found", {}, newurl)

    def test_https_to_http_downgrade_same_host_drops_authorization(self) -> None:
        for name, handler in _handlers():
            with self.subTest(module=name):
                new = self._redirect(
                    handler,
                    "https://api.github.com/repos/o/r/issues/1",
                    "http://api.github.com/repos/o/r/issues/1",
                )
                self.assertIsNotNone(new)
                self.assertNotIn("Authorization", new.headers)
                self.assertNotIn("authorization", new.headers)

    def test_scheme_change_same_host_drops_authorization(self) -> None:
        for name, handler in _handlers():
            with self.subTest(module=name):
                new = self._redirect(
                    handler,
                    "http://api.github.com/repos/o/r/issues/1",
                    "https://api.github.com/repos/o/r/issues/1",
                )
                self.assertNotIn("Authorization", new.headers)

    def test_cross_host_or_port_drops_authorization(self) -> None:
        for name, handler in _handlers():
            with self.subTest(module=name):
                for newurl in (
                    "https://objects.githubusercontent.com/blob?sig=x",
                    "https://api.github.com:8443/repos/o/r/issues/1",
                    "https://api.github.com@evil.example/repos/o/r/issues/1",
                ):
                    new = self._redirect(
                        handler,
                        "https://api.github.com/repos/o/r/issues/1",
                        newurl,
                    )
                    self.assertNotIn("Authorization", new.headers, newurl)

    def test_same_origin_and_default_port_keeps_authorization(self) -> None:
        for name, handler in _handlers():
            with self.subTest(module=name):
                for newurl in (
                    "https://api.github.com/repos/o/new/issues/2",
                    "https://api.github.com:443/repos/o/new/issues/2",
                    "https://API.GITHUB.COM/repos/o/new/issues/2",
                ):
                    new = self._redirect(
                        handler,
                        "https://api.github.com/repos/o/old/issues/1",
                        newurl,
                    )
                    self.assertEqual(new.headers.get("Authorization"), f"Bearer {SECRET}")

    def test_invalid_port_fail_closed(self) -> None:
        for name, handler in _handlers():
            with self.subTest(module=name):
                new = self._redirect(
                    handler,
                    "https://api.github.com/repos/o/r/issues/1",
                    "https://api.github.com:99999/repos/o/r/issues/3",
                )
                self.assertNotIn("Authorization", new.headers)


class _Resp:
    def __init__(self, raw: bytes) -> None:
        self._raw = raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, limit: int = -1) -> bytes:
        return self._raw if limit is None or limit < 0 else self._raw[:limit]


class JsonLimitsAudit8Test(unittest.TestCase):
    DEEP = ("[" * 100000 + "]" * 100000).encode()
    BIGINT = ('{"iteration": ' + "9" * 5000 + "}").encode()

    def test_daily_request_deep_and_bigint_raise_github_error(self) -> None:
        for payload in (self.DEEP, self.BIGINT):
            with self.subTest(payload=payload[:10]):
                gh = daily.GitHub(token=SECRET, api="https://api.github.com")
                with mock.patch.object(
                    daily._HTTP_OPENER, "open", side_effect=lambda *a, _p=payload, **k: _Resp(_p)
                ):
                    with self.assertRaises(daily.GitHubError):
                        gh._request("GET", "/repos/o/r/issues/1")

    def test_project_report_request_deep_and_bigint_raise_github_error(self) -> None:
        for payload in (self.DEEP, self.BIGINT):
            with self.subTest(payload=payload[:10]):
                gh = project_report.GitHub(token=SECRET)
                with mock.patch.object(
                    project_report._HTTP_OPENER, "open", side_effect=lambda *a, _p=payload, **k: _Resp(_p)
                ):
                    with self.assertRaises(project_report.GitHubError):
                        gh.get_issue("o/r", 1)

    def test_ab_compare_load_report_deep_and_bigint_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for name, payload in (("deep.json", self.DEEP), ("bigint.json", self.BIGINT)):
                path = Path(tmp) / name
                path.write_bytes(payload)
                with self.subTest(name=name):
                    self.assertIsNone(ab_compare.load_report(path))

    def test_ab_quality_load_json_any_deep_and_bigint_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for name, payload in (("deep.json", self.DEEP), ("bigint.json", self.BIGINT)):
                path = Path(tmp) / name
                path.write_bytes(payload)
                with self.subTest(name=name):
                    self.assertIsNone(ab_quality.load_json_any(path))


if __name__ == "__main__":
    unittest.main()
