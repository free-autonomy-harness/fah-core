"""review-fix: repository_dispatch от merger'а (fah-core#376, владелец 2026-12-20).

Покрывается контракт core-стороны:
  * строгая валидация payload (owner/name, pr>0 int, 40 hex SHA, безопасная
    ветка, лимиты spec, секретоподобные строки отклоняются без эха значения);
  * capped -> запуск не выполняется;
  * дедуп по head_sha и cap 2 запуска на PR (ledger в комментарии PR);
  * запуск -- repository_dispatch type review-fix в fah-work с canonical
    client_payload ({repo, pr, head_sha, head_ref, base_sha, spec}, work#80);
  * нет прав на fah-work -> явный отказ без имитации успеха;
  * значения из env/payload никогда не попадают в лог.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import dispatch  # noqa: E402
from scripts.common import GitHubError  # noqa: E402

BOT = "free-autonomy-harness-bot[bot]"
REPO = "free-autonomy-harness/fah-work"
HEAD = "a" * 40
BASE = "b" * 40
OTHER_HEAD = "c" * 40


def valid_payload() -> dict:
    return {
        "repo": REPO,
        "pr": 42,
        "head_sha": HEAD,
        "head_ref": "feat/review-fix",
        "base_sha": BASE,
        "spec": {
            "title": "Fix review findings",
            "summary": "Ревьюер нашёл проблемы в publish.",
            "points": ["Поправить guard", "Добавить тест"],
            "instruction": "Исправь замечания и запусти тесты.",
            "capped": False,
            "review_run_id": 12345,
            "details_url": "https://github.com/free-autonomy-harness/fah-verify/actions/runs/1",
        },
    }


def with_spec(**changes) -> dict:
    data = valid_payload()
    data["spec"].update(changes)
    return data


def merger_payload(**changes) -> dict:
    """Точная форма review_fix_spec из fah-manage-settings#138."""
    data = {
        "version": 1,
        "kind": "review-fix-spec",
        "emitted": True,
        "repo": REPO,
        "pr": 42,
        "head_sha": HEAD,
        "head_ref": "feat/review-fix",
        "review_run_id": 12345,
        "review_details_url": (
            "https://github.com/free-autonomy-harness/fah-verify/actions/runs/1"
        ),
        "title": "meta-review: reject",
        "summary": "Verdict: reject\n\n- Поправить guard\n- Добавить тест",
        "points": ["- Поправить guard", "- Добавить тест"],
        "signal_ordinal": 1,
        "cap": 2,
        "capped": False,
        "instruction": "Тот же SHA не повторять: дай новый head.",
        "action": "spec-only",
    }
    data.update(changes)
    return data


def ledger_comment(runs: list[dict], *, bot: str = BOT, comment_id: int = 7) -> dict:
    body = (
        "ledger\n\n"
        f"{dispatch.REVIEW_FIX_MARKER}\n```json\n"
        f"{json.dumps({'runs': runs})}\n```\n"
    )
    return {"id": comment_id, "user": {"login": bot}, "body": body}


class ValidateReviewFixPayloadTest(unittest.TestCase):
    def validate(self, payload: dict) -> dict:
        return dispatch.validate_review_fix_payload(payload)

    def assert_rejected(self, payload: dict, field: str) -> str:
        with self.assertRaises(dispatch.ReviewFixPayloadError) as ctx:
            self.validate(payload)
        self.assertIn(field, str(ctx.exception))
        return str(ctx.exception)

    def test_valid_payload_is_normalized(self) -> None:
        request = self.validate(valid_payload())
        self.assertEqual(
            set(request), {"repo", "pr", "head_sha", "head_ref", "base_sha", "spec"}
        )
        self.assertEqual(request["repo"], REPO)
        self.assertEqual(request["pr"], 42)
        self.assertEqual(request["head_sha"], HEAD)
        self.assertEqual(request["spec"]["review_run_id"], 12345)
        self.assertEqual(
            request["spec"]["details_url"],
            "https://github.com/free-autonomy-harness/fah-verify/actions/runs/1",
        )

    def test_nullable_spec_fields(self) -> None:
        request = self.validate(with_spec(review_run_id=None, details_url=None))
        self.assertIsNone(request["spec"]["review_run_id"])
        self.assertIsNone(request["spec"]["details_url"])

    def test_payload_must_be_object(self) -> None:
        for payload in (None, [], "x", 1):
            with self.assertRaises(dispatch.ReviewFixPayloadError):
                self.validate(payload)  # type: ignore[arg-type]

    def test_non_string_keys_rejected(self) -> None:
        with self.assertRaises(dispatch.ReviewFixPayloadError) as ctx:
            self.validate({1: "x", "repo": REPO})  # type: ignore[dict-item]
        self.assertIn("payload keys", str(ctx.exception))

    def test_unknown_and_missing_payload_keys(self) -> None:
        extra = valid_payload()
        extra["extra"] = 1
        self.assert_rejected(extra, "payload keys")
        missing = valid_payload()
        missing.pop("head_ref")
        self.assert_rejected(missing, "payload keys")

    def test_repo_must_be_owner_name(self) -> None:
        for repo in (
            "no-slash",
            "a/b/c",
            "/repo",
            "owner/",
            "own er/repo",
            "owner/..",
            "owner/repo.git",
            "owner/-bad",
        ):
            with self.subTest(repo=repo):
                data = valid_payload()
                data["repo"] = repo
                self.assert_rejected(data, "repo")

    def test_pr_must_be_positive_int(self) -> None:
        for pr in (0, -1, True, "42", 1.5, None):
            with self.subTest(pr=pr):
                data = valid_payload()
                data["pr"] = pr
                self.assert_rejected(data, "pr")

    def test_sha_must_be_40_lowercase_hex(self) -> None:
        for sha in (
            "a" * 39,
            "a" * 41,
            "A" * 40,
            "g" * 40,
            "",
            None,
            123,
        ):
            with self.subTest(sha=sha):
                data = valid_payload()
                data["head_sha"] = sha
                self.assert_rejected(data, "head_sha")
                data = valid_payload()
                data["base_sha"] = sha
                self.assert_rejected(data, "base_sha")

    def test_head_ref_must_be_safe_branch(self) -> None:
        self.assertEqual(
            dispatch.validate_review_fix_payload(
                dict(valid_payload(), head_ref="fix/review-fix_2.0")
            )["head_ref"],
            "fix/review-fix_2.0",
        )
        for ref in (
            "",
            "a b",
            "a..b",
            "a~1",
            "a^",
            "a:b",
            "a?",
            "a*",
            "a[",
            "a\\b",
            "-leading",
            ".dot",
            "a//b",
            "a/",
            "/a",
            "a/./b",
            "a/.hidden",
            "a/b.lock",
            "a@{1}",
            "@",
            "a\x01b",
            "a" * 256,
        ):
            with self.subTest(ref=ref):
                data = valid_payload()
                data["head_ref"] = ref
                self.assert_rejected(data, "head_ref")

    def test_summary_limit(self) -> None:
        self.validate(with_spec(summary="x" * dispatch.REVIEW_FIX_SUMMARY_LIMIT))
        self.assert_rejected(
            with_spec(summary="x" * (dispatch.REVIEW_FIX_SUMMARY_LIMIT + 1)),
            "spec.summary",
        )

    def test_summary_may_be_empty(self) -> None:
        self.assertEqual(self.validate(with_spec(summary=""))["spec"]["summary"], "")

    def test_points_limit_and_shape(self) -> None:
        points = [f"point {i}" for i in range(dispatch.REVIEW_FIX_POINTS_LIMIT)]
        self.assertEqual(
            len(self.validate(with_spec(points=points))["spec"]["points"]),
            dispatch.REVIEW_FIX_POINTS_LIMIT,
        )
        self.assert_rejected(with_spec(points=points + ["overflow"]), "spec.points")
        self.assert_rejected(with_spec(points="nope"), "spec.points")
        self.assert_rejected(with_spec(points=[1]), "spec.points[0]")
        self.assert_rejected(with_spec(points=[""]), "spec.points[0]")

    def test_spec_keys_and_types(self) -> None:
        data = valid_payload()
        data["spec"].pop("instruction")
        self.assert_rejected(data, "spec keys")
        data = valid_payload()
        data["spec"]["extra"] = True
        self.assert_rejected(data, "spec keys")
        self.assert_rejected(with_spec(capped="false"), "spec.capped")
        self.assert_rejected(with_spec(capped=1), "spec.capped")
        self.assert_rejected(with_spec(title=""), "spec.title")
        self.assert_rejected(with_spec(instruction=42), "spec.instruction")
        self.assert_rejected(with_spec(review_run_id=0), "spec.review_run_id")
        self.assert_rejected(with_spec(review_run_id=True), "spec.review_run_id")
        self.assert_rejected(with_spec(details_url="ftp://example.com/x"), "spec.details_url")
        self.assert_rejected(with_spec(details_url="https://example.com/a b"), "spec.details_url")

    def test_secret_like_strings_rejected_without_echo(self) -> None:
        # Значения собираются в рантайме: литерал токена в исходнике PR
        # ловится gitleaks guard'а, хотя это всего лишь тестовая фикстура.
        secrets = [
            "gh" + "p_" + "A" * 30,
            "github" + "_pat_" + "B" * 30,
            "nv" + "api-" + "c" * 30,
            "s" + "k-" + "d" * 24,
            "-" * 5 + "BEGIN RSA PRIVATE KEY" + "-" * 5,
            "SUBQ_API" + "_KEY: dump",
            "APP_PRIVATE" + "_KEY=abc",
            "token" + "=" + "abcdef123456",
            "Bear" + "er abcdefghijklmnop",
        ]
        for secret in secrets:
            with self.subTest(secret=secret[:20]):
                message = self.assert_rejected(with_spec(summary=secret), "spec.summary")
                self.assertNotIn(secret, message)
                self.assertNotIn(secret[-10:], message)

    def test_env_secret_value_rejected(self) -> None:
        value = "z" * 24
        with mock.patch.dict(os.environ, {"DEMO_API_KEY": value}):
            message = self.assert_rejected(
                with_spec(instruction=f"старый ключ {value} больше не работает"),
                "spec.instruction",
            )
        self.assertNotIn(value, message)

    def test_control_characters_rejected(self) -> None:
        self.assert_rejected(with_spec(title="a\x00b"), "spec.title")

    def test_points_field_name_limits(self) -> None:
        self.assert_rejected(
            with_spec(points=["x" * (dispatch.REVIEW_FIX_POINT_LIMIT + 1)]),
            "spec.points[0]",
        )


class MergerShapeReviewFixTest(unittest.TestCase):
    """Merger review_fix_spec (#138) нормализуется в canonical без ослабления."""

    def setUp(self) -> None:
        self.api = mock.Mock()
        self.api.get_variable.return_value = None
        self.api.issue_comments.return_value = []
        self.api.comment.return_value = {"id": 99}
        self.api.default_branch.return_value = "main"
        self.logs: list[str] = []
        patcher = mock.patch.dict(os.environ, {"HARNESS_BOT_LOGIN": BOT})
        patcher.start()
        self.addCleanup(patcher.stop)
        log_patcher = mock.patch.object(dispatch, "log", side_effect=self.logs.append)
        log_patcher.start()
        self.addCleanup(log_patcher.stop)

    def validate(self, payload: dict) -> dict:
        return dispatch.validate_review_fix_payload(payload)

    def assert_rejected(self, payload, field: str) -> str:
        with self.assertRaises(dispatch.ReviewFixPayloadError) as ctx:
            self.validate(payload)
        self.assertIn(field, str(ctx.exception))
        return str(ctx.exception)

    def handle(self, payload) -> int:
        return dispatch.handle_review_fix(self.api, "o/r", "o/fah-work", payload)

    def test_merger_shape_maps_to_canonical(self) -> None:
        merger = merger_payload()
        request = self.validate(merger)
        self.assertEqual(
            set(request), {"repo", "pr", "head_sha", "head_ref", "base_sha", "spec"}
        )
        self.assertEqual(request["repo"], REPO)
        self.assertEqual(request["pr"], 42)
        self.assertEqual(request["head_sha"], HEAD)
        self.assertEqual(request["head_ref"], "feat/review-fix")
        # base_sha merger не шлёт -> честный head_sha PR, не выдумка.
        self.assertEqual(request["base_sha"], HEAD)
        self.assertEqual(request["spec"]["title"], "meta-review: reject")
        self.assertEqual(request["spec"]["summary"], merger["summary"])
        self.assertEqual(request["spec"]["points"], merger["points"])
        self.assertEqual(request["spec"]["instruction"], merger["instruction"])
        self.assertFalse(request["spec"]["capped"])
        self.assertEqual(request["spec"]["review_run_id"], 12345)
        self.assertEqual(
            request["spec"]["details_url"], merger["review_details_url"]
        )

    def test_explicit_base_sha_wins(self) -> None:
        request = self.validate(merger_payload(base_sha=BASE))
        self.assertEqual(request["base_sha"], BASE)

    def test_title_falls_back_to_first_summary_line(self) -> None:
        merger = merger_payload(title="", summary="Первая строка\nвторая")
        self.assertEqual(self.validate(merger)["spec"]["title"], "Первая строка")

    def test_missing_base_and_head_fails_closed(self) -> None:
        merger = merger_payload(head_sha=None)
        message = self.assert_rejected(merger, "base_sha")
        self.assertNotIn(HEAD, message)

    def test_empty_details_url_becomes_null(self) -> None:
        request = self.validate(merger_payload(review_details_url=""))
        self.assertIsNone(request["spec"]["details_url"])

    def test_garbage_merger_shape_rejected(self) -> None:
        cases = [
            ("emitted", {"emitted": False}),
            ("kind", {"kind": "canonical"}),
            ("version", {"version": 2}),
            ("cap", {"cap": 0}),
            ("signal_ordinal", {"signal_ordinal": 0}),
            ("capped", {"capped": "false"}),
            ("action", {"action": "weird"}),
            ("action", {"action": ["spec-only"]}),
            ("title", {"title": 1}),
            ("summary", {"summary": None}),
        ]
        for field, changes in cases:
            with self.subTest(field=field, changes=changes):
                self.assert_rejected(merger_payload(**changes), field)

    def test_version_and_cap_reject_bool(self) -> None:
        self.assert_rejected(merger_payload(version=True), "version")
        self.assert_rejected(merger_payload(version=1.0), "version")
        self.assert_rejected(merger_payload(cap=True), "cap")
        self.assert_rejected(merger_payload(signal_ordinal=True), "signal_ordinal")

    def test_action_must_agree_with_capped(self) -> None:
        self.assert_rejected(
            merger_payload(capped=True, action="spec-only"), "action"
        )
        self.assert_rejected(
            merger_payload(capped=False, action="cap-reached"), "action"
        )

    def test_unknown_and_missing_merger_keys_rejected(self) -> None:
        self.assert_rejected(merger_payload(extra=1), "merger payload keys")
        missing = merger_payload()
        missing.pop("points")
        self.assert_rejected(missing, "merger payload keys")
        # canonical-ключ не может подмешаться в merger-форму.
        self.assert_rejected(
            merger_payload(spec=valid_payload()["spec"]), "merger payload keys"
        )

    def test_merger_values_still_pass_canonical_strictness(self) -> None:
        self.assert_rejected(merger_payload(repo="no-slash"), "repo")
        self.assert_rejected(merger_payload(pr=True), "pr")
        self.assert_rejected(merger_payload(head_sha="A" * 40), "head_sha")
        self.assert_rejected(merger_payload(head_ref="a..b"), "head_ref")
        self.assert_rejected(merger_payload(points=[""]), "spec.points[0]")

    def test_merger_secret_like_string_rejected_without_echo(self) -> None:
        secret = "gh" + "p_" + "A" * 30
        message = self.assert_rejected(
            merger_payload(summary=f"найдено {secret}"), "spec.summary"
        )
        self.assertNotIn(secret, message)
        self.assertNotIn(secret[-10:], message)
        self.assertNotIn(secret, "\n".join(self.logs))

    def test_canonical_shape_passes_through_unchanged(self) -> None:
        canonical = valid_payload()
        self.assertIs(
            dispatch.normalize_review_fix_payload(canonical), canonical
        )

    def test_capped_merger_spec_does_not_launch(self) -> None:
        self.assertEqual(
            self.handle(merger_payload(capped=True, action="cap-reached")), 0
        )
        self.api.issue_comments.assert_not_called()
        self.api.post.assert_not_called()
        self.assertIn("capped=true", "\n".join(self.logs))

    def test_merger_shape_dispatches_normalized_payload(self) -> None:
        self.assertEqual(self.handle(merger_payload()), 0)
        self.api.post.assert_called_once()
        path, event = self.api.post.call_args[0]
        self.assertEqual(path, "/repos/o/fah-work/dispatches")
        self.assertEqual(event["event_type"], "review-fix")
        payload = event["client_payload"]
        self.assertEqual(payload["repo"], REPO)
        self.assertEqual(payload["pr"], 42)
        self.assertEqual(payload["head_sha"], HEAD)
        self.assertEqual(payload["head_ref"], "feat/review-fix")
        # base_sha merger не шлёт -> честный head_sha PR, не выдумка.
        self.assertEqual(payload["base_sha"], HEAD)
        self.assertEqual(payload["spec"]["title"], "meta-review: reject")
        self.assertEqual(payload["spec"]["points"][0], "- Поправить guard")

    def test_merger_rejection_does_not_leak(self) -> None:
        secret = "nv" + "api-" + "z" * 30
        self.assertEqual(self.handle(merger_payload(title=secret)), 1)
        self.api.post.assert_not_called()
        self.assertNotIn(secret, "\n".join(self.logs))


class ReviewFixLedgerTest(unittest.TestCase):
    def test_no_ledger_is_empty(self) -> None:
        self.assertEqual(dispatch.review_fix_ledger([]), {"runs": []})

    def test_foreign_author_marker_ignored(self) -> None:
        comments = [ledger_comment([], bot="someone")]
        self.assertEqual(dispatch.review_fix_ledger(comments, BOT), {"runs": []})

    def test_parses_runs(self) -> None:
        comments = [
            ledger_comment(
                [{"head_sha": HEAD, "state": "launched", "at": "2026-12-20T00:00:00Z"}]
            )
        ]
        ledger = dispatch.review_fix_ledger(comments, BOT)
        self.assertEqual(
            ledger["runs"],
            [{"head_sha": HEAD, "state": "launched", "at": "2026-12-20T00:00:00Z"}],
        )

    def test_corrupt_ledger_fails_closed(self) -> None:
        corrupt = [
            {
                "id": 1,
                "user": {"login": BOT},
                "body": f"{dispatch.REVIEW_FIX_MARKER}\n```json\nnot-json\n```\n",
            }
        ]
        with self.assertRaises(dispatch.ReviewFixPayloadError):
            dispatch.review_fix_ledger(corrupt, BOT)
        bad_state = [ledger_comment([{"head_sha": HEAD, "state": "weird"}])]
        with self.assertRaises(dispatch.ReviewFixPayloadError):
            dispatch.review_fix_ledger(bad_state, BOT)

    def test_decision(self) -> None:
        empty = {"runs": []}
        self.assertEqual(dispatch.review_fix_decision(empty, HEAD), "launch")
        same = {"runs": [{"head_sha": HEAD, "state": "launched"}]}
        self.assertEqual(dispatch.review_fix_decision(same, HEAD), "duplicate")
        dispatching = {"runs": [{"head_sha": HEAD, "state": "dispatching"}]}
        self.assertEqual(dispatch.review_fix_decision(dispatching, HEAD), "duplicate")
        failed = {"runs": [{"head_sha": HEAD, "state": "failed"}]}
        self.assertEqual(dispatch.review_fix_decision(failed, HEAD), "launch")
        full = {
            "runs": [
                {"head_sha": HEAD, "state": "launched"},
                {"head_sha": OTHER_HEAD, "state": "launched"},
            ]
        }
        self.assertEqual(dispatch.review_fix_decision(full, "d" * 40), "capped")


class HandleReviewFixTest(unittest.TestCase):
    def setUp(self) -> None:
        self.api = mock.Mock()
        self.api.get_variable.return_value = None
        self.api.issue_comments.return_value = []
        self.api.comment.return_value = {"id": 99}
        self.logs: list[str] = []
        patcher = mock.patch.dict(os.environ, {"HARNESS_BOT_LOGIN": BOT})
        patcher.start()
        self.addCleanup(patcher.stop)
        log_patcher = mock.patch.object(dispatch, "log", side_effect=self.logs.append)
        log_patcher.start()
        self.addCleanup(log_patcher.stop)

    def handle(self, payload) -> int:
        return dispatch.handle_review_fix(self.api, "o/r", "o/fah-work", payload)

    def dispatched_event(self) -> tuple[str, dict]:
        self.api.post.assert_called_once()
        return self.api.post.call_args[0]

    def test_dispatches_repository_event_with_contract_payload(self) -> None:
        self.assertEqual(self.handle(valid_payload()), 0)
        path, event = self.dispatched_event()
        self.assertEqual(path, "/repos/o/fah-work/dispatches")
        self.assertEqual(event["event_type"], "review-fix")
        self.assertEqual(
            event["client_payload"],
            dispatch.validate_review_fix_payload(valid_payload()),
        )
        self.assertEqual(
            set(event["client_payload"]),
            {"repo", "pr", "head_sha", "head_ref", "base_sha", "spec"},
        )

    def test_capped_spec_does_not_launch(self) -> None:
        self.assertEqual(self.handle(with_spec(capped=True)), 0)
        self.api.issue_comments.assert_not_called()
        self.api.post.assert_not_called()
        self.assertIn("capped=true", "\n".join(self.logs))

    def test_duplicate_head_sha_does_not_launch(self) -> None:
        self.api.issue_comments.return_value = [
            ledger_comment([{"head_sha": HEAD, "state": "launched"}])
        ]
        self.assertEqual(self.handle(valid_payload()), 0)
        self.api.post.assert_not_called()
        self.assertIn("дедуп", "\n".join(self.logs))

    def test_cap_two_runs_per_pr(self) -> None:
        self.api.issue_comments.return_value = [
            ledger_comment(
                [
                    {"head_sha": OTHER_HEAD, "state": "launched"},
                    {"head_sha": "d" * 40, "state": "launched"},
                ]
            )
        ]
        self.assertEqual(self.handle(valid_payload()), 0)
        self.api.post.assert_not_called()
        self.assertIn("cap 2", "\n".join(self.logs))

    def test_unknown_repo_refused(self) -> None:
        data = valid_payload()
        data["repo"] = "nobody/unknown-repo"
        self.assertEqual(self.handle(data), 1)
        self.api.post.assert_not_called()

    def test_invalid_payload_refused(self) -> None:
        data = valid_payload()
        data["head_sha"] = "not-a-sha"
        self.assertEqual(self.handle(data), 1)
        self.api.issue_comments.assert_not_called()
        self.api.post.assert_not_called()

    def test_ledger_read_failure_fails_closed(self) -> None:
        self.api.issue_comments.side_effect = GitHubError(500, "boom", "u")
        self.assertEqual(self.handle(valid_payload()), 1)
        self.api.post.assert_not_called()

    def test_ledger_write_failure_prevents_dispatch(self) -> None:
        self.api.comment.side_effect = GitHubError(500, "boom", "u")
        self.assertEqual(self.handle(valid_payload()), 1)
        self.api.post.assert_not_called()

    def test_success_writes_ledger_dispatching_then_launched(self) -> None:
        self.assertEqual(self.handle(valid_payload()), 0)
        # Ledger: создан (dispatching) и обновлён до launched после dispatch.
        self.api.comment.assert_called_once()
        self.assertIn('"state": "dispatching"', self.api.comment.call_args[0][2])
        self.api.update_comment.assert_called_once()
        self.assertIn('"state": "launched"', self.api.update_comment.call_args[0][2])
        self.assertIn("dispatched", "\n".join(self.logs))

    def test_forbidden_dispatch_is_explicit_failure(self) -> None:
        self.api.post.side_effect = GitHubError(
            403, "Resource not accessible by integration", "https://api.github.com/x"
        )
        self.assertEqual(self.handle(valid_payload()), 1)
        self.api.update_comment.assert_called_once()
        self.assertIn('"state": "failed"', self.api.update_comment.call_args[0][2])
        text = "\n".join(self.logs)
        self.assertIn("403", text)
        self.assertIn("нет прав", text)
        self.assertNotIn("dispatched", text)

    def test_no_issue_mutations(self) -> None:
        self.assertEqual(self.handle(valid_payload()), 0)
        for method in (
            "patch",
            "put",
            "delete",
            "add_labels",
            "set_labels",
            "remove_label",
            "ensure_label",
            "create_issue",
        ):
            getattr(self.api, method).assert_not_called()
        # Единственная запись в core-репо -- ledger-комментарий PR с маркером;
        # event review-fix уходит только в fah-work.
        self.api.comment.assert_called_once()
        self.assertIn(dispatch.REVIEW_FIX_MARKER, self.api.comment.call_args[0][2])
        self.assertEqual(
            self.api.post.call_args[0][0], "/repos/o/fah-work/dispatches"
        )

    def test_payload_values_are_not_logged(self) -> None:
        payload = valid_payload()
        payload["spec"]["summary"] = "уникальная-сводка-9f8e"
        payload["spec"]["instruction"] = "уникальная-инструкция-7c6d"
        self.assertEqual(self.handle(payload), 0)
        text = "\n".join(self.logs)
        self.assertNotIn("уникальная-сводка-9f8e", text)
        self.assertNotIn("уникальная-инструкция-7c6d", text)


class RepositoryDispatchWiringTest(unittest.TestCase):
    def test_main_routes_review_fix_event(self) -> None:
        payload = valid_payload()
        with tempfile.TemporaryDirectory() as tmp:
            event_path = Path(tmp) / "event.json"
            event_path.write_text(
                json.dumps({"action": "review-fix", "client_payload": payload}),
                encoding="utf-8",
            )
            api = mock.Mock()
            api.get_variable.return_value = "false"
            api.list_issues.return_value = []
            env = {
                "GITHUB_REPOSITORY": "o/r",
                "GITHUB_EVENT_NAME": "repository_dispatch",
                "GITHUB_EVENT_PATH": str(event_path),
            }
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
                dispatch, "GitHub", return_value=api
            ), mock.patch.object(
                dispatch, "rescue_comment_commands", return_value=0
            ), mock.patch.object(
                dispatch, "handle_review_fix", return_value=0
            ) as handler:
                code = dispatch.main()
        self.assertEqual(code, 0)
        handler.assert_called_once_with(api, "o/r", "o/fah-work", payload)

    def test_main_skips_review_fix_when_paused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            event_path = Path(tmp) / "event.json"
            event_path.write_text(
                json.dumps({"action": "review-fix", "client_payload": valid_payload()}),
                encoding="utf-8",
            )
            api = mock.Mock()
            api.get_variable.return_value = "true"
            env = {
                "GITHUB_REPOSITORY": "o/r",
                "GITHUB_EVENT_NAME": "repository_dispatch",
                "GITHUB_EVENT_PATH": str(event_path),
            }
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
                dispatch, "GitHub", return_value=api
            ), mock.patch.object(
                dispatch, "rescue_comment_commands", return_value=0
            ), mock.patch.object(
                dispatch, "handle_review_fix"
            ) as handler:
                code = dispatch.main()
        self.assertEqual(code, 0)
        handler.assert_not_called()

    def test_dispatch_workflow_declares_review_fix_trigger(self) -> None:
        import yaml

        doc = yaml.safe_load(
            (ROOT / ".github" / "workflows" / "dispatch.yml").read_text(
                encoding="utf-8"
            )
        )
        on = doc.get("on", doc.get(True, {}))
        self.assertEqual(
            on["repository_dispatch"]["types"], ["review-fix", "merge-failure"]
        )


if __name__ == "__main__":
    unittest.main()
