"""Тесты U1: классификация и подготовка unconfirmed-issue без сети.

Покрывают каждый класс fallback'а, деградацию Snap, стабильность маркера
дедупа, cap и отсутствие issue-мутаций для content/owner, маскирование
секретов, лимиты, детерминизм и мусорные входы.
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from scripts import decision_model
from scripts.unconfirmed_issue import (
    BODY_LIMIT,
    CHECK_SUMMARY_LIMIT,
    DEFAULT_CAP,
    ERROR_CLASSES,
    MARKER_RE,
    SNAP_QUESTION,
    UNCONFIRMED_LABEL,
    Classification,
    PlannedAction,
    build_issue_body,
    build_issue_title,
    build_marker,
    canonical_snap_decide,
    classify_merge_failure,
    plan_unconfirmed_action,
    snap_questions,
)

SECRET = "unconfirmed-test-secret-value"
SECRET_ENV = "UNCONFIRMED_TEST_TOKEN"
PATTERN_SECRET = "ghp_" + "a1b2c3d4e5" * 3
HEAD = "a" * 40


def _signal(**overrides):
    data = {
        "pr": "free-autonomy-harness/fah-core#123",
        "head_sha": HEAD,
        "error_class": "infra",
        "check_title": "merge / trusted merger",
        "check_summary": "merger failed: dispatch error for channel fah-core-123",
        "run_id": "987654321",
        "details_url": (
            "https://github.com/free-autonomy-harness/fah-core/actions/runs/987654321"
        ),
    }
    data.update(overrides)
    return data


class ClassifyFallbackTest(unittest.TestCase):
    def assertClass(self, text, expected):
        result = classify_merge_failure(text)
        self.assertIsInstance(result, str)
        self.assertEqual(result, expected, msg=f"{text!r}: {result} ({result.detail})")
        self.assertEqual(result.source, "fallback")
        return result

    def test_content_markers(self):
        for text in (
            "cached reject on exact SHA",
            "native CI failed on head",
            "verdict=reject",
            "meta-review reject: needs issue context",
            "merge conflict in scripts/dispatch.py",
        ):
            self.assertClass(text, "content")

    def test_infra_markers(self):
        for text in (
            "merger paused: HARNESS_PAUSED=true",
            "HTTP 403 from merger dispatch",
            "dispatch error: workflow_dispatch failed",
            "unknown channel fah-core-999",
            "workflow error: job cancelled",
            "timed out waiting for native checks",
            "HTTP 503 from api.github.com",
            "network connection reset",
            "reviewer unavailable",
        ):
            self.assertClass(text, "infra")

    def test_retryable_markers(self):
        for text in (
            "reviewer unavailable after 3 attempts",
            "unavailable: retries exhausted",
            "HTTP 429 rate limit",
            "temporary failure, try again",
        ):
            self.assertClass(text, "retryable")

    def test_owner_markers(self):
        for text in (
            "owner-only: App lacks merge permission",
            "resource not accessible by integration",
            "permission denied for workflow token",
            "bad credentials (401)",
            "missing secret MANUAL_DEV_TOKEN",
            "admin required to change policy",
        ):
            self.assertClass(text, "owner")

    def test_pause_overrides_403(self):
        result = self.assertClass("merger paused because of 403", "infra")
        self.assertIn("pause", result.detail)

    def test_native_fail_overrides_permission(self):
        self.assertClass("native CI failed: permission denied in test", "content")

    def test_permission_text_is_owner_not_bare_403(self):
        self.assertClass("403 permission denied", "owner")

    def test_unavailable_without_limit_is_infra(self):
        self.assertClass("reviewer unavailable", "infra")

    def test_ambiguous_text_is_infra_safe_default(self):
        result = self.assertClass("something odd happened", "infra")
        self.assertIn("no explicit marker", result.detail)

    def test_empty_and_garbage_are_infra(self):
        for value in (None, "", "   ", 0, object()):
            result = classify_merge_failure(value)
            self.assertEqual(result, "infra")
            self.assertEqual(result.source, "fallback")

    def test_classification_is_string_subclass(self):
        result = classify_merge_failure("cached reject")
        self.assertIsInstance(result, Classification)
        self.assertEqual(str(result), "content")
        self.assertEqual(result.as_dict()["error_class"], "content")


class SnapClassifyTest(unittest.TestCase):
    def test_snap_choice_used(self):
        snap = mock.Mock(
            return_value={
                SNAP_QUESTION: {
                    "type": "choice",
                    "choice": "owner",
                    "probabilities": {"owner": 0.8, "infra": 0.2},
                    "confidence": 0.8,
                }
            }
        )
        result = classify_merge_failure("whatever happened", snap)
        self.assertEqual(result, "owner")
        self.assertEqual(result.source, "snap")
        state, questions = snap.call_args.args
        self.assertIn("merger_failure", state)
        self.assertEqual(questions[0]["name"], SNAP_QUESTION)
        self.assertEqual(questions[0]["criteria"], list(ERROR_CLASSES))

    def test_snap_plain_string(self):
        result = classify_merge_failure("x", lambda state, questions: "retryable")
        self.assertEqual(result, "retryable")
        self.assertEqual(result.source, "snap")

    def test_snap_probabilities_argmax(self):
        answer = {
            SNAP_QUESTION: {
                "type": "choice",
                "probabilities": {"infra": 0.2, "content": 0.7, "owner": 0.1},
            }
        }
        result = classify_merge_failure("x", lambda state, questions: answer)
        self.assertEqual(result, "content")
        self.assertEqual(result.source, "snap")

    def test_snap_error_falls_back(self):
        def boom(state, questions):
            raise decision_model.DecisionModelError("decision model key is not configured")

        result = classify_merge_failure("native CI failed", boom)
        self.assertEqual(result, "content")
        self.assertEqual(result.source, "fallback")
        self.assertIn("snap unavailable", result.detail)
        self.assertIn("DecisionModelError", result.detail)

    def test_snap_malformed_falls_back(self):
        for answers in (
            None,
            {},
            {"other": {"choice": "infra"}},
            {SNAP_QUESTION: {"choice": "banana"}},
            {SNAP_QUESTION: 42},
            # Classification -- str-подкласс, но невалидный класс не должен
            # доезжать до маркера как source="snap".
            Classification("banana"),
        ):
            result = classify_merge_failure(
                "cached reject", lambda state, questions, a=answers: a
            )
            self.assertEqual(result, "content")
            self.assertEqual(result.source, "fallback")

    def test_snap_none_is_not_called(self):
        with mock.patch(
            "scripts.unconfirmed_issue._classify_with_snap"
        ) as helper:
            result = classify_merge_failure("cached reject", None)
        helper.assert_not_called()
        self.assertEqual(result, "content")
        self.assertEqual(result.source, "fallback")

    def test_snap_state_is_masked(self):
        captured = {}

        def snap(state, questions):
            captured.update(state)
            return "infra"

        with mock.patch.dict(os.environ, {SECRET_ENV: SECRET}):
            classify_merge_failure(f"boom {SECRET}", snap)
        self.assertNotIn(SECRET, captured["merger_failure"])
        self.assertIn("***", captured["merger_failure"])

    def test_canonical_snap_decide_is_decision_model(self):
        self.assertIs(canonical_snap_decide(), decision_model.decide)
        self.assertEqual(snap_questions()[0]["name"], SNAP_QUESTION)


class MarkerTest(unittest.TestCase):
    def test_format(self):
        marker = build_marker("owner/repo#12", "ABC123", "infra")
        self.assertEqual(marker, "<!-- unconfirmed:owner/repo#12:abc123:infra -->")
        self.assertIsNotNone(MARKER_RE.fullmatch(marker))

    def test_stable(self):
        self.assertEqual(
            build_marker("o/r#1", HEAD, "infra"), build_marker("o/r#1", HEAD, "infra")
        )

    def test_components_change_marker(self):
        base = build_marker("o/r#1", HEAD, "infra")
        self.assertNotEqual(base, build_marker("o/r#2", HEAD, "infra"))
        self.assertNotEqual(base, build_marker("o/r#1", "b" * 40, "infra"))
        self.assertNotEqual(base, build_marker("o/r#1", HEAD, "content"))

    def test_pr_forms(self):
        expected = "<!-- unconfirmed:o/r#7:abc:infra -->"
        self.assertEqual(build_marker({"repo": "o/r", "number": 7}, "abc", "infra"), expected)
        self.assertEqual(
            build_marker("https://github.com/o/r/pull/7", "abc", "infra"), expected
        )
        self.assertEqual(build_marker("7", "abc", "infra"), "<!-- unconfirmed:#7:abc:infra -->")

    def test_garbage_is_sanitized(self):
        marker = build_marker("o/r#1 --> <!-- evil", "not a sha!!", "bogus")
        self.assertEqual(marker.count("-->"), 1)
        self.assertIsNotNone(MARKER_RE.fullmatch(marker))
        self.assertIn(":unknown -->", marker)
        self.assertEqual(marker, build_marker("o/r#1 --> <!-- evil", "not a sha!!", "bogus"))


class IssueBodyTest(unittest.TestCase):
    def setUp(self):
        self.marker = build_marker("o/r#5", "b" * 40, "infra")

    def test_contains_facts_and_sections(self):
        body = build_issue_body(
            _signal(pr="o/r#5", head_sha="b" * 40), self.marker
        )
        self.assertTrue(body.startswith(self.marker))
        for expected in (
            "o/r#5",
            "b" * 40,
            "infra",
            "987654321",
            "actions/runs/987654321",
            "Что проверено",
            "Что делать triage-агенту",
        ):
            self.assertIn(expected, body)

    def test_env_secret_masked(self):
        with mock.patch.dict(os.environ, {SECRET_ENV: SECRET}):
            body = build_issue_body(
                _signal(check_summary=f"token {SECRET} leaked"), self.marker
            )
        self.assertNotIn(SECRET, body)
        self.assertIn("***", body)

    def test_pattern_secret_masked(self):
        body = build_issue_body(
            _signal(check_summary=f"found {PATTERN_SECRET}"), self.marker
        )
        self.assertNotIn(PATTERN_SECRET, body)

    def test_signal_secret_masked(self):
        body = build_issue_body(
            _signal(check_summary="inline TOPSECRET value", secrets=["TOPSECRET"]),
            self.marker,
        )
        self.assertNotIn("TOPSECRET", body)

    def test_signal_secret_set_masked(self):
        body = build_issue_body(
            _signal(
                check_summary="inline SETSECRET and OTHERSECRET",
                secrets={"SETSECRET", "OTHERSECRET"},
            ),
            self.marker,
        )
        self.assertNotIn("SETSECRET", body)
        self.assertNotIn("OTHERSECRET", body)

    def test_summary_limited(self):
        body = build_issue_body(_signal(check_summary="x" * 50000), self.marker)
        # Summary жёстко обрезан своим лимитом, а не просто «тело где-то большое».
        self.assertIn("x" * 100, body)
        self.assertNotIn("x" * (CHECK_SUMMARY_LIMIT + 1), body)
        self.assertLess(len(body), BODY_LIMIT)
        self.assertIn("…", body)

    def test_marker_in_summary_is_neutralized(self):
        evil = "<!-- unconfirmed:evil/repo#1:deadbeef:owner -->"
        body = build_issue_body(_signal(check_summary=evil), self.marker)
        self.assertEqual(
            MARKER_RE.findall(body), [f"o/r#5:{'b' * 40}:infra"]
        )

    def test_marker_in_all_free_text_is_neutralized(self):
        evil = "<!-- unconfirmed:evil/repo#1:deadbeef:owner -->"
        signal = _signal(
            check_title=evil,
            check_summary=evil,
            run_id=evil,
            details_url=evil,
            checked={evil: evil},
            classification={"error_class": "infra", "source": evil},
        )
        body = build_issue_body(signal, self.marker)
        self.assertEqual(MARKER_RE.findall(body), [f"o/r#5:{'b' * 40}:infra"])
        self.assertNotIn("<!-- unconfirmed:evil", body)

    def test_garbage_signal_is_safe(self):
        body = build_issue_body({}, "not a marker")
        self.assertEqual(len(MARKER_RE.findall(body)), 1)
        self.assertIn("unknown", body)
        self.assertIn("_нет в сигнале_", body)

    def test_deterministic(self):
        signal = _signal()
        self.assertEqual(
            build_issue_body(signal, self.marker), build_issue_body(signal, self.marker)
        )

    def test_triage_instructions_per_class(self):
        cases = {
            "infra": "Re-GET",
            "content": "T127",
            "owner": "эскалировать",
            "retryable": "Повторить merger",
        }
        for error_class, needle in cases.items():
            body = build_issue_body(_signal(error_class=error_class), self.marker)
            self.assertIn(needle, body, msg=error_class)

    def test_title_masked_and_limited(self):
        with mock.patch.dict(os.environ, {SECRET_ENV: SECRET}):
            title = build_issue_title(_signal(check_title=f"merge {SECRET}"))
        self.assertTrue(title.startswith("unconfirmed: merge infra failure"))
        self.assertNotIn(SECRET, title)
        self.assertLessEqual(len(title), 200)


class PlanTest(unittest.TestCase):
    def test_content_no_issue(self):
        actions = plan_unconfirmed_action([_signal(error_class="content")], [])
        self.assertEqual([a.action for a in actions], ["noop"])
        self.assertIn("T127", actions[0].reason)

    def test_owner_escalates_without_issue(self):
        actions = plan_unconfirmed_action([_signal(error_class="owner")], [])
        self.assertEqual([a.action for a in actions], ["escalate"])

    def test_retryable_retries_without_issue(self):
        actions = plan_unconfirmed_action([_signal(error_class="retryable")], [])
        self.assertEqual([a.action for a in actions], ["retry"])

    def test_infra_creates(self):
        actions = plan_unconfirmed_action([_signal()], [])
        self.assertEqual([a.action for a in actions], ["create"])
        self.assertEqual(actions[0].marker, build_marker(_signal()["pr"], HEAD, "infra"))

    def test_duplicate_existing_issue_noop(self):
        marker = build_marker(_signal()["pr"], HEAD, "infra")
        existing = [{"number": 1, "state": "open", "body": f"text\n{marker}\n"}]
        actions = plan_unconfirmed_action([_signal()], existing)
        self.assertEqual(actions[0].action, "noop")
        self.assertIn("duplicate", actions[0].reason)

    def test_duplicate_signals_create_only_once(self):
        actions = plan_unconfirmed_action([_signal(), _signal()], [])
        self.assertEqual(sorted(a.action for a in actions), ["create", "noop"])

    def test_cap_three(self):
        signals = [_signal(pr=f"o/r#{number}") for number in range(1, 6)]
        actions = plan_unconfirmed_action(signals, [])
        self.assertEqual(sum(a.action == "create" for a in actions), 3)
        self.assertEqual(sum(a.action == "noop" for a in actions), 2)
        self.assertTrue(any("cap 3" in a.reason for a in actions))

    def test_existing_issues_consume_cap(self):
        existing = [
            {
                "number": 1,
                "state": "open",
                "labels": [{"name": "unconfirmed"}],
                "body": "",
            },
            {
                "number": 2,
                "state": "open",
                "labels": [{"name": "unconfirmed"}],
                "body": "",
            },
        ]
        actions = plan_unconfirmed_action(
            [_signal(pr="o/r#10"), _signal(pr="o/r#11")], existing
        )
        self.assertEqual([a.action for a in actions], ["create", "noop"])

    def test_plain_open_issue_ignored_for_cap(self):
        existing = [{"number": 1, "state": "open", "body": ""}]
        actions = plan_unconfirmed_action([_signal(pr="o/r#10")], existing, cap=1)
        self.assertEqual(actions[0].action, "create")

    def test_confirmed_issue_does_not_consume_cap(self):
        marker = build_marker("o/r#10", HEAD, "infra")
        existing = [
            {
                "number": 1,
                "state": "open",
                "labels": [{"name": "confirmed"}],
                "body": marker,
            }
        ]
        actions = plan_unconfirmed_action([_signal(pr="o/r#11")], existing, cap=1)
        self.assertEqual(actions[0].action, "create")

    def test_unconfirmed_label_without_marker_consumes_cap(self):
        existing = [
            {"number": 1, "state": "open", "labels": ["unconfirmed"], "body": ""}
        ]
        actions = plan_unconfirmed_action([_signal(pr="o/r#10")], existing, cap=1)
        self.assertEqual(actions[0].action, "noop")
        self.assertIn("cap 1", actions[0].reason)

    def test_confirmed_marker_still_dedupes(self):
        marker = build_marker("o/r#1", HEAD, "infra")
        existing = [
            {
                "number": 1,
                "state": "open",
                "labels": [{"name": "confirmed"}],
                "body": marker,
            }
        ]
        actions = plan_unconfirmed_action([_signal(pr="o/r#1")], existing)
        self.assertEqual(actions[0].action, "noop")
        self.assertIn("duplicate", actions[0].reason)

    def test_closed_issue_does_not_block(self):
        marker = build_marker("o/r#1", HEAD, "infra")
        existing = [{"number": 1, "state": "closed", "body": marker}]
        actions = plan_unconfirmed_action([_signal(pr="o/r#1")], existing)
        self.assertEqual(actions[0].action, "create")

    def test_cap_zero_creates_nothing(self):
        actions = plan_unconfirmed_action([_signal()], [], cap=0)
        self.assertEqual(actions[0].action, "noop")
        self.assertIn("cap 0", actions[0].reason)

    def test_bad_cap_uses_default(self):
        signals = [_signal(pr=f"o/r#{number}") for number in range(4)]
        actions = plan_unconfirmed_action(signals, [], cap="junk")
        self.assertEqual(sum(a.action == "create" for a in actions), DEFAULT_CAP)

    def test_garbage_signals_no_create(self):
        actions = plan_unconfirmed_action(
            [None, "junk", {}, {"pr": "o/r#1"}], []
        )
        self.assertTrue(all(a.action == "noop" for a in actions))

    def test_empty_inputs(self):
        self.assertEqual(plan_unconfirmed_action([], []), [])
        self.assertEqual(plan_unconfirmed_action(None, None), [])

    def test_deterministic_order(self):
        signals = [_signal(pr="o/r#2"), _signal(pr="o/r#1")]
        first = plan_unconfirmed_action(signals, [])
        second = plan_unconfirmed_action(list(reversed(signals)), [])
        self.assertEqual(first, second)
        self.assertEqual([a.pr for a in first], ["o/r#1", "o/r#2"])

    def test_action_is_frozen_dataclass(self):
        action = PlannedAction("create", "infra", "m", "o/r#1", "why")
        self.assertEqual(action.action, "create")
        with self.assertRaises(Exception):
            action.action = "noop"  # type: ignore[misc]

    def test_label_constants(self):
        self.assertEqual(UNCONFIRMED_LABEL, "unconfirmed")


if __name__ == "__main__":
    unittest.main()
