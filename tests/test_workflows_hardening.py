"""Регрессии hardening'а workflow по ревью: триггеры, права, auth, concurrency.

Каждый тест фиксирует конкретный фикс, чтобы он не откатился молча:
- health: workflow_run только по completed-событиям;
- ci/selftest: concurrency с cancel-in-progress;
- issues-cleanup: GITHUB_TOKEN read-only (ишью пишет App-токен);
- scaffold: id шага (для summary), нет forward-reference, merge default false;
- publish: owner через env, не интерполяцией в run;
- lessons: push без токена в URL (http.extraheader).
"""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WF_DIR = ROOT / ".github" / "workflows"


def _load(name: str) -> dict:
    return yaml.safe_load((WF_DIR / name).read_text(encoding="utf-8"))


def _triggers(doc: dict) -> dict:
    # PyYAML 1.1 парсит ключ `on` как True.
    return doc.get("on", doc.get(True)) or {}


class HealthWorkflowTest(unittest.TestCase):
    def test_workflow_run_waits_for_completed(self) -> None:
        workflow_run = _triggers(_load("health.yml"))["workflow_run"]
        self.assertIn("completed", workflow_run["types"])
        self.assertNotIn("inputs", workflow_run)


class CiConcurrencyTest(unittest.TestCase):
    def test_ci_cancels_stale_runs(self) -> None:
        concurrency = _load("ci.yml")["concurrency"]
        self.assertIs(concurrency["cancel-in-progress"], True)
        self.assertIn("github.ref", concurrency["group"])

    def test_selftest_cancels_stale_runs(self) -> None:
        concurrency = _load("selftest.yml")["concurrency"]
        self.assertIs(concurrency["cancel-in-progress"], True)


class IssuesCleanupPermissionsTest(unittest.TestCase):
    def test_github_token_is_read_only(self) -> None:
        # Закрытие ишью делает App-токен, у GITHUB_TOKEN write-прав нет.
        self.assertEqual(_load("issues-cleanup.yml")["permissions"], {"contents": "read"})


class ScaffoldWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.doc = _load("scaffold.yml")
        self.steps = self.doc["jobs"]["scaffold"]["steps"]

    def test_merge_defaults_to_false(self) -> None:
        merge = _triggers(self.doc)["workflow_dispatch"]["inputs"]["merge"]
        self.assertIs(merge["default"], False)

    def test_scaffold_step_has_id_for_summary(self) -> None:
        step = next(s for s in self.steps if s.get("name") == "Scaffold")
        self.assertEqual(step["id"], "scaffold")
        summary = next(s for s in self.steps if s.get("name") == "Job summary")
        self.assertEqual(summary["env"]["OUTCOME"], "${{ steps.scaffold.outcome }}")

    def test_no_forward_reference_to_verify_token(self) -> None:
        # Resolve verify repo идёт ДО шага, который выпускает токен.
        resolve = next(s for s in self.steps if s.get("id") == "verify")
        self.assertNotIn("VERIFY_TOKEN", resolve.get("env") or {})


class PublishOwnerEnvTest(unittest.TestCase):
    def test_manage_owner_is_env_not_interpolation(self) -> None:
        doc = _load("publish.yml")
        step = next(s for s in doc["jobs"]["publish"]["steps"] if s.get("id") == "manage")
        self.assertEqual(step["env"]["REPO_OWNER"], "${{ github.repository_owner }}")
        self.assertNotIn("${{ github.repository_owner }}", step["run"])
        self.assertIn("${MANAGE_REPO:-${REPO_OWNER}/fah-manage-settings}", step["run"])


class LessonsPushAuthTest(unittest.TestCase):
    def setUp(self) -> None:
        self.doc = _load("lessons.yml")
        self.text = (WF_DIR / "lessons.yml").read_text(encoding="utf-8")

    def test_push_does_not_embed_token_in_url(self) -> None:
        self.assertNotIn("x-access-token:${GH_TOKEN}@", self.text)
        step = next(
            s for s in self.doc["jobs"]["lessons"]["steps"]
            if s.get("name") == "Open PR with new snapshot"
        )
        self.assertIn("http.https://github.com/.extraheader", step["run"])
        self.assertIn('git -c http.https://github.com/.extraheader="AUTHORIZATION: basic $auth"', step["run"])


if __name__ == "__main__":
    unittest.main()
