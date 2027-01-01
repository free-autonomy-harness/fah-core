"""Тесты deploy wake (push [main]) в .github/workflows/unconfirmed-review.yml.

Контракт deploy wake/бэкфилла: пуш в main, меняющий файлы ревьюера
(сам workflow, scripts/unconfirmed_review.py и промпты scripts/prompts/**,
из которых панель читает системные промпты по fah.config.yml), будит
ревьюера для уже открытых unconfirmed issue, созданных до появления
событийных триггеров. ISSUE_NUMBER для push пуст -> полный скан; job guard
дополнительно требует main (defense in depth к branches: [main]); actor-gate
не меняется (push в main делает бот/мержер, как у schedule). Все прежние
входы (issues:labeled, repository_dispatch, schedule, workflow_dispatch),
права, concurrency и секреты не тронуты.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WF = ROOT / ".github" / "workflows" / "unconfirmed-review.yml"
CONFIG = ROOT / "fah.config.yml"

# Файлы ревьюера, чей пуш в main обязан будить ревьюера.
REVIEWER_PATHS = (
    ".github/workflows/unconfirmed-review.yml",
    "scripts/unconfirmed_review.py",
    "scripts/prompts/**",
)


def _path_matches(pattern: str, path: str) -> bool:
    """Мини-проверка GitHub paths-фильтра: `dir/**` = всё под dir/."""
    if pattern.endswith("/**"):
        prefix = pattern[: -len("/**")]
        return path == prefix or path.startswith(prefix + "/")
    if pattern.endswith("/*"):
        prefix = pattern[: -len("/*")]
        return path == prefix or (
            path.startswith(prefix + "/") and "/" not in path[len(prefix) + 1 :]
        )
    return pattern == path


class DeployWakeWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = WF.read_text(encoding="utf-8")
        self.doc = yaml.safe_load(self.text)
        self.on = self.doc.get("on", self.doc.get(True, {}))
        self.job = self.doc["jobs"]["unconfirmed-review"]

    def _panel_step(self) -> dict:
        runs = [
            s
            for s in self.job["steps"]
            if "scripts/unconfirmed_review.py" in (s.get("run") or "")
        ]
        self.assertEqual(len(runs), 1)
        return runs[0]

    def test_yaml_strict_valid(self) -> None:
        from scripts.check_config import check_workflow_yaml

        check_workflow_yaml(self.text)

    def test_push_trigger_present_with_main_branch_and_reviewer_paths(self) -> None:
        self.assertIn("push", self.on)
        push = self.on["push"]
        self.assertEqual(push.get("branches"), ["main"])
        self.assertEqual(tuple(push.get("paths") or ()), REVIEWER_PATHS)
        # paths-фильтр не расширен на чужие файлы (шум/лишние прогоны).
        for foreign in (
            "scripts/dispatch.py",
            "scripts/common.py",
            "scripts/unconfirmed_issue.py",
            "fah.config.yml",
            "README.md",
        ):
            self.assertFalse(
                any(_path_matches(p, foreign) for p in push["paths"]),
                f"{foreign} не должен матчиться paths deploy wake",
            )
        # pull_request-триггеры по-прежнему запрещены.
        self.assertNotIn("pull_request", self.on)
        self.assertNotIn("pull_request_target", self.on)
        self.assertNotIn("workflow_run", self.on)

    def test_push_paths_cover_panel_prompts_from_config(self) -> None:
        # Промпты панели читаются из scripts/prompts/** (пути в fah.config.yml):
        # их правка меняет поведение панели, поэтому paths обязан их покрывать.
        cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
        review = cfg["unconfirmed"]["review"]
        prompt_paths = [
            str(review["prompt_path"]),
            str(review["assembler_prompt_path"]),
        ]
        self.assertEqual(len(prompt_paths), 2)
        for rel in prompt_paths:
            self.assertTrue((ROOT / rel).is_file(), rel)
            self.assertTrue(rel.startswith("scripts/prompts/"), rel)
            self.assertTrue(
                any(_path_matches(p, rel) for p in self.on["push"]["paths"]),
                f"{rel} не покрыт paths deploy wake",
            )

    def test_job_guard_requires_main_for_push(self) -> None:
        condition = " ".join(str(self.job.get("if") or "").split())
        # Defense in depth: push-job выполняется только на main (в дополнение
        # к branches: [main] у триггера).
        self.assertIn(
            "(github.event_name != 'push' || github.ref == 'refs/heads/main')",
            condition,
        )
        # Прежние guard'ы сохранены без изменений.
        self.assertIn(
            "github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/main'",
            condition,
        )
        self.assertIn(
            "(github.event_name != 'issues' || github.event.label.name == 'unconfirmed')",
            condition,
        )

    def test_issue_number_expression_is_empty_for_push(self) -> None:
        expr = self._panel_step()["env"]["ISSUE_NUMBER"]
        # Выражение не изменено: только workflow_dispatch и issues дают номер.
        self.assertEqual(
            expr,
            "${{ (github.event_name == 'workflow_dispatch' && inputs.issue_number)"
            " || (github.event_name == 'issues' && github.event.issue.number)"
            " || '' }}",
        )
        self.assertTrue(expr.endswith("|| '' }}"))
        # push нигде не участвует в выражении: обе ветки для event_name=push
        # ложны -> пустая строка -> полный скан.
        self.assertNotIn("'push'", expr)
        self.assertNotIn("github.event.ref", expr)
        self.assertNotIn("github.event.head_commit", expr)
        self.assertNotIn("github.ref", expr)
        event_clauses = [
            part.split("github.event_name", 1)[1].strip()
            for part in expr.split("||")
            if "github.event_name" in part
        ]
        self.assertEqual(len(event_clauses), 2)
        self.assertTrue(event_clauses[0].startswith("== 'workflow_dispatch'"))
        self.assertTrue(event_clauses[1].startswith("== 'issues'"))
        # Ручной вход и номер issue из события issues идут в прежнем порядке.
        self.assertLess(
            expr.index("inputs.issue_number"),
            expr.index("github.event.issue.number"),
        )
        # В run нет прямой интерполяции выражений, digits-валидация на месте.
        run = self._panel_step()["run"]
        self.assertNotIn("${{", run)
        self.assertIn("^[0-9]+$", run)
        self.assertIn("--issue", run)

    def test_push_event_calls_plain_script_full_scan(self) -> None:
        # При ISSUE_NUMBER='' (как для push) run-шаг вызывает скрипт без --issue,
        # т.е. полный скан всех открытых unconfirmed.
        script = self._panel_step()["run"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = root / "bin"
            bindir.mkdir()
            args_log = root / "args.log"
            stub = bindir / "python"
            stub.write_text(
                "#!/usr/bin/env bash\n"
                f"printf '%s\\n' \"$*\" >> {str(args_log)!r}\n"
                "exit 0\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            proc = subprocess.run(
                ["bash", "-c", script],
                cwd=root,
                env={
                    **os.environ,
                    "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
                    "ISSUE_NUMBER": "",
                },
                capture_output=True,
                text=True,
            )
            logged = (
                args_log.read_text(encoding="utf-8").splitlines()
                if args_log.exists()
                else []
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(logged, ["scripts/unconfirmed_review.py"])

    def test_actor_gate_unchanged_for_push(self) -> None:
        gates = [s for s in self.job["steps"] if s.get("name") == "Actor gate"]
        self.assertEqual(len(gates), 1)
        # Как у schedule: push в main идёт от доверенного бота/мержера,
        # гейт только на ручной запуск/ре-ран.
        self.assertEqual(
            gates[0].get("if"),
            "github.event_name == 'workflow_dispatch' || github.run_attempt > 1",
        )
        self.assertEqual(gates[0].get("run"), "python3 scripts/actor_gate.py")

    def test_other_triggers_intact(self) -> None:
        self.assertEqual(
            set(self.on),
            {"push", "issues", "schedule", "workflow_dispatch", "repository_dispatch"},
        )
        self.assertEqual(self.on["issues"].get("types"), ["labeled"])
        self.assertEqual(
            self.on.get("schedule"), [{"cron": "17 */2 * * *"}]
        )
        self.assertEqual(
            self.on.get("repository_dispatch", {}).get("types"), ["unconfirmed-review"]
        )
        inputs = self.on["workflow_dispatch"]["inputs"]
        self.assertEqual(set(inputs), {"issue_number", "force_enable"})
        self.assertEqual(inputs["issue_number"].get("default"), "")
        self.assertIs(inputs["force_enable"].get("default"), False)

    def test_permissions_concurrency_and_secrets_unchanged(self) -> None:
        self.assertEqual(self.doc["permissions"], {"contents": "read"})
        self.assertEqual(
            self.job["permissions"], {"contents": "read", "issues": "write"}
        )
        self.assertEqual(self.doc["concurrency"]["group"], "core-unconfirmed-review")
        self.assertIs(self.doc["concurrency"]["cancel-in-progress"], False)
        env = self._panel_step()["env"]
        key_names = {k for k in env if k.startswith("NVIDIA_API_KEY")}
        self.assertEqual(
            key_names,
            {"NVIDIA_API_KEY"} | {f"NVIDIA_API_KEY_{i}" for i in range(1, 17)},
        )
        non_comment = "\n".join(
            line.split("#", 1)[0] for line in self.text.splitlines()
        )
        self.assertNotIn("toJSON(secrets)", non_comment)
        self.assertNotIn("secrets: inherit", non_comment)

    def test_force_enable_not_forced_for_push(self) -> None:
        expr = self._panel_step()["env"]["HARNESS_UNCONFIRMED_REVIEW_ENABLED"]
        self.assertTrue(
            expr.startswith(
                "${{ (github.event_name == 'workflow_dispatch' && inputs.force_enable)"
            ),
            expr,
        )
        self.assertTrue(expr.endswith("|| vars.HARNESS_UNCONFIRMED_REVIEW_ENABLED || '' }}"))
        self.assertNotIn("'push'", expr)

    def test_header_documents_deploy_push_backfill(self) -> None:
        header = self.text.split("on:", 1)[0]
        self.assertIn("push [main]", header)
        self.assertIn("deploy wake", header)
        self.assertIn("scripts/prompts/**", header)
        self.assertIn("scripts/unconfirmed_review.py", header)
        # Заголовок не приписывает push форсирование force_enable.
        normalized = " ".join(
            line.lstrip("# ").strip() for line in header.splitlines()
        )
        self.assertIn("Schedule, issues, push и", normalized)
        self.assertIn("repository_dispatch никогда не форсируют", normalized)


if __name__ == "__main__":
    unittest.main()
