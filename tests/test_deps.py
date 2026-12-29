"""Depends-on: парсинг маркеров и DFS-проверка графа зависимостей.

Покрывается контракт ``scripts/deps.py`` (T45):
  * парсинг ``Depends-on: #294, #296`` / ``owner/repo#30``, default_repo,
    нормализация, дедупликация, несколько строк, AND-список;
  * fenced-блоки и HTML-комментарии (в т.ч. многострочные) игнорируются;
  * malformed ref / пустой список после маркера -> invalid, а не «нет
    зависимости»;
  * done = closed + ``harness:done``; open/closed-без-лейбла -> pending;
  * ошибка API -> error (fail-closed); на publish-пути (tolerate=True)
    терпим только 404 по кросс-репо зависимости (warning), но 5xx/403/
    сетевые/неожиданные ошибки кросс-репо и cross-repo pending блокируют
    (state=error/pending, ok=False — merge при недоказанной зависимости
    запрещён);
  * invalid: цикл, self-dependency, PR вместо issue, cap глубины/узлов;
  * кэш payload'ов в рамках инстанса и ``clear_cache``;
  * ``dep_status_detail`` и свойства ``DepStatus``.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import GitHubError, HarnessError  # noqa: E402
from scripts.deps import (  # noqa: E402
    DONE_LABEL,
    DependencyChecker,
    DepParseResult,
    DepRef,
    DepStatus,
    dep_status_detail,
    parse_depends_on,
)

REPO = "o/core"


def issue_payload(
    number: int,
    *,
    state: str = "open",
    labels: tuple[str, ...] = (),
    body: str = "",
    pull_request: bool = False,
    string_labels: bool = False,
) -> dict:
    if string_labels:
        labels_payload = list(labels)
    else:
        labels_payload = [{"name": label} for label in labels]
    payload: dict = {
        "number": number,
        "state": state,
        "labels": labels_payload,
        "body": body,
    }
    if pull_request:
        payload["pull_request"] = {"url": "https://example.invalid/pr"}
    return payload


def done_payload(number: int, body: str = "") -> dict:
    return issue_payload(number, state="closed", labels=(DONE_LABEL,), body=body)


class FakeAPI:
    """get_issue по таблице payload'ов; исключение в таблице — ошибка API."""

    def __init__(self, issues: dict | None = None, errors: dict | None = None) -> None:
        self.issues = issues or {}
        self.errors = errors or {}
        self.calls: list[tuple[str, int]] = []

    def get_issue(self, repo: str, number: int):
        self.calls.append((repo, number))
        error = self.errors.get((repo, number))
        if error is not None:
            raise error
        return self.issues[(repo, number)]


class ParseDependsOnTest(unittest.TestCase):
    def test_single_and_multiple_local_refs(self) -> None:
        parsed = parse_depends_on("Depends-on: #294, #296", REPO)
        self.assertEqual(
            parsed.refs, [DepRef(REPO, 294), DepRef(REPO, 296)]
        )
        self.assertEqual(parsed.invalid, [])

    def test_cross_repo_ref_and_default_repo(self) -> None:
        parsed = parse_depends_on("Depends-on: owner/repo#30, #7", REPO)
        self.assertEqual(
            parsed.refs, [DepRef("owner/repo", 30), DepRef(REPO, 7)]
        )

    def test_marker_lines_accumulate_and_dedupe(self) -> None:
        body = (
            "Depends-on: #1, #2\n"
            "text\n"
            "- Depends-on: #2 #3\n"
            "DEPENDS-ON: o/r#4\n"
        )
        parsed = parse_depends_on(body, REPO)
        self.assertEqual(
            parsed.refs,
            [
                DepRef(REPO, 1),
                DepRef(REPO, 2),
                DepRef(REPO, 3),
                DepRef("o/r", 4),
            ],
        )

    def test_default_repo_is_normalized(self) -> None:
        parsed = parse_depends_on("Depends-on: #5", "  Owner/Repo/ ")
        self.assertEqual(parsed.refs, [DepRef("owner/repo", 5)])

    def test_cross_repo_name_is_normalized(self) -> None:
        parsed = parse_depends_on("Depends-on: Owner/My.Repo#9", REPO)
        self.assertEqual(parsed.refs, [DepRef("owner/my.repo", 9)])

    def test_tokens_may_be_wrapped_in_backticks_or_parens(self) -> None:
        parsed = parse_depends_on("Depends-on: `#1`, (#2), [#3]", REPO)
        self.assertEqual(
            parsed.refs, [DepRef(REPO, 1), DepRef(REPO, 2), DepRef(REPO, 3)]
        )

    def test_fenced_blocks_are_ignored(self) -> None:
        body = (
            "```\nDepends-on: #1\n```\n"
            "~~~\nDepends-on: #2\n~~~\n"
            "Depends-on: #3\n"
        )
        parsed = parse_depends_on(body, REPO)
        self.assertEqual(parsed.refs, [DepRef(REPO, 3)])

    def test_html_comments_are_ignored(self) -> None:
        body = (
            "<!-- Depends-on: #1 -->\n"
            "<!--\nDepends-on: #2\n-->\n"
            "Depends-on: #3\n"
        )
        parsed = parse_depends_on(body, REPO)
        self.assertEqual(parsed.refs, [DepRef(REPO, 3)])

    def test_comment_inside_fence_does_not_leak_state(self) -> None:
        body = "```\n<!--\n```\nDepends-on: #4\n"
        parsed = parse_depends_on(body, REPO)
        self.assertEqual(parsed.refs, [DepRef(REPO, 4)])

    def test_no_marker_is_empty_and_false(self) -> None:
        parsed = parse_depends_on("обычное тело без зависимостей", REPO)
        self.assertEqual(parsed.refs, [])
        self.assertEqual(parsed.invalid, [])
        self.assertFalse(parsed)

    def test_none_body_is_empty(self) -> None:
        self.assertFalse(parse_depends_on(None, REPO))

    def test_malformed_refs_are_invalid_not_absent(self) -> None:
        body = (
            "Depends-on: 294, #0, owner#1, "
            "https://github.com/o/r/issues/2, o/r#0, o/..#3\n"
        )
        parsed = parse_depends_on(body, REPO)
        self.assertEqual(parsed.refs, [])
        self.assertEqual(len(parsed.invalid), 6)
        self.assertTrue(parsed)

    def test_huge_ref_number_is_invalid_not_crash(self) -> None:
        """4300+ цифр: int() бросает ValueError по лимиту Python — это invalid."""
        huge = "9" * 5000
        for body in (f"Depends-on: #{huge}", f"Depends-on: owner/repo#{huge}"):
            with self.subTest(body=body[:24]):
                parsed = parse_depends_on(body, REPO)
                self.assertEqual(parsed.refs, [])
                self.assertEqual(len(parsed.invalid), 1)
                self.assertTrue(parsed)

    def test_empty_marker_list_is_invalid(self) -> None:
        parsed = parse_depends_on("Depends-on:\n", REPO)
        self.assertEqual(parsed.refs, [])
        self.assertEqual(parsed.invalid, ["Depends-on: (пустой список)"])

    def test_local_ref_without_default_repo_is_invalid(self) -> None:
        parsed = parse_depends_on("Depends-on: #5", "")
        self.assertEqual(parsed.refs, [])
        self.assertEqual(parsed.invalid, ["#5"])

    def test_valid_and_invalid_tokens_together(self) -> None:
        parsed = parse_depends_on("Depends-on: #1, garbage", REPO)
        self.assertEqual(parsed.refs, [DepRef(REPO, 1)])
        self.assertEqual(parsed.invalid, ["garbage"])

    def test_result_unpacks_like_tuple(self) -> None:
        refs, invalid = DepParseResult(refs=[DepRef(REPO, 1)], invalid=["x"])
        self.assertEqual(refs, [DepRef(REPO, 1)])
        self.assertEqual(invalid, ["x"])


class DependencyCheckerTest(unittest.TestCase):
    def check(self, body: str, api: FakeAPI, number: int = 1, **kwargs) -> DepStatus:
        tolerate = kwargs.pop("tolerate_cross_repo_errors", False)
        return DependencyChecker(api, **kwargs).check(
            REPO, number, body, tolerate_cross_repo_errors=tolerate
        )

    def test_done_requires_closed_and_done_label(self) -> None:
        api = FakeAPI(
            {
                (REPO, 2): done_payload(2),
                (REPO, 3): issue_payload(3, state="closed"),
                (REPO, 4): issue_payload(4, labels=(DONE_LABEL,)),
            }
        )
        self.assertEqual(self.check("Depends-on: #2", api).state, "ok")
        pending = self.check("Depends-on: #3", api)
        self.assertEqual(pending.state, "pending")
        self.assertEqual(pending.pending, [DepRef(REPO, 3)])
        open_done = self.check("Depends-on: #4", api)
        self.assertEqual(open_done.state, "pending")

    def test_string_labels_in_payload(self) -> None:
        api = FakeAPI(
            {(REPO, 2): issue_payload(2, state="closed", labels=(DONE_LABEL,), string_labels=True)}
        )
        self.assertEqual(self.check("Depends-on: #2", api).state, "ok")

    def test_and_semantics_all_must_be_done(self) -> None:
        api = FakeAPI(
            {
                (REPO, 2): done_payload(2),
                (REPO, 3): issue_payload(3),
            }
        )
        status = self.check("Depends-on: #2, #3", api)
        self.assertEqual(status.state, "pending")
        self.assertEqual(status.pending, [DepRef(REPO, 3)])
        self.assertEqual(status.refs, [DepRef(REPO, 2), DepRef(REPO, 3)])

    def test_transitive_pending_child_blocks_done_parent(self) -> None:
        api = FakeAPI(
            {
                (REPO, 2): done_payload(2, body="Depends-on: #3"),
                (REPO, 3): issue_payload(3),
            }
        )
        status = self.check("Depends-on: #2", api)
        self.assertEqual(status.state, "pending")
        self.assertEqual(status.pending, [DepRef(REPO, 3)])

    def test_api_error_is_fail_closed(self) -> None:
        api = FakeAPI(errors={(REPO, 2): GitHubError(502, "boom", "url")})
        status = self.check("Depends-on: #2", api)
        self.assertEqual(status.state, "error")
        self.assertTrue(status.blocking)
        self.assertTrue(status.errors)
        self.assertIn("o/core#2", status.errors[0])

    def test_unexpected_exception_is_fail_closed(self) -> None:
        api = FakeAPI(errors={(REPO, 2): RuntimeError("mock exploded")})
        status = self.check("Depends-on: #2", api)
        self.assertEqual(status.state, "error")
        self.assertIn("RuntimeError", status.errors[0])

    def test_non_dict_payload_is_error(self) -> None:
        api = FakeAPI({(REPO, 2): "not-a-dict"})
        status = self.check("Depends-on: #2", api)
        self.assertEqual(status.state, "error")

    def test_cross_repo_404_tolerated_on_publish_path(self) -> None:
        api = FakeAPI(errors={("o/other", 5): GitHubError(404, "no access", "url")})
        status = self.check(
            "Depends-on: o/other#5", api, tolerate_cross_repo_errors=True
        )
        self.assertEqual(status.state, "ok")
        self.assertTrue(status.ok)
        self.assertEqual(status.errors, [])
        self.assertTrue(status.warnings)
        self.assertEqual(len(api.calls), 1)
        # Без tolerate та же ошибка блокирует.
        blocked = self.check("Depends-on: o/other#5", api)
        self.assertEqual(blocked.state, "error")
        self.assertFalse(blocked.ok)
        self.assertTrue(blocked.blocking)

    def test_cross_repo_5xx_blocks_even_with_tolerate(self) -> None:
        # P1 core-audit5: 500 по кросс-репо зависимости при tolerate=True
        # не может гаситься в warning: зависимость не доказана -> fail-closed.
        api = FakeAPI(errors={("o/other", 5): GitHubError(500, "boom", "url")})
        status = self.check(
            "Depends-on: o/other#5", api, tolerate_cross_repo_errors=True
        )
        self.assertNotEqual(status.state, "ok")
        self.assertEqual(status.state, "error")
        self.assertFalse(status.ok)
        self.assertFalse(status.satisfied)
        self.assertTrue(status.blocking)
        self.assertTrue(status.errors)
        self.assertIn("o/other#5", status.errors[0])
        self.assertIn("500", status.errors[0])
        self.assertEqual(status.warnings, [])

    def test_cross_repo_non_404_errors_block_even_with_tolerate(self) -> None:
        for exc, needle in (
            (GitHubError(502, "bad gateway", "url"), "502"),
            (GitHubError(403, "forbidden", "url"), "403"),
            (GitHubError(429, "rate limit", "url"), "429"),
            (RuntimeError("mock exploded"), "RuntimeError"),
            (HarnessError("api down"), "api down"),
        ):
            with self.subTest(exc=needle):
                api = FakeAPI(errors={("o/other", 5): exc})
                status = self.check(
                    "Depends-on: o/other#5", api, tolerate_cross_repo_errors=True
                )
                self.assertEqual(status.state, "error")
                self.assertFalse(status.ok)
                self.assertTrue(status.blocking)
                self.assertTrue(status.errors)
                self.assertIn("o/other#5", status.errors[0])
                self.assertIn(needle, status.errors[0])
                self.assertEqual(status.warnings, [])

    def test_cross_repo_normal_200_ok_still_works_with_tolerate(self) -> None:
        api = FakeAPI({("o/other", 5): done_payload(5)})
        status = self.check(
            "Depends-on: o/other#5", api, tolerate_cross_repo_errors=True
        )
        self.assertEqual(status.state, "ok")
        self.assertTrue(status.ok)
        self.assertEqual(status.errors, [])
        self.assertEqual(status.warnings, [])

    def test_same_repo_error_blocks_even_with_tolerate(self) -> None:
        api = FakeAPI(errors={(REPO, 5): GitHubError(500, "boom", "url")})
        status = self.check(
            "Depends-on: #5", api, tolerate_cross_repo_errors=True
        )
        self.assertEqual(status.state, "error")

    def test_same_repo_404_blocks_even_with_tolerate(self) -> None:
        api = FakeAPI(errors={(REPO, 5): GitHubError(404, "not found", "url")})
        status = self.check(
            "Depends-on: #5", api, tolerate_cross_repo_errors=True
        )
        self.assertEqual(status.state, "error")
        self.assertFalse(status.ok)
        self.assertTrue(status.errors)
        self.assertEqual(status.warnings, [])

    def test_cross_repo_500_alongside_404_blocks(self) -> None:
        api = FakeAPI(
            errors={
                ("o/other", 5): GitHubError(404, "no access", "url"),
                ("o/other", 6): GitHubError(500, "boom", "url"),
            }
        )
        status = self.check(
            "Depends-on: o/other#5, o/other#6",
            api,
            tolerate_cross_repo_errors=True,
        )
        self.assertEqual(status.state, "error")
        self.assertFalse(status.ok)
        self.assertTrue(status.errors)
        self.assertTrue(status.warnings)

    def test_cross_repo_pending_still_blocks_with_tolerate(self) -> None:
        api = FakeAPI({("o/other", 5): issue_payload(5)})
        status = self.check(
            "Depends-on: o/other#5", api, tolerate_cross_repo_errors=True
        )
        self.assertEqual(status.state, "pending")
        self.assertEqual(status.pending, [DepRef("o/other", 5)])

    def test_self_dependency_is_invalid(self) -> None:
        api = FakeAPI({})
        status = self.check("Depends-on: #1", api, number=1)
        self.assertEqual(status.state, "invalid")
        self.assertEqual(api.calls, [])
        self.assertIn("self-dependency", status.invalid[0])

    def test_cycle_not_through_root_is_invalid(self) -> None:
        api = FakeAPI(
            {
                (REPO, 2): issue_payload(2, body="Depends-on: #3"),
                (REPO, 3): issue_payload(3, body="Depends-on: #2"),
            }
        )
        status = self.check("Depends-on: #2", api, number=1)
        self.assertEqual(status.state, "invalid")
        self.assertTrue(any("cycle" in item for item in status.invalid))

    def test_depth_cap_is_invalid(self) -> None:
        api = FakeAPI(
            {
                (REPO, 2): issue_payload(2, body="Depends-on: #3"),
                (REPO, 3): issue_payload(3, body="Depends-on: #4"),
                (REPO, 4): issue_payload(4),
            }
        )
        status = self.check("Depends-on: #2", api, max_depth=1)
        self.assertEqual(status.state, "invalid")
        self.assertTrue(any("глубина" in item for item in status.invalid))

    def test_nodes_cap_is_invalid(self) -> None:
        api = FakeAPI(
            {
                (REPO, 2): issue_payload(2),
                (REPO, 3): issue_payload(3),
            }
        )
        status = self.check("Depends-on: #2, #3", api, max_nodes=1)
        self.assertEqual(status.state, "invalid")
        self.assertTrue(any("узлов" in item for item in status.invalid))

    def test_pull_request_payload_is_invalid(self) -> None:
        api = FakeAPI({(REPO, 2): issue_payload(2, pull_request=True)})
        status = self.check("Depends-on: #2", api)
        self.assertEqual(status.state, "invalid")
        self.assertIn("pull request", status.invalid[0])

    def test_malformed_child_body_is_invalid(self) -> None:
        api = FakeAPI({(REPO, 2): done_payload(2, body="Depends-on: garbage")})
        status = self.check("Depends-on: #2", api)
        self.assertEqual(status.state, "invalid")
        self.assertTrue(any("o/core#2" in item for item in status.invalid))

    def test_huge_child_ref_is_invalid_not_crash(self) -> None:
        """Огромный номер в теле зависимости не должен ронять check() трейсбеком."""
        api = FakeAPI({(REPO, 2): issue_payload(2, body="Depends-on: #" + "9" * 5000)})
        status = self.check("Depends-on: #2", api)
        self.assertEqual(status.state, "invalid")
        self.assertTrue(any("o/core#2" in item for item in status.invalid))

    def test_priority_invalid_over_error_over_pending(self) -> None:
        api = FakeAPI(
            {
                (REPO, 2): issue_payload(2),
                (REPO, 4): issue_payload(4, pull_request=True),
            },
            errors={(REPO, 3): GitHubError(500, "boom", "url")},
        )
        status = self.check("Depends-on: #2, #3, #4", api)
        self.assertEqual(status.state, "invalid")

        api = FakeAPI(
            {(REPO, 2): issue_payload(2)},
            errors={(REPO, 3): GitHubError(500, "boom", "url")},
        )
        self.assertEqual(self.check("Depends-on: #2, #3", api).state, "error")

    def test_cache_is_per_instance_and_clearable(self) -> None:
        api = FakeAPI({(REPO, 2): done_payload(2)})
        checker = DependencyChecker(api)
        self.assertEqual(checker.check(REPO, 1, "Depends-on: #2").state, "ok")
        self.assertEqual(checker.check(REPO, 1, "Depends-on: #2").state, "ok")
        self.assertEqual(api.calls, [(REPO, 2)])
        checker.clear_cache()
        self.assertEqual(checker.check(REPO, 1, "Depends-on: #2").state, "ok")
        self.assertEqual(api.calls, [(REPO, 2), (REPO, 2)])

    def test_shared_cache_between_instances(self) -> None:
        api = FakeAPI({(REPO, 2): done_payload(2)})
        first = DependencyChecker(api)
        first.check(REPO, 1, "Depends-on: #2")
        second = DependencyChecker(api, cache=first._cache)
        second.check(REPO, 1, "Depends-on: #2")
        self.assertEqual(api.calls, [(REPO, 2)])

    def test_falls_back_to_get_without_get_issue(self) -> None:
        class GetOnly:
            def __init__(self) -> None:
                self.paths: list[str] = []

            def get(self, path: str) -> dict:
                self.paths.append(path)
                return done_payload(2)

        api = GetOnly()
        status = DependencyChecker(api).check(REPO, 1, "Depends-on: #2")
        self.assertEqual(status.state, "ok")
        self.assertEqual(api.paths, ["/repos/o/core/issues/2"])

    def test_check_issue_alias_reads_number_and_body(self) -> None:
        api = FakeAPI({(REPO, 2): done_payload(2)})
        checker = DependencyChecker(api)
        status = checker.check_issue(
            {"number": 1, "body": "Depends-on: #2"}, REPO
        )
        self.assertEqual(status.state, "ok")
        self.assertEqual(checker.evaluate(REPO, 1, "Depends-on: #2").state, "ok")
        self.assertEqual(checker.status_for(REPO, 1, "Depends-on: #2").state, "ok")


class DepStatusTest(unittest.TestCase):
    def test_properties(self) -> None:
        ok = DepStatus()
        self.assertTrue(ok.ok)
        self.assertTrue(ok.satisfied)
        self.assertFalse(ok.blocking)
        pending = DepStatus(state="pending", pending=[DepRef(REPO, 2)])
        self.assertFalse(pending.ok)
        self.assertFalse(pending.satisfied)
        self.assertTrue(pending.blocking)

    def test_detail_lines(self) -> None:
        self.assertEqual(DepStatus().detail(), "нет Depends-on")
        done = DepStatus(refs=[DepRef(REPO, 2)])
        self.assertEqual(done.detail(), "все зависимости выполнены")
        pending = DepStatus(state="pending", pending=[DepRef(REPO, 2)])
        self.assertIn("ожидаются: o/core#2", pending.detail())
        invalid = DepStatus(state="invalid", invalid=["bad ref"])
        self.assertIn("invalid Depends-on: bad ref", invalid.detail())
        error = DepStatus(state="error", errors=["o/core#2: boom"])
        self.assertIn("ошибка API: o/core#2: boom", error.detail())
        self.assertIn(
            "предупреждения",
            DepStatus(state="pending", warnings=["w"]).detail(),
        )

    def test_dep_status_detail_truncates(self) -> None:
        status = DepStatus(state="pending", pending=[DepRef(REPO, 123456789)])
        short = dep_status_detail(status, limit=10)
        self.assertLessEqual(len(short), 10)
        self.assertTrue(short.endswith("…"))
        self.assertEqual(dep_status_detail(status, limit=1000), status.detail())


if __name__ == "__main__":
    unittest.main()
