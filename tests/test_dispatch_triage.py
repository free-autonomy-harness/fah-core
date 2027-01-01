"""Авто-triage ишью без target: решение владельца 2026-12-09.

ИИ выбирает лейблы и решает, нужно ли создавать репо: детерминированная
фраза создания репо → LLM со строгим JSON (fail-soft) → clarify. Создание
репо — только через доверенный `manage / repo-new`, гейты: выключатель
`HARNESS_AUTOCREATE_REPOS=1`, дневной кап, имя `harness-<slug>`.
"""
from __future__ import annotations

import contextlib
import io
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

from datetime import datetime, timedelta, timezone

from scripts import common, dispatch  # noqa: E402
from scripts.common import GIVE_UP_LABEL, PROGRESS_MARKER, GitHubError, HarnessError  # noqa: E402

BOT = "free-autonomy-harness-bot[bot]"


def progress_comment(payload: dict) -> dict:
    return {
        "id": 1,
        "user": {"login": BOT},
        "body": f"text\n\n{PROGRESS_MARKER}\n```json\n{json.dumps(payload)}\n```\n",
    }


def repo_create_payload(repo: str, at: datetime, state: str = "pending", **extra) -> dict:
    payload = {"state": state, "repo": repo, "at": at.isoformat(timespec="seconds")}
    payload.update(extra)
    return {"repo_create": payload}


def issue(number: int, title: str = "", body: str = "") -> dict:
    return {"number": number, "title": title, "body": body}


class ExtractCreateRepoNameTest(unittest.TestCase):
    def test_markdown_code_after_marker(self) -> None:
        self.assertEqual(
            dispatch.extract_create_repo_name("Создай репо `notes` и ленту."),
            "notes",
        )

    def test_quoted_name_after_marker(self) -> None:
        self.assertEqual(
            dispatch.extract_create_repo_name("Создать репозиторий «My Project»."),
            "my-project",
        )

    def test_plain_slug_after_marker(self) -> None:
        self.assertEqual(
            dispatch.extract_create_repo_name("Создай репо oauth-worker и ленту."),
            "oauth-worker",
        )

    def test_plain_slug_after_marker_english_words(self) -> None:
        self.assertEqual(
            dispatch.extract_create_repo_name("Создай репо notebook please"),
            "notebook",
        )

    def test_bare_new_repo_is_not_a_marker(self) -> None:
        # Голый английский `new repo` убран: обычная фраза в тексте не команда.
        self.assertEqual(
            dispatch.extract_create_repo_name("new repo influencer please"), ""
        )

    def test_bare_harness_token(self) -> None:
        self.assertEqual(
            dispatch.extract_create_repo_name("создай репо harness-notes please"),
            "harness-notes",
        )

    def test_bare_fah_token(self) -> None:
        self.assertEqual(
            dispatch.extract_create_repo_name("создай репо fah-worker тут"),
            "fah-worker",
        )

    def test_no_marker_no_name(self) -> None:
        self.assertEqual(
            dispatch.extract_create_repo_name("Просто поправь README."), ""
        )

    def test_invalid_short_name_falls_through(self) -> None:
        # Слишком короткий slug не проходит regex — не выдумываем имя.
        self.assertEqual(
            dispatch.extract_create_repo_name("Создай репо `x`."), ""
        )

    def test_name_from_neighbour_clause_not_used(self) -> None:
        self.assertEqual(
            dispatch.extract_create_repo_name(
                "Создай репо; потом npm install `left-pad`"
            ),
            "",
        )

    def test_negated_marker_ignored(self) -> None:
        self.assertEqual(
            dispatch.extract_create_repo_name("Не создавай репо `notes`, оно есть."),
            "",
        )
        self.assertEqual(
            dispatch.extract_create_repo_name("не нужно создать репозиторий notes"),
            "",
        )

    def test_negation_then_positive_marker_uses_positive(self) -> None:
        self.assertEqual(
            dispatch.extract_create_repo_name(
                "Не создавай репо old, лучше создай репо `notes`."
            ),
            "notes",
        )

    def test_do_not_forget_is_not_negation(self) -> None:
        self.assertEqual(
            dispatch.extract_create_repo_name("Не забудь создать репо `notes`"),
            "notes",
        )

    def test_known_alias_or_repo_discarded(self) -> None:
        # fain/core/console/fah-core уже существуют: не пересоздаём.
        for text in (
            "создай репо `fain`",
            "создай репо fain",
            "создай репо fah-core",
            "создать репозиторий core",
        ):
            with self.subTest(text=text):
                self.assertEqual(dispatch.extract_create_repo_name(text), "")

    def test_label_like_tokens_are_not_names(self) -> None:
        self.assertEqual(
            dispatch.extract_create_repo_name("создай репо и поставь target:fain"), ""
        )
        self.assertEqual(
            dispatch.extract_create_repo_name(
                "создай репо `notes`\ntemplate: vite"
            ),
            "notes",
        )

    def test_template_value_not_used_as_name(self) -> None:
        self.assertEqual(
            dispatch.extract_create_repo_name("создай репо template: vite"), ""
        )


class BuildRepoNameTest(unittest.TestCase):
    def test_normalizes_case_spaces_underscores(self) -> None:
        self.assertEqual(dispatch.build_repo_name("My_Repo Name"), "my-repo-name")

    def test_strips_existing_prefix_is_noop(self) -> None:
        self.assertEqual(dispatch.build_repo_name("harness-notes"), "harness-notes")

    def test_plain_slug_kept_as_is(self) -> None:
        self.assertEqual(dispatch.build_repo_name("oauth-worker"), "oauth-worker")
        self.assertEqual(dispatch.build_repo_name("influencer"), "influencer")

    def test_fah_prefix_kept_as_is(self) -> None:
        self.assertEqual(dispatch.build_repo_name("fah-xyz"), "fah-xyz")

    def test_harness_prefix_kept_as_is(self) -> None:
        self.assertEqual(dispatch.build_repo_name("harness-xyz"), "harness-xyz")

    def test_rejects_empty_and_symbols(self) -> None:
        self.assertEqual(dispatch.build_repo_name("!!!"), "")
        self.assertEqual(dispatch.build_repo_name(""), "")
        self.assertEqual(dispatch.build_repo_name("Bad`Name"), "")


class ParseTriageResponseTest(unittest.TestCase):
    def test_valid_label_answer(self) -> None:
        decision = dispatch.parse_triage_response(
            '{"action": "label", "target": "fain", "repo_name": "", "labels": ["allow-deps"]}'
        )
        self.assertEqual(decision["action"], "label")
        self.assertEqual(decision["target"], "fain")
        self.assertEqual(decision["labels"], ["allow-deps"])

    def test_target_prefix_stripped(self) -> None:
        decision = dispatch.parse_triage_response(
            '{"action": "label", "target": "target:fain"}'
        )
        self.assertEqual(decision["target"], "fain")

    def test_markdown_wrapper_rejected(self) -> None:
        self.assertIsNone(
            dispatch.parse_triage_response('```json\n{"action": "clarify"}\n```')
        )

    def test_unknown_action_rejected(self) -> None:
        self.assertIsNone(dispatch.parse_triage_response('{"action": "rm -rf"}'))

    def test_allow_tests_rejected(self) -> None:
        # Анти-чит гейт: triage не может выдать allow-tests.
        self.assertIsNone(
            dispatch.parse_triage_response(
                '{"action": "label", "target": "fain", "labels": ["allow-tests"]}'
            )
        )

    def test_harness_labels_rejected(self) -> None:
        self.assertIsNone(
            dispatch.parse_triage_response(
                '{"action": "label", "target": "fain", "labels": ["harness:done"]}'
            )
        )

    def test_non_dict_and_bad_json_rejected(self) -> None:
        self.assertIsNone(dispatch.parse_triage_response("[1, 2]"))
        self.assertIsNone(dispatch.parse_triage_response("not json"))

    def test_labels_must_be_list_of_strings(self) -> None:
        self.assertIsNone(
            dispatch.parse_triage_response(
                '{"action": "label", "target": "fain", "labels": {"x": 1}}'
            )
        )


class TriageIssueBranchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.api = mock.MagicMock()
        # Slice 2: live re-check перед repo-new читает лейблы через get_issue.
        self.api.get_issue.return_value = {"number": 7, "labels": []}

    def test_label_branch_existing_target(self) -> None:
        with mock.patch.object(dispatch, "_llm_triage", return_value={
            "action": "label", "target": "fain", "repo_name": "", "labels": ["allow-deps"],
        }), mock.patch.object(dispatch, "load_target", return_value={}):
            alias = dispatch.triage_issue(
                self.api, "o/core", 7, issue(7, "Задача"), ["harness:task"]
            )
        self.assertEqual(alias, "fain")
        self.api.add_labels.assert_called_once_with(
            "o/core", 7, ["target:fain", "allow-deps"]
        )

    def test_label_branch_unknown_target_clarifies(self) -> None:
        with mock.patch.object(dispatch, "_llm_triage", return_value={
            "action": "label", "target": "nope", "repo_name": "", "labels": [],
        }), mock.patch.object(dispatch, "load_target", side_effect=HarnessError("нет")):
            alias = dispatch.triage_issue(self.api, "o/core", 7, issue(7), [])
        self.assertIsNone(alias)
        self.api.add_labels.assert_not_called()
        self.api.comment.assert_called_once()
        self.assertIn("не резолвится", self.api.comment.call_args[0][2])

    def test_archived_target_clarifies(self) -> None:
        # sandbox/lab остались фикстурами с enabled: false — triage не должен
        # отправлять туда задачу (репозиториев больше нет).
        with mock.patch.object(dispatch, "_llm_triage", return_value={
            "action": "label", "target": "sandbox", "repo_name": "", "labels": [],
        }), mock.patch.object(dispatch, "load_target", return_value={"enabled": False}):
            alias = dispatch.triage_issue(self.api, "o/core", 7, issue(7), [])
        self.assertIsNone(alias)
        self.api.add_labels.assert_not_called()
        self.assertIn("архив", self.api.comment.call_args[0][2])

    def test_llm_unavailable_clarifies(self) -> None:
        with mock.patch.object(dispatch, "_llm_triage", return_value=None):
            alias = dispatch.triage_issue(self.api, "o/core", 7, issue(7), [])
        self.assertIsNone(alias)
        self.api.comment.assert_called_once()
        self.assertIn("triage", self.api.comment.call_args[0][2])

    def test_clarify_action_comments(self) -> None:
        with mock.patch.object(dispatch, "_llm_triage", return_value={
            "action": "clarify", "target": "", "repo_name": "", "labels": [],
        }):
            alias = dispatch.triage_issue(self.api, "o/core", 7, issue(7), [])
        self.assertIsNone(alias)
        self.assertIn("уточнение", self.api.comment.call_args[0][2])

    def test_deterministic_phrase_uses_create_repo(self) -> None:
        with mock.patch.object(dispatch, "_triage_create_repo", return_value="notes") as creator, \
             mock.patch.object(dispatch, "_llm_triage") as llm:
            alias = dispatch.triage_issue(
                self.api, "o/core", 7,
                issue(7, body="Создай репо `notes` и ленту."), [],
            )
        self.assertEqual(alias, "notes")
        llm.assert_not_called()
        self.assertEqual(creator.call_args[0][3]["repo_name"], "notes")
        self.assertIn("детерминированная", creator.call_args[0][4])


    def test_create_branch_missing_template_clarifies_no_mutation(self) -> None:
        # #228: детерминированная фраза создания без целой строки `template: vite`
        # → clarify, никаких мутаций и dispatch'ей.
        with mock.patch.object(dispatch, "_llm_triage", side_effect=AssertionError("не зовём")):
            alias = dispatch.triage_issue(
                self.api, "o/core", 9, issue(9, body="Создай репо `notes` и ленту."), [],
            )
        self.assertIsNone(alias)
        self.api.dispatch_workflow.assert_not_called()
        self.api.add_labels.assert_not_called()
        self.assertTrue(
            any("`template: vite`" in c.args[2] for c in self.api.comment.call_args_list)
        )

    def test_create_branch_with_template_marker_dispatches(self) -> None:
        self.api.list_issues.return_value = []
        self.api.issue_comments.return_value = []
        with mock.patch.object(dispatch, "_llm_triage", side_effect=AssertionError("не зовём")), \
             mock.patch.object(dispatch, "_repo_new_active_run", return_value=None), \
             mock.patch.object(dispatch, "_repo_info", return_value=None):
            self.api.get_variable.side_effect = lambda repo, name: {
                dispatch.AUTO_CREATE_SWITCH: "1",
                dispatch.AUTO_CREATE_DAILY: "5",
            }.get(name)
            self.api.default_branch.return_value = "main"
            alias = dispatch.triage_issue(
                self.api, "o/core", 9,
                issue(9, body="Создай репо `notes` и ленту.\ntemplate: vite"), [],
            )
        self.assertIs(alias, dispatch.TRIAGE_DEFERRED)
        payload = self.api.dispatch_workflow.call_args.args[3]
        self.assertEqual(payload["template"], "vite")
        self.assertEqual(payload["name"], "notes")


class DeterministicTargetTest(unittest.TestCase):
    def test_obvious_projects(self) -> None:
        self.assertEqual(dispatch.deterministic_target("Починить ленту новостей"), "fain")
        self.assertEqual(dispatch.deterministic_target("Console OAuth"), "console")
        self.assertEqual(dispatch.deterministic_target("Telegram-коннектор"), "integrations")
        self.assertEqual(dispatch.deterministic_target("Ссылка на сайте хроники"), "core")
        self.assertEqual(dispatch.deterministic_target("что-то неясное"), "")

    def test_llm_unavailable_uses_deterministic_fallback(self) -> None:
        api = mock.MagicMock()
        with mock.patch.object(dispatch, "_llm_triage", return_value=None), \
             mock.patch.object(dispatch, "load_target", return_value={}):
            alias = dispatch.triage_issue(
                api, "o/core", 61,
                issue(61, body="Добавить ссылку на сайт хроники"), [],
            )
        self.assertEqual(alias, "core")
        api.add_labels.assert_any_call("o/core", 61, ["target:core"])
        api.comment.assert_not_called()

    def test_llm_unavailable_unknown_still_clarifies(self) -> None:
        api = mock.MagicMock()
        with mock.patch.object(dispatch, "_llm_triage", return_value=None):
            alias = dispatch.triage_issue(
                api, "o/core", 7, issue(7, body="что-то совсем неясное"), [],
            )
        self.assertIsNone(alias)
        api.comment.assert_called_once()


class LlmTriageTest(unittest.TestCase):
    @staticmethod
    def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
        blocked = {
            "NVIDIA_API_KEY",
            "CORE_NVIDIA_API_KEY",
            *(f"NVIDIA_API_KEY_{i}" for i in range(1, 17)),
            "HARNESS_TRIAGE_HARNESS2_ENABLED",
            "HARNESS_TRIAGE_CANDIDATES",
            "HARNESS_TRIAGE_CANDIDATES_MAX",
            "HARNESS_TRIAGE_MODEL",
        }
        env = {k: v for k, v in os.environ.items() if k not in blocked}
        # Тесты одиночного пути triage (discriminator, приоритет alias и т.п.)
        # явно фиксируют opt-out Harness2: в репозитории схема включена по
        # умолчанию, а здесь проверяется контракт одиночного вызова.
        env["HARNESS_TRIAGE_HARNESS2_ENABLED"] = "0"
        if extra:
            env.update(extra)
        return env

    def test_no_api_key_fails_soft(self) -> None:
        with mock.patch.dict(os.environ, self._clean_env(), clear=True):
            self.assertIsNone(dispatch._llm_triage("Задача"))

    def test_model_error_fails_soft(self) -> None:
        with mock.patch.dict(os.environ, self._clean_env({"NVIDIA_API_KEY": "k"}), clear=True), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=HarnessError("451")):
            self.assertIsNone(dispatch._llm_triage("Задача"))

    def test_valid_json_passes(self) -> None:
        with mock.patch.dict(os.environ, self._clean_env({"NVIDIA_API_KEY": "k"}), clear=True), \
             mock.patch.object(dispatch, "call_triage_model", return_value='{"action": "clarify"}'):
            decision = dispatch._llm_triage("Задача")
        self.assertEqual(decision["action"], "clarify")

    def test_selects_q1_odd_key_by_discriminator(self) -> None:
        seen: list[str] = []

        def fake_call(text: str, *, model: str, api_key: str) -> str:
            seen.append(api_key)
            return '{"action": "clarify"}'

        env = self._clean_env({
            "NVIDIA_API_KEY_1": "vk-odd-1-secret",
            "NVIDIA_API_KEY_2": "vk-even-2-secret",
            "NVIDIA_API_KEY_3": "vk-odd-3-secret",
        })
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
            dispatch._llm_triage("Задача", discriminator=0)
            dispatch._llm_triage("Задача", discriminator=1)
        self.assertEqual(seen, ["vk-odd-1-secret", "vk-odd-3-secret"])

    def test_config_alias_takes_priority_over_odd_keys(self) -> None:
        seen: list[str] = []

        def fake_call(text: str, *, model: str, api_key: str) -> str:
            seen.append(api_key)
            return '{"action": "clarify"}'

        env = self._clean_env({
            "NVIDIA_API_KEY": "vk-alias-base-secret",
            "NVIDIA_API_KEY_1": "vk-odd-1-secret",
            "NVIDIA_API_KEY_3": "vk-odd-3-secret",
        })
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
            dispatch._llm_triage("Задача", discriminator=1)
        self.assertEqual(seen, ["vk-alias-base-secret"])

    def test_q2_only_key_is_ignored_and_fails_soft(self) -> None:
        env = self._clean_env({"NVIDIA_API_KEY_2": "vk-even-2-secret"})
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "call_triage_model") as call_mock, \
             contextlib.redirect_stdout(buf):
            decision = dispatch._llm_triage("Задача")
        self.assertIsNone(decision)
        call_mock.assert_not_called()
        self.assertNotIn("vk-even-2-secret", buf.getvalue())

    def test_invalid_config_fails_soft_without_crashing(self) -> None:
        env = self._clean_env({"NVIDIA_API_KEY_1": "vk-odd-1-secret"})
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(
                 dispatch,
                 "_load_fah_config",
                 return_value={"providers": {"nvidia": {"queue": "service"}}},
             ), \
             mock.patch.object(dispatch, "call_triage_model") as call_mock, \
             contextlib.redirect_stdout(buf):
            decision = dispatch._llm_triage("Задача")
        self.assertIsNone(decision)
        call_mock.assert_not_called()
        self.assertNotIn("vk-odd-1-secret", buf.getvalue())

    def test_no_secret_value_leak_on_selector_or_model_error(self) -> None:
        q2_secret = "vk-secret-q2-do-not-leak"
        q1_secret = "vk-secret-q1-do-not-leak"
        buf = io.StringIO()
        with mock.patch.dict(os.environ, self._clean_env({"NVIDIA_API_KEY_2": q2_secret}), clear=True), \
             contextlib.redirect_stdout(buf):
            self.assertIsNone(dispatch._llm_triage("Задача"))
        with mock.patch.dict(os.environ, self._clean_env({"NVIDIA_API_KEY_1": q1_secret}), clear=True), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=HarnessError(f"bad {q1_secret}")), \
             contextlib.redirect_stdout(buf):
            self.assertIsNone(dispatch._llm_triage("Задача"))
        output = buf.getvalue()
        self.assertNotIn(q2_secret, output)
        self.assertNotIn(q1_secret, output)

    def test_triage_issue_passes_number_as_discriminator(self) -> None:
        api = mock.MagicMock()
        seen: list[str] = []

        def fake_call(text: str, *, model: str, api_key: str) -> str:
            seen.append(api_key)
            return '{"action": "clarify"}'

        env = self._clean_env({
            "NVIDIA_API_KEY_1": "vk-odd-1-secret",
            "NVIDIA_API_KEY_3": "vk-odd-3-secret",
        })
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
            dispatch.triage_issue(api, "o/core", 41, issue(41, body="неоднозначно"), [])
        self.assertEqual(seen, ["vk-odd-3-secret"])


class TriageCreateRepoGatesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.api = mock.MagicMock()
        self.api.get_issue.return_value = {"number": 7, "labels": []}
        self.api.list_issues.return_value = []
        self.decision = {
            "action": "create_repo", "target": "",
            "repo_name": "harness-notes", "labels": ["allow-deps"],
        }

    def _create(self) -> str | None:
        return dispatch._triage_create_repo(
            self.api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )

    def test_switch_off_clarifies(self) -> None:
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "0",
        }.get(name)
        self.assertIsNone(self._create())
        self.api.dispatch_workflow.assert_not_called()
        self.assertIn("автосоздание выключено", self.api.comment.call_args[0][2])

    def test_daily_cap_clarifies(self) -> None:
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "1",
        }.get(name)
        # Репо ещё нет: именно новый запуск ограничен дневным капом.
        self.api.get_repo.side_effect = GitHubError(404, "Not Found", "u")
        self.api.issue_comments.return_value = []
        self.api.list_issues.return_value = [
            {"number": 9, "created_at": dispatch.utcnow()[:10] + "T00:00:00Z"},
        ]
        self.api.get_repo.side_effect = GitHubError(404, "Not Found", "u")
        self.api.issue_comments.return_value = []
        self.assertIsNone(self._create())
        self.api.dispatch_workflow.assert_not_called()
        self.assertIn("кап", self.api.comment.call_args[0][2])

    def test_invalid_name_clarifies(self) -> None:
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "2",
        }.get(name)
        self.decision["repo_name"] = "harness-`bad`"
        self.assertIsNone(self._create())
        self.api.dispatch_workflow.assert_not_called()
        self.assertIn("не подходит", self.api.comment.call_args[0][2])

    def test_dispatch_error_clarifies(self) -> None:
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "2",
        }.get(name)
        self.api.default_branch.return_value = "main"
        self.api.get_repo.side_effect = GitHubError(404, "Not Found", "u")
        self.api.issue_comments.return_value = []
        self.api.dispatch_workflow.side_effect = HarnessError("no permission")
        with mock.patch.dict(os.environ, {"HARNESS_MANAGE_REPO": "o/fah-manage-settings"}):
            self.assertIsNone(self._create())
        self.assertIn("не удалось запустить", self.api.comment.call_args[0][2])

    def test_success_registers_target_without_clarify(self) -> None:
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "2",
        }.get(name)
        self.api.default_branch.return_value = "main"
        # repo-new асинхронен: первый dispatch только запускает bootstrap.
        self.api.get_repo.side_effect = [
            GitHubError(404, "Not Found", "u"),
            {"default_branch": "main"},
        ]
        self.api.issue_comments.return_value = []

        def get(path, *args, **kwargs):
            # BR-2: регистрации ещё нет ни файлом, ни PR.
            if "/contents/targets/" in str(path):
                raise GitHubError(404, "Not Found", "u")
            if "/pulls?" in str(path):
                return []
            return {}

        self.api.get.side_effect = get
        with mock.patch.dict(os.environ, {"HARNESS_MANAGE_REPO": "o/fah-manage-settings"}):
            first = self._create()
        self.assertIs(first, dispatch.TRIAGE_DEFERRED)
        self.assertEqual(
            [call.args[1] for call in self.api.dispatch_workflow.call_args_list],
            ["repo-new.yml"],
        )

        # Следующий dispatch видит успешный run и подтверждённый artifact.
        self.api.get_repo.side_effect = None
        self.api.get_repo.return_value = {"default_branch": "main"}
        marker = {
            "state": "pending", "repo": "o/harness-notes", "attempts": 1,
            "at": dispatch.utcnow(), "run_id": 991,
        }
        confirmed = {
            "kind": "success", "run_id": 991, "run_url": "https://example/run/991",
            "detail": "bootstrap-result подтверждён",
        }
        with mock.patch.object(dispatch, "_repo_create_marker", return_value=marker), \
             mock.patch.object(dispatch, "_repo_new_attempt_state", return_value=confirmed):
            alias = self._create()
        self.assertEqual(alias, "harness-notes")
        # repo-new — на manage-репо, target-register — на core.
        register = [
            call for call in self.api.dispatch_workflow.call_args_list
            if call.args[1] == dispatch.TARGET_REGISTER_WORKFLOW
        ]
        self.assertEqual(len(register), 1)
        self.assertEqual(register[0].args[0], "o/core")
        self.assertEqual(
            register[0].args[3],
            {"alias": "harness-notes", "repo": "o/harness-notes", "branch": "main", "issue": 7},
        )
        # Variable-мост: JSON минимального манифеста (PR может быть ещё не смержен).
        self.api.set_variable.assert_called_once()
        repo, name, value = self.api.set_variable.call_args.args
        self.assertEqual(repo, "o/core")
        self.assertEqual(name, "HARNESS_TARGET_HARNESS_NOTES")
        manifest = json.loads(value)
        self.assertEqual(manifest["repo"], "o/harness-notes")
        self.assertEqual(manifest["mode"], "app")
        self.assertEqual(manifest["auto_labels"], ["allow-tests"])
        self.api.add_labels.assert_any_call("o/core", 7, ["target:harness-notes", "allow-deps"])
        # Clarify оператору больше не нужен.
        bodies = [call.args[2] for call in self.api.comment.call_args_list]
        self.assertFalse(any("нужен оператор" in body for body in bodies))

    def test_success_with_manifest_returns_alias(self) -> None:
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "2",
        }.get(name)
        self.api.default_branch.return_value = "main"
        self.api.get_repo.return_value = {"default_branch": "main"}
        self.api.issue_comments.return_value = []
        with mock.patch.dict(os.environ, {"HARNESS_MANAGE_REPO": "o/fah-manage-settings"}), \
             mock.patch.object(dispatch, "load_target", return_value={}):
            alias = self._create()
        self.assertEqual(alias, "harness-notes")
        self.api.add_labels.assert_any_call("o/core", 7, ["target:harness-notes", "allow-deps"])


class RepoTemplateGateTest(unittest.TestCase):
    """#228: template автосоздания — только целой строкой `template: vite`.

    Missing/unknown/non-web шаблоны и leaf — fail-closed ДО repo-new dispatch
    и любых мутаций (лейблы, variables, target-register).
    """

    def setUp(self) -> None:
        self.api = mock.MagicMock()
        self.api.get_issue.return_value = {"number": 7, "labels": []}
        self.api.list_issues.return_value = []
        self.decision = {
            "action": "create_repo", "target": "",
            "repo_name": "harness-notes", "labels": [],
        }

    def _create(self, body: str):
        return dispatch._triage_create_repo(
            self.api, "o/core", 7, self.decision, "LLM", issue_body=body
        )

    def _comments(self) -> list[str]:
        return [c.args[2] for c in self.api.comment.call_args_list]

    def test_missing_template_clarifies_without_mutations(self) -> None:
        result = self._create("Создай репо harness-notes и ленту.")
        self.assertIsNone(result)
        self.api.dispatch_workflow.assert_not_called()
        self.api.add_labels.assert_not_called()
        # Гейт template — раньше switch-гейта: выключатель не читается
        # (коллизия alias может проверить только свой variable-мост).
        self.assertFalse(
            any(
                call.args[1] == dispatch.AUTO_CREATE_SWITCH
                for call in self.api.get_variable.call_args_list
            )
        )
        self.assertTrue(any("`template: vite`" in b for b in self._comments()))

    def test_unknown_template_clarifies_without_mutations(self) -> None:
        result = self._create("template: app\nСоздай репо harness-notes.")
        self.assertIsNone(result)
        self.api.dispatch_workflow.assert_not_called()
        self.api.add_labels.assert_not_called()
        self.assertTrue(
            any("не поддерживается triage" in b and "`app`" in b
                for b in self._comments())
        )

    def test_leaf_template_not_supported_via_triage(self) -> None:
        result = self._create("template: leaf\nСоздай репо harness-notes.")
        self.assertIsNone(result)
        self.api.dispatch_workflow.assert_not_called()
        self.assertTrue(
            any("`leaf` не поддерживается" in b for b in self._comments())
        )

    def test_inline_mention_is_not_a_marker(self) -> None:
        # Целая строка обязательна: упоминание внутри предложения — не маркер.
        result = self._create("шаблон укажите как template: vite в тексте задачи")
        self.assertIsNone(result)
        self.api.dispatch_workflow.assert_not_called()
        self.assertTrue(any("`template: vite`" in b for b in self._comments()))

    def test_vite_marker_variants_pass_the_gate(self) -> None:
        # Backticks/регистр/пробелы — ок (как у маркера llm: freellmapi).
        # Дальше сработает следующий гейт (switch=0) — это доказывает,
        # что template-гейт пройден: clarify про выключатель, не про шаблон.
        for body in ("`template: vite`", "TEMPLATE: VITE", "  template:   vite  "):
            with self.subTest(body=body):
                self.api.reset_mock()
                self.api.get_variable.side_effect = lambda repo, name: (
                    "0" if name == dispatch.AUTO_CREATE_SWITCH else None
                )
                self.assertIsNone(self._create(body + "\nСоздай репо."))
                self.api.dispatch_workflow.assert_not_called()
                self.assertTrue(
                    any("автосоздание выключено" in b for b in self._comments())
                )

    def test_extract_repo_template_units(self) -> None:
        self.assertEqual(dispatch.extract_repo_template("template: vite"), "vite")
        self.assertEqual(dispatch.extract_repo_template("`template: vite`"), "vite")
        self.assertEqual(dispatch.extract_repo_template("TEMPLATE: VITE"), "vite")
        self.assertEqual(dispatch.extract_repo_template("template: vite (web)"), "")
        self.assertEqual(dispatch.extract_repo_template("template: leaf"), "")
        self.assertEqual(dispatch.extract_repo_template(""), "")
        self.assertEqual(dispatch.declared_repo_template("template: app"), "app")
        self.assertEqual(dispatch.declared_repo_template("нет шаблона"), "")

    def test_dispatch_payload_carries_explicit_template(self) -> None:
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "5",
        }.get(name)
        self.api.default_branch.return_value = "main"
        self.api.get_repo.side_effect = GitHubError(404, "Not Found", "u")
        result = self._create("template: vite\nСоздай репо harness-notes.")
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        payload = self.api.dispatch_workflow.call_args.args[3]
        self.assertEqual(
            payload,
            {"mode": "create", "name": "harness-notes",
             "alias": "harness-notes", "template": "vite", "private": "false"},
        )


class TriageCreateRepoPendingTest(unittest.TestCase):
    """repo-new асинхронен: репо может появиться не сразу (инцидент #169)."""

    def setUp(self) -> None:
        self.api = mock.MagicMock()
        self.api.get_issue.return_value = {"number": 7, "labels": []}
        self.api.list_issues.return_value = []
        self.api.issue_comments.return_value = []
        self.decision = {
            "action": "create_repo", "target": "",
            "repo_name": "harness-notes", "labels": ["allow-deps"],
        }
        self.env = mock.patch.dict(
            os.environ, {"HARNESS_MANAGE_REPO": "o/fah-manage-settings"}
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def _enable(self, **extra: str) -> None:
        values = {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "2",
        }
        values.update(extra)
        self.api.get_variable.side_effect = lambda repo, name: values.get(name)

    def _create(self):
        return dispatch._triage_create_repo(
            self.api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )

    def _comment_bodies(self) -> list[str]:
        return [call.args[2] for call in self.api.comment.call_args_list]

    def _added_labels(self) -> list[str]:
        return [label for call in self.api.add_labels.call_args_list for label in call.args[2]]

    def test_repo_404_first_dispatch_defers_and_marks_pending(self) -> None:
        self._enable()
        self.api.default_branch.return_value = "main"
        self.api.get_repo.side_effect = GitHubError(404, "Not Found", "u")
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        # repo-new dispatchнулся ровно один раз, register_target — нет.
        workflows = [call.args[1] for call in self.api.dispatch_workflow.call_args_list]
        self.assertEqual(workflows, ["repo-new.yml"])
        # Ложного успеха нет: ни autocreated, ни «репозиторий создан», ни регистрации.
        self.assertNotIn(dispatch.AUTO_CREATED_LABEL, self._added_labels())
        self.assertNotIn("target:harness-notes", self._added_labels())
        self.assertFalse(any("репозиторий создан" in b for b in self._comment_bodies()))
        # Progress-комментарий помечен pending (state pending, repo_create marker).
        self.assertTrue(
            any("ожидаю создания репо" in b for b in self._comment_bodies()),
            self._comment_bodies(),
        )

    def test_repo_exists_on_recheck_after_dispatch_finishes(self) -> None:
        self._enable()
        self.api.default_branch.return_value = "main"
        self.api.get_repo.side_effect = [
            GitHubError(404, "Not Found", "u"),
            {"default_branch": "main"},
        ]
        first = self._create()
        self.assertIs(first, dispatch.TRIAGE_DEFERRED)
        # Прогон repo-new завершился успешно, репо появилось: подтверждаем
        # по create/exists-артефакту нужного репозитория.
        self.api.find_artifact.return_value = {"id": 1}

        def download(repo, run_id, name, dest):
            Path(dest).mkdir(parents=True, exist_ok=True)
            (Path(dest) / "bootstrap-result.json").write_text(
                json.dumps(
                    {"repo": "o/harness-notes", "repo_status": "created", "issue": 7}
                ),
                encoding="utf-8",
            )

        self.api.download_artifact_named.side_effect = download
        finished = (
            datetime.now(timezone.utc) - timedelta(minutes=10)
        ).isoformat(timespec="seconds")
        at = datetime.now(timezone.utc) - timedelta(minutes=11)
        self.api.issue_comments.return_value = [
            progress_comment(repo_create_payload("o/harness-notes", at, run_id=444, attempts=1))
        ]
        self.api.get_workflow_run.return_value = {
            "id": 444,
            "status": "completed",
            "conclusion": "success",
            "updated_at": finished,
        }
        second = self._create()
        self.assertEqual(second, "harness-notes")
        self.assertIn(dispatch.AUTO_CREATED_LABEL, self._added_labels())

    def test_repo_exists_but_run_in_progress_is_not_done(self) -> None:
        # GET 200 != успех: repo-new мог создать репо и ещё bootstrap'ить.
        # Ни done marker, ни «репозиторий создан» до conclusion=success.
        self._enable()
        at = datetime.now(timezone.utc) - timedelta(minutes=2)
        self.api.issue_comments.return_value = [
            progress_comment(repo_create_payload("o/harness-notes", at, run_id=555, attempts=1))
        ]
        self.api.get_repo.return_value = {"default_branch": "main"}
        self.api.get_workflow_run.return_value = {
            "id": 555,
            "status": "in_progress",
            "run_started_at": dispatch.utcnow(),
        }
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.assertNotIn(dispatch.AUTO_CREATED_LABEL, self._added_labels())
        written = [call.args[2] for call in self.api.update_comment.call_args_list]
        self.assertFalse(any('"state": "done"' in body for body in written))
        self.assertFalse(
            any("репозиторий создан" in b for b in self._comment_bodies())
        )

    def test_repo_exists_with_unexpected_default_branch_clarifies(self) -> None:
        self._enable()
        self.api.get_repo.return_value = {"default_branch": "master"}
        result = self._create()
        self.assertIsNone(result)
        self.assertIn("default branch", self.api.comment.call_args[0][2])
        self.assertNotIn(dispatch.AUTO_CREATED_LABEL, self._added_labels())

    def test_repo_already_exists_skips_repo_new(self) -> None:
        self._enable()
        self.api.default_branch.return_value = "main"
        self.api.get_repo.return_value = {"default_branch": "main"}
        result = self._create()
        self.assertEqual(result, "harness-notes")
        workflows = [call.args[1] for call in self.api.dispatch_workflow.call_args_list]
        self.assertNotIn("repo-new.yml", workflows)
        self.assertIn(dispatch.AUTO_CREATED_LABEL, self._added_labels())

    def test_pending_fresh_defers_without_redispatch_or_clarify(self) -> None:
        self._enable()
        fresh = datetime.now(timezone.utc)
        self.api.issue_comments.return_value = [
            progress_comment(repo_create_payload("o/harness-notes", fresh))
        ]
        self.api.get_repo.side_effect = GitHubError(404, "Not Found", "u")
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.api.dispatch_workflow.assert_not_called()
        bodies = self._comment_bodies()
        self.assertFalse(any("triage — нужен оператор" in b for b in bodies))
        self.assertNotIn(dispatch.AUTO_CREATED_LABEL, self._added_labels())
        # Маркер repo_create.at не перезаписывается — таймаут считается от
        # первого dispatch, а не от последнего отложения.
        written = [call.args[2] for call in self.api.update_comment.call_args_list]
        self.assertTrue(any(fresh.isoformat(timespec="seconds") in body for body in written))

    def test_pending_stale_retries_repo_new_without_false_success(self) -> None:
        # Протухшая попытка без прогона — не «создано»: bounded-повтор, а не
        # вечная отложенная задача и не ложный успех.
        self._enable()
        stale = datetime.now(timezone.utc) - timedelta(minutes=6)
        self.api.issue_comments.return_value = [
            progress_comment(repo_create_payload("o/harness-notes", stale))
        ]
        self.api.get_repo.side_effect = GitHubError(404, "Not Found", "u")
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        workflows = [call.args[1] for call in self.api.dispatch_workflow.call_args_list]
        self.assertEqual(workflows, ["repo-new.yml"])
        bodies = self._comment_bodies()
        self.assertFalse(any("репозиторий создан" in b for b in bodies))
        self.assertNotIn(dispatch.AUTO_CREATED_LABEL, self._added_labels())

    def test_pending_marker_for_other_repo_is_ignored(self) -> None:
        self._enable()
        self.api.default_branch.return_value = "main"
        fresh = datetime.now(timezone.utc)
        self.api.issue_comments.return_value = [
            progress_comment(repo_create_payload("o/other-repo", fresh))
        ]
        self.api.get_repo.side_effect = GitHubError(404, "Not Found", "u")
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        workflows = [call.args[1] for call in self.api.dispatch_workflow.call_args_list]
        self.assertEqual(workflows, ["repo-new.yml"])

    def test_wait_variable_zero_retries_immediately(self) -> None:
        self._enable(REPO_CREATE_WAIT_MINUTES="0")
        fresh = datetime.now(timezone.utc)
        self.api.issue_comments.return_value = [
            progress_comment(repo_create_payload("o/harness-notes", fresh))
        ]
        self.api.get_repo.side_effect = GitHubError(404, "Not Found", "u")
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        workflows = [call.args[1] for call in self.api.dispatch_workflow.call_args_list]
        self.assertEqual(workflows, ["repo-new.yml"])
        self.assertFalse(
            any("репозиторий создан" in b for b in self._comment_bodies())
        )


class TriageCreateRepoRunStateTest(unittest.TestCase):
    """Состояние прогона repo-new читается явно: cancelled ≠ создан (#169)."""

    def setUp(self) -> None:
        self.api = mock.MagicMock()
        self.api.get_issue.return_value = {"number": 7, "labels": []}
        self.api.list_issues.return_value = []
        self.api.issue_comments.return_value = []
        self.api.default_branch.return_value = "main"
        self.api.get_repo.side_effect = GitHubError(404, "Not Found", "u")
        self.api.get.return_value = {}
        self.decision = {
            "action": "create_repo", "target": "",
            "repo_name": "harness-notes", "labels": ["allow-deps"],
        }
        self.env = mock.patch.dict(
            os.environ, {"HARNESS_MANAGE_REPO": "o/fah-manage-settings"}
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        values = {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "2",
        }
        self.api.get_variable.side_effect = lambda repo, name: values.get(name)

    def _marker(self, **extra) -> None:
        at = datetime.now(timezone.utc) - timedelta(minutes=10)
        self.api.issue_comments.return_value = [
            progress_comment(repo_create_payload("o/harness-notes", at, **extra))
        ]

    def _create(self):
        return dispatch._triage_create_repo(
            self.api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )

    def _workflows(self) -> list[str]:
        return [call.args[1] for call in self.api.dispatch_workflow.call_args_list]

    def _comment_bodies(self) -> list[str]:
        return [call.args[2] for call in self.api.comment.call_args_list]

    def _added_labels(self) -> list[str]:
        return [
            label
            for call in self.api.add_labels.call_args_list
            for label in call.args[2]
        ]

    def _progress_bodies(self) -> list[str]:
        return [call.args[2] for call in self.api.update_comment.call_args_list]

    def test_cancelled_run_retries_and_never_claims_created(self) -> None:
        self._marker(run_id=111, attempts=1)
        self.api.get_workflow_run.return_value = {
            "id": 111,
            "status": "completed",
            "conclusion": "cancelled",
            "html_url": "https://github.com/o/fah-manage-settings/actions/runs/111",
        }
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        # Ровно один повторный repo-new: отменённый прогон — не «создано».
        self.assertEqual(self._workflows(), ["repo-new.yml"])
        self.assertFalse(any("репозиторий создан" in b for b in self._comment_bodies()))
        self.assertNotIn(dispatch.AUTO_CREATED_LABEL, self._added_labels())
        # Счётчик попыток вырос — лимит повторов виден следующему dispatch.
        self.assertTrue(any('"attempts": 2' in b for b in self._progress_bodies()))

    def test_cancelled_run_after_max_attempts_clarifies(self) -> None:
        self._marker(run_id=111, attempts=3)
        self.api.get_workflow_run.return_value = {
            "id": 111,
            "status": "completed",
            "conclusion": "cancelled",
        }
        result = self._create()
        self.assertIsNone(result)
        self.assertEqual(self._workflows(), [])
        bodies = self._comment_bodies()
        self.assertTrue(any("repo-new не создал репо" in b for b in bodies), bodies)
        self.assertNotIn(dispatch.AUTO_CREATED_LABEL, self._added_labels())
        self.assertFalse(any("репозиторий создан" in b for b in bodies))

    def test_failed_run_retries(self) -> None:
        self._marker(run_id=222, attempts=1)
        self.api.get_workflow_run.return_value = {
            "id": 222,
            "status": "completed",
            "conclusion": "failure",
        }
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.assertEqual(self._workflows(), ["repo-new.yml"])
        self.assertFalse(any("репозиторий создан" in b for b in self._comment_bodies()))

    def test_running_run_defers_without_redispatch(self) -> None:
        self._marker(run_id=333, attempts=1)
        self.api.get_workflow_run.return_value = {
            "id": 333,
            "status": "in_progress",
            "run_started_at": dispatch.utcnow(),
        }
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.assertEqual(self._workflows(), [])
        self.assertFalse(any("репозиторий создан" in b for b in self._comment_bodies()))

    def test_existing_repo_does_not_finish_while_run_in_progress(self) -> None:
        # GET /repos=200 во время bootstrap не равен «репозиторий создан»:
        # target-register и AUTOCREATED не должны появляться до успеха run.
        self._marker(run_id=336, attempts=1)
        self.api.get_workflow_run.return_value = {
            "id": 336,
            "status": "in_progress",
            "run_started_at": dispatch.utcnow(),
        }
        self.api.get_repo.side_effect = None
        self.api.get_repo.return_value = {"default_branch": "main"}
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.assertEqual(self._workflows(), [])
        self.assertNotIn(dispatch.AUTO_CREATED_LABEL, self._added_labels())
        self.assertNotIn("target:harness-notes", self._added_labels())
        self.assertFalse(any("репозиторий создан" in b for b in self._comment_bodies()))

    def test_existing_repo_does_not_finish_after_cancelled_run(self) -> None:
        self._marker(run_id=337, attempts=1)
        self.api.get_workflow_run.return_value = {
            "id": 337,
            "status": "completed",
            "conclusion": "cancelled",
        }
        self.api.get_repo.side_effect = None
        self.api.get_repo.return_value = {"default_branch": "main"}
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.assertEqual(self._workflows(), ["repo-new.yml"])
        self.assertNotIn(dispatch.AUTO_CREATED_LABEL, self._added_labels())
        self.assertNotIn("target:harness-notes", self._added_labels())
        self.assertFalse(any("репозиторий создан" in b for b in self._comment_bodies()))

    def test_successful_run_without_repo_retries_after_wait(self) -> None:
        self._marker(run_id=444, attempts=1)
        finished = (
            datetime.now(timezone.utc) - timedelta(minutes=10)
        ).isoformat(timespec="seconds")
        self.api.get_workflow_run.return_value = {
            "id": 444,
            "status": "completed",
            "conclusion": "success",
            "updated_at": finished,
        }
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.assertEqual(self._workflows(), ["repo-new.yml"])
        self.assertFalse(any("репозиторий создан" in b for b in self._comment_bodies()))

    def test_active_repo_new_run_blocks_second_dispatch(self) -> None:
        # Второй dispatch repo-new при живом прогоне отменяет первый
        # (concurrency-группа manage-repo-new) — ждём, а не запускаем новый.
        self.api.get.return_value = {
            "workflow_runs": [
                {
                    "id": 555,
                    "status": "in_progress",
                    "created_at": dispatch.utcnow(),
                }
            ]
        }
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.assertEqual(self._workflows(), [])
        self.assertFalse(any("репозиторий создан" in b for b in self._comment_bodies()))




class RepoCreateDispatchHardeningTest(unittest.TestCase):
    """Fail-closed инварианты repo-new: marker, active-run, artifact и cap."""

    def setUp(self) -> None:
        self.api = mock.MagicMock()
        # Slice 2: live re-check перед repo-new читает лейблы через get_issue.
        self.api.get_issue.return_value = {"number": 7, "labels": []}
        self.api.list_issues.return_value = []
        self.api.issue_comments.return_value = []
        self.api.default_branch.return_value = "main"
        self.api.get_repo.side_effect = GitHubError(404, "Not Found", "u")
        self.api.get.return_value = {}
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "2",
        }.get(name)
        self.decision = {
            "action": "create_repo", "target": "",
            "repo_name": "harness-notes", "labels": ["allow-deps"],
        }
        self.env = mock.patch.dict(
            os.environ, {"HARNESS_MANAGE_REPO": "o/fah-manage-settings"}
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def _create(self):
        return dispatch._triage_create_repo(
            self.api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )

    def test_active_run_api_error_fails_closed_without_dispatch(self) -> None:
        self.api.get.side_effect = HarnessError("actions unavailable")
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.api.dispatch_workflow.assert_not_called()

    def test_attempt_marker_is_written_before_workflow_dispatch(self) -> None:
        events: list[str] = []

        def marker(*args, **kwargs) -> bool:
            events.append("marker")
            return True

        def workflow(*args, **kwargs) -> None:
            events.append("dispatch")

        self.api.dispatch_workflow.side_effect = workflow
        with mock.patch.object(dispatch, "upsert_progress", side_effect=marker):
            result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.assertEqual(events, ["marker", "dispatch"])

    def test_marker_upsert_failure_prevents_workflow_dispatch(self) -> None:
        # Первый read marker'а проходит, запись progress падает. Раньше upsert
        # проглатывал ошибку, поэтому workflow запускался без durable-marker'а.
        self.api.issue_comments.side_effect = [
            [],
            HarnessError("progress unavailable"),
        ]
        result = self._create()
        self.assertIsNone(result)
        self.api.dispatch_workflow.assert_not_called()
        bodies = [call.args[2] for call in self.api.comment.call_args_list]
        self.assertTrue(any("marker repo-new" in body for body in bodies), bodies)

    def test_find_run_does_not_require_artifact_before_success(self) -> None:
        # Production-marker пишется ДО dispatch и сначала не имеет run_id.
        # Running/failed run обязан находиться по времени без artifact.
        run = {"id": 901, "created_at": dispatch.utcnow(), "status": "in_progress"}
        with mock.patch.object(dispatch, "_repo_new_runs", return_value=[run]), \
             mock.patch.object(dispatch, "_repo_new_run_artifact") as artifact:
            found = dispatch._find_repo_new_run(
                self.api, "o/fah-manage-settings", "o/harness-notes",
                dispatch._parse_ts(run["created_at"]),
            )
        self.assertEqual(found, run)
        artifact.assert_not_called()

    def test_fallback_running_and_failed_without_run_id_or_artifact(self) -> None:
        marker = {
            "state": "pending", "repo": "o/harness-notes", "attempts": 1,
            "at": dispatch.utcnow(),
        }
        for status, conclusion, expected in (
            ("in_progress", None, "running"),
            ("completed", "failure", "failed"),
            ("completed", "cancelled", "failed"),
        ):
            with self.subTest(expected=expected, conclusion=conclusion):
                run = {
                    "id": 901, "created_at": dispatch.utcnow(),
                    "status": status, "conclusion": conclusion,
                }
                with mock.patch.object(dispatch, "_repo_new_runs", return_value=[run]), \
                     mock.patch.object(dispatch, "_repo_new_run_artifact") as artifact:
                    info = dispatch._repo_new_attempt_state(
                        self.api, "o/fah-manage-settings", "o/harness-notes", marker
                    )
                self.assertEqual(info["kind"], expected)
                self.assertEqual(info["run_id"], 901)
                artifact.assert_not_called()

    def test_actions_and_artifact_api_errors_are_unavailable_not_failed(self) -> None:
        marker = {
            "state": "pending", "repo": "o/harness-notes", "attempts": 1,
            "at": dispatch.utcnow(), "run_id": 902,
        }
        self.api.get_workflow_run.side_effect = HarnessError("actions unavailable")
        info = dispatch._repo_new_attempt_state(
            self.api, "o/fah-manage-settings", "o/harness-notes", marker
        )
        self.assertEqual(info["kind"], "unavailable")

        self.api.get_workflow_run.side_effect = None
        self.api.get_workflow_run.return_value = {
            "id": 902, "status": "completed", "conclusion": "success",
        }
        with mock.patch.object(
            dispatch, "_repo_new_run_artifact", side_effect=HarnessError("artifact unavailable")
        ):
            info = dispatch._repo_new_attempt_state(
                self.api, "o/fah-manage-settings", "o/harness-notes", marker
            )
        self.assertEqual(info["kind"], "unavailable")

    def test_repo_new_dispatch_creates_public_target_repo(self) -> None:
        # Репо, созданное харнесом, должно быть публичным: external verify и
        # Pages не работают в приватном target (#191).
        self.api.issue_comments.return_value = []
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        calls = self.api.dispatch_workflow.call_args_list
        self.assertEqual([call.args[1] for call in calls], ["repo-new.yml"])
        inputs = calls[0].args[3]
        self.assertEqual(str(inputs.get("private")).lower(), "false")

    def test_unavailable_attempt_never_redispatches_after_wait_timeout(self) -> None:
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        self.api.issue_comments.return_value = [
            progress_comment(repo_create_payload("o/harness-notes", old))
        ]
        with mock.patch.object(
            dispatch,
            "_repo_new_attempt_state",
            return_value={"kind": "unavailable", "detail": "API down", "age": 120.0},
        ):
            result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.api.dispatch_workflow.assert_not_called()
        self.assertFalse(any("репозиторий создан" in b for b in [
            call.args[2] for call in self.api.comment.call_args_list
        ]))

    def test_only_create_or_exists_artifact_confirms_repo(self) -> None:
        run = {"id": 903, "status": "completed", "conclusion": "success"}
        for status, expected in (
            ("created", "o/harness-notes"),
            ("exists", "o/harness-notes"),
            ("deleted", None),
            (None, None),
        ):
            with self.subTest(repo_status=status):
                payload = {"repo": "o/harness-notes"}
                if status is not None:
                    payload["repo_status"] = status
                with mock.patch.object(dispatch, "_repo_new_run_artifact", return_value=payload):
                    self.assertEqual(
                        dispatch._repo_new_run_artifact_repo(
                            self.api, "o/fah-manage-settings", run
                        ),
                        expected,
                    )

    def test_successful_run_without_matching_artifact_is_not_success(self) -> None:
        marker = {
            "state": "pending", "repo": "o/harness-notes", "attempts": 1,
            "at": dispatch.utcnow(), "run_id": 902,
        }
        self.api.get_workflow_run.return_value = {
            "id": 902, "status": "completed", "conclusion": "success",
        }
        with mock.patch.object(dispatch, "_repo_new_run_artifact_repo", return_value=None):
            info = dispatch._repo_new_attempt_state(
                self.api, "o/fah-manage-settings", "o/harness-notes", marker
            )
        self.assertEqual(info["kind"], "unknown")
        with mock.patch.object(
            dispatch, "_repo_new_run_artifact_repo", return_value="o/harness-notes"
        ):
            info = dispatch._repo_new_attempt_state(
                self.api, "o/fah-manage-settings", "o/harness-notes", marker
            )
        self.assertEqual(info["kind"], "success")

    def test_find_run_without_timestamp_is_unknown_not_foreign_run(self) -> None:
        run = {"id": 901, "created_at": dispatch.utcnow(), "status": "completed"}
        with mock.patch.object(dispatch, "_repo_new_runs", return_value=[run]):
            self.assertIsNone(
                dispatch._find_repo_new_run(
                    self.api, "o/fah-manage-settings", "o/harness-notes", None
                )
            )

    def test_done_marker_failure_does_not_drop_successful_repo(self) -> None:
        now = datetime.now(timezone.utc)
        self.api.issue_comments.return_value = [
            progress_comment(repo_create_payload("o/harness-notes", now))
        ]
        self.api.get_repo.side_effect = None
        self.api.get_repo.return_value = {"default_branch": "main"}
        with mock.patch.object(
            dispatch, "_repo_new_attempt_state",
            return_value={"kind": "success", "run_id": 900, "detail": "ok"},
        ), mock.patch.object(
            dispatch, "_finish_created_repo", return_value="harness-notes"
        ), mock.patch.object(
            dispatch, "_write_repo_create_marker",
            side_effect=HarnessError("comments down"),
        ):
            result = self._create()
        self.assertEqual(result, "harness-notes")

    def test_failed_marker_failure_does_not_hide_clarify(self) -> None:
        with mock.patch.object(
            dispatch, "_write_repo_create_marker",
            side_effect=HarnessError("comments down"),
        ), mock.patch.object(dispatch, "clarify_issue") as clarify:
            result = dispatch._repo_create_failed_attempt(
                self.api, "o/core", 7, "harness-notes", "o/harness-notes",
                "o/fah-manage-settings", 3, "cancelled", "vite",
            )
        self.assertIsNone(result)
        clarify.assert_called_once()

    def test_daily_cap_does_not_block_pending_triage(self) -> None:
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "1",
        }.get(name)
        self.api.list_issues.return_value = [
            {"number": 9, "created_at": dispatch.utcnow()[:10] + "T00:00:00Z"},
        ]
        fresh = datetime.now(timezone.utc)
        self.api.issue_comments.return_value = [
            progress_comment(repo_create_payload("o/harness-notes", fresh))
        ]
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.api.list_issues.assert_not_called()
        bodies = [call.args[2] for call in self.api.comment.call_args_list]
        self.assertFalse(any("кап" in body for body in bodies))

    def test_daily_cap_does_not_block_existing_repo_confirmation(self) -> None:
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "1",
        }.get(name)
        self.api.list_issues.return_value = [
            {"number": 9, "created_at": dispatch.utcnow()[:10] + "T00:00:00Z"},
        ]
        self.api.get_repo.side_effect = None
        self.api.get_repo.return_value = {"default_branch": "main"}
        # Кап (даже исчерпанный) не должен проверяться и блокировать
        # идемпотентное подтверждение существующего репозитория.
        with mock.patch.object(dispatch, "count_autocreated_today", return_value=99) as counter:
            result = self._create()
        self.assertEqual(result, "harness-notes")
        counter.assert_not_called()
        bodies = [call.args[2] for call in self.api.comment.call_args_list]
        self.assertFalse(any("кап" in body for body in bodies))


class RepoNewGiveUpRaceTest(unittest.TestCase):
    """Slice 2: give-up между triage и dispatch repo-new — dispatch запрещён.

    Live re-check лейблов стоит непосредственно перед dispatch (первая
    попытка и retry), чтение упало — fail-closed без dispatch, failed-marker
    не расходуется, терминальный issue не clarify'ится.
    """

    def setUp(self) -> None:
        self.api = mock.MagicMock()
        self.api.list_issues.return_value = []
        self.api.issue_comments.return_value = []
        self.api.default_branch.return_value = "main"
        self.api.get_repo.side_effect = GitHubError(404, "Not Found", "u")
        self.api.get.return_value = {}
        self.decision = {
            "action": "create_repo", "target": "",
            "repo_name": "harness-notes", "labels": ["allow-deps"],
        }
        values = {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "2",
        }
        self.api.get_variable.side_effect = lambda repo, name: values.get(name)
        self.env = mock.patch.dict(
            os.environ, {"HARNESS_MANAGE_REPO": "o/fah-manage-settings"}
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def _create(self):
        return dispatch._triage_create_repo(
            self.api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )

    def _failed_attempt(self, attempts: int):
        return dispatch._repo_create_failed_attempt(
            self.api, "o/core", 7, "harness-notes", "o/harness-notes",
            "o/fah-manage-settings", attempts, "прогон отменён", "vite",
        )

    def _bodies(self) -> list[str]:
        return [call.args[2] for call in self.api.comment.call_args_list]

    def test_give_up_at_first_dispatch_blocks_repo_new(self) -> None:
        self.api.get_issue.return_value = {
            "number": 7,
            "labels": [{"name": "harness:task"}, {"name": GIVE_UP_LABEL}],
        }
        result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.api.dispatch_workflow.assert_not_called()
        # main (#276): резерв дневного капа ставится ДО repo-new и снимается,
        # когда live re-check запретил dispatch (give-up не тратит попытку).
        self.api.add_labels.assert_called_once_with(
            "o/core", 7, [dispatch.AUTO_CREATED_RESERVED_LABEL]
        )
        self.api.remove_label.assert_any_call(
            "o/core", 7, dispatch.AUTO_CREATED_RESERVED_LABEL
        )
        self.assertFalse(any("не удалось запустить" in b for b in self._bodies()))

    def test_live_read_failure_blocks_first_repo_new_fail_closed(self) -> None:
        self.api.get_issue.side_effect = HarnessError("network down")
        with mock.patch.object(dispatch, "upsert_progress") as progress:
            result = self._create()
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.api.dispatch_workflow.assert_not_called()
        self.assertFalse(any("не удалось запустить" in b for b in self._bodies()))
        self.assertFalse(any("triage — нужен оператор" in b for b in self._bodies()))
        # Остаёмся pending: следующий dispatch перечитает live-лейблы.
        queued = [c.kwargs.get("queued") for c in progress.call_args_list]
        self.assertTrue(
            any(isinstance(q, dict) and q.get("state") == "pending" for q in queued),
            queued,
        )

    def test_give_up_blocks_retry_without_marker_or_clarify(self) -> None:
        self.api.get_issue.return_value = {
            "number": 7,
            "labels": [{"name": GIVE_UP_LABEL}],
        }
        with mock.patch.object(dispatch, "upsert_progress") as progress:
            result = self._failed_attempt(attempts=1)
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.api.dispatch_workflow.assert_not_called()
        self.api.comment.assert_not_called()
        progress.assert_not_called()

    def test_live_read_failure_blocks_retry_without_marker_or_clarify(self) -> None:
        self.api.get_issue.side_effect = HarnessError("network down")
        with mock.patch.object(dispatch, "upsert_progress") as progress:
            result = self._failed_attempt(attempts=1)
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.api.dispatch_workflow.assert_not_called()
        self.api.comment.assert_not_called()
        progress.assert_not_called()

    def test_give_up_at_exhausted_attempts_no_clarify(self) -> None:
        self.api.get_issue.return_value = {
            "number": 7,
            "labels": [{"name": GIVE_UP_LABEL}],
        }
        with mock.patch.object(dispatch, "upsert_progress") as progress:
            result = self._failed_attempt(attempts=3)
        self.assertIs(result, dispatch.TRIAGE_DEFERRED)
        self.api.dispatch_workflow.assert_not_called()
        self.api.comment.assert_not_called()
        progress.assert_not_called()

    def test_direct_dispatch_live_block_reasons(self) -> None:
        self.api.get_issue.return_value = {
            "number": 7,
            "labels": [{"name": GIVE_UP_LABEL}],
        }
        ok, reason = dispatch._dispatch_repo_new(
            self.api, "o/core", 7, "harness-notes", "o/harness-notes",
            "o/fah-manage-settings", 1, "vite",
        )
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("give-up"), reason)

        self.api.get_issue.side_effect = HarnessError("network down")
        ok, reason = dispatch._dispatch_repo_new(
            self.api, "o/core", 7, "harness-notes", "o/harness-notes",
            "o/fah-manage-settings", 1, "vite",
        )
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("unverified"), reason)
        self.api.dispatch_workflow.assert_not_called()




class FakeRepoCreateApi:
    """Минимальный GitHub-API для create_repo: лейблы и комментарии копятся."""

    def __init__(self, repo_exists: bool = True, registered: bool = False) -> None:
        self.labels: set[str] = set()
        self.comments: list[str] = []
        self.variables: dict[str, str] = {"HARNESS_AUTOCREATE_REPOS": "1"}
        self.dispatches: list[tuple[str, str, str, dict]] = []
        self.repo_exists = repo_exists
        # BR-2: durable-признак регистрации (открытый PR / файл в main),
        # а не variable-мост. Плюс ветка регистрации (#276): снимаем оба
        # сигнала, когда моделируем «регистрация потеряна».
        self.registered = registered
        self.target_branches: set[str] = set()

    def get_variable(self, repo: str, name: str) -> str | None:
        return self.variables.get(name)

    def set_variable(self, repo: str, name: str, value: str) -> str:
        self.variables[name] = value
        return value

    def add_labels(self, repo: str, number: int, names) -> None:
        self.labels.update(names)

    def remove_label(self, repo: str, number: int, name: str) -> None:
        self.labels.discard(name)

    def ensure_label(self, repo: str, name: str, color: str = "ededed", description: str = "") -> None:
        return None

    def comment(self, repo: str, number: int, body: str) -> dict:
        self.comments.append(body)
        return {}

    def issue_comments(self, repo: str, number: int) -> list[dict]:
        return []

    def list_issues(self, repo: str, labels=None, state=None, **kwargs) -> list[dict]:
        return []

    def list_pulls(self, repo: str, *, state: str = "open", head: str | None = None, base: str | None = None) -> list[dict]:
        # Второй durable-сигнал рядом с target_branches/branch_sha: пока
        # регистрация жива (флаг или ветка), pulls-all видит открытый PR.
        if self.registered or self.target_branches:
            return [{"number": 1, "state": "open"}]
        return []

    def branch_sha(self, repo: str, branch: str) -> str:
        if branch in self.target_branches:
            return "a" * 40
        raise GitHubError(404, "Not Found", "u")

    def default_branch(self, repo: str) -> str:
        return "main"

    def dispatch_workflow(self, repo: str, workflow: str, ref: str, inputs: dict) -> None:
        self.dispatches.append((repo, workflow, ref, inputs))
        if workflow == dispatch.TARGET_REGISTER_WORKFLOW:
            # Workflow открыл PR регистрации — durable-признак появился.
            self.registered = True
            self.target_branches.add(f"harness/target-register/{inputs['alias']}")

    def get_repo(self, repo: str) -> dict:
        if self.repo_exists:
            return {"default_branch": "main"}
        raise GitHubError(404, "Not Found", "u")

    def get_issue(self, repo: str, number: int) -> dict:
        return {"labels": [{"name": name} for name in sorted(self.labels)]}

    def get(self, path: str):
        if "/contents/targets/" in str(path):
            if self.registered:
                return {"path": str(path)}
            raise GitHubError(404, "Not Found", "u")
        if "/pulls?" in str(path):
            return [{"number": 1}] if self.registered else []
        return {}

    def get_workflow_run(self, repo: str, run_id) -> dict:
        return {}


class TriageCreateRepoIdempotencyTest(unittest.TestCase):
    """Повторный triage уже созданного репо не дублирует эффекты."""

    def setUp(self) -> None:
        self.decision = {
            "action": "create_repo", "target": "",
            "repo_name": "harness-notes", "labels": [],
        }
        self.env = mock.patch.dict(
            os.environ, {"HARNESS_MANAGE_REPO": "o/fah-manage-settings"}
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_existing_repo_triage_is_idempotent(self) -> None:
        api = FakeRepoCreateApi(repo_exists=True)
        first = dispatch._triage_create_repo(
            api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )
        labels_after_first = set(api.labels)
        second = dispatch._triage_create_repo(
            api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )
        self.assertEqual(first, "harness-notes")
        self.assertEqual(second, "harness-notes")
        created = [body for body in api.comments if "репозиторий создан" in body]
        self.assertEqual(len(created), 1)
        registers = [
            item for item in api.dispatches if item[1] == dispatch.TARGET_REGISTER_WORKFLOW
        ]
        self.assertEqual(len(registers), 1)
        # Никаких новых лейблов и никакого repo-new для существующего репо.
        self.assertEqual(api.labels, labels_after_first)
        self.assertNotIn(
            dispatch.REPO_NEW_WORKFLOW, [item[1] for item in api.dispatches]
        )

    def test_existing_registration_not_redispatched_when_bridge_missing(self) -> None:
        # BR-2: мост не доказательство регистрации. PR/файл уже есть —
        # повторный dispatch не нужен, даже если переменную снесли.
        api = FakeRepoCreateApi(repo_exists=True)
        dispatch._triage_create_repo(
            api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )
        api.variables.pop("HARNESS_TARGET_HARNESS_NOTES", None)
        api.dispatches.clear()
        dispatch._triage_create_repo(
            api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )
        registers = [
            item for item in api.dispatches if item[1] == dispatch.TARGET_REGISTER_WORKFLOW
        ]
        self.assertEqual(registers, [])
        created = [body for body in api.comments if "репозиторий создан" in body]
        self.assertEqual(len(created), 1)

    def test_existing_repo_repeats_register_when_branch_missing(self) -> None:
        # Регистрация потеряна (ветки/PR/файла нет, variable мог остаться) —
        # dispatch target-register повторяется, но комментарий
        # «репозиторий создан» не дублируется. Trial-union: снимаем оба
        # durable-сигнала (#274 registered и #276 target_branches).
        api = FakeRepoCreateApi(repo_exists=True)
        dispatch._triage_create_repo(
            api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )
        api.target_branches.clear()
        api.registered = False
        api.dispatches.clear()
        dispatch._triage_create_repo(
            api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )
        registers = [
            item for item in api.dispatches if item[1] == dispatch.TARGET_REGISTER_WORKFLOW
        ]
        self.assertEqual(len(registers), 1)
        created = [body for body in api.comments if "репозиторий создан" in body]
        self.assertEqual(len(created), 1)

    def test_unregistered_target_is_registered_again(self) -> None:
        # BR-2: ни манифеста, ни PR (регистрация не удалась) → повторяем,
        # а не считаем target зарегистрированным по variable-мосту.
        api = FakeRepoCreateApi(repo_exists=True)
        dispatch._triage_create_repo(
            api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )
        # «Потеряна регистрация» = сняты ОБА durable-сигнала (#274 registered
        # и #276 target_branches/list_pulls), иначе ветка/PR ещё живы.
        api.registered = False
        api.target_branches.clear()
        api.dispatches.clear()
        dispatch._triage_create_repo(
            api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )
        registers = [
            item for item in api.dispatches if item[1] == dispatch.TARGET_REGISTER_WORKFLOW
        ]
        self.assertEqual(len(registers), 1)


class TargetRegisteredTest(unittest.TestCase):
    """BR-2: durable-признаки регистрации, а не variable-мост."""

    def test_manifest_in_main_is_registered(self) -> None:
        api = mock.MagicMock()
        api.get.return_value = {"path": "targets/notes.yml"}
        self.assertTrue(dispatch._target_registered(api, "o/core", "notes"))
        api.get.assert_called_once_with("/repos/o/core/contents/targets/notes.yml")
        api.get_variable.assert_not_called()

    def test_open_pr_is_registered(self) -> None:
        api = mock.MagicMock()

        def get(path, *args, **kwargs):
            if "/contents/" in str(path):
                raise GitHubError(404, "Not Found", "u")
            return [{"number": 7}]

        api.get.side_effect = get
        self.assertTrue(dispatch._target_registered(api, "o/core", "notes"))
        self.assertIn(
            "head=o:harness/target-register/notes", api.get.call_args_list[1].args[0]
        )

    def test_closed_unmerged_pr_invalidates_leftover_branch(self) -> None:
        api = mock.MagicMock()
        api.list_pulls.return_value = [
            {"number": 7, "state": "closed", "merged_at": None}
        ]
        api.branch_sha.return_value = "a" * 40
        self.assertFalse(dispatch._target_registered(api, "o/core", "notes"))
        api.branch_sha.assert_not_called()
        api.get.assert_not_called()

    def test_branch_is_registered_when_pr_lookup_has_no_records(self) -> None:
        api = mock.MagicMock()
        api.list_pulls.return_value = []
        api.branch_sha.return_value = "a" * 40
        self.assertTrue(dispatch._target_registered(api, "o/core", "notes"))
        api.branch_sha.assert_called_once_with(
            "o/core", "harness/target-register/notes"
        )
        api.get.assert_not_called()

    def test_bridge_only_is_not_registered(self) -> None:
        api = mock.MagicMock()

        def get(path, *args, **kwargs):
            if "/contents/" in str(path):
                raise GitHubError(404, "Not Found", "u")
            return []

        api.get.side_effect = get
        self.assertFalse(dispatch._target_registered(api, "o/core", "notes"))


class TriageRepoExistsBootstrapIncompleteTest(unittest.TestCase):
    """BR-4: репо есть, но bootstrap-result с ошибкой → повтор, не done."""

    def setUp(self) -> None:
        self.api = mock.MagicMock()
        # Slice 2: live re-check перед repo-new читает лейблы через get_issue.
        self.api.get_issue.return_value = {"number": 7, "labels": []}
        self.api.list_issues.return_value = []
        self.api.default_branch.return_value = "main"
        self.api.get_repo.return_value = {"default_branch": "main"}
        self.api.get_variable.side_effect = lambda repo, name: {
            dispatch.AUTO_CREATE_SWITCH: "1",
            dispatch.AUTO_CREATE_DAILY: "2",
        }.get(name)
        at = datetime.now(timezone.utc) - timedelta(minutes=10)
        self.api.issue_comments.return_value = [
            progress_comment(
                repo_create_payload("o/harness-notes", at, run_id=55, attempts=1)
            )
        ]
        self.api.get_workflow_run.return_value = {
            "id": 55,
            "status": "completed",
            "conclusion": "success",
            "updated_at": dispatch.utcnow(),
        }
        self.decision = {
            "action": "create_repo",
            "target": "",
            "repo_name": "harness-notes",
            "labels": [],
        }
        self.env = mock.patch.dict(
            os.environ, {"HARNESS_MANAGE_REPO": "o/fah-manage-settings"}
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def _create(self):
        return dispatch._triage_create_repo(
            self.api, "o/core", 7, self.decision, "LLM",
            issue_body="template: vite\nЗадача.",
        )

    def _with_artifact(self, payload: dict) -> None:
        self.api.find_artifact.return_value = {"id": 1}

        def download(repo, run_id, name, dest):
            Path(dest).mkdir(parents=True, exist_ok=True)
            (Path(dest) / "bootstrap-result.json").write_text(
                json.dumps(payload), encoding="utf-8"
            )

        self.api.download_artifact_named.side_effect = download

    def _workflows(self) -> list[str]:
        return [call.args[1] for call in self.api.dispatch_workflow.call_args_list]

    def _progress_bodies(self) -> list[str]:
        return [call.args[2] for call in self.api.update_comment.call_args_list]

    def test_error_artifact_redispatches_and_never_marks_done(self) -> None:
        self._with_artifact(
            {"repo": "o/harness-notes", "error": "variable step failed"}
        )
        self.assertIs(self._create(), dispatch.TRIAGE_DEFERRED)
        self.assertEqual(self._workflows(), ["repo-new.yml"])
        self.assertFalse(
            any('"state": "done"' in body for body in self._progress_bodies())
        )
        self.assertNotIn(
            dispatch.AUTO_CREATED_LABEL,
            [label for call in self.api.add_labels.call_args_list for label in call.args[2]],
        )

    def test_clean_artifact_confirms_and_marks_done(self) -> None:
        self._with_artifact(
            {"repo": "o/harness-notes", "repo_status": "created", "issue": 12}
        )
        self.assertEqual(self._create(), "harness-notes")
        self.assertNotIn("repo-new.yml", self._workflows())
        self.assertTrue(
            any('"state": "done"' in body for body in self._progress_bodies())
        )

    def test_running_bootstrap_defers_without_marking_done(self) -> None:
        # Репо уже виден, но прогон ещё идёт: не done и не второй dispatch.
        self.api.get_workflow_run.return_value = {
            "id": 55,
            "status": "in_progress",
            "run_started_at": dispatch.utcnow(),
        }
        self.assertIs(self._create(), dispatch.TRIAGE_DEFERRED)
        self.assertNotIn("repo-new.yml", self._workflows())
        self.assertFalse(
            any('"state": "done"' in body for body in self._progress_bodies())
        )


class IssueTargetFromBodyTest(unittest.TestCase):
    def test_issue_form_dropdown(self) -> None:
        body = "### Target\n\nfain\n\n### Details\n\nПочинить ленту.\n"
        self.assertEqual(dispatch.issue_target_from_body({"body": body}), "fain")

    def test_crlf_and_case(self) -> None:
        body = "### target\r\n\r\nCORE\r\n\r\n### Details\r\n"
        self.assertEqual(dispatch.issue_target_from_body({"body": body}), "core")

    def test_no_section(self) -> None:
        self.assertIsNone(
            dispatch.issue_target_from_body({"body": "### Details\n\nfain\n"})
        )

    def test_invalid_value_does_not_guess(self) -> None:
        body = "### Target\n\n../etc/passwd\n"
        self.assertIsNone(dispatch.issue_target_from_body({"body": body}))

    def test_missing_body(self) -> None:
        self.assertIsNone(dispatch.issue_target_from_body({}))


class Harness2TriageTest(unittest.TestCase):
    """Harness2 auto-triage (план владельца 1.1): N кандидатов + ассемблер."""

    @staticmethod
    def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
        blocked = {
            "NVIDIA_API_KEY",
            "CORE_NVIDIA_API_KEY",
            *(f"NVIDIA_API_KEY_{i}" for i in range(1, 17)),
            "HARNESS_TRIAGE_HARNESS2_ENABLED",
            "HARNESS_TRIAGE_CANDIDATES",
            "HARNESS_TRIAGE_CANDIDATES_MAX",
            "HARNESS_TRIAGE_MODEL",
        }
        env = {k: v for k, v in os.environ.items() if k not in blocked}
        if extra:
            env.update(extra)
        return env

    @staticmethod
    def _config(
        *,
        enabled: bool = True,
        candidates: object = 2,
        candidates_max: object = None,
        candidate_models: object = None,
        assembler_model: object = "",
        timeout: object = 30,
    ) -> dict:
        section: dict = {"enabled": enabled, "candidates": candidates}
        if candidates_max is not None:
            section["candidates_max"] = candidates_max
        if candidate_models is not None:
            section["candidate_models"] = candidate_models
        if assembler_model != "":
            section["assembler_model"] = assembler_model
        section["candidate_timeout_seconds"] = timeout
        return {
            "models": {
                "snap": {"model": "route/snap-model"},
                "cand_a": {"model": "route/cand-a"},
                "cand_b": {"model": "route/cand-b"},
                "asm": {"model": "route/assembler"},
            },
            "triage": {"harness2": section},
        }

    def test_disabled_single_call_same_result(self) -> None:
        calls: list[dict] = []

        def fake_call(text, *, model, api_key, **kwargs):
            calls.append({"model": model, "api_key": api_key})
            return '{"action": "label", "target": "fain", "repo_name": "", "labels": []}'

        env = self._env({"NVIDIA_API_KEY": "k-h2-dis"})
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(
                 dispatch, "_load_fah_config",
                 return_value=self._config(enabled=False),
             ), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
            decision = dispatch._llm_triage("обновить ленту")
        self.assertEqual(decision["target"], "fain")
        self.assertEqual(len(calls), 1)

    def test_section_without_enabled_uses_single_call(self) -> None:
        """Секция triage.harness2 без ключа enabled — выключена (fail-closed).

        Отсутствие enabled не должно включать Harness2 по умолчанию: только
        явный enabled: true (или env-оверрайд) открывает параллельных
        кандидатов и ассемблера.
        """
        calls: list[str] = []

        def fake_call(text, *, model, api_key, **kwargs):
            calls.append(model)
            return '{"action": "clarify"}'

        cfg = {
            "models": {"snap": {"model": "route/snap-model"}},
            "triage": {
                "harness2": {"candidates": 2, "candidate_timeout_seconds": 30},
            },
        }
        env = self._env({"NVIDIA_API_KEY": "k-h2-noenabled"})
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "_load_fah_config", return_value=cfg), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
            decision = dispatch._llm_triage("Задача")
        self.assertEqual(decision["action"], "clarify")
        self.assertEqual(calls, [dispatch.DEFAULT_TRIAGE_MODEL])

    def test_section_absent_uses_single_call(self) -> None:
        calls: list[str] = []

        def fake_call(text, *, model, api_key, **kwargs):
            calls.append(model)
            return '{"action": "clarify"}'

        env = self._env({"NVIDIA_API_KEY": "k-h2-absent"})
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "_load_fah_config", return_value={}), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
            decision = dispatch._llm_triage("Задача")
        self.assertEqual(decision["action"], "clarify")
        self.assertEqual(calls, [dispatch.DEFAULT_TRIAGE_MODEL])

    def test_enabled_candidates_parallel_and_assembler_wins(self) -> None:
        import threading

        barrier = threading.Barrier(2, timeout=5)
        candidate_calls: list[tuple[str, str]] = []
        assembler_calls: list[tuple[str, str, str, str]] = []
        lock = threading.Lock()

        def fake_call(text, *, model, api_key, system_prompt=None, user_prompt=None, **kwargs):
            if system_prompt and "ассемблер" in system_prompt:
                with lock:
                    assembler_calls.append((model, api_key, system_prompt, user_prompt))
                return (
                    '{"action": "label", "target": "console", "repo_name": "", '
                    '"labels": []}'
                )
            barrier.wait()
            with lock:
                candidate_calls.append((model, api_key))
            return (
                '{"action": "label", "target": "fain", "repo_name": "", '
                '"labels": []}'
            )

        env = self._env({
            "NVIDIA_API_KEY_1": "k-h2-c1",
            "NVIDIA_API_KEY_3": "k-h2-c2",
            "HARNESS_TRIAGE_MODEL": "route/env-override",
        })
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "_load_fah_config", return_value=self._config()), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
            decision = dispatch._llm_triage("Задача")
        self.assertEqual(decision["action"], "label")
        self.assertEqual(decision["target"], "console")
        self.assertEqual(len(candidate_calls), 2)
        self.assertEqual(len(assembler_calls), 1)
        self.assertEqual(
            sorted(key for _, key in candidate_calls),
            ["k-h2-c1", "k-h2-c2"],
        )
        # HARNESS_TRIAGE_MODEL применяется ко всем вызовам без изменения семантики.
        self.assertEqual({model for model, _ in candidate_calls}, {"route/env-override"})
        self.assertEqual(assembler_calls[0][0], "route/env-override")
        self.assertNotIn("ассемблер", dispatch.TRIAGE_SYSTEM_PROMPT)
        self.assertIn(
            '"target": "fain"',
            assembler_calls[0][3],
            "решения кандидатов передаются ассемблеру как данные",
        )

    def test_candidate_models_and_assembler_from_aliases(self) -> None:
        seen: list[tuple[str, str]] = []

        def fake_call(text, *, model, api_key, system_prompt=None, **kwargs):
            if system_prompt and "ассемблер" in system_prompt:
                seen.append(("asm", model))
                return '{"action": "clarify"}'
            seen.append(("cand", model))
            return '{"action": "clarify"}'

        env = self._env({"NVIDIA_API_KEY": "k-h2-alias"})
        cfg = self._config(
            candidate_models=["cand_a", "cand_b"],
            assembler_model="asm",
        )
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "_load_fah_config", return_value=cfg), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
            decision = dispatch._llm_triage("Задача")
        self.assertEqual(decision["action"], "clarify")
        cand_models = sorted(model for role, model in seen if role == "cand")
        asm_models = [model for role, model in seen if role == "asm"]
        self.assertEqual(cand_models, ["route/cand-a", "route/cand-b"])
        self.assertEqual(asm_models, ["route/assembler"])

    def test_assembler_garbage_plurality(self) -> None:
        answers = iter([
            '{"action": "label", "target": "fain", "repo_name": "", "labels": []}',
            '{"action": "clarify", "target": "", "repo_name": "", "labels": []}',
            '{"action": "label", "target": "fain", "repo_name": "", "labels": ["allow-deps"]}',
            "not json at all",
        ])
        calls: list[str] = []

        def fake_call(text, *, model, api_key, system_prompt=None, **kwargs):
            calls.append("asm" if system_prompt and "ассемблер" in system_prompt else "cand")
            return next(answers)

        env = self._env({"NVIDIA_API_KEY": "k-h2-pl"})
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(
                 dispatch, "_load_fah_config",
                 return_value=self._config(candidates=3),
             ), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
            decision = dispatch._llm_triage("Задача")
        self.assertEqual(calls.count("cand"), 3)
        self.assertEqual(calls.count("asm"), 1)
        self.assertEqual(decision["action"], "label")
        self.assertEqual(decision["target"], "fain")

    def test_assembler_garbage_tie_first_candidate(self) -> None:
        answers = iter([
            '{"action": "label", "target": "fain", "repo_name": "", "labels": []}',
            '{"action": "clarify", "target": "", "repo_name": "", "labels": []}',
            "garbage",
        ])

        def fake_call(text, *, model, api_key, system_prompt=None, **kwargs):
            return next(answers)

        env = self._env({"NVIDIA_API_KEY": "k-h2-tie"})
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "_load_fah_config", return_value=self._config()), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
            decision = dispatch._llm_triage("Задача")
        self.assertEqual(decision["target"], "fain")

    def test_assembler_error_falls_back_to_plurality(self) -> None:
        answers = iter([
            '{"action": "label", "target": "fain", "repo_name": "", "labels": []}',
            '{"action": "label", "target": "fain", "repo_name": "", "labels": []}',
        ])
        asm_calls: list[int] = []

        def fake_call(text, *, model, api_key, system_prompt=None, **kwargs):
            if system_prompt and "ассемблер" in system_prompt:
                asm_calls.append(1)
                raise HarnessError("assembler down")
            return next(answers)

        env = self._env({"NVIDIA_API_KEY": "k-h2-asm"})
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "_load_fah_config", return_value=self._config()), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
            decision = dispatch._llm_triage("Задача")
        self.assertEqual(len(asm_calls), 1)
        self.assertEqual(decision["target"], "fain")

    def test_all_candidates_garbage_or_down_returns_none(self) -> None:
        seen_asm: list[int] = []

        def fake_call(text, *, model, api_key, system_prompt=None, **kwargs):
            if system_prompt and "ассемблер" in system_prompt:
                seen_asm.append(1)
                return '{"action": "clarify"}'
            if api_key == "k-h2-down":
                raise HarnessError("network down")
            return "garbage"

        env = self._env({
            "NVIDIA_API_KEY_1": "k-h2-down",
            "NVIDIA_API_KEY_3": "k-h2-garb",
        })
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "_load_fah_config", return_value=self._config()), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
            decision = dispatch._llm_triage("Задача")
        self.assertIsNone(decision)
        self.assertEqual(seen_asm, [])

    def test_garbage_config_section_fails_soft_to_single_call(self) -> None:
        calls: list[str] = []

        def fake_call(text, *, model, api_key, **kwargs):
            calls.append(model)
            return '{"action": "clarify"}'

        env = self._env({"NVIDIA_API_KEY": "k-h2-gcfg"})
        buf = io.StringIO()
        for garbage in (
            "not-a-mapping",
            {"harness2": "nope"},
            {"harness2": {"enabled": "maybe"}},
            {"harness2": {"enabled": True, "candidates": "abc"}},
            {"harness2": {"enabled": True, "candidates": 2, "candidate_models": "snap"}},
            {"harness2": {"enabled": True, "candidates": 2, "candidate_models": ["missing"]}},
            {"harness2": {"enabled": True, "candidates": 2, "assembler_model": "missing"}},
            {"harness2": {"enabled": True, "candidates": 2, "candidate_timeout_seconds": 0}},
        ):
            cfg = {"providers": {"nvidia": {"queue": "issue"}}, "triage": garbage}
            calls.clear()
            with self.subTest(garbage=garbage), \
                 mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(dispatch, "_load_fah_config", return_value=cfg), \
                 mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call), \
                 contextlib.redirect_stdout(buf):
                decision = dispatch._llm_triage("Задача")
            self.assertEqual(decision["action"], "clarify")
            self.assertEqual(len(calls), 1)
        self.assertIn("triage harness2:", buf.getvalue())
        self.assertNotIn("k-h2-gcfg", buf.getvalue())

    def test_garbage_env_overrides_fail_soft_to_single_call(self) -> None:
        calls: list[str] = []

        def fake_call(text, *, model, api_key, **kwargs):
            calls.append(model)
            return '{"action": "clarify"}'

        env_base = {"NVIDIA_API_KEY": "k-h2-ejunk"}
        cases = [
            ("HARNESS_TRIAGE_HARNESS2_ENABLED", "junk"),
            ("HARNESS_TRIAGE_HARNESS2_ENABLED", "2"),
            ("HARNESS_TRIAGE_CANDIDATES", "many"),
            ("HARNESS_TRIAGE_CANDIDATES", "0"),
        ]
        buf = io.StringIO()
        for name, value in cases:
            calls.clear()
            env = self._env({**env_base, name: value})
            with self.subTest(name=name, value=value), \
                 mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(dispatch, "_load_fah_config", return_value=self._config()), \
                 mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call), \
                 contextlib.redirect_stdout(buf):
                decision = dispatch._llm_triage("Задача")
            self.assertEqual(decision["action"], "clarify")
            self.assertEqual(len(calls), 1)
        self.assertNotIn("k-h2-ejunk", buf.getvalue())

    def test_env_override_enables_harness2(self) -> None:
        calls: list[str] = []

        def fake_call(text, *, model, api_key, system_prompt=None, **kwargs):
            role = "asm" if system_prompt and "ассемблер" in system_prompt else "cand"
            calls.append(role)
            if role == "asm":
                return '{"action": "label", "target": "core", "repo_name": "", "labels": []}'
            return '{"action": "clarify"}'

        env = self._env({
            "NVIDIA_API_KEY": "k-h2-een",
            "HARNESS_TRIAGE_HARNESS2_ENABLED": "1",
            "HARNESS_TRIAGE_CANDIDATES": "2",
        })
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(
                 dispatch, "_load_fah_config",
                 return_value=self._config(enabled=False, candidates=2),
             ), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
            decision = dispatch._llm_triage("Задача")
        self.assertEqual(decision["target"], "core")
        self.assertEqual(calls, ["cand", "cand", "asm"])

    def test_candidates_equal_max_is_allowed(self) -> None:
        env = self._env({"NVIDIA_API_KEY": "k-h2-maxok"})
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(
                 dispatch, "_load_fah_config",
                 return_value=self._config(candidates=4, candidates_max=4),
             ):
            settings = dispatch._triage_harness2_settings()
        self.assertIsNotNone(settings)
        self.assertEqual(settings["candidates"], 4)

    def test_candidates_above_config_max_fails_soft_single_call(self) -> None:
        calls: list[str] = []

        def fake_call(text, *, model, api_key, **kwargs):
            calls.append(model)
            return '{"action": "clarify"}'

        env = self._env({"NVIDIA_API_KEY": "k-h2-overcfg"})
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(
                 dispatch, "_load_fah_config",
                 return_value=self._config(candidates=5, candidates_max=4),
             ), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call), \
             contextlib.redirect_stdout(buf):
            decision = dispatch._llm_triage("Задача")
        self.assertEqual(decision["action"], "clarify")
        self.assertEqual(len(calls), 1)
        self.assertIn("candidates_max", buf.getvalue())
        self.assertNotIn("k-h2-overcfg", buf.getvalue())

    def test_candidates_huge_env_fails_soft_without_candidate_calls(self) -> None:
        calls: list[str] = []

        def fake_call(text, *, model, api_key, **kwargs):
            calls.append("asm" if kwargs.get("system_prompt") and "ассемблер" in kwargs["system_prompt"] else "cand")
            return '{"action": "clarify"}'

        env = self._env({
            "NVIDIA_API_KEY": "k-h2-huge",
            "HARNESS_TRIAGE_CANDIDATES": "100000",
        })
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "_load_fah_config", return_value=self._config()), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call), \
             contextlib.redirect_stdout(buf):
            decision = dispatch._llm_triage("Задача")
        self.assertEqual(decision["action"], "clarify")
        self.assertEqual(calls, ["cand"])
        self.assertIn("candidates_max", buf.getvalue())
        self.assertNotIn("k-h2-huge", buf.getvalue())

    def test_candidates_max_garbage_fails_soft(self) -> None:
        buf = io.StringIO()
        for garbage in ("abc", 0, 1, -3, True):
            with self.subTest(garbage=garbage), \
                 mock.patch.dict(
                     os.environ,
                     self._env({"NVIDIA_API_KEY": "k-h2-cmaxgarb"}),
                     clear=True,
                 ), \
                 mock.patch.object(
                     dispatch, "_load_fah_config",
                     return_value=self._config(candidates=2, candidates_max=garbage),
                 ), \
                 contextlib.redirect_stdout(buf):
                self.assertIsNone(dispatch._triage_harness2_settings())
        self.assertIn("triage harness2:", buf.getvalue())
        self.assertNotIn("k-h2-cmaxgarb", buf.getvalue())

    def test_candidates_max_env_override_respected(self) -> None:
        env = self._env({
            "NVIDIA_API_KEY": "k-h2-cmaxenv",
            "HARNESS_TRIAGE_CANDIDATES_MAX": "4",
        })
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(
                 dispatch, "_load_fah_config",
                 return_value=self._config(candidates=5, candidates_max=16),
             ):
            self.assertIsNone(dispatch._triage_harness2_settings())
        env = self._env({
            "NVIDIA_API_KEY": "k-h2-cmaxenv2",
            "HARNESS_TRIAGE_CANDIDATES_MAX": "20",
        })
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(
                 dispatch, "_load_fah_config",
                 return_value=self._config(candidates=6, candidates_max=4),
             ):
            settings = dispatch._triage_harness2_settings()
        self.assertIsNotNone(settings)
        self.assertEqual(settings["candidates"], 6)

    def test_candidates_max_garbage_env_fails_soft(self) -> None:
        buf = io.StringIO()
        for garbage in ("many", "0", "-2", "true"):
            with self.subTest(garbage=garbage), \
                 mock.patch.dict(
                     os.environ,
                     self._env({
                         "NVIDIA_API_KEY": "k-h2-cmaxenvgarb",
                         "HARNESS_TRIAGE_CANDIDATES_MAX": garbage,
                     }),
                     clear=True,
                 ), \
                 mock.patch.object(dispatch, "_load_fah_config", return_value=self._config()), \
                 contextlib.redirect_stdout(buf):
                self.assertIsNone(dispatch._triage_harness2_settings())
        self.assertIn("candidates_max", buf.getvalue())
        self.assertNotIn("k-h2-cmaxenvgarb", buf.getvalue())

    def test_candidates_max_absent_default_bound_applies(self) -> None:
        boundary = dispatch.TRIAGE_HARNESS2_MAX_CANDIDATES_DEFAULT
        env = self._env({"NVIDIA_API_KEY": "k-h2-defmax"})
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(
                 dispatch, "_load_fah_config",
                 return_value=self._config(candidates=boundary),
             ):
            self.assertIsNotNone(dispatch._triage_harness2_settings())
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(
                 dispatch, "_load_fah_config",
                 return_value=self._config(candidates=boundary + 1),
             ), \
             contextlib.redirect_stdout(buf):
            self.assertIsNone(dispatch._triage_harness2_settings())
        self.assertIn("candidates_max", buf.getvalue())

    def test_repo_config_enables_harness2_with_snap_alias(self) -> None:
        """Реальный fah.config.yml: Harness2 ON, пустые модели → snap.model."""
        real_cfg = dispatch._load_fah_config(ROOT / "fah.config.yml")
        snap = real_cfg["models"]["snap"]["model"]
        env = self._env()
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "_load_fah_config", return_value=real_cfg):
            settings = dispatch._triage_harness2_settings()
        self.assertIsNotNone(settings, "triage.harness2 должен быть включён в репо")
        self.assertTrue(real_cfg["triage"]["harness2"]["enabled"])
        self.assertEqual(settings["models"], [snap])
        self.assertEqual(settings["assembler_model"], snap)
        self.assertEqual(
            settings["candidates"],
            real_cfg["triage"]["harness2"]["candidates"],
        )
        self.assertEqual(
            settings["timeout"],
            real_cfg["triage"]["harness2"]["candidate_timeout_seconds"],
        )
        self.assertEqual(
            dispatch.TRIAGE_HARNESS2_MAX_CANDIDATES_DEFAULT,
            real_cfg["triage"]["harness2"]["candidates_max"],
        )

    def test_repo_config_opt_out_via_false_disables_harness2(self) -> None:
        real_cfg = dispatch._load_fah_config(ROOT / "fah.config.yml")
        cfg = json.loads(json.dumps(real_cfg))
        cfg["triage"]["harness2"]["enabled"] = False
        env = self._env()
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "_load_fah_config", return_value=cfg):
            self.assertIsNone(dispatch._triage_harness2_settings())

    def test_env_opt_out_disables_even_with_config_enabled(self) -> None:
        calls: list[str] = []

        def fake_call(text, *, model, api_key, **kwargs):
            calls.append(model)
            return '{"action": "clarify"}'

        env = self._env({
            "NVIDIA_API_KEY": "k-h2-optout",
            "HARNESS_TRIAGE_HARNESS2_ENABLED": "0",
        })
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "_load_fah_config", return_value=self._config(enabled=True)), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
            decision = dispatch._llm_triage("Задача")
        self.assertEqual(decision["action"], "clarify")
        self.assertEqual(len(calls), 1)

    def test_env_enabled_with_config_true_keeps_harness2(self) -> None:
        calls: list[str] = []

        def fake_call(text, *, model, api_key, system_prompt=None, **kwargs):
            role = "asm" if system_prompt and "ассемблер" in system_prompt else "cand"
            calls.append(role)
            if role == "asm":
                return '{"action": "label", "target": "core", "repo_name": "", "labels": []}'
            return '{"action": "clarify"}'

        env = self._env({
            "NVIDIA_API_KEY": "k-h2-keep",
            "HARNESS_TRIAGE_HARNESS2_ENABLED": "1",
        })
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "_load_fah_config", return_value=self._config(enabled=True)), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
            decision = dispatch._llm_triage("Задача")
        self.assertEqual(decision["target"], "core")
        self.assertEqual(calls, ["cand", "cand", "asm"])

    def test_secrets_never_leak_in_logs_or_assembler_prompt(self) -> None:
        q1 = "k-h2-one"
        q3 = "k-h2-two"
        prompts: list[str] = []

        def fake_call(text, *, model, api_key, system_prompt=None, user_prompt=None, **kwargs):
            if system_prompt and "ассемблер" in system_prompt:
                prompts.append(str(user_prompt))
                return '{"action": "clarify"}'
            if api_key == q3:
                raise HarnessError(f"boom {q3}")
            return '{"action": "clarify", "target": "", "repo_name": "", "labels": []}'

        env = self._env({
            "NVIDIA_API_KEY_1": q1,
            "NVIDIA_API_KEY_3": q3,
        })
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "_load_fah_config", return_value=self._config()), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call), \
             contextlib.redirect_stdout(buf):
            decision = dispatch._llm_triage("Задача")
        self.assertEqual(decision["action"], "clarify")
        output = buf.getvalue()
        self.assertNotIn(q1, output)
        self.assertNotIn(q3, output)
        self.assertTrue(prompts)
        self.assertNotIn(q1, prompts[0])
        self.assertNotIn(q3, prompts[0])
        self.assertNotIn(q1, json.dumps(decision))
        self.assertNotIn(q3, json.dumps(decision))

    def test_candidate_key_selection_error_not_fatal(self) -> None:
        seen_keys: list[str] = []

        def fake_call(text, *, model, api_key, system_prompt=None, **kwargs):
            if system_prompt and "ассемблер" in system_prompt:
                return '{"action": "label", "target": "fain", "repo_name": "", "labels": []}'
            seen_keys.append(api_key)
            return '{"action": "clarify"}'

        # Конфиг сломан для select_secret_name (queue=service), но это не
        # должно ронять dispatch: кандидаты недоступны → None (fail-soft).
        env = self._env({"NVIDIA_API_KEY_1": "k-h2-bad"})
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "_load_fah_config", return_value={
                 "providers": {"nvidia": {"queue": "service"}},
                 "triage": {"harness2": {"enabled": True, "candidates": 2}},
             }), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
            decision = dispatch._llm_triage("Задача")
        self.assertIsNone(decision)
        self.assertEqual(seen_keys, [])


class TriageModelTest(unittest.TestCase):
    def test_default_is_lightweight_nemotron(self) -> None:
        # Самодетект target/лейблов — дешёвый вызов лёгкой модели, не agent chain.
        self.assertEqual(
            dispatch.DEFAULT_TRIAGE_MODEL,
            "nvidia/nemotron-3-ultra-550b-a55b",
        )

    def test_env_overrides_model(self) -> None:
        seen = {}

        def fake_call(text, *, model, api_key):
            seen["model"] = model
            return '{"action": "label", "target": "fain", "repo_name": "", "labels": []}'

        # Контракт одиночного вызова: явный opt-out Harness2 (в репо он ON).
        env = {k: v for k, v in os.environ.items()
               if k not in ("HARNESS_TRIAGE_HARNESS2_ENABLED",
                            "HARNESS_TRIAGE_CANDIDATES",
                            "HARNESS_TRIAGE_CANDIDATES_MAX")}
        env.update({
            "NVIDIA_API_KEY": "k",
            dispatch.TRIAGE_MODEL_ENV: "custom/model",
            "HARNESS_TRIAGE_HARNESS2_ENABLED": "0",
        })
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
            decision = dispatch._llm_triage("обновить ленту")
        self.assertEqual(seen["model"], "custom/model")
        self.assertEqual(decision["target"], "fain")


class KnownTargetsTest(unittest.TestCase):
    def test_skips_disabled_and_invalid_manifests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "live.yml").write_text(
                "repo: o/live\nbranch: main\n", encoding="utf-8"
            )
            (root / "archived.yml").write_text(
                "enabled: false\nrepo: o/old\nbranch: main\n", encoding="utf-8"
            )
            (root / "broken.yml").write_text("repo: o/broken\n", encoding="utf-8")
            # load_target живёт в common и читает свой TARGETS_DIR.
            with mock.patch.object(dispatch, "TARGETS_DIR", root), \
                 mock.patch.object(common, "TARGETS_DIR", root):
                self.assertEqual(dispatch.known_targets(), ["live"])


class CountAutocreatedTodayTest(unittest.TestCase):
    def _api(self, today: str) -> mock.MagicMock:
        api = mock.MagicMock()
        api.list_issues.side_effect = lambda repo, labels=None, **kwargs: {
            dispatch.AUTO_CREATED_LABEL: [
                {"number": 1, "created_at": f"{today}T01:00:00Z"},
                {"number": 2, "created_at": "2026-01-01T01:00:00Z"},
            ],
            dispatch.AUTO_CREATED_RESERVED_LABEL: [
                {"number": 3, "created_at": f"{today}T02:00:00Z"},
                {"number": 1, "created_at": f"{today}T01:00:00Z"},  # тот же issue
            ],
        }.get(labels, [])
        return api

    def test_counts_only_today_across_labels(self) -> None:
        today = dispatch.utcnow()[:10]
        api = self._api(today)
        self.assertEqual(dispatch.count_autocreated_today(api, "o/core"), 2)
        # Пагинация: обе метки читаются с limit=1000, новые первыми.
        self.assertEqual(api.list_issues.call_count, 2)
        states = [call.kwargs["state"] for call in api.list_issues.call_args_list]
        self.assertEqual(states, ["all", "open"])
        for call in api.list_issues.call_args_list:
            self.assertEqual(call.kwargs["limit"], 1000)
            self.assertEqual(call.kwargs["direction"], "desc")

    def test_exclude_current_issue_does_not_block_its_own_retry(self) -> None:
        today = dispatch.utcnow()[:10]
        api = self._api(today)
        self.assertEqual(
            dispatch.count_autocreated_today(api, "o/core", exclude=3), 1
        )


if __name__ == "__main__":
    unittest.main()
