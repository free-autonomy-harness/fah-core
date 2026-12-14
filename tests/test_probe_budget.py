from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import probe_budget  # noqa: E402
from scripts.common import GitHubError, HarnessError  # noqa: E402
from scripts.probe_budget import build_report, main, parse_budget  # noqa: E402


def make_run(root: Path, name: str, *, memory: dict | None, cost: float | None = 0.5) -> Path:
    """Артефакт прогона в формате fetch_issue/usage (см. test_ab_report)."""
    run = root / name
    run.mkdir(parents=True)
    (run / "meta.json").write_text(
        json.dumps(
            {
                "status": "success",
                "route": "nemotron",
                "model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
                "attempts": [{"kind": "route", "duration_s": 60}],
            }
        ),
        encoding="utf-8",
    )
    if memory is not None:
        (run / "memory.json").write_text(json.dumps(memory), encoding="utf-8")
    if cost is not None:
        (run / "usage.json").write_text(
            json.dumps({"api_calls": 2, "input_tokens": 10, "output_tokens": 5,
                        "estimated_cost": cost}),
            encoding="utf-8",
        )
    return run


class ProbeBudgetTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()
        # Тесты не должны зависеть от реального GH_TOKEN в окружении: без
        # токена main обязан падать явно (exit 2), а не читать секреты хоста.
        env = {k: v for k, v in os.environ.items()
               if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_counts_only_experiment_modes(self) -> None:
        make_run(self.dir, "run-baseline", memory=None)
        make_run(self.dir, "run-shadow", memory={"enabled": False, "shadow": True})
        make_run(self.dir, "run-playbook",
                 memory={"playbook": True, "shadow": False, "enabled": False})
        make_run(self.dir, "run-retrieved", memory={"enabled": True})
        report = build_report(self.dir)
        self.assertEqual([p["run"] for p in report["probes"]],
                         ["run-playbook", "run-retrieved"])
        self.assertEqual(report["probe_count"], 2)
        self.assertEqual(report["stats"]["non_probe_runs"], 2)

    def test_full_mode_counts_as_probe(self) -> None:
        # full = обе memory-секции в prompt: экспериментальная часть пакета.
        make_run(self.dir, "run-full",
                 memory={"enabled": True, "playbook": True, "shadow": False})
        make_run(self.dir, "run-full-shadow",
                 memory={"enabled": True, "playbook": True, "shadow": True})
        make_run(self.dir, "run-baseline", memory=None)
        report = build_report(self.dir)
        self.assertIn("full", probe_budget.EXPERIMENT_MODES)
        self.assertEqual([p["run"] for p in report["probes"]],
                         ["run-full", "run-full-shadow"])
        self.assertEqual(report["probe_count"], 2)

    def test_cost_summed_from_usage_artifacts(self) -> None:
        make_run(self.dir, "run-playbook",
                 memory={"playbook": True, "shadow": False, "enabled": False},
                 cost=0.5)
        make_run(self.dir, "run-retrieved", memory={"enabled": True}, cost=1.25)
        # Стоимость baseline-прогона в бюджет проб не попадает.
        make_run(self.dir, "run-baseline", memory=None, cost=99.0)
        report = build_report(self.dir)
        self.assertEqual(report["probe_cost_usd"], 1.75)
        self.assertEqual(report["probe_count"], 2)
        # Прогон без usage*.json стоит 0 и не ломает расчёт.
        make_run(self.dir, "run-playbook-2",
                 memory={"playbook": True, "shadow": False, "enabled": False},
                 cost=None)
        report = build_report(self.dir)
        self.assertEqual(report["probe_count"], 3)
        self.assertEqual(report["probe_cost_usd"], 1.75)

    def test_over_budget_exits_1_with_report(self) -> None:
        make_run(self.dir, "run-playbook",
                 memory={"playbook": True, "shadow": False, "enabled": False},
                 cost=0.5)
        make_run(self.dir, "run-retrieved", memory={"enabled": True}, cost=1.5)
        report_path = self.dir.parent / "probe_budget.json"
        rc, out, err = self.run_main("--artifacts", str(self.dir),
                                     "--budget", "1", "--report", str(report_path))
        self.assertEqual(rc, 1)
        self.assertEqual(err, "")
        self.assertIn("проб: 2", out)
        self.assertIn("стоимость: $2.0000", out)
        self.assertIn("бюджет: 1", out)
        self.assertIn("остаток: -1", out)
        self.assertIn("БЮДЖЕТ ПРЕВЫШЕН", out)
        data = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertTrue(data["over_budget"])
        self.assertEqual(data["budget_source"], "--budget")

    def test_within_budget_exits_0(self) -> None:
        make_run(self.dir, "run-playbook",
                 memory={"playbook": True, "shadow": False, "enabled": False},
                 cost=0.5)
        make_run(self.dir, "run-retrieved", memory={"enabled": True}, cost=0.5)
        rc, out, err = self.run_main("--artifacts", str(self.dir), "--budget", "3")
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertIn("проб: 2", out)
        self.assertIn("стоимость: $1.0000", out)
        self.assertIn("бюджет: 3", out)
        self.assertIn("остаток: 1", out)
        self.assertNotIn("БЮДЖЕТ ПРЕВЫШЕН", out)

    def test_missing_budget_is_explicit_error(self) -> None:
        # Нет --budget и нет GH_TOKEN: fail-closed, exit 2 — не «0» и не «∞».
        rc, _, err = self.run_main("--artifacts", str(self.dir))
        self.assertEqual(rc, 2)
        self.assertIn("HARNESS_PROBE_BUDGET", err)
        self.assertIn("fail-closed", err)
        gh = mock.Mock()
        gh.token = "t"
        # Токен есть, но переменной в репо нет — тоже явная ошибка.
        gh.get_variable.return_value = None
        with mock.patch.object(probe_budget, "GitHub", return_value=gh):
            rc, _, err = self.run_main("--artifacts", str(self.dir))
        self.assertEqual(rc, 2)
        self.assertIn("is not set", err)
        # Мусор в переменной — не «0», а явная ошибка.
        gh.get_variable.return_value = "много"
        with mock.patch.object(probe_budget, "GitHub", return_value=gh):
            rc, _, err = self.run_main("--artifacts", str(self.dir))
        self.assertEqual(rc, 2)
        self.assertIn("not an integer", err)
        # Отрицательный бюджет запрещён.
        gh.get_variable.return_value = "-1"
        with mock.patch.object(probe_budget, "GitHub", return_value=gh):
            rc, _, err = self.run_main("--artifacts", str(self.dir))
        self.assertEqual(rc, 2)
        self.assertIn("negative", err)
        # Явный мусор в --budget — та же явная ошибка.
        rc, _, err = self.run_main("--artifacts", str(self.dir), "--budget", "abc")
        self.assertEqual(rc, 2)
        self.assertIn("not an integer", err)
        self.assertEqual(parse_budget(" 4 ", "test"), 4)

    def test_budget_from_variable_env_mock(self) -> None:
        make_run(self.dir, "run-retrieved", memory={"enabled": True}, cost=0.25)
        env = {k: v for k, v in os.environ.items()
               if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
        env["GH_TOKEN"] = "token-from-env"
        gh = mock.Mock()
        gh.token = "token-from-env"
        gh.get_variable.return_value = "1"
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(probe_budget, "GitHub", return_value=gh) as gh_cls:
            rc, out, _ = self.run_main("--artifacts", str(self.dir))
        self.assertEqual(rc, 0)
        gh_cls.assert_called_once_with(None)
        gh.get_variable.assert_called_once_with(
            probe_budget.DEFAULT_REPO, probe_budget.BUDGET_VARIABLE)
        self.assertIn("проб: 1", out)
        self.assertIn("бюджет: 1", out)
        self.assertIn("остаток: 0", out)
        self.assertIn("HARNESS_PROBE_BUDGET", out)

    def test_variable_network_error_is_config_error(self) -> None:
        # Сетевая/JSON-ошибка при чтении переменной (HarnessError из common.py)
        # — ошибка конфигурации: exit 2, а не traceback и не exit 1 («over budget»).
        make_run(self.dir, "run-retrieved", memory={"enabled": True}, cost=0.25)
        gh = mock.Mock()
        gh.token = "t"
        gh.get_variable.side_effect = HarnessError(
            "network error for https://api.github.com/x: boom"
        )
        with mock.patch.object(probe_budget, "GitHub", return_value=gh):
            rc, _, err = self.run_main("--artifacts", str(self.dir))
        self.assertEqual(rc, 2)
        self.assertIn("configuration", err)
        self.assertIn("HARNESS_PROBE_BUDGET", err)

        # Битый JSON от API — тоже HarnessError, тоже exit 2.
        gh.get_variable.side_effect = HarnessError("invalid JSON from https://api.github.com/x")
        with mock.patch.object(probe_budget, "GitHub", return_value=gh):
            rc, _, err = self.run_main("--artifacts", str(self.dir))
        self.assertEqual(rc, 2)
        self.assertIn("configuration", err)

    def test_variable_github_error_is_config_error(self) -> None:
        # HTTP-ошибка GitHub (не 404 — тот даёт «переменная не задана») —
        # тоже ошибка конфигурации: exit 2, а не exit 1.
        gh = mock.Mock()
        gh.token = "t"
        gh.get_variable.side_effect = GitHubError(500, "boom", "https://api.github.com/x")
        with mock.patch.object(probe_budget, "GitHub", return_value=gh):
            rc, _, err = self.run_main("--artifacts", str(self.dir))
        self.assertEqual(rc, 2)
        self.assertIn("configuration", err)
        self.assertIn("HARNESS_PROBE_BUDGET", err)

    def test_artifact_read_error_is_config_error(self) -> None:
        # Ошибка окружения при чтении артефактов — exit 2, не traceback/exit 1.
        with mock.patch.object(probe_budget, "build_report",
                               side_effect=OSError("disk gone")):
            rc, _, err = self.run_main("--artifacts", str(self.dir),
                                       "--budget", "5")
        self.assertEqual(rc, 2)
        self.assertIn("cannot read artifacts", err)

    def test_report_write_error_is_config_error(self) -> None:
        # Не смогли записать JSON-отчёт — ошибка окружения (2), не «over budget».
        make_run(self.dir, "run-retrieved", memory={"enabled": True}, cost=0.25)
        report_path = self.dir.parent / "no-such-parent-dir-deep" / "r.json"
        with mock.patch.object(Path, "write_text", side_effect=OSError("read-only fs")):
            rc, _, err = self.run_main("--artifacts", str(self.dir),
                                       "--budget", "5",
                                       "--report", str(report_path))
        self.assertEqual(rc, 2)
        self.assertIn("cannot write report", err)

    def test_missing_artifacts_dir_is_config_error(self) -> None:
        # Отсутствующий каталог — ошибка конфигурации (2), а не «в бюджете».
        missing = self.dir.parent / "nope"
        rc, _, err = self.run_main("--artifacts", str(missing), "--budget", "5")
        self.assertEqual(rc, 2)
        self.assertIn("is not a directory", err)


if __name__ == "__main__":
    unittest.main()
