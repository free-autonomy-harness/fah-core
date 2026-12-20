"""Тесты triage-переходов unconfirmed-issue (U4): чистые функции без сети.

Проверяем решение confirm/drop/keep/escalate/noop и его приоритеты
(закрытый issue, owner-класс, отсутствие merge-доступа), взаимоисключающие
лейблы, детерминизм, маскирование evidence и мусорные входы без исключений.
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


if __name__ == "__main__":
    unittest.main()
