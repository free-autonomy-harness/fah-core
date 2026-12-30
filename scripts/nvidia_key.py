#!/usr/bin/env python3
"""Выбрать ИМЯ NVIDIA-секрета для core-контура по конфигу и очереди.

Q1 (issue): нечётные NVIDIA_API_KEY_1/3/5… и legacy/base NVIDIA_API_KEY;
base используется только если нечётных нет. Q2 (service): чётные
NVIDIA_API_KEY_2/4/6… — с Q1 не смешивается, а в core конфигом запрещён
(``providers.nvidia.queue: issue``).

Явный алиас из fah.config.yml приоритетен, если доступен, но не может
перевести ключ чужой очереди в запрошенную: base/нечётные имена допустимы
только для issue, чётные — только для service; произвольное имя (например
``CORE_NVIDIA_API_KEY``) считается доверенным. Без алиаса ключ выбирается
динамически из ограниченного набора NVIDIA_API_KEY_1..16: добавление _3 не
требует правок кода/variables, выбор стабилен по discriminator; принимается
только каноническая запись индекса (без ведущих нулей, ASCII-цифры).
Структурно невалидный config (не mapping, providers.nvidia без queue и т.п.)
— fail-closed, а не молчаливый переход к dynamic-выбору.

Наружу отдаётся только ИМЯ ключа, не значение: полный toJSON(secrets) не
используется, значения секретов не попадают в stdout/stderr/outputs. Нет
подходящего ключа — fail-closed с явной причиной без значений.
"""
from __future__ import annotations

import argparse
import errno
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

# Только ASCII-цифры: \d принимает Unicode-цифры, а имена секретов ими не бывают.
_KEY_RE = re.compile(r"NVIDIA_API_KEY_([0-9]+)$")

_QUEUES = ("issue", "service")

# Предел размера операторского конфига (--config): реальный fah.config.yml —
# единицы-десятки КБ, 256 КиБ с запасом. Выровнено с
# scripts/module_manifest.MAX_MANIFEST_BYTES (и daily.MAX_CONFIG_BYTES);
# операторский локальный файл: только size cap, symlink-семантика прежняя.
MAX_CONFIG_BYTES = 256 * 1024


def _read_config_text(path: Path) -> str:
    """Прочитать UTF-8 конфиг не больше MAX_CONFIG_BYTES (stat + cap+1).

    Превышение — OSError(errno.EFBIG) до open/read; main маппит OSError в
    ValueError «config ... is not readable» без текста конфига.
    """
    size = path.stat().st_size
    if size > MAX_CONFIG_BYTES:
        raise OSError(
            errno.EFBIG,
            f"{path.name}: file too large ({size} bytes > {MAX_CONFIG_BYTES}; fail-closed)",
        )
    with path.open("rb") as fh:
        raw = fh.read(MAX_CONFIG_BYTES + 1)
    if len(raw) > MAX_CONFIG_BYTES:
        raise OSError(
            errno.EFBIG,
            f"{path.name}: file too large (> {MAX_CONFIG_BYTES} bytes; fail-closed)",
        )
    return raw.decode("utf-8")


def _secret_value(secrets: Mapping[str, object], name: str) -> str:
    """Непустое значение секрета (strip), иначе пустая строка; не печатается."""
    return str(secrets.get(name) or "").strip()


def _canonical_index(digits: str) -> int | None:
    """Индекс из канонической записи без ведущих нулей; иначе None."""
    if str(int(digits)) != digits:
        return None
    return int(digits)


def _numbered(secrets: Mapping[str, object], queue: str) -> list[int]:
    """Индексы NVIDIA_API_KEY_<N> непустых секретов нужной чётности, 1..16."""
    parity = 1 if queue == "issue" else 0
    result: list[int] = []
    for name, value in secrets.items():
        match = _KEY_RE.fullmatch(str(name))
        if not match:
            continue
        index = _canonical_index(match.group(1))
        if index is None or not 1 <= index <= _MAX_KEY_INDEX:
            continue
        if str(value or "").strip() and index % 2 == parity:
            result.append(index)
    return sorted(result)


def _nvidia_config(config: Mapping[str, object] | None) -> Mapping[str, object]:
    """providers.nvidia из config; структурно невалидный config → ValueError."""
    if config is None:
        return {}
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    providers = config.get("providers")
    if providers is None:
        return {}
    if not isinstance(providers, Mapping):
        raise ValueError("config providers must be a mapping")
    nvidia = providers.get("nvidia")
    if nvidia is None:
        return {}
    if not isinstance(nvidia, Mapping):
        raise ValueError("config providers.nvidia must be a mapping")
    queue = nvidia.get("queue")
    if not isinstance(queue, str) or queue.strip() not in _QUEUES:
        raise ValueError("config providers.nvidia.queue must be issue or service")
    secret = nvidia.get("secret")
    if secret is not None and (not isinstance(secret, str) or not secret.strip()):
        raise ValueError("config providers.nvidia.secret must be a non-empty string")
    return nvidia


def _alias_queue(alias: str) -> str | None:
    """Очередь канонического NVIDIA-имени; None для произвольного alias."""
    if alias == "NVIDIA_API_KEY":
        return "issue"
    match = _KEY_RE.fullmatch(alias)
    if not match:
        return None
    index = _canonical_index(match.group(1))
    if index is None:
        raise ValueError("config secret alias is not a canonical NVIDIA_API_KEY_<N> name")
    return "issue" if index % 2 else "service"


def select_secret_name(
    config: Mapping[str, object] | None,
    secrets: Mapping[str, object],
    queue: str,
    discriminator: int = 0,
) -> str:
    """Вернуть имя секрета запрошенной очереди; значений в ответе/ошибках нет."""
    if queue not in _QUEUES:
        raise ValueError("queue must be issue or service")
    if discriminator < 0:
        raise ValueError("discriminator must be >= 0")
    nvidia = _nvidia_config(config)
    if nvidia and str(nvidia["queue"]).strip() != queue:
        raise ValueError("config queue does not match requested queue")
    alias = str(nvidia.get("secret") or "").strip()
    if alias and _secret_value(secrets, alias):
        alias_queue = _alias_queue(alias)
        if alias_queue is not None and alias_queue != queue:
            raise ValueError("config secret alias belongs to another queue")
        return alias
    candidates = _numbered(secrets, queue)
    if candidates:
        return f"NVIDIA_API_KEY_{candidates[discriminator % len(candidates)]}"
    if queue == "issue" and _secret_value(secrets, "NVIDIA_API_KEY"):
        return "NVIDIA_API_KEY"
    expected = "even (Q2)" if queue == "service" else "odd/base (Q1)"
    raise ValueError(f"no available NVIDIA secret for queue {queue}; expected {expected}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="fah.config.yml")
    parser.add_argument("--queue", choices=_QUEUES, required=True)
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
            config = yaml.safe_load(_read_config_text(Path(args.config)))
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
