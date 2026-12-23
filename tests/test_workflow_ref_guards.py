"""workflow_dispatch секретных job'ов пиннится к default branch (аудит 2026-12-19).

``workflow_dispatch`` можно запустить с любой ветки, поэтому job'ы, которые
исполняют secrets/App-token, дополнительно гейтятся ref-guard'ом
``github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/main'``.

Левая часть условия намеренно не ограничивает остальные события: schedule,
workflow_run, issues и issue_comment запускаются с default branch, push — с
ref'а запушенной ветки, а pull_request — с merge-ref'а ``refs/pull/N/merge``
(не с default branch), поэтому их поведение не меняется.
"""
from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

GUARD = "github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/main'"
REF_MAIN = "github.ref == 'refs/heads/main'"
DISPATCH_PIN = "github.event_name == 'workflow_dispatch'"
EVENT_NAME = re.compile(r"github\.event_name\s*(==|!=)\s*'([^']+)'")

# workflow -> job, на котором исполняются secrets/App-token.
GUARDED = {
    "ab-batch.yml": "ab-batch",
    "ab-compare.yml": "compare",
    "app-check.yml": "check",
    "chronicle.yml": "chronicle",
    "daily.yml": "daily",
    "dispatch.yml": "dispatch",
    "harness-edit.yml": "harness-edit",
    "health.yml": "health",
    "issues-cleanup.yml": "cleanup",
    "publish.yml": "publish",
    "resume.yml": "resume",
    "scaffold.yml": "scaffold",
    "state.yml": "state",
    "target-register.yml": "register",
}

# Триггеры каждого workflow не должны меняться от добавления guard'а.
TRIGGERS = {
    "ab-batch.yml": {"workflow_dispatch"},
    "ab-compare.yml": {"workflow_dispatch"},
    "app-check.yml": {"workflow_dispatch"},
    "chronicle.yml": {"schedule", "workflow_dispatch", "workflow_run"},
    "daily.yml": {"schedule", "workflow_dispatch"},
    "dispatch.yml": {
        "schedule",
        "workflow_dispatch",
        "issues",
        "issue_comment",
        "repository_dispatch",
    },
    "harness-edit.yml": {"workflow_dispatch", "repository_dispatch"},
    "health.yml": {"workflow_dispatch", "schedule", "workflow_run"},
    "issues-cleanup.yml": {"workflow_dispatch", "schedule"},
    "publish.yml": {"workflow_dispatch"},
    "resume.yml": {"workflow_dispatch"},
    "scaffold.yml": {"workflow_dispatch"},
    "state.yml": {"workflow_dispatch"},
    "target-register.yml": {"workflow_dispatch", "pull_request", "push"},
}

# dispatch.yml сохраняет свою event-матрицу под guard'ом.
DISPATCH_OLD_CONDITION = (
    "((github.event_name != 'issues' && github.event_name != 'issue_comment')"
    " || (github.event_name == 'issues' && github.event.action == 'closed')"
    " || (github.event_name == 'issues' && github.event.action == 'opened')"
    " || (github.event_name == 'issues' && (github.event.label.name == 'harness:task'"
    " || github.event.label.name == 'harness:publish'"
    " || github.event.label.name == 'harness:continue'"
    " || startsWith(github.event.label.name, 'target:')))"
    " || (github.event_name == 'issue_comment'"
    " && github.event.comment.user.type != 'Bot'"
    " && github.event.sender.type != 'Bot'"
    " && github.event.comment.user.login != 'free-autonomy-harness-bot[bot]'"
    " && startsWith(github.event.comment.body, '/harness ')))"
)

# merge-failure обрабатывает отдельный job с собственными правами
# (issues: write только там), поэтому основной dispatch job его исключает.
DISPATCH_MERGE_FAILURE_EXCLUSION = (
    "!(github.event_name == 'repository_dispatch'"
    " && github.event.action == 'merge-failure')"
)


def load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def triggers(doc: dict) -> dict:
    # PyYAML 1.1 парсит ключ `on` как True.
    return doc.get("on", doc.get(True)) or {}


def job_if(doc: dict, job: str) -> str:
    return str(doc["jobs"][job].get("if") or "")


def normalized(expr: str) -> str:
    return " ".join(expr.split())


def workflow_files(directory: Path = WORKFLOWS) -> list[Path]:
    """Все workflow-файлы: GitHub принимает и *.yml, и *.yaml."""
    return sorted([*directory.glob("*.yml"), *directory.glob("*.yaml")])


def uses_secrets(job_doc: dict) -> bool:
    text = yaml.safe_dump(job_doc, sort_keys=False)
    return "create-github-app-token" in text or "secrets." in text


def pinned_off_dispatch(expr: str) -> bool:
    """if явно исключает dispatch или пинится к не-dispatch событию."""
    for op, event in EVENT_NAME.findall(expr):
        if op == "!=" and event == "workflow_dispatch":
            return True
        if op == "==" and event != "workflow_dispatch":
            return True
    return False


def dispatch_pin_without_escape(expr: str) -> bool:
    """Dispatch-пин в if безопасен только как конъюнкция с main-guard.

    ``||`` вместе с пином может вернуть dispatch в обход main-guard
    (``ref == main || event_name == 'workflow_dispatch'``), поэтому такой if
    отбраковывается целиком, а не разбирается подстрочно.
    """
    if DISPATCH_PIN not in expr:
        return True
    return "||" not in expr and REF_MAIN in expr


class WorkflowRefGuardTest(unittest.TestCase):
    def test_dispatch_only_workflows_have_exact_guard(self) -> None:
        for workflow, job in GUARDED.items():
            if workflow in ("dispatch.yml", "target-register.yml"):
                # dispatch сохраняет старую матрицу, target-register остаётся
                # dispatch-only: оба проверяются отдельными тестами ниже.
                continue
            with self.subTest(workflow=workflow, job=job):
                self.assertEqual(job_if(load(workflow), job), GUARD)

    def test_guard_sits_on_job_that_uses_secrets_or_app_token(self) -> None:
        for workflow, job in GUARDED.items():
            with self.subTest(workflow=workflow, job=job):
                self.assertTrue(
                    uses_secrets(load(workflow)["jobs"][job]),
                    f"{workflow}:{job} не исполняет secrets/App-token",
                )

    def test_triggers_are_not_narrowed(self) -> None:
        for workflow, expected in TRIGGERS.items():
            with self.subTest(workflow=workflow):
                self.assertEqual(set(triggers(load(workflow))), expected)

    def test_every_secret_job_in_dispatch_workflow_is_pinned(self) -> None:
        """Инвариант по всем workflow, а не по GUARDED: новый workflow или
        второй секрет-джоб в существующем тоже обязаны быть прикрыты."""
        checked = 0
        for path in workflow_files():
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(doc, dict) or "workflow_dispatch" not in triggers(doc):
                continue
            for job, job_doc in (doc.get("jobs") or {}).items():
                if not uses_secrets(job_doc):
                    continue
                checked += 1
                expr = normalized(job_if(doc, job))
                with self.subTest(workflow=path.name, job=job):
                    self.assertTrue(
                        (REF_MAIN in expr or pinned_off_dispatch(expr))
                        and dispatch_pin_without_escape(expr),
                        f"{path.name}:{job} исполняет secrets/App-token под "
                        f"workflow_dispatch без ref-гарда main или event-pin'а: {expr!r}",
                    )
        self.assertGreater(checked, 0, "скан не нашёл ни одного секрет-джоба")

    def test_workflow_files_scan_covers_yml_and_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.yml").write_text("", encoding="utf-8")
            (root / "b.yaml").write_text("", encoding="utf-8")
            (root / "c.txt").write_text("", encoding="utf-8")
            self.assertEqual(
                [path.name for path in workflow_files(root)], ["a.yml", "b.yaml"]
            )

    def test_dispatch_keeps_event_matrix_under_guard(self) -> None:
        actual = normalized(job_if(load("dispatch.yml"), "dispatch"))
        self.assertEqual(
            actual,
            normalized(
                f"({GUARD}) && {DISPATCH_OLD_CONDITION}"
                f" && {DISPATCH_MERGE_FAILURE_EXCLUSION}"
            ),
        )

    def test_target_register_only_dispatch_job_is_guarded(self) -> None:
        doc = load("target-register.yml")
        self.assertEqual(
            job_if(doc, "register"),
            "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'",
        )
        # pull_request/push-пути не ограничиваются main-гардом.
        self.assertNotIn(GUARD, job_if(doc, "cleanup"))
        self.assertEqual(job_if(doc, "reconcile"), "github.event_name == 'push'")


if __name__ == "__main__":
    unittest.main()
