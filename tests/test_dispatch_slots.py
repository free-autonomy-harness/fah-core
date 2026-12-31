"""P5.1: N слотов ключей в dispatch.

Контракт:
- ёмкость = Σ лимитов живых ключей активного маршрута: при живом SubQ-ключе
  только SubQ-слоты (слот уходит в work как key_slot), иначе NVIDIA-слоты;
  HARNESS_KEY_SLOTS (по умолчанию 1) остаётся fallback-коридором без ключей;
  один active = один занятый слот; занятость SubQ считается ПО КЛЮЧАМ;
- за один запуск dispatch поднимает не больше свободных слотов;
- SubQ-слот канонический: блок индекса i = (i-1)*limit+1..i*limit; issue
  выбирает из ЖИВЫХ канонических номеров ((issue-1) % len); work-side
  formula pending fah-work#70; пустой ключ блока не подменяется чужим;
- NVIDIA-слот issue = issue % N (0 → N), тот же, что в work/scripts/key_slots.py;
- watchdog снимает застрявшие active пачкой (все слоты, не только первый).
"""
from __future__ import annotations

import io
import json
import os
import sys
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import dispatch, slot_lease  # noqa: E402
from scripts.common import PROGRESS_MARKER  # noqa: E402


def make_issue(
    number: int,
    labels: list[str],
    *,
    association: str = "OWNER",
    state: str = "open",
) -> dict:
    return {
        "number": number,
        "title": f"[sandbox] задача {number}",
        "created_at": f"2026-12-{number:02d}T09:00:00Z",
        "updated_at": "2026-12-09T09:00:00Z",
        "author_association": association,
        "user": {"login": "alice"},
        "labels": [{"name": name} for name in labels],
        "state": state,
    }


def marked(marker: str, payload: dict) -> str:
    return f"text\n\n{marker}\n```json\n{json.dumps(payload)}\n```\n"


def dispatched_subq_keys(out: str) -> list[str]:
    """Имена SubQ-ключей из строк «dispatched ... slot=subq:<name>»."""
    keys: list[str] = []
    for line in out.splitlines():
        marker = "slot=subq:"
        if marker in line:
            keys.append(line.split(marker, 1)[1].split()[0])
    return keys


class KeySlotUnitTest(unittest.TestCase):
    def test_slot_formula_matches_work_key_slots(self) -> None:
        self.assertEqual([dispatch.key_slot(i, 3) for i in range(1, 8)], [1, 2, 3, 1, 2, 3, 1])
        self.assertEqual(dispatch.key_slot(6, 3), 3)
        self.assertEqual(dispatch.key_slot(10, 1), 1)

    def test_limit_defaults_to_one(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(dispatch.key_slots_limit(), 1)

    def test_limit_parses_and_clamps(self) -> None:
        with mock.patch.dict(os.environ, {"HARNESS_KEY_SLOTS": "4"}, clear=True):
            self.assertEqual(dispatch.key_slots_limit(), 4)
        with mock.patch.dict(os.environ, {"HARNESS_KEY_SLOTS": "0"}, clear=True):
            self.assertEqual(dispatch.key_slots_limit(), 1)
        with mock.patch.dict(os.environ, {"HARNESS_KEY_SLOTS": "мусор"}, clear=True):
            self.assertEqual(dispatch.key_slots_limit(), 1)


class KeyCapacityUnitTest(unittest.TestCase):
    """Владелец 2026-12-19: capacity = Σ лимитов ЖИВЫХ ключей, лимит на ключ."""

    def test_one_nvidia_key_gives_one_slot(self) -> None:
        env = {"NVIDIA_API_KEY": "test-key"}
        config = {"providers": {"nvidia": {"limit": 1}}}
        self.assertEqual(
            dispatch.dispatch_slot_capacity(env=env, config=config), 1
        )

    def test_one_subq_key_gives_five_slots_from_repo_config(self) -> None:
        # Владелец 31.12: providers.subq удалён из shipped-конфига целиком.
        # Без декларации и без env-лимита провайдер fail-closed: 0 слотов.
        self.assertEqual(
            dispatch.dispatch_slot_capacity(env={"SUBQ_API_KEY": "test-key"}), 0
        )

    def test_repo_config_declares_provider_limits(self) -> None:
        config = dispatch._load_fah_config()
        self.assertEqual(config["providers"]["nvidia"]["limit"], 5)
        self.assertNotIn("subq", config["providers"])

    def test_limit_changes_from_env_without_code_changes(self) -> None:
        env = {"SUBQ_API_KEY": "test-key", "HARNESS_KEY_LIMIT_SUBQ": "7"}
        self.assertEqual(dispatch.dispatch_slot_capacity(env=env), 7)

    def test_limit_from_config_without_env(self) -> None:
        env = {"SUBQ_API_KEY": "test-key"}
        config = {"providers": {"subq": {"limit": 3}}}
        self.assertEqual(
            dispatch.dispatch_slot_capacity(env=env, config=config), 3
        )

    def test_env_limit_overrides_config(self) -> None:
        env = {"SUBQ_API_KEY": "test-key", "HARNESS_KEY_LIMIT_SUBQ": "2"}
        config = {"providers": {"subq": {"limit": 5}}}
        self.assertEqual(
            dispatch.dispatch_slot_capacity(env=env, config=config), 2
        )

    def test_garbage_env_limit_falls_back_to_config_with_log(self) -> None:
        env = {"SUBQ_API_KEY": "test-key", "HARNESS_KEY_LIMIT_SUBQ": "мусор"}
        config = {"providers": {"subq": {"limit": 5}}}
        out = io.StringIO()
        with redirect_stdout(out):
            capacity = dispatch.dispatch_slot_capacity(env=env, config=config)
        self.assertEqual(capacity, 5)
        self.assertIn("HARNESS_KEY_LIMIT_SUBQ", out.getvalue())

    def test_garbage_limit_without_config_is_fail_closed(self) -> None:
        env = {"SUBQ_API_KEY": "test-key", "HARNESS_KEY_LIMIT_SUBQ": "мусор"}
        self.assertEqual(dispatch.dispatch_slot_capacity(env=env, config={}), 0)

    def test_pending_and_active_do_not_inflate_capacity(self) -> None:
        # Лимит на ключ священен: ни очередь, ни active не входят в capacity
        # (раньше было max(HARNESS_KEY_SLOTS, pending)); free = capacity -
        # active считается в main.
        env = {"SUBQ_API_KEY": "test-key"}
        self.assertEqual(
            dispatch.dispatch_slot_capacity(
                env=env, config={"providers": {"subq": {"limit": 5}}}
            ),
            5,
        )

    def test_numbered_nvidia_keys_add_slots(self) -> None:
        # Q1 = base + нечётные (providers.nvidia.queue: issue).
        env = {"NVIDIA_API_KEY": "a", "NVIDIA_API_KEY_3": "b"}
        config = {"providers": {"nvidia": {"limit": 1}}}
        self.assertEqual(
            dispatch.dispatch_slot_capacity(env=env, config=config), 2
        )

    def test_even_q2_nvidia_keys_do_not_count_as_q1_slots(self) -> None:
        # A-37: чётные ключи принадлежат Q2 (service) и не расширяют Q1-ёмкость.
        q1_env = {
            "NVIDIA_API_KEY": "secret-base",
            "NVIDIA_API_KEY_2": "secret-q2-2",
            "NVIDIA_API_KEY_3": "k3",
            "NVIDIA_API_KEY_4": "secret-q2-4",
        }
        config = {"providers": {"nvidia": {"limit": 5, "queue": "issue"}}}
        out = io.StringIO()
        with redirect_stdout(out):
            names = dispatch.nvidia_key_names(q1_env, config)
            indices = dispatch.nvidia_key_indices(q1_env, config)
            capacity = dispatch.dispatch_slot_capacity(env=q1_env, config=config)
        self.assertEqual(names, ["NVIDIA_API_KEY", "NVIDIA_API_KEY_3"])
        self.assertEqual(indices, [1, 3])
        self.assertEqual(capacity, 2)
        self.assertIn("Q2", out.getvalue())
        for secret in ("secret-base", "secret-q2-2", "secret-q2-4"):
            self.assertNotIn(secret, out.getvalue())

        # Только Q2-ключи → живых Q1-ключей нет, остаётся HARNESS_KEY_SLOTS fallback.
        q2_only = {"NVIDIA_API_KEY_2": "b", "NVIDIA_API_KEY_4": "d"}
        self.assertEqual(dispatch.nvidia_key_names(q2_only, config), [])
        self.assertEqual(
            dispatch.dispatch_slot_capacity(env=q2_only, config=config), 1
        )
        self.assertEqual(
            dispatch.dispatch_slot_capacity(
                env={**q2_only, "HARNESS_KEY_SLOTS": "3"}, config=config
            ),
            3,
        )

    def test_nvidia_queue_from_config_drives_key_filter(self) -> None:
        # Источник очереди — fah.config.yml providers.nvidia.queue.
        env = {
            "NVIDIA_API_KEY": "base",
            "NVIDIA_API_KEY_1": "k1",
            "NVIDIA_API_KEY_2": "k2",
            "NVIDIA_API_KEY_3": "k3",
            "NVIDIA_API_KEY_4": "k4",
        }
        issue_cfg = {"providers": {"nvidia": {"limit": 5, "queue": "issue"}}}
        service_cfg = {"providers": {"nvidia": {"limit": 5, "queue": "service"}}}
        self.assertEqual(
            dispatch.nvidia_key_names(env, issue_cfg),
            ["NVIDIA_API_KEY", "NVIDIA_API_KEY_1", "NVIDIA_API_KEY_3"],
        )
        self.assertEqual(
            dispatch.nvidia_key_names(env, service_cfg),
            ["NVIDIA_API_KEY_2", "NVIDIA_API_KEY_4"],
        )
        self.assertEqual(
            dispatch.dispatch_slot_capacity(env=env, config=service_cfg), 2
        )
        # Невалидная очередь — fail-closed: ни один ключ не считается слотом.
        bad_cfg = {"providers": {"nvidia": {"limit": 5, "queue": "chat"}}}
        self.assertEqual(dispatch.nvidia_key_names(env, bad_cfg), [])
        self.assertEqual(dispatch.dispatch_slot_capacity(env=env, config=bad_cfg), 1)

    def test_empty_and_null_queue_semantics(self) -> None:
        # Gate-ревью #436 N4/ниты: None (отсутствует/null) → прежний Q1;
        # явно пустая строка "" — fail-closed None (не угадываем «не задан»).
        env = {
            "NVIDIA_API_KEY": "base",
            "NVIDIA_API_KEY_1": "k1",
            "NVIDIA_API_KEY_2": "k2",
        }
        no_queue = {"providers": {"nvidia": {"limit": 5}}}
        null_queue = {"providers": {"nvidia": {"limit": 5, "queue": None}}}
        empty_queue = {"providers": {"nvidia": {"limit": 5, "queue": ""}}}
        self.assertEqual(dispatch.nvidia_key_queue(no_queue), "issue")
        self.assertEqual(dispatch.nvidia_key_queue(null_queue), "issue")
        self.assertEqual(dispatch.nvidia_key_queue(empty_queue), None)
        self.assertEqual(
            dispatch.nvidia_key_names(env, no_queue),
            ["NVIDIA_API_KEY", "NVIDIA_API_KEY_1"],
        )
        self.assertEqual(
            dispatch.nvidia_key_names(env, null_queue),
            ["NVIDIA_API_KEY", "NVIDIA_API_KEY_1"],
        )
        self.assertEqual(dispatch.nvidia_key_names(env, empty_queue), [])
        # Явно пустая очередь — fail-closed: ключи не считаются слотами
        # (ёмкость откатывается на коридор HARNESS_KEY_SLOTS).
        self.assertEqual(
            dispatch.dispatch_slot_capacity(env=env, config=empty_queue), 1
        )

    def test_service_queue_logs_q1_keys_excluded_from_q2_capacity(self) -> None:
        # Gate-ревью #436 N1: зеркальный лог — при queue=service base и
        # нечётные Q1-ключи не входят в Q2-ёмкость; логируются только имена.
        env = {
            "NVIDIA_API_KEY": "secret-base",
            "NVIDIA_API_KEY_2": "k2",
            "NVIDIA_API_KEY_3": "secret-q1-3",
            "NVIDIA_API_KEY_4": "k4",
        }
        config = {"providers": {"nvidia": {"limit": 5, "queue": "service"}}}
        out = io.StringIO()
        with redirect_stdout(out):
            capacity = dispatch.dispatch_slot_capacity(env=env, config=config)
        # Живые Q2-ключи _2 и _4 → 2 слота; base/_3 (Q1) в ёмкость не входят.
        self.assertEqual(capacity, 2)
        self.assertIn("Q1", out.getvalue())
        self.assertIn("NVIDIA_API_KEY_3", out.getvalue())
        # Базовый ключ жив, но имя в лог может не попасть только если он
        # пуст; здесь он жив → тоже логируется (base = Q1-ключ).
        self.assertIn("NVIDIA_API_KEY", out.getvalue())
        for secret in ("secret-base", "secret-q1-3", "k2", "k4"):
            self.assertNotIn(secret, out.getvalue())

        # Живых Q1-ключей нет (только чётные) → зеркального лога нет.
        out2 = io.StringIO()
        with redirect_stdout(out2):
            dispatch.dispatch_slot_capacity(
                env={"NVIDIA_API_KEY_2": "a", "NVIDIA_API_KEY_4": "b"},
                config=config,
            )
        self.assertNotIn("Q1-ключи", out2.getvalue())

    def test_nvidia_slot_indices_use_real_key_names(self) -> None:
        # Meta-review #1: слот указывает на РЕАЛЬНОЕ env-имя живого ключа.
        # Разреженный Q1-индекс: жив только _15 (раньше слот 1 → несуществующий _1).
        self.assertEqual(
            dispatch.nvidia_key_indices(
                {"NVIDIA_API_KEY_15": "k"}
            ),
            [15],
        )
        # Дыра в нумерации: _1 и _3 без _2.
        self.assertEqual(
            dispatch.nvidia_key_indices(
                {"NVIDIA_API_KEY_1": "a", "NVIDIA_API_KEY_3": "c"}
            ),
            [1, 3],
        )
        # Базовое имя и _1 резолвятся в один секрет (work предпочитает _1) —
        # без дедупликации один ключ получил бы двойную ёмкость.
        self.assertEqual(
            dispatch.nvidia_key_indices(
                {"NVIDIA_API_KEY": "base", "NVIDIA_API_KEY_1": "one"}
            ),
            [1],
        )
        # Базовое имя без нумерованных — индекс 1 (work fallback на base).
        self.assertEqual(
            dispatch.nvidia_key_indices({"NVIDIA_API_KEY": "base"}),
            [1],
        )

    def test_nvidia_limit_gt_one_does_not_duplicate_key_groups(self) -> None:
        # Meta-review round 3: concurrency-группа work при переданном key_slot
        # — work-agent-slot-K (fah-work/.github/workflows/agent.yml:89),
        # поэтому дубли key_slot отменили бы часть прогонов. NVIDIA-лимит >1
        # параллельных слотов не даёт: mapping без дублей имён.
        env = {"NVIDIA_API_KEY_3": "a", "NVIDIA_API_KEY_5": "b"}
        config = {"providers": {"nvidia": {"limit": 2, "queue": "issue"}}}
        self.assertEqual(dispatch.nvidia_key_indices(env, config), [3, 5])
        out = io.StringIO()
        with redirect_stdout(out):
            capacity = dispatch.dispatch_slot_capacity(env=env, config=config)
        self.assertEqual(capacity, 2)
        self.assertIn("concurrency-группа", out.getvalue())

    def test_nvidia_slot_indices_corridor_without_keys(self) -> None:
        # Без живых ключей — прежний коридор: слот = номер 1..HARNESS_KEY_SLOTS.
        self.assertEqual(
            dispatch.nvidia_key_indices({}), [1]
        )
        self.assertEqual(
            dispatch.nvidia_key_indices({"HARNESS_KEY_SLOTS": "3"}), [1, 2, 3]
        )

    def test_base_key_only_uses_harness_key_slots(self) -> None:
        # Meta-review round 4: при живом только базовом ключе capacity не
        # должна деградировать до 1 — прежний коридор HARNESS_KEY_SLOTS.
        # work для отсутствующих NVIDIA_API_KEY_<N> падает обратно на
        # базовый ключ, группы work-agent-slot-1..N разные.
        env = {"NVIDIA_API_KEY": "base", "HARNESS_KEY_SLOTS": "3"}
        self.assertEqual(dispatch.nvidia_key_indices(env), [1, 2, 3])
        self.assertEqual(dispatch.dispatch_slot_capacity(env=env), 3)

    def test_base_and_numbered_key_capacity_from_live_keys(self) -> None:
        # Больше одного живого ключа → по слоту на ключ; коридор не
        # применяется (иначе слот указывал бы на чужой/несуществующий ключ).
        env = {
            "NVIDIA_API_KEY": "base",
            "NVIDIA_API_KEY_3": "b",
            "HARNESS_KEY_SLOTS": "9",
        }
        self.assertEqual(dispatch.nvidia_key_indices(env), [1, 3])
        self.assertEqual(dispatch.dispatch_slot_capacity(env=env), 2)

    def test_without_keys_capacity_is_fixed_corridor(self) -> None:
        self.assertEqual(dispatch.dispatch_slot_capacity(env={}), 1)
        self.assertEqual(
            dispatch.dispatch_slot_capacity(env={"HARNESS_KEY_SLOTS": "3"}), 3
        )
        # Без ключей active/pending не расширяют фиксированный коридор.
        self.assertEqual(
            dispatch.dispatch_slot_capacity(env={"HARNESS_KEY_SLOTS": "3"}),
            3,
        )

    def test_empty_subq_key_disables_dynamic_mode(self) -> None:
        self.assertFalse(dispatch.subq_route_active({}))
        self.assertFalse(dispatch.subq_route_active({"SUBQ_API_KEY": "   "}))
        self.assertTrue(dispatch.subq_route_active({"SUBQ_API_KEY": "test-key"}))
        self.assertEqual(
            dispatch.dispatch_slot_capacity(env={"SUBQ_API_KEY": "  "}), 1
        )

    def test_all_subq_keys_dead_logs_explicit_degradation(self) -> None:
        # env-имя есть, значение пустое = секрет недоступен/ключ отказал.
        out = io.StringIO()
        with redirect_stdout(out):
            capacity = dispatch.dispatch_slot_capacity(env={"SUBQ_API_KEY": ""})
        self.assertEqual(capacity, 1)
        self.assertIn("деградация", out.getvalue())
        self.assertIn("HARNESS_KEY_SLOTS", out.getvalue())

    def test_subq_dead_but_nvidia_live_logs_nvidia_degradation(self) -> None:
        # Meta-review #1: переход на NVIDIA при живом NVIDIA-ключе тоже
        # должен быть явным в логе, а не молчать до полного отсутствия ключей.
        out = io.StringIO()
        with redirect_stdout(out):
            capacity = dispatch.dispatch_slot_capacity(env={"SUBQ_API_KEY": "", "NVIDIA_API_KEY": "test-nvidia"},
                config={"providers": {"nvidia": {"limit": 1}}},
            )
        self.assertEqual(capacity, 1)
        self.assertIn("деградация на NVIDIA", out.getvalue())

    def test_degradation_does_not_depend_on_env_name_presence(self) -> None:
        # Meta-review #3: в GitHub Actions имя SUBQ_API_KEY есть всегда
        # (пустая строка при недоступном секрете), поэтому критерий — живые
        # ключи в момент выбора, а не наличие имени в env.
        out = io.StringIO()
        with redirect_stdout(out):
            dispatch.dispatch_slot_capacity(env={"NVIDIA_API_KEY": "test-nvidia"}
            )
        self.assertIn("деградация на NVIDIA", out.getvalue())

    def test_live_subq_key_does_not_log_degradation(self) -> None:
        # Обратная сторона #3: при живом ключе лог деградации не постоянен.
        out = io.StringIO()
        with redirect_stdout(out):
            capacity = dispatch.dispatch_slot_capacity(
                env={"SUBQ_API_KEY": "test-subq"},
                config={"providers": {"subq": {"limit": 5}}},
            )
        self.assertEqual(capacity, 5)
        self.assertNotIn("деградация", out.getvalue())

    def test_both_subq_and_nvidia_live_capacity_is_subq_only(self) -> None:
        # SubQ-режим обслуживает только SubQ-слоты: NVIDIA-слоты не
        # суммируются с SubQ-лимитом.
        env = {
            "SUBQ_API_KEY": "test-subq",
            "NVIDIA_API_KEY": "test-nvidia",
            "NVIDIA_API_KEY_2": "test-nvidia-2",
        }
        config = {
            "providers": {"subq": {"limit": 5}, "nvidia": {"limit": 1}}
        }
        self.assertEqual(
            dispatch.dispatch_slot_capacity(env=env, config=config), 5
        )

    def test_both_live_subq_limit_is_declarative(self) -> None:
        # Лимит SubQ не константа: env-override меняет ёмкость и при живых
        # NVIDIA-ключах (они по-прежнему не добавляются).
        env = {
            "SUBQ_API_KEY": "test-subq",
            "NVIDIA_API_KEY": "test-nvidia",
            "HARNESS_KEY_LIMIT_SUBQ": "7",
        }
        config = {
            "providers": {"subq": {"limit": 5}, "nvidia": {"limit": 1}}
        }
        self.assertEqual(
            dispatch.dispatch_slot_capacity(env=env, config=config), 7
        )

    def test_garbage_key_names_are_ignored(self) -> None:
        # Allowlist: NVIDIA 1..16; индексы 0/17 и не-цифры не считаются ключами.
        env = {
            "NVIDIA_API_KEY_0": "a",
            "NVIDIA_API_KEY_17": "b",
            "NVIDIA_API_KEY_foo": "c",
            "SUBQ_API_KEY_0": "d",
            "SUBQ_API_KEY_17": "e",
            "SUBQ_API_KEY_foo": "f",
        }
        self.assertEqual(dispatch.nvidia_key_names(env), [])
        self.assertEqual(dispatch.subq_key_names(env), [])
        self.assertEqual(dispatch.dispatch_slot_capacity(env=env), 1)

    def test_key_values_never_logged(self) -> None:
        env = {
            "SUBQ_API_KEY": "secret-subq-value",
            "NVIDIA_API_KEY": "secret-nvidia-value",
            "HARNESS_KEY_LIMIT_SUBQ": "мусор",
        }
        out = io.StringIO()
        with redirect_stdout(out):
            dispatch.dispatch_slot_capacity(
                env=env, config={"providers": {"subq": {"limit": 5}}}
            )
        logs = out.getvalue()
        self.assertNotIn("secret-subq-value", logs)
        self.assertNotIn("secret-nvidia-value", logs)
        # Коридор базового ключа тоже логирует только индексы, не значения.
        out = io.StringIO()
        with redirect_stdout(out):
            dispatch.dispatch_slot_capacity(
                env={"NVIDIA_API_KEY": "secret-base-value", "HARNESS_KEY_SLOTS": "3"}
            )
        self.assertNotIn("secret-base-value", out.getvalue())

    def test_garbage_slots_env_keeps_fail_soft_fallback(self) -> None:
        with_subq = {
            "SUBQ_API_KEY": "test-key",
            "HARNESS_KEY_SLOTS": "мусор",
            "HARNESS_KEY_LIMIT_SUBQ": "5",
        }
        self.assertEqual(dispatch.dispatch_slot_capacity(env=with_subq), 5)
        without_subq = {"HARNESS_KEY_SLOTS": "мусор"}
        self.assertEqual(dispatch.dispatch_slot_capacity(env=without_subq), 1)

    def test_second_subq_key_adds_its_per_key_limit(self) -> None:
        """Ёмкость = Σ лимитов живых ключей: второй ключ добавляет свою долю."""
        config = {"providers": {"subq": {"limit": 5}}}
        one = {"SUBQ_API_KEY": "test-key"}
        two = {"SUBQ_API_KEY": "test-key", "SUBQ_API_KEY_2": "test-key-2"}
        self.assertEqual(
            dispatch.dispatch_slot_capacity(env=one, config=config), 5
        )
        self.assertEqual(
            dispatch.dispatch_slot_capacity(env=two, config=config), 10
        )
        # Лимит на ключ масштабируется через env: 2 ключа × 3 = 6.
        env = {
            "SUBQ_API_KEY": "k1",
            "SUBQ_API_KEY_2": "k2",
            "HARNESS_KEY_LIMIT_SUBQ": "3",
        }
        self.assertEqual(dispatch.dispatch_slot_capacity(env=env, config=config), 6)

    def test_any_subq_key_activates_route(self) -> None:
        self.assertTrue(dispatch.subq_route_active({"SUBQ_API_KEY": "k1"}))
        self.assertTrue(dispatch.subq_route_active({"SUBQ_API_KEY_2": "k2"}))
        self.assertTrue(
            dispatch.subq_route_active({"SUBQ_API_KEY": "", "SUBQ_API_KEY_2": "k2"})
        )
        self.assertFalse(
            dispatch.subq_route_active({"SUBQ_API_KEY": "", "SUBQ_API_KEY_2": "  "})
        )

    def test_key_enumeration_is_dynamic_and_ordered(self) -> None:
        env = {"SUBQ_API_KEY_3": "three", "SUBQ_API_KEY": "one", "SUBQ_API_KEY_2": "two"}
        self.assertEqual(
            dispatch.subq_key_names(env),
            ["SUBQ_API_KEY", "SUBQ_API_KEY_2", "SUBQ_API_KEY_3"],
        )
        # Второй ключ не обязателен; нумерация работает и без bare-ключа.
        self.assertEqual(
            dispatch.subq_key_names({"SUBQ_API_KEY_2": "two"}), ["SUBQ_API_KEY_2"]
        )
        self.assertEqual(dispatch.subq_key_names({}), [])

    def test_garbage_key_names_ignored(self) -> None:
        env = {
            "SUBQ_API_KEY": "k1",
            "SUBQ_API_KEY_1": "dup-of-bare",  # N>=2: форма _1 не слот
            "SUBQ_API_KEY_02": "leading-zero",
            "SUBQ_API_KEY_0": "zero",
            "SUBQ_API_KEY_17": "beyond-16",
            "SUBQ_API_KEY_X": "not-digits",
            "SUBQ_API_KEY_2_EXTRA": "suffix",
            "subq_api_key_2": "lowercase",
            "SUBQ_API_KEY_2": "k2",
        }
        self.assertEqual(
            dispatch.subq_key_names(env), ["SUBQ_API_KEY", "SUBQ_API_KEY_2"]
        )

    def test_slot_mapping_is_blocked_by_key_limit(self) -> None:
        env = {
            "SUBQ_API_KEY": "k1",
            "SUBQ_API_KEY_2": "k2",
            "HARNESS_KEY_LIMIT_SUBQ": "5",
        }
        # Блоки по лимиту: 1..5 → ключ 1, 6..10 → ключ 2.
        self.assertEqual(
            [dispatch.subq_key_for_slot(slot, env) for slot in range(1, 11)],
            ["SUBQ_API_KEY"] * 5 + ["SUBQ_API_KEY_2"] * 5,
        )
        # Слот вне 1..N*limit → fail-closed (как work/key_slots.py).
        self.assertIsNone(dispatch.subq_key_for_slot(11, env))
        # Повторный вызов даёт тот же ключ для того же слота.
        self.assertEqual(dispatch.subq_key_for_slot(7, env), "SUBQ_API_KEY_2")
        self.assertEqual(dispatch.subq_key_for_slot(7, env), "SUBQ_API_KEY_2")
        # Один ключ: все слоты на него, без хардкода числа слотов.
        one = {"SUBQ_API_KEY": "k1", "HARNESS_KEY_LIMIT_SUBQ": "5"}
        self.assertEqual(
            [dispatch.subq_key_for_slot(slot, one) for slot in (1, 2, 5)],
            ["SUBQ_API_KEY"] * 3,
        )
        self.assertIsNone(dispatch.subq_key_for_slot(6, one))
        self.assertIsNone(dispatch.subq_key_for_slot(1, {}))
        self.assertIsNone(dispatch.subq_key_for_slot(0, env))

    def test_configured_key_names_are_non_empty_only(self) -> None:
        # Наличие имени в env (пустой секрет) не делает ключ настроенным.
        env = {
            "SUBQ_API_KEY": "",
            "SUBQ_API_KEY_2": "k2",
            "SUBQ_API_KEY_3": "   ",
            "SUBQ_API_KEY_4": "k4",
            "SUBQ_API_KEY_1": "garbage",
        }
        config = {"providers": {"subq": {"limit": 5}}}
        self.assertEqual(
            dispatch.subq_configured_key_names(env),
            ["SUBQ_API_KEY_2", "SUBQ_API_KEY_4"],
        )
        self.assertEqual(
            dispatch.dispatch_slot_capacity(env=env, config=config), 10
        )

    def test_canonical_slot_numbers_follow_key_indices(self) -> None:
        # Слот принадлежит каноническому индексу: блок i = (i-1)*limit+1..i*limit.
        self.assertEqual(
            dispatch.subq_slot_numbers(
                {"SUBQ_API_KEY_2": "k2", "HARNESS_KEY_LIMIT_SUBQ": "5"}
            ),
            [6, 7, 8, 9, 10],
        )
        self.assertEqual(
            dispatch.subq_slot_numbers(
                {
                    "SUBQ_API_KEY": "k1",
                    "SUBQ_API_KEY_2": "k2",
                    "HARNESS_KEY_LIMIT_SUBQ": "2",
                }
            ),
            [1, 2, 3, 4],
        )
        # Мусорные имена не превращаются в слоты; без ключей слотов нет.
        self.assertEqual(
            dispatch.subq_slot_numbers(
                {"SUBQ_API_KEY_1": "x", "SUBQ_API_KEY_02": "y", "SUBQ_API_KEY_17": "z"}
            ),
            [],
        )
        self.assertEqual(dispatch.subq_slot_numbers({}), [])

    def test_default_limit_grid_keeps_list_contract(self) -> None:
        # Лимит 5 из env (shipped-конфиг subq больше не объявляет): сетка ведёт себя
        # как прежний список — len, индексация, срез, членство, итерация.
        env = {
            "SUBQ_API_KEY": "k1",
            "SUBQ_API_KEY_2": "k2",
            "HARNESS_KEY_LIMIT_SUBQ": "5",
        }
        with redirect_stdout(io.StringIO()):
            grid = dispatch.subq_slot_numbers(env)
        expected = list(range(1, 11))
        self.assertEqual(grid, expected)
        self.assertEqual(expected, grid)
        self.assertEqual(len(grid), 10)
        self.assertEqual(grid[0], 1)
        self.assertEqual(grid[-1], 10)
        self.assertEqual(grid[2:5], [3, 4, 5])
        self.assertIn(10, grid)
        self.assertNotIn(11, grid)
        self.assertEqual(list(grid), expected)
        self.assertEqual(list(reversed(grid)), list(reversed(expected)))
        self.assertTrue(grid)
        self.assertFalse(dispatch.subq_slot_numbers({}))

    def test_huge_limit_does_not_materialize_slots(self) -> None:
        # Лимит приходит из доверенного конфига и может быть огромным:
        # сетка обязана остаться ленивой. Материализация live*limit давала
        # 40 MB при 10^6 и ~40 GB при 10^9.
        import tracemalloc

        env = {
            "SUBQ_API_KEY": "k1",
            "SUBQ_API_KEY_2": "k2",
            "HARNESS_KEY_LIMIT_SUBQ": "1000000000",
        }
        tracemalloc.start()
        try:
            with redirect_stdout(io.StringIO()):
                slots = dispatch.subq_slot_numbers(env)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        # O(1), а не live*limit: порог с запасом покрывает разовую загрузку
        # fah.config.yml, но на порядки ниже 40 MB уже при limit=10^6.
        self.assertLess(peak, 5 * 1024 * 1024)
        self.assertEqual(len(slots), 2 * 10**9)
        self.assertEqual(slots[0], 1)
        self.assertEqual(slots[10**9 - 1], 10**9)
        self.assertEqual(slots[10**9], 10**9 + 1)  # начало блока ключа 2
        self.assertEqual(slots[-1], 2 * 10**9)
        self.assertIn(1, slots)
        self.assertIn(10**9 + 1, slots)
        self.assertNotIn(2 * 10**9 + 1, slots)
        self.assertEqual(slots[:3], [1, 2, 3])
        # Выбор issue тоже без материализации: обычный round-robin.
        self.assertEqual(dispatch.subq_slot_for_issue(1, env), 1)
        self.assertEqual(dispatch.subq_slot_for_issue(10**9 + 1, env), 10**9 + 1)
        self.assertEqual(dispatch.subq_slot_for_issue(2 * 10**9 + 1, env), 1)

    def test_issue_selection_over_maxsize_does_not_overflow(self) -> None:
        # k*limit > sys.maxsize: len() сетки честно бросает OverflowError,
        # bool() раньше падал вместе с ним, и subq_slot_for_issue умирал на
        # ровном месте. Выбор слота обязан остаться точной арифметикой int.
        huge = {"HARNESS_KEY_LIMIT_SUBQ": str(10**18)}
        for index in range(1, 11):
            name = "SUBQ_API_KEY" if index == 1 else f"SUBQ_API_KEY_{index}"
            huge[name] = f"k{index}"
        total = 10 * 10**18
        self.assertGreater(total, sys.maxsize)
        with redirect_stdout(io.StringIO()):
            grid = dispatch.subq_slot_numbers(huge)
        with self.assertRaises(OverflowError):
            len(grid)
        # bool не должен наследовать overflow от len.
        self.assertTrue(bool(grid))
        self.assertEqual(grid.total, total)
        self.assertIn(f"len={total}", repr(grid))
        self.assertEqual(dispatch.subq_slot_for_issue(1, huge), 1)
        self.assertEqual(dispatch.subq_slot_for_issue(10**18, huge), 10**18)
        self.assertEqual(
            dispatch.subq_slot_for_issue(10**18 + 1, huge), 10**18 + 1
        )
        self.assertEqual(dispatch.subq_slot_for_issue(total, huge), total)
        self.assertEqual(dispatch.subq_slot_for_issue(total + 1, huge), 1)
        self.assertEqual(dispatch.subq_slot_for_issue(total + 7, huge), 7)

        # Ровно maxsize+1 на одном ключе: len() тоже переполняется.
        single = {
            "SUBQ_API_KEY": "k1",
            "HARNESS_KEY_LIMIT_SUBQ": str(sys.maxsize + 1),
        }
        with redirect_stdout(io.StringIO()):
            grid = dispatch.subq_slot_numbers(single)
        with self.assertRaises(OverflowError):
            len(grid)
        self.assertEqual(
            dispatch.subq_slot_for_issue(1, single), 1
        )
        self.assertEqual(
            dispatch.subq_slot_for_issue(sys.maxsize + 1, single), sys.maxsize + 1
        )
        self.assertEqual(dispatch.subq_slot_for_issue(sys.maxsize + 2, single), 1)

    def test_grid_membership_follows_index_protocol(self) -> None:
        # Та же семантика, что у конструктора: operator.index → int-подобные
        # принимаются, float/str/None → False без исключения.
        grid = dispatch.SubqSlotGrid([1], 5)  # слоты 1..5
        self.assertIn(1, grid)
        self.assertIn(True, grid)  # bool — это int, как у list
        self.assertNotIn(1.0, grid)
        self.assertNotIn("1", grid)
        self.assertNotIn(None, grid)
        try:
            import numpy as np
        except ImportError:  # pragma: no cover - numpy не в requirements.txt
            np = None
        if np is not None:
            self.assertIn(np.int64(1), grid)
            self.assertNotIn(np.int64(6), grid)

    def test_grid_contains_out_of_range_and_properties(self) -> None:
        # Слот < 1 и пустой лимит короткозамыкаются до арифметики блока;
        # свойства limit/indices отдают ровно то, что хранит сетка.
        grid = dispatch.SubqSlotGrid([1, 2], 5)
        self.assertEqual(grid.limit, 5)
        self.assertEqual(grid.indices, (1, 2))
        self.assertNotIn(0, grid)
        self.assertNotIn(-1, grid)
        empty = dispatch.SubqSlotGrid([], 0)
        self.assertEqual(empty.limit, 0)
        self.assertEqual(empty.indices, ())
        self.assertNotIn(1, empty)

    def test_grid_getitem_follows_list_index_protocol(self) -> None:
        # Sequence как list: bool — это int, а float/str не коэрсятся молча.
        grid = dispatch.SubqSlotGrid([1], 5)
        self.assertEqual(grid[True], grid[1])
        self.assertEqual(grid[False], grid[0])
        for bad in (1.9, 1.0, "2"):
            with self.assertRaises(TypeError):
                grid[bad]

    def test_grid_over_maxsize_does_not_need_len(self) -> None:
        # 2 ключа × 10^19 > sys.maxsize: len() честно бросает OverflowError,
        # но []/срез/членство считаются арифметикой без len().
        limit = 10**19
        grid = dispatch.SubqSlotGrid([1, 16], limit)
        self.assertGreater(2 * limit, sys.maxsize)
        with self.assertRaises(OverflowError):
            len(grid)
        self.assertEqual(grid[0], 1)
        self.assertEqual(grid[limit - 1], limit)
        self.assertEqual(grid[limit], 15 * limit + 1)  # начало блока ключа 16
        self.assertEqual(grid[-1], 16 * limit)
        self.assertEqual(grid[2 * limit - 1], 16 * limit)
        self.assertEqual(grid[:3], [1, 2, 3])
        self.assertEqual(
            grid[limit : limit + 2], [15 * limit + 1, 15 * limit + 2]
        )
        self.assertIn(1, grid)
        self.assertIn(15 * limit + 1, grid)
        self.assertNotIn(limit + 1, grid)  # дыра между блоками 1 и 16
        self.assertNotIn(16 * limit + 1, grid)
        with self.assertRaises(IndexError):
            grid[2 * limit]

    def test_grid_rejects_non_canonical_indices(self) -> None:
        # Только канонические 1..SUBQ_MAX_KEY_INDEX: иначе блок i сдвигал бы
        # диапазон (SubqSlotGrid([0], 5) итерировал −4..0).
        self.assertEqual(list(dispatch.SubqSlotGrid([2], 5)), [6, 7, 8, 9, 10])
        self.assertEqual(dispatch.SubqSlotGrid([], 0), [])
        too_big = dispatch.SUBQ_MAX_KEY_INDEX + 1
        for bad in ([0], [-1], [too_big], [1.5], ["2"], [True]):
            with self.assertRaises(ValueError):
                dispatch.SubqSlotGrid(bad, 5)

    def test_grid_equality_with_sequence_is_by_value(self) -> None:
        # С Sequence (list) сетка сравнивается по значениям: grid == list и
        # list == grid. Между собой сетки сравниваются тоже по значениям
        # (ниже), поэтому равенство транзитивно с list.
        one_key = dispatch.SubqSlotGrid([1], 2)  # [1, 2]
        as_list = [1, 2]
        self.assertEqual(one_key, as_list)
        self.assertEqual(as_list, one_key)
        self.assertNotEqual(one_key, dispatch.SubqSlotGrid([2], 2))
        self.assertNotEqual(one_key, [1, 2, 3])
        self.assertNotEqual(one_key, "12")  # str не участвует в Sequence-контракте
        self.assertNotEqual(one_key, 12)  # не Sequence → NotImplemented → False
        # Пустые сетки без слотов равны друг другу и [].
        self.assertEqual(dispatch.SubqSlotGrid([], 0), dispatch.SubqSlotGrid([], 5))
        self.assertEqual(dispatch.SubqSlotGrid([], 0), [])
        # Гигантские сетки: len() бросает OverflowError, а == считает total.
        huge_a = dispatch.SubqSlotGrid([1], 10**19)
        huge_b = dispatch.SubqSlotGrid([16], 10**19)
        with self.assertRaises(OverflowError):
            len(huge_a)
        self.assertNotEqual(huge_a, huge_b)

    def test_grid_equality_with_over_maxsize_sequence_is_false(self) -> None:
        # range(10**30) — Sequence с len() > sys.maxsize: len(other) бросает
        # OverflowError. Сравнение обязано вернуть False без исключения
        # (как list == range), в обе стороны.
        grid = dispatch.SubqSlotGrid([1], 5)  # [1..5]
        huge = range(10**30)
        with self.assertRaises(OverflowError):
            len(huge)
        self.assertFalse(grid == huge)
        self.assertFalse(huge == grid)
        self.assertNotEqual(grid, huge)
        # Маленький range сравнивается по значению и симметрично.
        self.assertEqual(grid, range(1, 6))
        self.assertEqual(range(1, 6), grid)
        self.assertNotEqual(grid, range(1, 5))
        self.assertNotEqual(grid, range(0, 5))

    def test_grid_equality_between_grids_is_by_value(self) -> None:
        # Равенство сеток value-based, как у list: слияние отрезков блоков
        # без материализации, итерации и len().
        class NoIter(dispatch.SubqSlotGrid):
            __slots__ = ()

            def __iter__(self):  # pragma: no cover - вызов = регресс
                raise AssertionError("grid-grid equality must not iterate")

            def __len__(self):  # pragma: no cover - вызов = регресс
                raise AssertionError("grid-grid equality must not call len()")

        grid = dispatch.SubqSlotGrid
        canonical = list(range(1, 11))  # [1..10]
        self.assertEqual(grid([1], 10), grid([1], 10))
        # Разная структура, одна последовательность: [1..10] == [1..5, 6..10].
        self.assertEqual(grid([1], 10), grid([1, 2], 5))
        self.assertEqual(grid([1], 10), canonical)
        self.assertEqual(grid([1, 2], 5), canonical)
        self.assertEqual(canonical, grid([1, 2], 5))
        # Транзитивность: a == c и b == c → a == b (выше), а неструктурный
        # сосед по значениям не равен ни одной из них.
        self.assertNotEqual(grid([1], 10), [1] * 10)
        self.assertNotEqual([1] * 10, [1, 2] * 5)
        self.assertNotEqual(grid([1], 10), grid([1], 9))
        self.assertNotEqual(grid([1], 10), grid([2], 10))
        # Пустая последовательность: нулевой лимит уравнивает разные indices.
        self.assertEqual(grid([1], 0), grid([2], 0))
        self.assertEqual(grid([1], 0), [])
        self.assertNotEqual(grid([1], 0), grid([1], 5))
        # Гигантские лимиты: равенство по отрезкам, без len()/итерации.
        huge_a = NoIter([1, 16], 10**18)
        huge_b = NoIter([1, 16], 10**18)
        huge_c = NoIter([1, 15], 10**18)
        self.assertEqual(huge_a, huge_b)
        self.assertNotEqual(huge_a, huge_c)
        # Разная структура на huge-лимите: [1..2*10^18] одним блоком и двумя.
        self.assertEqual(NoIter([1], 2 * 10**18), NoIter([1, 2], 10**18))
        over = NoIter([1], sys.maxsize + 1)
        self.assertEqual(over, NoIter([1], sys.maxsize + 1))
        self.assertNotEqual(over, NoIter([1, 2], sys.maxsize + 1))
        # Срезы/индексы не затронуты.
        self.assertEqual(grid([1, 2], 5)[:3], [1, 2, 3])
        self.assertEqual(grid([1, 2], 5)[5], 6)

    def test_non_str_key_values_fail_closed_without_crash(self) -> None:
        # Значение env может быть не строкой: перечисление такие имена
        # пропускает, выбор слота обязан вернуть None с логом, а не упасть
        # на .strip().
        env = {
            "SUBQ_API_KEY": 123,
            "SUBQ_API_KEY_2": None,
            "SUBQ_API_KEY_3": "k3",
            "HARNESS_KEY_LIMIT_SUBQ": "5",
        }
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(dispatch.subq_key_names(env), ["SUBQ_API_KEY_3"])
            slots = dispatch.subq_slot_numbers(env)
            self.assertIsNone(dispatch.subq_key_for_slot(1, env))
            self.assertIsNone(dispatch.subq_key_for_slot(6, env))
            self.assertEqual(dispatch.subq_key_for_slot(11, env), "SUBQ_API_KEY_3")
        self.assertEqual(slots, [11, 12, 13, 14, 15])
        log = out.getvalue()
        self.assertIn("fail-closed", log)
        self.assertIn("SUBQ_API_KEY", log)
        self.assertNotIn("123", log)

    def test_non_str_limit_value_does_not_crash(self) -> None:
        # HARNESS_KEY_LIMIT_SUBQ может прийти не строкой (программный
        # вызывающий, тестовый env= mapping): .strip() на int падал
        # AttributeError. int парсится как строка, мусор не подменяет config.
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                dispatch.provider_key_limit("subq", {"HARNESS_KEY_LIMIT_SUBQ": 7}), 7
            )
            # Невалидные не-строки (0, bool, None) → лимит из явного конфига.
            for bad in (0, True, None):
                self.assertEqual(
                    dispatch.provider_key_limit(
                        "subq",
                        {"HARNESS_KEY_LIMIT_SUBQ": bad},
                        config={"providers": {"subq": {"limit": 5}}},
                    ),
                    5,
                )

    def test_key_for_slot_outside_allowlist_fails_closed(self) -> None:
        # Слот 17 при лимите 1 → индекс 17 > SUBQ_MAX_KEY_INDEX: None с
        # логом, а не IndexError и не тихая подмена другим ключом.
        env = {"SUBQ_API_KEY_16": "k16", "HARNESS_KEY_LIMIT_SUBQ": "1"}
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(
                dispatch.subq_key_for_slot(16, env), "SUBQ_API_KEY_16"
            )
            self.assertIsNone(dispatch.subq_key_for_slot(17, env))
        log = out.getvalue()
        self.assertIn("вне allowlist", log)
        self.assertIn(f"1..{dispatch.SUBQ_MAX_KEY_INDEX}", log)
        self.assertNotIn("k16", log)

    def test_zero_limit_disables_slots_and_slot_keys(self) -> None:
        # Ни config, ни env лимита: сетка пуста, слот-ключ None (fail-closed).
        env = {"SUBQ_API_KEY": "k1"}
        out = io.StringIO()
        with mock.patch.object(dispatch, "_load_fah_config", return_value={}):
            with redirect_stdout(out):
                grid = dispatch.subq_slot_numbers(env)
                self.assertEqual(grid.total, 0)
                self.assertFalse(grid)
                self.assertIsNone(dispatch.subq_key_for_slot(1, env))
        self.assertEqual(grid, [])
        self.assertIn("fail-closed", out.getvalue())

    def test_issue_slot_selection_matches_work_canonical(self) -> None:
        # Round-robin по живым каноническим номерам: candidates[(issue-1) %
        # len(candidates)]. work-side formula pending fah-work#70.
        only_second = {"SUBQ_API_KEY_2": "k2", "HARNESS_KEY_LIMIT_SUBQ": "5"}
        slots = [6, 7, 8, 9, 10]
        self.assertEqual(
            [
                dispatch.subq_slot_for_issue(issue, only_second)
                for issue in range(1, 11)
            ],
            slots + slots,
        )
        self.assertIsNone(dispatch.subq_slot_for_issue(1, {}))
        self.assertIsNone(dispatch.subq_slot_for_issue(0, only_second))

    def test_capacity_uses_live_limits_even_when_base_key_missing(self) -> None:
        # Ёмкость = Σ лимитов живых ключей (5), хотя слоты живого ключа 2 —
        # 6..10: номер слота не обязан быть <= ёмкости (как в work).
        env = {"SUBQ_API_KEY": "", "SUBQ_API_KEY_2": "k2"}
        out = io.StringIO()
        with redirect_stdout(out):
            capacity = dispatch.dispatch_slot_capacity(
                env=env, config={"providers": {"subq": {"limit": 5}}}
            )
        self.assertEqual(capacity, 5)
        log = out.getvalue()
        self.assertIn("keys=1 × limit=5 = 5", log)
        self.assertIn("SubQ slot grid", log)
        self.assertIn("до 10", log)
        self.assertNotIn("k2", log)

    def test_empty_base_key_does_not_shift_slots_to_second_key(self) -> None:
        # Пустой SUBQ_API_KEY + живой _2: ordinal-подмена ЗАПРЕЩЕНА каноном.
        # Слот 1 принадлежит индексу 1 (SUBQ_API_KEY) и fail-closed; живой _2
        # занимает свой канонический блок 6..10.
        env = {
            "SUBQ_API_KEY": "",
            "SUBQ_API_KEY_2": "k2",
            "HARNESS_KEY_LIMIT_SUBQ": "5",
        }
        out = io.StringIO()
        with redirect_stdout(out):
            mapped = [dispatch.subq_key_for_slot(slot, env) for slot in range(1, 12)]
        self.assertEqual(
            mapped, [None] * 5 + ["SUBQ_API_KEY_2"] * 5 + [None]
        )
        log = out.getvalue()
        # Причина отказа видна в логе, значение ключа _2 в него не попадает.
        self.assertIn("SUBQ_API_KEY", log)
        self.assertIn("fail-closed", log)
        self.assertIn("без подмены", log)
        self.assertNotIn("k2", log)

    def test_key_values_never_leak(self) -> None:
        env = {"SUBQ_API_KEY": "secret-one", "SUBQ_API_KEY_2": "secret-two"}
        with redirect_stdout(io.StringIO()) as out:
            dispatch.subq_key_names(env)
            dispatch.subq_route_active(env)
            dispatch.subq_key_for_slot(2, env)
            dispatch.dispatch_slot_capacity(env=env)
        text = out.getvalue()
        for secret in ("secret-one", "secret-two"):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, repr(dispatch.subq_key_names(env)))
            self.assertNotIn(secret, repr(dispatch.subq_key_for_slot(2, env)))

    def test_missing_slot_key_fails_closed_without_substitution(self) -> None:
        class FlakyEnv(dict):
            """Перечисление видит ключ, но к моменту выбора он уже пуст."""

            def get(self, key, default=None):
                if key == "SUBQ_API_KEY_2":
                    return ""
                return super().get(key, default)

        env = FlakyEnv(
            {
                "SUBQ_API_KEY": "k1",
                "SUBQ_API_KEY_2": "k2",
                "HARNESS_KEY_LIMIT_SUBQ": "5",
            }
        )
        self.assertEqual(
            dispatch.subq_key_names(env), ["SUBQ_API_KEY", "SUBQ_API_KEY_2"]
        )
        # Слот 6 выбрал бы SUBQ_API_KEY_2, но он пуст: None, не чужой ключ.
        self.assertIsNone(dispatch.subq_key_for_slot(6, env))
        self.assertEqual(dispatch.subq_key_for_slot(1, env), "SUBQ_API_KEY")
        # Слот вне ёмкости (2 ключа × лимит 5) → None.
        self.assertIsNone(dispatch.subq_key_for_slot(11, env))


class DispatchSlotsTest(unittest.TestCase):
    def _api(self, issues_by_label: dict[str, list[dict]], comments: dict[int, list[dict]] | None = None):
        api = mock.Mock()
        variables: dict[tuple[str, str], str] = {}

        def get_variable(repo: str, name: str) -> str | None:
            if (repo, name) in variables:
                return variables[(repo, name)]
            return "false" if name == "HARNESS_PAUSED" else None

        def set_variable(repo: str, name: str, value: str) -> None:
            variables[(repo, name)] = value

        api.get_variable.side_effect = get_variable
        api.set_variable.side_effect = set_variable
        api.variable_store = variables

        def list_issues(repo, labels=None, state="open", **kwargs):
            issues = list(issues_by_label.get(labels, []))
            wanted = {
                "open": {"open"},
                "closed": {"closed"},
                "all": {"open", "closed"},
            }.get(state, {"open"})
            return [issue for issue in issues if issue.get("state", "open") in wanted]

        api.list_issues.side_effect = list_issues

        def get_issue(repo: str, number: int) -> dict:
            for items in issues_by_label.values():
                for item in items:
                    if int(item["number"]) == number:
                        return item
            return make_issue(number, ["harness:task", "target:sandbox"])

        api.get_issue.side_effect = get_issue
        comments = comments or {}
        api.issue_comments.side_effect = lambda repo, number: list(comments.get(number, []))
        api.default_branch.return_value = "main"
        api.branch_sha.return_value = "a" * 40
        return api

    def _run_dispatch(
        self,
        api: mock.Mock,
        slots: str | None,
        *,
        subq: bool = False,
        nvidia: bool = False,
        extra_env: dict[str, str] | None = None,
    ):
        env = {"GITHUB_REPOSITORY": "o/r"}
        if slots is not None:
            env["HARNESS_KEY_SLOTS"] = slots
        if subq:
            # Непустой ключ = живой SubQ-маршрут; значение в тесте. Лимит
            # задаём env'ом явно: shipped fah.config.yml providers.subq
            # больше не объявляет (владелец 31.12), occupancy-тесты от
            # shipped-конфига зависеть не должны.
            env["SUBQ_API_KEY"] = "test-subq-key"
            env["HARNESS_KEY_LIMIT_SUBQ"] = "5"
        if nvidia:
            env["NVIDIA_API_KEY"] = "test-nvidia-key"
        env.update(extra_env or {})
        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            stack.enter_context(mock.patch.object(dispatch, "GitHub", return_value=api))
            stack.enter_context(
                mock.patch.object(
                    dispatch,
                    "load_target",
                    return_value={"repo": "o/harness-sandbox", "branch": "main"},
                )
            )
            stack.enter_context(mock.patch.object(dispatch, "upsert_progress"))
            stack.enter_context(
                mock.patch.object(dispatch, "upsert_state", return_value="created")
            )
            out = io.StringIO()
            with redirect_stdout(out):
                code = dispatch.main()
        return code, out.getvalue()

    def test_single_slot_blocks_second_dispatch_when_one_active(self) -> None:
        api = self._api(
            {
                "harness:active": [make_issue(7, ["harness:active", "target:sandbox"])],
                "harness:task": [make_issue(8, ["harness:task", "target:sandbox"])],
            }
        )
        code, out = self._run_dispatch(api, None)  # HARNESS_KEY_SLOTS не задан → 1
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        self.assertIn("slots busy", out)

    def test_closed_active_issue_still_blocks_slot(self) -> None:
        """Cleanup закрыл issue, но active-label продолжает держать слот."""
        closed_active = make_issue(
            72,
            ["harness:active", "target:sandbox"],
            state="closed",
        )
        # Свежий active не должен сниматься watchdog'ом: проверяем именно
        # выбор state=all, а не аварийное освобождение слота.
        closed_active["updated_at"] = datetime.now(timezone.utc).isoformat(
            timespec="seconds"
        )
        api = self._api(
            {
                "harness:active": [closed_active],
                "harness:task": [
                    make_issue(73, ["harness:task", "target:sandbox"])
                ],
            }
        )
        code, out = self._run_dispatch(api, "1")
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        self.assertIn("slots busy", out)
        active_calls = [
            call
            for call in api.list_issues.call_args_list
            if call.kwargs.get("labels") == "harness:active"
        ]
        self.assertTrue(active_calls)
        self.assertTrue(
            all(call.kwargs.get("state") == "all" for call in active_calls),
            active_calls,
        )

    def test_live_foreign_lease_defers_without_dispatch(self) -> None:
        api = self._api(
            {"harness:task": [make_issue(91, ["harness:task", "target:sandbox"])]}
        )
        api.variable_store[("o/r", slot_lease.ACTIVE_IDLE_MINUTES_VAR)] = "2"
        api.variable_store[("o/r", slot_lease.SLOT_LEASE_VAR)] = json.dumps(
            {
                "holder": "ab-batch:other",
                "issue": 72,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "ttl_seconds": 120,
            }
        )

        code, out = self._run_dispatch(api, None)

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        api.add_labels.assert_not_called()
        self.assertIn("slot busy", out)
        # The foreign lease stays untouched for its owner.
        self.assertEqual(
            json.loads(api.variable_store[("o/r", slot_lease.SLOT_LEASE_VAR)])[
                "holder"
            ],
            "ab-batch:other",
        )

    def test_expired_lease_restores_slot_for_dispatch(self) -> None:
        api = self._api(
            {"harness:task": [make_issue(91, ["harness:task", "target:sandbox"])]}
        )
        api.variable_store[("o/r", slot_lease.ACTIVE_IDLE_MINUTES_VAR)] = "2"
        api.variable_store[("o/r", slot_lease.SLOT_LEASE_VAR)] = json.dumps(
            {
                "holder": "dead-owner",
                "issue": 72,
                "at": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(
                    timespec="seconds"
                ),
                "ttl_seconds": 60,
            }
        )

        code, _ = self._run_dispatch(api, None)

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_called_once()
        own = json.loads(api.variable_store[("o/r", slot_lease.SLOT_LEASE_VAR)])
        self.assertEqual(own["issue"], 91)
        self.assertEqual(own["ttl_seconds"], 120)

    def test_three_slots_fill_all_free_slots_oldest_first(self) -> None:
        api = self._api(
            {
                "harness:active": [make_issue(1, ["harness:active", "target:sandbox"])],
                "harness:task": [
                    make_issue(2, ["harness:task", "target:sandbox"]),
                    make_issue(3, ["harness:task", "target:sandbox"]),
                    make_issue(4, ["harness:task", "target:sandbox"]),
                ],
            }
        )
        code, _ = self._run_dispatch(api, "3")
        self.assertEqual(code, 0)
        self.assertEqual(api.dispatch_workflow.call_count, 2)
        dispatched = [
            call.args[3]["issue"] for call in api.dispatch_workflow.call_args_list
        ]
        self.assertEqual(dispatched, [2, 3])
        slots = [call.args[3]["key_slot"] for call in api.dispatch_workflow.call_args_list]
        self.assertEqual(slots, ["2", "3"])

    def test_same_slot_issues_are_deferred_within_one_run(self) -> None:
        # 4, 7, 10 ≡ 1 (mod 3): без дедупликации все три попали бы в одну
        # concurrency-группу GitHub, и pending-прогоны молча отменились бы.
        api = self._api(
            {
                "harness:task": [
                    make_issue(4, ["harness:task", "target:sandbox"]),
                    make_issue(7, ["harness:task", "target:sandbox"]),
                    make_issue(10, ["harness:task", "target:sandbox"]),
                ],
            }
        )
        code, out = self._run_dispatch(api, "3")
        self.assertEqual(code, 0)
        dispatched = [
            call.args[3]["issue"] for call in api.dispatch_workflow.call_args_list
        ]
        self.assertEqual(dispatched, [4])
        self.assertIn("deferred", out)

    def test_slot_free_after_another_slot_dispatch(self) -> None:
        # 4 (slot 1) и 5 (slot 2) диспатчатся, 7 (slot 1) отложен.
        api = self._api(
            {
                "harness:task": [
                    make_issue(4, ["harness:task", "target:sandbox"]),
                    make_issue(5, ["harness:task", "target:sandbox"]),
                    make_issue(7, ["harness:task", "target:sandbox"]),
                ],
            }
        )
        code, _ = self._run_dispatch(api, "3")
        self.assertEqual(code, 0)
        dispatched = [
            call.args[3]["issue"] for call in api.dispatch_workflow.call_args_list
        ]
        self.assertEqual(dispatched, [4, 5])

    def test_active_issue_blocks_its_own_slot(self) -> None:
        # Активный #4 занимает слот 1: #7 (слот 1) отложен, #5 (слот 2) — нет.
        api = self._api(
            {
                "harness:active": [make_issue(4, ["harness:active", "target:sandbox"])],
                "harness:task": [
                    make_issue(7, ["harness:task", "target:sandbox"]),
                    make_issue(5, ["harness:task", "target:sandbox"]),
                ],
            }
        )
        code, _ = self._run_dispatch(api, "3")
        self.assertEqual(code, 0)
        dispatched = [
            call.args[3]["issue"] for call in api.dispatch_workflow.call_args_list
        ]
        self.assertEqual(dispatched, [5])

    def test_full_slots_dispatch_nothing(self) -> None:
        api = self._api(
            {
                "harness:active": [
                    make_issue(1, ["harness:active", "target:sandbox"]),
                    make_issue(2, ["harness:active", "target:sandbox"]),
                    make_issue(3, ["harness:active", "target:sandbox"]),
                ],
                "harness:task": [make_issue(4, ["harness:task", "target:sandbox"])],
            }
        )
        code, _ = self._run_dispatch(api, "3")
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()

    def test_subq_key_dispatches_all_pending_issues(self) -> None:
        # 4, 7, 10 ≡ 1 (mod 3): при фиксированном коридоре они делили бы один
        # слот. С живым SubQ-ключом ёмкость = 5 (лимит ключа), все 3 запускаются.
        api = self._api(
            {
                "harness:task": [
                    make_issue(n, ["harness:task", "target:sandbox"])
                    for n in (4, 7, 10)
                ]
            }
        )
        code, out = self._run_dispatch(api, None, subq=True)
        self.assertEqual(code, 0)
        dispatched = [
            call.args[3]["issue"] for call in api.dispatch_workflow.call_args_list
        ]
        self.assertEqual(dispatched, [4, 7, 10])
        # SubQ-режим передаёт номер слота в work тем же key_slot-механизмом,
        # что и NVIDIA (work подставляет env-имя SUBQ_API_KEY_<N>).
        for call in api.dispatch_workflow.call_args_list:
            self.assertRegex(call.args[3]["key_slot"], r"^[1-5]$")
        # Один SubQ-ключ = 5 слотов (лимит из fah.config.yml), не объём очереди.
        self.assertIn("slots=5", out)

    def test_subq_key_limit_caps_ten_pending_at_five(self) -> None:
        # Лимит на ключ священен: 10 pending при одном 5-лимитном SubQ-ключе
        # → стартуют 5, остальные deferred с причиной (а не все 10).
        api = self._api(
            {
                "harness:task": [
                    make_issue(n, ["harness:task", "target:sandbox"])
                    for n in range(1, 11)
                ]
            }
        )
        code, out = self._run_dispatch(api, None, subq=True)
        self.assertEqual(code, 0)
        self.assertEqual(api.dispatch_workflow.call_count, 5)
        self.assertIn("slots=5", out)
        self.assertIn("лимит на ключ", out)

    def test_live_nvidia_key_does_not_raise_subq_capacity(self) -> None:
        # При одновременно живых ключах SubQ-режим не получает NVIDIA-слоты:
        # 6 pending → 5 запусков (SubQ-лимит), а не 6. key_slot в work — номер
        # SubQ-слота, а не индекс NVIDIA-ключа.
        api = self._api(
            {
                "harness:task": [
                    make_issue(n, ["harness:task", "target:sandbox"])
                    for n in range(1, 7)
                ]
            }
        )
        code, out = self._run_dispatch(api, None, subq=True, nvidia=True)
        self.assertEqual(code, 0)
        self.assertEqual(api.dispatch_workflow.call_count, 5)
        self.assertIn("slots=5", out)
        for call in api.dispatch_workflow.call_args_list:
            self.assertRegex(call.args[3]["key_slot"], r"^[1-5]$")

    def test_subq_two_keys_add_capacity_and_hide_values(self) -> None:
        # 2 ключа × лимит 5 = 10 слотов; 3 pending → ровно 3 запуска.
        api = self._api(
            {
                "harness:task": [
                    make_issue(n, ["harness:task", "target:sandbox"])
                    for n in (4, 7, 10)
                ]
            }
        )
        code, out = self._run_dispatch(
            api,
            None,
            subq=True,
            extra_env={"SUBQ_API_KEY_2": "test-subq-key-2"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(api.dispatch_workflow.call_count, 3)
        self.assertIn("slots=10", out)
        self.assertIn("2 key(s) configured", out)
        # В логах только имена, значения ключей не печатаются.
        self.assertNotIn("test-subq-key", out)
        for call in api.dispatch_workflow.call_args_list:
            inputs = call.args[3]
            self.assertRegex(inputs["key_slot"], r"^[1-9][0-9]?$")
            self.assertNotIn("test-subq-key", str(inputs))

    def test_empty_base_key_dispatches_second_key_on_canonical_slots(self) -> None:
        # Пустой SUBQ_API_KEY + живой _2: задачи получают канонические слоты
        # 6..10 (блок ключа 2), а не плотные 1..5 (мёртвый блок 1). Иначе
        # живого ключа не достиг бы никто.
        api = self._api(
            {
                "harness:task": [
                    make_issue(n, ["harness:task", "target:sandbox"])
                    for n in range(1, 7)
                ]
            }
        )
        code, out = self._run_dispatch(
            api,
            None,
            subq=True,
            extra_env={"SUBQ_API_KEY": "", "SUBQ_API_KEY_2": "test-subq-key-2"},
        )
        self.assertEqual(code, 0)
        inputs = [call.args[3] for call in api.dispatch_workflow.call_args_list]
        self.assertEqual(len(inputs), 5)
        self.assertEqual(
            sorted(item["key_slot"] for item in inputs), ["10", "6", "7", "8", "9"]
        )
        # Слот уходит в work как канонический номер, значения ключей скрыты.
        self.assertEqual(dispatched_subq_keys(out), ["SUBQ_API_KEY_2"] * 5)
        self.assertIn("slots=5", out)
        self.assertNotIn("test-subq-key", out)

    def test_two_subq_keys_never_exceed_per_key_limit(self) -> None:
        # 12 pending при 2 ключах × лимит 5: стартуют 10, и каждый ключ
        # получает ровно 5 задач — ни один не перегружен.
        api = self._api(
            {
                "harness:task": [
                    make_issue(n, ["harness:task", "target:sandbox"])
                    for n in range(1, 13)
                ]
            }
        )
        code, out = self._run_dispatch(
            api, None, subq=True, extra_env={"SUBQ_API_KEY_2": "k2"}
        )
        self.assertEqual(code, 0)
        self.assertEqual(api.dispatch_workflow.call_count, 10)
        keys = dispatched_subq_keys(out)
        self.assertEqual(keys.count("SUBQ_API_KEY"), 5)
        self.assertEqual(keys.count("SUBQ_API_KEY_2"), 5)

    def test_per_key_occupancy_defers_even_with_free_slots(self) -> None:
        # 6 active задач на одном слоте ключа 1 (слоты active могли считаться
        # при прежней ёмкости): ключ 1 уже сверх лимита 5, поэтому новая
        # задача его блока откладывается, хотя слот 2 свободен.
        active = [
            make_issue(n, ["harness:active", "target:sandbox"])
            for n in (1, 11, 21, 31, 41, 51)
        ]
        pending = [make_issue(2, ["harness:task", "target:sandbox"])]
        api = self._api({"harness:active": active, "harness:task": pending})
        code, out = self._run_dispatch(
            api, None, subq=True, extra_env={"SUBQ_API_KEY_2": "k2"}
        )
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        self.assertIn("SUBQ_API_KEY=6/5", out)
        self.assertIn("at limit 5", out)

    def test_free_slots_counts_active_runs_not_unique_slots(self) -> None:
        # 6 active на одном слоте занимают 6 единиц ёмкости из 10: стартуют
        # только 4 новые задачи, итого active не больше capacity.
        active = [
            make_issue(n, ["harness:active", "target:sandbox"])
            for n in (1, 11, 21, 31, 41, 51)
        ]
        pending = [
            make_issue(n, ["harness:task", "target:sandbox"])
            for n in (6, 7, 8, 9, 10)
        ]
        api = self._api({"harness:active": active, "harness:task": pending})
        code, out = self._run_dispatch(
            api, None, subq=True, extra_env={"SUBQ_API_KEY_2": "k2"}
        )
        self.assertEqual(code, 0)
        self.assertEqual(api.dispatch_workflow.call_count, 4)
        self.assertIn("capacity 10 - active 6", out)

    def test_subq_defers_when_slot_or_key_disappears(self) -> None:
        # Защитные ветки: между выбором слота и выбором ключа слот/ключ может
        # исчезнуть (конкурентная правка env). Обе ветки откладывают issue
        # без dispatch, а не падают.
        api = self._api(
            {
                "harness:task": [
                    make_issue(1, ["harness:task", "target:sandbox"]),
                    make_issue(2, ["harness:task", "target:sandbox"]),
                ]
            }
        )
        with mock.patch.object(
            dispatch, "subq_slot_for_issue", side_effect=[None, 1]
        ), mock.patch.object(dispatch, "subq_key_for_slot", return_value=""):
            code, out = self._run_dispatch(api, None, subq=True)
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        self.assertIn("нет канонического SubQ-слота", out)
        self.assertIn("missing, deferred", out)

    def test_active_subq_key_slot_reads_persisted_slot(self) -> None:
        def progress(key_slot: str) -> dict:
            return {
                "id": 1,
                "user": {"login": "free-autonomy-harness-bot[bot]"},
                "body": marked(
                    PROGRESS_MARKER,
                    {"dispatch": {"state": "done", "key_slot": key_slot}},
                ),
            }

        api = self._api({}, {7: [progress("8")], 8: [progress("мусор")]})
        valid = [6, 7, 8, 9, 10]
        self.assertEqual(dispatch.active_subq_key_slot(api, "o/r", 7, valid), 8)
        # Старый прогон без записанного слота или мусор → None (fallback).
        self.assertIsNone(dispatch.active_subq_key_slot(api, "o/r", 8, valid))
        self.assertIsNone(dispatch.active_subq_key_slot(api, "o/r", 9, valid))
        # Слот мёртвого блока не принимаем (ключ 1 не настроен).
        self.assertIsNone(dispatch.active_subq_key_slot(api, "o/r", 7, [1, 2, 3, 4, 5]))
        # Верхняя граница — канонический номер, а не ёмкость: слот 8 валиден
        # при ёмкости 5 (жив только ключ 2).
        self.assertEqual(
            dispatch.active_subq_key_slot(api, "o/r", 7, [6, 7, 8, 9, 10]), 8
        )

    def test_active_subq_key_slot_does_not_materialize_valid_slots(self) -> None:
        # set(valid_slots) на весь канонический диапазон при большом лимите
        # съел бы память: проверка членства обязана идти по коллекции.
        class NoIterCollection:
            def __init__(self, allowed: set[int]) -> None:
                self.allowed = allowed

            def __contains__(self, item: object) -> bool:
                return item in self.allowed

            def __iter__(self):
                raise AssertionError("valid_slots must not be materialized")

            def __len__(self) -> int:
                return 2 * 10**9

        def progress(key_slot: str) -> dict:
            return {
                "id": 1,
                "user": {"login": "free-autonomy-harness-bot[bot]"},
                "body": marked(
                    PROGRESS_MARKER,
                    {"dispatch": {"state": "done", "key_slot": key_slot}},
                ),
            }

        valid = NoIterCollection({6, 7, 8, 9, 10})
        api = self._api({}, {7: [progress("8")]})
        self.assertEqual(dispatch.active_subq_key_slot(api, "o/r", 7, valid), 8)
        api = self._api({}, {7: [progress("11")]})
        self.assertIsNone(dispatch.active_subq_key_slot(api, "o/r", 7, valid))

    def test_active_occupancy_uses_persisted_key_not_recomputed(self) -> None:
        # Issue 7 при текущих 10 слотах пересчиталась бы в слот 7 (ключ 2),
        # но стартовала со слотом 2 (ключ 1): occupancy обязан считать ключ 1.
        comments = {
            7: [
                {
                    "id": 1,
                    "user": {"login": "free-autonomy-harness-bot[bot]"},
                    "body": marked(
                        PROGRESS_MARKER,
                        {"dispatch": {"state": "done", "key_slot": "2"}},
                    ),
                }
            ]
        }
        api = self._api(
            {"harness:active": [make_issue(7, ["harness:active", "target:sandbox"])]},
            comments,
        )
        code, out = self._run_dispatch(
            api, None, subq=True, extra_env={"SUBQ_API_KEY_2": "k2"}
        )
        self.assertEqual(code, 0)
        self.assertIn("SUBQ_API_KEY=1/5", out)
        self.assertNotIn("SUBQ_API_KEY_2=1/5", out)

    def test_active_subq_occupancy_blocks_full_key(self) -> None:
        # 5 active задач заняли весь ключ 1 (слоты 1..5): новые задачи этого
        # ключа не стартуют, даже если суммарные слоты ещё есть.
        active = [
            make_issue(n, ["harness:active", "target:sandbox"])
            for n in range(1, 6)
        ]
        pending = [
            make_issue(n, ["harness:task", "target:sandbox"])
            for n in range(6, 16)
        ]
        api = self._api({"harness:active": active, "harness:task": pending})
        code, out = self._run_dispatch(
            api, None, subq=True, extra_env={"SUBQ_API_KEY_2": "k2"}
        )
        self.assertEqual(code, 0)
        keys = dispatched_subq_keys(out)
        self.assertEqual(len(keys), 5)
        self.assertEqual(set(keys), {"SUBQ_API_KEY_2"})
        self.assertIn("SUBQ_API_KEY=5/5", out)

    def test_without_subq_key_fixed_corridor_still_limits(self) -> None:
        api = self._api(
            {
                "harness:task": [
                    make_issue(n, ["harness:task", "target:sandbox"])
                    for n in (2, 3, 4)
                ]
            }
        )
        code, _ = self._run_dispatch(api, None)  # без SubQ: HARNESS_KEY_SLOTS=1
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_called_once()
        self.assertEqual(api.dispatch_workflow.call_args.args[3]["key_slot"], "1")

    def test_sparse_nvidia_key_index_reaches_work(self) -> None:
        # Жив только _15 (Q1): work должен получить key_slot=15, а не 1.
        api = self._api(
            {"harness:task": [make_issue(1, ["harness:task", "target:sandbox"])]}
        )
        code, _ = self._run_dispatch(
            api, "15", extra_env={"NVIDIA_API_KEY_15": "k15"}
        )
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_called_once()
        self.assertEqual(api.dispatch_workflow.call_args.args[3]["key_slot"], "15")

    def test_even_q2_nvidia_key_is_not_a_q1_dispatch_slot(self) -> None:
        # A-37: Q2-ключи (_2/_4) present в env, но не добавляют слотов Q1.
        api = self._api(
            {
                "harness:task": [
                    make_issue(n, ["harness:task", "target:sandbox"])
                    for n in (1, 2, 3)
                ]
            }
        )
        code, out = self._run_dispatch(
            api,
            None,
            extra_env={
                "NVIDIA_API_KEY": "secret-base",
                "NVIDIA_API_KEY_2": "secret-q2-2",
                "NVIDIA_API_KEY_3": "k3",
                "NVIDIA_API_KEY_4": "secret-q2-4",
            },
        )
        self.assertEqual(code, 0)
        keys = [
            call.args[3]["key_slot"] for call in api.dispatch_workflow.call_args_list
        ]
        self.assertEqual(keys, ["1", "3"])
        self.assertIn("Q2", out)
        for secret in ("secret-base", "secret-q2-2", "secret-q2-4"):
            self.assertNotIn(secret, out)

    def test_nvidia_limit_gt_one_keeps_one_run_per_key_group(self) -> None:
        # 2 ключа с limit 2: concurrency-группа work по key_slot
        # (fah-work/.github/workflows/agent.yml:89) не даёт двум прогонам
        # делить один ключ, поэтому tokens = [3, 5], а не [3, 3, 5, 5].
        api = self._api(
            {
                "harness:task": [
                    make_issue(n, ["harness:task", "target:sandbox"])
                    for n in (1, 2, 3, 4)
                ]
            }
        )
        code, _ = self._run_dispatch(
            api,
            None,
            extra_env={
                "NVIDIA_API_KEY_3": "k3",
                "NVIDIA_API_KEY_5": "k5",
                "HARNESS_KEY_LIMIT_NVIDIA": "2",
            },
        )
        self.assertEqual(code, 0)
        keys = [
            call.args[3]["key_slot"] for call in api.dispatch_workflow.call_args_list
        ]
        self.assertEqual(keys, ["3", "5"])
        self.assertEqual(len(keys), len(set(keys)))

    def test_nvidia_numbering_gap_maps_to_live_names(self) -> None:
        # Дыра: _1 и _3 без _2 → слоты 1 и 3, не 1 и 2.
        api = self._api(
            {
                "harness:task": [
                    make_issue(n, ["harness:task", "target:sandbox"])
                    for n in (1, 2)
                ]
            }
        )
        code, _ = self._run_dispatch(
            api,
            None,
            extra_env={"NVIDIA_API_KEY_1": "a", "NVIDIA_API_KEY_3": "c"},
        )
        self.assertEqual(code, 0)
        keys = [
            call.args[3]["key_slot"] for call in api.dispatch_workflow.call_args_list
        ]
        self.assertEqual(keys, ["1", "3"])

    def test_base_key_only_fills_legacy_corridor_slots(self) -> None:
        # Только базовый ключ + HARNESS_KEY_SLOTS=3: три параллельных слота,
        # как до перехода на лимиты ключей (work резолвит их в базовый ключ).
        api = self._api(
            {
                "harness:task": [
                    make_issue(n, ["harness:task", "target:sandbox"])
                    for n in (1, 2, 3)
                ]
            }
        )
        code, _ = self._run_dispatch(api, "3", nvidia=True)
        self.assertEqual(code, 0)
        keys = [
            call.args[3]["key_slot"] for call in api.dispatch_workflow.call_args_list
        ]
        self.assertEqual(keys, ["1", "2", "3"])

    def test_subq_active_runs_do_not_starve_pending(self) -> None:
        # 1 active + 3 pending: SubQ-ключ с лимитом 5 задач, ёмкость включает
        # active, поэтому стартуют все 3 pending (прежде тест закреплял недозапуск 2).
        api = self._api(
            {
                "harness:active": [
                    make_issue(1, ["harness:active", "target:sandbox"])
                ],
                "harness:task": [
                    make_issue(n, ["harness:task", "target:sandbox"])
                    for n in (2, 3, 4)
                ],
            }
        )
        code, _ = self._run_dispatch(api, None, subq=True)
        self.assertEqual(code, 0)
        dispatched = [
            call.args[3]["issue"] for call in api.dispatch_workflow.call_args_list
        ]
        self.assertEqual(dispatched, [2, 3, 4])

        # Следующий прогон: 3 active + 1 pending → pending тоже стартует,
        # голодания за active нет (reject 4aaf5ec: max(base, pending) - active = 0).
        api = self._api(
            {
                "harness:active": [
                    make_issue(n, ["harness:active", "target:sandbox"])
                    for n in (5, 6, 7)
                ],
                "harness:task": [make_issue(8, ["harness:task", "target:sandbox"])],
            }
        )
        code, _ = self._run_dispatch(api, None, subq=True)
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_called_once()
        self.assertEqual(api.dispatch_workflow.call_args.args[3]["issue"], 8)

    def test_subq_mode_live_foreign_lease_still_defers(self) -> None:
        api = self._api(
            {"harness:task": [make_issue(91, ["harness:task", "target:sandbox"])]}
        )
        api.variable_store[("o/r", slot_lease.ACTIVE_IDLE_MINUTES_VAR)] = "2"
        api.variable_store[("o/r", slot_lease.SLOT_LEASE_VAR)] = json.dumps(
            {
                "holder": "ab-batch:other",
                "issue": 72,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "ttl_seconds": 120,
            }
        )

        code, out = self._run_dispatch(api, None, subq=True)

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_not_called()
        self.assertIn("slot busy", out)
        self.assertEqual(
            json.loads(api.variable_store[("o/r", slot_lease.SLOT_LEASE_VAR)])[
                "holder"
            ],
            "ab-batch:other",
        )

    def test_subq_mode_expired_lease_restores_slot(self) -> None:
        api = self._api(
            {"harness:task": [make_issue(91, ["harness:task", "target:sandbox"])]}
        )
        api.variable_store[("o/r", slot_lease.ACTIVE_IDLE_MINUTES_VAR)] = "2"
        api.variable_store[("o/r", slot_lease.SLOT_LEASE_VAR)] = json.dumps(
            {
                "holder": "dead-owner",
                "issue": 72,
                "at": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(
                    timespec="seconds"
                ),
                "ttl_seconds": 60,
            }
        )

        code, _ = self._run_dispatch(api, None, subq=True)

        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_called_once()
        own = json.loads(api.variable_store[("o/r", slot_lease.SLOT_LEASE_VAR)])
        self.assertEqual(own["issue"], 91)

    def test_stale_active_freed_by_watchdog_lets_dispatch_proceed(self) -> None:
        stale = (datetime.now(timezone.utc) - timedelta(minutes=9999)).isoformat(timespec="seconds")
        comments = {
            1: [
                {
                    "id": 1,
                    "user": {"login": "free-autonomy-harness-bot[bot]"},
                    "body": marked(PROGRESS_MARKER, {"run_started_at": stale}),
                }
            ]
        }
        api = self._api(
            {
                "harness:active": [make_issue(1, ["harness:active", "target:sandbox"])],
                "harness:task": [make_issue(2, ["harness:task", "target:sandbox"])],
            },
            comments=comments,
        )
        # После watchdog active пуст; list_issues вызывается дважды
        # (до и после снятия застрявшего).
        calls = {"n": 0}

        def list_issues(repo, labels=None, state="open", **kwargs):
            if labels == "harness:active":
                calls["n"] += 1
                return [make_issue(1, ["harness:active", "target:sandbox"])] if calls["n"] == 1 else []
            if labels == "harness:task":
                return [make_issue(2, ["harness:task", "target:sandbox"])]
            return []

        api.list_issues.side_effect = list_issues
        code, _ = self._run_dispatch(api, "1")
        self.assertEqual(code, 0)
        api.dispatch_workflow.assert_called_once()
        self.assertEqual(api.dispatch_workflow.call_args.args[3]["issue"], 2)

    def test_watchdog_resets_every_stale_active(self) -> None:
        stale = (datetime.now(timezone.utc) - timedelta(minutes=9999)).isoformat(timespec="seconds")
        comments = {
            n: [
                {
                    "id": n,
                    "user": {"login": "free-autonomy-harness-bot[bot]"},
                    "body": marked(PROGRESS_MARKER, {"run_started_at": stale}),
                }
            ]
            for n in (1, 2)
        }
        api = mock.Mock()
        api.issue_comments.side_effect = lambda repo, number: comments[number]
        api.get_issue.side_effect = lambda repo, number: {
            "number": number,
            "labels": [{"name": "harness:active"}],
        }
        issues = [
            make_issue(1, ["harness:active"]),
            make_issue(2, ["harness:active"]),
        ]
        with mock.patch.dict(os.environ, {"WATCHDOG_MINUTES": "130"}, clear=False):
            self.assertTrue(dispatch.watchdog(api, "o/r", issues))
        reset_numbers = [call.args[1] for call in api.remove_label.call_args_list]
        self.assertIn(1, reset_numbers)
        self.assertIn(2, reset_numbers)
        self.assertEqual(api.add_labels.call_count, 2)


class DispatchWorkflowSecretScopeTest(unittest.TestCase):
    """Workflow-контракт: провайдерские секреты видит только шаг dispatch.py."""

    WORKFLOW = ROOT / ".github" / "workflows" / "dispatch.yml"

    def _job(self) -> dict:
        workflow = yaml.safe_load(self.WORKFLOW.read_text(encoding="utf-8"))
        jobs = workflow["jobs"]
        # merge-failure -- отдельный job с собственными правами; провайдерские
        # секреты ему не нужны. Контракт scoping проверяем на dispatch job, но
        # сначала убеждаемся, что второй job их не получил.
        self.assertEqual(set(jobs), {"dispatch", "merge-failure"})
        merge_failure = jobs["merge-failure"]
        self.assertNotIn("SUBQ_API_KEY", merge_failure.get("env") or {})
        self.assertNotIn("NVIDIA_API_KEY", merge_failure.get("env") or {})
        for step in merge_failure.get("steps") or []:
            env = step.get("env") or {}
            self.assertNotIn("SUBQ_API_KEY", env)
            self.assertNotIn("NVIDIA_API_KEY", env)
        return jobs["dispatch"]

    @staticmethod
    def _steps_with(job: dict, env_name: str) -> list[dict]:
        return [
            step
            for step in job.get("steps") or []
            if env_name in (step.get("env") or {})
        ]

    def test_no_subq_key_in_dispatch_workflow(self) -> None:
        # SubQ/Savant убран 2026-12-21: SUBQ-секреты в dispatch.yml не
        # передаются ни в один шаг; dispatch идёт NVIDIA-режимом.
        job = self._job()
        self.assertNotIn("SUBQ_API_KEY", job.get("env") or {})
        steps = self._steps_with(job, "SUBQ_API_KEY")
        self.assertEqual(steps, [], [s.get("name") for s in steps])
        text = self.WORKFLOW.read_text(encoding="utf-8")
        self.assertEqual(text.count("secrets.SUBQ_API_KEY"), 0)
        self.assertNotIn("toJSON(secrets)", text)

    def test_nvidia_key_scoped_to_dispatch_step_only(self) -> None:
        # Другие ключи не расширены тем же способом: NVIDIA нужен только
        # dispatch.py (LLM-triage), intake его не получает.
        job = self._job()
        self.assertNotIn("NVIDIA_API_KEY", job.get("env") or {})
        steps = self._steps_with(job, "NVIDIA_API_KEY")
        self.assertEqual(len(steps), 1, [s.get("name") for s in steps])
        self.assertIn("scripts/dispatch.py", steps[0].get("run") or "")

    def test_intake_step_has_no_provider_secrets(self) -> None:
        job = self._job()
        intake = [
            step
            for step in job.get("steps") or []
            if "intake_untriaged.py" in (step.get("run") or "")
        ]
        self.assertEqual(len(intake), 1)
        env = intake[0].get("env") or {}
        self.assertNotIn("SUBQ_API_KEY", env)
        self.assertNotIn("NVIDIA_API_KEY", env)
        self.assertIn("GH_TOKEN", env)

    def test_dispatch_step_declares_explicit_nvidia_key_allowlist(self) -> None:
        # Meta-review round 4: только явные имена NVIDIA_API_KEY_1..16, иначе
        # в проде nvidia_key_names не увидит разреженные индексы/дыры.
        job = self._job()
        steps = [
            step
            for step in job.get("steps") or []
            if "scripts/dispatch.py" in (step.get("run") or "")
        ]
        self.assertEqual(len(steps), 1)
        env = steps[0].get("env") or {}
        for index in range(1, 17):
            self.assertEqual(
                env[f"NVIDIA_API_KEY_{index}"],
                f"${{{{ secrets.NVIDIA_API_KEY_{index} }}}}",
            )
        text = self.WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("toJSON(secrets)", text)


if __name__ == "__main__":
    unittest.main()
