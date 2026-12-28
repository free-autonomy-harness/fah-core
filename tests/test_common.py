from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from scripts.common import (
    PROGRESS_MARKER,
    STATE_MARKER,
    CrossHostRedirectHandler,
    GitHub,
    GitHubError,
    HarnessError,
    MAX_JSON_BYTES,
    canonical_target_alias,
    contains_secret_value,
    extract_marked_json,
    load_target,
    read_json,
    redact_obj,
    redact_secret_values,
    redact_secrets,
    secret_env_base,
    state_comment,
    state_extra,
    target_alias,
    upsert_issue_summary,
    upsert_progress,
    upsert_state,
    write_json,
)
from scripts.dispatch import seed_state, watchdog
from scripts.state import load_state


def marked(marker: str, payload: dict) -> str:
    return f"text\n\n{marker}\n```json\n{json.dumps(payload)}\n```\n"


class CommonTest(unittest.TestCase):
    def test_extract_only_json_after_requested_marker(self) -> None:
        body = marked(PROGRESS_MARKER, {"agent": {"state": "done", "url": "u"}})
        body += marked(STATE_MARKER, {"iteration": 2, "plan": ["x"], "meta": {"a": 1}})
        self.assertEqual(extract_marked_json(body, STATE_MARKER)["meta"], {"a": 1})
        self.assertEqual(
            extract_marked_json(body, PROGRESS_MARKER)["agent"],
            {"state": "done", "url": "u"},
        )

    def test_upsert_progress_edits_latest_bot_comment(self) -> None:
        bot = "free-autonomy-harness-bot[bot]"
        api = mock.Mock()
        api.issue_comments.return_value = [
            {
                "id": 1,
                "user": {"login": bot},
                "body": marked(PROGRESS_MARKER, {"agent": {"state": "running"}}),
            },
            {
                "id": 2,
                "user": {"login": bot},
                "body": marked(PROGRESS_MARKER, {"agent": {"state": "running"}}),
            },
        ]
        with mock.patch.dict(os.environ, {"HARNESS_BOT_LOGIN": bot}, clear=False):
            persisted = upsert_progress(api, "o/r", 10, agent={"state": "done"})
        self.assertTrue(persisted)
        api.update_comment.assert_called_once()
        self.assertEqual(api.update_comment.call_args.args[1], 2)
        body = api.update_comment.call_args.args[2]
        self.assertIn("## Harness: что происходит\n", body)
        self.assertIn("_Обновлено:", body)
        api.comment.assert_not_called()

    def test_upsert_progress_reports_api_failure(self) -> None:
        api = mock.Mock()
        api.issue_comments.side_effect = HarnessError("network down")

        persisted = upsert_progress(api, "o/r", 10, agent={"state": "done"})

        self.assertFalse(persisted)
        api.update_comment.assert_not_called()
        api.comment.assert_not_called()

    def test_upsert_state_edits_existing_state_comment(self) -> None:
        bot = "free-autonomy-harness-bot[bot]"
        api = mock.Mock()
        api.issue_comments.return_value = [
            {"id": 7, "user": {"login": bot}, "body": marked(STATE_MARKER, {"iteration": 1, "plan": ["a"]})}
        ]
        action = upsert_state(api, "o/r", 10, {"iteration": 1, "plan": ["a", "b"]}, bot_login=bot)
        self.assertEqual(action, "updated")
        api.update_comment.assert_called_once()
        self.assertIn("2. b", api.update_comment.call_args.args[2])
        api.comment.assert_not_called()
        # Summary меняет только body: labels не перезаписываются, а issues:edited
        # не является триггером dispatch, поэтому петли update_issue нет.
        self.assertEqual(set(api.update_issue.call_args.kwargs), {"body"})

    def test_upsert_state_keeps_extra_tail_written_by_another_stage(self) -> None:
        """Живой баг (P2.3): cost-отчёт notify стирался следующим writer'ом.

        Комментарий state — общий канал конвейера: агент пишет план, notify
        дописывает стоимость прогона, publish обновляет итог. Хвост после
        JSON-блока должен переживать обновление.
        """
        bot = "free-autonomy-harness-bot[bot]"
        api = mock.Mock()
        body = marked(STATE_MARKER, {"iteration": 1}) + "\n## Стоимость прогона\n\n| route | calls |\n"
        api.issue_comments.return_value = [
            {"id": 7, "user": {"login": bot}, "body": body}
        ]
        upsert_state(api, "o/r", 10, {"iteration": 2, "finished": True}, bot_login=bot)
        updated = api.update_comment.call_args.args[2]
        self.assertIn("## Стоимость прогона", updated)
        self.assertIn("| route | calls |", updated)
        # JSON-блок остался единственным и разбирается как раньше.
        self.assertEqual(extract_marked_json(updated, STATE_MARKER)["iteration"], 2)

    def test_upsert_state_tolerates_infinite_comment_id(self) -> None:
        """int(Infinity) из JSON API не роняет запись: публикуем новый комментарий."""
        bot = "free-autonomy-harness-bot[bot]"
        api = mock.Mock()
        api.issue_comments.return_value = [
            {
                "id": float("inf"),
                "user": {"login": bot},
                "body": marked(STATE_MARKER, {"iteration": 1}),
            }
        ]
        action = upsert_state(api, "o/r", 10, {"iteration": 2}, bot_login=bot)
        self.assertEqual(action, "created")
        api.update_comment.assert_not_called()
        api.comment.assert_called_once()

    def test_upsert_state_infinite_comment_id_fails_closed_on_cas(self) -> None:
        """Compare-and-set с нечитаемым id не затирает чужой комментарий."""
        bot = "free-autonomy-harness-bot[bot]"
        api = mock.Mock()
        api.issue_comments.return_value = [
            {
                "id": float("inf"),
                "user": {"login": bot},
                "body": marked(STATE_MARKER, {"iteration": 1}),
            }
        ]
        with self.assertRaises(HarnessError):
            upsert_state(
                api,
                "o/r",
                10,
                {"iteration": 2},
                bot_login=bot,
                expected_comment_id=7,
            )
        api.update_comment.assert_not_called()
        api.comment.assert_not_called()

    def test_state_extra_returns_empty_without_marker(self) -> None:
        self.assertEqual(state_extra("просто текст"), "")
        self.assertEqual(state_extra(marked(STATE_MARKER, {"a": 1})), "")

    def test_dispatch_seed_preserves_unfinished_plan(self) -> None:
        seeded = seed_state({"iteration": 3, "finished": False, "plan": ["шаг 4"]})
        self.assertEqual(seeded["plan"], ["шаг 4"])
        fresh = seed_state({"iteration": 7, "finished": True, "plan": ["старое"]})
        self.assertEqual(fresh["iteration"], 1)
        self.assertEqual(fresh["plan"], [])
        self.assertIn("нет", state_comment(fresh))

    def test_watchdog_uses_run_started_at_not_issue_updated_at(self) -> None:
        bot = "free-autonomy-harness-bot[bot]"
        started = datetime.now(timezone.utc) - timedelta(minutes=200)
        api = mock.Mock()
        api.get_issue.return_value = {
            "number": 10,
            "labels": [{"name": "harness:active"}],
        }
        api.issue_comments.return_value = [
            {
                "id": 5,
                "user": {"login": bot},
                "body": marked(
                    PROGRESS_MARKER,
                    {"run_started_at": started.isoformat(timespec="seconds")},
                ),
            }
        ]
        issue = {
            "number": 10,
            # heartbeat обновляет issue каждые 10 минут — возраст по нему всегда ~0.
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        }
        with mock.patch.dict(
            os.environ,
            {"HARNESS_BOT_LOGIN": bot, "WATCHDOG_MINUTES": "130"},
            clear=False,
        ):
            self.assertTrue(watchdog(api, "o/r", [issue]))
        self.assertEqual(
            api.remove_label.call_args_list,
            [
                mock.call("o/r", 10, "harness:active"),
                mock.call("o/r", 10, "harness:task"),
                mock.call("o/r", 10, "harness:continue"),
            ],
        )
        api.add_labels.assert_called_once_with("o/r", 10, ["harness:failed"])

    def test_remove_label_falls_back_to_patch_on_500(self) -> None:
        # GitHub отдаёт 500 на DELETE метки с ':' (живой факт: issue #51,
        # harness:failed) — метка должна сниматься через PATCH labels.
        gh = GitHub(token="t0k")
        issue = {"labels": [{"name": "harness:failed"}, {"name": "target:core"}]}
        with mock.patch.object(
            gh, "delete", side_effect=GitHubError(500, "", "https://api.github.com/x")
        ), mock.patch.object(gh, "get_issue", return_value=issue), \
             mock.patch.object(gh, "update_issue") as update:
            gh.remove_label("o/r", 7, "harness:failed")
        update.assert_called_once_with("o/r", 7, labels=["target:core"])

    def test_remove_label_reraises_non_5xx(self) -> None:
        gh = GitHub(token="t0k")
        with mock.patch.object(
            gh, "delete", side_effect=GitHubError(403, "", "https://api.github.com/x")
        ), mock.patch.object(gh, "get_issue") as get_issue:
            with self.assertRaises(GitHubError):
                gh.remove_label("o/r", 7, "harness:failed")
        get_issue.assert_not_called()

    def test_list_statuses_uses_statuses_endpoint_with_creator(self) -> None:
        # Creator-гейт producer'а: только /commits/{sha}/statuses несёт
        # creator.login; combined /commits/{sha}/status его не содержит.
        gh = GitHub(token="t0k")
        payload = [
            {"id": 1, "context": "external/verify", "state": "success",
             "creator": {"login": "free-autonomy-harness-bot[bot]"}},
            "junk",
        ]
        with mock.patch.object(gh, "get", return_value=payload) as get:
            result = gh.list_statuses("o/r", "a" * 40)
        get.assert_called_once_with(
            "/repos/o/r/commits/" + "a" * 40 + "/statuses?per_page=100&page=1"
        )
        self.assertEqual(result, [payload[0]])

    def test_list_statuses_404_is_empty(self) -> None:
        gh = GitHub(token="t0k")
        with mock.patch.object(
            gh, "get",
            side_effect=GitHubError(404, "not found", "https://api.github.com/x"),
        ):
            self.assertEqual(gh.list_statuses("o/r", "a" * 40), [])

    def test_list_variables_paginates_and_skips_junk(self) -> None:
        # Reconcile моста читает ВСЕ переменные репо: одна страница = 100 штук.
        gh = GitHub(token="t0k")
        first = {"variables": [{"name": f"V{i}"} for i in range(100)]}
        second = {"variables": [{"name": "LAST"}, {"value": "no-name"}, "junk"]}
        with mock.patch.object(gh, "get", side_effect=[first, second]) as get:
            names = gh.list_variables("o/r")
        self.assertEqual(names, [f"V{i}" for i in range(100)] + ["LAST"])
        self.assertEqual(
            [call.args[0] for call in get.call_args_list],
            [
                "/repos/o/r/actions/variables?per_page=100&page=1",
                "/repos/o/r/actions/variables?per_page=100&page=2",
            ],
        )

    def test_list_variables_rejects_unexpected_payload(self) -> None:
        gh = GitHub(token="t0k")
        with mock.patch.object(gh, "get", return_value=["junk"]):
            with self.assertRaises(HarnessError):
                gh.list_variables("o/r")

    def test_cross_host_redirect_drops_authorization(self) -> None:
        """Артефакт-zip отдаётся редиректом на S3: Bearer-токен там ломает подпись.

        Живой баг 2026-12-12 (run 48955727455): storage отвечал 401
        InvalidAuthenticationInfo, и ab-batch списывал это на «истёкший токен».
        """
        handler = CrossHostRedirectHandler()
        req = urllib.request.Request(
            "https://api.github.com/repos/o/r/actions/artifacts/1/zip",
            headers={"Authorization": "Bearer t0k"},
        )
        new = handler.redirect_request(
            req, None, 302, "Found", {}, "https://objects.githubusercontent.com/blob?sig=x"
        )
        self.assertIsNotNone(new)
        self.assertNotIn("Authorization", new.headers)
        self.assertNotIn("authorization", new.headers)

    def test_same_host_redirect_keeps_authorization(self) -> None:
        """Редирект внутри api.github.com (переименование репо) токен сохраняет."""
        handler = CrossHostRedirectHandler()
        req = urllib.request.Request(
            "https://api.github.com/repos/o/old/issues/1",
            headers={"Authorization": "Bearer t0k"},
        )
        new = handler.redirect_request(
            req, None, 301, "Moved", {}, "https://api.github.com/repos/o/new/issues/1"
        )
        self.assertIsNotNone(new)
        self.assertEqual(new.headers.get("Authorization"), "Bearer t0k")

    def test_state_comment_shows_subagent_count(self) -> None:
        text = state_comment(
            {
                "iteration": 2,
                "finished": False,
                "plan": ["a"],
                "subagents": {"calls": 3, "failed": 1, "by_type": {"explore": 2, "general": 1}},
            }
        )
        self.assertIn("Сабагентов за итерацию: **3**", text)
        self.assertIn("explore=2", text)
        self.assertIn("нет — работа продолжается", text)

    def test_list_issues_falls_back_to_graphql_for_fresh_issues(self) -> None:
        from scripts.common import GitHub

        api = GitHub(token="test")
        graph = {
            "repository": {
                "issues": {
                    "nodes": [
                        {
                            "number": 12,
                            "title": "[sandbox] Fix whitescreen",
                            "state": "OPEN",
                            "createdAt": "2026-12-02T16:59:00Z",
                            "updatedAt": "2026-12-02T16:59:00Z",
                            "url": "https://github.com/o/r/issues/12",
                            "authorAssociation": "MEMBER",
                            "author": {"login": "beassaf01"},
                            "labels": {
                                "nodes": [
                                    {"name": "harness:task"},
                                    {"name": "target:sandbox"},
                                ]
                            },
                        }
                    ]
                }
            }
        }
        # REST list не отдаёт свежую issue (индекс отстаёт), GraphQL видит её.
        with mock.patch.object(api, "get", return_value=[]), mock.patch.object(
            api, "graphql", return_value=graph
        ):
            issues = api.list_issues("o/r", labels="harness:task")
        self.assertEqual([item["number"] for item in issues], [12])
        self.assertEqual(issues[0]["author_association"], "MEMBER")
        self.assertEqual(
            [label["name"] for label in issues[0]["labels"]],
            ["harness:task", "target:sandbox"],
        )

    def test_list_issues_graphql_fallback_keeps_body(self) -> None:
        """GraphQL-ветка list_issues обязана отдавать body.

        Живой баг 2026-12-12: issue, свежее которой не видно в REST-индексе,
        приходила только из GraphQL — без body. По body определяется маркер
        A/B-пары (`<!-- ab-pair:pairN -->`), и daily-шаг «promote backlog»
        отдавал такую пару в обычную очередь (harness:task).
        """
        from scripts.common import GitHub

        api = GitHub(token="test")
        graph = {
            "repository": {
                "issues": {
                    "nodes": [
                        {
                            "number": 70,
                            "title": "pair12 baseline",
                            "body": "текст\n\n<!-- ab-pair:pair12 -->",
                            "state": "OPEN",
                            "createdAt": "2026-12-11T00:00:00Z",
                            "updatedAt": "2026-12-12T00:00:00Z",
                            "url": "https://github.com/o/r/issues/70",
                            "authorAssociation": "MEMBER",
                            "author": {"login": "beassaf01"},
                            "labels": {
                                "nodes": [
                                    {"name": "harness:backlog"},
                                    {"name": "harness:dry-run"},
                                ]
                            },
                        }
                    ]
                }
            }
        }
        with mock.patch.object(api, "get", return_value=[]), mock.patch.object(
            api, "graphql", return_value=graph
        ):
            issues = api.list_issues("o/r", labels="harness:backlog")
        self.assertEqual(len(issues), 1)
        self.assertIn("<!-- ab-pair:pair12 -->", issues[0]["body"])

    def test_list_issues_limit_all_walks_every_page(self) -> None:
        """limit="all" обходит все страницы: гигиена не должна видеть только 100."""
        from scripts.common import GitHub

        api = GitHub(token="test")
        pages = {
            1: [
                {"number": n, "title": f"i{n}", "created_at": "2026-12-01T00:00:00Z"}
                for n in range(1, 101)
            ],
            2: [
                {"number": 101, "title": "i101", "created_at": "2026-12-02T00:00:00Z"},
            ],
        }
        requested: list[str] = []

        def fake_get(path: str, **kwargs):
            requested.append(path)
            from urllib.parse import parse_qs, urlsplit

            page = int(parse_qs(urlsplit(path).query)["page"][0])
            return pages.get(page, [])

        with mock.patch.object(api, "get", side_effect=fake_get), mock.patch.object(
            api, "graphql", return_value={}
        ):
            issues = api.list_issues("o/r", limit="all")
        self.assertEqual(len(issues), 101)
        self.assertEqual(len(requested), 2)

    def test_list_issues_accepts_label_list(self) -> None:
        # daily.yml передавал сюда список; urlencode отдавал repr списка —
        # GitHub не находил такой метки и «Очередь»/backlog-promote молчали.
        from scripts.common import GitHub

        api = GitHub(token="test")
        captured: dict[str, str] = {}

        def fake_get(path, **kwargs):  # noqa: ANN001, ANN202
            captured["path"] = path
            return []

        with mock.patch.object(api, "get", side_effect=fake_get), mock.patch.object(
            api, "graphql", return_value={"repository": {"issues": {"nodes": []}}}
        ):
            api.list_issues("o/r", labels=["harness:backlog"])
        self.assertIn("labels=harness%3Abacklog", captured["path"])
        self.assertNotIn("%5B", captured["path"])  # repr(list) попал бы как %5B...%5D

    def test_commit_statuses_uses_sha_bound_list_endpoint(self) -> None:
        api = GitHub(token="test")
        payload = [
            {
                "context": "harness/verify",
                "state": "success",
                "creator": {"login": "free-autonomy-harness-bot[bot]"},
            }
        ]
        captured: dict[str, str] = {}

        def fake_get(path, **kwargs):  # noqa: ANN001, ANN202
            captured["path"] = path
            return payload

        with mock.patch.object(api, "get", side_effect=fake_get):
            result = api.commit_statuses("o/target", "b" * 40)
        self.assertEqual(result, payload)
        self.assertIn(f"/repos/o/target/commits/{'b' * 40}/statuses", captured["path"])
        self.assertNotIn("/status?", captured["path"])

    def test_combined_status_keeps_signature_and_shape(self) -> None:
        api = GitHub(token="test")
        payload = {"sha": "b" * 40, "state": "success", "statuses": []}
        captured: dict[str, str] = {}

        def fake_get(path, **kwargs):  # noqa: ANN001, ANN202
            captured["path"] = path
            return payload

        with mock.patch.object(api, "get", side_effect=fake_get):
            result = api.combined_status("o/target", "b" * 40)
        self.assertEqual(result, payload)
        self.assertEqual(captured["path"], f"/repos/o/target/commits/{'b' * 40}/status")

    def test_target_alias_canonicalizes_legacy_aliases(self) -> None:
        self.assertEqual(target_alias(["target:connection"]), "integrations")
        self.assertEqual(target_alias(["target:oauth-worker"]), "oauth-worker-tool")
        self.assertEqual(target_alias(["target:integrations"]), "integrations")
        self.assertEqual(target_alias(["target:core"]), "core")
        self.assertIsNone(target_alias(["harness:task"]))
        # Идемпотентность: повторная канонизация ничего не меняет.
        self.assertEqual(
            canonical_target_alias(canonical_target_alias("connection")), "integrations"
        )

    def test_load_target_canonicalizes_legacy_alias(self) -> None:
        manifest = load_target("connection")
        self.assertEqual(manifest["alias"], "integrations")
        self.assertEqual(manifest["repo"], "free-autonomy-harness/fah-connection")

    def test_load_target_canonicalizes_oauth_worker_alias(self) -> None:
        manifest = load_target("oauth-worker")
        self.assertEqual(manifest["alias"], "oauth-worker-tool")
        self.assertEqual(manifest["repo"], "free-autonomy-harness/dev-oauth")

    def test_load_target_unknown_alias_still_fails(self) -> None:
        with self.assertRaises(HarnessError):
            load_target("no-such-target-xyz")
        with self.assertRaises(HarnessError):
            load_target("connection!!")

    def test_load_target_regular_alias_unchanged(self) -> None:
        manifest = load_target("integrations")
        self.assertEqual(manifest["alias"], "integrations")
        self.assertEqual(manifest["repo"], "free-autonomy-harness/fah-connection")

    def test_state_loader_validates_plan_and_iteration(self) -> None:
        state = load_state('{"iteration":"2","plan":[" a ","","b"]}')
        self.assertEqual(state["iteration"], 2)
        self.assertEqual(state["plan"], ["a", "b"])
        with self.assertRaises(Exception):
            load_state('{"plan":"everything"}')
        with self.assertRaises(Exception):
            load_state('{"iteration":"two"}')


class RedactSecretsTest(unittest.TestCase):
    """Значения секретов не попадают в публичный текст (инвентарь O)."""

    @staticmethod
    def redact(text: str, env: dict[str, str]) -> str:
        with mock.patch.dict(os.environ, env, clear=True):
            return redact_secrets(text)

    def test_numbered_provider_key_names_are_redacted(self) -> None:
        env = {
            "NVIDIA_API_KEY_2": "nvapi-secret-value-two",
            "SUBQ_API_KEY_2": "subq-secret-value-two",
            "SUBQ_API_KEY_16": "subq-secret-value-sixteen",
        }
        text = (
            "nvidia=nvapi-secret-value-two subq=subq-secret-value-two "
            "subq16=subq-secret-value-sixteen"
        )
        out = self.redact(text, env)
        for value in env.values():
            self.assertNotIn(value, out)
        self.assertEqual(out.count("***"), 3)

    def test_base_names_without_suffix_are_still_redacted(self) -> None:
        env = {
            "NVIDIA_API_KEY": "nvapi-secret-value-base",
            "SUBQ_API_KEY": "subq-secret-value-base",
            "GH_TOKEN": "gh-secret-value-base",
        }
        text = "nvidia=nvapi-secret-value-base subq=subq-secret-value-base gh=gh-secret-value-base"
        out = self.redact(text, env)
        for value in env.values():
            self.assertNotIn(value, out)

    def test_secret_name_may_be_printed_value_must_not(self) -> None:
        out = self.redact("NVIDIA_API_KEY_2=nvapi-secret-value-two", {"NVIDIA_API_KEY_2": "nvapi-secret-value-two"})
        self.assertIn("NVIDIA_API_KEY_2", out)
        self.assertNotIn("nvapi-secret-value-two", out)
        self.assertIn("***", out)

    def test_unrelated_numbered_variables_are_not_redacted(self) -> None:
        env = {
            "HTTP_PORT_2": "port-8080-value",
            "MAX_TOKENS_2": "tokens-limit-value",
            "BATCH_SIZE_2": "batch-size-value",
        }
        text = "port-8080-value tokens-limit-value batch-size-value"
        self.assertEqual(self.redact(text, env), text)

    def test_numeric_suffix_has_no_upper_bound(self) -> None:
        # `_1` (нижняя граница), `_17` (за верхней границей allowlist) и `_01`
        # (ведущий ноль) — всё числовой суффикс поверх секретного base-имени.
        env = {
            "DEMO_API_KEY_1": "aaaaaaaa1",
            "DEMO_API_KEY_17": "bbbbbbbb17",
            "DEMO_API_KEY_01": "cccccccc01",
        }
        text = "one=aaaaaaaa1 seventeen=bbbbbbbb17 zeroone=cccccccc01"
        out = self.redact(text, env)
        for value in env.values():
            self.assertNotIn(value, out)
        self.assertEqual(out.count("***"), 3)

    def test_non_numeric_suffix_is_not_matched(self) -> None:
        # Прежнее поведение зафиксировано явно: `_x` не числовой суффикс.
        env = {"DEMO_API_KEY_x": "ddddddddx"}
        text = "x=ddddddddx"
        self.assertEqual(self.redact(text, env), text)

    def test_longest_secret_is_replaced_first(self) -> None:
        env = {"DEMO_API_KEY": "aaaaaaaa", "DEMO_API_KEY_2": "aaaaaaaa1234"}
        self.assertEqual(self.redact("value=aaaaaaaa1234", env), "value=***")

    def test_short_or_empty_values_are_left_alone(self) -> None:
        env = {"DEMO_API_KEY_2": "short", "DEMO_API_KEY": ""}
        self.assertEqual(self.redact("short", env), "short")

    def test_numbered_token_secret_and_private_key_suffixes_are_redacted(self) -> None:
        env = {
            "SERVICE_TOKEN_2": "service-token-two",
            "WEBHOOK_SECRET_3": "webhook-secret-three",
            "SIGNING_PRIVATE_KEY_2": "signing-private-key-two",
        }
        text = (
            "tok=service-token-two sec=webhook-secret-three "
            "pk=signing-private-key-two"
        )
        out = self.redact(text, env)
        for value in env.values():
            self.assertNotIn(value, out)
        self.assertEqual(out.count("***"), 3)

    def test_indexed_secret_env_names_are_redacted(self) -> None:
        env = {
            "GH_TOKEN_2": "gh-token-two-secret",
            "GITHUB_TOKEN_2": "github-token-two-secret",
            "APP_PRIVATE_KEY_2": "app-private-key-two-secret",
        }
        text = (
            "gh=gh-token-two-secret github=github-token-two-secret "
            "app=app-private-key-two-secret"
        )
        out = self.redact(text, env)
        for value in env.values():
            self.assertNotIn(value, out)
        self.assertEqual(out.count("***"), 3)

    def test_secret_env_base_recognizes_bases_and_rejects_non_secrets(self) -> None:
        cases = {
            "GH_TOKEN": "GH_TOKEN",
            "gh_token_2": "GH_TOKEN",
            "GITHUB_TOKEN_2": "GITHUB_TOKEN",
            "APP_PRIVATE_KEY_2": "APP_PRIVATE_KEY",
            "NVIDIA_API_KEY_2": "NVIDIA_API_KEY",
            "SERVICE_TOKEN_10": "SERVICE_TOKEN",
            "WEBHOOK_SECRET_3": "WEBHOOK_SECRET",
            "SIGNING_PRIVATE_KEY_4": "SIGNING_PRIVATE_KEY",
            "HTTP_PORT_2": None,
            "MAX_TOKENS_2": None,
            "DEMO_API_KEY_x": None,
            "PATH": None,
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(secret_env_base(name), expected)

    def test_contains_secret_value_detects_known_patterns(self) -> None:
        positives = [
            "nvapi-" + "a" * 20,
            "ghp_" + "B" * 20,
            "github_pat_" + "c_" * 10,
            "sk-" + "D" * 20,
            "xoxb-" + "1" * 10,
            "AKIA" + "0" * 16,
            "-----BEGIN RSA PRIVATE KEY-----",
        ]
        for sample in positives:
            with self.subTest(sample=sample):
                self.assertTrue(contains_secret_value(f"prefix {sample} suffix"))
        for clean in ("normal log line", "nvapi-short", "AKIA123", ""):
            with self.subTest(clean=clean):
                self.assertFalse(contains_secret_value(clean))

    def test_redact_secret_values_masks_patterns_without_env(self) -> None:
        token = "ghp_" + "Z" * 24
        key = "AKIA" + "9" * 16
        with mock.patch.dict(os.environ, {}, clear=True):
            out = redact_secret_values(f"token={token} aws={key} ok=plain")
        self.assertNotIn(token, out)
        self.assertNotIn(key, out)
        self.assertEqual(out, "token=*** aws=*** ok=plain")
        self.assertEqual(redact_secret_values("clean text"), "clean text")

    def test_redact_obj_recurses_and_applies_both_redactors(self) -> None:
        pattern_secret = "sk-" + "X" * 22
        env = {"GH_TOKEN_2": "env-gh-token-two"}
        payload = {
            "env": "val=env-gh-token-two",
            "nested": [f"pat={pattern_secret}", {"num": 42, "flag": True, "none": None}],
        }
        with mock.patch.dict(os.environ, env, clear=True):
            out = redact_obj(payload)
        self.assertEqual(
            out,
            {
                "env": "val=***",
                "nested": ["pat=***", {"num": 42, "flag": True, "none": None}],
            },
        )


class CommonErrorRedactTest(unittest.TestCase):
    """P2 #7: GitHubError и stderr-print'ы common не утекают секретами тела."""

    def test_github_error_str_masks_env_secret_and_pattern(self) -> None:
        secret = "ghp_" + "Q" * 24
        env_secret = "env-secret-value-123456"
        with mock.patch.dict(os.environ, {"DEMO_API_KEY": env_secret}, clear=False):
            exc = GitHubError(
                500,
                f'{{"message":"bad token {secret} and {env_secret}"}}',
                "https://api.github.com/x",
            )
            text = str(exc)
        self.assertIn("GitHub API 500", text)
        self.assertIn("***", text)
        self.assertNotIn(secret, text)
        self.assertNotIn(env_secret, text)
        self.assertNotIn(secret, exc.body)
        self.assertNotIn(env_secret, exc.body)

    def test_github_error_normal_body_unchanged(self) -> None:
        exc = GitHubError(404, '{"message":"Not Found"}', "https://api.github.com/x")
        self.assertEqual(
            str(exc),
            'GitHub API 404 for https://api.github.com/x: {"message":"Not Found"}',
        )
        self.assertEqual(exc.body, '{"message":"Not Found"}')
        self.assertEqual(exc.status, 404)

    def test_upsert_progress_stderr_masks_secret(self) -> None:
        secret = "ghp_" + "R" * 24
        api = mock.Mock()
        api.issue_comments.side_effect = HarnessError(f"boom {secret}")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            persisted = upsert_progress(api, "o/r", 10, agent={"state": "done"})
        self.assertFalse(persisted)
        out = stderr.getvalue()
        self.assertIn("[progress] cannot update issue:", out)
        self.assertIn("***", out)
        self.assertNotIn(secret, out)

    def test_upsert_issue_summary_stderr_masks_secret(self) -> None:
        secret = "ghp_" + "S" * 24
        api = mock.Mock()
        api.get_issue.side_effect = HarnessError(f"boom {secret}")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            upsert_issue_summary(api, "o/r", 10, {"iteration": 1})
        out = stderr.getvalue()
        self.assertIn("[summary] cannot update issue body:", out)
        self.assertIn("***", out)
        self.assertNotIn(secret, out)

    def test_remove_label_lease_failure_stderr_masks_secret(self) -> None:
        secret = "ghp_" + "T" * 24
        gh = GitHub(token="")
        gh.delete = mock.Mock(return_value=None)
        with mock.patch(
            "scripts.slot_lease.release_slot_lease",
            side_effect=RuntimeError(f"lease failed {secret}"),
        ):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                gh.remove_label("o/r", 10, "harness:active")
        out = stderr.getvalue()
        self.assertIn("warning: cannot release slot lease", out)
        self.assertIn("***", out)
        self.assertNotIn(secret, out)


class ReadJsonCapTest(unittest.TestCase):
    """read_json не читает файлы больше cap (P2/P3 unbounded чтения)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_normal_file_roundtrip_byte_for_byte(self) -> None:
        path = self.tmp / "normal.json"
        data = {"b": [1, 2, {"c": "кириллица"}], "a": None, "n": 123}
        write_json(path, data)
        self.assertEqual(read_json(path), data)
        self.assertEqual(json.dumps(read_json(path)), json.dumps(data))

    def test_exactly_cap_passes(self) -> None:
        raw = b'{"x":"' + b"a" * 100 + b'"}'
        path = self.tmp / "exact.json"
        path.write_bytes(raw)
        self.assertEqual(read_json(path, max_bytes=len(raw)), {"x": "a" * 100})

    def test_over_cap_raises_value_error(self) -> None:
        raw = b'{"x":"' + b"a" * 100 + b'"}'
        path = self.tmp / "big.json"
        path.write_bytes(raw)
        with self.assertRaises(ValueError):
            read_json(path, max_bytes=len(raw) - 1)

    def test_default_cap_rejects_oversized_without_reading(self) -> None:
        path = self.tmp / "huge.json"
        with path.open("wb") as fh:
            fh.truncate(MAX_JSON_BYTES + 1)
        with mock.patch.object(Path, "open", side_effect=AssertionError("must not open")):
            with self.assertRaises(ValueError):
                read_json(path)

    def test_negative_cap_rejected(self) -> None:
        path = self.tmp / "any.json"
        path.write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            read_json(path, max_bytes=-1)

    def test_race_growth_after_stat_rejected(self) -> None:
        # stat видит маленький файл, а фактическое содержимое больше cap:
        # отсекает только повторная проверка len(raw) > max_bytes.
        raw = b'{"x":"' + b"a" * 100 + b'"}'
        path = self.tmp / "race.json"
        path.write_bytes(raw)
        cap = len(raw) - 1
        real_stat = Path.stat

        def fake_stat(self_path, *args, **kwargs):
            if self_path == path:
                return os.stat_result((0o100644, 1, 0, 0, 0, 0, 5, 0, 0, 0))
            return real_stat(self_path, *args, **kwargs)

        with mock.patch.object(Path, "stat", fake_stat):
            with self.assertRaises(ValueError):
                read_json(path, max_bytes=cap)

    def test_max_bytes_none_disables_cap(self) -> None:
        path = self.tmp / "any-size.json"
        data = {"payload": "a" * 200}
        write_json(path, data)
        with mock.patch.object(Path, "stat", side_effect=AssertionError("must not stat")):
            self.assertEqual(read_json(path, max_bytes=None), data)

    def test_take_state_oversized_is_harness_error(self) -> None:
        from publish.apply import take_state

        (self.tmp / "harness-state.json").write_bytes(
            b"{}" + b" " * (MAX_JSON_BYTES + 1)
        )
        with self.assertRaises(HarnessError) as caught:
            take_state(self.tmp)
        self.assertIn("invalid harness-state.json", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
