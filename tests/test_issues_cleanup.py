"""Гигиена ишью (решение владельца 2026-12-08): харнес сам закрывает хлам.

Правила: A/B-эксперименты старше порога, упавшие без активности, сухие
прогоны; никогда не трогаются дневник и активные/continue ишью.
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from unittest import mock

from scripts import issues_cleanup  # noqa: E402
from scripts.common import GIVE_UP_LABEL  # noqa: E402

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def issue(
    number: int,
    labels: list[str],
    *,
    age_hours: float = 100.0,
    body: str = "",
    title: str = "",
) -> dict:
    stamp = (NOW - timedelta(hours=age_hours)).isoformat().replace("+00:00", "Z")
    return {
        "number": number,
        "title": title or f"issue {number}",
        "body": body,
        "updated_at": stamp,
        "created_at": stamp,
        "labels": [{"name": label} for label in labels],
    }


class PlanClosuresTest(unittest.TestCase):
    def test_unrun_pair_not_archived(self) -> None:
        """Непрогнанная A/B-пара (только backlog) не должна архивироваться."""
        it = issue(99, ["harness:backlog", "target:fain"],
                   body="held-out\n<!-- ab-pair:pair17 -->")
        plan = issues_cleanup.plan_closures([it], now=NOW, ab_age_hours=24,
                                            failed_age_days=3, dry_age_days=3)
        self.assertEqual(plan, [])

    def test_experiment_closed_after_age_with_archive_label(self) -> None:
        it = issue(28, ["harness:dry-run", "target:sandbox"],
                   body="задача\n<!-- ab-pair:pair4 -->\n<!-- harness-summary v1 -->")
        plan = issues_cleanup.plan_closures([it], now=NOW, ab_age_hours=24,
                                            failed_age_days=3, dry_age_days=3)
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0][0], 28)
        self.assertEqual(plan[0][2], "harness:archive")

    def test_experiment_younger_than_age_kept(self) -> None:
        it = issue(36, ["harness:backlog", "target:sandbox"], age_hours=2.0,
                   body="<!-- ab-pair:pair8 -->")
        plan = issues_cleanup.plan_closures([it], now=NOW, ab_age_hours=24,
                                            failed_age_days=3, dry_age_days=3)
        self.assertEqual(plan, [])

    def test_prepared_dry_run_without_summary_not_archived(self) -> None:
        # pair17+ получают dry-run/backlog при подготовке, ещё до agent run.
        it = issue(92, ["harness:dry-run", "harness:backlog", "target:fain"],
                   body="подготовка\n<!-- ab-pair:pair17 -->")
        plan = issues_cleanup.plan_closures([it], now=NOW, ab_age_hours=24,
                                            failed_age_days=3, dry_age_days=3)
        self.assertEqual(plan, [])

    def test_failed_closed_after_days(self) -> None:
        it = issue(17, ["harness:failed", "target:lab"], age_hours=96.0)
        plan = issues_cleanup.plan_closures([it], now=NOW, ab_age_hours=24,
                                            failed_age_days=3, dry_age_days=3)
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0][2], "harness:archive")

    def test_failed_fresh_kept(self) -> None:
        it = issue(35, ["harness:failed", "target:sandbox"], age_hours=5.0)
        plan = issues_cleanup.plan_closures([it], now=NOW, ab_age_hours=24,
                                            failed_age_days=3, dry_age_days=3)
        self.assertEqual(plan, [])

    def test_give_up_never_planned_for_closure(self) -> None:
        """#200 slice 1: терминальный give-up cleanup не закрывает ни по одному правилу."""
        issues = [
            issue(41, ["harness:failed", GIVE_UP_LABEL], age_hours=500.0),
            issue(42, ["harness:dry-run", GIVE_UP_LABEL], age_hours=500.0),
            issue(
                43,
                ["harness:dry-run", GIVE_UP_LABEL, "target:sandbox"],
                age_hours=500.0,
                body="<!-- ab-pair:pair9 -->\n<!-- harness-summary v1 -->",
            ),
        ]
        plan = issues_cleanup.plan_closures(issues, now=NOW, ab_age_hours=24,
                                            failed_age_days=3, dry_age_days=3)
        self.assertEqual(plan, [])

    def test_give_up_duplicate_and_autocreated_not_closed(self) -> None:
        body = "Target-репозиторий: o/fah-docs\n"
        old = issue(178, ["harness:task", "target:fah-docs"], title="[fah-docs] Bootstrap", body=body)
        dup = issue(179, ["harness:task", GIVE_UP_LABEL, "target:fah-docs"],
                    title="[fah-docs] Bootstrap", body=body, age_hours=1.0)
        created = issue(
            169,
            ["harness:autocreated", GIVE_UP_LABEL, "target:fah-docs"],
            title="Создать репо fah-docs",
        )
        bootstrap = issue(
            180,
            ["harness:task", "target:fah-docs"],
            title="[fah-docs] Bootstrap o/fah-docs: репозиторий к работе",
        )
        plan = issues_cleanup.plan_closures(
            [old, dup, created, bootstrap], now=NOW, ab_age_hours=24,
            failed_age_days=3, dry_age_days=3,
        )
        numbers = [p[0] for p in plan]
        self.assertNotIn(179, numbers)
        self.assertNotIn(169, numbers)

    def test_diary_and_active_never_touched(self) -> None:
        issues = [
            issue(15, ["harness-diary"], age_hours=500.0),
            issue(26, ["harness:task", "target:fain"], age_hours=500.0),
            issue(34, ["harness:continue", "target:sandbox"], age_hours=500.0),
        ]
        plan = issues_cleanup.plan_closures(issues, now=NOW, ab_age_hours=24,
                                            failed_age_days=3, dry_age_days=3)
        self.assertEqual(plan, [])

    def test_autocreated_issue_closes_when_live_bootstrap_exists(self) -> None:
        created = issue(
            169,
            ["harness:task", "harness:autocreated", "target:fah-docs"],
            title="Создать репо fah-docs",
        )
        bootstrap = issue(
            178,
            ["harness:task", "target:fah-docs"],
            title="[fah-docs] Bootstrap o/fah-docs: репозиторий к работе",
        )
        plan = issues_cleanup.plan_closures(
            [created, bootstrap], now=NOW, ab_age_hours=24,
            failed_age_days=3, dry_age_days=3,
        )
        self.assertEqual([p[0] for p in plan], [169])

    def test_autocreated_issue_kept_without_bootstrap(self) -> None:
        created = issue(
            169,
            ["harness:task", "harness:autocreated", "target:fah-docs"],
            title="Создать репо fah-docs",
        )
        plan = issues_cleanup.plan_closures(
            [created], now=NOW, ab_age_hours=24,
            failed_age_days=3, dry_age_days=3,
        )
        self.assertEqual(plan, [])

    def test_new_target_without_manifest_is_not_orphaned(self) -> None:
        # Репо существует, но register-PR ещё не merge: target absent from
        # core/targets/*.yml — cleanup НЕ имеет права закрывать реальную задачу.
        bootstrap = issue(
            178,
            ["harness:task", "target:fah-docs"],
            title="[fah-docs] Bootstrap o/fah-docs: репозиторий к работе",
        )
        plan = issues_cleanup.plan_closures(
            [bootstrap], now=NOW, ab_age_hours=24,
            failed_age_days=3, dry_age_days=3,
            existing_repos={"fain", "console", "core"},
        )
        self.assertEqual(plan, [])

    def test_dry_run_old_closed_continue_kept(self) -> None:
        dry = issue(22, ["harness:task", "harness:failed", "harness:dry-run"],
                    age_hours=100.0, body="<!-- ab-pair:pairN -->\n<!-- harness-summary v1 -->")
        cont = issue(23, ["harness:dry-run", "harness:continue"], age_hours=100.0)
        plan = issues_cleanup.plan_closures([dry, cont], now=NOW, ab_age_hours=24,
                                            failed_age_days=3, dry_age_days=3)
        self.assertEqual([p[0] for p in plan], [22])

    def test_exact_bootstrap_duplicate_closes_newer(self) -> None:
        body = "Target-репозиторий (код, PR, SPEC): o/fah-docs\n"
        old = issue(178, ["harness:task", "target:fah-docs"], title="[fah-docs] Bootstrap",
                    body=body)
        new = issue(179, ["harness:task", "target:fah-docs"], title="[fah-docs] Bootstrap",
                    body=body, age_hours=1.0)
        plan = issues_cleanup.plan_closures([old, new], now=NOW, ab_age_hours=24,
                                            failed_age_days=3, dry_age_days=3)
        self.assertEqual([p[0] for p in plan], [179])
        self.assertIn("#178", plan[0][1])

    def test_different_tasks_with_same_target_are_not_duplicates(self) -> None:
        body = "Target-репозиторий (код, PR, SPEC): o/fah-docs\n"
        old = issue(169, ["harness:task", "target:fah-docs"], title="Создать репо fah-docs",
                    body=body)
        boot = issue(178, ["harness:task", "target:fah-docs"], title="[fah-docs] Bootstrap",
                     body=body)
        plan = issues_cleanup.plan_closures([old, boot], now=NOW, ab_age_hours=24,
                                            failed_age_days=3, dry_age_days=3)
        self.assertEqual(plan, [])


class RunCleanupTest(unittest.TestCase):
    class FakeGH:
        def __init__(self, issues: list[dict]) -> None:
            self.issues = issues
            self.comments: list[tuple[str, dict]] = []
            self.labels: list[tuple[str, dict]] = []
            self.patches: list[tuple[str, dict]] = []

        def list_issues(self, repo: str, state: str = "open", limit: int = 100, **kwargs: Any):
            return self.issues

        def get_issue(self, repo: str, number: int):
            for it in self.issues:
                if int(it["number"]) == number:
                    return it
            raise AssertionError(f"unknown issue {number}")

        def post(self, path: str, data: dict):
            if path.endswith("/comments"):
                self.comments.append((path, data))
            elif path.endswith("/labels"):
                self.labels.append((path, data))

        def patch(self, path: str, data: dict):
            self.patches.append((path, data))

    def test_closes_with_comment_label_and_state(self) -> None:
        gh = self.FakeGH([
            issue(28, ["harness:dry-run", "target:sandbox"],
                  body="<!-- ab-pair:pair4 -->\n<!-- harness-summary v1 -->"),
        ])
        result = issues_cleanup.run_cleanup(
            gh, "o/core", now=NOW, ab_age_hours=24, failed_age_days=3,
            dry_age_days=3,
        )
        self.assertEqual(result["closed"], [28])
        self.assertIn("/repos/o/core/issues/28/comments", gh.comments[0][0])
        self.assertIn("Гигиена ишью", gh.comments[0][1]["body"])
        self.assertEqual(
            gh.labels[0][1], {"labels": ["harness:archive"]})
        self.assertEqual(gh.patches[-1], ("/repos/o/core/issues/28", {"state": "closed"}))

    def test_give_up_appearing_after_plan_is_not_closed(self) -> None:
        """Live re-check перед закрытием: give-up после плана побеждает."""
        gh = self.FakeGH([
            issue(17, ["harness:failed", "target:lab"], age_hours=96.0),
        ])
        with mock.patch.object(
            issues_cleanup, "live_issue_labels", return_value={GIVE_UP_LABEL}
        ):
            result = issues_cleanup.run_cleanup(
                gh, "o/core", now=NOW, ab_age_hours=24, failed_age_days=3,
                dry_age_days=3,
            )
        self.assertEqual(result["closed"], [])
        self.assertEqual(gh.patches, [])
        self.assertEqual(gh.comments, [])

    def test_live_read_failure_after_plan_is_fail_closed(self) -> None:
        gh = self.FakeGH([
            issue(17, ["harness:failed", "target:lab"], age_hours=96.0),
        ])
        with mock.patch.object(
            issues_cleanup, "live_issue_labels", side_effect=RuntimeError("down")
        ):
            result = issues_cleanup.run_cleanup(
                gh, "o/core", now=NOW, ab_age_hours=24, failed_age_days=3,
                dry_age_days=3,
            )
        self.assertEqual(result["closed"], [])
        self.assertEqual(gh.patches, [])

    def test_dry_run_does_not_change_anything(self) -> None:
        gh = self.FakeGH([
            issue(17, ["harness:failed", "target:lab"], age_hours=96.0),
        ])
        result = issues_cleanup.run_cleanup(
            gh, "o/core", now=NOW, ab_age_hours=24, failed_age_days=3,
            dry_age_days=3, dry_run=True,
        )
        self.assertEqual(result["closed"], [])
        self.assertEqual(gh.patches, [])
        self.assertEqual(gh.comments, [])


if __name__ == "__main__":
    unittest.main()
