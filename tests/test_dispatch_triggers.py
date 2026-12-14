"""Триггеры `core / dispatch`: закрытие активной задачи будит очередь.

Живой факт 2026-12-07: sandbox#24 закрылся в 14:51 (событие issues/closed
с лейблом done — job был skipped), а fain#25 ждал бы cron, который GitHub
реально откладывает на часы (последние schedule-запуски: 00:32, 08:59 при
cron */15). Слот должен освобождаться немедленно.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

WF = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "dispatch.yml"


class DispatchTriggersTest(unittest.TestCase):
    def setUp(self) -> None:
        self.doc = yaml.safe_load(WF.read_text(encoding="utf-8"))
        self.on = self.doc.get("on", self.doc.get(True, {}))
        self.job_if = str(self.doc["jobs"]["dispatch"]["if"])

    def test_issues_closed_is_a_trigger(self) -> None:
        issues = self.on["issues"]
        self.assertIn("closed", issues["types"])
        self.assertIn("labeled", issues["types"])

    def test_job_runs_on_closed_action(self) -> None:
        self.assertIn("github.event.action == 'closed'", self.job_if)

    def test_schedule_kept_as_fallback(self) -> None:
        # Даже ненадёжный cron остаётся страховкой на случай потери событий.
        self.assertTrue(self.on.get("schedule"))

    def test_opened_with_task_label_starts_dispatch(self) -> None:
        # Задача, созданная сразу с harness:task (форма/API), не должна ждать cron.
        self.assertIn("opened", self.on["issues"]["types"])
        self.assertIn("github.event.action == 'opened'", self.job_if)
        self.assertIn("contains(github.event.issue.labels.*.name, 'harness:task')", self.job_if)

    def test_backlog_label_starts_dispatch(self) -> None:
        # P4.8: саб-ишью тест-юзера получает harness:backlog -> promote_subissues
        # должен сработать сразу, а не со следующим cron/daily.
        self.assertIn("labeled", self.on["issues"]["types"])
        self.assertIn("github.event.label.name == 'harness:backlog'", self.job_if)

    def test_opened_with_backlog_label_starts_dispatch(self) -> None:
        # Саб-ишью может родиться сразу с harness:backlog (opened) — тот же запуск.
        self.assertIn(
            "contains(github.event.issue.labels.*.name, 'harness:backlog')",
            self.job_if,
        )

    def test_backlog_wake_is_one_shot(self) -> None:
        # Цикл не зацикливается: dispatch будит только labeled (unlabeled нет),
        # promote ставит harness:task -> следующий run, где promote для issue
        # с task уже no-op (test_dispatch_subissues). Новых backlog-событий
        # прогон не порождает: dispatch не навешивает harness:backlog.
        self.assertNotIn("unlabeled", self.on["issues"]["types"])
        self.assertIn("github.event.label.name == 'harness:task'", self.job_if)

    def test_label_triggers_are_known_queue_labels(self) -> None:
        # Полный набор label-триггеров: новый лейбл = осознанное решение
        # (и проверка на цикл), а не случайное зацикливание.
        self.assertEqual(
            set(re.findall(r"github\.event\.label\.name == '([^']+)'", self.job_if)),
            {"harness:task", "harness:publish", "harness:continue", "harness:backlog"},
        )

    def test_triage_has_nvidia_key(self) -> None:
        # LLM-triage живёт в core/dispatch: без env ключа он всегда fail-soft.
        step = next(
            s for s in self.doc["jobs"]["dispatch"]["steps"]
            if s.get("name") == "Dispatch oldest task"
        )
        self.assertEqual(
            step["env"]["NVIDIA_API_KEY"], "${{ secrets.NVIDIA_API_KEY }}"
        )


if __name__ == "__main__":
    unittest.main()
