"""Проверка, что структурированный premerge_gate-вердикт не теряется,
когда scaffold блокирует merge PR (ok/forced/reasons выводятся до raise)."""
from __future__ import annotations

import base64
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy import scaffold  # noqa: E402
from scripts.common import GitHubError, HarnessError  # noqa: E402

WORKFLOW_PATH = ".github/workflows/deploy.yml"

MANIFEST = {
    "alias": "sandbox",
    "repo": "o/sandbox",
    "branch": "main",
    "deployment": {"kind": "github-pages"},
}

PACKAGE = {"scripts": {"typecheck": "tsc --noEmit", "test": "vitest run", "build": "vite build"}}


def _b64(obj) -> str:
    return base64.b64encode(json.dumps(obj).encode("utf-8")).decode("ascii")


class FakeAPI:
    """Мини-клиент GitHub, достаточно пройти до premerge-гейта (без сети)."""

    def __init__(self) -> None:
        self.calls: list = []

    def get(self, path: str, **kwargs):
        self.calls.append(("get", path))
        base = path.split("?", 1)[0]
        if base.endswith("/contents/package.json"):
            return {"content": _b64(PACKAGE)}
        if base.endswith("/contents/package-lock.json"):
            return {"content": _b64({})}
        if base.endswith("/contents/" + WORKFLOW_PATH):
            return None  # файла нет — действие create
        if base.endswith("/git/ref/heads/main"):
            return {"object": {"sha": "base-sha"}}
        if "/git/ref/heads/" in base:
            raise GitHubError(404, "Not Found", path)  # ветки ещё нет
        return {}

    def post(self, path: str, data=None, **kwargs):
        self.calls.append(("post", path))
        if path.endswith("/git/refs"):
            return {}
        return {}

    def put(self, path: str, data=None, **kwargs):
        self.calls.append(("put", path))
        return {"commit": {"sha": "head-sha"}}

    def create_pull(self, repo: str, title: str, head: str, base: str, body: str):
        self.calls.append(("create_pull", repo))
        return {"number": 5, "html_url": "https://github.com/o/sandbox/pull/5"}

    def list_pulls(self, repo: str, **kwargs):
        return []

    def create_status(self, repo: str, sha: str, context: str, state: str, description: str = ""):
        self.calls.append(("create_status", context))
        return {}

    def merge_pull(self, repo: str, number: int, sha: str, **kwargs):
        self.calls.append(("merge_pull", number))
        return {"merged": True, "sha": sha}

    def delete_branch(self, repo: str, branch: str) -> None:
        self.calls.append(("delete_branch", branch))


class ScaffoldGateBlockedTest(unittest.TestCase):
    def test_blocked_merge_outputs_structured_verdict_and_does_not_merge(self) -> None:
        api = FakeAPI()
        blocked_inputs = {
            "head_sha": "head-sha",
            "checks": [{"name": "harness/verify", "ok": False}],
            "native_tests": [],
            "review_success": False,
            "finished": True,
            "force_merge": False,
        }
        with (
            mock.patch.object(scaffold, "collect_premerge_inputs", return_value=blocked_inputs),
            mock.patch.object(scaffold, "premerge_gate", return_value=(False, ["checks are missing or not successful: harness/verify"])),
            mock.patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            with self.assertRaises(HarnessError) as ctx:
                scaffold.scaffold_target(api, "sandbox", MANIFEST, merge=True, verify_repo="")

        # Merge не attempted: gate отсекает раньше merge_pull.
        self.assertNotIn(("merge_pull", 5), api.calls)

        # Исключение носит структурированный вердикт.
        message = str(ctx.exception)
        self.assertIn("premerge gate blocked", message)
        self.assertIn("premerge_gate=", message)
        self.assertIn('"ok": false', message)
        self.assertIn('"forced": false', message)

        # Вердикт выведен в stderr до raise: полный JSON результата с premerge_gate.
        output = err.getvalue().strip()
        self.assertTrue(output, "stderr должен содержать вердикт до raise")
        data = json.loads(output)
        self.assertEqual(data["target"], "sandbox")
        verdict = data["premerge_gate"]
        self.assertFalse(verdict["ok"])
        self.assertFalse(verdict["forced"])
        self.assertEqual(verdict["reasons"], ["checks are missing or not successful: harness/verify"])

    def test_forced_merge_passes_blocked_path(self) -> None:
        """FORCE_MERGE — единственный явный bypass, он не блокирует merge."""
        api = FakeAPI()
        forced_inputs = {
            "head_sha": "head-sha",
            "checks": [],
            "native_tests": [],
            "review_success": False,
            "finished": False,
            "force_merge": True,
        }
        with (
            mock.patch.dict(os.environ, {"FORCE_MERGE": "1"}),
            mock.patch.object(scaffold, "collect_premerge_inputs", return_value=forced_inputs),
            mock.patch.object(scaffold, "premerge_gate", return_value=(True, ["forced merge: premerge gate bypassed by FORCE_MERGE"])),
            mock.patch("sys.stderr", new_callable=io.StringIO),
        ):
            result = scaffold.scaffold_target(api, "sandbox", MANIFEST, merge=True, verify_repo="")
        self.assertTrue(result["merged"])
        self.assertEqual(result["premerge_gate"]["forced"], True)
        self.assertIn(("merge_pull", 5), api.calls)
        self.assertIn(("delete_branch", f"{scaffold.BRANCH_PREFIX}-base-sha"), api.calls)


if __name__ == "__main__":
    unittest.main()
