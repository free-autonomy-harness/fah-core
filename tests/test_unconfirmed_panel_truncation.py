"""Тесты bounded-устойчивости панели U6 к finish_reason=length.

Покрывают:
  * кандидат оборван (finish_reason=length) на первой попытке, затем полный
    ответ -> повтор с уменьшенным контекстом и увеличенным бюджетом ответа,
    кандидат принят, панель доходит до вердикта;
  * кандидат оборван всегда -> ровно bounded число попыток
    (1 + truncation_retries), после чего прежний fail-closed keep без мутаций;
  * полный ответ с первой попытки -> один вызов (поведение не меняется);
  * не-length ошибка провайдера -> без повторов (прежний путь);
  * ассемблер: length-повтор и исчерпание -> keep (fail-closed);
  * невалидный JSON кандидата не повторяется;
  * конфиг: дефолты/переопределения env/мусор -> fail-closed disabled;
  * логи: только роль/класс/номера попыток, без промптов и секретов.
"""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
for _path in (str(ROOT), str(TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from scripts import unconfirmed_review as ur  # noqa: E402
from scripts.common import load_fah_config  # noqa: E402
import test_unconfirmed_review as base  # noqa: E402


def truncated_response(partial: str = '{"verdict": "con') -> dict:
    """Ответ LLM, оборванный по лимиту вывода (finish_reason=length)."""
    return {
        "choices": [
            {
                "finish_reason": "length",
                "message": {"content": partial},
            }
        ]
    }


class ScriptedClient:
    """Подмена _post_chat; номер попытки выводится из бюджета ответа.

    Контракт кода: первая попытка идёт с ``max_tokens=cfg.max_output_tokens``,
    повтор k — с ``(k + 1) * cfg.max_output_tokens``. Это не зависит от того,
    какой поток пула обслужил кандидата, поэтому счётчик детерминирован.
    """

    def __init__(self, cfg: ur.ReviewConfig, *, candidate, assembler) -> None:
        self.cfg = cfg
        self.candidate_handler = candidate
        self.assembler_handler = assembler
        self.calls: list[dict] = []
        self._lock = threading.Lock()

    def __call__(self, url, payload, token, timeout):
        system = payload["messages"][0]["content"]
        is_assembler = system == self.cfg.assembler_prompt_text
        budget = int(payload["max_tokens"])
        attempt = max(1, round(budget / self.cfg.max_output_tokens))
        with self._lock:
            record = {
                "url": url,
                "payload": payload,
                "token": token,
                "timeout": timeout,
                "role": "assembler" if is_assembler else "candidate",
                "attempt": attempt,
            }
            self.calls.append(record)
        handler = self.assembler_handler if is_assembler else self.candidate_handler
        reply = handler(attempt, record)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def candidate_calls(self) -> list[dict]:
        return [c for c in self.calls if c["role"] == "candidate"]

    def assembler_calls(self) -> list[dict]:
        return [c for c in self.calls if c["role"] == "assembler"]


class TruncationConfigTest(unittest.TestCase):
    def test_real_config_defaults(self) -> None:
        raw = load_fah_config()
        review = raw["unconfirmed"]["review"]
        self.assertEqual(review["max_output_tokens"], 1024)
        self.assertEqual(review["truncation_retries"], 1)
        self.assertEqual(review["truncation_retry_context_limit"], 1500)
        cfg = ur.load_config(raw, environ={})
        self.assertTrue(cfg.enabled, cfg.error)
        self.assertEqual(cfg.max_output_tokens, 1024)
        self.assertEqual(cfg.truncation_retries, 1)
        self.assertEqual(cfg.truncation_retry_context_limit, 1500)

    def test_env_overrides(self) -> None:
        raw = load_fah_config()
        env = base.enabled_env(
            HARNESS_UNCONFIRMED_REVIEW_MAX_OUTPUT_TOKENS="2048",
            HARNESS_UNCONFIRMED_REVIEW_TRUNCATION_RETRIES="0",
            HARNESS_UNCONFIRMED_REVIEW_TRUNCATION_RETRY_CONTEXT_LIMIT="900",
        )
        cfg = ur.load_config(raw, environ=env)
        self.assertTrue(cfg.enabled, cfg.error)
        self.assertEqual(cfg.max_output_tokens, 2048)
        self.assertEqual(cfg.truncation_retries, 0)
        self.assertEqual(cfg.truncation_retry_context_limit, 900)

    def test_garbage_values_fail_closed(self) -> None:
        raw = load_fah_config()
        samples = [
            {"HARNESS_UNCONFIRMED_REVIEW_MAX_OUTPUT_TOKENS": "abc"},
            {"HARNESS_UNCONFIRMED_REVIEW_MAX_OUTPUT_TOKENS": "0"},
            {"HARNESS_UNCONFIRMED_REVIEW_TRUNCATION_RETRIES": "-1"},
            {"HARNESS_UNCONFIRMED_REVIEW_TRUNCATION_RETRIES": "x"},
            {"HARNESS_UNCONFIRMED_REVIEW_TRUNCATION_RETRY_CONTEXT_LIMIT": "0"},
        ]
        for extra in samples:
            with self.subTest(extra=extra):
                cfg = ur.load_config(raw, environ=base.enabled_env(**extra))
                self.assertFalse(cfg.enabled)
                self.assertTrue(cfg.error)


class CandidateTruncationTest(unittest.TestCase):
    def test_length_then_complete_candidate_accepted(self) -> None:
        api = base.failing_api(
            issues=[base.make_issue(body_extra="X" * 3000)],
        )
        cfg = base.config()
        client = ScriptedClient(
            cfg,
            candidate=lambda attempt, _rec: (
                truncated_response()
                if attempt == 1
                else base.verdict_json("confirm", "unmergeable")
            ),
            assembler=lambda _attempt, _rec: base.verdict_json("confirm", "unmergeable"),
        )
        report, out, err = base.run_review(api, cfg, client)
        self.assertEqual(report.outcomes[0].action, "confirm")
        self.assertEqual(len(client.candidate_calls()), 4)  # 2 кандидата x 2 попытки
        self.assertEqual(len(client.assembler_calls()), 1)
        # Первая попытка — полный бюджет и полный контекст.
        for call in client.candidate_calls():
            user = call["payload"]["messages"][1]["content"]
            if call["payload"]["max_tokens"] == cfg.max_output_tokens:
                self.assertIn("X" * 2000, user)
            else:
                # Повтор: бюджет x2 и тело issue урезано до retry-лимита.
                self.assertEqual(call["payload"]["max_tokens"], 2 * cfg.max_output_tokens)
                self.assertNotIn("X" * 2000, user)
        budgets = sorted(c["payload"]["max_tokens"] for c in client.candidate_calls())
        self.assertEqual(
            budgets,
            [cfg.max_output_tokens, cfg.max_output_tokens]
            + [2 * cfg.max_output_tokens, 2 * cfg.max_output_tokens],
        )
        # Логи: только класс/попытки, без тел промптов и секретов.
        self.assertIn("finish_reason=length", err)
        self.assertIn("попытка 1/2", err)
        self.assertNotIn(base.Q2_SECRET, out + err)
        self.assertNotIn("ДАННЫЕ ДЛЯ РЕВЬЮ", out + err)

    def test_length_always_bounded_keep_no_mutations(self) -> None:
        api = base.failing_api()
        cfg = base.config()
        client = ScriptedClient(
            cfg,
            candidate=lambda _attempt, _rec: truncated_response(),
            assembler=lambda _attempt, _rec: base.verdict_json("confirm"),
        )
        report, out, err = base.run_review(api, cfg, client)
        expected = cfg.candidates * (1 + cfg.truncation_retries)
        self.assertEqual(len(client.candidate_calls()), expected)
        self.assertEqual(len(client.assembler_calls()), 0)
        api.assert_no_mutations(self)
        self.assertEqual(report.outcomes[0].action, "keep")
        self.assertEqual(report.exit_code, 1)
        self.assertIn("finish_reason=length", err)
        self.assertNotIn(base.Q2_SECRET, out + err)

    def test_complete_first_try_single_call(self) -> None:
        api = base.failing_api()
        cfg = base.config()
        client = ScriptedClient(
            cfg,
            candidate=lambda _attempt, _rec: base.verdict_json("confirm"),
            assembler=lambda _attempt, _rec: base.verdict_json("confirm", "ok"),
        )
        report, _out, err = base.run_review(api, cfg, client)
        self.assertEqual(len(client.candidate_calls()), 2)
        self.assertEqual(len(client.assembler_calls()), 1)
        for call in client.calls:
            self.assertEqual(call["payload"]["max_tokens"], cfg.max_output_tokens)
        self.assertNotIn("finish_reason=length", err)
        self.assertEqual(report.outcomes[0].action, "confirm")

    def test_non_length_error_not_retried(self) -> None:
        api = base.healthy_api()
        cfg = base.config()
        client = ScriptedClient(
            cfg,
            candidate=lambda _attempt, _rec: ur.ReviewError("LLM API 503: unavailable"),
            assembler=lambda _attempt, _rec: base.verdict_json("drop", "healthy"),
        )
        report, _out, err = base.run_review(api, cfg, client)
        # Не-length ошибки не повторяются: ровно по одному вызову на кандидата.
        self.assertEqual(len(client.candidate_calls()), 2)
        self.assertEqual(len(client.assembler_calls()), 0)
        self.assertEqual(report.outcomes[0].action, "keep")
        self.assertEqual(report.exit_code, 1)
        self.assertNotIn("finish_reason=length", err)

    def test_non_length_error_other_candidate_valid_no_retry(self) -> None:
        api = base.healthy_api()
        cfg = base.config()
        barrier = threading.Barrier(2)
        lock = threading.Lock()
        failed: list[int] = []

        def candidate(_attempt, _rec):
            ident = threading.get_ident()
            barrier.wait(timeout=5)
            with lock:
                if not failed:
                    failed.append(ident)
                is_bad = ident == failed[0]
            if is_bad:
                return ur.ReviewError("LLM API 500: boom")
            return base.verdict_json("drop", "healthy")

        client = ScriptedClient(
            cfg,
            candidate=candidate,
            assembler=lambda _attempt, _rec: base.verdict_json("drop", "healthy"),
        )
        report, _out, _err = base.run_review(api, cfg, client)
        self.assertEqual(len(client.candidate_calls()), 2)
        self.assertEqual(len(client.assembler_calls()), 1)
        self.assertEqual(report.outcomes[0].action, "drop")

    def test_invalid_json_not_retried(self) -> None:
        api = base.failing_api()
        cfg = base.config()
        client = ScriptedClient(
            cfg,
            candidate=lambda _attempt, _rec: base.chat_response("not json"),
            assembler=lambda _attempt, _rec: base.verdict_json("confirm"),
        )
        report, _out, _err = base.run_review(api, cfg, client)
        self.assertEqual(len(client.candidate_calls()), 2)
        self.assertEqual(len(client.assembler_calls()), 0)
        api.assert_no_mutations(self)
        self.assertEqual(report.outcomes[0].action, "keep")

    def test_partial_candidate_always_truncated_other_valid(self) -> None:
        api = base.healthy_api()
        cfg = base.config()
        lock = threading.Lock()
        bad_thread: list[int] = []

        def candidate(attempt, _rec):
            ident = threading.get_ident()
            with lock:
                if not bad_thread:
                    bad_thread.append(ident)
                first = bad_thread[0]
            if ident == first:
                return truncated_response()
            return base.verdict_json("drop", "healthy")

        # Барьер (только первая попытка) гарантирует два разных потока пула
        # для двух кандидатов; повтор идёт в том же потоке.
        barrier = threading.Barrier(2)

        def wrapped(attempt, rec):
            if attempt == 1:
                barrier.wait(timeout=5)
            return candidate(attempt, rec)

        client = ScriptedClient(
            cfg,
            candidate=wrapped,
            assembler=lambda _attempt, _rec: base.verdict_json("drop", "healthy"),
        )
        report, _out, _err = base.run_review(api, cfg, client)
        # Первый кандидат: 1 + retries вызовов; второй: 1 вызов.
        self.assertEqual(
            len(client.candidate_calls()), 2 + cfg.truncation_retries
        )
        self.assertEqual(len(client.assembler_calls()), 1)
        self.assertEqual(report.outcomes[0].action, "drop")
        asm_user = client.assembler_calls()[0]["payload"]["messages"][1]["content"]
        self.assertEqual(asm_user.count('"candidate":'), 1)

    def test_zero_retries_disables_retry(self) -> None:
        api = base.failing_api()
        raw = load_fah_config()
        cfg = ur.load_config(raw, environ=base.enabled_env(
            HARNESS_UNCONFIRMED_REVIEW_TRUNCATION_RETRIES="0",
        ))
        self.assertTrue(cfg.enabled, cfg.error)
        client = ScriptedClient(
            cfg,
            candidate=lambda _attempt, _rec: truncated_response(),
            assembler=lambda _attempt, _rec: base.verdict_json("confirm"),
        )
        report, _out, _err = base.run_review(api, cfg, client)
        self.assertEqual(len(client.candidate_calls()), cfg.candidates)
        self.assertEqual(len(client.assembler_calls()), 0)
        api.assert_no_mutations(self)
        self.assertEqual(report.outcomes[0].action, "keep")


class AssemblerTruncationTest(unittest.TestCase):
    def test_assembler_length_then_complete_accepted(self) -> None:
        api = base.failing_api(issues=[base.make_issue(body_extra="Y" * 3000)])
        cfg = base.config()
        client = ScriptedClient(
            cfg,
            candidate=lambda _attempt, _rec: base.verdict_json("confirm"),
            assembler=lambda attempt, _rec: (
                truncated_response()
                if attempt == 1
                else base.verdict_json("confirm", "unmergeable")
            ),
        )
        report, out, err = base.run_review(api, cfg, client)
        self.assertEqual(len(client.candidate_calls()), 2)
        self.assertEqual(len(client.assembler_calls()), 2)
        first, second = client.assembler_calls()
        self.assertEqual(first["payload"]["max_tokens"], cfg.max_output_tokens)
        self.assertEqual(second["payload"]["max_tokens"], 2 * cfg.max_output_tokens)
        self.assertIn("Y" * 2000, first["payload"]["messages"][1]["content"])
        self.assertNotIn("Y" * 2000, second["payload"]["messages"][1]["content"])
        self.assertIn("ассемблер: ответ оборван (finish_reason=length)", err)
        self.assertNotIn(base.Q2_SECRET, out + err)
        self.assertEqual(report.outcomes[0].action, "confirm")

    def test_assembler_length_always_bounded_keep(self) -> None:
        api = base.failing_api()
        cfg = base.config()
        client = ScriptedClient(
            cfg,
            candidate=lambda _attempt, _rec: base.verdict_json("confirm"),
            assembler=lambda _attempt, _rec: truncated_response(),
        )
        report, _out, err = base.run_review(api, cfg, client)
        self.assertEqual(len(client.assembler_calls()), 1 + cfg.truncation_retries)
        api.assert_no_mutations(self)
        self.assertEqual(report.outcomes[0].action, "keep")
        self.assertEqual(report.exit_code, 1)
        self.assertIn("finish_reason=length", err)

    def test_assembler_non_length_error_not_retried(self) -> None:
        api = base.failing_api()
        cfg = base.config()
        client = ScriptedClient(
            cfg,
            candidate=lambda _attempt, _rec: base.verdict_json("confirm"),
            assembler=lambda _attempt, _rec: ur.ReviewError("LLM API 503: unavailable"),
        )
        report, _out, _err = base.run_review(api, cfg, client)
        self.assertEqual(len(client.assembler_calls()), 1)
        api.assert_no_mutations(self)
        self.assertEqual(report.outcomes[0].action, "keep")
        self.assertEqual(report.exit_code, 1)


if __name__ == "__main__":
    unittest.main()
