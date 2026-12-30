#!/usr/bin/env python3
"""Валидатор манифеста бенчмарка (fail-closed, без сети и без запуска).

Контракт ``bench.json`` (JSON, верхний уровень — строго этот набор ключей):

  bench_id        str, обязателен: ``^[a-z0-9][a-z0-9_-]{1,62}$``.
  schema_version  int, обязателен, пока только 1.
  base_sha        str, обязателен: 40 символов шестнадцатеричного git-SHA.
  model           объект, обязателен; внутри ровно ``name`` (str, не пустая).
  seed            int, обязателен (bool не проходит).
  lab_dir         str, обязателен: путь ТОЛЬКО внутри ``.harness-state/...``
                  (относительный, без traversal, без абсолютных путей).
  verify          объект, обязателен; внутри ровно ``command`` (str, не пустая).
  tasks           список, обязателен; элемент:
                    task_id   str, обязателен, уникален внутри tasks;
                    file      str, обязателен: путь к файлу задания
                              (относительный, без traversal);
                    pin       объект, опционален (явный null не допускается —
                              fail-closed; отсутствие ключа = нет пина):
                              sha256 str — 64 hex-символов (хеш промпта);
                              k      int — обязан быть равен 1.

Fail-closed (всё перечисленное — BenchManifestError): неизвестные ключи на
любом уровне, неверные типы (в т.ч. ``seed: "1"``-строки вместо int и
явный ``pin: null``), дубликаты task_id, отсутствующие обязательные
поля, некорректные SHA/хеши, traversal-пути, ``k != 1``,
слишком глубокая вложенность JSON.

ЗДЕСЬ НЕТ сетевых вызовов и НЕТ запуска verify-команды — только чтение и
валидация. Запуск — зона ответственности вызовающего кода.
"""
from __future__ import annotations

import errno
import json
import os
import re
import stat
import sys
from pathlib import Path, PurePosixPath
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:  # в core — общий HarnessError; standalone-использование без core
    from scripts.common import HarnessError  # type: ignore[attr-defined,no-redef]
except ImportError:  # pragma: no cover - standalone-использование без core
    class HarnessError(RuntimeError):
        """Локальная замена scripts.common.HarnessError."""


class BenchManifestError(HarnessError):
    """Fail-closed ошибка валидации bench.json."""


# --- Константы контракта -----------------------------------------------------

BENCH_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")
SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
PIN_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

ALLOWED_TOP_KEYS = frozenset(
    {"bench_id", "schema_version", "base_sha", "model", "seed", "lab_dir", "verify", "tasks"}
)
REQUIRED_TOP_KEYS = (
    "bench_id",
    "schema_version",
    "base_sha",
    "model",
    "seed",
    "lab_dir",
    "verify",
    "tasks",
)

SCHEMA_VERSION = 1
LAB_DIR_PREFIX = ".harness-state/"

ALLOWED_MODEL_KEYS = frozenset({"name"})
ALLOWED_VERIFY_KEYS = frozenset({"command"})
ALLOWED_TASK_KEYS = frozenset({"task_id", "file", "pin"})
ALLOWED_PIN_KEYS = frozenset({"sha256", "k"})

MAX_TASKS = 1024
MAX_STRING_LENGTH = 4096


# --- Внутренние помощтели ----------------------------------------------------


def _no_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise BenchManifestError(f"дубликат JSON-ключа {key!r} (fail-closed)")
        result[key] = value
    return result


def _require_str(value: Any, field: str, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BenchManifestError(f"{where}: {field} должен быть непустой строкой")
    if len(value) > MAX_STRING_LENGTH:
        raise BenchManifestError(
            f"{where}: {field} длиннее {MAX_STRING_LENGTH} символов (fail-closed)"
        )
    return value


def _require_int(
    value: Any, field: str, where: str, low: int | None = None, high: int | None = None
) -> int:
    # bool — подкласс int: явно отсекаем.
    if isinstance(value, bool) or not isinstance(value, int):
        raise BenchManifestError(f"{where}: {field} должен быть целым числом")
    if low is not None and value < low:
        raise BenchManifestError(f"{where}: {field} меньше {low} (fail-closed)")
    if high is not None and value > high:
        raise BenchManifestError(f"{where}: {field} больше {high} (fail-closed)")
    return value


def _check_no_traversal(value: str, field: str, where: str) -> str:
    """Путь безопасен: относительный, без '..', '.', абсолютных путей и обратных слэшей."""
    if "\x00" in value:
        raise BenchManifestError(f"{where}: NUL в {field} (fail-closed)")
    if "\\" in value:
        raise BenchManifestError(
            f"{where}: обратные слэши в {field} запрещены: {value!r}"
        )
    if re.match(r"^[A-Za-z]:", value):
        raise BenchManifestError(
            f"{where}: Windows-путь в {field} запрещён: {value!r}"
        )
    if value.startswith(("/", "./")) or PurePosixPath(value).is_absolute():
        raise BenchManifestError(
            f"{where}: {field} должен быть относительным путём без './'-префикса: "
            f"{value!r}"
        )
    parts = PurePosixPath(value).parts
    if not parts or any(part in ("..", ".") for part in parts):
        raise BenchManifestError(f"{where}: traversal в {field} запрещён: {value!r}")
    return value


def _only_allowed_keys(data: Any, allowed: frozenset[str], where: str) -> None:
    if not isinstance(data, dict):
        raise BenchManifestError(
            f"{where}: должен быть объектом, пришёл {type(data).__name__}"
        )
    for key in data:
        if not isinstance(key, str):
            raise BenchManifestError(f"{where}: ключ не строка: {key!r}")
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise BenchManifestError(
            f"{where}: неизвестные ключи: {', '.join(unknown)} (fail-closed)"
        )


# --- Публичный API -----------------------------------------------------------


def validate_bench_manifest(data: Any) -> dict[str, Any]:
    """Провалидировать распарсенный bench.json; вернуть нормализованный dict.

    Fail-closed: любое отклонение от контракта — BenchManifestError.
    """
    where = "bench.json"

    _only_allowed_keys(data, ALLOWED_TOP_KEYS, where)
    missing = [key for key in REQUIRED_TOP_KEYS if key not in data]
    if missing:
        raise BenchManifestError(
            f"{where}: отсутствуют обязательные ключи: {', '.join(missing)}"
        )

    bench_id = _require_str(data["bench_id"], "bench_id", where)
    if not BENCH_ID_RE.fullmatch(bench_id):
        raise BenchManifestError(
            f"{where}: bench_id {bench_id!r} не подходит под {BENCH_ID_RE.pattern}"
        )

    schema_version = _require_int(
        data["schema_version"], "schema_version", where
    )
    if schema_version != SCHEMA_VERSION:
        raise BenchManifestError(
            f"{where}: schema_version поддерживается только {SCHEMA_VERSION}, "
            f"пришёл {schema_version} (fail-closed)"
        )

    base_sha = _require_str(data["base_sha"], "base_sha", where)
    if not SHA_RE.fullmatch(base_sha):
        raise BenchManifestError(
            f"{where}: base_sha {base_sha!r} должен быть 40-символьным "
            f"шестнадцатеричным git-SHA (fail-closed)"
        )

    model = data["model"]
    _only_allowed_keys(model, ALLOWED_MODEL_KEYS, f"{where}.model")
    if "name" not in model:
        raise BenchManifestError(f"{where}.model: отсутствует обязательное поле name")
    model_name = _require_str(model["name"], "name", f"{where}.model")

    seed = _require_int(data["seed"], "seed", where, low=0)

    lab_dir = _require_str(data["lab_dir"], "lab_dir", where)
    _check_no_traversal(lab_dir, "lab_dir", where)
    if not lab_dir.startswith(LAB_DIR_PREFIX):
        raise BenchManifestError(
            f"{where}: lab_dir {lab_dir!r} должен быть внутри "
            f"{LAB_DIR_PREFIX.rstrip('/')}/ (fail-closed)"
        )
    if lab_dir.endswith("/"):
        raise BenchManifestError(
            f"{where}: lab_dir {lab_dir!r} не должен заканчиваться на '/' "
            f"(fail-closed)"
        )

    verify = data["verify"]
    _only_allowed_keys(verify, ALLOWED_VERIFY_KEYS, f"{where}.verify")
    if "command" not in verify:
        raise BenchManifestError(
            f"{where}.verify: отсутствует обязательное поле command"
        )
    verify_command = _require_str(
        verify["command"], "command", f"{where}.verify"
    )

    tasks_raw = data["tasks"]
    if not isinstance(tasks_raw, list):
        raise BenchManifestError(
            f"{where}: tasks должен быть списком, пришёл {type(tasks_raw).__name__}"
        )
    if len(tasks_raw) > MAX_TASKS:
        raise BenchManifestError(
            f"{where}: tasks больше {MAX_TASKS} элементов (fail-closed)"
        )
    if not tasks_raw:
        raise BenchManifestError(f"{where}: tasks не должен быть пустым (fail-closed)")

    seen_task_ids: set[str] = set()
    tasks: list[dict[str, Any]] = []
    for index, task in enumerate(tasks_raw):
        task_where = f"{where}: tasks[{index}]"
        _only_allowed_keys(task, ALLOWED_TASK_KEYS, task_where)
        if "task_id" not in task:
            raise BenchManifestError(f"{task_where}: отсутствует обязательное поле task_id")
        if "file" not in task:
            raise BenchManifestError(f"{task_where}: отсутствует обязательное поле file")
        task_id = _require_str(task["task_id"], "task_id", task_where)
        if not BENCH_ID_RE.fullmatch(task_id):
            raise BenchManifestError(
                f"{task_where}: task_id {task_id!r} не подходит под {BENCH_ID_RE.pattern}"
            )
        task_file = _require_str(task["file"], "file", task_where)
        _check_no_traversal(task_file, "file", task_where)

        if task_id in seen_task_ids:
            raise BenchManifestError(f"{where}: дубликат task_id {task_id!r}")
        seen_task_ids.add(task_id)

        task_entry: dict[str, Any] = {"task_id": task_id, "file": task_file}
        # fail-closed: явный "pin": null — нарушение типа, а не «нет пина»;
        # молчаливое схлопывание делало бы пин неявным.
        if "pin" in task:
            pin = task["pin"]
            _only_allowed_keys(pin, ALLOWED_PIN_KEYS, f"{task_where}.pin")
            if "sha256" not in pin:
                raise BenchManifestError(
                    f"{task_where}.pin: отсутствует обязательное поле sha256"
                )
            if "k" not in pin:
                raise BenchManifestError(
                    f"{task_where}.pin: отсутствует обязательное поле k"
                )
            pin_sha256 = _require_str(pin["sha256"], "sha256", f"{task_where}.pin")
            if not PIN_SHA256_RE.fullmatch(pin_sha256):
                raise BenchManifestError(
                    f"{task_where}.pin: sha256 {pin_sha256!r} должен быть 64 "
                    f"шестнадцатеричных символа (fail-closed)"
                )
            pin_k = _require_int(pin["k"], "k", f"{task_where}.pin")
            if pin_k != 1:
                raise BenchManifestError(
                    f"{task_where}.pin: k должен быть равен 1, пришёл {pin_k} "
                    f"(fail-closed)"
                )
            task_entry["pin"] = {"sha256": pin_sha256, "k": pin_k}

        tasks.append(task_entry)

    return {
        "bench_id": bench_id,
        "schema_version": schema_version,
        "base_sha": base_sha,
        "model": {"name": model_name},
        "seed": seed,
        "lab_dir": lab_dir,
        "verify": {"command": verify_command},
        "tasks": tasks,
    }


MAX_BENCH_MANIFEST_BYTES = MAX_STRING_LENGTH * 64
# O_NOFOLLOW закрывает гонку подмены файла симлинком после lstat-проверки.
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _read_capped(path: Path, max_bytes: int) -> bytes:
    """Прочитать файл не больше max_bytes байт (stat + чтение max_bytes+1).

    bench.json приходит из checkout/PR: симлинк или не обычный файл
    отклоняются до open/read (lstat + O_NOFOLLOW + fstat(S_ISREG), как в
    chronicle._read_regular_nofollow / daily._read_regular_nofollow).
    stat отсекает гигантский файл до open/read; повторная проверка длины
    ловит гонку роста файла после stat. Превышение — BenchManifestError.
    """
    lst = path.lstat()
    if stat.S_ISLNK(lst.st_mode):
        raise OSError(errno.ELOOP, f"{path.name} is a symlink")
    if not stat.S_ISREG(lst.st_mode):
        raise OSError(errno.EINVAL, f"{path.name} is not a regular file")
    size = path.stat().st_size
    if size > max_bytes:
        raise BenchManifestError(
            f"{path}: файл слишком большой ({size} > {max_bytes} байт, fail-closed)"
        )
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"{path.name} is not a regular file")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(max_bytes + 1)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) > max_bytes:
        raise BenchManifestError(
            f"{path}: файл слишком большой (> {max_bytes} байт, fail-closed)"
        )
    return raw


def load_bench_manifest(path: str | Path) -> dict[str, Any]:
    """Прочитать ``bench.json`` из файла и провалидировать (fail-closed)."""
    path = Path(path)
    where = str(path)
    try:
        raw = _read_capped(path, MAX_BENCH_MANIFEST_BYTES)
    except BenchManifestError:
        raise
    except OSError as exc:
        raise BenchManifestError(f"{where}: не читается: {exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BenchManifestError(f"{where}: не UTF-8: {exc}") from exc
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicate_json_keys)
    except BenchManifestError:
        raise
    except (json.JSONDecodeError, ValueError) as exc:
        raise BenchManifestError(f"{where}: invalid JSON: {exc}") from exc
    except RecursionError as exc:
        raise BenchManifestError(
            f"{where}: JSON слишком глубоко вложен (fail-closed)"
        ) from exc
    return validate_bench_manifest(data)


def main(argv: list[str] | None = None) -> int:
    """CLI: нормализованный манифест на stdout, exit 1 при ошибке валидации."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] in ("-h", "--help"):
        print("usage: python3 -m scripts.bench_manifest <bench.json>", file=sys.stderr)
        return 2
    path = Path(args[0])
    if path.suffix != ".json":
        print(
            f"error: ожидался bench.json (.json), пришёл {path}",
            file=sys.stderr,
        )
        return 2
    try:
        payload = load_bench_manifest(path)
    except BenchManifestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
