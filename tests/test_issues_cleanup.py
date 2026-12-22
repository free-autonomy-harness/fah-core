"""Гигиена ишью (решение владельца 2026-12-08): харнес сам закрывает хлам.

Правила: A/B-эксперименты старше порога, упавшие без активности, сухие
прогоны; никогда не трогаются дневник и активные/continue ишью.
"""
from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import issues_cleanup  # noqa: E402
from scripts.common import GIVE_UP_LABEL, HarnessError  # noqa: E402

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


def plan(issues: list[dict], **kwargs: Any) -> list[tuple[int, str, str]]:
    params: dict[str, Any] = dict(
        now=NOW, ab_age_hours=24, failed_age_days=3, dry_age_days=3
    )
    params.update(kwargs)
    return issues_cleanup.plan_closures(issues, **params)


AB_RAN = "<!-- ab-pair:pair9 -->\n<!-- harness-summary v1 -->"


class PlanClosuresTest(unittest.TestCase):
    def test_unrun_pair_not_archived(self) -> None:
        """Непрогнанная A/B-пара (только backlog) не должна архивироваться."""
        it = issue(99, ["harness:backlog", "target:fain"],
                   body="held-out\n<!-- ab-pair:pair17 -->")
        self.assertEqual(plan([it]), [])

    def test_experiment_closed_after_age_with_archive_label(self) -> None:
        it = issue(28, ["harness:dry-run", "target:sandbox"],
                   body="задача\n<!-- ab-pair:pair4 -->\n<!-- harness-summary v1 -->")
        result = plan([it])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][0], 28)
        self.assertEqual(result[0][2], "harness:archive")

    def test_experiment_younger_than_age_kept(self) -> None:
        it = issue(36, ["harness:backlog", "target:sandbox"], age_hours=2.0,
                   body="<!-- ab-pair:pair8 -->")
        self.assertEqual(plan([it]), [])

    def test_experiment_with_keep_or_diary_not_archived(self) -> None:
        """Явный harness:keep/дневник сильнее возраста A/B-эксперимента."""
        for label in ("harness:keep", "harness-diary"):
            with self.subTest(label=label):
                it = issue(93, ["harness:dry-run", label, "target:sandbox"],
                           age_hours=500.0, body=AB_RAN)
                self.assertEqual(plan([it]), [])

    def test_prepared_dry_run_without_summary_not_archived(self) -> None:
        # pair17+ получают dry-run/backlog при подготовке, ещё до agent run.
        it = issue(92, ["harness:dry-run", "harness:backlog", "target:fain"],
                   body="подготовка\n<!-- ab-pair:pair17 -->")
        self.assertEqual(plan([it]), [])

    def test_failed_closed_after_days(self) -> None:
        it = issue(17, ["harness:failed", "target:lab"], age_hours=96.0)
        result = plan([it])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][2], "harness:archive")

    def test_failed_fresh_kept(self) -> None:
        it = issue(35, ["harness:failed", "target:sandbox"], age_hours=5.0)
        self.assertEqual(plan([it]), [])

    def test_failed_with_continue_kept(self) -> None:
        """continue = работа продолжается; failed нельзя закрывать."""
        it = issue(23, ["harness:failed", "harness:continue"], age_hours=999.0)
        self.assertEqual(plan([it]), [])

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
        self.assertEqual(plan(issues), [])

    def test_keep_and_active_labels_protect_from_failed_and_dry(self) -> None:
        for label in (
            "harness:keep",
            "harness:active",
            "harness:continue",
            "harness:blocked",
            "harness:needs-approval",
        ):
            with self.subTest(label=label):
                it = issue(50, ["harness:failed", "harness:dry-run", label],
                           age_hours=999.0)
                self.assertEqual(plan([it]), [])

    def test_duplicate_never_closes_keep_or_active_issue(self) -> None:
        body = "Target-репозиторий (код, PR, SPEC): o/fah-docs\n"
        canonical = issue(178, ["harness:task", "target:fah-docs"],
                          title="[fah-docs] Bootstrap", body=body)
        protected = [
            issue(179, ["harness:task", "harness:active", "target:fah-docs"],
                  title="[fah-docs] Bootstrap", body=body, age_hours=90),
            issue(180, ["harness:task", "harness:keep", "target:fah-docs"],
                  title="[fah-docs] Bootstrap", body=body, age_hours=80),
            issue(181, ["harness:task", "harness:blocked", "target:fah-docs"],
                  title="[fah-docs] Bootstrap", body=body, age_hours=70),
            issue(182, ["harness:task", "harness:needs-approval", "target:fah-docs"],
                  title="[fah-docs] Bootstrap", body=body, age_hours=60),
        ]
        self.assertEqual(plan([canonical, *protected]), [])

    def test_exact_bootstrap_duplicate_still_closes_task_issue(self) -> None:
        body = "Target-репозиторий (код, PR, SPEC): o/fah-docs\n"
        old = issue(178, ["harness:task", "target:fah-docs"], title="[fah-docs] Bootstrap",
                    body=body)
        new = issue(179, ["harness:task", "target:fah-docs"], title="[fah-docs] Bootstrap",
                    body=body, age_hours=1.0)
        result = plan([old, new])
        self.assertEqual([p[0] for p in result], [179])
        self.assertIn("#178", result[0][1])

    def test_orphan_rule_does_not_fire_for_active_experiment(self) -> None:
        """active/continue/blocked/needs-approval сильнее orphan-правила."""
        for label in (
            "harness:active",
            "harness:continue",
            "harness:blocked",
            "harness:needs-approval",
        ):
            with self.subTest(label=label):
                it = issue(60, ["harness:dry-run", label, "target:gone"],
                           body=AB_RAN)
                self.assertEqual(plan([it], existing_repos={"fain"}), [])

    def test_orphan_experiment_closed_when_inactive(self) -> None:
        it = issue(61, ["harness:dry-run", "target:gone"],
                   body="<!-- ab-pair:pair9 -->")
        self.assertEqual([p[0] for p in plan([it], existing_repos={"fain"})], [61])

    def test_empty_existing_repos_disables_orphan_rule(self) -> None:
        # Пустой реестр target'ов = «неизвестно», а не «все репо удалены».
        it = issue(62, ["harness:dry-run", "target:gone"],
                   body="<!-- ab-pair:pair9 -->")
        self.assertEqual(plan([it], existing_repos=set()), [])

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
        result = plan([created, bootstrap])
        self.assertEqual([p[0] for p in result], [169])

    def test_autocreated_issue_kept_without_bootstrap(self) -> None:
        created = issue(
            169,
            ["harness:task", "harness:autocreated", "target:fah-docs"],
            title="Создать репо fah-docs",
        )
        self.assertEqual(plan([created]), [])

    def test_autocreated_active_or_keep_issue_not_closed(self) -> None:
        bootstrap = issue(
            178,
            ["harness:task", "target:fah-docs"],
            title="[fah-docs] Bootstrap o/fah-docs: репозиторий к работе",
        )
        for label in ("harness:active", "harness:keep", "harness:blocked"):
            with self.subTest(label=label):
                created = issue(
                    169,
                    ["harness:task", "harness:autocreated", "target:fah-docs", label],
                    title="Создать репо fah-docs",
                )
                self.assertEqual(plan([created, bootstrap]), [])

    def test_autocreated_done_respects_all_protected_labels(self) -> None:
        """Любой PROTECTED_LABEL сильнее autocreated-done: publish/дневник тоже."""
        bootstrap = issue(
            178,
            ["harness:task", "target:fah-docs"],
            title="[fah-docs] Bootstrap o/fah-docs: репозиторий к работе",
        )
        for label in sorted(issues_cleanup.PROTECTED_LABELS):
            with self.subTest(label=label):
                created = issue(
                    169,
                    ["harness:task", "harness:autocreated", "target:fah-docs", label],
                    title="Создать репо fah-docs",
                )
                self.assertEqual(plan([created, bootstrap]), [])

    def test_bootstrap_with_project_label_counts_as_live(self) -> None:
        created = issue(
            169,
            ["harness:task", "harness:autocreated", "target:fah-docs"],
            title="Создать репо fah-docs",
        )
        bootstrap = issue(
            178,
            ["harness:project", "target:fah-docs"],
            title="[fah-docs] Bootstrap o/fah-docs: репозиторий к работе",
        )
        self.assertEqual([p[0] for p in plan([created, bootstrap])], [169])

    def test_new_target_without_manifest_is_not_orphaned(self) -> None:
        # Репо существует, но register-PR ещё не merge: target absent from
        # core/targets/*.yml — cleanup НЕ имеет права закрывать реальную задачу.
        bootstrap = issue(
            178,
            ["harness:task", "target:fah-docs"],
            title="[fah-docs] Bootstrap o/fah-docs: репозиторий к работе",
        )
        self.assertEqual(plan([bootstrap], existing_repos={"fain", "console", "core"}), [])

    def test_dry_run_old_closed_continue_kept(self) -> None:
        dry = issue(22, ["harness:task", "harness:failed", "harness:dry-run"],
                    age_hours=100.0, body="<!-- ab-pair:pairN -->\n<!-- harness-summary v1 -->")
        cont = issue(23, ["harness:dry-run", "harness:continue"], age_hours=100.0)
        self.assertEqual([p[0] for p in plan([dry, cont])], [22])

    def test_different_tasks_with_same_target_are_not_duplicates(self) -> None:
        body = "Target-репозиторий (код, PR, SPEC): o/fah-docs\n"
        old = issue(169, ["harness:task", "target:fah-docs"], title="Создать репо fah-docs",
                    body=body)
        boot = issue(178, ["harness:task", "target:fah-docs"], title="[fah-docs] Bootstrap",
                     body=body)
        self.assertEqual(plan([old, boot]), [])

    def test_plan_has_each_issue_once(self) -> None:
        """Одна issue не должна попадать в план дважды (autocreated + дубль)."""
        body = "Target-репозиторий (код, PR, SPEC): o/fah-docs\n"
        twin = issue(169, ["harness:task", "harness:autocreated", "target:fah-docs"],
                     title="Создать репо fah-docs", body=body)
        created = issue(170, ["harness:task", "harness:autocreated", "target:fah-docs"],
                        title="Создать репо fah-docs", body=body, age_hours=90.0)
        bootstrap = issue(178, ["harness:task", "target:fah-docs"],
                          title="[fah-docs] Bootstrap o/fah-docs: репозиторий к работе")
        numbers = [p[0] for p in plan([twin, created, bootstrap])]
        self.assertEqual(sorted(numbers), [169, 170])
        self.assertEqual(len(numbers), len(set(numbers)))

    def test_negative_thresholds_rejected(self) -> None:
        for kwargs in (
            {"ab_age_hours": -1},
            {"failed_age_days": -1},
            {"dry_age_days": -1},
            {"ab_age_hours": float("nan")},
        ):
            with self.subTest(**kwargs):
                with self.assertRaises(ValueError):
                    plan([], **kwargs)

    def test_parked_publish_issue_is_never_archived(self) -> None:
        # Запаркованный publish ждёт Depends-on: resume_publish повторит
        # publish после выполнения зависимостей, закрывать его за давностью
        # нельзя (T45: harness:publish добавлен в KEEP_LABELS).
        parked_failed = issue(77, ["harness:publish", "harness:failed"],
                              age_hours=500.0)
        parked_dry = issue(78, ["harness:publish", "harness:dry-run"],
                           age_hours=500.0)
        plan = issues_cleanup.plan_closures(
            [parked_failed, parked_dry], now=NOW, ab_age_hours=24,
            failed_age_days=3, dry_age_days=3,
        )
        self.assertEqual(plan, [])

    def test_publish_label_is_kept(self) -> None:
        self.assertIn("harness:publish", issues_cleanup.KEEP_LABELS)


class RunCleanupTest(unittest.TestCase):
    class FakeGH:
        def __init__(
            self,
            issues: list[dict],
            *,
            states: dict[int, str] | None = None,
            errors: set[int] | None = None,
            fresh_labels: dict[int, list[str]] | None = None,
            comment_errors: set[int] | None = None,
        ) -> None:
            self.issues = issues
            self.states = states or {}
            self.errors = errors or set()
            self.fresh_labels = fresh_labels or {}
            self.comment_errors = comment_errors or set()
            self.comments: list[tuple[str, dict]] = []
            self.labels: list[tuple[str, dict]] = []
            self.patches: list[tuple[str, dict]] = []
            self.limits: list[Any] = []

        def list_issues(self, repo: str, state: str = "open", limit: int | str = 100,
                        **kwargs: Any):
            self.limits.append(limit)
            return self.issues

        def get(self, path: str):
            number = int(path.rsplit("/", 1)[-1])
            if number in self.errors:
                raise HarnessError(f"boom {number}")
            fresh: dict[str, Any] = {"number": number, "state": self.states.get(number, "open")}
            if number in self.fresh_labels:
                fresh["labels"] = [{"name": label} for label in self.fresh_labels[number]]
            return fresh

        def post(self, path: str, data: dict):
            if path.endswith("/comments"):
                number = int(path.rsplit("/", 2)[-2])
                if number in self.comment_errors:
                    raise HarnessError(f"comment boom {number}")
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
        self.assertEqual(
            gh.patches[-1],
            ("/repos/o/core/issues/28",
             {"state": "closed", "state_reason": "not_planned"}),
        )

    def test_lists_all_open_issues(self) -> None:
        gh = self.FakeGH([])
        issues_cleanup.run_cleanup(
            gh, "o/core", now=NOW, ab_age_hours=24, failed_age_days=3,
            dry_age_days=3, dry_run=True,
        )
        self.assertEqual(gh.limits, ["all"])

    def test_give_up_appearing_after_plan_is_not_closed(self) -> None:
        """Re-check перед закрытием: give-up после плана побеждает (терминал #200)."""
        gh = self.FakeGH(
            [issue(17, ["harness:failed", "target:lab"], age_hours=96.0)],
            fresh_labels={17: [GIVE_UP_LABEL]},
        )
        result = issues_cleanup.run_cleanup(
            gh, "o/core", now=NOW, ab_age_hours=24, failed_age_days=3,
            dry_age_days=3,
        )
        self.assertEqual(result["closed"], [])
        self.assertEqual(result["skipped"], [17])
        self.assertEqual(gh.patches, [])
        self.assertEqual(gh.comments, [])

    def test_live_read_failure_after_plan_is_fail_closed(self) -> None:
        """Ошибка re-check перед закрытием — fail-closed: закрытие пропускаем."""
        gh = self.FakeGH(
            [issue(17, ["harness:failed", "target:lab"], age_hours=96.0)],
            errors={17},
        )
        result = issues_cleanup.run_cleanup(
            gh, "o/core", now=NOW, ab_age_hours=24, failed_age_days=3,
            dry_age_days=3,
        )
        self.assertEqual(result["closed"], [])
        self.assertEqual(result["skipped"], [17])
        self.assertEqual(gh.patches, [])
        self.assertEqual(gh.comments, [])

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

    def test_rechecks_state_before_close(self) -> None:
        gh = self.FakeGH(
            [
                issue(17, ["harness:failed"], age_hours=96.0),
                issue(18, ["harness:failed"], age_hours=96.0),
                issue(19, ["harness:failed"], age_hours=96.0),
            ],
            states={17: "closed"},
            errors={19},
        )
        result = issues_cleanup.run_cleanup(
            gh, "o/core", now=NOW, ab_age_hours=24, failed_age_days=3,
            dry_age_days=3,
        )
        self.assertEqual(result["closed"], [18])
        self.assertEqual(result["skipped"], [17, 19])
        self.assertEqual([path for path, _ in gh.patches], ["/repos/o/core/issues/18"])

    def test_rechecks_keep_and_active_labels_before_close(self) -> None:
        """Ишью, помеченную в active work/KEEP после планирования, не закрываем."""
        gh = self.FakeGH(
            [issue(n, ["harness:failed"], age_hours=96.0) for n in (20, 21, 22, 23)],
            fresh_labels={
                20: ["harness:continue"],
                21: ["harness:keep"],
                # harness:task не блокирует: дубликаты task-ишью закрывать можно.
                22: ["harness:task"],
            },
        )
        result = issues_cleanup.run_cleanup(
            gh, "o/core", now=NOW, ab_age_hours=24, failed_age_days=3,
            dry_age_days=3,
        )
        self.assertEqual(result["closed"], [22, 23])
        self.assertEqual(result["skipped"], [20, 21])
        self.assertEqual(
            [path for path, _ in gh.patches],
            ["/repos/o/core/issues/22", "/repos/o/core/issues/23"],
        )
        self.assertNotIn("/repos/o/core/issues/20/comments", [p for p, _ in gh.comments])

    def test_comment_failure_does_not_abort_other_closures(self) -> None:
        gh = self.FakeGH(
            [issue(30, ["harness:failed"], age_hours=96.0),
             issue(31, ["harness:failed"], age_hours=96.0)],
            comment_errors={30},
        )
        result = issues_cleanup.run_cleanup(
            gh, "o/core", now=NOW, ab_age_hours=24, failed_age_days=3,
            dry_age_days=3,
        )
        self.assertEqual(result["closed"], [31])
        self.assertEqual(result["skipped"], [30])
        self.assertEqual([path for path, _ in gh.patches], ["/repos/o/core/issues/31"])

    def test_comment_text_matches_reason(self) -> None:
        gh = self.FakeGH([
            issue(17, ["harness:failed"], age_hours=96.0),
            issue(28, ["harness:dry-run"], body=AB_RAN),
        ])
        issues_cleanup.run_cleanup(
            gh, "o/core", now=NOW, ab_age_hours=24, failed_age_days=3,
            dry_age_days=3,
        )
        by_number = {path.rsplit("/", 2)[-2]: data["body"] for path, data in gh.comments}
        self.assertIn("/harness retry", by_number["17"])
        self.assertNotIn("A/B", by_number["17"])
        self.assertIn("A/B", by_number["28"])

    def test_empty_targets_registry_does_not_close_experiments(self) -> None:
        gh = self.FakeGH([
            issue(70, ["harness:dry-run", "target:gone"],
                  body="<!-- ab-pair:pair9 -->"),
        ])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            issues_cleanup, "ROOT", Path(tmp)
        ):
            result = issues_cleanup.run_cleanup(
                gh, "o/core", now=NOW, ab_age_hours=24, failed_age_days=3,
                dry_age_days=3,
            )
        self.assertEqual(result["closed"], [])
        self.assertEqual(gh.patches, [])

    def test_run_cleanup_rejects_negative_threshold(self) -> None:
        gh = self.FakeGH([])
        with self.assertRaises(ValueError):
            issues_cleanup.run_cleanup(
                gh, "o/core", now=NOW, ab_age_hours=24, failed_age_days=-1,
                dry_age_days=3,
            )
        self.assertEqual(gh.limits, [])

    def test_main_rejects_negative_threshold(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as caught:
                issues_cleanup.main(["--failed-age-days", "-1"])
        self.assertEqual(caught.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
