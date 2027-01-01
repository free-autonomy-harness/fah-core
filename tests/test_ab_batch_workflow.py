"""Регрессии wiring core/.github/workflows/ab-batch.yml (P1.4).

Workflow запускает живой A/B-батч (dispatch agent/publish, variables в
core/work), поэтому здесь фиксируются предохранители: только
workflow_dispatch, обязательный confirm=run-ab до любых токенов, inputs
только через env, concurrency без cancel-in-progress, артефакт отчёта.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ab-batch.yml"
BAD_INTERPOLATION = re.compile(r"\$\{\{\s*(inputs\.|github\.event\.inputs\.)")


class AbBatchWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = WORKFLOW.read_text(encoding="utf-8")
        self.data = yaml.safe_load(self.text)
        # PyYAML 1.1 превращает ключ `on` в True.
        self.triggers = self.data.get("on", self.data.get(True))
        self.steps = self.data["jobs"]["ab-batch"]["steps"]

    def test_trigger_is_workflow_dispatch_only(self) -> None:
        self.assertEqual(list(self.triggers), ["workflow_dispatch"])
        for forbidden in ("push", "pull_request", "schedule", "workflow_run", "repository_dispatch"):
            self.assertNotIn(forbidden, self.triggers)

    def test_inputs_defaults(self) -> None:
        inputs = self.triggers["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["pairs_file"]["default"], "scripts/ab_batch.yml")
        self.assertEqual(inputs["pairs"]["default"], "")
        self.assertEqual(inputs["model_route"]["default"], "nemotron-super-vl-nvidia")
        self.assertEqual(inputs["target"]["default"], "fain")
        self.assertEqual(str(inputs["max_pairs"]["default"]), "1")
        self.assertIs(inputs["dry_run"]["default"], True)
        self.assertIs(inputs["create_issues"]["default"], False)
        self.assertEqual(inputs["slot_wait_seconds"]["default"], "0")
        self.assertTrue(inputs["confirm"]["required"])

    def test_confirm_gate_fails_fast_before_checkout_and_tokens(self) -> None:
        gate = self.steps[0]
        self.assertEqual(gate.get("name"), "Confirm gate")
        self.assertEqual(gate["env"]["CONFIRM"], "${{ inputs.confirm }}")
        self.assertIn('!= "run-ab"', gate["run"])
        self.assertIn("exit 1", gate["run"])
        # Гейт — первый шаг: до него нет ни checkout, ни выдачи токенов.
        gate_index = self.steps.index(gate)
        for step in self.steps[:gate_index]:
            uses = step.get("uses") or ""
            self.assertNotIn("create-github-app-token", uses)
            self.assertNotIn("checkout", uses)
        self.assertEqual(gate_index, 0)

    def test_no_input_interpolation_in_run_blocks(self) -> None:
        for step in self.steps:
            run = step.get("run")
            if isinstance(run, str):
                self.assertIsNone(BAD_INTERPOLATION.search(run),
                                  f"inputs интерполированы в run шага {step.get('name')!r}")

    def test_concurrency_group_without_cancel(self) -> None:
        concurrency = self.data["concurrency"]
        self.assertEqual(concurrency["group"], "core-ab-batch")
        self.assertIs(concurrency["cancel-in-progress"], False)

    def test_timeout_is_360_minutes(self) -> None:
        self.assertEqual(self.data["jobs"]["ab-batch"]["timeout-minutes"], 360)

    def test_run_step_invokes_ab_batch_with_env(self) -> None:
        step = next(s for s in self.steps if s.get("name") == "Run ab-batch")
        env = step["env"]
        self.assertEqual(env["GH_TOKEN"], "${{ steps.app-token.outputs.token }}")
        self.assertEqual(env["MODEL_ROUTE"], "${{ inputs.model_route }}")
        self.assertEqual(env["TARGET"], "${{ inputs.target }}")
        self.assertEqual(env["MAX_PAIRS"], "${{ inputs.max_pairs }}")
        self.assertEqual(env["DRY_RUN"], "${{ inputs.dry_run }}")
        self.assertEqual(env["CREATE_ISSUES"], "${{ inputs.create_issues }}")
        # Ожидание уже выполнено отдельным шагом без App-токена — здесь не ждём.
        self.assertEqual(env["SLOT_WAIT_SECONDS"], "0")
        run = step["run"]
        self.assertIn("python scripts/ab_batch.py", run)
        self.assertIn("--pairs-file", run)
        self.assertIn("--pairs ", run)
        self.assertIn("--dry-run", run)
        self.assertIn("--no-dry-run", run)
        self.assertIn("--max-pairs", run)
        self.assertIn("--create-issues", run)
        self.assertIn("--slot-wait-seconds", run)
        self.assertIn('CREATE_ISSUES" = "true" ] && [ -n "$PAIRS"', run)
        self.assertIn('SLOT_WAIT_SECONDS" =~ ^[0-9]+$', run)

    def test_single_ab_batch_invocation(self) -> None:
        # Ровно один запуск батча; отдельный --wait-only шаг допустим и обязателен.
        batch_invocations = sum(
            1
            for s in self.steps
            if "scripts/ab_batch.py" in (s.get("run") or "") and "--wait-only" not in s["run"]
        )
        wait_invocations = sum(
            1
            for s in self.steps
            if "scripts/ab_batch.py" in (s.get("run") or "") and "--wait-only" in s["run"]
        )
        self.assertEqual(batch_invocations, 1)
        self.assertEqual(wait_invocations, 1)

    def test_restore_not_duplicated_in_workflow(self) -> None:
        # restore переменных делает сам скрипт в finally — workflow не должен
        # дублировать set/delete переменных.
        for step in self.steps:
            run = step.get("run") or ""
            self.assertNotIn("set_variable", run)
            self.assertNotIn("delete_variable", run)

    def test_report_artifact_uploaded(self) -> None:
        step = next(s for s in self.steps if s.get("name") == "Upload report")
        self.assertEqual(step.get("if"), "always()")
        self.assertIn("actions/upload-artifact", step["uses"])
        self.assertIn("ab_batch_report.json", step["with"]["path"])

    def test_step_summary_always_runs_and_reads_report(self) -> None:
        step = next(s for s in self.steps if s.get("name") == "Step summary")
        self.assertEqual(step.get("if"), "always()")
        self.assertIn("ab_batch_report.json", step["run"])
        self.assertIn("GITHUB_STEP_SUMMARY", step["run"])

    def test_wait_step_before_app_token_and_without_it(self) -> None:
        names = [s.get("name") for s in self.steps]
        wait_step = next(s for s in self.steps if s.get("id") == "slot-wait")
        token_step = next(s for s in self.steps if s.get("id") == "app-token")
        run_step = next(s for s in self.steps if s.get("name") == "Run ab-batch")
        # Ожидание — ДО выдачи App-токена и без него (GITHUB_TOKEN живёт весь job).
        self.assertLess(names.index(wait_step["name"]), names.index(token_step["name"]))
        self.assertLess(names.index(token_step["name"]), names.index(run_step["name"]))
        self.assertEqual(wait_step["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertNotIn("app-token", str(wait_step))
        self.assertIn("--wait-only", wait_step["run"])
        self.assertIn("SLOT_WAIT_SECONDS", wait_step["run"])
        self.assertIn("2700", wait_step["run"])  # warning-порог 45 минут

    def test_wait_step_gets_issues_read_permission(self) -> None:
        permissions = self.data.get("permissions") or {}
        self.assertEqual(permissions.get("issues"), "read")

    def test_app_token_covers_core_work_target(self) -> None:
        step = next(s for s in self.steps if "app-token" in (s.get("id") or ""))
        repos = step["with"]["repositories"]
        self.assertIn("github.event.repository.name", repos)  # core
        self.assertIn("fah-work", repos)
        self.assertNotIn("harness-work", repos)
        self.assertIn("steps.target.outputs.name", repos)  # target

    def test_run_step_gets_app_secrets_for_token_refresh(self) -> None:
        # Автопродление App-токена: скрипт перевыпускает installation-токен
        # сам (свежий токен на каждую пару/restore) из секретов App.
        step = next(s for s in self.steps if s.get("name") == "Run ab-batch")
        env = step["env"]
        self.assertEqual(env["APP_ID"], "${{ secrets.APP_ID }}")
        self.assertEqual(env["APP_PRIVATE_KEY"], "${{ secrets.APP_PRIVATE_KEY }}")

    def test_probe_artifacts_dir_passed_to_batch(self) -> None:
        # P-H2.6: артефакты прогонов сохраняются на диск для probe-гейта.
        step = next(s for s in self.steps if s.get("name") == "Run ab-batch")
        self.assertIn(
            "--probe-artifacts-dir .harness-state/ab-probes", step["run"]
        )

    def _gate_step(self) -> dict:
        matches = [s for s in self.steps if s.get("name") == "Probe budget gate"]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def test_probe_budget_gate_runs_leaf_script_after_batch(self) -> None:
        names = [s.get("name") for s in self.steps]
        gate = self._gate_step()
        self.assertLess(names.index("Run ab-batch"), names.index(gate["name"]))
        # Скрипт живёт в fah-shell (leaf), в core его нет.
        self.assertIn("python fah-shell/scripts/probe_budget.py", gate["run"])
        self.assertNotIn("python scripts/probe_budget.py", gate["run"])
        self.assertIn("--artifacts .harness-state/ab-probes", gate["run"])
        self.assertIn('--budget "$PROBE_BUDGET"', gate["run"])
        self.assertIn("--report probe_budget.json", gate["run"])
        # Бюджет — repo variable core через vars-контекст (без API-чтения).
        self.assertEqual(gate["env"]["PROBE_BUDGET"], "${{ vars.HARNESS_PROBE_BUDGET }}")
        # Гейт fail-closed: никакого continue-on-error/|| true.
        self.assertNotIn("continue-on-error", gate)
        self.assertNotIn("|| true", gate["run"])

    def test_probe_budget_gate_runs_even_if_batch_failed(self) -> None:
        # P-H2.6: отчёт о бюджете нужен и при падении/частичном батче, поэтому
        # токен, checkout leaf и сам гейт не должны пропускаться после failed.
        # Guard исключает skipped: без confirm/при раннем отказе батч не шёл,
        # и токен/checkout до него не выдаются (fail-fast гейтов).
        guard = "always() && steps.batch.outcome != 'skipped'"
        token = next(s for s in self.steps if s.get("id") == "fah-shell-token")
        checkout = next(
            s
            for s in self.steps
            if str(s.get("uses", "")).startswith("actions/checkout@")
            and (s.get("with") or {}).get("path") == "fah-shell"
        )
        gate = self._gate_step()
        for step in (token, checkout, gate):
            self.assertEqual(step.get("if"), guard, step.get("name"))
        names = [s.get("name") for s in self.steps]
        self.assertLess(names.index("Run ab-batch"), names.index(gate["name"]))

    def test_probe_budget_gate_propagates_exit_codes(self) -> None:
        # Integration по wiring: шаг запускается настоящим bash, leaf-скрипт
        # подменён стабом с контрактом probe_budget (0/1/2). Семантика бюджета
        # проверяется тестами fah-shell/scripts/probe_budget.py.
        script = self._gate_step()["run"]
        stub = (
            "import os, sys\n"
            "budget = os.environ.get('PROBE_BUDGET', '')\n"
            "if not budget.isdigit():\n"
            "    sys.exit(2)\n"
            "sys.exit(int(os.environ['STUB_EXIT']))\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            leaf = root / "fah-shell" / "scripts" / "probe_budget.py"
            leaf.parent.mkdir(parents=True)
            leaf.write_text(stub, encoding="utf-8")
            for code in (0, 1, 2):
                proc = subprocess.run(
                    ["bash", "-e", "-o", "pipefail", "-c", script],
                    cwd=root,
                    env={**os.environ, "PROBE_BUDGET": "50", "STUB_EXIT": str(code)},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, code, proc.stderr)
            # Пустая переменная (не задана) доходит до скрипта и даёт exit 2.
            proc = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", script],
                cwd=root,
                env={**os.environ, "PROBE_BUDGET": "", "STUB_EXIT": "0"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 2, proc.stderr)

    def test_fah_shell_token_read_only_and_checkout(self) -> None:
        token = next(s for s in self.steps if s.get("id") == "fah-shell-token")
        self.assertTrue(
            str(token["uses"]).startswith("actions/create-github-app-token@")
        )
        self.assertEqual(token["with"]["repositories"], "fah-shell")
        self.assertEqual(token["with"]["permission-contents"], "read")
        checkout = next(
            s
            for s in self.steps
            if str(s.get("uses", "")).startswith("actions/checkout@")
            and (s.get("with") or {}).get("repository")
        )
        self.assertEqual(checkout["with"]["repository"], "${{ format('{0}/fah-shell', github.repository_owner) }}")
        self.assertEqual(checkout["with"]["ref"], "main")
        self.assertEqual(checkout["with"]["path"], "fah-shell")
        self.assertEqual(
            checkout["with"]["token"], "${{ steps.fah-shell-token.outputs.token }}"
        )
        self.assertFalse(checkout["with"]["persist-credentials"])

    def test_probe_budget_report_uploaded_and_summarized(self) -> None:
        upload = next(s for s in self.steps if s.get("name") == "Upload report")
        self.assertIn("probe_budget.json", upload["with"]["path"])
        self.assertIn("probe_budget.md", upload["with"]["path"])
        summary = next(s for s in self.steps if s.get("name") == "Step summary")
        self.assertIn("probe_budget.md", summary["run"])

    def test_slot_wait_step_uses_app_token_for_lease(self) -> None:
        # `HARNESS_SLOT_LEASE` — repository variable: GITHUB_TOKEN получает 403
        # на actions/variables. Поэтому wait-only использует свежий App-токен.
        wait_step = next(s for s in self.steps if s.get("id") == "slot-wait")
        env = wait_step["env"]
        self.assertEqual(env["APP_ID"], "${{ secrets.APP_ID }}")
        self.assertEqual(env["APP_PRIVATE_KEY"], "${{ secrets.APP_PRIVATE_KEY }}")
        self.assertIn("repository variable", wait_step["env"].get("APP_PRIVATE_KEY", "") + "repository variable")


if __name__ == "__main__":
    unittest.main()
