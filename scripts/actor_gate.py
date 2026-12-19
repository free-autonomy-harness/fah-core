#!/usr/bin/env python3
"""T33: actor-гейт для ручных workflow_dispatch (fah-core).

Гейт стоит первым шагом после checkout в ``core/publish``, ``core/resume``,
``core/state``, ``core/harness-edit`` и ``core/ab-batch``: автоматические
прогоны запускает harness-бот (``core/dispatch`` / ``notify`` / ``ab_batch``)
его App-токеном; ручные запуски доступны только оператору
(``HARNESS_OPERATOR``). Все остальные акторы отклоняются fail-closed ДО
создания App-токенов.

Re-run: ``github.actor`` остаётся ИСХОДНЫМ актором запуска, а
``github.triggering_actor`` - тот, кто перезапустил (доки GitHub). Гейт
проверяет оба, иначе человек с write-доступом мог бы перезапустить
бот-прогон и пройти как бот. На первом запуске значения совпадают.

Конфигурация приходит через env (не интерполяцией в run):
  ACTOR            - ``github.actor``;
  TRIGGERING_ACTOR - ``github.triggering_actor`` (кто инициировал этот run);
  OPERATOR         - ``vars.HARNESS_OPERATOR`` (логин человека);
  BOT_ACTOR        - ``vars.HARNESS_BOT_ACTOR`` (для форка) с дефолтом в workflow.

Пустые значения не разрешают ничего: не задан OPERATOR - ручные запуски
заблокированы; не задан BOT_ACTOR - бот не проходит по логину; не задан
TRIGGERING_ACTOR - отказ (fail-closed).

Twin: ``fah-work/scripts/actor_gate.py`` (один контракт; копии живут в
каждом trust-домене, потому что workflow исполняет только код своего репо).
"""
from __future__ import annotations

import os
import sys


def normalize(login: str) -> str:
    """Логины GitHub регистронезависимы; [bot]-суффикс сохраняется как есть."""
    return str(login or "").strip().casefold()


def actor_allowed(actor: str, *, operator: str = "", bot_actor: str = "") -> bool:
    """True только для harness-бота или оператора; пустое - отказ."""
    actor_n = normalize(actor)
    if not actor_n:
        return False
    bot_n = normalize(bot_actor)
    if bot_n and actor_n == bot_n:
        return True
    operator_n = normalize(operator)
    if operator_n and actor_n == operator_n:
        return True
    return False


def main() -> int:
    actor = os.environ.get("ACTOR", "")
    triggering_actor = os.environ.get("TRIGGERING_ACTOR", "")
    operator = os.environ.get("OPERATOR", "")
    bot_actor = os.environ.get("BOT_ACTOR", "")
    # Проверяем оба логина: actor (исходный) и triggering_actor (кто
    # перезапустил). Достаточно одного чужого - отказ.
    allowed = all(
        actor_allowed(who, operator=operator, bot_actor=bot_actor)
        for who in (actor, triggering_actor)
    )
    if not allowed:
        print(
            f"::error::actor '{actor}' / triggering actor "
            f"'{triggering_actor}' не вправе запускать этот workflow: "
            f"ожидается harness-бот '{bot_actor or '<не задан>'}' "
            "или HARNESS_OPERATOR",
            file=sys.stderr,
        )
        return 1
    print(f"actor gate: '{actor}' (triggering: '{triggering_actor}') разрешён")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
