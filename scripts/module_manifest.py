#!/usr/bin/env python3
"""Переиспользуемый fail-closed валидатор манифестов модулей-плагинов (P8.1).

Контракт (уточнение владельца 2026-12-11): модуль = отдельный репо-плагин,
база = core/work/verify/manage-settings, ``fah-connection`` — шина: события
сначала пишутся в event-store, затем читаются console/модулями. Модуль
подключается динамически через ``modules.json`` без правок ядра, поэтому
манифест и registry валидируются ОДНИМ контрактом — этим модулем. Ни `name`,
ни пути, ни имена секретов не захардкожены: любой лист (fah-connection,
будущие fah-console/fah-chronicle и пользовательские плагины) использует
те же функции.

Контракт ``module.yml`` (YAML, верхний уровень — строго этот набор ключей):

  name             str, обязателен: ``^[a-z0-9][a-z0-9_-]{1,62}$``.
  kind             str, обязателен: ``connector`` | ``ui`` | ``workflow``.
  entrypoint       str, обязателен: безопасный относительный posix-путь
                   внутрь репо модуля (файл обязан существовать). Абсолютные
                   пути, ``..``, ``.``, ``\\``, ``./``-префикс, Windows-диск
                   и выход за корень модуля (в т.ч. через symlink) — ошибка.
  enabled          bool, опционален, default ``true``.
  subscribe        list[str], опционален, default ``[]``: имена событий шины
                   ``^[a-z0-9][a-z0-9._-]{0,126}$``; в подписке разрешён
                   хвостовой wildcard-сегмент ``.*`` (например ``telegram.*``).
  publish          list[str], опционален, default ``[]``: только точные имена
                   событий, wildcard запрещён (публикуют конкретное событие).
  required_secrets list[str], опционален, default ``[]``: ТОЛЬКО имена
                   ``^[A-Z][A-Z0-9_]*$``. Значения запрещены и вылавливаются
                   секрет-сканом; их в окружение кладёт шина/раннер, модуль
                   сам значения не декларирует.
  healthcheck      обязателен; одна из форм (выбор за модулем):
                     * строка ИЛИ ``{type: command, command: str}`` —
                       shell-строка БЕЗ интерполяций: ``$``, backtick,
                       перевод строки и упоминание имён required_secrets
                       запрещены (подставлять окружение в healthcheck
                       запрещено контрактом);
                     * ``{type: command, argv: [str, ...]}`` — исполнение
                       без shell, интерполяции невозможны по построению;
                     * ``{type: http, url, expect_status?=200,
                       timeout_seconds?=5}`` — url только http/https, без
                       userinfo и секретоподобных query-параметров;
                     * ``{type: tcp, host, port, timeout_seconds?=5}``.

Fail-closed (всё перечисленное — ModuleManifestError): неизвестные ключи
верхнего уровня; ключи-не-строки; неправильные типы (в т.ч. ``enabled:
"true"``-строки вместо bool); секретоподобные поля и значения на ЛЮБОЙ
глубине (ключи token/api_key/password/secret/auth/...; встроенные значения
ghp_…/sk-…/xox…/AKIA…/Bearer …; секреты в query URL); traversal-пути и выход
за корень модуля; небезопасный healthcheck; дубликаты YAML-ключей; дубликаты
в списках; файлы больше MAX_*_BYTES; вложенность глубже MAX_SCAN_DEPTH.

ЗДЕСЬ НЕТ сетевых вызовов и НЕТ запуска entrypoint/healthcheck — только
чтение и валидация. Запуск — зона ответственности шины (fah-connection),
которая к этому валидатору обязана добавить собственный sandbox.

Registry ``modules.json`` (JSON, рядом с ним лежат манифесты):

  version   int, опционален, default 1; допустимо ровно 1 или 2 (bool,
            строка и null отвергаются).
  modules   list, обязателен (может быть пустым); элемент:
              name      str, как name манифеста; для локально проверяемого
                        манифеста обязан совпадать с именем в module.yml;
              repo      str ``owner/repo``: owner 1-39 символов, сегменты
                        не ``.``/``..``, подстрока ``..`` запрещена;
              manifest  str, опционален, default ``module.yml`` — безопасный
                        относительный путь к module.yml(yaml) без traversal,
                        абсолютных путей и ``\\``;
              sha       str, ТОЛЬКО version 2, опционален: точный commit
                        ``^[0-9a-f]{40}$``, не all-zero (null/int/короткий/
                        uppercase не hex отвергаются). В version 1 запрещён;
              enabled   bool, опционален, default ``true`` (disabled-модуль
                        остаётся в registry валидной записью).
  Уникальность: name всегда; в version 2 — (repo, manifest), в version 1 —
  repo (два модуля одного репо с разными manifest в v2 допустимы).

  В version 2 манифест проверяется локально, только если он есть рядом с
  registry или каталог модуля передан в ``validate_modules_registry(...,
  module_dirs={name: path})``; иначе запись возвращается с ``remote=true``,
  ``kind=null`` и warning в CLI (sha при этом всё равно валидируется).
  Возвращаемые записи version 2 всегда содержат ``sha`` и ``remote``.
  Неизвестные ключи, дубликаты JSON-ключей и выход манифеста за корень
  каталога модуля/registry — ошибки.

CLI: ``python3 -m scripts.module_manifest <module.yml | modules.json>`` —
печатает нормализованный результат, exit 1 при ошибке валидации.

Схема-зеркало для внешних инструментов и редакторов:
scripts/module_manifest.schema.json (JSON Schema draft-07; схема registry —
``#/definitions/modulesRegistry``). Авторитетен python-валидатор; тест
tests/test_module_manifest.py держит схему и код в согласии.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:  # в core — общий HarnessError; vendored-копии (fah-connection, листья)
    from scripts.common import HarnessError  # type: ignore[attr-defined,no-redef]
except ImportError:  # pragma: no cover - standalone-использование без core
    class HarnessError(RuntimeError):
        """Локальная замена scripts.common.HarnessError."""


class ModuleManifestError(HarnessError):
    """Fail-closed ошибка валидации module.yml или modules.json."""


# --- Контракт манифеста -----------------------------------------------------

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")
SECRET_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
# Имя события шины: точное имя (publish) или база для wildcard-подписки.
EVENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,126}$")
# Подписка: то же + хвостовой wildcard-сегмент ``.*`` (telegram.*).
EVENT_SUBSCRIBE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,126}(\.\*)?$")
# owner/repo: owner ограничен 39 символами (лимит GitHub), repo-часть 100.
REPO_OWNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,38}$")
REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
REPO_RE = re.compile(
    rf"^{REPO_OWNER_RE.pattern[1:-1]}/{REPO_NAME_RE.pattern[1:-1]}$"
)
# Точный commit модуля в registry v2: полный lowercase hex, не all-zero.
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ZERO_SHA = "0" * 40
# Имя файла манифеста в registry: фиксировано контрактом, traversal запрещён.
REGISTRY_MANIFEST_RE = re.compile(
    r"^(?!.*(?:^|/)\.\.(?:/|$))(?:[A-Za-z0-9_.@+-]+/)*module\.(?:yml|yaml)$"
)

KINDS = ("connector", "ui", "workflow")

ALLOWED_TOP_KEYS = frozenset(
    {
        "name",
        "kind",
        "entrypoint",
        "enabled",
        "subscribe",
        "publish",
        "required_secrets",
        "healthcheck",
    }
)
REQUIRED_TOP_KEYS = ("name", "kind", "entrypoint", "healthcheck")

ALLOWED_REGISTRY_KEYS = frozenset({"version", "modules"})
REGISTRY_VERSIONS = (1, 2)
ALLOWED_REGISTRY_ENTRY_KEYS: dict[int, frozenset[str]] = {
    1: frozenset({"name", "repo", "manifest", "enabled"}),
    2: frozenset({"name", "repo", "manifest", "sha", "enabled"}),
}

MAX_MANIFEST_BYTES = 256 * 1024
MAX_REGISTRY_BYTES = 1024 * 1024
MAX_SCAN_DEPTH = 24
MAX_LIST_ITEMS = 64
MAX_ENTRYPOINT_LENGTH = 512
MAX_TIMEOUT_SECONDS = 30.0
DEFAULT_TIMEOUT_SECONDS = 5.0

# Секретоподобные КЛЮЧИ (любая глубина). ``required_secrets`` — единственное
# разрешённое исключение (это имена, не значения).
_SECRET_KEY_RE = re.compile(
    r"(?i)(?<![a-z0-9])"
    r"(?:api[_-]?key|apikey|passw(?:or)?d|secret|token|private[_-]?key|"
    r"access[_-]?key|credential|bearer|auth)"
    r"(?![a-z0-9])"
)

# Встроенные секретоподобные ЗНАЧЕНИЯ (любая строка в документе): паттерны
# реальных токенов/ключей и "имя=значение"/query-параметры с секретом.
_SECRET_VALUE_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{15,}\b"),
    re.compile(r"\bnpm_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{15,}\b"),
    re.compile(
        r"(?i)\b(?:api[_-]?key|apikey|token|password|passwd|secret|"
        r"access[_-]?token)\b\s*[:=]\s*\S{6,}"
    ),
    re.compile(
        r"(?i)[?&](?:token|api[_-]?key|apikey|secret|password|access[_-]?token)="
    ),
)


# --- Внутренние помощники ---------------------------------------------------


def _yaml():  # type: ignore[no-untyped-def]
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover
        raise ModuleManifestError(f"PyYAML: {exc}") from exc
    return yaml


def _load_yaml_strict(text: str) -> Any:
    """safe_load + отказ от дубликатов ключей (PyYAML молча схлопывает их)."""
    yaml = _yaml()

    class _StrictLoader(yaml.SafeLoader):
        pass

    def _construct_mapping(loader: Any, node: Any, deep: bool = False) -> Any:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            key = getattr(key_node, "value", key_node)
            if key in seen:
                raise yaml.YAMLError(f"duplicate mapping key {key!r}")
            seen.add(key)
        return yaml.SafeLoader.construct_mapping(loader, node, deep)

    _StrictLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
    )
    return yaml.load(text, Loader=_StrictLoader)


def _read_text(path: Path, limit: int) -> str:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ModuleManifestError(f"{path}: не читается: {exc}") from exc
    if len(raw) > limit:
        raise ModuleManifestError(
            f"{path}: файл слишком большой ({len(raw)} > {limit} байт, fail-closed)"
        )
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ModuleManifestError(f"{path}: не UTF-8: {exc}") from exc


def _scan_no_secrets(node: Any, where: str, depth: int = 0) -> None:
    """Секретоподобные ключи/значения запрещены на ЛЮБОЙ глубине (fail-closed)."""
    if depth > MAX_SCAN_DEPTH:
        raise ModuleManifestError(
            f"{where}: вложенность глубже {MAX_SCAN_DEPTH} (fail-closed)"
        )
    if isinstance(node, dict):
        for key, value in node.items():
            if not isinstance(key, str):
                raise ModuleManifestError(f"{where}: ключ YAML не строка: {key!r}")
            if key.lower() != "required_secrets" and _SECRET_KEY_RE.search(key):
                raise ModuleManifestError(
                    f"{where}: запрещённое секретоподобное поле {key!r} "
                    "(значения секретов в манифесте запрещены; только имена "
                    "в required_secrets)"
                )
            _scan_no_secrets(value, f"{where}.{key}", depth + 1)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _scan_no_secrets(item, f"{where}[{index}]", depth + 1)
    elif isinstance(node, str):
        for pattern in _SECRET_VALUE_PATTERNS:
            if pattern.search(node):
                raise ModuleManifestError(
                    f"{where}: строка похожа на встроенный секрет "
                    f"({pattern.pattern!r}; fail-closed)"
                )


def _string_list(value: Any, field: str, where: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ModuleManifestError(f"{where}: {field} должен быть списком строк")
    if len(value) > MAX_LIST_ITEMS:
        raise ModuleManifestError(
            f"{where}: {field}: больше {MAX_LIST_ITEMS} элементов (fail-closed)"
        )
    dupes = sorted({item for item in value if value.count(item) > 1})
    if dupes:
        raise ModuleManifestError(f"{where}: {field}: дубликаты: {', '.join(dupes)}")
    return list(value)


def _string_list_pattern(
    value: Any, field: str, where: str, pattern: re.Pattern[str], hint: str
) -> list[str]:
    items = _string_list(value, field, where)
    for item in items:
        if not pattern.fullmatch(item):
            raise ModuleManifestError(
                f"{where}: {field}: недопустимый элемент {item!r} ({hint})"
            )
    return items


def _int_field(
    value: Any, field: str, where: str, low: int, high: int, default: int
) -> int:
    if value is None:
        return default
    # bool — подкласс int: явно отсекаем, иначе enabled/1 проскочит.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ModuleManifestError(f"{where}: {field} должен быть целым числом")
    if not low <= value <= high:
        raise ModuleManifestError(f"{where}: {field} вне диапазона {low}..{high}")
    return value


def _timeout_field(value: Any, where: str) -> float:
    if value is None:
        return DEFAULT_TIMEOUT_SECONDS
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ModuleManifestError(f"{where}: timeout_seconds должен быть числом")
    timeout = float(value)
    if not 0 < timeout <= MAX_TIMEOUT_SECONDS:
        raise ModuleManifestError(
            f"{where}: timeout_seconds вне диапазона (0, {MAX_TIMEOUT_SECONDS}]"
        )
    return timeout


def _validate_command(command: str, where: str, secrets: list[str]) -> None:
    """Shell-строка healthcheck: интерполяции и секреты запрещены контрактом."""
    if not isinstance(command, str) or not command.strip():
        raise ModuleManifestError(f"{where}: command должен быть непустой строкой")
    if "\x00" in command or "\n" in command or "\r" in command:
        raise ModuleManifestError(
            f"{where}: command не должен содержать перевод строки/NUL "
            "(многословные команды — через argv)"
        )
    if "$" in command:
        raise ModuleManifestError(
            f"{where}: '$' в healthcheck-команде запрещён — интерполяция "
            "окружения (в т.ч. секретов) недопустима (fail-closed)"
        )
    if "`" in command:
        raise ModuleManifestError(
            f"{where}: backtick в healthcheck-команде запрещён (fail-closed)"
        )
    for secret in secrets:
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(secret)}(?![A-Za-z0-9_])", command):
            raise ModuleManifestError(
                f"{where}: healthcheck ссылается на секрет {secret} — "
                "healthcheck не имеет доступа к секретам (fail-closed)"
            )


def _validate_http(hc: dict[str, Any], where: str) -> dict[str, Any]:
    unknown = sorted(set(hc) - {"type", "url", "expect_status", "timeout_seconds"})
    if unknown:
        raise ModuleManifestError(
            f"{where}: неизвестные ключи http-healthcheck: {', '.join(unknown)}"
        )
    url = hc.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ModuleManifestError(f"{where}: http-healthcheck требует url (строка)")
    if any(ch.isspace() for ch in url):
        raise ModuleManifestError(f"{where}: url не должен содержать пробелов")
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise ModuleManifestError(f"{where}: невалидный url: {exc}") from exc
    if parts.scheme not in ("http", "https"):
        raise ModuleManifestError(
            f"{where}: url должен быть http/https, пришёл {parts.scheme!r}"
        )
    if not parts.netloc:
        raise ModuleManifestError(f"{where}: url без хоста: {url!r}")
    if "@" in parts.netloc:
        raise ModuleManifestError(
            f"{where}: userinfo (логин:пароль) в url запрещён (fail-closed)"
        )
    expect_status = _int_field(
        hc.get("expect_status"), "expect_status", where, 100, 599, 200
    )
    timeout = _timeout_field(hc.get("timeout_seconds"), where)
    return {
        "type": "http",
        "url": url,
        "expect_status": expect_status,
        "timeout_seconds": timeout,
    }


def _validate_tcp(hc: dict[str, Any], where: str) -> dict[str, Any]:
    unknown = sorted(set(hc) - {"type", "host", "port", "timeout_seconds"})
    if unknown:
        raise ModuleManifestError(
            f"{where}: неизвестные ключи tcp-healthcheck: {', '.join(unknown)}"
        )
    host = hc.get("host")
    if (
        not isinstance(host, str)
        or not re.fullmatch(r"[A-Za-z0-9._-]{1,253}", host)
        or ".." in host
    ):
        raise ModuleManifestError(
            f"{where}: tcp-healthcheck требует host (имя хоста/IP без пробелов)"
        )
    port = _int_field(hc.get("port"), "port", where, 1, 65535, 0)
    if port == 0:
        raise ModuleManifestError(f"{where}: tcp-healthcheck требует port (1..65535)")
    timeout = _timeout_field(hc.get("timeout_seconds"), where)
    return {"type": "tcp", "host": host, "port": port, "timeout_seconds": timeout}


def _validate_healthcheck(
    value: Any, where: str, secrets: list[str]
) -> dict[str, Any]:
    if value is None:
        raise ModuleManifestError(
            f"{where}: healthcheck обязателен (command-строка, argv, http или tcp)"
        )
    if isinstance(value, str):
        _validate_command(value, where, secrets)
        return {"type": "command", "command": value}
    if not isinstance(value, dict):
        raise ModuleManifestError(
            f"{where}: healthcheck должен быть строкой или mapping, пришёл "
            f"{type(value).__name__}"
        )
    hc_type = value.get("type")
    if not isinstance(hc_type, str):
        raise ModuleManifestError(f"{where}: healthcheck требует type (строка)")
    if hc_type == "command":
        unknown = sorted(set(value) - {"type", "command", "argv"})
        if unknown:
            raise ModuleManifestError(
                f"{where}: неизвестные ключи command-healthcheck: "
                f"{', '.join(unknown)}"
            )
        command, argv = value.get("command"), value.get("argv")
        if (command is None) == (argv is None):
            raise ModuleManifestError(
                f"{where}: command-healthcheck требует ровно одно из "
                "command / argv"
            )
        if command is not None:
            _validate_command(command, where, secrets)
            return {"type": "command", "command": command}
        if (
            not isinstance(argv, list)
            or not argv
            or any(not isinstance(item, str) or not item for item in argv)
            or len(argv) > MAX_LIST_ITEMS
        ):
            raise ModuleManifestError(
                f"{where}: argv должен быть непустым списком непустых строк"
            )
        return {"type": "command", "argv": list(argv)}
    if hc_type == "http":
        return _validate_http(value, where)
    if hc_type == "tcp":
        return _validate_tcp(value, where)
    raise ModuleManifestError(
        f"{where}: неизвестный тип healthcheck {hc_type!r} "
        "(допустимо: command, http, tcp)"
    )


def _validate_entrypoint(value: Any, module_dir: Path, where: str) -> str:
    """Безопасный относительный путь внутрь репо модуля, файл существует."""
    if not isinstance(value, str) or not value.strip():
        raise ModuleManifestError(f"{where}: entrypoint должен быть непустой строкой")
    if len(value) > MAX_ENTRYPOINT_LENGTH:
        raise ModuleManifestError(
            f"{where}: entrypoint длиннее {MAX_ENTRYPOINT_LENGTH} символов"
        )
    if "\x00" in value:
        raise ModuleManifestError(f"{where}: NUL в entrypoint (fail-closed)")
    if "\\" in value:
        raise ModuleManifestError(
            f"{where}: обратные слэши в entrypoint запрещены: {value!r}"
        )
    if re.match(r"^[A-Za-z]:", value):
        raise ModuleManifestError(
            f"{where}: Windows-путь в entrypoint запрещён: {value!r}"
        )
    if value.startswith(("/", "./")) or PurePosixPath(value).is_absolute():
        raise ModuleManifestError(
            f"{where}: entrypoint должен быть относительным путём без "
            f"'./'-префикса: {value!r}"
        )
    parts = PurePosixPath(value).parts
    if not parts or any(part in ("..", ".") for part in parts):
        raise ModuleManifestError(
            f"{where}: traversal в entrypoint запрещён: {value!r}"
        )
    root = module_dir.resolve()
    target = (module_dir / value).resolve()
    if root not in target.parents:
        raise ModuleManifestError(
            f"{where}: entrypoint {value!r} выходит за пределы модуля "
            "(traversal/symlink, fail-closed)"
        )
    if not target.is_file():
        raise ModuleManifestError(
            f"{where}: файл entrypoint {value!r} не найден в модуле ({target})"
        )
    return value


# --- Публичный API ----------------------------------------------------------


def load_module_manifest(path: str | Path) -> dict[str, Any]:
    """Прочитать и провалидировать ``module.yml``; вернуть нормализованный dict.

    Fail-closed: любое отклонение от контракта (см. docstring модуля) —
    ModuleManifestError. Никаких сетевых вызовов и запуска entrypoint.
    """
    path = Path(path)
    where = str(path)
    text = _read_text(path, MAX_MANIFEST_BYTES)
    try:
        data = _load_yaml_strict(text)
    except ModuleManifestError:
        raise
    except Exception as exc:  # noqa: BLE001 - yaml.YAMLError и прочее
        raise ModuleManifestError(f"{where}: invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ModuleManifestError(
            f"{where}: верхний уровень манифеста должен быть mapping, пришёл "
            f"{type(data).__name__}"
        )
    for key in data:
        if not isinstance(key, str):
            raise ModuleManifestError(f"{where}: ключ манифеста не строка: {key!r}")

    _scan_no_secrets(data, where)

    unknown = sorted(set(data) - ALLOWED_TOP_KEYS)
    if unknown:
        raise ModuleManifestError(
            f"{where}: неизвестные ключи манифеста: {', '.join(unknown)} "
            "(fail-closed)"
        )
    missing = [key for key in REQUIRED_TOP_KEYS if key not in data]
    if missing:
        raise ModuleManifestError(
            f"{where}: отсутствуют обязательные ключи: {', '.join(missing)}"
        )

    name = data["name"]
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ModuleManifestError(
            f"{where}: name {name!r} не подходит под {NAME_RE.pattern}"
        )
    kind = data["kind"]
    if not isinstance(kind, str) or kind not in KINDS:
        raise ModuleManifestError(
            f"{where}: kind {kind!r} не из {', '.join(KINDS)}"
        )
    module_dir = path.resolve().parent
    entrypoint = _validate_entrypoint(data["entrypoint"], module_dir, where)
    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ModuleManifestError(
            f"{where}: enabled должен быть bool (true/false), пришёл "
            f"{type(enabled).__name__}"
        )
    subscribe = _string_list_pattern(
        data.get("subscribe", []),
        "subscribe",
        where,
        EVENT_SUBSCRIBE_RE,
        "имя события шины, хвостовой wildcard '.*' разрешён",
    )
    publish = _string_list_pattern(
        data.get("publish", []),
        "publish",
        where,
        EVENT_NAME_RE,
        "точное имя события шины, wildcard запрещён",
    )
    required_secrets = _string_list_pattern(
        data.get("required_secrets", []),
        "required_secrets",
        where,
        SECRET_NAME_RE,
        "только ИМЯ секрета [A-Z][A-Z0-9_]*, никаких значений",
    )
    healthcheck = _validate_healthcheck(data["healthcheck"], where, required_secrets)
    return {
        "name": name,
        "kind": kind,
        "entrypoint": entrypoint,
        "enabled": enabled,
        "subscribe": subscribe,
        "publish": publish,
        "required_secrets": required_secrets,
        "healthcheck": healthcheck,
    }


def _no_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ModuleManifestError(f"дубликат JSON-ключа {key!r} (fail-closed)")
        result[key] = value
    return result


def _validate_repo(value: Any, where: str) -> str:
    """``owner/repo``: owner 1-39, сегменты не ``.``/``..``, без ``..``."""
    hint = (
        "owner/repo, owner 1-39 символов [A-Za-z0-9_.-], без '..' и "
        "сегментов '.'/'..'"
    )
    if not isinstance(value, str) or not REPO_RE.fullmatch(value):
        raise ModuleManifestError(f"{where}: repo {value!r} не подходит ({hint})")
    owner, name = value.split("/")
    if ".." in value or owner in (".", "..") or name in (".", ".."):
        raise ModuleManifestError(f"{where}: repo {value!r} не подходит ({hint})")
    return value


def _validate_registry_manifest_rel(value: Any, where: str) -> str:
    """Относительный путь к module.yml(yaml) внутри каталога модуля."""
    hint = (
        "относительный путь к module.yml(yaml) без '..', абсолютных путей "
        "и обратных слэшей"
    )
    if (
        not isinstance(value, str)
        or not value
        or "\\" in value
        or value.startswith("/")
        or re.match(r"^[A-Za-z]:", value)
        or not REGISTRY_MANIFEST_RE.fullmatch(value)
    ):
        raise ModuleManifestError(f"{where}: manifest {value!r} не подходит ({hint})")
    return value


def _validate_registry_sha(value: Any, where: str) -> str:
    """Точный commit SHA для registry v2 (fail-closed)."""
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise ModuleManifestError(
            f"{where}: sha {value!r} должен быть строкой из 40 lowercase hex "
            f"({SHA_RE.pattern})"
        )
    if value == ZERO_SHA:
        raise ModuleManifestError(f"{where}: sha не может быть all-zero")
    return value


def _resolve_local_manifest(
    registry_dir: Path,
    manifest_rel: str,
    module_dir: Path | None,
    where: str,
) -> Path | None:
    """Локальный манифест рядом с registry/в каталоге модуля или None (remote)."""
    registry_dir = registry_dir.resolve()
    if module_dir is None:
        base = registry_dir
    else:
        # Относительный module_dir якорится на каталог registry, а не на cwd;
        # resolve() приводит и symlinked-каталог к реальному пути, чтобы
        # containment ниже сравнивал реальные пути, а не разные их написания.
        base = (registry_dir / module_dir).resolve()
    candidate = (base / manifest_rel).resolve()
    if candidate != base and base not in candidate.parents:
        raise ModuleManifestError(
            f"{where}: манифест {manifest_rel!r} выходит за пределы каталога "
            f"{base} (traversal/symlink, fail-closed)"
        )
    if candidate.is_file():
        return candidate
    if module_dir is not None:
        # Каталог модуля передан явно: отсутствие манифеста там — ошибка.
        raise ModuleManifestError(f"{where}: манифест не найден: {candidate}")
    return None


def validate_modules_registry(
    path: str | Path, module_dirs: dict[str, str | Path] | None = None
) -> list[dict[str, Any]]:
    """Прочитать и провалидировать ``modules.json``; вернуть нормализованный список.

    Каждая запись проверяется на структуру/типы и уникальность (name; в v2 —
    (repo, manifest), в v1 — repo). В version 1 манифест обязан лежать рядом с
    registry и загружается тем же ``load_module_manifest``: имя в манифесте
    обязано совпадать с именем записи. В version 2 манифест проверяется, если
    он есть рядом с registry или каталог модуля передан в ``module_dirs``;
    иначе запись возвращается как remote (kind/manifest_path = None), а sha
    валидируется всегда. Fail-closed, без сети и запуска.
    """
    path = Path(path)
    where = str(path)
    text = _read_text(path, MAX_REGISTRY_BYTES)
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicate_json_keys)
    except ModuleManifestError:
        raise
    except (json.JSONDecodeError, ValueError) as exc:
        raise ModuleManifestError(f"{where}: invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ModuleManifestError(
            f"{where}: верхний уровень registry должен быть объектом, пришёл "
            f"{type(data).__name__}"
        )
    unknown = sorted(set(data) - ALLOWED_REGISTRY_KEYS)
    if unknown:
        raise ModuleManifestError(
            f"{where}: неизвестные ключи registry: {', '.join(unknown)} (fail-closed)"
        )
    version = data.get("version", 1)
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version not in REGISTRY_VERSIONS
    ):
        raise ModuleManifestError(f"{where}: version должен быть целым 1 или 2")
    modules = data.get("modules")
    if modules is None:
        raise ModuleManifestError(f"{where}: нет ключа modules")
    if not isinstance(modules, list):
        raise ModuleManifestError(f"{where}: modules должен быть списком")
    if len(modules) > MAX_LIST_ITEMS:
        raise ModuleManifestError(
            f"{where}: modules больше {MAX_LIST_ITEMS} записей (fail-closed)"
        )
    if module_dirs is not None and not isinstance(module_dirs, dict):
        raise ModuleManifestError(
            f"{where}: module_dirs должен быть объектом name -> каталог модуля"
        )

    registry_dir = path.resolve().parent
    seen_names: set[str] = set()
    seen_repos: set[str] = set()
    seen_repo_manifests: set[tuple[str, str]] = set()
    result: list[dict[str, Any]] = []
    for index, entry in enumerate(modules):
        entry_where = f"{where}: modules[{index}]"
        if not isinstance(entry, dict):
            raise ModuleManifestError(
                f"{entry_where}: запись должна быть объектом, пришёл "
                f"{type(entry).__name__}"
            )
        if version == 1 and "sha" in entry:
            raise ModuleManifestError(
                f"{entry_where}: sha допустим только в registry version 2"
            )
        unknown = sorted(set(entry) - ALLOWED_REGISTRY_ENTRY_KEYS[version])
        if unknown:
            raise ModuleManifestError(
                f"{entry_where}: неизвестные ключи записи: {', '.join(unknown)}"
            )
        name = entry.get("name")
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            raise ModuleManifestError(
                f"{entry_where}: name {name!r} не подходит под {NAME_RE.pattern}"
            )
        repo = _validate_repo(entry.get("repo"), entry_where)
        manifest_rel = _validate_registry_manifest_rel(
            entry.get("manifest", "module.yml"), entry_where
        )
        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ModuleManifestError(
                f"{entry_where}: enabled должен быть bool, пришёл "
                f"{type(enabled).__name__}"
            )
        sha = (
            _validate_registry_sha(entry["sha"], entry_where)
            if "sha" in entry
            else None
        )
        if name in seen_names:
            raise ModuleManifestError(f"{where}: дубликат модуля name={name!r}")
        if version == 1:
            if repo in seen_repos:
                raise ModuleManifestError(f"{where}: дубликат модуля repo={repo!r}")
            seen_repos.add(repo)
        else:
            key = (repo, manifest_rel)
            if key in seen_repo_manifests:
                raise ModuleManifestError(
                    f"{where}: дубликат модуля repo={repo!r} "
                    f"manifest={manifest_rel!r}"
                )
            seen_repo_manifests.add(key)
        seen_names.add(name)

        module_dir = None
        if version == 2 and module_dirs is not None and name in module_dirs:
            module_dir = Path(module_dirs[name])
        manifest_path = _resolve_local_manifest(
            registry_dir, manifest_rel, module_dir, entry_where
        )
        if manifest_path is None:
            if version == 1:
                raise ModuleManifestError(
                    f"{entry_where}: манифест не найден: "
                    f"{(registry_dir / manifest_rel).resolve()}"
                )
            # v2 remote-запись: манифеста локально нет, kind не проверить.
            result.append(
                {
                    "name": name,
                    "repo": repo,
                    "manifest": manifest_rel,
                    "sha": sha,
                    "remote": True,
                    "enabled": enabled,
                    "kind": None,
                    "manifest_path": None,
                }
            )
            continue
        manifest = load_module_manifest(manifest_path)
        if manifest["name"] != name:
            raise ModuleManifestError(
                f"{entry_where}: имя в манифесте ({manifest['name']!r}) не "
                f"совпадает с именем записи registry ({name!r})"
            )
        item: dict[str, Any] = {
            "name": name,
            "repo": repo,
            "manifest": manifest_rel,
            "enabled": enabled,
            "kind": manifest["kind"],
            "manifest_path": str(manifest_path),
        }
        if version == 2:
            item["sha"] = sha
            item["remote"] = False
        result.append(item)
    return result


def main(argv: list[str] | None = None) -> int:
    """CLI: нормализованный манифест/registry на stdout, exit 1 при ошибке."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] in ("-h", "--help"):
        print(
            "usage: python3 -m scripts.module_manifest <module.yml | modules.json>",
            file=sys.stderr,
        )
        return 2
    path = Path(args[0])
    try:
        if path.suffix in (".yml", ".yaml"):
            payload: Any = load_module_manifest(path)
        elif path.suffix == ".json":
            payload = validate_modules_registry(path)
            for entry in payload:
                if entry.get("remote"):
                    print(
                        f"warning: модуль {entry['name']!r}: манифест "
                        f"{entry['manifest']!r} недоступен локально (remote) — "
                        "kind не проверен; передайте module_dirs для проверки",
                        file=sys.stderr,
                    )
        else:
            print(
                f"error: ожидался module.yml (.yml/.yaml) или modules.json "
                f"(.json), пришёл {path}",
                file=sys.stderr,
            )
            return 2
    except ModuleManifestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
