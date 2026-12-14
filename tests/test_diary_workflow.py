"""Регрессии wiring гигиены дневника в core/.github/workflows/daily.yml."""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "daily.yml"


class DiaryWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        self.steps = self.data["jobs"]["daily"]["steps"]

    def test_archive_input_is_empty_and_opt_in(self) -> None:
        # PyYAML 1.1 превращает ключ `on` в True.
        triggers = self.data.get("on", self.data.get(True))
        archive = triggers["workflow_dispatch"]["inputs"]["archive_days"]
        self.assertEqual(archive["default"], "")
        self.assertFalse(archive["required"])
        self.assertEqual(archive["type"], "string")

    def test_archive_step_runs_only_for_nonempty_manual_input(self) -> None:
        step = next(s for s in self.steps if s.get("name") == "Diary archive (вручную, archive_days)")
        self.assertEqual(
            step["if"],
            "github.event_name == 'workflow_dispatch' && "
            "github.event.inputs.archive_days != ''",
        )
        self.assertIn("python scripts/diary_archive.py", step["run"])
        self.assertIn('--keep-days "$ARCHIVE_DAYS"', step["run"])
        self.assertEqual(step["env"]["ARCHIVE_DAYS"], "${{ github.event.inputs.archive_days }}")

    def test_project_report_follows_digest_and_posts_only_if_changed(self) -> None:
        names = [step.get("name") for step in self.steps]
        digest_at = names.index("Daily digest -> дневник")
        report_at = names.index("Project report -> дневник (P2.9, только при изменении)")
        self.assertGreater(report_at, digest_at)
        step = self.steps[report_at]
        self.assertIn("python scripts/project_report.py", step["run"])
        self.assertIn('--issue-repo "$GITHUB_REPOSITORY"', step["run"])
        self.assertIn("--targets targets", step["run"])
        self.assertIn("--out report.md", step["run"])
        self.assertIn('--comment-if-changed "$DIARY_ISSUE"', step["run"])
        self.assertIn("GH_TOKEN", step["env"])

    def test_backlog_promote_passes_string_label(self) -> None:
        """list_issues принимает метки строкой (у common.GitHub labels: str).

        Список уходил в query как repr(['harness:backlog']) — не совпадал ни с
        одной меткой, и ежедневное продвижение backlog молча не работало.
        """
        step = next(
            s
            for s in self.steps
            if (s.get("name") or "").startswith("Promote one backlog issue")
        )
        self.assertIn('labels="harness:backlog"', step["run"])
        self.assertNotIn('labels=["harness:backlog"]', step["run"])

    def test_work_repo_comes_from_variable(self) -> None:
        """harness-work не хардкодится: HARNESS_WORK_REPO с fallback на owner."""
        resolve = next(s for s in self.steps if s.get("id") == "work")
        self.assertEqual(
            resolve["env"]["WORK_REPO"],
            "${{ vars.HARNESS_WORK_REPO || format('{0}/harness-work', github.repository_owner) }}",
        )
        token = next(s for s in self.steps if s.get("id") == "work-token")
        self.assertEqual(token["with"]["repositories"], "${{ steps.work.outputs.name }}")
        dispatch = next(s for s in self.steps if s.get("name") == "Dispatch test-user per live project")
        self.assertEqual(dispatch["env"]["WORK_REPO"], "${{ steps.work.outputs.full }}")
        self.assertNotIn("free-autonomy-harness/harness-work", dispatch["run"])

    def test_test_user_dispatch_passes_spec_branch_from_manifest(self) -> None:
        """SPEC.md читается и пишется в базовой ветке проекта из манифеста.

        Без `spec_branch` test-user работал с веткой `main` по умолчанию —
        для проекта с другой базой снимок ушёл бы не в ту ветку.
        """
        step = next(s for s in self.steps if s.get("name") == "Dispatch test-user per live project")
        run = step["run"]
        self.assertIn('"spec_repo": project["repo"]', run)
        self.assertIn('"spec_branch": project.get("branch") or "main"', run)


if __name__ == "__main__":
    unittest.main()
