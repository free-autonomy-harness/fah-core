#!/usr/bin/env python3
"""Выбрать ИМЯ NVIDIA-секрета для core-контура по конфигу и очереди.

Q1 (issue): нечётные NVIDIA_API_KEY_1/3/5… и legacy/base NVIDIA_API_KEY;
base используется только если нечётных нет. Q2 (service): чётные
NVIDIA_API_KEY_2/4/6… — с Q1 не смешивается, а в core конфигом запрещён
(``providers.nvidia.queue: issue``).

Явный алиас из fah.config.yml приоритетен, если доступен. Без алиаса ключ
выбирается динамически из ограниченного набора NVIDIA_API_KEY_1..16:
добавление _3 не требует правок кода/variables, выбор стабилен по
discriminator. Наружу отдаётся только ИМЯ ключа, не значение: полный
toJSON(secrets) не используется, значения секретов не попадают в
stdout/stderr/outputs. Нет подходящего ключа — fail-closed с явной
причиной без значений.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Mapping

import yaml

# Ограничение динамического обнаружения: NVIDIA_API_KEY_1..16 (канон
# «bounded dynamic odd 1..16», как в эталоне fah-verify#25).
_MAX_KEY_INDEX = 16

_KEY_RE = re.compile(r"NVIDIA_API_KEY_(\d+)$")


def _numbered(secrets: Mapping[str, object], queue: str) -> list[int]:
    """Индексы NVIDIA_API_KEY_<N> непустых секретов нужной чётности, 1..16."""
    parity = 1 if queue == "issue" else 0
    result: list[int] = []
    for name, value in secrets.items():
        match = _KEY_RE.fullmatch(str(name))
        if not match:
            continue
        index = int(match.group(1))
        if not 1 <= index <= _MAX_KEY_INDEX:
            continue
        if str(value or "").strip() and index % 2 == parity:
            result.append(index)
    return sorted(result)


def select_secret_name(
    config: Mapping[str, object], secrets: Mapping[str, object], queue: str, discriminator: int = 0
) -> str:
    """Вернуть имя секрета запрошенной очереди; значений в ответе/ошибках нет."""
    if queue not in ("issue", "service"):
        raise ValueError("queue must be issue or service")
    if discriminator < 0:
        raise ValueError("discriminator must be >= 0")
    providers = config.get("providers") if isinstance(config, Mapping) else None
    nvidia = (providers or {}).get("nvidia") if isinstance(providers, Mapping) else None
    if isinstance(nvidia, Mapping):
        configured_queue = str(nvidia.get("queue") or "").strip()
        if configured_queue and configured_queue != queue:
            raise ValueError(
                f"config queue {configured_queue!r} does not match requested {queue!r}"
            )
        alias = str(nvidia.get("secret") or "").strip()
        if alias and str(secrets.get(alias) or "").strip():
            return alias
    candidates = _numbered(secrets, queue)
    if candidates:
        return f"NVIDIA_API_KEY_{candidates[discriminator % len(candidates)]}"
    if queue == "issue" and str(secrets.get("NVIDIA_API_KEY") or "").strip():
        return "NVIDIA_API_KEY"
    expected = "even (Q2)" if queue == "service" else "odd/base (Q1)"
    raise ValueError(f"no available NVIDIA secret for queue {queue}; expected {expected}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="fah.config.yml")
    parser.add_argument("--queue", choices=("issue", "service"), required=True)
    parser.add_argument("--discriminator", type=int, default=0)
    args = parser.parse_args()
    try:
        try:
            secrets = json.loads(os.environ.get("ALL_SECRETS_JSON", "{}"))
        except (TypeError, ValueError):
            # Причина без содержимого: сырой JSON может включать значения.
            raise ValueError("ALL_SECRETS_JSON is not valid JSON") from None
        if not isinstance(secrets, dict):
            raise ValueError("ALL_SECRETS_JSON must be a JSON object")
        try:
            config = yaml.safe_load(Path(args.config).read_text(encoding="utf-8")) or {}
        except yaml.YAMLError:
            # Текст ошибки PyYAML может процитировать строку конфига — не выводим его.
            raise ValueError(f"config {args.config} is not valid YAML") from None
        except OSError:
            raise ValueError(f"config {args.config} is not readable") from None
        name = select_secret_name(config, secrets, args.queue, args.discriminator)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
