"""Security audit invariants for .github/workflows/*.yml."""

from pathlib import Path
import re
import unittest

import yaml


ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
SHA_PIN_RE = re.compile(r"@[0-9a-f]{40}$")
DANGEROUS_RUN_EXPR_RE = re.compile(r"\$\{\{\s*(github\.event\.|inputs\.)")
TOJSON_SECRETS_RE = re.compile(r"tojson\s*\(\s*secrets\s*\)", re.IGNORECASE)
SECRETS_INHERIT_RE = re.compile(r"secrets:\s*inherit", re.IGNORECASE)

# Zones of concurrent open PRs left untouched by this audit.
SHA_PIN_EXEMPT = {"publish.yml", "harness-edit.yml"}


def _iter_workflows():
    paths = sorted(WORKFLOWS_DIR.glob("*.yml"))
    assert paths, "expected workflow files in .github/workflows"
    for path in paths:
        yield path, path.read_text(encoding="utf-8")


def _strip_yaml_comments(text: str) -> str:
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


class WorkflowsSecurityAuditTest(unittest.TestCase):
    def test_actions_pinned_to_40_char_sha(self) -> None:
        for path, text in _iter_workflows():
            if path.name in SHA_PIN_EXEMPT:
                continue
            data = yaml.safe_load(text)
            for job_id, job in (data.get("jobs") or {}).items():
                if not isinstance(job, dict):
                    continue
                for idx, step in enumerate(job.get("steps") or []):
                    if not isinstance(step, dict) or "uses" not in step:
                        continue
                    uses = str(step["uses"]).strip()
                    if uses.startswith("./"):
                        continue
                    with self.subTest(workflow=path.name, job=job_id, step=idx):
                        self.assertRegex(
                            uses,
                            SHA_PIN_RE,
                            f"{path.name} job {job_id} step {idx} uses unpinned action {uses!r}",
                        )

    def test_top_level_permissions_present_and_not_write_all(self) -> None:
        for path, text in _iter_workflows():
            data = yaml.safe_load(text)
            with self.subTest(workflow=path.name):
                perms = data.get("permissions")
                self.assertIsNotNone(perms, f"{path.name} missing top-level permissions")
                self.assertNotEqual(perms, "write-all")

    def test_issues_cleanup_permissions_read_only(self) -> None:
        data = yaml.safe_load((WORKFLOWS_DIR / "issues-cleanup.yml").read_text(encoding="utf-8"))
        self.assertEqual(data.get("permissions"), {"contents": "read"})

    def test_all_jobs_have_timeout_minutes(self) -> None:
        for path, text in _iter_workflows():
            data = yaml.safe_load(text)
            for job_id, job in (data.get("jobs") or {}).items():
                if not isinstance(job, dict) or "uses" in job:
                    continue
                with self.subTest(workflow=path.name, job=job_id):
                    self.assertIn("timeout-minutes", job)
                    self.assertIsInstance(job["timeout-minutes"], int)
                    self.assertGreater(job["timeout-minutes"], 0)

    def test_no_tojson_secrets_or_secrets_inherit(self) -> None:
        for path, text in _iter_workflows():
            code = _strip_yaml_comments(text)
            with self.subTest(workflow=path.name):
                self.assertIsNone(TOJSON_SECRETS_RE.search(code))
                self.assertIsNone(SECRETS_INHERIT_RE.search(code))

    def test_no_event_or_input_interpolation_in_run_blocks(self) -> None:
        for path, text in _iter_workflows():
            data = yaml.safe_load(text)
            for job_id, job in (data.get("jobs") or {}).items():
                if not isinstance(job, dict):
                    continue
                for idx, step in enumerate(job.get("steps") or []):
                    if not isinstance(step, dict):
                        continue
                    run_cmd = step.get("run")
                    if not isinstance(run_cmd, str):
                        continue
                    with self.subTest(workflow=path.name, job=job_id, step=idx):
                        self.assertIsNone(
                            DANGEROUS_RUN_EXPR_RE.search(run_cmd),
                            f"{path.name} job {job_id} step {idx} interpolates event/inputs in run:",
                        )


if __name__ == "__main__":
    unittest.main()
