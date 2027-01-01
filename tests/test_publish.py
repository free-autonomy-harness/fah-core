from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

from publish.apply import apply_patch, commit_all, has_staged_changes, take_state
from publish.pr import find_open_pr, pr_body, wait_for_checks
from publish.prepare import (
    MAX_ERROR_TEXT,
    _clip as meta_clip,
    _too_deep as meta_too_deep,
    _too_long,
    load_artifact_state,
    load_meta,
    load_patch,
    validate_meta,
)
from publish.run import (
    MAX_STATE_DEPTH,
    MAX_SUBAGENTS_ENV_BYTES,
    _check_state_depth,
    _evidence_label,
    _evidence_text,
    _json_too_deep,
    _subagents_env_value,
    agent_evidence_parts,
    external_verify_enabled,
    post_state,
)
from scripts.health import heartbeat
from scripts.common import (
    HarnessError,
    PROGRESS_MARKER,
    parse_state_comment,
    previous_run_snapshot,
    state_comment,
    render_prompt,
    state_comment,
    render_progress,
)


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        text=True,
        capture_output=True,
        check=True,
    )


def _nested(levels: int) -> object:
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


class PublishTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.name", "test")
        git(self.repo, "config", "user.email", "test@local")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_apply_and_commit(self) -> None:
        (self.repo / "README.md").write_text("changed\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        diff = git(self.repo, "diff", "--cached", "--binary").stdout
        git(self.repo, "reset", "--hard", "HEAD")
        patch = Path(self.tmp.name) / "patch.diff"
        patch.write_text(diff, encoding="utf-8")

        apply_patch(self.repo, patch)
        sha = commit_all(self.repo, "harness: test")
        self.assertEqual(len(sha), 40)
        self.assertEqual((self.repo / "README.md").read_text(encoding="utf-8"), "changed\n")

    def test_empty_patch_rejected(self) -> None:
        patch = Path(self.tmp.name) / "empty.diff"
        patch.write_text("", encoding="utf-8")
        with self.assertRaises(HarnessError):
            apply_patch(self.repo, patch)

    def test_meta_validation(self) -> None:
        artifact = Path(self.tmp.name) / "artifact"
        artifact.mkdir()
        meta = {
            "status": "success",
            "target": "sandbox",
            "issue": 7,
            "base_sha": "a" * 40,
            "route": "glm-5.3-flash-cloudflare",
        }
        (artifact / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        (artifact / "patch.diff").write_text("diff\n", encoding="utf-8")
        loaded = load_meta(artifact)
        validate_meta(loaded, target="sandbox", issue=7)
        self.assertEqual(load_patch(artifact).name, "patch.diff")

        with self.assertRaises(HarnessError):
            validate_meta(loaded, target="core", issue=7)
        with self.assertRaises(HarnessError):
            validate_meta({**loaded, "status": "failed"}, target="sandbox", issue=7)
        (artifact / "meta.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(HarnessError):
            load_meta(artifact)

    def test_meta_json_limits_fail_closed(self) -> None:
        # Артефакт внешний: int > 4300 цифр и глубокая вложенность.
        artifact = Path(self.tmp.name) / "artifact-limits"
        artifact.mkdir()
        payloads = ['{"a": ' * 100000 + "1" + "}" * 100000]
        if sys.get_int_max_str_digits():
            payloads.append('{"n": ' + "9" * 5000 + "}")
        for raw in payloads:
            with self.subTest(size=len(raw)):
                (artifact / "meta.json").write_text(raw, encoding="utf-8")
                with self.assertRaises(HarnessError):
                    load_meta(artifact)

    def test_validate_meta_rejects_non_finite_issue(self) -> None:
        # JSON 1e999 парсится как inf: int(inf) бросает OverflowError.
        meta = {
            "target": "sandbox",
            "issue": 1e999,
            "status": "success",
            "base_sha": "a" * 40,
        }
        with self.assertRaises(HarnessError) as caught:
            validate_meta(meta, target="sandbox", issue=7)
        self.assertIn("invalid issue", str(caught.exception))

    def test_validate_meta_tolerates_malformed_attempts(self) -> None:
        for attempts in ([1, 2, 3, 4], {"a": 1}, "abcd", 3):
            with self.subTest(attempts=attempts):
                meta = {
                    "target": "sandbox",
                    "issue": 7,
                    "status": "failed",
                    "attempts": attempts,
                }
                with self.assertRaises(HarnessError) as caught:
                    validate_meta(meta, target="sandbox", issue=7)
                self.assertIn("agent failed", str(caught.exception))

    def test_validate_meta_keeps_attempts_detail(self) -> None:
        meta = {
            "target": "sandbox",
            "issue": 7,
            "status": "failed",
            "attempts": [{"route": "glm", "error": "boom"}],
        }
        with self.assertRaises(HarnessError) as caught:
            validate_meta(meta, target="sandbox", issue=7)
        self.assertIn("glm: boom", str(caught.exception))

    def test_validate_meta_caps_huge_error(self) -> None:
        meta = {
            "target": "sandbox",
            "issue": 7,
            "status": "failed",
            "error": "x" * 10_000_000,
        }
        with self.assertRaises(HarnessError) as caught:
            validate_meta(meta, target="sandbox", issue=7)
        self.assertLessEqual(len(str(caught.exception)), MAX_ERROR_TEXT)

    def test_validate_meta_caps_huge_target(self) -> None:
        # Повторный фаззинг: target внешний, 10MB строка и вложенность 50k.
        nested: object = "x"
        for _ in range(50_000):
            nested = [nested]
        for value in ("x" * 10_000_000, nested):
            with self.subTest(kind=type(value).__name__):
                meta = {
                    "target": value,
                    "issue": 7,
                    "status": "success",
                    "base_sha": "a" * 40,
                }
                with self.assertRaises(HarnessError) as caught:
                    validate_meta(meta, target="sandbox", issue=7)
                self.assertLessEqual(len(str(caught.exception)), 1000)

    def test_validate_meta_target_does_not_str_deep_value(self) -> None:
        # Сравнение target делает str() до guard'а: глубина проверяется первой.
        _StrProbe.called = False
        meta = {
            "target": {"probe": _StrProbe(), "deep": _nested(100_000)},
            "issue": 7,
            "status": "success",
            "base_sha": "a" * 40,
        }
        with self.assertRaises(HarnessError) as caught:
            validate_meta(meta, target="sandbox", issue=7)
        self.assertIn("meta target", str(caught.exception))
        self.assertFalse(_StrProbe.called)

    def test_validate_meta_caps_huge_int_target(self) -> None:
        # Повторный фаззинг: int > 4300 цифр в target → str() бросает
        # ValueError, а ловился только RecursionError.
        limit = sys.get_int_max_str_digits()
        if not limit or limit > 4300:
            self.skipTest("int digit limit does not trigger on 10**4300")
        meta = {
            "target": 10**4300,
            "issue": 7,
            "status": "success",
            "base_sha": "a" * 40,
        }
        with self.assertRaises(HarnessError) as caught:
            validate_meta(meta, target="sandbox", issue=7)
        self.assertIn("meta target", str(caught.exception))
        self.assertLessEqual(len(str(caught.exception)), MAX_ERROR_TEXT)

    def test_validate_meta_caps_huge_issue(self) -> None:
        # 4300 цифр проходят int(), но не должны раздувать mismatch-сообщение.
        limit = sys.get_int_max_str_digits()
        if limit and limit < 4300:
            self.skipTest("int digit limit below the fuzz finding")
        meta = {
            "target": "sandbox",
            "issue": "9" * 4300,
            "status": "success",
            "base_sha": "a" * 40,
        }
        with self.assertRaises(HarnessError) as caught:
            validate_meta(meta, target="sandbox", issue=7)
        self.assertLessEqual(len(str(caught.exception)), 1000)

    def test_validate_meta_caps_deep_status(self) -> None:
        # str() глубокого status вне guard давал RecursionError.
        nested: object = "x"
        for _ in range(100_000):
            nested = [nested]
        meta = {
            "target": "sandbox",
            "issue": 7,
            "status": nested,
            "base_sha": "a" * 40,
        }
        with self.assertRaises(HarnessError) as caught:
            validate_meta(meta, target="sandbox", issue=7)
        self.assertLessEqual(len(str(caught.exception)), MAX_ERROR_TEXT)

    def test_validate_meta_rejects_deep_base_sha(self) -> None:
        # base_sha уходит в str()/clone_target: 100k вложенности не SHA.
        nested: object = "x"
        for _ in range(100_000):
            nested = [nested]
        meta = {
            "target": "sandbox",
            "issue": 7,
            "status": "success",
            "base_sha": nested,
        }
        with self.assertRaises(HarnessError) as caught:
            validate_meta(meta, target="sandbox", issue=7)
        self.assertIn("invalid base_sha", str(caught.exception))
        self.assertLessEqual(len(str(caught.exception)), MAX_ERROR_TEXT)

    def test_validate_meta_rejects_bool_base_sha(self) -> None:
        # bool проходит isinstance(int): True ушёл бы аргументом в git.
        for raw in (True, False):
            with self.subTest(base_sha=raw):
                meta = {
                    "target": "sandbox",
                    "issue": 7,
                    "status": "success",
                    "base_sha": raw,
                }
                with self.assertRaises(HarnessError) as caught:
                    validate_meta(meta, target="sandbox", issue=7)
                self.assertIn("invalid base_sha", str(caught.exception))

    def test_validate_meta_caps_base_sha_in_utf8_bytes(self) -> None:
        # base_sha уходит компонентом ref: лимит git'а 255 БАЙТ, а не
        # символов. 255 четырёхбайтовых символов (~1KB) проходили cap.
        meta = {
            "target": "sandbox",
            "issue": 7,
            "status": "success",
            "base_sha": "😀" * 255,
        }
        self.assertGreater(len(meta["base_sha"].encode("utf-8")), 255)
        with self.assertRaises(HarnessError) as caught:
            validate_meta(meta, target="sandbox", issue=7)
        self.assertIn("base_sha too long", str(caught.exception))
        self.assertLessEqual(len(str(caught.exception)), MAX_ERROR_TEXT)
        # Валидный ASCII SHA (40 байт) проходит.
        validate_meta({**meta, "base_sha": "a" * 40}, target="sandbox", issue=7)

    def test_validate_meta_rejects_refspec_base_sha(self) -> None:
        # ':' делает аргумент git fetch refspec'ом: локальный ref в clone.
        base = {"target": "sandbox", "issue": 7, "status": "success"}
        for bad in (
            "main:refs/heads/evil",
            "refs/heads/main:refs/heads/evil",
            "main~1",
            "main^{commit}",
            "main..x",
            "main//x",
            "/main",
            "main/",
            ".main",
            "main.lock",
            "майн",
            "main branch",
            "main\x00branch",
        ):
            with self.subTest(base_sha=bad):
                with self.assertRaises(HarnessError) as caught:
                    validate_meta({**base, "base_sha": bad}, target="sandbox", issue=7)
                self.assertIn("invalid base_sha", str(caught.exception))
                self.assertLessEqual(len(str(caught.exception)), MAX_ERROR_TEXT)

    def test_validate_meta_accepts_sha_and_ref_base(self) -> None:
        base = {"target": "sandbox", "issue": 7, "status": "success"}
        for good in (
            "a" * 40,
            "4bb10a8",
            "main",
            "refs/heads/main",
            "origin/main",
            "v1.2.3",
            "A1_b-2",
        ):
            with self.subTest(base_sha=good):
                validate_meta({**base, "base_sha": good}, target="sandbox", issue=7)

    def test_meta_clip_does_not_str_deep_values(self) -> None:
        # str() 100k-вложенности стоит сотни миллисекунд до RecursionError.
        value: object = {"probe": _StrProbe(), "deep": _nested(100_000)}
        _StrProbe.called = False
        self.assertEqual(meta_clip(value), "<unprintable>")
        self.assertFalse(_StrProbe.called)
        _StrProbe.called = False
        self.assertTrue(_too_long(value, 255))
        self.assertFalse(_StrProbe.called)
        # Обычные скаляры не меняются.
        self.assertEqual(meta_clip("boom"), "boom")
        self.assertFalse(_too_long("a" * 40, 255))

    def test_too_deep_boundary_is_inclusive(self) -> None:
        # Глубина ровно limit проходит; limit + 1 отсекается.
        value = _nested(100)
        self.assertFalse(meta_too_deep(value, 100))
        self.assertTrue(meta_too_deep(value, 99))
        # Пустой контейнер на границе: узлов глубже limit нет.
        self.assertFalse(meta_too_deep([], 0))
        self.assertTrue(meta_too_deep([[]], 0))

    def test_too_deep_wide_list_is_constant_memory(self) -> None:
        # Стек узлов держал все 2M сиблингов (сотни MiB пика); итераторы - нет.
        value = [0] * 2_000_000
        tracemalloc.start()
        try:
            self.assertFalse(meta_too_deep(value))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 1_000_000)
        tracemalloc.start()
        try:
            self.assertFalse(_json_too_deep(value))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 1_000_000)

    def test_evidence_helpers_do_not_str_deep_values(self) -> None:
        value: object = {"probe": _StrProbe(), "deep": _nested(100_000)}
        for helper, label in ((_evidence_label, "route"), (_evidence_text, "transcript")):
            with self.subTest(helper=helper.__name__):
                _StrProbe.called = False
                text = helper(value, label)
                self.assertIn("глубокая", text)
                self.assertFalse(_StrProbe.called)
        self.assertEqual(_evidence_label("glm-5.3", "route"), "glm-5.3")
        self.assertEqual(_evidence_text("hello", "transcript"), "hello")

    def test_validate_meta_rejects_garbage_route(self) -> None:
        # route печатается f-string'ом в лог: не-str тип отклоняем до лога.
        for route in ([], {}, 3, _nested(100_000)):
            with self.subTest(kind=type(route).__name__):
                meta = {
                    "target": "sandbox",
                    "issue": 7,
                    "status": "success",
                    "base_sha": "a" * 40,
                    "route": route,
                }
                with self.assertRaises(HarnessError) as caught:
                    validate_meta(meta, target="sandbox", issue=7)
                self.assertIn("invalid route", str(caught.exception))
                self.assertLessEqual(len(str(caught.exception)), MAX_ERROR_TEXT)

    def test_validate_meta_rejects_deep_model(self) -> None:
        # model уходит в f-string pr_body: 100k вложенности не должен давать
        # RecursionError вместо доменной ошибки.
        for model in (3, _nested(100_000)):
            with self.subTest(kind=type(model).__name__):
                meta = {
                    "target": "sandbox",
                    "issue": 7,
                    "status": "success",
                    "base_sha": "a" * 40,
                    "model": model,
                }
                with self.assertRaises(HarnessError) as caught:
                    validate_meta(meta, target="sandbox", issue=7)
                self.assertIn("invalid model", str(caught.exception))
                self.assertLessEqual(len(str(caught.exception)), MAX_ERROR_TEXT)
        # Строковый model и его отсутствие валидны.
        meta = {
            "target": "sandbox",
            "issue": 7,
            "status": "success",
            "base_sha": "a" * 40,
            "model": "glm-5.3-flash-cloudflare",
        }
        validate_meta(meta, target="sandbox", issue=7)
        validate_meta({**meta, "model": None}, target="sandbox", issue=7)

    def test_validate_meta_caps_huge_model_base_sha_route(self) -> None:
        # 10MB строки проходили type-check: base_sha уходил аргументом в git
        # (OSError E2BIG мимо run()), model/route эхались в лог и тело PR.
        huge = "x" * 10_000_000
        for field in ("model", "base_sha", "route"):
            with self.subTest(field=field):
                meta = {
                    "target": "sandbox",
                    "issue": 7,
                    "status": "success",
                    "base_sha": "a" * 40,
                    field: huge,
                }
                with self.assertRaises(HarnessError) as caught:
                    validate_meta(meta, target="sandbox", issue=7)
                self.assertIn(field, str(caught.exception))
                self.assertLessEqual(len(str(caught.exception)), 300)

    def test_agent_evidence_survives_deep_transcript_and_summary(self) -> None:
        # str() глубокого transcript/summary вне guard ронял publish
        # RecursionError'ом (pre-existing).
        artifact = Path(self.tmp.name) / "artifact-evidence"
        artifact.mkdir()
        deep = _nested(100_000)
        parts, sources = agent_evidence_parts(
            {"attempts": [{"kind": "route", "route": "r", "exit": 1, "transcript": deep}]},
            {"summary": deep},
            artifact,
        )
        joined = "\n".join(parts)
        self.assertIn("transcript", joined)
        self.assertIn("summary", joined)
        self.assertLessEqual(len(joined), 1000)
        self.assertEqual(len(sources), 2)
        # Обычные значения проходят без изменений.
        parts, sources = agent_evidence_parts(
            {"attempts": [{"kind": "route", "route": "r", "exit": 0, "transcript": "hello"}]},
            {"summary": "done"},
            artifact,
        )
        self.assertEqual(parts, ["hello", "done"])
        self.assertEqual(len(sources), 2)

    def test_agent_evidence_ignores_non_list_attempts(self) -> None:
        # meta.json внешний: скаляр в attempts иначе даёт TypeError на срезе.
        artifact = Path(self.tmp.name) / "artifact-evidence-nonlist"
        artifact.mkdir()
        for attempts in ("route", 3, {"kind": "route"}, None):
            with self.subTest(attempts=attempts):
                parts, sources = agent_evidence_parts(
                    {"attempts": attempts}, None, artifact
                )
                self.assertEqual(parts, [])
                self.assertEqual(sources, [])

    def test_agent_evidence_survives_huge_int_transcript_and_summary(self) -> None:
        # Повторный фаззинг: int > 4300 цифр → str() бросает ValueError,
        # а ловился только RecursionError.
        limit = sys.get_int_max_str_digits()
        if not limit or limit > 4300:
            self.skipTest("int digit limit does not trigger on 10**4300")
        artifact = Path(self.tmp.name) / "artifact-evidence-int"
        artifact.mkdir()
        huge = 10**4300
        parts, sources = agent_evidence_parts(
            {
                "attempts": [
                    {"kind": "route", "route": huge, "exit": huge, "transcript": huge}
                ]
            },
            {"summary": huge},
            artifact,
        )
        self.assertEqual(len(parts), 2)
        self.assertEqual(len(sources), 2)
        self.assertIn("transcript", parts[0])
        self.assertIn("summary", parts[1])
        for text in parts + sources:
            self.assertLessEqual(len(text), 300)

    def test_agent_evidence_caps_deep_and_huge_route_and_exit(self) -> None:
        # route/exit печатались f-string'ом вне guard: 100k вложенности давал
        # RecursionError, а 10MB строка раздувала строку-источник.
        artifact = Path(self.tmp.name) / "artifact-evidence-route"
        artifact.mkdir()
        for kind, route, exit_code in (
            ("deep", _nested(100_000), _nested(100_000)),
            ("huge", "r" * 10_000_000, "e" * 10_000_000),
        ):
            with self.subTest(kind=kind):
                parts, sources = agent_evidence_parts(
                    {
                        "attempts": [
                            {
                                "kind": "route",
                                "route": route,
                                "exit": exit_code,
                                "transcript": "hello",
                            }
                        ]
                    },
                    None,
                    artifact,
                )
                self.assertEqual(parts, ["hello"])
                self.assertEqual(len(sources), 1)
                self.assertLessEqual(len(sources[0]), 300)
        # Обычные значения не меняются.
        _parts, sources = agent_evidence_parts(
            {"attempts": [{"kind": "route", "route": "r", "exit": 1, "transcript": "hello"}]},
            None,
            artifact,
        )
        self.assertEqual(sources, ["transcript route `r` (exit 1) из meta.json"])

    def test_40000_deep_subagents_meta_is_a_short_harness_error(self) -> None:
        # meta.json пишет агент: 40000-вложенный subagents проходит
        # load_meta+validate_meta, затем json.dumps падал RecursionError,
        # чьё сообщение содержит repr объекта (сотни килобайт).
        raw = (
            '{"target": "sandbox", "issue": 7, "status": "success", '
            '"base_sha": "' + "a" * 40 + '", "subagents": '
            + '{"a": ' * 40_000 + "0" + "}" * 40_000 + "}"
        )
        artifact = Path(self.tmp.name) / "artifact-subagents"
        artifact.mkdir()
        (artifact / "meta.json").write_text(raw, encoding="utf-8")
        try:
            meta = load_meta(artifact)
        except HarnessError:
            self.skipTest("json.loads of 40000 levels is recursive on this Python")
        validate_meta(meta, target="sandbox", issue=7)
        with self.assertRaises(HarnessError) as caught:
            _subagents_env_value(meta["subagents"])
        message = str(caught.exception)
        self.assertIn("nested too deeply", message)
        self.assertLessEqual(len(message), MAX_ERROR_TEXT)

    def test_subagents_env_value_serializes_plain_dict(self) -> None:
        self.assertEqual(_subagents_env_value({"calls": 2}), '{"calls": 2}')
        self.assertEqual(_subagents_env_value("not-a-dict"), "{}")
        self.assertEqual(_subagents_env_value(None), "{}")

    def test_flat_10mb_subagents_is_rejected_before_spawn(self) -> None:
        # Плоский dict проходит depth-guard (глубина 1), но 10MB env-строка
        # в git_env() → OSError E2BIG на spawn. Size-cap не создаёт её вовсе.
        with self.assertRaisesRegex(HarnessError, "too large for the environment"):
            _subagents_env_value({"x": "a" * (10 * 1024 * 1024)})
        # env без невалидного значения спавнится нормально.
        subprocess.run(["true"], env={"PATH": os.environ.get("PATH", "")}, check=True)

    def test_subagents_env_size_cap_boundary(self) -> None:
        # Cap включительный по utf-8 байтам: ровно MAX проходит, +1 байт нет.
        overhead = len('{"k": ""}')
        exact = MAX_SUBAGENTS_ENV_BYTES - overhead
        value = _subagents_env_value({"k": "a" * exact})
        self.assertEqual(len(value.encode("utf-8")), MAX_SUBAGENTS_ENV_BYTES)
        with self.assertRaisesRegex(HarnessError, "too large for the environment"):
            _subagents_env_value({"k": "a" * (exact + 1)})

    def test_subagents_env_rejects_sizes_near_execve_limit(self) -> None:
        # 131000 байт ещё проходят execve, 132000 уже E2BIG; cap 64 KiB
        # отсекает оба до spawn.
        for size in (131_000, 132_000):
            with self.subTest(size=size):
                with self.assertRaisesRegex(
                    HarnessError, "too large for the environment"
                ):
                    _subagents_env_value({"k": "a" * (size - 9)})

    def test_huge_int_subagents_is_a_short_harness_error(self) -> None:
        # json.dumps на int > 4300 цифр бросает ValueError, не HarnessError.
        if not sys.get_int_max_str_digits():
            self.skipTest("int conversion limit disabled on this Python")
        with self.assertRaisesRegex(HarnessError, "too large to serialize") as caught:
            _subagents_env_value({"n": 10**4999})
        self.assertLessEqual(len(str(caught.exception)), MAX_ERROR_TEXT)

    def test_render_prompt(self) -> None:
        text = render_prompt("{{TITLE}}\n{{BODY}}", {"TITLE": "t", "BODY": "b"})
        self.assertEqual(text, "t\nb")

    def test_external_verify_enabled_needs_all_inputs(self) -> None:
        manifest = {"require_external_verify": True}
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(external_verify_enabled(manifest))
        with mock.patch.dict(
            os.environ,
            {"VERIFY_REPO": "o/verify", "VERIFY_TOKEN": "t"},
            clear=True,
        ):
            self.assertTrue(external_verify_enabled(manifest))
            self.assertFalse(external_verify_enabled({"require_external_verify": False}))

    def test_health_heartbeat_refreshes_running_agent(self) -> None:
        api = mock.Mock()
        body = render_progress({"agent": {"state": "running", "detail": "old", "url": "u"}})
        api.issue_comments.return_value = [
            {"id": 7, "body": body, "user": {"login": "free-autonomy-harness-bot[bot]"}}
        ]
        heartbeat(
            api,
            "o/r",
            [{"number": 9, "updated_at": "2026-11-30T15:00:00Z"}],
        )
        updated = api.update_comment.call_args.args[2]
        self.assertIn("агент выполняется", updated)
        self.assertIn("мин", updated)
        self.assertIn("\"url\": \"u\"", updated)

    def test_resume_requeues_failed_as_continue_when_state_unfinished(self) -> None:
        from scripts import resume

        api = mock.Mock()
        api.list_issues.side_effect = lambda repo, labels: (
            [{"number": 9, "labels": [{"name": "harness:failed"}]}]
            if labels == "harness:failed"
            else []
        )
        api.get_issue.return_value = {
            "number": 9,
            "labels": [{"name": "harness:failed"}],
        }
        api.issue_comments.return_value = [
            {
                "user": {"login": "free-autonomy-harness-bot[bot]"},
                "body": state_comment(
                    {"iteration": 2, "finished": False, "plan": ["step"]}
                ),
            }
        ]
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True),
            mock.patch.object(resume, "GitHub", return_value=api),
        ):
            resume.main()
        api.add_labels.assert_called_once_with("o/r", 9, ["harness:continue"])

    def test_resume_clears_pause_and_dry_run(self) -> None:
        from scripts import resume

        api = mock.Mock()
        api.list_issues.return_value = []
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}, clear=True),
            mock.patch.object(resume, "GitHub", return_value=api),
        ):
            resume.main()
        names = [call.args[1] for call in api.set_variable.call_args_list]
        self.assertIn("HARNESS_PAUSED", names)
        self.assertIn("HARNESS_FAILURES", names)
        self.assertIn("HARNESS_DRY_RUN", names)

    def test_previous_run_is_rendered_inside_live_progress(self) -> None:
        previous = {
            "agent": {
                "state": "done",
                "detail": "route=x",
                "url": "https://github.com/o/r/actions/runs/123",
            },
            "patch": {"state": "failed", "detail": "guard failed: allow-deps"},
            "verify": {"state": "pending"},
        }
        snapshot = previous_run_snapshot(previous)
        self.assertNotIn("verify", snapshot)
        body = render_progress(
            {
                **snapshot,
                "agent": {"state": "running", "detail": "current run"},
                "previous_run": snapshot,
            }
        )
        self.assertIn("<details><summary>Предыдущий прогон", body)
        self.assertIn("allow-deps", body)
        self.assertIn("actions/runs/123", body)
        self.assertIn("current run", body)
        self.assertNotIn("журнал прогонов", body)

    def test_wait_for_checks_fails_fast_on_bad_status(self) -> None:
        api = mock.Mock()
        api.list_statuses.return_value = [
            {
                "id": 11,
                "context": "harness/verify",
                "state": "failure",
                "creator": {"login": "free-autonomy-harness-bot[bot]"},
            }
        ]
        api.check_runs.return_value = []
        with mock.patch("publish.pr.time.sleep") as sleep:
            ok, message = wait_for_checks(
                api, "org/repo", "abc", require_native_ci=False
            )
        self.assertFalse(ok)
        self.assertIn("harness/verify", message)
        sleep.assert_not_called()

    def test_wait_for_checks_requires_external_status(self) -> None:
        api = mock.Mock()
        api.list_statuses.return_value = [
            {
                "id": 11,
                "context": "harness/verify",
                "state": "success",
                "creator": {"login": "free-autonomy-harness-bot[bot]"},
            }
        ]
        api.check_runs.return_value = []
        with mock.patch("publish.pr.time.sleep"):
            ok, message = wait_for_checks(
                api,
                "org/repo",
                "abc",
                require_native_ci=False,
                require_external=True,
                timeout=0.01,
            )
        self.assertFalse(ok)
        self.assertIn("external/verify", message)

    def test_wait_for_checks_ignores_stale_external_success(self) -> None:
        """Retry того же SHA: старый external success не должен закрывать merge."""
        api = mock.Mock()
        api.list_statuses.return_value = [
            {
                "id": 11,
                "context": "harness/verify",
                "state": "success",
                "creator": {"login": "free-autonomy-harness-bot[bot]"},
            },
            {
                "id": 12,
                "context": "external/verify",
                "state": "success",
                "created_at": "2026-12-05T11:58:25Z",
                "creator": {"login": "free-autonomy-harness-bot[bot]"},
            },
        ]
        api.check_runs.return_value = []
        with mock.patch("publish.pr.time.sleep"):
            ok, message = wait_for_checks(
                api,
                "org/repo",
                "abc",
                require_native_ci=False,
                require_external=True,
                external_since="2026-12-05T12:00:58Z",
                timeout=0.01,
            )
        self.assertFalse(ok)
        self.assertIn("external/verify", message)

    def test_wait_for_checks_accepts_fresh_external_success(self) -> None:
        api = mock.Mock()
        api.list_statuses.return_value = [
            {
                "id": 11,
                "context": "harness/verify",
                "state": "success",
                "creator": {"login": "free-autonomy-harness-bot[bot]"},
            },
            {
                "id": 12,
                "context": "external/verify",
                "state": "success",
                "created_at": "2026-12-05T12:01:37Z",
                "creator": {"login": "free-autonomy-harness-bot[bot]"},
            },
        ]
        api.check_runs.return_value = []
        ok, message = wait_for_checks(
            api,
            "org/repo",
            "abc",
            require_native_ci=False,
            require_external=True,
            external_since="2026-12-05T12:00:58Z",
        )
        self.assertTrue(ok, message)

    def test_find_open_pr_reuses_same_head_and_base(self) -> None:
        api = mock.Mock()
        api.list_pulls.return_value = [
            {
                "number": 1,
                "head": {"ref": "harness/issue-2-999", "repo": {"full_name": "org/harness-sandbox"}},
                "base": {"ref": "main"},
            },
            {
                "number": 7,
                "head": {"ref": "harness/issue-1-123", "repo": {"full_name": "org/harness-sandbox"}},
                "base": {"ref": "main"},
            },
        ]
        pr = find_open_pr(
            api, "org/harness-sandbox", head="harness/issue-1-123", base="main"
        )
        self.assertIsNotNone(pr)
        self.assertEqual(pr["number"], 7)
        api.list_pulls.assert_called_once_with(
            "org/harness-sandbox", state="open", base="main"
        )

    def test_state_marker_roundtrip(self) -> None:
        state = {"iteration": 2, "finished": False, "plan": ["a", "b"]}
        parsed = parse_state_comment(state_comment(state))
        self.assertEqual(parsed, state)
        self.assertIsNone(parse_state_comment("обычный комментарий"))

    def test_validate_meta_accepts_partial_with_files(self) -> None:
        meta = {
            "target": "sandbox",
            "issue": 13,
            "status": "partial",
            "base_sha": "a" * 40,
            "files": ["api/chat.ts"],
        }
        validate_meta(meta, target="sandbox", issue=13)

    def test_validate_meta_rejects_partial_without_files(self) -> None:
        meta = {
            "target": "sandbox",
            "issue": 13,
            "status": "partial",
            "base_sha": "a" * 40,
        }
        with self.assertRaises(HarnessError):
            validate_meta(meta, target="sandbox", issue=13)

    def test_validate_meta_still_rejects_failed(self) -> None:
        meta = {
            "target": "sandbox",
            "issue": 13,
            "status": "failed",
            "base_sha": "a" * 40,
        }
        with self.assertRaises(HarnessError):
            validate_meta(meta, target="sandbox", issue=13)

    def test_pr_body_marks_partial_result(self) -> None:
        body = pr_body(
            issue_repo="org/fah-core",
            issue=13,
            target="sandbox",
            route="mistral-large-4-nvidia",
            model="mistralai/mistral-large-4-1t-a52b",
            attempts=2,
            base_sha="a" * 40,
            head="b" * 40,
            partial=True,
        )
        self.assertIn("partial", body)
        self.assertIn("не мержится автоматически", body)
        plain = pr_body(
            issue_repo="org/fah-core",
            issue=13,
            target="sandbox",
            route="r",
            model="m",
            attempts=1,
            base_sha="a" * 40,
        )
        self.assertNotIn("partial", plain)

    def test_progress_render_shows_current_stage(self) -> None:
        text = render_progress(
            {
                "queued": {"state": "done"},
                "dispatch": {"state": "done"},
                "agent": {"state": "running", "detail": "route=nemotron"},
            }
        )
        self.assertIn(PROGRESS_MARKER, text)
        self.assertIn("Агент и модель", text)
        self.assertIn("route=nemotron", text)
        self.assertIn("Pull request", text)

    def test_post_state_upserts_and_shows_plan(self) -> None:
        core = mock.Mock()
        core.get_issue.return_value = {"number": 3, "labels": []}
        core.issue_comments.return_value = []
        state = {"iteration": 1, "finished": True, "plan": ["a", "b"], "pr": "old"}
        post_state(core, "org/fah-core", 3, state, 2, pr_url="new")

        args, _ = core.comment.call_args
        self.assertEqual(args[:2], ("org/fah-core", 3))
        body = args[2]
        self.assertIn("1. a", body)
        self.assertIn("2. b", body)
        posted = parse_state_comment(body)
        self.assertEqual(posted["iteration"], 2)
        self.assertTrue(posted["finished"])
        self.assertEqual(posted["verify"], "ok")
        self.assertEqual(posted["pr"], "new")

        # Повторный вызов обновляет тот же комментарий, а не создаёт новый.
        core.issue_comments.return_value = [
            {
                "id": 55,
                "user": {"login": "free-autonomy-harness-bot[bot]"},
                "body": body,
            }
        ]
        post_state(core, "org/fah-core", 3, state, 2, pr_url="new")
        core.update_comment.assert_called_once()
        self.assertEqual(core.comment.call_count, 1)

    def test_post_state_survives_json_limits_in_env(self) -> None:
        # HARNESS_SUBAGENTS — внешний env: битый JSON не должен ронять state.
        core = mock.Mock()
        core.get_issue.return_value = {"number": 3, "labels": []}
        core.issue_comments.return_value = []
        payloads = ['{"a": ' * 100000 + "1" + "}" * 100000]
        if sys.get_int_max_str_digits():
            payloads.append('{"n": ' + "9" * 5000 + "}")
        for raw in payloads:
            with self.subTest(size=len(raw)):
                with mock.patch.dict(os.environ, {"HARNESS_SUBAGENTS": raw}):
                    post_state(core, "org/fah-core", 3, {}, 1)
                body = core.comment.call_args.args[2]
                self.assertNotIn("99999", body)

    def test_state_depth_guard_boundary(self) -> None:
        # Cap включительный: ровно MAX_STATE_DEPTH уровней проходят, +1 — нет.
        _check_state_depth(_nested(MAX_STATE_DEPTH))
        with self.assertRaisesRegex(HarnessError, "nested too deeply"):
            _check_state_depth(_nested(MAX_STATE_DEPTH + 1))

    def test_state_depth_guard_rejects_40000_levels(self) -> None:
        # json.dumps(indent=2) на такой глубине квадратичен: 3.2 GB вывода.
        with self.assertRaisesRegex(HarnessError, "nested too deeply"):
            _check_state_depth({"subagents": _nested(40_000)})

    def test_post_state_skips_too_deep_subagents_env(self) -> None:
        # HARNESS_SUBAGENTS внешний: парсится json.loads, но дамп state должен
        # быть отсечён guard'ом, а не упасть RecursionError/MemoryError.
        core = mock.Mock()
        core.get_issue.return_value = {"number": 3, "labels": []}
        core.issue_comments.return_value = []
        raw = json.dumps(_nested(200))
        with mock.patch.dict(os.environ, {"HARNESS_SUBAGENTS": raw}), \
                mock.patch("publish.run.upsert_state") as upsert, \
                mock.patch("publish.run.log") as log:
            post_state(core, "org/fah-core", 3, {}, 1)
        upsert.assert_not_called()
        core.comment.assert_not_called()
        self.assertTrue(
            any("nested too deeply" in str(call.args[0]) for call in log.call_args_list)
        )

    def test_40000_deep_subagents_env_is_a_harness_error(self) -> None:
        # На Python 3.14 json.loads итеративен и разбирает 40000 уровней;
        # именно после этого старый код уходил в дамп на 3.2 GB.
        raw = '{"a": ' * 40_000 + "0" + "}" * 40_000
        try:
            parsed = json.loads(raw)
        except RecursionError:
            self.skipTest("json.loads of 40000 levels is recursive on this Python")
        with self.assertRaisesRegex(HarnessError, "nested too deeply"):
            _check_state_depth({"subagents": parsed})

        core = mock.Mock()
        core.get_issue.return_value = {"number": 3, "labels": []}
        core.issue_comments.return_value = []
        with mock.patch.dict(os.environ, {"HARNESS_SUBAGENTS": raw}), \
                mock.patch("publish.run.upsert_state") as upsert:
            post_state(core, "org/fah-core", 3, {}, 1)
        upsert.assert_not_called()
        core.comment.assert_not_called()

    def test_has_staged_changes(self) -> None:
        self.assertFalse(has_staged_changes(self.repo))
        (self.repo / "NEW.md").write_text("new\n", encoding="utf-8")
        git(self.repo, "add", "NEW.md")
        self.assertTrue(has_staged_changes(self.repo))

    def test_take_state_removes_file_from_patch(self) -> None:
        (self.repo / "README.md").write_text("changed\n", encoding="utf-8")
        (self.repo / "harness-state.json").write_text(
            '{"iteration": 1, "finished": false, "plan": ["a"]}\n', encoding="utf-8"
        )
        git(self.repo, "add", "-A")
        diff = git(self.repo, "diff", "--cached", "--binary").stdout
        git(self.repo, "reset", "--hard", "HEAD")
        patch = Path(self.tmp.name) / "with-state.diff"
        patch.write_text(diff, encoding="utf-8")

        apply_patch(self.repo, patch)
        state = take_state(self.repo)
        self.assertIsNotNone(state)
        self.assertEqual(state["iteration"], 1)
        self.assertFalse((self.repo / "harness-state.json").exists())
        status = git(self.repo, "status", "--porcelain").stdout
        self.assertIn("README.md", status)
        self.assertNotIn("harness-state.json", status)

    def test_take_state_rejects_invalid_and_deep_json(self) -> None:
        # read_json не ловил ValueError (битый JSON, int > 4300 цифр) и
        # RecursionError (глубокая вложенность): take_state обязан отдать
        # доменную ошибку, а не сырое исключение.
        path = self.repo / "harness-state.json"
        for raw in ("{broken", "[" * 100_000 + "]" * 100_000):
            with self.subTest(size=len(raw)):
                path.write_text(raw, encoding="utf-8")
                with self.assertRaises(HarnessError) as caught:
                    take_state(self.repo)
                self.assertIn("invalid harness-state.json", str(caught.exception))
                self.assertTrue(path.exists())

    def test_take_state_rejects_symlink(self) -> None:
        # Патч агента мог подменить harness-state.json симлинком на внешний
        # файл: take_state обязан отказать fail-closed и не читать цель.
        outside = Path(self.tmp.name) / "outside-secret.json"
        outside.write_text('{"iteration": 99, "finished": true}\n', encoding="utf-8")
        link = self.repo / "harness-state.json"
        link.symlink_to(outside)
        with self.assertRaises(HarnessError) as caught:
            take_state(self.repo)
        self.assertIn("symlink", str(caught.exception))
        self.assertTrue(link.is_symlink())
        self.assertEqual(
            outside.read_text(encoding="utf-8"),
            '{"iteration": 99, "finished": true}\n',
        )

    def test_take_state_rejects_broken_symlink(self) -> None:
        link = self.repo / "harness-state.json"
        link.symlink_to(Path(self.tmp.name) / "missing-target.json")
        with self.assertRaises(HarnessError) as caught:
            take_state(self.repo)
        self.assertIn("symlink", str(caught.exception))
        self.assertTrue(link.is_symlink())

    def test_take_state_wraps_oserror(self) -> None:
        # exists() успел, а read_json упал OSError: доменная ошибка, не трейсбек.
        path = self.repo / "harness-state.json"
        path.write_text("{}", encoding="utf-8")
        with mock.patch("publish.apply.read_json", side_effect=OSError("boom")):
            with self.assertRaises(HarnessError) as caught:
                take_state(self.repo)
        self.assertIn("invalid harness-state.json", str(caught.exception))
        self.assertTrue(path.exists())

    def test_artifact_state_missing_returns_none(self) -> None:
        artifact = Path(self.tmp.name) / "artifact-empty"
        artifact.mkdir()
        self.assertIsNone(load_artifact_state(artifact))

    def test_artifact_state_reads_root_regular_file(self) -> None:
        artifact = Path(self.tmp.name) / "artifact-ok"
        artifact.mkdir()
        (artifact / "harness-state.json").write_text(
            '{"iteration": 1, "finished": true, "plan": ["a"]}\n', encoding="utf-8"
        )
        state = load_artifact_state(artifact)
        self.assertEqual(state, {"iteration": 1, "finished": True, "plan": ["a"]})

    def test_artifact_state_rejects_invalid_json_and_non_dict(self) -> None:
        artifact = Path(self.tmp.name) / "artifact-bad"
        artifact.mkdir()
        path = artifact / "harness-state.json"
        bad = [
            "{broken",
            "[]",
            '"text"',
            "null",
            '{"a": ' * 100000 + "1" + "}" * 100000,
        ]
        if sys.get_int_max_str_digits():
            bad.append('{"n": ' + "9" * 5000 + "}")
        for raw in bad:
            with self.subTest(size=len(raw)):
                path.write_text(raw, encoding="utf-8")
                with self.assertRaises(HarnessError) as caught:
                    load_artifact_state(artifact)
                self.assertIn("harness-state.json", str(caught.exception))

    def test_artifact_state_rejects_symlink(self) -> None:
        artifact = Path(self.tmp.name) / "artifact-link"
        artifact.mkdir()
        outside = Path(self.tmp.name) / "outside-state.json"
        outside.write_text('{"finished": true}', encoding="utf-8")
        (artifact / "harness-state.json").symlink_to(outside)
        with self.assertRaises(HarnessError) as caught:
            load_artifact_state(artifact)
        self.assertIn("symlink", str(caught.exception))
        # Цель симлинка не прочитана/не изменена.
        self.assertEqual(outside.read_text(encoding="utf-8"), '{"finished": true}')
        # Битый симлинк тоже отклоняется, а не трактуется как «файла нет».
        link = artifact / "harness-state.json"
        link.unlink()
        link.symlink_to(Path(self.tmp.name) / "missing-state.json")
        with self.assertRaises(HarnessError) as caught:
            load_artifact_state(artifact)
        self.assertIn("symlink", str(caught.exception))

    def test_artifact_state_toctou_symlink_rejected_by_o_nofollow(self) -> None:
        # Гонка подмены после lstat: без O_NOFOLLOW open прочитал бы victim.
        artifact = Path(self.tmp.name) / "artifact-toctou"
        artifact.mkdir()
        outside = Path(self.tmp.name) / "victim-state.json"
        outside.write_text('{"finished": true}', encoding="utf-8")
        (artifact / "harness-state.json").symlink_to(outside)
        real_lstat = Path.lstat

        def fake_lstat(self_path: Path, *args: object, **kwargs: object):
            result = real_lstat(self_path, *args, **kwargs)
            if self_path.name == "harness-state.json":
                # Показать обычный файл, хотя на диске симлинк.
                return os.stat_result(
                    (0o100644, result.st_ino, result.st_dev, result.st_nlink,
                     result.st_uid, result.st_gid, result.st_size,
                     result.st_atime, result.st_mtime, result.st_ctime)
                )
            return result

        with mock.patch.object(Path, "lstat", fake_lstat):
            with self.assertRaises(HarnessError) as caught:
                load_artifact_state(artifact)
        self.assertIn("symlink", str(caught.exception))

    @unittest.skipUnless(sys.platform.startswith("linux"), "dir lstat semantics")
    def test_artifact_state_rejects_non_regular_file(self) -> None:
        artifact = Path(self.tmp.name) / "artifact-dir"
        artifact.mkdir()
        (artifact / "harness-state.json").mkdir()
        with self.assertRaises(HarnessError) as caught:
            load_artifact_state(artifact)
        self.assertIn("regular file", str(caught.exception))

    def test_artifact_state_oversized_is_harness_error(self) -> None:
        from publish import prepare

        artifact = Path(self.tmp.name) / "artifact-big"
        artifact.mkdir()
        path = artifact / "harness-state.json"
        path.write_text('{"finished": true}', encoding="utf-8")
        with mock.patch.object(prepare, "MAX_STATE_BYTES", 8):
            with self.assertRaises(HarnessError) as caught:
                prepare.load_artifact_state(artifact)
        self.assertIn("too large", str(caught.exception))

    def test_find_open_pr_ignores_other_base(self) -> None:
        api = mock.Mock()
        api.list_pulls.return_value = [
            {"number": 3, "head": {"ref": "harness/issue-1-123"}, "base": {"ref": "dev"}},
        ]
        self.assertIsNone(
            find_open_pr(api, "org/repo", head="harness/issue-1-123", base="main")
        )


if __name__ == "__main__":
    unittest.main()


class DryRunLabelsTest(unittest.TestCase):
    """Dry-run publish: PR создан — terminal-failed больше не описывает задачу.

    Живой факт 2026-12-07: issues 18–23 после повторного publish остались
    с harness:failed рядом с harness:dry-run.
    """

    def test_dry_run_labels_add_dry_run_remove_active_and_failed(self) -> None:
        calls: list[tuple[str, int, str]] = []

        class FakeCore:
            def get_issue(self, repo: str, number: int) -> dict:
                return {"number": number, "labels": []}

            def add_labels(self, repo: str, number: int, names: list[str]) -> None:
                for name in names:
                    calls.append(("add", number, name))

            def remove_label(self, repo: str, number: int, name: str) -> None:
                calls.append(("remove", number, name))

        from publish.run import apply_dry_run_labels

        apply_dry_run_labels(FakeCore(), "o/core", 18)
        self.assertIn(("add", 18, "harness:dry-run"), calls)
        self.assertIn(("remove", 18, "harness:active"), calls)
        self.assertIn(("remove", 18, "harness:failed"), calls)
