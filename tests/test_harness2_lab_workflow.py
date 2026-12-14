"""Workflow `core / harness2-lab`: безопасный offline benchmark без секретов в run."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows" / "harness2-lab.yml"
SCRIPT = ROOT / "scripts" / "harness2_lab.sh"
DEFAULT_LAB_DIR = ROOT / ".harness-state" / "harness2-lab"


class Harness2LabWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = WF.read_text(encoding="utf-8")
        self.doc = yaml.safe_load(self.text)
        self.on = self.doc.get("on", self.doc.get(True))

    def test_only_manual_dispatch(self) -> None:
        self.assertIn("workflow_dispatch", self.on)
        self.assertNotIn("schedule", self.on)
        self.assertNotIn("pull_request", self.on)
        self.assertNotIn("push", self.on)

    def test_run_requires_confirm(self) -> None:
        self.assertIn("inputs.mode == 'run' && inputs.confirm != 'run-harness2'", self.text)
        self.assertIn("run-harness2", self.text)

    def test_inputs_not_interpolated_into_run_script(self) -> None:
        # Вызов скрипта только через $MODE, не через inputs напрямую (CV103).
        self.assertIn('bash scripts/harness2_lab.sh "$MODE"', self.text)
        self.assertNotIn('bash scripts/harness2_lab.sh "${{ inputs.mode }}"', self.text)

    def test_nvidia_secrets_only_env(self) -> None:
        # Ключ передаётся только реальному прогону (run): setup/check не
        # делают модельных вызовов.
        self.assertIn(
            "NVIDIA_API_KEY: ${{ inputs.mode == 'run' && secrets.NVIDIA_API_KEY || '' }}",
            self.text,
        )
        self.assertNotIn("NVIDIA_API_KEY: ${{ secrets.NVIDIA_API_KEY }}", self.text)
        self.assertNotIn("HARNESS2_JUDGE_API_KEY: ${{ secrets", self.text)
        self.assertIn("HARNESS2_JUDGE_BASE_URL: https://integrate.api.nvidia.com/v1", self.text)

    def test_cache_and_artifacts(self) -> None:
        self.assertIn("actions/cache@v4", self.text)
        self.assertIn("actions/upload-artifact@v4", self.text)
        self.assertIn(".harness-state/harness2-lab", self.text)

    def test_script_modes_and_commit_pinned(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("6868817518876de8fd170c6a8354daca273b6191", script)
        for mode in ("setup", "check", "run"):
            self.assertIn(mode, script)
        self.assertIn("NVIDIA_API_KEY is required for run", script)


class Harness2LabDurablePathTest(unittest.TestCase):
    """Durable lab: данные лаборатории живут в .harness-state/harness2-lab, не в /tmp."""

    def setUp(self) -> None:
        self.script = SCRIPT.read_text(encoding="utf-8")
        self.workflow = WF.read_text(encoding="utf-8")

    def _paths(self, env: dict[str, str] | None = None, cwd: str | None = None) -> dict[str, str]:
        environ = dict(os.environ)
        environ.pop("HARNESS2_LAB_DIR", None)
        environ.update(env or {})
        proc = subprocess.run(
            ["bash", str(SCRIPT), "path"],
            capture_output=True,
            text=True,
            env=environ,
            cwd=cwd or str(ROOT),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                out[key] = value
        return out

    def test_default_lab_dir_is_durable_state_dir(self) -> None:
        paths = self._paths()
        self.assertEqual(paths["LAB_DIR"], str(DEFAULT_LAB_DIR))
        self.assertEqual(paths["RUNS_DIR"], str(DEFAULT_LAB_DIR / "runs" / "jb"))

    def test_default_lab_dir_independent_of_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = self._paths(cwd=tmp)
        self.assertEqual(paths["LAB_DIR"], str(DEFAULT_LAB_DIR))

    def test_env_override_absolute_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lab = str(Path(tmp) / "lab")
            paths = self._paths(env={"HARNESS2_LAB_DIR": lab})
            self.assertEqual(paths["LAB_DIR"], lab)
            self.assertEqual(paths["RUNS_DIR"], str(Path(lab) / "runs" / "jb"))

    def test_env_override_relative_resolves_against_repo_root(self) -> None:
        paths = self._paths(env={"HARNESS2_LAB_DIR": "custom/lab"})
        self.assertEqual(paths["LAB_DIR"], str(ROOT / "custom" / "lab"))

    def test_no_ephemeral_paths(self) -> None:
        # /tmp может упоминаться только в комментарии-контракте, но не в путях.
        self.assertNotIn("/tmp/opencode", self.script)
        self.assertNotIn("/tmp/opencode", self.workflow)
        for text in (self.script, self.workflow):
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                self.assertNotRegex(stripped, r"[\"']?/tmp(/|[\"'\s]|$)")

    def test_lab_dir_resolved_absolute_before_cd(self) -> None:
        code = [line for line in self.script.splitlines() if not line.strip().startswith("#")]
        resolve = next(i for i, line in enumerate(code) if 'LAB_DIR="$REPO_ROOT/$LAB_DIR"' in line)
        cd = next(i for i, line in enumerate(code) if line.strip() == 'cd "$LAB_DIR"')
        self.assertLess(resolve, cd)

    def test_report_paths_use_absolute_runs_dir(self) -> None:
        self.assertIn('RUNS_DIR="$LAB_DIR/runs/jb"', self.script)
        self.assertIn('--root "$RUNS_DIR"', self.script)
        self.assertIn('--out "$RUNS_DIR/harness2-report.json"', self.script)
        self.assertIn('"$RUNS_DIR/judge.log"', self.script)

    def test_script_documents_durable_contract(self) -> None:
        self.assertIn("DURABLE LAB", self.script)
        self.assertIn("HARNESS2_LAB_DIR", self.script)
        self.assertIn(".harness-state/harness2-lab", self.script)

    def test_workflow_uses_durable_lab_dir_and_uploads_report(self) -> None:
        self.assertIn("HARNESS2_LAB_DIR: .harness-state/harness2-lab", self.workflow)
        self.assertIn(".harness-state/harness2-lab/runs/jb/", self.workflow)
        self.assertIn(".harness-state/harness2-lab/runs/jb/harness2-report.json", self.workflow)

    def test_workflow_cache_key_hashes_lab_script(self) -> None:
        # В этом репозитории скрипт лежит в scripts/, а не core/scripts/ —
        # иначе hashFiles пуст и кэш никогда не инвалидируется.
        self.assertIn("hashFiles('scripts/harness2_lab.sh')", self.workflow)
        self.assertNotIn("hashFiles('core/scripts/harness2_lab.sh')", self.workflow)

    def test_state_dir_ignored_by_git(self) -> None:
        ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".harness-state/", ignore)


if __name__ == "__main__":
    unittest.main()
