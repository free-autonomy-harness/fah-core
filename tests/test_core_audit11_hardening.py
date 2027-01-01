"""Core audit11: bounded no-follow YAML/JSON reads, chronicle malformed facts,
actor-гейт в оставшихся workflow_dispatch/secret-workflow.

P3:
* scripts/common.py: ``read_json`` следовал симлинку и вешал FIFO (stat+
  open), deep-JSON кидал сырой RecursionError; ``_manifest_file_data``
  (resolve_target_alias/load_target/target_alias) читал manifest-симлинк и
  FIFO без лимита, падал сырым ValueError/RecursionError из YAML;
  ``load_fah_config`` следовал симлинку.
* scripts/project_report.py: ``load_projects`` читал manifest-симлинк/FIFO
  без лимита, падал сырым ValueError/RecursionError из YAML и int() на
  founding_issue.
* scripts/chronicle.py: недоверенный JSON файла дня (founding_issue: "abc",
  failure без number, done: "abc") ронял render_site/render_day_markdown
  ValueError/KeyError/AttributeError вместо skip/безопасного рендера.

P3 (workflows): chronicle/issue-watch/unconfirmed/unconfirmed-review/health
и dispatch-only verify-pr не имели actor-гейта: любой write-актор мог
ручным запуском/rerun'ом снять конфиг-гейт (force_enable=true), слать
App-токен/LLM-ключи или получить harness/verify producer-запуск.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WF_DIR = ROOT / ".github" / "workflows"
DEEP_JSON = "[" * 100000 + "]" * 100000


def _run_py(code: str, *args: str, timeout: int = 10) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


class CommonNoFollowReadTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_read_json_symlink_refused(self) -> None:
        from scripts.common import read_json

        victim = self.tmp / "victim.json"
        victim.write_text('{"secret": 1}', encoding="utf-8")
        link = self.tmp / "link.json"
        os.symlink(victim, link)
        with self.assertRaises(ValueError):
            read_json(link)
        # Обычный файл и max_bytes=None не изменились.
        normal = self.tmp / "ok.json"
        normal.write_text('{"a": 1}', encoding="utf-8")
        self.assertEqual(read_json(normal), {"a": 1})
        self.assertEqual(read_json(normal, max_bytes=None), {"a": 1})

    def test_read_json_fifo_does_not_hang(self) -> None:
        fifo = self.tmp / "f.json"
        os.mkfifo(fifo)
        result = _run_py(
            "import sys; sys.path.insert(0, '.')\n"
            "from scripts.common import read_json\n"
            "try:\n"
            "    read_json(sys.argv[1])\n"
            "    print('NOERROR')\n"
            "except ValueError as exc:\n"
            "    print('ValueError', exc)\n",
            str(fifo),
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ValueError", result.stdout)

    def test_read_json_deep_nesting_is_value_error(self) -> None:
        from scripts.common import read_json

        path = self.tmp / "deep.json"
        path.write_text(DEEP_JSON, encoding="utf-8")
        with self.assertRaises(ValueError):
            read_json(path)

    def test_read_json_stat_oserror_is_value_error(self) -> None:
        from scripts.common import read_json

        with self.assertRaises(ValueError):
            read_json(self.tmp / "missing.json")

    def _load_target_with(self, filename: str) -> subprocess.CompletedProcess:
        return _run_py(
            "import sys; sys.path.insert(0, '.')\n"
            "from pathlib import Path\n"
            "from scripts import common\n"
            "common.TARGETS_DIR = Path(sys.argv[1])\n"
            "try:\n"
            "    print(common.load_target('console'))\n"
            "except common.HarnessError as exc:\n"
            "    print('HarnessError', exc)\n",
            str(self.tmp),
        )

    def test_manifest_symlink_refused(self) -> None:
        outside = self.tmp / "outside.yml"
        outside.write_text("repo: evil/repo\nbranch: main\n", encoding="utf-8")
        os.symlink(outside, self.tmp / "console.yml")
        result = self._load_target_with("console.yml")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("HarnessError", result.stdout)
        self.assertNotIn("evil/repo", result.stdout)

    def test_manifest_fifo_does_not_hang(self) -> None:
        os.mkfifo(self.tmp / "console.yml")
        result = self._load_target_with("console.yml")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("HarnessError", result.stdout)

    def test_manifest_huge_int_and_deep_yaml_are_domain_errors(self) -> None:
        from scripts.common import HarnessError, load_target

        (self.tmp / "console.yml").write_text(
            "repo: o/r\nfounding_issue: " + "9" * 5000 + "\n", encoding="utf-8"
        )
        with mock.patch("scripts.common.TARGETS_DIR", self.tmp):
            with self.assertRaises(HarnessError):
                load_target("console")
        (self.tmp / "console.yml").write_text(
            "repo: o/r\nx: " + "[" * 2000 + "]" * 2000 + "\n", encoding="utf-8"
        )
        with mock.patch("scripts.common.TARGETS_DIR", self.tmp):
            with self.assertRaises(HarnessError):
                load_target("console")

    def test_manifest_oversized_refused(self) -> None:
        from scripts.common import HarnessError, MAX_MANIFEST_BYTES, load_target

        (self.tmp / "console.yml").write_text(
            "repo: o/r\nbranch: main\n# " + "a" * (MAX_MANIFEST_BYTES + 10),
            encoding="utf-8",
        )
        with mock.patch("scripts.common.TARGETS_DIR", self.tmp):
            with self.assertRaises(HarnessError):
                load_target("console")

    def test_load_fah_config_symlink_is_empty(self) -> None:
        from scripts.common import load_fah_config

        victim = self.tmp / "victim.yml"
        victim.write_text("owner: o\nrepos:\n  core: c\n", encoding="utf-8")
        link = self.tmp / "cfg.yml"
        os.symlink(victim, link)
        self.assertEqual(load_fah_config(link), {})


class ProjectReportManifestReadTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_symlink_and_fifo_rejected(self) -> None:
        from scripts import project_report

        outside = self.root / "outside.yml"
        outside.write_text("repo: o/r\n", encoding="utf-8")
        os.symlink(outside, self.root / "a.yml")
        with self.assertRaises(project_report.GitHubError):
            project_report.load_projects(self.root)
        os.unlink(self.root / "a.yml")
        os.mkfifo(self.root / "b.yml")
        result = _run_py(
            "import sys; sys.path.insert(0, '.')\n"
            "from pathlib import Path\n"
            "from scripts import project_report\n"
            "try:\n"
            "    project_report.load_projects(Path(sys.argv[1]))\n"
            "    print('NOERROR')\n"
            "except project_report.GitHubError as exc:\n"
            "    print('GitHubError', exc)\n",
            str(self.root),
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("GitHubError", result.stdout)

    def test_bad_yaml_and_huge_founding_are_domain_safe(self) -> None:
        from scripts import project_report

        (self.root / "a.yml").write_text("repo: o/r\nx: " + "9" * 5000 + "\n")
        with self.assertRaises(project_report.GitHubError):
            project_report.load_projects(self.root)
        (self.root / "a.yml").write_text(
            "repo: o/r\nx: " + "[" * 2000 + "]" * 2000 + "\n"
        )
        with self.assertRaises(project_report.GitHubError):
            project_report.load_projects(self.root)
        (self.root / "a.yml").write_text(
            "repo: o/r\nfounding_issue: 99999999999999999999\n"
        )
        projects = project_report.load_projects(self.root)
        self.assertEqual(projects[0]["founding_issue"], 0)

    def test_lstat_oserror_is_github_error(self) -> None:
        # Гонка исчезновения файла: os.lstat кидает FileNotFoundError/OSError,
        # наружу обязан уйти GitHubError (не сырой OSError).
        from scripts import project_report

        (self.root / "a.yml").write_text("repo: o/r\n", encoding="utf-8")
        with mock.patch(
            "scripts.project_report.os.lstat",
            side_effect=FileNotFoundError("gone"),
        ):
            with self.assertRaises(project_report.GitHubError):
                project_report.load_projects(self.root)

    def test_huge_int_string_fields_are_github_error(self) -> None:
        # str(int) > 4300 цифр кидает ValueError в Python 3.11+; поля
        # alias/repo/branch/url не должны пропускать его мимо GitHubError.
        from scripts import project_report

        huge = "0x" + "f" * 5000  # YAML int с 20000 hex-цифр (int, не str)
        for field in ("alias", "repo", "branch"):
            with self.subTest(field=field):
                text = f"repo: o/r\n{field}: {huge}\n"
                if field == "repo":
                    text = f"repo: {huge}\n"
                (self.root / "a.yml").write_text(text, encoding="utf-8")
                with self.assertRaises(project_report.GitHubError):
                    project_report.load_projects(self.root)
        (self.root / "a.yml").write_text(
            f"repo: o/r\ndeployment:\n  url: {huge}\n", encoding="utf-8"
        )
        with self.assertRaises(project_report.GitHubError):
            project_report.load_projects(self.root)
        # Контроль: нормальный манифест по-прежнему читается.
        (self.root / "a.yml").write_text(
            "repo: o/r\nalias: a\nbranch: b\ndeployment:\n  url: https://x\n",
            encoding="utf-8",
        )
        projects = project_report.load_projects(self.root)
        self.assertEqual(projects[0]["alias"], "a")
        self.assertEqual(projects[0]["branch"], "b")
        self.assertEqual(projects[0]["url"], "https://x")


class ChronicleMalformedFactsTest(unittest.TestCase):
    def _site(self, facts: dict) -> str:
        from scripts import chronicle

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "2026-12").mkdir()
            text = (
                f"# x\n\n{chronicle.DAY_MARKER}\n\n```json\n"
                f"{json.dumps(facts)}\n```\n"
            )
            (root / "2026-12" / "2026-12-01.md").write_text(text, encoding="utf-8")
            return chronicle.render_site(chronicle.collect_days(root))

    def test_bad_founding_and_missing_numbers_do_not_crash(self) -> None:
        facts = {
            "version": 2,
            "date": "2026-12-01",
            "issue_repo": "o/r",
            "diary_issue": 0,
            "repos": [{
                "alias": "x",
                "repo": "o/r",
                "founding_issue": "abc",
                "tasks": [{"number": 1, "title": "t", "done": "abc"}],
                "failures": [{"title": "no-number"}],
                "verdicts": [{"issue_url": "https://github.com/o/r/issues/1"}],
            }],
        }
        html = self._site(facts)
        self.assertIn("Хроника harness", html)


class ActorGateRemainingWorkflowsTest(unittest.TestCase):
    CASES = {
        "chronicle.yml": ("chronicle", True),
        "issue-watch.yml": ("issue-watch", True),
        "unconfirmed.yml": ("unconfirmed", True),
        "unconfirmed-review.yml": ("unconfirmed-review", True),
        "health.yml": ("health", True),
        "verify-pr.yml": ("prepare", False),
    }

    def test_gate_after_checkout_before_tokens(self) -> None:
        for name, (job, conditional) in self.CASES.items():
            with self.subTest(workflow=name):
                doc = yaml.safe_load(
                    (WF_DIR / name).read_text(encoding="utf-8")
                )
                steps = doc["jobs"][job]["steps"]
                gates = [s for s in steps if s.get("name") == "Actor gate"]
                self.assertEqual(len(gates), 1, name)
                gate = gates[0]
                self.assertEqual(gate.get("run"), "python3 scripts/actor_gate.py")
                if conditional:
                    self.assertEqual(
                        gate.get("if"),
                        "github.event_name == 'workflow_dispatch' "
                        "|| github.run_attempt > 1",
                    )
                else:
                    self.assertNotIn("if", gate)
                gate_idx = steps.index(gate)
                self.assertGreater(gate_idx, 0)
                self.assertTrue(
                    str(steps[gate_idx - 1].get("uses", "")).startswith(
                        "actions/checkout@"
                    )
                )
                for idx, step in enumerate(steps):
                    if str(step.get("uses", "")).startswith(
                        "actions/create-github-app-token"
                    ):
                        self.assertLess(gate_idx, idx, name)
                    if "pip install" in str(step.get("run") or ""):
                        self.assertLess(gate_idx, idx, name)
                text = str(gate.get("env")) + str(gate.get("run"))
                self.assertNotIn("${{ inputs.", text)
                self.assertNotIn("secrets.", text)

    def test_verify_pr_report_job_is_gated_before_status_token(self) -> None:
        # Defense-in-depth: report (always()) не минтит status-токен, если
        # prepare отклонён actor-гейтом; гейт стоит после checkout и до
        # pip install/status-token.
        doc = yaml.safe_load(
            (WF_DIR / "verify-pr.yml").read_text(encoding="utf-8")
        )
        steps = doc["jobs"]["report"]["steps"]
        gates = [s for s in steps if s.get("name") == "Actor gate"]
        self.assertEqual(len(gates), 1)
        gate_idx = steps.index(gates[0])
        self.assertGreater(gate_idx, 0)
        self.assertTrue(
            str(steps[gate_idx - 1].get("uses", "")).startswith("actions/checkout@")
        )
        for idx, step in enumerate(steps):
            if str(step.get("uses", "")).startswith(
                "actions/create-github-app-token"
            ):
                self.assertLess(gate_idx, idx)
            if "pip install" in str(step.get("run") or ""):
                self.assertLess(gate_idx, idx)


if __name__ == "__main__":
    unittest.main()
