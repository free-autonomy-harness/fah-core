"""core / health → `core / dispatch`: самопробуждение dispatch (#78).

Org-wide cron starvation: расписание `core / dispatch` (`*/15`) отдаётся
раз в несколько часов, очередь `harness:task` стоит. Health будит dispatch
явным API-kick'ом (НЕ workflow_run-триггером: health уже слушает dispatch,
взаимная пара workflow_run зациклила бы события).

Проверяем офлайн (mock API):
  * анти-цикл: health, запущенный workflow_run от `core / dispatch`, → exit 0;
  * guard от дублей: активный (queued/in_progress) прогон dispatch → kick нет;
  * кап по частоте: не чаще одного kick'а за DISPATCH_KICK_MINUTES;
  * fail-soft: ошибки API не роняют health и не приводят к kick'у;
  * обвязка workflow: health.yml — тонкий шаг, dispatch.yml — без workflow_run.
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

from scripts import dispatch_self_kick  # noqa: E402
from scripts.common import GitHubError, HarnessError  # noqa: E402

HEALTH_WF = ROOT / ".github" / "workflows" / "health.yml"
DISPATCH_WF = ROOT / ".github" / "workflows" / "dispatch.yml"
NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)


def load_workflow(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def workflow_on(doc: dict) -> dict:
    on = doc.get("on", doc.get(True, {}))
    return on or {}


def dispatch_run(
    *,
    run_id: int = 1,
    status: str = "completed",
    conclusion: str = "success",
    minutes_ago: float = 0.0,
    name: str = "core / dispatch",
    path: str = ".github/workflows/dispatch.yml",
    base: datetime | None = None,
) -> dict:
    moment = base or NOW
    stamp = (moment - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")
    return {
        "id": run_id,
        "name": name,
        "path": path,
        "status": status,
        "conclusion": conclusion,
        "created_at": stamp,
        "updated_at": stamp,
    }


class FakeGitHub:
    """Фейк scripts.common.GitHub для сценариев kick'а dispatch."""

    def __init__(
        self,
        runs: list[dict] | None = None,
        runs_error: Exception | None = None,
        fallback_runs: list[dict] | None = None,
        dispatch_error: Exception | None = None,
    ) -> None:
        self.runs = list(runs or [])
        self.runs_error = runs_error
        self.fallback_runs = fallback_runs
        self.dispatch_error = dispatch_error
        self.dispatched: list[tuple[str, str, str, dict]] = []
        self.get_paths: list[str] = []

    def get(self, path: str, **kwargs):
        self.get_paths.append(path)
        if "/actions/workflows/" in path:
            if self.runs_error is not None:
                raise self.runs_error
            return {"workflow_runs": list(self.runs)}
        # Общий список прогонов репо (fallback при 404 на workflow-файле).
        if self.fallback_runs is not None:
            return {"workflow_runs": list(self.fallback_runs)}
        if self.runs_error is not None:
            raise self.runs_error
        return {"workflow_runs": []}

    def dispatch_workflow(self, repo: str, workflow: str, ref: str, inputs: dict) -> None:
        if self.dispatch_error is not None:
            raise self.dispatch_error
        self.dispatched.append((repo, workflow, ref, inputs))


def run_kick(
    fake: FakeGitHub,
    *,
    trigger_workflow: str = "",
    repo: str = "o/core",
    interval: str = "15",
    ref: str = "main",
) -> int:
    env = {
        "GITHUB_REPOSITORY": repo,
        "HEALTH_TRIGGER_WORKFLOW": trigger_workflow,
        "DISPATCH_KICK_MINUTES": interval,
        "GITHUB_REF_NAME": ref,
    }
    with mock.patch.object(dispatch_self_kick, "GitHub", lambda: fake):
        with mock.patch.dict(os.environ, env, clear=False):
            return dispatch_self_kick.main()


class DecideLogicTest(unittest.TestCase):
    """Чистое решение (без API): анти-цикл, дубли, кап."""

    def test_anti_cycle_health_started_by_dispatch(self) -> None:
        ok, why = dispatch_self_kick.decide(
            trigger_workflow="core / dispatch",
            runs=[],
            now=NOW,
            interval_minutes=15,
        )
        self.assertFalse(ok)
        self.assertIn("core / dispatch", why)

    def test_anti_cycle_wins_over_other_signals(self) -> None:
        # Даже если dispatch «давно не запускался» — цикл всё равно запрещён.
        ok, _ = dispatch_self_kick.decide(
            trigger_workflow="core / dispatch",
            runs=[dispatch_run(minutes_ago=600)],
            now=NOW,
            interval_minutes=15,
        )
        self.assertFalse(ok)

    def test_daily_trigger_allows_kick(self) -> None:
        ok, _ = dispatch_self_kick.decide(
            trigger_workflow="core / daily",
            runs=[],
            now=NOW,
            interval_minutes=15,
        )
        self.assertTrue(ok)

    def test_publish_trigger_allows_kick(self) -> None:
        ok, _ = dispatch_self_kick.decide(
            trigger_workflow="core / publish",
            runs=[],
            now=NOW,
            interval_minutes=15,
        )
        self.assertTrue(ok)

    def test_empty_trigger_allows_kick(self) -> None:
        # schedule / workflow_dispatch / self-kick: источника workflow_run нет.
        ok, _ = dispatch_self_kick.decide(
            trigger_workflow="",
            runs=[],
            now=NOW,
            interval_minutes=15,
        )
        self.assertTrue(ok)

    def test_in_progress_run_blocks_kick(self) -> None:
        ok, why = dispatch_self_kick.decide(
            trigger_workflow="",
            runs=[dispatch_run(status="in_progress", conclusion=None, minutes_ago=0)],
            now=NOW,
            interval_minutes=15,
        )
        self.assertFalse(ok)
        self.assertIn("дубль", why)

    def test_queued_run_blocks_kick(self) -> None:
        ok, _ = dispatch_self_kick.decide(
            trigger_workflow="",
            runs=[dispatch_run(status="queued", conclusion=None, minutes_ago=0)],
            now=NOW,
            interval_minutes=15,
        )
        self.assertFalse(ok)

    def test_recent_completed_run_blocks_kick(self) -> None:
        ok, why = dispatch_self_kick.decide(
            trigger_workflow="",
            runs=[dispatch_run(minutes_ago=5)],
            now=NOW,
            interval_minutes=15,
        )
        self.assertFalse(ok)
        self.assertIn("интервал", why)

    def test_boundary_exactly_interval_allows_kick(self) -> None:
        ok, _ = dispatch_self_kick.decide(
            trigger_workflow="",
            runs=[dispatch_run(minutes_ago=15)],
            now=NOW,
            interval_minutes=15,
        )
        self.assertTrue(ok)

    def test_old_completed_run_allows_kick(self) -> None:
        ok, _ = dispatch_self_kick.decide(
            trigger_workflow="",
            runs=[dispatch_run(minutes_ago=45)],
            now=NOW,
            interval_minutes=15,
        )
        self.assertTrue(ok)

    def test_runs_of_other_workflows_are_ignored(self) -> None:
        ok, _ = dispatch_self_kick.decide(
            trigger_workflow="",
            runs=[
                dispatch_run(
                    run_id=2,
                    minutes_ago=1,
                    name="core / health",
                    path=".github/workflows/health.yml",
                )
            ],
            now=NOW,
            interval_minutes=15,
        )
        self.assertTrue(ok)

    def test_future_timestamp_blocks_kick(self) -> None:
        # Рассинхрон часов: не kick'аем (безопасно).
        run = dispatch_run(minutes_ago=-30)
        ok, _ = dispatch_self_kick.decide(
            trigger_workflow="",
            runs=[run],
            now=NOW,
            interval_minutes=15,
        )
        self.assertFalse(ok)

    def test_completed_run_without_timestamp_is_ignored(self) -> None:
        run = dispatch_run(minutes_ago=1)
        run.pop("updated_at")
        run.pop("created_at")
        ok, _ = dispatch_self_kick.decide(
            trigger_workflow="",
            runs=[run],
            now=NOW,
            interval_minutes=15,
        )
        self.assertTrue(ok)


class MainBehaviourTest(unittest.TestCase):
    """Поведение main(): fail-soft, дубли, кап, фактический kick."""

    def setUp(self) -> None:
        # main() считает возраст прогона от реального «сейчас».
        self.base = datetime.now(timezone.utc)

    def test_kicks_dispatch_when_allowed(self) -> None:
        fake = FakeGitHub(runs=[dispatch_run(minutes_ago=120, base=self.base)])
        self.assertEqual(run_kick(fake), 0)
        self.assertEqual(len(fake.dispatched), 1)
        repo, workflow, ref, inputs = fake.dispatched[0]
        self.assertEqual(repo, "o/core")
        self.assertEqual(workflow, "dispatch.yml")
        self.assertEqual(ref, "main")
        self.assertEqual(inputs, {"reason": "health-self-kick"})

    def test_anti_cycle_does_not_dispatch(self) -> None:
        fake = FakeGitHub(runs=[])
        self.assertEqual(run_kick(fake, trigger_workflow="core / dispatch"), 0)
        self.assertEqual(fake.dispatched, [])

    def test_active_dispatch_run_blocks_duplicate(self) -> None:
        fake = FakeGitHub(
            runs=[dispatch_run(status="in_progress", conclusion=None, base=self.base)]
        )
        self.assertEqual(run_kick(fake), 0)
        self.assertEqual(fake.dispatched, [])

    def test_frequency_cap_blocks_second_kick(self) -> None:
        fake = FakeGitHub(runs=[dispatch_run(minutes_ago=3, base=self.base)])
        self.assertEqual(run_kick(fake), 0)
        self.assertEqual(fake.dispatched, [])

    def test_missing_repo_is_fail_soft(self) -> None:
        fake = FakeGitHub(runs=[])
        self.assertEqual(run_kick(fake, repo=""), 0)
        self.assertEqual(fake.dispatched, [])

    def test_runs_api_error_is_fail_soft_and_no_kick(self) -> None:
        fake = FakeGitHub(runs_error=GitHubError(403, "forbidden", "u"))
        self.assertEqual(run_kick(fake), 0)
        self.assertEqual(fake.dispatched, [])

    def test_generic_harness_error_is_fail_soft(self) -> None:
        fake = FakeGitHub(runs_error=HarnessError("boom"))
        self.assertEqual(run_kick(fake), 0)
        self.assertEqual(fake.dispatched, [])

    def test_dispatch_api_error_is_fail_soft(self) -> None:
        fake = FakeGitHub(
            runs=[],
            dispatch_error=GitHubError(422, "workflow disabled", "u"),
        )
        self.assertEqual(run_kick(fake), 0)
        self.assertEqual(fake.dispatched, [])

    def test_client_failure_is_fail_soft(self) -> None:
        with mock.patch.object(
            dispatch_self_kick, "GitHub", side_effect=RuntimeError("no token")
        ):
            with mock.patch.dict(
                os.environ,
                {"GITHUB_REPOSITORY": "o/core", "HEALTH_TRIGGER_WORKFLOW": ""},
                clear=False,
            ):
                self.assertEqual(dispatch_self_kick.main(), 0)

    def test_404_on_workflow_file_falls_back_to_repo_runs(self) -> None:
        fake = FakeGitHub(
            runs_error=GitHubError(404, "not found", "u"),
            fallback_runs=[
                dispatch_run(status="in_progress", conclusion=None, base=self.base)
            ],
        )
        self.assertEqual(run_kick(fake), 0)
        self.assertEqual(fake.dispatched, [])
        self.assertTrue(any("/actions/runs?" in p for p in fake.get_paths))

    def test_invalid_interval_falls_back_to_default(self) -> None:
        with mock.patch.dict(os.environ, {"DISPATCH_KICK_MINUTES": "не-число"}):
            self.assertEqual(dispatch_self_kick.kick_interval_minutes(), 15.0)
        with mock.patch.dict(os.environ, {"DISPATCH_KICK_MINUTES": "0"}):
            self.assertEqual(dispatch_self_kick.kick_interval_minutes(), 15.0)
        with mock.patch.dict(os.environ, {"DISPATCH_KICK_MINUTES": "42"}):
            self.assertEqual(dispatch_self_kick.kick_interval_minutes(), 42.0)

    def test_exception_logs_redact_secrets(self) -> None:
        env_secret = "env_secret_value_123456"
        pattern_secret = "ghp_1234567890abcdefghij123456"
        msg = f"failed with {env_secret} and {pattern_secret}"

        cases = [
            (
                "client_init",
                mock.patch.object(
                    dispatch_self_kick, "GitHub", side_effect=RuntimeError(msg)
                ),
                None,
            ),
            (
                "runs_error",
                None,
                FakeGitHub(runs_error=GitHubError(500, msg, "u")),
            ),
            (
                "dispatch_error",
                None,
                FakeGitHub(runs=[], dispatch_error=GitHubError(500, msg, "u")),
            ),
            (
                "unexpected_main_error",
                mock.patch.object(
                    dispatch_self_kick, "_run", side_effect=RuntimeError(msg)
                ),
                None,
            ),
        ]
        for label, patcher, fake in cases:
            with self.subTest(label=label):
                out = io.StringIO()
                err = io.StringIO()
                with mock.patch.dict(
                    os.environ,
                    {
                        "GH_TOKEN": env_secret,
                        "GITHUB_REPOSITORY": "o/core",
                        "HEALTH_TRIGGER_WORKFLOW": "",
                    },
                    clear=False,
                ):
                    with (
                        contextlib.redirect_stdout(out),
                        contextlib.redirect_stderr(err),
                    ):
                        if patcher is not None:
                            with patcher:
                                rc = dispatch_self_kick.main()
                        else:
                            assert fake is not None
                            rc = run_kick(fake)
                combined = out.getvalue() + err.getvalue()
                self.assertEqual(rc, 0)
                self.assertNotIn(env_secret, combined)
                self.assertNotIn(pattern_secret, combined)
                self.assertIn("***", combined)


class WorkflowWiringTest(unittest.TestCase):
    """Workflow — тонкая обёртка; вся логика решения — в Python."""

    def setUp(self) -> None:
        self.health = load_workflow(HEALTH_WF)
        self.dispatch = load_workflow(DISPATCH_WF)
        self.steps = self.health["jobs"]["health"]["steps"]
        self.kick = next(
            (s for s in self.steps if (s.get("name") or "").startswith("Dispatch kick")),
            None,
        )

    def test_health_has_dispatch_kick_step(self) -> None:
        self.assertIsNotNone(self.kick, "шаг Dispatch kick отсутствует в health.yml")
        self.assertIn("scripts/dispatch_self_kick.py", self.kick.get("run", ""))

    def test_kick_step_runs_only_after_successful_health(self) -> None:
        # Нет `if: always()` — сломанный health не должен будить dispatch.
        self.assertNotIn("always()", str(self.kick.get("if", "")))
        names = [str(s.get("name") or "") for s in self.steps]
        self.assertLess(names.index("Report"), names.index(self.kick["name"]))

    def test_kick_step_env_wiring(self) -> None:
        env = self.kick["env"]
        self.assertEqual(env["GH_TOKEN"], "${{ steps.app.outputs.token }}")
        self.assertEqual(env["GITHUB_REPOSITORY"], "${{ github.repository }}")
        # Имя workflow-источника — основа анти-цикла.
        self.assertEqual(env["HEALTH_TRIGGER_WORKFLOW"], "${{ github.event.workflow_run.name }}")
        self.assertIn("${{ vars.DISPATCH_KICK_MINUTES", env["DISPATCH_KICK_MINUTES"])

    def test_no_input_interpolation_in_kick_run(self) -> None:
        self.assertNotIn("${{ inputs.", self.kick.get("run", ""))

    def test_dispatch_workflow_dispatch_has_reason_input(self) -> None:
        wd = workflow_on(self.dispatch).get("workflow_dispatch") or {}
        reason = (wd.get("inputs") or {}).get("reason") or {}
        self.assertEqual(reason.get("type"), "string")
        self.assertEqual(str(reason.get("default", "")), "")
        self.assertFalse(reason.get("required", False))

    def test_dispatch_has_no_workflow_run_trigger(self) -> None:
        # Взаимная пара workflow_run (health↔dispatch) = бесконечная цепочка
        # событий completed; поэтому dispatch будит health явно, а не триггером.
        self.assertNotIn("workflow_run", workflow_on(self.dispatch))

    def test_health_still_listens_to_dispatch_completion(self) -> None:
        wr = workflow_on(self.health).get("workflow_run") or {}
        self.assertIn("core / dispatch", wr.get("workflows", []))


if __name__ == "__main__":
    unittest.main()
