from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from guard import check as guard_check
from publish import run as publish_run
from scripts import common, daily, decision_model, dispatch, slot_lease, unconfirmed_review
from verify import profiles as verify_profiles
from verify import run as verify_run


DEEP_NESTING = "[" * 1500 + "1" + "]" * 1500


class _SizedResp:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status
        self.headers = {}
        self.read_args: list[int | None] = []

    def read(self, n: int = -1) -> bytes:
        self.read_args.append(n)
        if n < 0:
            return self._body
        return self._body[:n]

    def __enter__(self) -> _SizedResp:
        return self

    def __exit__(self, *args: object) -> bool:
        return False


class _BoundedHttpError(urllib.error.HTTPError):
    def __init__(self, url: str, code: int, body: bytes) -> None:
        super().__init__(url, code, "err", {}, io.BytesIO(body))
        self.read_args: list[int | None] = []

    def read(self, amt: int | None = None) -> bytes:  # type: ignore[override]
        self.read_args.append(amt)
        return self.fp.read(amt)  # type: ignore[union-attr]


class CommonAndDailyHttpBoundsTest(unittest.TestCase):
    def test_common_github_rejects_oversized_response(self) -> None:
        gh = common.GitHub(token="t0k")
        gh.api = "https://api.github.com"
        resp = _SizedResp(b'{"a": "' + b"x" * 200 + b'"}')
        with (
            mock.patch.object(common, "MAX_RESPONSE_BYTES", 64),
            mock.patch("scripts.common._HTTP_OPENER.open", return_value=resp),
        ):
            with self.assertRaises(common.HarnessError):
                gh.get("/x")
        self.assertEqual(resp.read_args, [65])

    def test_common_github_bounds_http_error_read(self) -> None:
        gh = common.GitHub(token="t0k")
        gh.api = "https://api.github.com"
        err = _BoundedHttpError("https://api.github.com/x", 500, b"E" * 200)
        with (
            mock.patch.object(common, "MAX_ERROR_BODY_BYTES", 32),
            mock.patch("scripts.common._HTTP_OPENER.open", side_effect=err),
        ):
            with self.assertRaises(common.GitHubError) as ctx:
                gh.get("/x")
        self.assertEqual(err.read_args, [32])
        self.assertLessEqual(len(ctx.exception.body), 32)

    def test_daily_github_rejects_oversized_response(self) -> None:
        gh = daily.GitHub(token="t0k")
        gh.api = "https://api.github.com"
        resp = _SizedResp(b'{"a": "' + b"x" * 200 + b'"}')
        with (
            mock.patch.object(daily, "MAX_RESPONSE_BYTES", 64),
            mock.patch("scripts.daily._HTTP_OPENER.open", return_value=resp),
        ):
            with self.assertRaises(daily.GitHubError):
                gh._request("GET", "/x")
        self.assertEqual(resp.read_args, [65])

    def test_daily_github_bounds_http_error_read(self) -> None:
        gh = daily.GitHub(token="t0k")
        gh.api = "https://api.github.com"
        err = _BoundedHttpError("https://api.github.com/x", 500, b"E" * 200)
        with (
            mock.patch.object(daily, "MAX_ERROR_BODY_BYTES", 32),
            mock.patch("scripts.daily._HTTP_OPENER.open", side_effect=err),
        ):
            with self.assertRaises(daily.GitHubError):
                gh._request("GET", "/x")
        self.assertEqual(err.read_args, [32])


class DispatchHardeningTest(unittest.TestCase):
    def test_load_fah_config_refuses_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "secret.yml"
            target.write_text("providers:\n  nvidia:\n    key_limit: 99\n", encoding="utf-8")
            link = root / "fah.config.yml"
            link.symlink_to(target)
            self.assertEqual(dispatch._load_fah_config(link), {})

    def test_nim_post_rejects_oversized_and_deep_json_and_bounds_error(self) -> None:
        oversized = _SizedResp(b'{"ok": "' + b"x" * 1_000_050 + b'"}')
        with mock.patch("scripts.dispatch._HTTP_OPENER.open", return_value=oversized):
            with self.assertRaises(common.HarnessError):
                dispatch._nim_post("https://nim.local/v1", {}, {}, 10)
        self.assertEqual(oversized.read_args, [1_000_001])

        deep = _SizedResp(DEEP_NESTING.encode())
        with mock.patch("scripts.dispatch._HTTP_OPENER.open", return_value=deep):
            with self.assertRaises(common.HarnessError):
                dispatch._nim_post("https://nim.local/v1", {}, {}, 10)

        err = _BoundedHttpError("https://nim.local/v1", 502, b"X" * 10000)
        with mock.patch("scripts.dispatch._HTTP_OPENER.open", side_effect=err):
            with self.assertRaises(common.HarnessError):
                dispatch._nim_post("https://nim.local/v1", {}, {}, 10)
        self.assertEqual(err.read_args, [4096])

    def test_repo_new_run_artifact_refuses_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secret = Path(tmp) / "secret.json"
            secret.write_text('{"repo_status": "created", "repo": "o/r"}', encoding="utf-8")

            class FakeApi:
                def find_artifact(self, *_args: object) -> dict[str, str]:
                    return {"id": "1"}

                def download_artifact_named(self, _repo: str, _run_id: object, _name: str, dest: Path) -> Path:
                    dest.mkdir(parents=True, exist_ok=True)
                    (dest / "bootstrap-result.json").symlink_to(secret)
                    return dest

            self.assertIsNone(dispatch._repo_new_run_artifact(FakeApi(), "o/m", {"id": 1}))  # type: ignore[arg-type]


class OtherModulesHardeningTest(unittest.TestCase):
    def test_decision_model_load_models_refuses_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "real.yml"
            target.write_text("models: {}\n", encoding="utf-8")
            link = root / "fah.config.yml"
            link.symlink_to(target)
            with mock.patch.object(decision_model, "CONFIG_PATH", link):
                with self.assertRaises(decision_model.DecisionModelError):
                    decision_model._load_models()

    def test_unconfirmed_review_read_prompt_refuses_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "secret.txt"
            target.write_text("prompt", encoding="utf-8")
            link = root / "prompt.md"
            link.symlink_to(target)
            with self.assertRaises(unconfirmed_review.ReviewError):
                unconfirmed_review._read_prompt(str(link), "test")

    def test_slot_lease_deep_json_returns_none(self) -> None:
        self.assertIsNone(slot_lease.parse_slot_lease(DEEP_NESTING))

    def test_guard_load_rules_and_patch_refuse_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_rules = root / "real.yml"
            real_rules.write_text("deny: []\n", encoding="utf-8")
            link_rules = root / "rules.yml"
            link_rules.symlink_to(real_rules)
            with self.assertRaises(common.HarnessError):
                guard_check.load_rules(link_rules)

            real_patch = root / "real.patch"
            real_patch.write_text("+line\n", encoding="utf-8")
            link_patch = root / "evil.patch"
            link_patch.symlink_to(real_patch)
            with self.assertRaises(common.HarnessError):
                guard_check.added_lines_with_paths(link_patch)

    def test_verify_run_refuses_symlink_and_non_mapping_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_m = root / "real.yml"
            real_m.write_text("alias: x\n", encoding="utf-8")
            link_m = root / "m.yml"
            link_m.symlink_to(real_m)
            with self.assertRaises(common.HarnessError):
                verify_run.main(["--workdir", str(root), "--manifest", str(link_m)])

            list_m = root / "list.yml"
            list_m.write_text("- item\n", encoding="utf-8")
            with self.assertRaises(common.HarnessError):
                verify_run.main(["--workdir", str(root), "--manifest", str(list_m)])

    def test_verify_profiles_refuses_symlink_package_and_bot_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secret = root / "secret.json"
            secret.write_text('{"scripts": {}}', encoding="utf-8")
            (root / "package.json").symlink_to(secret)
            pkg, err = verify_profiles._load_package(root)
            self.assertIsNone(pkg)
            self.assertIsNotNone(err)

            bot_secret = root / "secret.py"
            bot_secret.write_text("TELEGRAM_BOT_TOKEN = 'x'\n", encoding="utf-8")
            (root / "leak.py").symlink_to(bot_secret)
            # Symlink must be ignored; only regular non-symlink files are scanned.
            bot_secret.unlink()
            self.assertFalse(verify_profiles._has_bot_markers(root))

    def test_publish_run_agent_evidence_parts_skips_symlink_and_bad_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secret = root / "secret.txt"
            secret.write_text("secret", encoding="utf-8")
            art = root / "art"
            art.mkdir()
            (art / "route-1-answer.md").symlink_to(secret)
            parts, sources = publish_run.agent_evidence_parts({}, None, art)
            self.assertEqual(parts, [])
            self.assertEqual(sources, [])

            (art / "route-1-answer.md").unlink()
            (art / "route-1-answer.md").write_bytes(b"\xff\xfe\xfd")
            parts, sources = publish_run.agent_evidence_parts({}, None, art)
            self.assertEqual(parts, [])
            self.assertEqual(sources, [])


if __name__ == "__main__":
    unittest.main()
