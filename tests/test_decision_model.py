"""Тесты decision-клиента Nemotron (NVIDIA chat-completions): без сети, urlopen и sleep подменяются.

Проверяем контракт целиком: успешные noul/choice/score, строгую валидацию
вопроса и ответа, fail-closed без ключа, отсутствие ретраев на 401/422,
ограниченные ретраи 429 (Retry-After) и 5xx, и то, что значение ключа
никогда не попадает в текст исключений.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from scripts import decision_model
from scripts.decision_model import DecisionModelError, decide

API_KEY = "nvidia-test-key-do-not-log-0123456789"
ENV_NAMES = (
    "NVIDIA_API_KEY",
    "NVIDIA_API_KEY_1",
    "NVIDIA_API_KEY_2",
    "NVIDIA_API_KEY_3",
    "NVIDIA_API_KEY_4",
    "HARNESS_DECISION_BASE_URL",
    "HARNESS_DECISION_MODEL",
    "HARNESS_DECISION_TIMEOUT",
    "SUBQ_BASE_URL",
    "SUBQ_SNAP_MODEL",
    "SUBQ_SNAP_TIMEOUT",
    "FAH_TEST_KEY",
)
NO_CONFIG = Path(tempfile.gettempdir()) / "fah-no-such-config.yml"


def _response(payload: object, *, fenced: bool = False) -> mock.MagicMock:
    """Ответ urlopen: chat-completions envelope с JSON-текстом модели."""
    content = json.dumps(payload)
    if fenced:
        content = "```json\n" + content + "\n```"
    return _raw_response(
        json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")
    )


def _raw_response(raw: bytes) -> mock.MagicMock:
    response = mock.MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = raw
    return response


def _http_error(
    code: int, body: object = None, headers: dict[str, str] | None = None
) -> urllib.error.HTTPError:
    if isinstance(body, dict):
        raw = json.dumps(body).encode("utf-8")
    elif isinstance(body, bytes):
        raw = body
    else:
        raw = str(body or "").encode("utf-8")
    return urllib.error.HTTPError(
        "https://integrate.api.nvidia.com/v1/chat/completions", code, "error", headers or {}, io.BytesIO(raw)
    )


def _noul_question(name: str = "gate") -> dict:
    return {"name": name, "type": "noul", "instructions": "Нужно ли действие?"}


def _noul_payload(value: float = 0.8, name: str = "gate") -> dict:
    return {
        "model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "answers": {name: {"type": "noul", "noul": value}},
        "usage": {"input_tokens": 12, "output_tokens": 0},
    }


def _deep_list(levels: int) -> object:
    value: object = "leaf"
    for _ in range(levels):
        value = [value]
    return value


def _deep_dict(levels: int) -> object:
    value: object = "leaf"
    for _ in range(levels):
        value = {"a": value}
    return value


class _StrProbe:
    """Значение, чей str/repr фиксирует вызов: depth-guard не должен звать str()."""

    called = False

    def __repr__(self) -> str:
        type(self).called = True
        return "probe"

    __str__ = __repr__


class DecisionTestCase(unittest.TestCase):
    """Изоляция от реального конфига, env и сети."""

    def setUp(self) -> None:
        self._saved_env = {name: os.environ.get(name) for name in ENV_NAMES}
        for name in ENV_NAMES:
            os.environ.pop(name, None)
        os.environ["NVIDIA_API_KEY"] = API_KEY
        self.addCleanup(self._restore_env)

        config_patch = mock.patch.object(decision_model, "CONFIG_PATH", NO_CONFIG)
        config_patch.start()
        self.addCleanup(config_patch.stop)

        sleep_patch = mock.patch.object(decision_model, "_sleep")
        self.sleep = sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

    def _restore_env(self) -> None:
        for name in ENV_NAMES:
            if self._saved_env[name] is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = self._saved_env[name]

    def urlopen(self, *outcomes: object) -> mock.MagicMock:
        """Подменить HTTP-opener decision_model последовательностью исходов."""
        patcher = mock.patch.object(
            decision_model._HTTP_OPENER, "open", side_effect=list(outcomes)
        )
        fake = patcher.start()
        self.addCleanup(patcher.stop)
        return fake


class SuccessTest(DecisionTestCase):
    def test_noul_request_and_answer(self) -> None:
        fake = self.urlopen(_response(_noul_payload(0.8)))
        result = decide("текст задачи", [_noul_question()])
        self.assertEqual(result, {"gate": {"type": "noul", "noul": 0.8}})

        request = fake.call_args[0][0]
        self.assertEqual(request.full_url, "https://integrate.api.nvidia.com/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {API_KEY}")
        payload = json.loads(request.data)
        self.assertEqual(payload["model"], decision_model.DEFAULT_MODEL)
        self.assertEqual(
            [message["role"] for message in payload["messages"]],
            ["system", "user"],
        )
        self.assertIn("answers", payload["messages"][0]["content"])
        user = json.loads(payload["messages"][1]["content"])
        self.assertEqual(user["state"], "текст задачи")
        self.assertEqual(user["questions"], [_noul_question()])
        self.assertNotIn("store", payload)
        self.assertIs(payload["stream"], False)

    def test_markdown_fenced_json_is_accepted(self) -> None:
        self.urlopen(_response(_noul_payload(0.4), fenced=True))
        result = decide("s", [_noul_question()])
        self.assertEqual(result, {"gate": {"type": "noul", "noul": 0.4}})

    def test_choice_answer(self) -> None:
        question = {
            "name": "owner",
            "type": "choice",
            "instructions": "Кто владелец?",
            "criteria": ["core", "work"],
        }
        payload = {
            "answers": {
                "owner": {
                    "type": "choice",
                    "choice": "core",
                    "probabilities": {"core": 0.9, "work": 0.1},
                    "confidence": 0.9,
                }
            }
        }
        self.urlopen(_response(payload))
        result = decide({"queue": ["PR#1"]}, [question])
        self.assertEqual(result["owner"]["choice"], "core")
        self.assertEqual(result["owner"]["confidence"], 0.9)

    def test_choice_options_as_objects(self) -> None:
        question = {
            "name": "owner",
            "type": "choice",
            "criteria": [
                {"name": "core", "description": None},
                {"name": "work", "description": "агент"},
            ],
        }
        payload = {
            "answers": {
                "owner": {
                    "type": "choice",
                    "choice": "work",
                    "probabilities": {"core": 0.2, "work": 0.8},
                    "confidence": 0.8,
                }
            }
        }
        self.urlopen(_response(payload))
        self.assertEqual(decide("s", [question])["owner"]["choice"], "work")

    def test_score_answer(self) -> None:
        question = {
            "name": "urgency",
            "type": "score",
            "criteria": {"0": "низкая", "1": "средняя", "2": "высокая"},
        }
        payload = {
            "answers": {
                "urgency": {
                    "type": "score",
                    "score": 1.5,
                    "legend": {"0": "низкая", "1": "средняя", "2": "высокая"},
                    "probabilities": {"0": 0.1, "1": 0.4, "2": 0.5},
                    "confidence": 0.8,
                }
            }
        }
        self.urlopen(_response(payload))
        result = decide("s", [question])
        self.assertEqual(result["urgency"]["score"], 1.5)
        self.assertEqual(result["urgency"]["legend"]["2"], "высокая")

    def test_multiple_questions_answered_by_name(self) -> None:
        questions = [
            _noul_question("first"),
            _noul_question("second"),
        ]
        payload = {
            "answers": {
                "first": {"type": "noul", "noul": 0.1},
                "second": {"type": "noul", "noul": 0.9},
            }
        }
        self.urlopen(_response(payload))
        result = decide("s", questions)
        self.assertEqual(set(result), {"first", "second"})
        self.assertEqual(result["second"]["noul"], 0.9)


class ConfigTest(DecisionTestCase):
    def _write_config(self, text: str) -> Path:
        directory = tempfile.mkdtemp(prefix="fah-config-")
        path = Path(directory) / "fah.config.yml"
        path.write_text(text, encoding="utf-8")
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        return path

    def test_alias_from_config_file(self) -> None:
        path = self._write_config(
            "models:\n"
            "  snap:\n"
            "    provider: nvidia\n"
            "    base_url: https://example.test/v1\n"
            "    key_env: FAH_TEST_KEY\n"
            "    model: test-snap-model\n"
            "    timeout: 5\n"
            "    queue: service\n"
        )
        os.environ["FAH_TEST_KEY"] = API_KEY
        with mock.patch.object(decision_model, "CONFIG_PATH", path):
            fake = self.urlopen(_response(_noul_payload()))
            decide("s", [_noul_question()])
        request = fake.call_args[0][0]
        self.assertEqual(request.full_url, "https://example.test/v1/chat/completions")
        payload = json.loads(request.data)
        self.assertEqual(payload["model"], "test-snap-model")
        self.assertLessEqual(fake.call_args.kwargs["timeout"], 5.0)

    def test_unknown_alias_falls_back_to_env(self) -> None:
        path = self._write_config("models:\n  other:\n    key_env: FAH_TEST_KEY\n")
        with mock.patch.object(decision_model, "CONFIG_PATH", path):
            fake = self.urlopen(_response(_noul_payload()))
            decide("s", [_noul_question()])
        self.assertEqual(
            json.loads(fake.call_args[0][0].data)["model"],
            decision_model.DEFAULT_MODEL,
        )

    def test_env_overrides_defaults(self) -> None:
        os.environ["HARNESS_DECISION_BASE_URL"] = "https://env.test/v1/"
        os.environ["HARNESS_DECISION_MODEL"] = "env-snap-model"
        fake = self.urlopen(_response(_noul_payload()))
        decide("s", [_noul_question()])
        request = fake.call_args[0][0]
        self.assertEqual(request.full_url, "https://env.test/v1/chat/completions")
        self.assertEqual(json.loads(request.data)["model"], "env-snap-model")

    def test_timeout_from_env_numeric_string(self) -> None:
        os.environ["HARNESS_DECISION_TIMEOUT"] = "60"
        self.assertEqual(decision_model.resolve_config()["timeout"], 60.0)
        os.environ["HARNESS_DECISION_TIMEOUT"] = " 2.5 "
        self.assertEqual(decision_model.resolve_config()["timeout"], 2.5)

    def test_timeout_from_env_rejects_invalid_values(self) -> None:
        for raw in ("abc", "-5", "0", " ", "nan", "inf"):
            with self.subTest(raw=raw):
                os.environ["HARNESS_DECISION_TIMEOUT"] = raw
                with self.assertRaisesRegex(DecisionModelError, "timeout"):
                    decision_model.resolve_config()

    def test_config_values_win_over_env(self) -> None:
        path = self._write_config(
            "models:\n"
            "  snap:\n"
            "    base_url: https://config.test/v1\n"
            "    model: config-model\n"
            "    timeout: 5\n"
        )
        os.environ["HARNESS_DECISION_BASE_URL"] = "https://env.test/v1"
        os.environ["HARNESS_DECISION_MODEL"] = "env-model"
        os.environ["HARNESS_DECISION_TIMEOUT"] = "60"
        with mock.patch.object(decision_model, "CONFIG_PATH", path):
            config = decision_model.resolve_config()
        self.assertEqual(config["base_url"], "https://config.test/v1")
        self.assertEqual(config["model"], "config-model")
        self.assertEqual(config["timeout"], 5.0)

    def test_invalid_yaml_fails_closed(self) -> None:
        path = self._write_config("models: [unclosed\n")
        with mock.patch.object(decision_model, "CONFIG_PATH", path):
            with self.assertRaisesRegex(DecisionModelError, "invalid YAML"):
                decide("s", [_noul_question()])

    def test_unsupported_provider_fails_closed(self) -> None:
        path = self._write_config("models:\n  snap:\n    provider: other\n")
        with mock.patch.object(decision_model, "CONFIG_PATH", path):
            with self.assertRaisesRegex(DecisionModelError, "provider"):
                decide("s", [_noul_question()])

    def test_resolve_config_never_returns_key(self) -> None:
        config = decision_model.resolve_config()
        self.assertNotIn("key", config)
        self.assertEqual(config["key_env"], "NVIDIA_API_KEY")
        self.assertEqual(config["queue"], "")

    def test_deprecated_subq_env_falls_back_with_warning(self) -> None:
        decision_model._WARNED_ENV.clear()
        os.environ["SUBQ_BASE_URL"] = "https://legacy.test/v1"
        os.environ["SUBQ_SNAP_MODEL"] = "legacy-model"
        os.environ["SUBQ_SNAP_TIMEOUT"] = "7"
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            config = decision_model.resolve_config()
        self.assertEqual(config["base_url"], "https://legacy.test/v1")
        self.assertEqual(config["model"], "legacy-model")
        self.assertEqual(config["timeout"], 7.0)
        text = stderr.getvalue()
        self.assertIn("SUBQ_SNAP_MODEL is deprecated", text)
        self.assertIn("HARNESS_DECISION_MODEL", text)
        self.assertNotIn("legacy-model", text)

    def test_new_env_wins_over_deprecated(self) -> None:
        decision_model._WARNED_ENV.clear()
        os.environ["SUBQ_SNAP_MODEL"] = "legacy-model"
        os.environ["HARNESS_DECISION_MODEL"] = "new-model"
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            config = decision_model.resolve_config()
        self.assertEqual(config["model"], "new-model")
        self.assertNotIn("deprecated", stderr.getvalue())


class FailClosedTest(DecisionTestCase):
    def test_response_with_json_limits_fails_closed(self) -> None:
        # Ответ модели внешний: int > 4300 цифр и глубокая вложенность.
        payloads = [('{"a": ' * 100000 + "1" + "}" * 100000).encode()]
        if sys.get_int_max_str_digits():
            payloads.append(('{"n": ' + "9" * 5000 + "}").encode())
        self.urlopen(*[_raw_response(raw) for raw in payloads])
        for raw in payloads:
            with self.subTest(size=len(raw)):
                with self.assertRaisesRegex(DecisionModelError, "invalid JSON"):
                    decide("s", [_noul_question()])

    def test_huge_int_answer_numbers_are_decision_errors(self) -> None:
        # 4300-значный int из 200-OK JSON: float() давал OverflowError.
        huge = int("9" * 4300)
        choice_question = {"name": "owner", "type": "choice", "criteria": ["a", "b"]}
        score_question = {"name": "u", "type": "score", "criteria": ["low", "high"]}
        cases = [
            (_noul_question(), {"type": "noul", "noul": huge}),
            (
                choice_question,
                {
                    "type": "choice",
                    "choice": "a",
                    "probabilities": {"a": huge, "b": 0.5},
                    "confidence": 1.0,
                },
            ),
            (
                choice_question,
                {
                    "type": "choice",
                    "choice": "a",
                    "probabilities": {"a": 0.5, "b": 0.5},
                    "confidence": huge,
                },
            ),
            (
                score_question,
                {
                    "type": "score",
                    "score": huge,
                    "probabilities": {"0": 0.5, "1": 0.5},
                    "confidence": 0.5,
                },
            ),
        ]
        self.urlopen(*[_response({"answers": {q["name"]: a}}) for q, a in cases])
        for index, (question, answer) in enumerate(cases):
            with self.subTest(case=index):
                with self.assertRaises(DecisionModelError):
                    decide("s", [question])

    def test_number_rejects_unrepresentable_int(self) -> None:
        huge = int("9" * 4300)
        self.assertIsNone(decision_model._number(huge))
        self.assertIsNone(decision_model._number(-huge))
        self.assertEqual(decision_model._number(2), 2.0)

    def test_deeply_nested_state_is_a_decision_error(self) -> None:
        # json.dumps 100k-вложенного state падал RecursionError.
        deep: object = "leaf"
        for _ in range(100_000):
            deep = [deep]
        fake = self.urlopen(AssertionError("no network expected"))
        with self.assertRaisesRegex(DecisionModelError, "nested too deeply"):
            decide(deep, [_noul_question()])
        fake.assert_not_called()

    def test_deeply_nested_criteria_is_a_decision_error(self) -> None:
        # criteria не проверялся на глубину: 100k-вложенность доходила до
        # json.dumps(payload), который ловил только TypeError/ValueError.
        cases = {
            "noul": lambda: {
                "name": "gate", "type": "noul", "criteria": _deep_dict(100_000)
            },
            "choice": lambda: {
                "name": "gate", "type": "choice", "criteria": _deep_list(100_000)
            },
            "score": lambda: {
                "name": "gate", "type": "score", "criteria": _deep_list(100_000)
            },
        }
        fake = self.urlopen(AssertionError("no network expected"))
        for qtype, build in cases.items():
            with self.subTest(type=qtype):
                with self.assertRaisesRegex(DecisionModelError, "nested too deeply"):
                    decide("s", [build()])
        fake.assert_not_called()

    def test_depth_check_boundary(self) -> None:
        # Cap включительный: ровно MAX_JSON_DEPTH уровней проходят, +1 — нет.
        at_limit = _deep_list(decision_model.MAX_JSON_DEPTH)
        decision_model._check_depth(at_limit, "state")
        with self.assertRaisesRegex(DecisionModelError, "nested too deeply"):
            decision_model._check_depth([at_limit], "state")

    def test_depth_at_limit_reaches_http(self) -> None:
        # Payload оборачивает state/questions: валидная граница не должна
        # отвергаться defense-in-depth проверкой в _post_json.
        cases = {
            "state": (_deep_list(decision_model.MAX_JSON_DEPTH), [_noul_question()]),
            "criteria": (
                "s",
                [{
                    "name": "gate",
                    "type": "noul",
                    "criteria": _deep_dict(decision_model.MAX_JSON_DEPTH),
                }],
            ),
        }
        fake = self.urlopen(*[_response(_noul_payload()) for _ in cases])
        for label, (state, questions) in cases.items():
            with self.subTest(case=label):
                self.assertEqual(decide(state, questions)["gate"]["type"], "noul")
        self.assertEqual(fake.call_count, len(cases))

    def test_missing_key_fails_before_http(self) -> None:
        os.environ.pop("NVIDIA_API_KEY", None)
        fake = self.urlopen(AssertionError("no network expected"))
        with self.assertRaisesRegex(DecisionModelError, "NVIDIA_API_KEY"):
            decide("s", [_noul_question()])
        fake.assert_not_called()

    def test_401_is_not_retried(self) -> None:
        fake = self.urlopen(
            _http_error(
                401,
                {"detail": {"error_type": "authentication_error", "message": "bad key"}},
            )
        )
        with self.assertRaisesRegex(DecisionModelError, "401"):
            decide("s", [_noul_question()])
        self.assertEqual(fake.call_count, 1)
        self.sleep.assert_not_called()

    def test_422_is_not_retried(self) -> None:
        fake = self.urlopen(
            _http_error(
                422,
                {"detail": {"error_type": "validation_error", "message": "bad request"}},
            )
        )
        with self.assertRaisesRegex(DecisionModelError, "422"):
            decide("s", [_noul_question()])
        self.assertEqual(fake.call_count, 1)
        self.sleep.assert_not_called()

    def test_400_is_not_retried(self) -> None:
        fake = self.urlopen(_http_error(400, {"detail": "too long"}))
        with self.assertRaisesRegex(DecisionModelError, "400"):
            decide("s", [_noul_question()])
        self.assertEqual(fake.call_count, 1)

    def test_402_403_413_are_not_retried(self) -> None:
        for code in (402, 403, 413):
            with self.subTest(code=code):
                fake = self.urlopen(
                    _http_error(code, {"detail": {"error_type": "client_error"}})
                )
                with self.assertRaisesRegex(DecisionModelError, str(code)):
                    decide("s", [_noul_question()])
                self.assertEqual(fake.call_count, 1)
                self.sleep.assert_not_called()

    def test_broken_json_response(self) -> None:
        self.urlopen(_raw_response(b"{not json"))
        with self.assertRaisesRegex(DecisionModelError, "invalid JSON"):
            decide("s", [_noul_question()])

    def test_empty_body(self) -> None:
        self.urlopen(_raw_response(b""))
        with self.assertRaisesRegex(DecisionModelError, "empty body"):
            decide("s", [_noul_question()])

    def test_chat_envelope_without_choices(self) -> None:
        self.urlopen(_raw_response(json.dumps({"choices": []}).encode()))
        with self.assertRaisesRegex(DecisionModelError, "no choices"):
            decide("s", [_noul_question()])

    def test_chat_envelope_empty_content(self) -> None:
        body = {"choices": [{"message": {"content": "   "}}]}
        self.urlopen(_raw_response(json.dumps(body).encode()))
        with self.assertRaisesRegex(DecisionModelError, "empty answer"):
            decide("s", [_noul_question()])

    def test_chat_envelope_non_object_json(self) -> None:
        body = {"choices": [{"message": {"content": "[1, 2]"}}]}
        self.urlopen(_raw_response(json.dumps(body).encode()))
        with self.assertRaisesRegex(DecisionModelError, "JSON object"):
            decide("s", [_noul_question()])

    def test_chat_envelope_invalid_json(self) -> None:
        body = {"choices": [{"message": {"content": "not json"}}]}
        self.urlopen(_raw_response(json.dumps(body).encode()))
        with self.assertRaisesRegex(DecisionModelError, "not valid JSON"):
            decide("s", [_noul_question()])

    def test_truncated_answer_fails_closed(self) -> None:
        body = {
            "choices": [
                {
                    "finish_reason": "length",
                    "message": {"content": '{"answers": {}}'},
                }
            ]
        }
        self.urlopen(_raw_response(json.dumps(body).encode()))
        with self.assertRaisesRegex(DecisionModelError, "truncated"):
            decide("s", [_noul_question()])

    def test_response_without_answers(self) -> None:
        self.urlopen(_response({"model": "nvidia/nemotron-3.5-super-vl-120b-a12b"}))
        with self.assertRaisesRegex(DecisionModelError, "answers"):
            decide("s", [_noul_question()])

    def test_response_with_extra_top_level_fields(self) -> None:
        payload = _noul_payload()
        payload["free_text"] = "не по контракту"
        self.urlopen(_response(payload))
        with self.assertRaisesRegex(DecisionModelError, "unexpected fields"):
            decide("s", [_noul_question()])

    def test_answer_for_unknown_question(self) -> None:
        self.urlopen(_response({"answers": {"ghost": {"type": "noul", "noul": 0.5}}}))
        with self.assertRaisesRegex(DecisionModelError, "unknown questions"):
            decide("s", [_noul_question()])

    def test_missing_answer(self) -> None:
        self.urlopen(_response({"answers": {}}))
        with self.assertRaisesRegex(DecisionModelError, "misses answers"):
            decide("s", [_noul_question()])

    def test_answer_with_wrong_type(self) -> None:
        payload = {"answers": {"gate": {"type": "choice", "choice": "x"}}}
        self.urlopen(_response(payload))
        with self.assertRaisesRegex(DecisionModelError, "expected 'noul'"):
            decide("s", [_noul_question()])

    def test_answer_with_extra_field(self) -> None:
        payload = {"answers": {"gate": {"type": "noul", "noul": 0.5, "text": "hi"}}}
        self.urlopen(_response(payload))
        with self.assertRaisesRegex(DecisionModelError, "unsupported fields"):
            decide("s", [_noul_question()])

    def test_answer_errors_cap_external_text(self) -> None:
        # Повторный фаззинг: внешние type/ключ/choice не эхом раздувают текст.
        huge = "x" * 10_000_000
        choice_question = {"name": "owner", "type": "choice", "criteria": ["a", "b"]}
        cases = [
            (_noul_question(), {"type": huge, "noul": 0.5}),
            (_noul_question(), {"type": "noul", "noul": 0.5, huge: True}),
            (
                choice_question,
                {
                    "type": "choice",
                    "choice": huge,
                    "probabilities": {"a": 1.0, "b": 0.0},
                    "confidence": 1.0,
                },
            ),
        ]
        self.urlopen(*[_response({"answers": {q["name"]: a}}) for q, a in cases])
        for index, (question, answer) in enumerate(cases):
            with self.subTest(case=index):
                with self.assertRaises(DecisionModelError) as caught:
                    decide("s", [question])
                self.assertLessEqual(len(str(caught.exception)), 1000)

    def test_probability_error_caps_huge_option(self) -> None:
        # option из probabilities повторялся в label без cap (10MB -> 10MB текст).
        huge = "x" * 10_000_000
        question = {"name": "owner", "type": "choice", "criteria": ["a", "b"]}
        payload = {
            "answers": {
                "owner": {
                    "type": "choice",
                    "choice": "a",
                    "probabilities": {huge: "not-a-number"},
                    "confidence": 1.0,
                }
            }
        }
        self.urlopen(_response(payload))
        with self.assertRaises(DecisionModelError) as caught:
            decide("s", [question])
        self.assertLessEqual(len(str(caught.exception)), 1000)

    def test_deeply_nested_answer_value_is_a_decision_error(self) -> None:
        # str() глубокого значения падал RecursionError вместо DecisionModelError.
        deep: object = "leaf"
        for _ in range(100_000):
            deep = [deep]
        with self.assertRaises(DecisionModelError) as caught:
            decision_model._sanitize_answer(
                "gate", _noul_question(), {"type": deep, "noul": 0.5}
            )
        self.assertLessEqual(len(str(caught.exception)), 1000)

    def test_deeply_nested_legend_value_is_a_decision_error(self) -> None:
        # str() глубокого legend-значения тоже не должен давать трейсбек.
        deep: object = "leaf"
        for _ in range(100_000):
            deep = [deep]
        question = {"name": "u", "type": "score", "criteria": ["low", "high"]}
        answer = {
            "type": "score",
            "score": 0.5,
            "probabilities": {"0": 0.5, "1": 0.5},
            "confidence": 0.5,
            "legend": {"0": deep, "1": "ok"},
        }
        with self.assertRaises(DecisionModelError) as caught:
            decision_model._sanitize_answer("u", question, answer)
        self.assertLessEqual(len(str(caught.exception)), 1000)

    def test_deeply_nested_legend_key_is_a_decision_error(self) -> None:
        # str() глубокого legend-ключа тоже не должен давать трейсбек.
        deep: object = "leaf"
        for _ in range(100_000):
            deep = (deep,)
        question = {"name": "u", "type": "score", "criteria": ["low", "high"]}
        answer = {
            "type": "score",
            "score": 0.5,
            "probabilities": {"0": 0.5, "1": 0.5},
            "confidence": 0.5,
            "legend": {deep: "x", "1": "ok"},
        }
        with self.assertRaises(DecisionModelError) as caught:
            decision_model._sanitize_answer("u", question, answer)
        self.assertLessEqual(len(str(caught.exception)), 1000)

    def test_huge_int_legend_key_is_a_decision_error(self) -> None:
        # ValueError от str() гигантского int ловился только как RecursionError.
        limit = sys.get_int_max_str_digits()
        if not limit or limit > 4300:
            self.skipTest("int digit limit does not trigger on 10**4300")
        question = {"name": "u", "type": "score", "criteria": ["low", "high"]}
        answer = {
            "type": "score",
            "score": 0.5,
            "probabilities": {"0": 0.5, "1": 0.5},
            "confidence": 0.5,
            "legend": {10**4300: "x", "1": "ok"},
        }
        with self.assertRaises(DecisionModelError) as caught:
            decision_model._sanitize_answer("u", question, answer)
        self.assertLessEqual(len(str(caught.exception)), 1000)

    def test_huge_int_legend_value_is_a_decision_error(self) -> None:
        limit = sys.get_int_max_str_digits()
        if not limit or limit > 4300:
            self.skipTest("int digit limit does not trigger on 10**4300")
        question = {"name": "u", "type": "score", "criteria": ["low", "high"]}
        answer = {
            "type": "score",
            "score": 0.5,
            "probabilities": {"0": 0.5, "1": 0.5},
            "confidence": 0.5,
            "legend": {"0": 10**4300, "1": "ok"},
        }
        with self.assertRaises(DecisionModelError) as caught:
            decision_model._sanitize_answer("u", question, answer)
        self.assertLessEqual(len(str(caught.exception)), 1000)

    def test_response_errors_cap_external_keys(self) -> None:
        # Ключи верхнего уровня и имена неизвестных answer тоже эхом из JSON.
        huge = "x" * 10_000_000
        payloads = [
            {"answers": {}, huge: True},
            {"answers": {huge: {"type": "noul", "noul": 0.5}}},
        ]
        self.urlopen(*[_response(payload) for payload in payloads])
        for index in range(len(payloads)):
            with self.subTest(case=index):
                with self.assertRaises(DecisionModelError) as caught:
                    decide("s", [_noul_question()])
                self.assertLessEqual(len(str(caught.exception)), 1000)

    def test_noul_out_of_range(self) -> None:
        self.urlopen(_response(_noul_payload(1.5)))
        with self.assertRaisesRegex(DecisionModelError, "0..1"):
            decide("s", [_noul_question()])

    def test_probabilities_must_sum_to_one(self) -> None:
        question = {"name": "owner", "type": "choice", "criteria": ["a", "b"]}
        payload = {
            "answers": {
                "owner": {
                    "type": "choice",
                    "choice": "a",
                    "probabilities": {"a": 0.5, "b": 0.2},
                    "confidence": 0.5,
                }
            }
        }
        self.urlopen(_response(payload))
        with self.assertRaisesRegex(DecisionModelError, "expected ~1"):
            decide("s", [question])

    def test_choice_with_foreign_value(self) -> None:
        question = {"name": "owner", "type": "choice", "criteria": ["a", "b"]}
        payload = {
            "answers": {
                "owner": {
                    "type": "choice",
                    "choice": "c",
                    "probabilities": {"a": 1.0, "b": 0.0},
                    "confidence": 1.0,
                }
            }
        }
        self.urlopen(_response(payload))
        with self.assertRaisesRegex(DecisionModelError, "not one of the options"):
            decide("s", [question])

    def test_choice_probabilities_must_cover_options(self) -> None:
        question = {"name": "owner", "type": "choice", "criteria": ["a", "b"]}
        payload = {
            "answers": {
                "owner": {
                    "type": "choice",
                    "choice": "a",
                    "probabilities": {"a": 1.0},
                    "confidence": 1.0,
                }
            }
        }
        self.urlopen(_response(payload))
        with self.assertRaisesRegex(DecisionModelError, "exactly the options"):
            decide("s", [question])

    def test_score_out_of_range(self) -> None:
        question = {"name": "u", "type": "score", "criteria": ["low", "high"]}
        payload = {
            "answers": {
                "u": {
                    "type": "score",
                    "score": 2.5,
                    "probabilities": {"0": 0.5, "1": 0.5},
                    "confidence": 0.5,
                }
            }
        }
        self.urlopen(_response(payload))
        with self.assertRaisesRegex(DecisionModelError, "score must be within"):
            decide("s", [question])

    def test_score_probabilities_must_match_levels(self) -> None:
        question = {"name": "u", "type": "score", "criteria": ["low", "mid", "high"]}
        payload = {
            "answers": {
                "u": {
                    "type": "score",
                    "score": 1,
                    "probabilities": {"0": 0.5, "1": 0.5},
                    "confidence": 0.5,
                }
            }
        }
        self.urlopen(_response(payload))
        with self.assertRaisesRegex(DecisionModelError, "one entry per level"):
            decide("s", [question])


class QuestionValidationTest(DecisionTestCase):
    def test_name_longer_than_100_is_rejected(self) -> None:
        fake = self.urlopen(AssertionError("no network expected"))
        with self.assertRaisesRegex(DecisionModelError, "100"):
            decide("s", [{"name": "x" * 101, "type": "noul"}])
        fake.assert_not_called()

    def test_more_than_256_questions_is_rejected(self) -> None:
        questions = [{"name": f"q{i}", "type": "noul"} for i in range(257)]
        fake = self.urlopen(AssertionError("no network expected"))
        with self.assertRaisesRegex(DecisionModelError, "1..256"):
            decide("s", questions)
        fake.assert_not_called()

    def test_no_questions_is_rejected(self) -> None:
        with self.assertRaisesRegex(DecisionModelError, "1..256"):
            decide("s", [])

    def test_unknown_type_is_rejected(self) -> None:
        with self.assertRaisesRegex(DecisionModelError, "type must be one of"):
            decide("s", [{"name": "q", "type": "text"}])

    def test_duplicate_names_are_rejected(self) -> None:
        questions = [_noul_question("same"), _noul_question("same")]
        with self.assertRaisesRegex(DecisionModelError, "duplicated"):
            decide("s", questions)

    def test_choice_needs_criteria(self) -> None:
        with self.assertRaisesRegex(DecisionModelError, "choice criteria"):
            decide("s", [{"name": "q", "type": "choice"}])

    def test_choice_needs_two_options(self) -> None:
        with self.assertRaisesRegex(DecisionModelError, "2..2500"):
            decide("s", [{"name": "q", "type": "choice", "criteria": ["only"]}])

    def test_score_needs_two_levels(self) -> None:
        with self.assertRaisesRegex(DecisionModelError, "2..10"):
            decide("s", [{"name": "q", "type": "score", "criteria": ["one"]}])

    def test_state_must_be_text_object_or_array(self) -> None:
        with self.assertRaisesRegex(DecisionModelError, "state must be"):
            decide(42, [_noul_question()])

    def test_question_extra_field_is_rejected(self) -> None:
        with self.assertRaisesRegex(DecisionModelError, "unsupported fields"):
            decide("s", [{"name": "q", "type": "noul", "free": "form"}])

    def test_duplicate_choice_option_echo_is_capped(self) -> None:
        # 10MB option повторялся в тексте ошибки целиком (10 000 029 символов).
        huge = "x" * 10_000_000
        with self.assertRaises(DecisionModelError) as caught:
            decide("s", [{"name": "q", "type": "choice", "criteria": [huge, huge]}])
        self.assertLessEqual(len(str(caught.exception)), 1000)

    def test_question_extra_field_echo_is_capped(self) -> None:
        # 10MB имя поля эхом раздувало текст ошибки (10 000 039 символов).
        huge = "x" * 10_000_000
        with self.assertRaises(DecisionModelError) as caught:
            decide("s", [{"name": "q", "type": "noul", huge: True}])
        self.assertLessEqual(len(str(caught.exception)), 1000)


class RetryTest(DecisionTestCase):
    def test_429_with_retry_after_retries_once(self) -> None:
        fake = self.urlopen(
            _http_error(
                429,
                {"detail": {"error_type": "rate_limit_error", "message": "slow down"}},
                {"Retry-After": "1"},
            ),
            _response(_noul_payload()),
        )
        result = decide("s", [_noul_question()])
        self.assertEqual(result["gate"]["noul"], 0.8)
        self.assertEqual(fake.call_count, 2)
        self.sleep.assert_called_once_with(1.0)

    def test_429_with_retry_after_http_date(self) -> None:
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime

        moment = datetime.now(timezone.utc) + timedelta(seconds=30)
        fake = self.urlopen(
            _http_error(
                429,
                {"detail": "slow down"},
                {"Retry-After": format_datetime(moment, usegmt=True)},
            ),
            _response(_noul_payload()),
        )
        decide("s", [_noul_question()])
        self.assertEqual(fake.call_count, 2)
        wait = self.sleep.call_args[0][0]
        self.assertTrue(25.0 <= wait <= 30.0, wait)

    def test_5xx_retries_are_bounded(self) -> None:
        errors = [_http_error(500, {"detail": "boom"}) for _ in range(10)]
        fake = self.urlopen(*errors)
        with self.assertRaisesRegex(DecisionModelError, "500"):
            decide("s", [_noul_question()])
        self.assertEqual(fake.call_count, decision_model.MAX_ATTEMPTS)
        self.assertEqual(self.sleep.call_count, decision_model.MAX_ATTEMPTS - 1)

    def test_529_is_retried(self) -> None:
        fake = self.urlopen(
            _http_error(529, {"detail": {"error_type": "overloaded_error"}}),
            _response(_noul_payload()),
        )
        decide("s", [_noul_question()])
        self.assertEqual(fake.call_count, 2)

    def test_retry_backoff_is_bounded_by_timeout(self) -> None:
        fake = self.urlopen(_http_error(503, {"detail": "busy"}))
        with self.assertRaisesRegex(DecisionModelError, "503"):
            decide("s", [_noul_question()], timeout=0.5)
        self.assertEqual(fake.call_count, 1)
        self.sleep.assert_not_called()

    def test_network_error_retries_are_bounded(self) -> None:
        errors = [urllib.error.URLError("connection refused") for _ in range(10)]
        fake = self.urlopen(*errors)
        with self.assertRaisesRegex(DecisionModelError, "unavailable"):
            decide("s", [_noul_question()])
        self.assertEqual(fake.call_count, decision_model.MAX_ATTEMPTS)


class HttpErrorBodyLimitsTest(DecisionTestCase):
    """Тело HTTP-ошибки с гигантским int или глубокой вложенностью не роняет клиент."""

    def _decide_with_500(self, raw: bytes) -> DecisionModelError:
        self.urlopen(*[_http_error(500, raw) for _ in range(decision_model.MAX_ATTEMPTS)])
        with self.assertRaises(DecisionModelError) as caught:
            decide("s", [_noul_question()])
        return caught.exception

    def test_500_with_huge_int_body_is_a_decision_error(self) -> None:
        exc = self._decide_with_500(b'{"detail": ' + b"9" * 5000 + b"}")
        self.assertIn("500", str(exc))

    def test_500_with_deeply_nested_body_is_a_decision_error(self) -> None:
        exc = self._decide_with_500(b"[" * 20_000 + b"]" * 20_000)
        self.assertIn("500", str(exc))

    def test_400_with_huge_int_body_is_not_retried(self) -> None:
        fake = self.urlopen(_http_error(400, b'{"detail": ' + b"9" * 5000 + b"}"))
        with self.assertRaises(DecisionModelError):
            decide("s", [_noul_question()])
        self.assertEqual(fake.call_count, 1)

    def test_400_with_10mb_json_detail_is_capped(self) -> None:
        # JSON-строку detail json.loads принимает целиком: cap нужен после парсинга.
        self.urlopen(_http_error(400, b'{"detail": "' + b"x" * 10_000_000 + b'"}'))
        with self.assertRaises(DecisionModelError) as caught:
            decide("s", [_noul_question()])
        self.assertLessEqual(
            len(str(caught.exception)), decision_model.MAX_ERROR_DETAIL + 32
        )

    def test_400_with_4300_digit_int_detail_is_capped(self) -> None:
        # Ровно на лимите int-цифр JSON ещё парсится, detail = str(гигантского int).
        self.urlopen(_http_error(400, b'{"detail": ' + b"9" * 4300 + b"}"))
        with self.assertRaises(DecisionModelError) as caught:
            decide("s", [_noul_question()])
        self.assertLessEqual(
            len(str(caught.exception)), decision_model.MAX_ERROR_DETAIL + 32
        )

    def test_400_detail_is_redacted_before_capping(self) -> None:
        # Ключ стоит у границы cap: обрезка до редакции оставила бы его префикс.
        body = (
            b'{"detail": "'
            + b"a" * 250
            + API_KEY.encode("utf-8")
            + b"b" * 10_000_000
            + b'"}'
        )
        self.urlopen(_http_error(400, body))
        with self.assertRaises(DecisionModelError) as caught:
            decide("s", [_noul_question()])
        message = str(caught.exception)
        self.assertIn("***", message)
        self.assertNotIn(API_KEY[:8], message)
        self.assertLessEqual(len(message), decision_model.MAX_ERROR_DETAIL + 32)

    def test_400_fallback_detail_is_redacted_before_capping(self) -> None:
        # Не-JSON тело (fallback): ключ у границы cap не должен оставить префикс.
        body = b"a" * 290 + API_KEY.encode("utf-8") + b"b" * 10_000
        self.urlopen(_http_error(400, body))
        with self.assertRaises(DecisionModelError) as caught:
            decide("s", [_noul_question()])
        message = str(caught.exception)
        self.assertIn("***", message)
        self.assertNotIn(API_KEY[:8], message)
        self.assertLessEqual(len(message), decision_model.MAX_ERROR_DETAIL + 32)

    def test_http_error_detail_survives_huge_int_fields(self) -> None:
        # text() ловил только RecursionError: str() гигантского int даёт ValueError.
        limit = sys.get_int_max_str_digits()
        if not limit or limit > 4300:
            self.skipTest("int digit limit does not trigger on 10**4300")
        exc = _http_error(400, b"{}")
        with mock.patch.object(
            decision_model.json,
            "loads",
            return_value={"detail": {"error_type": 10**4300, "message": "m"}},
        ):
            detail = decision_model._http_error_detail(exc, "key")
        self.assertIn("<unprintable>", detail)
        self.assertLessEqual(len(detail), decision_model.MAX_ERROR_DETAIL)


class ResponseBodyLimitsTest(DecisionTestCase):
    """Успешный ответ внешнего API тоже читается с cap, а не целиком."""

    def test_error_body_is_read_with_cap(self) -> None:
        # Тело HTTP-ошибки внешнее: read вызван с лимитом, не целиком.
        exc = _http_error(401, {"detail": "bad"})
        read = mock.Mock(wraps=exc.read)
        exc.read = read
        self.urlopen(exc)
        with self.assertRaises(DecisionModelError):
            decide("s", [_noul_question()])
        read.assert_called_once_with(decision_model.MAX_ERROR_BODY)

    def test_success_body_is_read_with_cap(self) -> None:
        response = _response(_noul_payload())
        self.urlopen(response)
        decide("s", [_noul_question()])
        response.read.assert_called_once_with(decision_model.MAX_RESPONSE_BODY + 1)

    def test_oversized_success_body_is_rejected_before_parse(self) -> None:
        # Тело больше cap: не парсим (иначе была бы ошибка invalid JSON).
        raw = b"x" * (decision_model.MAX_RESPONSE_BODY + 1)
        self.urlopen(_raw_response(raw))
        with self.assertRaisesRegex(DecisionModelError, "too large"):
            decide("s", [_noul_question()])

    def test_body_at_cap_is_parsed(self) -> None:
        prefix, suffix = b'{"k": "', b'"}'
        fill = decision_model.MAX_RESPONSE_BODY - len(prefix) - len(suffix)
        raw = prefix + b"a" * fill + suffix
        self.assertEqual(len(raw), decision_model.MAX_RESPONSE_BODY)
        self.urlopen(_raw_response(raw))
        data = decision_model._post_json(
            "https://integrate.api.nvidia.com/v1/chat/completions", {}, "key", 5
        )
        self.assertEqual(data, {"k": "a" * fill})

    def test_oversized_body_is_not_echoed(self) -> None:
        raw = b'{"secret": "' + b"x" * decision_model.MAX_RESPONSE_BODY + b'"}'
        self.urlopen(_raw_response(raw))
        with self.assertRaises(DecisionModelError) as caught:
            decide("s", [_noul_question()])
        self.assertNotIn("secret", str(caught.exception))
        self.assertLessEqual(
            len(str(caught.exception)), decision_model.MAX_ERROR_DETAIL + 64
        )


class StrCostTest(unittest.TestCase):
    """Depth-guard стоит ДО str(): глубокое значение не тратит секунды."""

    def test_clip_of_deep_value_does_not_call_str(self) -> None:
        _StrProbe.called = False
        value: object = {"probe": _StrProbe(), "deep": _deep_list(100_000)}
        self.assertEqual(decision_model._clip(value), "<unprintable>")
        self.assertFalse(_StrProbe.called)

    def test_clip_of_shallow_value_is_unchanged(self) -> None:
        self.assertEqual(decision_model._clip(["a", 1]), "['a', 1]")

    def test_too_deep_wide_list_is_constant_memory(self) -> None:
        # Стек узлов держал все сиблинги широкого списка; итераторы - нет.
        value = [0] * 2_000_000
        tracemalloc.start()
        try:
            self.assertFalse(decision_model._too_deep(value))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 1_000_000)


class MemoryBudgetTest(DecisionTestCase):
    """Глубокий вход даёт доменную ошибку, а не гигабайтный пик памяти.

    Считаем maxrss в отдельном процессе: ru_maxrss текущего теста был бы
    максимумом по всей сессии и не поймал бы рост этого кейса.
    """

    MAXRSS_KIB = 300 * 1024

    def _child_maxrss(self, body: str) -> int:
        script = (
            "import resource\n"
            "from pathlib import Path\n"
            "from scripts import decision_model\n"
            "decision_model.CONFIG_PATH = Path('/nonexistent-fah-config.yml')\n"
            "def _no_network(*args, **kwargs):\n"
            "    raise AssertionError('no network expected')\n"
            "decision_model._HTTP_OPENER.open = _no_network\n"
            "from scripts.decision_model import decide, DecisionModelError\n"
            + body
            + "\nprint(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)\n"
        )
        process = subprocess.run(
            [sys.executable, "-c", script],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        return int(process.stdout.strip().splitlines()[-1])

    def test_deep_criteria_stays_within_memory_budget(self) -> None:
        maxrss = self._child_maxrss(
            "deep = 'leaf'\n"
            "for _ in range(100_000):\n"
            "    deep = {'a': deep}\n"
            "try:\n"
            "    decide('s', [{'name': 'q', 'type': 'noul', 'criteria': deep}])\n"
            "except DecisionModelError:\n"
            "    pass\n"
            "else:\n"
            "    raise SystemExit('expected DecisionModelError')\n"
        )
        self.assertLess(maxrss, self.MAXRSS_KIB)

    def test_deep_state_stays_within_memory_budget(self) -> None:
        maxrss = self._child_maxrss(
            "deep = 'leaf'\n"
            "for _ in range(100_000):\n"
            "    deep = [deep]\n"
            "try:\n"
            "    decide(deep, [{'name': 'q', 'type': 'noul'}])\n"
            "except DecisionModelError:\n"
            "    pass\n"
            "else:\n"
            "    raise SystemExit('expected DecisionModelError')\n"
        )
        self.assertLess(maxrss, self.MAXRSS_KIB)


class SecretLeakTest(DecisionTestCase):
    def test_key_never_appears_in_http_error(self) -> None:
        body = {
            "detail": {
                "error_type": "authentication_error",
                "message": f"invalid api key {API_KEY}",
            }
        }
        self.urlopen(_http_error(401, body))
        with self.assertRaises(DecisionModelError) as caught:
            decide("s", [_noul_question()])
        self.assertNotIn(API_KEY, str(caught.exception))
        self.assertIn("***", str(caught.exception))

    def test_key_never_appears_in_retried_error(self) -> None:
        body = {"detail": {"error_type": "server_error", "message": f"echo {API_KEY}"}}
        errors = [_http_error(500, body) for _ in range(10)]
        self.urlopen(*errors)
        with self.assertRaises(DecisionModelError) as caught:
            decide("s", [_noul_question()])
        self.assertNotIn(API_KEY, str(caught.exception))


class QueueKeySelectionTest(DecisionTestCase):
    def _write_config(self, text: str) -> Path:
        directory = tempfile.mkdtemp(prefix="fah-queue-config-")
        path = Path(directory) / "fah.config.yml"
        path.write_text(text, encoding="utf-8")
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        return path

    def test_service_queue_selects_even_keys_and_ignores_q1(self) -> None:
        path = self._write_config(
            "models:\n"
            "  snap:\n"
            "    provider: nvidia\n"
            "    key_env: NVIDIA_API_KEY\n"
            "    queue: service\n"
        )
        os.environ["NVIDIA_API_KEY"] = "q1-base-secret-value"
        os.environ["NVIDIA_API_KEY_1"] = "q1-odd-secret-value"
        os.environ["NVIDIA_API_KEY_2"] = "q2-even2-secret-value"
        os.environ["NVIDIA_API_KEY_4"] = "q2-even4-secret-value"
        with mock.patch.object(decision_model, "CONFIG_PATH", path):
            fake = self.urlopen(_response(_noul_payload()), _response(_noul_payload()))
            decide("s", [_noul_question()], discriminator=0)
            decide("s", [_noul_question()], discriminator=1)
        self.assertEqual(
            fake.call_args_list[0][0][0].get_header("Authorization"),
            "Bearer q2-even2-secret-value",
        )
        self.assertEqual(
            fake.call_args_list[1][0][0].get_header("Authorization"),
            "Bearer q2-even4-secret-value",
        )

    def test_service_queue_rejects_q1_only_without_leak(self) -> None:
        path = self._write_config(
            "models:\n"
            "  snap:\n"
            "    provider: nvidia\n"
            "    key_env: NVIDIA_API_KEY\n"
            "    queue: service\n"
        )
        q1_base = "q1-base-secret-do-not-leak"
        q1_odd = "q1-odd-secret-do-not-leak"
        os.environ["NVIDIA_API_KEY"] = q1_base
        os.environ["NVIDIA_API_KEY_1"] = q1_odd
        os.environ["NVIDIA_API_KEY_3"] = "q1-odd3-secret-do-not-leak"
        with mock.patch.object(decision_model, "CONFIG_PATH", path):
            fake = self.urlopen(AssertionError("no network expected"))
            with self.assertRaises(DecisionModelError) as caught:
                decide("s", [_noul_question()])
        fake.assert_not_called()
        msg = str(caught.exception)
        self.assertIn("service", msg)
        self.assertNotIn(q1_base, msg)
        self.assertNotIn(q1_odd, msg)
        self.assertNotIn("q1-odd3-secret-do-not-leak", msg)

    def test_service_queue_rejects_explicit_odd_alias_without_leak(self) -> None:
        path = self._write_config(
            "models:\n"
            "  snap:\n"
            "    provider: nvidia\n"
            "    key_env: NVIDIA_API_KEY_1\n"
            "    queue: service\n"
        )
        q1_odd = "q1-explicit-secret-do-not-leak"
        os.environ["NVIDIA_API_KEY_1"] = q1_odd
        os.environ["NVIDIA_API_KEY_2"] = "q2-even2-secret-value"
        with mock.patch.object(decision_model, "CONFIG_PATH", path):
            fake = self.urlopen(AssertionError("no network expected"))
            with self.assertRaisesRegex(DecisionModelError, "another queue") as caught:
                decide("s", [_noul_question()])
        fake.assert_not_called()
        self.assertNotIn(q1_odd, str(caught.exception))

    def test_issue_queue_selects_odd_and_rejects_q2_only(self) -> None:
        path = self._write_config(
            "models:\n"
            "  snap:\n"
            "    provider: nvidia\n"
            "    queue: issue\n"
        )
        os.environ.pop("NVIDIA_API_KEY", None)
        q2_even = "q2-even-secret-do-not-leak"
        os.environ["NVIDIA_API_KEY_2"] = q2_even
        with mock.patch.object(decision_model, "CONFIG_PATH", path):
            fake = self.urlopen(AssertionError("no network expected"))
            with self.assertRaises(DecisionModelError) as caught:
                decide("s", [_noul_question()])
            fake.assert_not_called()
            self.assertNotIn(q2_even, str(caught.exception))

            os.environ["NVIDIA_API_KEY_1"] = "q1-odd1-secret-value"
            fake2 = self.urlopen(_response(_noul_payload()))
            decide("s", [_noul_question()])
            self.assertEqual(
                fake2.call_args[0][0].get_header("Authorization"),
                "Bearer q1-odd1-secret-value",
            )

    def test_invalid_queue_fails_closed(self) -> None:
        path = self._write_config(
            "models:\n"
            "  snap:\n"
            "    provider: nvidia\n"
            "    queue: unknown\n"
        )
        with mock.patch.object(decision_model, "CONFIG_PATH", path):
            fake = self.urlopen(AssertionError("no network expected"))
            with self.assertRaisesRegex(DecisionModelError, "issue or service"):
                decide("s", [_noul_question()])
            fake.assert_not_called()


if __name__ == "__main__":
    unittest.main()
