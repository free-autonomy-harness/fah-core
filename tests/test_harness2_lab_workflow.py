"""Workflow `core / harness2-lab`: consumer-switch на lab из fah-shell@main."""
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
        self.steps = self.doc["jobs"]["lab"]["steps"]

    def _step(self, name: str) -> dict:
        matches = [step for step in self.steps if step.get("name") == name]
        self.assertEqual(len(matches), 1, name)
        return matches[0]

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

    def test_checks_out_fah_shell_main_explicitly(self) -> None:
        checkouts = [s for s in self.steps if s.get("uses") == "actions/checkout@v4"]
        self.assertEqual(len(checkouts), 1)
        with_block = checkouts[0]["with"]
        self.assertEqual(with_block["repository"], "free-autonomy-harness/fah-shell")
        self.assertEqual(with_block["ref"], "main")
        self.assertEqual(
            with_block["token"], "${{ steps.fah-shell-token.outputs.token }}"
        )
        self.assertFalse(with_block["persist-credentials"])

    def test_fah_shell_token_is_read_only_and_scoped(self) -> None:
        token_steps = [s for s in self.steps if s.get("id") == "fah-shell-token"]
        self.assertEqual(len(token_steps), 1)
        token = token_steps[0]
        self.assertEqual(token["uses"], "actions/create-github-app-token@v2")
        self.assertEqual(token["with"]["repositories"], "fah-shell")
        self.assertEqual(token["with"]["permission-contents"], "read")
        self.assertEqual(token["with"]["app-id"], "${{ secrets.APP_ID }}")
        self.assertEqual(
            token["with"]["private-key"], "${{ secrets.APP_PRIVATE_KEY }}"
        )

    def test_nvidia_secret_only_in_model_run_step(self) -> None:
        self.assertIn("NVIDIA_API_KEY: ${{ secrets.NVIDIA_API_KEY }}", self.text)
        self.assertNotIn("HARNESS2_JUDGE_API_KEY: ${{ secrets", self.text)
        self.assertIn("HARNESS2_JUDGE_BASE_URL: https://integrate.api.nvidia.com/v1", self.text)
        job_env = self.doc["jobs"]["lab"].get("env") or {}
        self.assertNotIn("NVIDIA_API_KEY", job_env)
        secret_steps = [
            step
            for step in self.steps
            if "NVIDIA_API_KEY" in (step.get("env") or {})
        ]
        self.assertEqual(len(secret_steps), 1)
        run_step = secret_steps[0]
        self.assertEqual(run_step["name"], "Harness² lab model run")
        self.assertIn("inputs.mode == 'run'", run_step.get("if", ""))
        self.assertEqual(
            run_step["env"]["NVIDIA_API_KEY"], "${{ secrets.NVIDIA_API_KEY }}"
        )
        setup_check = self._step("Harness² lab setup/check")
        self.assertNotIn("NVIDIA_API_KEY", setup_check.get("env") or {})
        self.assertNotIn("HARNESS2_JUDGE_API_KEY", setup_check.get("env") or {})
        self.assertIn("inputs.mode != 'run'", setup_check.get("if", ""))

    def test_cache_excludes_results(self) -> None:
        cache = self._step("Cache Harness² upstream dependencies")
        self.assertEqual(cache["uses"], "actions/cache@v4")
        self.assertEqual(cache["with"]["path"], ".harness-state/harness2-lab/upstream")
        self.assertNotIn("runs", cache["with"]["path"])
        self.assertIn("hashFiles('scripts/harness2_lab.sh')", cache["with"]["key"])

    def test_upload_contains_only_sanitized_current_run_files(self) -> None:
        upload = self._step("Upload sanitized lab artifacts")
        self.assertEqual(upload["uses"], "actions/upload-artifact@v4")
        self.assertIn("inputs.mode == 'run'", upload.get("if", ""))
        paths = [
            line.strip()
            for line in upload["with"]["path"].splitlines()
            if line.strip()
        ]
        self.assertEqual(len(paths), 4)
        self.assertTrue(all("/sanitized/" in path for path in paths))
        self.assertTrue(
            all(
                path.endswith(
                    ("/solver.log", "/judge.log", "/report.txt", "/harness2-report.json")
                )
                for path in paths
            )
        )
        self.assertNotIn(".raw", upload["with"]["path"])
        self.assertEqual(upload["with"]["if-no-files-found"], "error")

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
        self.assertIn("HARNESS2_RUN_ID: ${{ github.run_id }}-${{ github.run_attempt }}", self.workflow)
        self.assertIn(
            ".harness-state/harness2-lab/runs/${{ github.run_id }}-${{ github.run_attempt }}/jb/sanitized/harness2-report.json",
            self.workflow,
        )

    def test_workflow_cache_key_hashes_lab_script(self) -> None:
        # После checkout листа в корневой workspace скрипт лежит в scripts/ —
        # иначе hashFiles пуст и кэш никогда не инвалидируется.
        self.assertIn("hashFiles('scripts/harness2_lab.sh')", self.workflow)
        self.assertNotIn("hashFiles('core/scripts/harness2_lab.sh')", self.workflow)

    def test_state_dir_ignored_by_git(self) -> None:
        ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".harness-state/", ignore)


if __name__ == "__main__":
    unittest.main()
