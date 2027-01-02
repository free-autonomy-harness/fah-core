"""Тесты reconcile застрявших confirmed-issue и fail-closed confirm.

Живой баг fah-core#395: PR был смержен, но self_check старой версии вернул
reproduced=True на state=closed -> issue подтвердили (confirmed +
harness:task), dispatch упал (harness:failed), issue осталось open и
issue_watcher его воскрешал. Покрываем:
  * plan_confirmed_drop (unconfirmed_triage): confirmed+merged -> drop без
    redispatch, снять confirmed/harness:task, поставить dropped; иначе noop;
  * wiring self_check: state=closed + merged=true/merged_at -> reproduced
    False (PR_MERGE_MERGED); merged=false/нет merged -> None + keep
    (никогда reproduced=True для не-open PR); open+failing -> True;
  * reviewer: confirmed+merged reconcile -> drop/closed без вызова панели;
    повторный прогон -> noop (идемпотентно); confirmed+closed_unmerged ->
    noop без мутаций; авто-проход берёт только confirmed+failed;
  * панель не может подтвердить issue при reproduced=None (fail-closed).
"""
from __future__ import annotations

import io
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
for _path in (str(ROOT), str(TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from scripts import unconfirmed_review as ur  # noqa: E402
from scripts import unconfirmed_triage as ut  # noqa: E402
from scripts import unconfirmed_wiring as uw  # noqa: E402
from scripts.unconfirmed_issue import build_marker  # noqa: E402
import test_unconfirmed_review as base  # noqa: E402
from test_unconfirmed_wiring import config as wiring_config  # noqa: E402

CORE = base.CORE
PR_REPO = base.PR_REPO
HEAD = base.HEAD


def issue_state(*labels: str, state: str = "open", error_class: str = "infra") -> dict:
    return {
        "labels": list(labels),
        "state": state,
        "error_class": error_class,
    }


# ---------------------------------------------------------------- triage
class PlanConfirmedDropTest(unittest.TestCase):
    def test_confirmed_merged_drops_without_redispatch(self) -> None:
        plan = ut.plan_confirmed_drop(
            issue_state("confirmed", "harness:task", "harness:failed"),
            {"pr_merge_state": ut.PR_MERGE_MERGED, "evidence": "PR merged"},
        )
        self.assertEqual(plan.action, "drop")
        self.assertTrue(plan.close)
        self.assertEqual(plan.close_reason, ut.DROP_CLOSE_REASON)
        self.assertEqual(plan.add_labels, (ut.DROPPED_LABEL,))
        self.assertEqual(plan.remove_labels, ("confirmed", "harness:task"))
        self.assertFalse(plan.redispatch)
        self.assertTrue(plan.mutates)

    def test_confirmed_without_merged_is_noop(self) -> None:
        for verify in (
            {},
            {"pr_merge_state": ut.PR_MERGE_CLOSED_UNMERGED},
            {"pr_merge_state": ut.PR_MERGE_CLOSED_UNKNOWN},
            {"pr_merge_state": ut.PR_MERGE_INCONSISTENT},
            {"pr_merge_state": "bogus"},
            {"reproduced": True, "has_merge_access": True},
            None,
        ):
            with self.subTest(verify=verify):
                plan = ut.plan_confirmed_drop(
                    issue_state("confirmed", "harness:failed"), verify
                )
                self.assertEqual(plan.action, "noop")
                self.assertFalse(plan.mutates)
                self.assertFalse(plan.close)

    def test_other_labels_and_states_are_noop(self) -> None:
        cases = (
            issue_state("harness:task"),
            issue_state("unconfirmed", "confirmed"),
            issue_state("confirmed", ut.DROPPED_LABEL),
            issue_state("confirmed", state="closed"),
            issue_state("confirmed", error_class="content"),
            issue_state("confirmed", error_class="owner"),
        )
        for state in cases:
            with self.subTest(state=state):
                plan = ut.plan_confirmed_drop(
                    state, {"pr_merge_state": ut.PR_MERGE_MERGED}
                )
                self.assertEqual(plan.action, "noop")
                self.assertFalse(plan.mutates)

    def test_garbage_state_is_noop(self) -> None:
        for garbage in (None, "confirmed", 42, {"labels": 5}):
            with self.subTest(garbage=garbage):
                plan = ut.plan_confirmed_drop(
                    garbage, {"pr_merge_state": ut.PR_MERGE_MERGED}
                )
                self.assertEqual(plan.action, "noop")
                self.assertFalse(plan.mutates)

    def test_idempotent_after_drop(self) -> None:
        before = issue_state("confirmed", "harness:task", "harness:failed")
        plan = ut.plan_confirmed_drop(
            before, {"pr_merge_state": ut.PR_MERGE_MERGED}
        )
        self.assertEqual(plan.action, "drop")
        after_labels = [
            label
            for label in before["labels"]
            if label not in plan.remove_labels
        ] + list(plan.add_labels)
        after = issue_state(*after_labels, state="closed")
        second = ut.plan_confirmed_drop(
            after, {"pr_merge_state": ut.PR_MERGE_MERGED}
        )
        self.assertEqual(second.action, "noop")
        self.assertFalse(second.mutates)


# ---------------------------------------------------------------- wiring
class ClosedPrSelfCheckTest(unittest.TestCase):
    def marker(self):
        return uw.parse_marker(build_marker(f"{PR_REPO}#42", HEAD, "infra"))

    def check(self, pr: dict):
        api = base.FakeAPI(pulls={"42": pr})
        return uw.self_check(api, wiring_config(), self.marker())

    def test_closed_merged_true_is_drop_eligible(self) -> None:
        pr = base.healthy_pull()
        pr["state"] = "closed"
        pr["merged"] = True
        pr["merged_at"] = "2026-12-22T10:00:00Z"
        verify = self.check(pr)
        self.assertIs(verify["reproduced"], False)
        self.assertEqual(verify["pr_merge_state"], ut.PR_MERGE_MERGED)

    def test_closed_merged_false_is_keep(self) -> None:
        pr = base.healthy_pull()
        pr["state"] = "closed"
        pr["merged"] = False
        pr["merged_at"] = None
        verify = self.check(pr)
        self.assertIsNone(verify["reproduced"])
        self.assertEqual(verify["pr_merge_state"], ut.PR_MERGE_CLOSED_UNMERGED)

    def test_closed_merged_missing_is_keep(self) -> None:
        pr = base.healthy_pull()
        pr["state"] = "closed"
        pr.pop("merged", None)
        pr.pop("merged_at", None)
        verify = self.check(pr)
        self.assertIsNone(verify["reproduced"])
        self.assertEqual(verify["pr_merge_state"], ut.PR_MERGE_CLOSED_UNKNOWN)

    def test_non_open_never_reproduced_true(self) -> None:
        for state in ("closed", "", "merged", "unknown"):
            for merged in (True, False, None, "yes"):
                pr = base.healthy_pull()
                pr["state"] = state
                if merged is None:
                    pr.pop("merged", None)
                else:
                    pr["merged"] = merged
                with self.subTest(state=state, merged=merged):
                    verify = self.check(pr)
                    self.assertIsNot(verify["reproduced"], True)
                    self.assertIn("pr_merge_state", verify)

    def test_open_failing_is_reproduced_true(self) -> None:
        verify = self.check(base.failing_pull())
        self.assertIs(verify["reproduced"], True)
        self.assertNotIn("pr_merge_state", verify)


# ---------------------------------------------------------------- reviewer
def confirmed_issue(*extra_labels: str, state: str = "open") -> dict:
    labels = ("confirmed", "harness:task", "harness:failed", *extra_labels)
    return base.make_issue(labels=labels, state=state)


class LabelFakeAPI(base.FakeAPI):
    """FakeAPI с фильтрацией list_issues по лейблу/state, как GitHub."""

    def list_issues(self, repo, **kwargs):
        self.list_calls.append((repo, dict(kwargs)))
        if self.list_error is not None:
            raise self.list_error
        label = kwargs.get("labels")
        want_state = kwargs.get("state")
        out = []
        for issue in self.issues:
            names = {
                (item.get("name") if isinstance(item, dict) else item)
                for item in issue.get("labels") or []
            }
            if label and label not in names:
                continue
            if want_state and want_state != "all":
                if str(issue.get("state") or "open") != want_state:
                    continue
            if kwargs.get("state") == "open" and issue.get("state") == "closed":
                continue
            out.append(issue)
        return out


class ConfirmedReconcileTest(unittest.TestCase):
    def run_review(self, api, cfg, panel, issue_numbers=None):
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(
            ur, "_post_chat", side_effect=panel
        ), redirect_stdout(out), redirect_stderr(err):
            report = ur.run_cycle(api, CORE, cfg, issue_numbers=issue_numbers)
        return report, out.getvalue(), err.getvalue()

    def test_confirmed_merged_is_dropped_without_panel(self) -> None:
        issue = confirmed_issue()
        api = LabelFakeAPI(issues=[issue], pulls={"42": base.merged_pull()})
        cfg = base.config()
        panel = base.FakePanel(cfg, candidate_replies=[base.verdict_json("confirm")])
        report, _out, _err = self.run_review(api, cfg, panel)
        self.assertEqual(panel.calls, [], "reconcile не зовёт LLM-панель")
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(len(report.outcomes), 1)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.action, "drop")
        self.assertTrue(outcome.mutated)
        self.assertFalse(outcome.redispatched)
        self.assertEqual(api.dispatch_posts(), [])
        labels = {item["name"] for item in issue["labels"]}
        self.assertNotIn("confirmed", labels)
        self.assertNotIn("harness:task", labels)
        self.assertIn("harness:unconfirmed-dropped", labels)
        self.assertEqual(issue["state"], "closed")
        self.assertEqual(issue.get("state_reason"), "not_planned")
        self.assertEqual(len(api.comments_added), 1)
        self.assertEqual(len(api.updates), 2)  # labels + close

    def test_confirmed_merged_second_run_is_noop(self) -> None:
        issue = confirmed_issue()
        api = LabelFakeAPI(issues=[issue], pulls={"42": base.merged_pull()})
        cfg = base.config()
        panel = base.FakePanel(cfg, candidate_replies=[base.verdict_json("confirm")])
        first, _o, _e = self.run_review(api, cfg, panel)
        self.assertEqual(first.outcomes[0].action, "drop")
        mutations = list(api.all_mutations())
        gets = len(api.get_paths)
        second, _o, _e = self.run_review(api, cfg, panel)
        # После drop issue закрыт и без confirmed -> в выборку не попадает.
        self.assertTrue(all(o.action == "noop" for o in second.outcomes))
        self.assertEqual(api.all_mutations(), mutations)
        self.assertEqual(len(api.get_paths), gets, "noop до self_check/LLM")
        self.assertEqual(panel.calls, [])

    def test_confirmed_closed_unmerged_is_noop(self) -> None:
        issue = confirmed_issue()
        api = LabelFakeAPI(issues=[issue], pulls={"42": base.closed_unmerged_pull()})
        cfg = base.config()
        panel = base.FakePanel(cfg, candidate_replies=[base.verdict_json("confirm")])
        report, _o, _e = self.run_review(api, cfg, panel)
        self.assertEqual(report.outcomes[0].action, "noop")
        api.assert_no_mutations(self)
        self.assertEqual(issue["state"], "open")
        self.assertEqual(panel.calls, [])

    def test_confirmed_merged_pr_read_error_noop(self) -> None:
        from scripts.common import GitHubError

        issue = confirmed_issue()
        api = LabelFakeAPI(
            issues=[issue], pulls={"42": GitHubError(500, "boom", "url")}
        )
        cfg = base.config()
        panel = base.FakePanel(cfg, candidate_replies=[base.verdict_json("confirm")])
        report, _o, _e = self.run_review(api, cfg, panel)
        self.assertEqual(report.outcomes[0].action, "keep")
        api.assert_no_mutations(self)

    def test_auto_scan_skips_confirmed_without_failed(self) -> None:
        active = base.make_issue(labels=("confirmed", "harness:task"))
        api = LabelFakeAPI(issues=[active], pulls={"42": base.merged_pull()})
        cfg = base.config()
        panel = base.FakePanel(cfg, candidate_replies=[base.verdict_json("confirm")])
        report, _o, _e = self.run_review(api, cfg, panel)
        self.assertEqual(report.outcomes, [])
        api.assert_no_mutations(self)
        self.assertEqual(api.get_paths, [])

    def test_explicit_issue_number_reconciles_confirmed(self) -> None:
        issue = base.make_issue(
            number=10, labels=("confirmed", "harness:task", "harness:failed")
        )
        api = LabelFakeAPI(issues=[issue], pulls={"42": base.merged_pull()})
        cfg = base.config()
        panel = base.FakePanel(cfg, candidate_replies=[base.verdict_json("confirm")])
        report, _o, _e = self.run_review(api, cfg, panel, issue_numbers=[10])
        self.assertEqual(report.outcomes[0].action, "drop")
        self.assertEqual(issue["state"], "closed")
        self.assertEqual(panel.calls, [])

    def test_panel_confirm_blocked_when_self_check_incomplete(self) -> None:
        # Открытый PR с неизвестным mergeable: self_check reproduced=None.
        # Панель не может подтвердить сбой по неполным данным -> keep.
        pr = base.healthy_pull()
        pr["mergeable"] = None
        pr["mergeable_state"] = "unknown"
        api = LabelFakeAPI(issues=[base.make_issue()], pulls={"42": pr})
        cfg = base.config()
        panel = base.FakePanel(
            cfg,
            candidate_replies=[base.verdict_json("confirm"), base.verdict_json("confirm")],
            assembler_reply=base.verdict_json("confirm", "looks broken"),
        )
        report, _o, _e = self.run_review(api, cfg, panel)
        self.assertEqual(report.outcomes[0].action, "keep")
        api.assert_no_mutations(self)


if __name__ == "__main__":
    unittest.main()
