"""Тесты triage-переходов unconfirmed-issue (U4-U5): чистые функции без сети.

Проверяем решение confirm/drop/keep/escalate/noop и его приоритеты
(закрытый issue, owner-класс, отсутствие merge-доступа), взаимоисключающие
лейблы, детерминизм, маскирование evidence и мусорные входы без исключений.
U5: исполнимый план перехода (лейблы + not planned + аудит), идемпотентность,
fail-closed guard'ы (нет unconfirmed, уже confirmed/dropped, closed, чужой
лейбл), отсутствие мутаций для content/owner и отсутствие утечек секретов.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import unconfirmed_triage as ut  # noqa: E402

ENV_SECRET = "FAH_TEST_U4_TOKEN"
ENV_SECRET_VALUE = "supersecretvalue123"
TOKEN_PATTERN = "ghp_" + "A" * 30


def issue(*labels: str, state: str = "open", **extra) -> dict:
    payload = {"labels": list(labels), "state": state}
    payload.update(extra)
    return payload


def verify(reproduced=None, access=None, evidence: str = "", **extra) -> dict:
    data = {}
    if reproduced is not None:
        data["reproduced"] = reproduced
    if access is not None:
        data["has_merge_access"] = access
    if evidence:
        data["evidence"] = evidence
    data.update(extra)
    return data


def apply_transition(labels: list[str], action: str) -> list[str]:
    add, remove = ut.label_transition(labels, action)
    result = [label for label in labels if label not in remove]
    for label in add:
        if label not in result:
            result.append(label)
    return result


class DecideTriageTest(unittest.TestCase):
    def test_confirm_when_reproduced_and_merge_access(self) -> None:
        self.assertEqual(
            ut.decide_triage(issue("unconfirmed"), verify(True, True)), "confirm"
        )

    def test_drop_when_not_reproduced(self) -> None:
        self.assertEqual(
            ut.decide_triage(issue("unconfirmed"), verify(False, True)), "drop"
        )

    def test_keep_when_reproduced_unknown(self) -> None:
        self.assertEqual(ut.decide_triage(issue("unconfirmed"), verify(None, True)), "keep")

    def test_keep_when_merge_access_unknown(self) -> None:
        self.assertEqual(ut.decide_triage(issue("unconfirmed"), verify(True, None)), "keep")

    def test_escalate_without_merge_access(self) -> None:
        self.assertEqual(
            ut.decide_triage(issue("unconfirmed"), verify(True, False)), "escalate"
        )

    def test_no_access_beats_not_reproduced(self) -> None:
        # Без merge-доступа мутаций нет даже при reproduced=False.
        self.assertEqual(
            ut.decide_triage(issue("unconfirmed"), verify(False, False)), "escalate"
        )

    def test_owner_class_escalates_even_with_confirming_verification(self) -> None:
        self.assertEqual(
            ut.decide_triage(
                issue("unconfirmed", error_class="owner"), verify(True, True)
            ),
            "escalate",
        )

    def test_owner_class_via_class_key(self) -> None:
        self.assertEqual(
            ut.decide_triage(issue("unconfirmed", **{"class": "OWNER"}), verify(True, True)),
            "escalate",
        )

    def test_owner_class_falls_back_when_error_class_empty(self) -> None:
        state = issue("unconfirmed", error_class="", **{"class": "owner"})
        self.assertEqual(ut.decide_triage(state, verify(True, True)), "escalate")

    def test_merged_state_forces_drop_even_if_reproduced_true(self) -> None:
        # Детерминированный факт merged сильнее reproduced: confirm по
        # смерженному PR невозможен.
        for reproduced in (True, False, None, "garbage"):
            with self.subTest(reproduced=reproduced):
                self.assertEqual(
                    ut.decide_triage(
                        issue("unconfirmed"),
                        dict(verify(reproduced, True), pr_merge_state="merged"),
                    ),
                    "drop",
                )

    def test_closed_unmerged_unknown_inconsistent_force_keep(self) -> None:
        for merge_state in ("closed_unmerged", "closed_unknown", "inconsistent"):
            for reproduced in (True, False, None):
                with self.subTest(merge_state=merge_state, reproduced=reproduced):
                    self.assertEqual(
                        ut.decide_triage(
                            issue("unconfirmed"),
                            dict(
                                verify(reproduced, True),
                                pr_merge_state=merge_state,
                            ),
                        ),
                        "keep",
                    )

    def test_merge_state_requires_merge_access_and_open_issue(self) -> None:
        # Нет merge-доступа -> escalate даже при merged; owner -> escalate;
        # без unconfirmed/closed -> noop.
        merged = dict(verify(True, False), pr_merge_state="merged")
        self.assertEqual(ut.decide_triage(issue("unconfirmed"), merged), "escalate")
        self.assertEqual(
            ut.decide_triage(
                issue("unconfirmed", error_class="owner"),
                dict(verify(True, True), pr_merge_state="merged"),
            ),
            "escalate",
        )
        with_access = dict(verify(True, True), pr_merge_state="merged")
        self.assertEqual(
            ut.decide_triage(issue("unconfirmed", state="closed"), with_access), "noop"
        )
        self.assertEqual(ut.decide_triage(issue("harness:task"), with_access), "noop")

    def test_unknown_merge_state_falls_back_to_reproduced(self) -> None:
        # Неизвестное/мусорное значение pr_merge_state игнорируется.
        for garbage in ("", "MERGED?", 42, [], {}, "bogus"):
            with self.subTest(garbage=garbage):
                self.assertEqual(
                    ut.decide_triage(
                        issue("unconfirmed"),
                        dict(verify(True, True), pr_merge_state=garbage),
                    ),
                    "confirm",
                )
                self.assertEqual(
                    ut.decide_triage(
                        issue("unconfirmed"),
                        dict(verify(False, True), pr_merge_state=garbage),
                    ),
                    "drop",
                )

    def test_merge_state_case_and_whitespace_normalized(self) -> None:
        self.assertEqual(
            ut.decide_triage(
                issue("unconfirmed"),
                dict(verify(True, True), pr_merge_state="  MERGED "),
            ),
            "drop",
        )

    def test_noop_without_unconfirmed(self) -> None:
        self.assertEqual(ut.decide_triage(issue("harness:task"), verify(True, True)), "noop")

    def test_noop_when_closed(self) -> None:
        self.assertEqual(
            ut.decide_triage(issue("unconfirmed", state="closed"), verify(True, True)),
            "noop",
        )

    def test_closed_state_case_insensitive(self) -> None:
        self.assertEqual(
            ut.decide_triage(issue("unconfirmed", state="CLOSED"), verify(True, True)),
            "noop",
        )

    def test_noop_on_garbage_issue_state(self) -> None:
        for garbage in (None, "unconfirmed", 42, [], {"labels": "unconfirmed"},
                        {"labels": 5}, {"labels": ["unconfirmed", 3]}):
            with self.subTest(garbage=garbage):
                self.assertEqual(ut.decide_triage(garbage, verify(True, True)), "noop")

    def test_keep_on_garbage_verification(self) -> None:
        for garbage in (None, "yes", [], {"has_merge_access": "yes"},
                        {"has_merge_access": True, "reproduced": "yes"},
                        {"has_merge_access": True, "reproduced": 1}):
            with self.subTest(garbage=garbage):
                self.assertEqual(ut.decide_triage(issue("unconfirmed"), garbage), "keep")

    def test_labels_accept_github_shape(self) -> None:
        state = {"labels": [{"name": "unconfirmed"}, {"name": "target:core"}]}
        self.assertEqual(ut.decide_triage(state, verify(True, True)), "confirm")

    def test_unconfirmed_among_other_labels(self) -> None:
        state = issue("target:core", "harness:failed", "unconfirmed")
        self.assertEqual(ut.decide_triage(state, verify(False, True)), "drop")

    def test_inputs_not_mutated(self) -> None:
        labels = ["unconfirmed"]
        state = {"labels": labels}
        data = verify(True, True, evidence="log")
        ut.decide_triage(state, data)
        self.assertEqual(labels, ["unconfirmed"])
        self.assertEqual(data, {"reproduced": True, "has_merge_access": True,
                                "evidence": "log"})

    def test_missing_state_means_open(self) -> None:
        self.assertEqual(
            ut.decide_triage({"labels": ["unconfirmed"]}, verify(True, True)), "confirm"
        )

    def test_empty_labels_is_noop(self) -> None:
        self.assertEqual(ut.decide_triage({"labels": []}, verify(True, True)), "noop")
        self.assertEqual(ut.decide_triage({}, verify(True, True)), "noop")


class LabelTransitionTest(unittest.TestCase):
    def test_drop_close_reason_is_github_rest_value(self) -> None:
        # GitHub REST state_reason: "completed" | "not_planned" | "reopened";
        # UI показывает "Not planned", API принимает только not_planned.
        self.assertEqual(ut.DROP_CLOSE_REASON, "not_planned")

    def test_confirm_adds_confirmed_and_normal_removes_unconfirmed(self) -> None:
        self.assertEqual(
            ut.label_transition(["unconfirmed", "target:core"], "confirm"),
            (["confirmed", "harness:task"], ["unconfirmed"]),
        )

    def test_confirm_no_duplicates_when_already_confirmed(self) -> None:
        self.assertEqual(
            ut.label_transition(["unconfirmed", "confirmed"], "confirm"),
            (["harness:task"], ["unconfirmed"]),
        )

    def test_confirm_skips_present_normal_label(self) -> None:
        self.assertEqual(
            ut.label_transition(["unconfirmed", "harness:task"], "confirm"),
            (["confirmed"], ["unconfirmed"]),
        )

    def test_drop_adds_dropped_removes_unconfirmed(self) -> None:
        self.assertEqual(
            ut.label_transition(["unconfirmed", "target:core"], "drop"),
            (["harness:unconfirmed-dropped"], ["unconfirmed"]),
        )

    def test_drop_removes_confirmed_too(self) -> None:
        self.assertEqual(
            ut.label_transition(["confirmed", "unconfirmed"], "drop"),
            (["harness:unconfirmed-dropped"], ["unconfirmed", "confirmed"]),
        )

    def test_drop_no_duplicate_when_already_dropped(self) -> None:
        self.assertEqual(
            ut.label_transition(["unconfirmed", "harness:unconfirmed-dropped"], "drop"),
            ([], ["unconfirmed"]),
        )

    def test_keep_escalate_noop_have_no_mutation(self) -> None:
        labels = ["unconfirmed", "confirmed"]
        for action in ("keep", "escalate", "noop", "", None, "bogus", 42):
            with self.subTest(action=action):
                self.assertEqual(ut.label_transition(labels, action), ([], []))

    def test_garbage_current_labels_no_mutation(self) -> None:
        for garbage in ("unconfirmed", 5, [1, 2], [{"noname": "x"}]):
            with self.subTest(garbage=garbage):
                self.assertEqual(ut.label_transition(garbage, "confirm"), ([], []))

    def test_none_current_labels_is_empty_not_garbage(self) -> None:
        self.assertEqual(ut.label_transition(None, "confirm"),
                         (["confirmed", "harness:task"], []))

    def test_duplicate_input_labels_removed_once(self) -> None:
        add, remove = ut.label_transition(["unconfirmed", "unconfirmed"], "confirm")
        self.assertEqual(remove, ["unconfirmed"])
        self.assertEqual(add, ["confirmed", "harness:task"])

    def test_deterministic_for_list_and_set_inputs(self) -> None:
        first = ut.label_transition(["unconfirmed", "target:core"], "confirm")
        second = ut.label_transition(["unconfirmed", "target:core"], "confirm")
        self.assertEqual(first, second)
        self.assertEqual(ut.label_transition({"unconfirmed", "target:core"}, "confirm"),
                         first)

    def test_mutually_exclusive_after_transition(self) -> None:
        for action in ("confirm", "drop"):
            with self.subTest(action=action):
                result = apply_transition(["unconfirmed", "confirmed"], action)
                self.assertFalse(
                    {"unconfirmed", "confirmed"} <= set(result),
                    f"оба лейбла остались: {result}",
                )


class BuildTriageCommentTest(unittest.TestCase):
    def test_every_action_has_deterministic_title(self) -> None:
        for action in ut.TRIAGE_ACTIONS:
            with self.subTest(action=action):
                comment = ut.build_triage_comment(action, verify(True, True))
                self.assertTrue(comment.startswith("**Triage `unconfirmed`:"))
                self.assertEqual(comment, ut.build_triage_comment(action, verify(True, True)))

    def test_evidence_included_for_decision_actions(self) -> None:
        for action in ("confirm", "drop", "keep", "escalate"):
            with self.subTest(action=action):
                comment = ut.build_triage_comment(
                    action, verify(True, True, evidence="check-run: timeout")
                )
                self.assertIn("Evidence:", comment)
                self.assertIn("> check-run: timeout", comment)

    def test_noop_omits_evidence(self) -> None:
        comment = ut.build_triage_comment("noop", verify(True, True, evidence="log"))
        self.assertNotIn("Evidence:", comment)
        self.assertNotIn("log", comment)

    def test_masks_token_patterns(self) -> None:
        comment = ut.build_triage_comment(
            "confirm", verify(True, True, evidence=f"header {TOKEN_PATTERN}")
        )
        self.assertNotIn(TOKEN_PATTERN, comment)
        self.assertIn("***", comment)

    def test_masks_env_secrets(self) -> None:
        with mock.patch.dict(os.environ, {ENV_SECRET: ENV_SECRET_VALUE}):
            comment = ut.build_triage_comment(
                "drop", verify(False, True, evidence=f"token={ENV_SECRET_VALUE}")
            )
        self.assertNotIn(ENV_SECRET_VALUE, comment)
        self.assertIn("***", comment)

    def test_masks_explicit_secrets(self) -> None:
        comment = ut.build_triage_comment(
            "escalate",
            verify(True, False, evidence="value abcdefgh123", secrets=["abcdefgh123"]),
        )
        self.assertNotIn("abcdefgh123", comment)

    def test_masks_secrets_given_as_single_string(self) -> None:
        comment = ut.build_triage_comment(
            "escalate",
            verify(True, False, evidence="value abcdefgh123", secrets="abcdefgh123"),
        )
        self.assertNotIn("abcdefgh123", comment)
        self.assertIn("***", comment)

    def test_garbage_action_and_verification_safe(self) -> None:
        for action, verification in ((None, None), ("bogus", {}), (42, "garbage")):
            with self.subTest(action=action, verification=verification):
                first = ut.build_triage_comment(action, verification)
                second = ut.build_triage_comment(action, verification)
                self.assertEqual(first, second)
                self.assertIn("ничего не меняю", first)
                self.assertIn("no-op", first)

    def test_garbage_action_masked(self) -> None:
        comment = ut.build_triage_comment(f"bogus {TOKEN_PATTERN}", {})
        self.assertNotIn(TOKEN_PATTERN, comment)
        self.assertIn("***", comment)

    def test_garbage_evidence_stringified_and_masked(self) -> None:
        comment = ut.build_triage_comment(
            "keep", {"evidence": {"token": TOKEN_PATTERN}, "reproduced": "yes"}
        )
        self.assertNotIn(TOKEN_PATTERN, comment)
        self.assertIn("Evidence:", comment)

    def test_keep_mentions_missing_fields(self) -> None:
        comment = ut.build_triage_comment("keep", {})
        self.assertIn("has_merge_access", comment)
        self.assertIn("reproduced", comment)

    def test_evidence_truncated(self) -> None:
        comment = ut.build_triage_comment(
            "confirm", verify(True, True, evidence="x" * (ut.EVIDENCE_LIMIT + 100))
        )
        evidence_line = comment.split("Evidence:\n", 1)[1]
        self.assertLessEqual(len(evidence_line.removeprefix("> ")), ut.EVIDENCE_LIMIT)
        self.assertTrue(evidence_line.endswith("…"))

    def test_deterministic_regardless_of_dict_order(self) -> None:
        left = {"reproduced": True, "has_merge_access": True, "evidence": "log"}
        right = {"evidence": "log", "has_merge_access": True, "reproduced": True}
        self.assertEqual(ut.build_triage_comment("confirm", left),
                         ut.build_triage_comment("confirm", right))

    def test_verification_not_mutated(self) -> None:
        data = verify(True, True, evidence="log")
        ut.build_triage_comment("confirm", data)
        self.assertEqual(data, {"reproduced": True, "has_merge_access": True,
                                "evidence": "log"})


def apply_plan(state: dict, plan: ut.TransitionPlan) -> dict:
    """Чистая проекция: состояние issue после применения плана."""
    labels = [
        label for label in state.get("labels", []) if label not in plan.remove_labels
    ]
    for label in plan.add_labels:
        if label not in labels:
            labels.append(label)
    result = dict(state)
    result["labels"] = labels
    if plan.close:
        result["state"] = "closed"
        result["state_reason"] = plan.close_reason
    return result


class TransitionPlanTest(unittest.TestCase):
    def test_confirm_plan(self) -> None:
        plan = ut.plan_transition(issue("unconfirmed", "target:core"), verify(True, True))
        self.assertEqual(plan.action, "confirm")
        self.assertEqual(plan.add_labels, ("confirmed", "harness:task"))
        self.assertEqual(plan.remove_labels, ("unconfirmed",))
        self.assertFalse(plan.close)
        self.assertEqual(plan.close_reason, "")
        self.assertTrue(plan.mutates)
        self.assertIn("confirmed", plan.comment)
        self.assertTrue(plan.comment.startswith("**Triage `unconfirmed`:"))

    def test_drop_plan_closes_not_planned(self) -> None:
        plan = ut.plan_transition(issue("unconfirmed"), verify(False, True))
        self.assertEqual(plan.action, "drop")
        self.assertEqual(plan.add_labels, (ut.DROPPED_LABEL,))
        self.assertEqual(plan.remove_labels, ("unconfirmed",))
        self.assertTrue(plan.close)
        self.assertEqual(plan.close_reason, "not_planned")
        self.assertTrue(plan.mutates)
        self.assertTrue(plan.redispatch, "здоровый открытый PR возвращается в гейт")
        self.assertIn("not planned", plan.comment)

    def test_merged_drop_plan_has_no_redispatch(self) -> None:
        # Смерженный PR: drop закрывает issue, но redispatch не нужен --
        # возвращать в merge-гейт уже смерженный PR нечего.
        plan = ut.plan_transition(
            issue("unconfirmed", "target:core"),
            dict(verify(False, True), pr_merge_state="merged"),
        )
        self.assertEqual(plan.action, "drop")
        self.assertEqual(plan.add_labels, (ut.DROPPED_LABEL,))
        self.assertEqual(plan.remove_labels, ("unconfirmed",))
        self.assertTrue(plan.close)
        self.assertEqual(plan.close_reason, "not_planned")
        self.assertFalse(plan.redispatch)

    def test_merged_state_drop_plan_even_if_reproduced_true(self) -> None:
        plan = ut.plan_transition(
            issue("unconfirmed"),
            dict(verify(True, True), pr_merge_state="merged"),
        )
        self.assertEqual(plan.action, "drop")
        self.assertFalse(plan.redispatch)
        # Нормализация регистра/пробелов в plan_transition (redispatch=False).
        for value in ("  MERGED ", "Merged"):
            with self.subTest(value=value):
                normalized = ut.plan_transition(
                    issue("unconfirmed"),
                    dict(verify(False, True), pr_merge_state=value),
                )
                self.assertEqual(normalized.action, "drop")
                self.assertFalse(normalized.redispatch)

    def test_closed_unmerged_plan_is_keep_no_mutations(self) -> None:
        for merge_state in ("closed_unmerged", "closed_unknown", "inconsistent"):
            with self.subTest(merge_state=merge_state):
                plan = ut.plan_transition(
                    issue("unconfirmed"),
                    dict(verify(True, True), pr_merge_state=merge_state),
                )
                self.assertEqual(plan.action, "keep")
                self.assertFalse(plan.mutates)
                self.assertFalse(plan.redispatch)
                self.assertFalse(plan.close)

    def test_non_drop_plans_never_redispatch(self) -> None:
        for verification in (
            verify(True, True),
            verify(None, True),
            verify(True, False),
        ):
            with self.subTest(verification=verification):
                plan = ut.plan_transition(issue("unconfirmed"), verification)
                self.assertNotEqual(plan.action, "drop")
                self.assertFalse(plan.redispatch)

    def test_confirm_idempotent(self) -> None:
        state = issue("unconfirmed", "target:core")
        first = ut.plan_transition(state, verify(True, True))
        after = apply_plan(state, first)
        self.assertIn("confirmed", after["labels"])
        self.assertNotIn("unconfirmed", after["labels"])
        second = ut.plan_transition(after, verify(True, True))
        self.assertEqual(second.action, "noop")
        self.assertFalse(second.mutates)
        self.assertEqual(second.add_labels, ())
        self.assertEqual(second.remove_labels, ())
        self.assertFalse(second.close)

    def test_drop_idempotent(self) -> None:
        state = issue("unconfirmed")
        first = ut.plan_transition(state, verify(False, True))
        after = apply_plan(state, first)
        self.assertEqual(after["state"], "closed")
        self.assertIn(ut.DROPPED_LABEL, after["labels"])
        second = ut.plan_transition(after, verify(False, True))
        self.assertEqual(second.action, "noop")
        self.assertFalse(second.mutates)

    def test_closed_issue_fail_closed(self) -> None:
        for state in (
            issue("unconfirmed", state="closed"),
            issue("unconfirmed", "confirmed", state="closed"),
        ):
            with self.subTest(state=state):
                plan = ut.plan_transition(state, verify(True, True))
                self.assertEqual(plan.action, "noop")
                self.assertFalse(plan.mutates)

    def test_already_confirmed_fail_closed(self) -> None:
        for labels in (("unconfirmed", "confirmed"), ("confirmed",)):
            with self.subTest(labels=labels):
                plan = ut.plan_transition(issue(*labels), verify(True, True))
                self.assertEqual(plan.action, "noop")
                self.assertFalse(plan.mutates)
                self.assertEqual(plan.add_labels, ())
                self.assertEqual(plan.remove_labels, ())

    def test_already_dropped_open_fail_closed(self) -> None:
        plan = ut.plan_transition(
            issue("unconfirmed", ut.DROPPED_LABEL), verify(False, True)
        )
        self.assertEqual(plan.action, "noop")
        self.assertFalse(plan.mutates)

    def test_without_unconfirmed_never_touched(self) -> None:
        for labels in ((), ("harness:task",), ("target:core", "harness:failed"),
                       ("Unconfirmed",)):
            with self.subTest(labels=labels):
                plan = ut.plan_transition(issue(*labels), verify(True, True))
                self.assertEqual(plan.action, "noop")
                self.assertFalse(plan.mutates)

    def test_content_class_no_mutations(self) -> None:
        # Для content unconfirmed issue по контракту не существует: даже с
        # подтверждающей верификацией не трогаем чужой/ошибочный issue.
        plan = ut.plan_transition(
            issue("unconfirmed", error_class="content"), verify(True, True)
        )
        self.assertEqual(plan.action, "noop")
        self.assertFalse(plan.mutates)
        self.assertIn("content", plan.reason)

    def test_owner_class_escalates_without_mutations(self) -> None:
        plan = ut.plan_transition(
            issue("unconfirmed", error_class="owner"), verify(True, True)
        )
        self.assertEqual(plan.action, "escalate")
        self.assertFalse(plan.mutates)
        self.assertEqual(plan.add_labels, ())
        self.assertEqual(plan.remove_labels, ())
        self.assertFalse(plan.close)
        self.assertIn("owner", plan.reason)

    def test_no_merge_access_escalates_without_mutations(self) -> None:
        plan = ut.plan_transition(issue("unconfirmed"), verify(False, False))
        self.assertEqual(plan.action, "escalate")
        self.assertFalse(plan.mutates)

    def test_keep_when_verification_incomplete(self) -> None:
        for verification in (verify(None, True), verify(True, None), {}):
            with self.subTest(verification=verification):
                plan = ut.plan_transition(issue("unconfirmed"), verification)
                self.assertEqual(plan.action, "keep")
                self.assertFalse(plan.mutates)

    def test_garbage_states_fail_closed(self) -> None:
        for garbage in (None, "unconfirmed", 42, [], {"labels": "unconfirmed"},
                        {"labels": 5}, {"labels": ["unconfirmed", 3]},
                        {"labels": [{"noname": "x"}]}):
            with self.subTest(garbage=garbage):
                plan = ut.plan_transition(garbage, verify(True, True))
                self.assertEqual(plan.action, "noop")
                self.assertFalse(plan.mutates)

    def test_github_label_shape(self) -> None:
        state = {"labels": [{"name": "unconfirmed"}, {"name": "target:core"}]}
        plan = ut.plan_transition(state, verify(True, True))
        self.assertEqual(plan.action, "confirm")
        self.assertEqual(plan.remove_labels, ("unconfirmed",))

    def test_missing_state_means_open(self) -> None:
        plan = ut.plan_transition({"labels": ["unconfirmed"]}, verify(True, True))
        self.assertEqual(plan.action, "confirm")

    def test_inputs_not_mutated(self) -> None:
        labels = ["unconfirmed"]
        state = {"labels": labels}
        data = verify(True, True, evidence="log", reason="why")
        ut.plan_transition(state, data)
        self.assertEqual(labels, ["unconfirmed"])
        self.assertEqual(
            data,
            {"reproduced": True, "has_merge_access": True, "evidence": "log",
             "reason": "why"},
        )

    def test_deterministic_comment(self) -> None:
        left = ut.plan_transition(issue("unconfirmed"), verify(False, True, evidence="x"))
        right = ut.plan_transition(issue("unconfirmed"), verify(False, True, evidence="x"))
        self.assertEqual(left, right)

    def test_masks_token_pattern_in_reason_and_comment(self) -> None:
        plan = ut.plan_transition(
            issue("unconfirmed"),
            verify(True, True, evidence=f"header {TOKEN_PATTERN}",
                   reason=f"token {TOKEN_PATTERN}"),
        )
        self.assertNotIn(TOKEN_PATTERN, plan.comment)
        self.assertNotIn(TOKEN_PATTERN, plan.reason)
        self.assertIn("***", plan.comment)

    def test_masks_env_secret_in_reason(self) -> None:
        with mock.patch.dict(os.environ, {ENV_SECRET: ENV_SECRET_VALUE}):
            plan = ut.plan_transition(
                issue("unconfirmed"),
                verify(False, True, reason=f"token={ENV_SECRET_VALUE}"),
            )
        self.assertNotIn(ENV_SECRET_VALUE, plan.comment)
        self.assertNotIn(ENV_SECRET_VALUE, plan.reason)
        self.assertIn("***", plan.comment)

    def test_masks_explicit_secret_in_reason(self) -> None:
        plan = ut.plan_transition(
            issue("unconfirmed"),
            verify(False, True, reason="value abcdefgh123", secrets=["abcdefgh123"]),
        )
        self.assertNotIn("abcdefgh123", plan.comment)
        self.assertNotIn("abcdefgh123", plan.reason)

    def test_noop_comment_has_reason_and_no_evidence(self) -> None:
        plan = ut.plan_transition(
            issue("harness:task"), verify(True, True, evidence="secret-ish log")
        )
        self.assertIn("no-op", plan.comment)
        self.assertIn("unconfirmed", plan.comment)
        self.assertNotIn("secret-ish log", plan.comment)


if __name__ == "__main__":
    unittest.main()
