#!/usr/bin/env python3
"""T33: actor-гейт для ручных workflow_dispatch (fah-core).

Гейт стоит первым шагом после checkout в ``core/publish``, ``core/resume``,
``core/state``, ``core/harness-edit`` и ``core/ab-batch``: автоматические
прогоны запускает harness-бот (``core/dispatch`` / ``notify`` / ``ab_batch``)
его App-токеном; ручные запуски доступны только оператору
(``HARNESS_OPERATOR``) или логинам из ``operators`` в ``fah.config.yml``.
Все остальные акторы отклоняются fail-closed ДО создания App-токенов.

Re-run: ``github.actor`` остаётся ИСХОДНЫМ актором запуска, а
``github.triggering_actor`` - тот, кто перезапустил (доки GitHub). Гейт
проверяет оба, иначе человек с write-доступом мог бы перезапустить
бот-прогон и пройти как бот. На первом запуске значения совпадают.

Конфигурация приходит через env (не интерполяцией в run):
  ACTOR            - ``github.actor``;
  TRIGGERING_ACTOR - ``github.triggering_actor`` (кто инициировал этот run);
  OPERATOR         - ``vars.HARNESS_OPERATOR`` (логин человека);
  BOT_ACTOR        - ``vars.HARNESS_BOT_ACTOR`` (для форка) с дефолтом в workflow.

Пустые значения не разрешают ничего: не задан OPERATOR и нет ``operators``
в конфиге - ручные запуски заблокированы; не задан BOT_ACTOR - бот не
проходит по логину; не задан TRIGGERING_ACTOR - отказ (fail-closed).

Allowlist из версионируемого конфига репо (``operators`` в
``fah.config.yml``; main гейтится PR-ревью, поэтому конфиг доверенный):
список логинов GitHub (не секреты), нормализуется тем же ``normalize``
(strip + casefold), что и логины из env. Читается ленивым загрузчиком
``load_fah_config`` своего trust-домена (``scripts/common.py`` в fah-core,
``scripts/repo_scope.py`` в fah-work - зеркало). Нет файла / битый YAML /
не список / пустой или нестроковый элемент → конфиг не даёт доступа
никому: гейт работает строго по vars, как до появления ``operators``.
Значения из конфига в логи не печатаются. ``ACTOR_GATE_CONFIG`` - путь к
конфигу для тестов/локального оверрайда (как TEST_USER_SCHEME_CONFIG).

Twin: ``fah-work/scripts/actor_gate.py`` (один контракт; копии живут в
каждом trust-домене, потому что workflow исполняет только код своего репо).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CONFIG_ENV = "ACTOR_GATE_CONFIG"


def normalize(login: str) -> str:
    """Логины GitHub регистронезависимы; [bot]-суффикс сохраняется как есть."""
    return str(login or "").strip().casefold()


def _load_repo_config() -> dict:
    """fah.config.yml загрузчиком репо (load_fah_config).

    Любой сбой (нет PyYAML, ошибка импорта, битый конфиг) → {}: гейт
    остаётся на vars-only поведении (fail-closed).
    """
    override = os.environ.get(CONFIG_ENV, "").strip()
    try:
        from scripts.common import load_fah_config
    except Exception:
        return {}
    try:
        cfg = load_fah_config(Path(override) if override else None)
    except Exception:
        return {}
    return cfg if isinstance(cfg, dict) else {}


def config_operators(config: dict | None = None) -> frozenset[str]:
    """Нормализованные логины из ``operators`` fah.config.yml; пусто - отказ.

    Принимается только список непустых строк. Не список (скаляр, mapping,
    None) или любой нестроковый/пустой элемент → пустое множество целиком:
    мусор в конфиге не должен частично ослаблять гейт (vars-only).
    """
    cfg = _load_repo_config() if config is None else config
    if not isinstance(cfg, dict):
        return frozenset()
    raw = cfg.get("operators")
    if not isinstance(raw, list):
        return frozenset()
    logins: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            return frozenset()
        login_n = normalize(item)
        if not login_n:
            return frozenset()
        logins.add(login_n)
    return frozenset(logins)


def actor_allowed(
    actor: str,
    *,
    operator: str = "",
    bot_actor: str = "",
    operators: frozenset[str] | set[str] | tuple[str, ...] = (),
) -> bool:
    """True для harness-бота, HARNESS_OPERATOR или operators конфига; пустое - отказ."""
    actor_n = normalize(actor)
    if not actor_n:
        return False
    bot_n = normalize(bot_actor)
    if bot_n and actor_n == bot_n:
        return True
    operator_n = normalize(operator)
    if operator_n and actor_n == operator_n:
        return True
    config_logins = {normalize(login) for login in operators if normalize(login)}
    if actor_n in config_logins:
        return True
    return False


def main() -> int:
    actor = os.environ.get("ACTOR", "")
    triggering_actor = os.environ.get("TRIGGERING_ACTOR", "")
    operator = os.environ.get("OPERATOR", "")
    bot_actor = os.environ.get("BOT_ACTOR", "")
    operators = config_operators()
    # Проверяем оба логина: actor (исходный) и triggering_actor (кто
    # перезапустил). Достаточно одного чужого - отказ.
    allowed = all(
        actor_allowed(
            who, operator=operator, bot_actor=bot_actor, operators=operators
        )
        for who in (actor, triggering_actor)
    )
    if not allowed:
        print(
            f"::error::actor '{actor}' / triggering actor "
            f"'{triggering_actor}' не вправе запускать этот workflow: "
            f"ожидается harness-бот '{bot_actor or '<не задан>'}' "
            "или HARNESS_OPERATOR / operators (fah.config.yml)",
            file=sys.stderr,
        )
        return 1
    print(f"actor gate: '{actor}' (triggering: '{triggering_actor}') разрешён")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
