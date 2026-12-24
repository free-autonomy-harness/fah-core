"""core / health self-kick: ограниченный kick против cron-starvation.

GitHub реально отдаёт */10 cron 1–2 раза в сутки (факт 2026-12-11),
поэтому health живёт не только по cron: workflow_run после реальных
завершений (daily/publish/dispatch) + ОГРАНИЧЕННЫЙ self-kick
(≤1 за HEALTH_KICK_MINUTES, reason=stale-watchdog, kick не порождает
kick'и). Анти-цикл и fail-soft (403/404) закреплены тестами ниже.
"""
from __future__ import annotations

import contextlib
import io
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import health_self_kick  # noqa: E402
from scripts.common import GitHubError, HarnessError  # noqa: E402

WF = ROOT / ".github" / "workflows" / "health.yml"
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


def load_workflow() -> dict:
    return yaml.safe_load(WF.read_text(encoding="utf-8")) or {}


def workflow_on(doc: dict) -> dict:
    on = doc.get("on", doc.get(True, {}))
    return on or {}


class WorkflowTriggersTest(unittest.TestCase):
    def setUp(self) -> None:
        self.doc = load_workflow()
        self.on = workflow_on(self.doc)

    def test_cron_kept_as_fallback(self) -> None:
        self.assertTrue(self.on.get("schedule"))

    def test_workflow_run_triggers_on_real_completions(self) -> None:
        wr = self.on.get("workflow_run") or {}
        self.assertIn("core / daily", wr.get("workflows", []))
        self.assertIn("core / publish", wr.get("workflows", []))
        self.assertIn("core / dispatch", wr.get("workflows", []))
        self.assertIn("completed", wr.get("types", []))

    def test_workflow_dispatch_has_reason_input(self) -> None:
        wd = self.on.get("workflow_dispatch") or {}
        reason = (wd.get("inputs") or {}).get("reason") or {}
        self.assertEqual(reason.get("type"), "string")
        self.assertEqual(str(reason.get("default", "")), "")

    def test_work_notify_not_referenced_cross_repo(self) -> None:
        # workflow_run умеет только same-repo; work / notify — другой репо.
        wr = self.on.get("workflow_run") or {}
        self.assertNotIn("work / notify", wr.get("workflows", []))

    def test_kick_step_has_no_always_condition(self) -> None:
        steps = self.doc["jobs"]["health"]["steps"]
        kick = next(
            (s for s in steps if (s.get("name") or "").startswith("Self-kick")),
            None,
        )
        self.assertIsNotNone(kick, "шаг Self-kick отсутствует")
        self.assertNotIn("always()", str(kick.get("if", "")))
        self.assertIn("health_self_kick.py", kick.get("run", ""))
        # reason из inputs передаётся через env, не интерполяцией в run.
        self.assertEqual(kick["env"]["HEALTH_REASON"], "${{ inputs.reason }}")
        self.assertIn("${{ vars.HEALTH_KICK_MINUTES", kick["env"]["HEALTH_KICK_MINUTES"])
        self.assertNotIn("${{ inputs.", kick["run"])


class FakeGitHub:
    """Фейк scripts.common.GitHub для сценариев kick."""

    def __init__(
        self,
        variable: str | None = None,
        variable_error: Exception | None = None,
        run: dict | None = None,
        run_error: Exception | None = None,
        dispatch_error: Exception | None = None,
        set_error: Exception | None = None,
    ) -> None:
        self.variable = variable
        self.variable_error = variable_error
        self.run = run
        self.run_error = run_error
        self.dispatch_error = dispatch_error
        self.set_error = set_error
        self.dispatched: list[tuple[str, str, str, dict]] = []
        self.variables_set: list[tuple[str, str]] = []

    def get_variable(self, repo: str, name: str):
        if self.variable_error is not None:
            raise self.variable_error
        return self.variable

    def get_workflow_run(self, repo: str, run_id: int):
        if self.run_error is not None:
            raise self.run_error
        return self.run or {}

    def dispatch_workflow(self, repo: str, workflow: str, ref: str, inputs: dict) -> None:
        if self.dispatch_error is not None:
            raise self.dispatch_error
        self.dispatched.append((repo, workflow, ref, inputs))

    def set_variable(self, repo: str, name: str, value: str) -> None:
        if self.set_error is not None:
            raise self.set_error
        self.variables_set.append((name, value))


def run_kick(fake: FakeGitHub, *, reason: str = "", run_id: str = "1001") -> int:
    env = {
        "HEALTH_REASON": reason,
        "GITHUB_REPOSITORY": "o/core",
        "GITHUB_RUN_ID": run_id,
        "GITHUB_REF_NAME": "main",
        "HEALTH_KICK_MINUTES": "30",
    }
    with mock.patch.object(health_self_kick, "GitHub", lambda: fake):
        with mock.patch.dict(os.environ, env, clear=False):
            return health_self_kick.main()


class SelfKickLogicTest(unittest.TestCase):
    def test_kicks_when_no_watermark(self) -> None:
        fake = FakeGitHub(variable=None)
        self.assertEqual(run_kick(fake), 0)
        self.assertEqual(len(fake.dispatched), 1)
        repo, workflow, ref, inputs = fake.dispatched[0]
        self.assertEqual(workflow, "health.yml")
        self.assertEqual(ref, "main")
        self.assertEqual(inputs, {"reason": "stale-watchdog"})
        self.assertEqual(fake.variables_set, [("last_health_run_id", "1001")])

    def test_kicked_run_never_kicks_again(self) -> None:
        fake = FakeGitHub(variable=None)
        self.assertEqual(run_kick(fake, reason="stale-watchdog"), 0)
        self.assertEqual(fake.dispatched, [])
        self.assertEqual(fake.variables_set, [])

    def test_fresh_watermark_blocks_second_kick_within_interval(self) -> None:
        created = datetime.now(timezone.utc).isoformat()
        fake = FakeGitHub(variable="555", run={"created_at": created})
        self.assertEqual(run_kick(fake), 0)
        self.assertEqual(fake.dispatched, [])
        ok, why = health_self_kick.should_kick(
            reason="",
            last_kick_created_at=NOW - timedelta(minutes=10),
            now=NOW,
            interval_minutes=30,
        )
        self.assertFalse(ok)
        self.assertIn("интервал", why)

    def test_stale_watermark_allows_kick(self) -> None:
        ok, _ = health_self_kick.should_kick(
            reason="",
            last_kick_created_at=NOW - timedelta(minutes=45),
            now=NOW,
            interval_minutes=30,
        )
        self.assertTrue(ok)

    def test_watermark_boundary_exactly_interval_allows_kick(self) -> None:
        ok, _ = health_self_kick.should_kick(
            reason="",
            last_kick_created_at=NOW - timedelta(minutes=30),
            now=NOW,
            interval_minutes=30,
        )
        self.assertTrue(ok)

    def test_chain_scenario_real_then_kicked_yields_single_extra_run(self) -> None:
        # Прогон A (реальное событие) делает kick; прогон B (stale-watchdog) — нет.
        fake_a = FakeGitHub(variable=None)
        self.assertEqual(run_kick(fake_a, reason="", run_id="2001"), 0)
        fake_b = FakeGitHub(variable="2001", run={"created_at": NOW.isoformat()})
        self.assertEqual(run_kick(fake_b, reason="stale-watchdog", run_id="2002"), 0)
        self.assertEqual(len(fake_a.dispatched), 1)
        self.assertEqual(fake_b.dispatched, [])

    def test_403_on_watermark_read_is_fail_soft(self) -> None:
        fake = FakeGitHub(variable_error=GitHubError(403, "forbidden", "u"))
        self.assertEqual(run_kick(fake), 0)
        self.assertEqual(fake.dispatched, [])

    def test_404_on_watermark_read_is_fail_soft(self) -> None:
        fake = FakeGitHub(variable_error=GitHubError(404, "not found", "u"))
        self.assertEqual(run_kick(fake), 0)
        self.assertEqual(fake.dispatched, [])

    def test_403_on_watermark_run_lookup_is_fail_soft(self) -> None:
        fake = FakeGitHub(variable="555", run_error=GitHubError(403, "forbidden", "u"))
        self.assertEqual(run_kick(fake), 0)
        self.assertEqual(fake.dispatched, [])

    def test_404_on_watermark_run_lookup_is_fail_soft(self) -> None:
        fake = FakeGitHub(variable="555", run_error=GitHubError(404, "gone", "u"))
        self.assertEqual(run_kick(fake), 0)
        self.assertEqual(fake.dispatched, [])

    def test_garbage_watermark_treated_as_missing(self) -> None:
        fake = FakeGitHub(variable="не-число")
        self.assertEqual(run_kick(fake), 0)
        self.assertEqual(len(fake.dispatched), 1)

    def test_dispatch_failure_is_fail_soft(self) -> None:
        fake = FakeGitHub(
            variable=None,
            dispatch_error=GitHubError(403, "workflow disabled", "u"),
        )
        self.assertEqual(run_kick(fake), 0)
        # watermark ставится ДО dispatch: инвариант ≤1 kick за интервал важнее доставки.
        self.assertEqual(fake.variables_set, [("last_health_run_id", "1001")])

    def test_set_variable_failure_blocks_dispatch(self) -> None:
        fake = FakeGitHub(variable=None, set_error=GitHubError(403, "forbidden", "u"))
        self.assertEqual(run_kick(fake), 0)
        self.assertEqual(fake.dispatched, [])

    def test_generic_harness_error_is_fail_soft(self) -> None:
        fake = FakeGitHub(variable_error=HarnessError("boom"))
        self.assertEqual(run_kick(fake), 0)
        self.assertEqual(fake.dispatched, [])

    def test_exception_logs_redact_secrets(self) -> None:
        env_secret = "env_secret_value_123456"
        pattern_secret = "ghp_1234567890abcdefghij123456"
        msg = f"failed with {env_secret} and {pattern_secret}"

        cases = [
            ("client_init", None, True),
            ("variable_error", FakeGitHub(variable_error=GitHubError(500, msg, "u")), False),
            ("run_error", FakeGitHub(variable="555", run_error=GitHubError(500, msg, "u")), False),
            ("set_error", FakeGitHub(variable=None, set_error=GitHubError(500, msg, "u")), False),
            ("dispatch_error", FakeGitHub(variable=None, dispatch_error=GitHubError(500, msg, "u")), False),
        ]
        for label, fake, patch_client in cases:
            with self.subTest(label=label):
                out = io.StringIO()
                err = io.StringIO()
                with mock.patch.dict(
                    os.environ,
                    {
                        "GH_TOKEN": env_secret,
                        "GITHUB_REPOSITORY": "o/core",
                        "GITHUB_RUN_ID": "1001",
                    },
                    clear=False,
                ):
                    with (
                        contextlib.redirect_stdout(out),
                        contextlib.redirect_stderr(err),
                    ):
                        if patch_client:
                            with mock.patch.object(
                                health_self_kick, "GitHub", side_effect=RuntimeError(msg)
                            ):
                                rc = health_self_kick.main()
                        else:
                            assert fake is not None
                            rc = run_kick(fake)
                combined = out.getvalue() + err.getvalue()
                self.assertEqual(rc, 0)
                self.assertNotIn(env_secret, combined)
                self.assertNotIn(pattern_secret, combined)
                self.assertIn("***", combined)


if __name__ == "__main__":
    unittest.main()
