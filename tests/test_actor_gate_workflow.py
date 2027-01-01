"""T33: проводка actor-гейта в 5 workflow fah-core.

Гейт обязан стоять сразу после checkout в publish/resume/state/harness-edit/
ab-batch ДО создания App-токенов и до защищённых шагов, приходить из
неинтерполированного env и не иметь `if`/`continue-on-error`, которые могли бы
его пропустить. Runtime-логика скрипта покрыта в ``test_actor_gate.py``.
"""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WF_DIR = ROOT / ".github" / "workflows"
GATE_NAME = "Actor gate"
GATE_RUN = "python3 scripts/actor_gate.py"
EXPECTED_ENV = {
    "ACTOR": "${{ github.actor }}",
    "TRIGGERING_ACTOR": "${{ github.triggering_actor }}",
    "OPERATOR": "${{ vars.HARNESS_OPERATOR }}",
    "BOT_ACTOR": "${{ vars.HARNESS_BOT_ACTOR || 'free-autonomy-harness-bot[bot]' }}",
}
# workflow -> (job, шаги после гейта, которые обязаны остаться позади)
CASES = {
    "publish.yml": (
        "publish",
        (
            "Verify token (dispatch external check and meta-review)",
            "Manage token (dispatch kernel-merge)",
            "Core token (issues, variables)",
            "Work token (artifact read)",
            "Work cancel token (give-up)",
            "Target token (write, PR, statuses)",
            "Download agent artifact",
            "Publish",
        ),
    ),
    "resume.yml": ("resume", ("GitHub App token", "Resume")),
    "state.yml": ("state", ("GitHub App token", "Upsert state comment")),
    "harness-edit.yml": (
        "harness-edit",
        (
            "Work write token",
            "Verify token (dispatch meta-review)",
            "Checkout fah-work",
            "Validate meta-edit and open PR",
        ),
    ),
    "ab-batch.yml": (
        "ab-batch",
        (
            "Wait for free slot (github.token, без App-токена)",
            "App token (core + work + target)",
            "Run ab-batch",
        ),
    ),
}


def load_steps(name: str) -> list[dict[str, object]]:
    doc = yaml.safe_load((WF_DIR / name).read_text(encoding="utf-8")) or {}
    job = CASES[name][0]
    return list(doc["jobs"][job]["steps"])


def step_index(steps: list[dict[str, object]], predicate) -> int:
    for index, step in enumerate(steps):
        if predicate(step):
            return index
    raise AssertionError("step not found")


class ActorGateWorkflowTest(unittest.TestCase):
    def test_gate_present_once_and_fail_closed(self) -> None:
        for name in CASES:
            with self.subTest(workflow=name):
                steps = load_steps(name)
                gates = [step for step in steps if step.get("name") == GATE_NAME]
                self.assertEqual(len(gates), 1)
                gate = gates[0]
                self.assertNotIn("if", gate, "гейт нельзя пропустить условием")
                self.assertFalse(
                    gate.get("continue-on-error"),
                    "падение гейта обязано валить job",
                )
                self.assertEqual(gate.get("env"), EXPECTED_ENV)

    def test_gate_is_first_step_after_checkout(self) -> None:
        for name in CASES:
            with self.subTest(workflow=name):
                steps = load_steps(name)
                gate = step_index(steps, lambda s: s.get("name") == GATE_NAME)
                self.assertGreater(gate, 0)
                previous = steps[gate - 1]
                self.assertEqual(
                    previous.get("uses"),
                    "actions/checkout@v4",
                    "гейт обязан идти сразу после checkout",
                )

    def test_gate_runs_before_tokens_and_protected_steps(self) -> None:
        for name, (_job, protected) in CASES.items():
            with self.subTest(workflow=name):
                steps = load_steps(name)
                gate = step_index(steps, lambda s: s.get("name") == GATE_NAME)
                token_steps = [
                    index
                    for index, step in enumerate(steps)
                    if str(step.get("uses", "")).startswith(
                        "actions/create-github-app-token"
                    )
                ]
                self.assertTrue(token_steps)
                for index in token_steps:
                    self.assertLess(
                        gate, index, "гейт обязан идти до создания App-токена"
                    )
                for title in protected:
                    index = step_index(steps, lambda s, t=title: s.get("name") == t)
                    self.assertLess(gate, index, f"гейт обязан идти до шага {title!r}")

    def test_gate_calls_existing_script_without_input_interpolation(self) -> None:
        script = ROOT / "scripts" / "actor_gate.py"
        self.assertTrue(script.is_file(), "scripts/actor_gate.py отсутствует")
        for name in CASES:
            with self.subTest(workflow=name):
                steps = load_steps(name)
                gate = next(step for step in steps if step.get("name") == GATE_NAME)
                self.assertEqual(gate.get("run"), GATE_RUN)
                text = str(gate.get("env")) + str(gate.get("run"))
                self.assertNotIn("${{ inputs.", text)
                self.assertNotIn("secrets.", text)


class VerifyPrActorGateWorkflowTest(unittest.TestCase):
    """core#508 регресс: merge-train диспатчит verify-pr App'ом settings[bot].

    Actor gate в обоих job (prepare и report) обязан принимать ОБА
    доверенных бота харнеса: dispatch-бота и settings-бота (producer
    merge-train). Список задаётся дефолтом workflow env, не в коде.
    """

    WORKFLOW = "verify-pr.yml"
    BOT = "free-autonomy-harness-bot[bot]"
    SETTINGS_BOT = "free-autonomy-harness-settings[bot]"
    EXPECTED_BOT_ACTOR = (
        "${{ vars.HARNESS_BOT_ACTOR || "
        f"'{BOT},{SETTINGS_BOT}' }}}}"
    )

    def _gate(self, job: str) -> dict[str, object]:
        doc = yaml.safe_load(
            (WF_DIR / self.WORKFLOW).read_text(encoding="utf-8")
        )
        steps = doc["jobs"][job]["steps"]
        gates = [s for s in steps if s.get("name") == GATE_NAME]
        self.assertEqual(len(gates), 1, f"{job}: ровно один Actor gate")
        return gates[0]

    def test_verify_pr_gate_allows_both_harness_bots(self) -> None:
        for job in ("prepare", "report"):
            with self.subTest(job=job):
                gate = self._gate(job)
                env = gate.get("env") or {}
                self.assertEqual(env.get("ACTOR"), "${{ github.actor }}")
                self.assertEqual(
                    env.get("TRIGGERING_ACTOR"), "${{ github.triggering_actor }}"
                )
                self.assertEqual(
                    env.get("OPERATOR"), "${{ vars.HARNESS_OPERATOR }}"
                )
                self.assertEqual(
                    env.get("BOT_ACTOR"),
                    self.EXPECTED_BOT_ACTOR,
                    "verify-pr: Actor gate обязан принимать оба бота харнеса",
                )
                bot_actor = str(env.get("BOT_ACTOR"))
                self.assertIn(self.BOT, bot_actor)
                self.assertIn(self.SETTINGS_BOT, bot_actor)
                self.assertNotIn("inputs.", str(gate.get("env")))
                self.assertNotIn("secrets.", str(gate.get("env")))


if __name__ == "__main__":
    unittest.main()
