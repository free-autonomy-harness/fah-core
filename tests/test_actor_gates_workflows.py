"""P2 core-audit5: actor-гейт в dispatch-workflow'ах и give-up re-run.

Семь workflow, которые раньше не проверяли актора (scaffold, target-register,
issues-cleanup, daily, selftest, ab-compare, app-check), обязаны нести шаг
``Actor gate`` до любых App-токенов. Для workflow_dispatch-only гейт
безусловный; для schedule+dispatch — только на dispatch или re-run
(``github.run_attempt > 1``): штатный cron исполняет доверенный main без
App-токенов и его актор — владелец репо.

В selftest.fast и target-register токен/произвольный ref идут ПОСЛЕ
гейта, а сам гейт берётся из доверенного checkout ``ref: main`` (sparse),
поэтому код из inputs.ref или запрошенной ветки до гейта не исполняется.

give-up обязан проверять и ``github.triggering_actor``: re-run чужого
прогона не должен пройти по исходному ``github.actor``.
"""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WF_DIR = ROOT / ".github" / "workflows"

GATE_ENV_EXPECTED = {
    "ACTOR": "${{ github.actor }}",
    "TRIGGERING_ACTOR": "${{ github.triggering_actor }}",
    "OPERATOR": "${{ vars.HARNESS_OPERATOR }}",
    "BOT_ACTOR": "${{ vars.HARNESS_BOT_ACTOR || 'free-autonomy-harness-bot[bot]' }}",
}

# workflow -> (job, ожидаемый run-шаг, условие гейта или None)
CASES = {
    "scaffold.yml": ("scaffold", "python3 scripts/actor_gate.py", None),
    "ab-compare.yml": ("compare", "python3 scripts/actor_gate.py", None),
    "app-check.yml": ("check", "python3 scripts/actor_gate.py", None),
    "issues-cleanup.yml": (
        "cleanup",
        "python3 scripts/actor_gate.py",
        "github.event_name == 'workflow_dispatch' || github.run_attempt > 1",
    ),
    "daily.yml": (
        "daily",
        "python3 scripts/actor_gate.py",
        "github.event_name == 'workflow_dispatch' || github.run_attempt > 1",
    ),
    "selftest.yml": (
        "selftest",
        "python3 scripts/actor_gate.py",
        "github.event_name == 'workflow_dispatch' || github.run_attempt > 1",
    ),
    "target-register.yml": (
        "register",
        "python3 .actor-gate/scripts/actor_gate.py",
        None,
    ),
}

# Второй dispatch-job target-register (reconcile-renames) тоже с токеном.
TARGET_REGISTER_RENAME_JOB = "reconcile-renames"


def load(name: str) -> dict:
    return yaml.safe_load((WF_DIR / name).read_text(encoding="utf-8")) or {}


def steps_of(name: str, job: str) -> list[dict]:
    return list(load(name)["jobs"][job]["steps"])


def gate_steps(steps: list[dict]) -> list[dict]:
    return [s for s in steps if s.get("name") == "Actor gate"]


class ActorGateDispatchWorkflowsTest(unittest.TestCase):
    def test_gate_present_once_before_tokens(self) -> None:
        for name, (job, expected_run, expected_if) in CASES.items():
            with self.subTest(workflow=name):
                steps = steps_of(name, job)
                gates = gate_steps(steps)
                self.assertEqual(len(gates), 1, f"{name}: ровно один Actor gate")
                gate = gates[0]
                self.assertEqual(gate.get("run"), expected_run)
                self.assertEqual(gate.get("env"), GATE_ENV_EXPECTED)
                self.assertFalse(gate.get("continue-on-error"))
                if expected_if is None:
                    self.assertNotIn("if", gate)
                else:
                    self.assertEqual(gate.get("if"), expected_if)
                gate_idx = steps.index(gate)
                token_steps = [
                    i
                    for i, s in enumerate(steps)
                    if str(s.get("uses", "")).startswith(
                        "actions/create-github-app-token"
                    )
                ]
                # selftest не использует App-токен (только GITHUB_TOKEN);
                # остальные workflow обязаны выпускать его после гейта.
                if name != "selftest.yml":
                    self.assertTrue(token_steps, f"{name}: ожидался App-токен")
                for idx in token_steps:
                    self.assertLess(
                        gate_idx, idx, f"{name}: гейт обязан идти до App-токена"
                    )
                # Гейт идёт до установки зависимостей/исполнения кода.
                install_idx = next(
                    (
                        i
                        for i, s in enumerate(steps)
                        if "pip install" in str(s.get("run") or "")
                    ),
                    None,
                )
                if install_idx is not None:
                    self.assertLess(gate_idx, install_idx)
                text = str(gate.get("env")) + str(gate.get("run"))
                self.assertNotIn("${{ inputs.", text)
                self.assertNotIn("secrets.", text)

    def test_target_register_rename_job_is_gated_and_main_sourced(self) -> None:
        steps = steps_of("target-register.yml", TARGET_REGISTER_RENAME_JOB)
        gates = gate_steps(steps)
        self.assertEqual(len(gates), 1)
        gate = gates[0]
        self.assertEqual(gate.get("run"), "python3 .actor-gate/scripts/actor_gate.py")
        self.assertEqual(gate.get("env"), GATE_ENV_EXPECTED)
        gate_idx = steps.index(gate)
        token_idx = next(
            i
            for i, s in enumerate(steps)
            if str(s.get("uses", "")).startswith("actions/create-github-app-token")
        )
        self.assertLess(gate_idx, token_idx)
        # Гейт-скрипт берётся из доверенного main (sparse), не из ветки запуска.
        self.assertTrue(
            any(
                str(s.get("uses", "")).startswith("actions/checkout")
                and (s.get("with") or {}).get("ref") == "main"
                and (s.get("with") or {}).get("path") == ".actor-gate"
                and "scripts/actor_gate.py"
                in str((s.get("with") or {}).get("sparse-checkout") or "")
                for s in steps[:gate_idx]
            )
        )

    def test_selftest_fast_gates_before_requested_ref_checks_run(self) -> None:
        steps = steps_of("selftest.yml", "fast")
        gates = gate_steps(steps)
        self.assertEqual(len(gates), 1)
        gate = gates[0]
        self.assertEqual(gate.get("run"), "python3 .actor-gate/scripts/actor_gate.py")
        self.assertEqual(gate.get("env"), GATE_ENV_EXPECTED)
        gate_idx = steps.index(gate)
        # Запрошенный ref чекаутится, но гейт идёт ДО установки зависимостей
        # и запуска selftest_fast.py, и сам скрипт гейта — из ref: main.
        run_steps = [
            i
            for i, s in enumerate(steps)
            if "selftest_fast.py" in str(s.get("run") or "")
        ]
        self.assertTrue(run_steps)
        for idx in run_steps:
            self.assertLess(gate_idx, idx)
        trusted_checkout = [
            s
            for s in steps[:gate_idx]
            if str(s.get("uses", "")).startswith("actions/checkout")
            and (s.get("with") or {}).get("ref") == "main"
            and (s.get("with") or {}).get("path") == ".actor-gate"
        ]
        self.assertEqual(len(trusted_checkout), 1)
        self.assertFalse(trusted_checkout[0]["with"].get("persist-credentials"))

    def test_target_register_cleanup_and_reconcile_are_event_jobs_not_gated(self) -> None:
        # pull_request/push-пути не workflow_dispatch: гейт им не нужен и
        # не должен добавлять зависимости от env гейта.
        for job in ("cleanup", "reconcile"):
            with self.subTest(job=job):
                self.assertEqual(gate_steps(steps_of("target-register.yml", job)), [])


class GiveUpTriggeringActorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.doc = load("give-up.yml")
        self.job = self.doc["jobs"]["give-up"]
        self.steps = self.job["steps"]
        self.gate = next(s for s in self.steps if s.get("name") == "Actor gate")

    def test_job_if_checks_triggering_actor(self) -> None:
        job_if = str(self.job.get("if") or "")
        self.assertIn("github.triggering_actor == vars.HARNESS_OPERATOR", job_if)

    def test_gate_step_checks_both_actors(self) -> None:
        env = self.gate["env"]
        self.assertEqual(env["ACTOR"], "${{ github.actor }}")
        self.assertEqual(env["TRIGGERING_ACTOR"], "${{ github.triggering_actor }}")
        self.assertEqual(env["HARNESS_OPERATOR"], "${{ vars.HARNESS_OPERATOR }}")
        run = str(self.gate["run"])
        self.assertIn('[ "$ACTOR" != "$HARNESS_OPERATOR" ]', run)
        self.assertIn('[ "$TRIGGERING_ACTOR" != "$HARNESS_OPERATOR" ]', run)
        self.assertNotIn("${{ inputs.", run)


if __name__ == "__main__":
    unittest.main()
