"""Авто-triage ишью без target: решение владельца 2026-12-09.

ИИ выбирает лейблы и решает, нужно ли создавать репо: детерминированная
фраза создания репо → LLM со строгим JSON (fail-soft) → clarify. Создание
репо — только через доверенный `manage / repo-new`, гейты: выключатель
`HARNESS_AUTOCREATE_REPOS=1`, дневной кап, имя `harness-<slug>`.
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

from scripts import common, dispatch  # noqa: E402
from scripts.common import HarnessError  # noqa: E402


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

    def test_plain_slug_english_marker(self) -> None:
        self.assertEqual(
            dispatch.extract_create_repo_name("new repo influencer please"),
            "influencer",
        )

    def test_bare_harness_token(self) -> None:
        self.assertEqual(
            dispatch.extract_create_repo_name("new repo harness-notes please"),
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
    def test_no_api_key_fails_soft(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "NVIDIA_API_KEY"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsNone(dispatch._llm_triage("Задача"))

    def test_model_error_fails_soft(self) -> None:
        with mock.patch.dict(os.environ, {"NVIDIA_API_KEY": "k"}, clear=False), \
             mock.patch.object(dispatch, "call_triage_model", side_effect=HarnessError("451")):
            self.assertIsNone(dispatch._llm_triage("Задача"))

    def test_valid_json_passes(self) -> None:
        with mock.patch.dict(os.environ, {"NVIDIA_API_KEY": "k"}, clear=False), \
             mock.patch.object(dispatch, "call_triage_model", return_value='{"action": "clarify"}'):
            decision = dispatch._llm_triage("Задача")
        self.assertEqual(decision["action"], "clarify")


class TriageCreateRepoGatesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.api = mock.MagicMock()
        self.api.list_issues.return_value = []
        self.decision = {
            "action": "create_repo", "target": "",
            "repo_name": "harness-notes", "labels": ["allow-deps"],
        }

    def _create(self) -> str | None:
        return dispatch._triage_create_repo(
            self.api, "o/core", 7, self.decision, "LLM"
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
        self.api.list_issues.return_value = [
            {"number": 9, "created_at": dispatch.utcnow()[:10] + "T00:00:00Z"},
        ]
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
        with mock.patch.dict(os.environ, {"HARNESS_MANAGE_REPO": "o/fah-manage-settings"}):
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
        with mock.patch.dict(os.environ, {"HARNESS_MANAGE_REPO": "o/fah-manage-settings"}), \
             mock.patch.object(dispatch, "load_target", return_value={}):
            alias = self._create()
        self.assertEqual(alias, "harness-notes")
        self.api.add_labels.assert_any_call("o/core", 7, ["target:harness-notes", "allow-deps"])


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


class TriageModelTest(unittest.TestCase):
    def test_default_is_lightweight_nemotron(self) -> None:
        # Самодетект target/лейблов — дешёвый вызов лёгкой модели, не agent chain.
        self.assertEqual(
            dispatch.DEFAULT_TRIAGE_MODEL,
            "nvidia/nemotron-3.5-super-vl-120b-a12b",
        )

    def test_env_overrides_model(self) -> None:
        seen = {}

        def fake_call(text, *, model, api_key):
            seen["model"] = model
            return '{"action": "label", "target": "fain", "repo_name": "", "labels": []}'

        with mock.patch.dict(os.environ, {
            "NVIDIA_API_KEY": "k",
            dispatch.TRIAGE_MODEL_ENV: "custom/model",
        }), mock.patch.object(dispatch, "call_triage_model", side_effect=fake_call):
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
    def test_counts_only_today(self) -> None:
        api = mock.MagicMock()
        today = dispatch.utcnow()[:10]
        api.list_issues.return_value = [
            {"number": 1, "created_at": f"{today}T01:00:00Z"},
            {"number": 2, "created_at": "2026-01-01T01:00:00Z"},
        ]
        self.assertEqual(dispatch.count_autocreated_today(api, "o/core"), 1)
        api.list_issues.assert_called_once_with(
            "o/core", labels=dispatch.AUTO_CREATED_LABEL, state="all"
        )


if __name__ == "__main__":
    unittest.main()
