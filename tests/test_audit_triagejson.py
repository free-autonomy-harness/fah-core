"""Triage-ответ модели: лимиты json.loads не должны обходить fail-closed.

Контракт parse_triage_response: «любое отклонение → None». ValueError на
int >4300 цифр и RecursionError на глубокой вложенности раньше вылетали
трейсбеком мимо этого контракта.
"""
from __future__ import annotations

import unittest

from scripts.dispatch import parse_triage_response


class TriageJsonLimitsTest(unittest.TestCase):
    def test_huge_int_returns_none(self) -> None:
        raw = '{"action": "clarify", "n": ' + "9" * 5000 + "}"
        self.assertIsNone(parse_triage_response(raw))

    def test_deeply_nested_returns_none(self) -> None:
        self.assertIsNone(parse_triage_response("[" * 100_000 + "]" * 100_000))

    def test_valid_response_still_parses(self) -> None:
        parsed = parse_triage_response(
            '{"action": "clarify", "target": "target:kernel-merge", "labels": ["allow-deps"]}'
        )
        self.assertEqual(
            parsed,
            {
                "action": "clarify",
                "target": "kernel-merge",
                "repo_name": "",
                "labels": ["allow-deps"],
            },
        )


if __name__ == "__main__":
    unittest.main()
