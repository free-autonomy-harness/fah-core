"""Безопасный append-only event-store для `fah-connection` (P8.1).

Хранилище — JSONL без сервера: событие сначала записывается сюда, затем его
читают console и независимые модули. Запись идемпотентна по ``id`` (или
``run_id``), секреты вырезаются по значению и по имени query-параметра.
Никаких сетевых вызовов и запуска модулей здесь нет.

Известные ограничения (найдены ревью, осознанно не менялись):
- ``read_events(limit=N)`` сканирует файл целиком и только потом берёт
  хвост: ранний выход с конца усложнил бы ``after_id`` и подсчёт записей.
- dedup-скан в ``append_event`` линейный по файлу на каждую запись, то есть
  O(n²) на серию append'ов; для небольших локальных store это приемлемо.
- каталог после создания файла не fsync'ается: содержимое файла durable,
  но сама запись каталога может потеряться при падении сразу после создания.

Входные аргументы валидируются на границе доменной ``EventError``: ``path``
— str/os.PathLike (NUL и путь, не кодируемый файловой системой, отвергаются),
``limit`` — int (bool отклоняется, хотя и является подклассом int),
``after_id`` — str или None (None = без фильтра), ключи события — только str.
"""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import math
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA = "fah-event/v1"
_ALLOWED = {
    "schema", "id", "run_id", "type", "title", "detail", "url", "source",
    "received_at",
}
_REQUIRED = ("type", "title")
_SECRET_QUERY = re.compile(
    r"(?i)([?&](?:api_?key|token|access_token|secret|password|key)=)[^&#\s]+"
)
_BEARER = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}")


class EventError(ValueError):
    """Невалидное событие; запись отклонена fail-closed."""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def redact_text(value: str, secret_values: Iterable[str] = ()) -> str:
    """Удалить секреты из текста без изменения безопасной части события."""
    text = str(value)
    if isinstance(secret_values, str):
        # Строка — один секрет, а не итератор символов.
        secret_values = (secret_values,)
    # Полный детерминированный порядок: длинные секреты первыми, при равной
    # длине — лексикографически. `key=len, reverse=True` оставлял равные по
    # длине пересекающиеся секреты в порядке итерации set, то есть от
    # PYTHONHASHSEED: 'abcd' редактировался в '***d' или 'a***', и
    # content-hash id события различался между процессами.
    secrets = {str(item) for item in secret_values}
    secrets.discard("")
    for secret in sorted(secrets, key=lambda item: (-len(item), item)):
        text = text.replace(secret, "***")
    text = _SECRET_QUERY.sub(r"\1***", text)
    return _BEARER.sub(r"\1***", text)


_JSON_SCALARS = (int, float, bool, type(None))


def _redact(value: Any, secret_values: tuple[str, ...]) -> Any:
    """Рекурсивно вырезать секреты из JSON-значений события.

    Обходит ``tuple`` (``json.dumps`` пишет его как массив) и ключи словаря.
    Не-JSON значения (generator, ``set``, ``object()``) отклоняются доменной
    ``EventError`` до записи; generator при этом не исчерпывается.
    Не-конечные float (``NaN``/``Infinity``) тоже отклоняются fail-closed:
    это не валидный JSON, и записывать их как есть нельзя. Коллизия ключей
    после редактирования/приведения к str (``{"SECRET": 1, "***": 2}``)
    даёт ``EventError``, а не тихую потерю ключа со значением.
    """
    if isinstance(value, float) and not math.isfinite(value):
        raise EventError("event contains a non-finite float (NaN/Infinity)")
    if isinstance(value, str):
        return redact_text(value, secret_values)
    if isinstance(value, (list, tuple)):
        return [_redact(item, secret_values) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if isinstance(key, float) and not math.isfinite(key):
                # json.dumps(..., allow_nan=False) отверг бы такой ключ, но
                # мы приводим ключи к str сами: NaN молча стал бы "nan" и
                # записался как обычный строковый ключ.
                raise EventError(
                    "event contains a non-finite float key (NaN/Infinity)"
                )
            if isinstance(key, str):
                key_text = key
            elif key is None or isinstance(key, _JSON_SCALARS):
                # json.dumps допускает такие ключи, приводя их к str;
                # object() дал бы адрес памяти вместо стабильного значения.
                key_text = str(key)
            else:
                raise EventError(
                    f"event contains a non-JSON object key: {type(key).__name__}"
                )
            redacted_key = redact_text(key_text, secret_values)
            if redacted_key in result:
                # Иначе второй ключ молча перезаписал бы первый: в файле
                # осталось бы только одно значение.
                raise EventError(
                    f"event contains keys that collide after redaction: "
                    f"{redacted_key!r}"
                )
            result[redacted_key] = _redact(item, secret_values)
        return result
    if isinstance(value, _JSON_SCALARS):
        return value
    raise EventError(f"event contains a non-JSON value: {type(value).__name__}")


def _decode_line(raw: bytes, *, first: bool = False) -> str | None:
    """Декодировать строку файла строго; ``None`` для невалидного UTF-8.

    Битые байты не заменяются на U+FFFD: внутри JSON-строки замена дала бы
    валидный, но искажённый контент (``"bad\\x80id"`` → ``"bad�id"``), и
    dedup мог бы совпасть с такой искажённой записью. Невалидная строка
    пропускается вызывающим кодом так же, как битый JSON (fail-closed).
    BOM в начале файла отбрасывается, чтобы первая валидная запись не
    терялась.
    """
    try:
        line = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if first and line.startswith("\ufeff"):
        line = line[1:]
    return line


def _ensure_utf8(value: Any, where: str = "event") -> None:
    """Отклонить строки, которые нельзя закодировать в UTF-8 (lone surrogate).

    ``"\\ud800"`` нельзя записать в UTF-8: с ``ensure_ascii=False`` запись
    упала бы сырым ``UnicodeEncodeError``. Доменная ``EventError`` до записи
    лучше, чем строка, которую нельзя прочитать обратно (fail-closed).
    """
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise EventError(
                f"{where} contains a lone surrogate at index {exc.start}"
            ) from exc
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _ensure_utf8(item, f"{where}[{index}]")
    elif isinstance(value, dict):
        for key, item in value.items():
            _ensure_utf8(key, f"{where} key {key!r}")
            _ensure_utf8(item, f"{where}[{key!r}]")


def _store_path(value: str | Path) -> Path:
    """Path, который файловая система сможет закодировать.

    NUL и lone surrogate вне surrogateescape-диапазона дали бы сырой
    ``ValueError``/``UnicodeEncodeError`` из ``open()``/``lstat()``:
    ``Path("\\ud800").open()`` не кодируется в UTF-8. Доменная ``EventError``
    до обращения к диску лучше сырого исключения. ``os.fsencode`` повторяет
    ровно канон файловой системы: U+DC80..U+DCFF снова становятся исходными
    байтами и остаются легальным путём.
    """
    try:
        target = Path(value)
    except TypeError as exc:
        # Path(None/5/bytes) бросает сырой TypeError: путь должен быть
        # str или os.PathLike, чей __fspath__ возвращает str.
        raise EventError(
            f"event store path must be str or path-like, "
            f"got {type(value).__name__}"
        ) from exc
    text = str(target)
    if "\0" in text:
        raise EventError(f"event store path contains NUL byte: {target!r}")
    try:
        os.fsencode(text)
    except UnicodeEncodeError as exc:
        raise EventError(
            f"event store path cannot be encoded for the filesystem: {target!r}"
        ) from exc
    return target


_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _symlink_error(target: Path) -> EventError:
    return EventError(f"event store path is a symlink: {target}")


def _wrap_fd(fd: int, target: Path, mode: str, action: str):
    """Обернуть fd в файл; не-regular файл (симлинк уже отсечён) — ошибка."""
    try:
        st = os.fstat(fd)
    except OSError as exc:
        try:
            os.close(fd)
        except OSError:
            pass
        raise EventError(
            f"{action} event store {target}: {exc.strerror or exc}"
        ) from exc
    if not stat.S_ISREG(st.st_mode):
        try:
            os.close(fd)
        except OSError:
            pass
        raise EventError(
            f"{action} event store {target}: not a regular file"
        )
    try:
        return os.fdopen(fd, mode)
    except OSError as exc:
        try:
            os.close(fd)
        except OSError:
            pass
        raise EventError(
            f"{action} event store {target}: {exc.strerror or exc}"
        ) from exc


def _open_store(target: Path, mode: str):
    """Открыть event-store или поднять доменную ошибку вместо OSError.

    Симлинк (валидный или битый) отвергается до открытия: open() пошёл бы по
    нему и append дописал бы JSON в цель вне store. O_NOFOLLOW закрывает гонку
    подмены на симлинк после проверки, S_ISREG — каталог/FIFO/устройство.
    """
    if target.is_symlink():
        raise _symlink_error(target)
    try:
        fd = os.open(
            target,
            os.O_RDWR | os.O_CREAT | os.O_APPEND | _NOFOLLOW,
            0o666,
        )
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _symlink_error(target) from exc
        raise EventError(
            f"cannot open event store {target}: {exc.strerror or exc}"
        ) from exc
    return _wrap_fd(fd, target, mode, "cannot open")


def _open_store_read(target: Path):
    """Открыть event-store на чтение; ``None`` для отсутствующего файла."""
    if target.is_symlink():
        raise _symlink_error(target)
    try:
        fd = os.open(target, os.O_RDONLY | _NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _symlink_error(target) from exc
        raise EventError(
            f"cannot read event store {target}: {exc.strerror or exc}"
        ) from exc
    return _wrap_fd(fd, target, "rb", "cannot read")


def _is_finite_json(value: Any) -> bool:
    """Нет ли в значении не-конечных float (``NaN``/``Infinity``).

    ``json.loads`` принимает нестрогие константы ``NaN``/``Infinity``/
    ``-Infinity`` (а ``1e999`` разбирается в ``inf``), хотя writer их
    запрещает через ``allow_nan=False``. Такая строка не может быть нашей
    записью, и отдавать её читателю нельзя: downstream снова получит
    невалидный JSON.
    """
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(
            _is_finite_json(key) and _is_finite_json(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return all(_is_finite_json(item) for item in value)
    return True


def _is_valid_event(item: Any) -> bool:
    """Валидна ли строка файла для read_events (тот же критерий в dedup-скане).

    Dedup обязан сравнивать только те записи, которые read_events вернёт:
    иначе append по id из строки без schema/битым id вернул бы created=False,
    а событие потерялось бы (его никто не прочитает).
    """
    if not isinstance(item, dict) or item.get("schema") != SCHEMA or not item.get("id"):
        return False
    try:
        _ensure_utf8(item)
        if not _is_finite_json(item):
            return False
    except (EventError, RecursionError):
        # JSON-escape "\ud800", глубокая вложенность и прочие нечитаемые
        # записи: read_events их пропускает; dedup не должен считать их
        # существующим событием.
        return False
    return True


def _event_id(event: dict[str, Any]) -> str:
    run_id = str(event.get("run_id") or "").strip()
    if run_id:
        return f"run:{run_id}:{event['type']}"
    canonical = json.dumps(
        {key: event.get(key) for key in ("type", "title", "detail", "url", "source")},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def append_event(
    path: str | Path,
    event: dict[str, Any],
    *,
    secret_values: Iterable[str] = (),
) -> tuple[dict[str, Any], bool]:
    """Добавить событие; вернуть ``(record, created)``.

    Повтор с тем же ``id`` возвращает уже записанное событие с ``created=False``.
    Неизвестные поля и пустые ``type``/``title`` отклоняются до записи.
    """
    if not isinstance(event, dict):
        raise EventError("event must be a JSON object")
    if not all(isinstance(key, str) for key in event):
        # sorted(set(event) - _ALLOWED) на смеси str/int/object дал бы сырой
        # TypeError, а str(object()) — недетерминированный адрес памяти.
        raise EventError("event field names must be strings")
    unknown = sorted(set(event) - _ALLOWED)
    if unknown:
        raise EventError(f"unknown event fields: {', '.join(unknown)}")
    for field in _REQUIRED:
        value = event.get(field)
        if not isinstance(value, str):
            # .strip() ниже: не-str дал бы сырой AttributeError.
            raise EventError(f"event.{field} must be a string")
        if not value.strip():
            raise EventError(f"event.{field} must be non-empty")
    if event.get("schema") not in (None, SCHEMA):
        raise EventError(f"event.schema must be {SCHEMA}")
    for field in ("id", "received_at"):
        value = event.get(field)
        if value is not None and not isinstance(value, str):
            # str(object()) записал бы адрес памяти: недетерминированный id.
            raise EventError(f"event.{field} must be a string")
    if event.get("run_id") is not None:
        try:
            run_id = str(event["run_id"]).strip()
        except ValueError as exc:  # огромный int: лимит int→str в CPython
            raise EventError("event.run_id must contain only digits") from exc
        # str.isdigit() принимает и не-ASCII цифры ("١٢٣", "²"): id вида
        # run:١٢٣:t не совпал бы с after_id/dedup по ASCII-записи. Только
        # ASCII-цифры; strip — тот же канон, что у _event_id.
        if not (run_id.isascii() and run_id.isdigit()):
            raise EventError("event.run_id must contain only digits")

    # secret_values может быть генератором: _redact вызывает redact_text на
    # каждом строковом поле, и без материализации он исчерпался бы на первом.
    # str() каждого секрета вызывается ровно один раз здесь: stateful
    # __str__ иначе перевычислялся бы на каждом поле и его позднее значение
    # могло утечь в запись неотредактированным. Обычная строка — один
    # секрет, а не итератор символов.
    # Ошибка итератора или __str__ (RuntimeError и т.п.) — невалидный вход,
    # а не сырое исключение из append_event: оборачиваем в доменную EventError.
    try:
        if isinstance(secret_values, str):
            secret_values = (secret_values,)
        secret_values = tuple(str(item) for item in secret_values)
    except EventError:
        raise
    except Exception as exc:
        raise EventError(f"secret_values could not be read: {exc}") from exc
    try:
        # Ключи верхнего уровня — фиксированная схема (уже проверена по
        # _ALLOWED), а не данные: редактировать их нельзя. Иначе
        # secret_values=["type"] превращал ключ в "***", и последующий
        # record["type"] падал бы сырым KeyError вместо записи события.
        record = {
            key: _redact(value, secret_values) for key, value in event.items()
        }
        _ensure_utf8(record)
    except EventError:
        raise
    except RecursionError as exc:
        raise EventError("event is nested too deeply") from exc
    except (ValueError, TypeError) as exc:
        # Например, str() огромного int-ключа словаря внутри detail.
        raise EventError(f"event is not JSON serializable: {exc}") from exc
    record["schema"] = SCHEMA
    record["type"] = record["type"].strip()
    record["title"] = record["title"].strip()
    try:
        # id/received_at уже провалидированы как str (или отсутствуют).
        record["id"] = record.get("id") or _event_id(record)
        record["received_at"] = record.get("received_at") or utcnow()
        payload = (
            json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False)
            + "\n"
        ).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise EventError(f"event is not UTF-8 encodable: {exc}") from exc
    except RecursionError as exc:
        raise EventError("event is nested too deeply") from exc
    except (ValueError, TypeError, AttributeError) as exc:
        # Огромный int в событии (лимит int→str), set/object() и прочие
        # не-JSON значения: доменная EventError вместо сырых ошибок.
        raise EventError(f"event is not JSON serializable: {exc}") from exc

    target = _store_path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise EventError(
            f"cannot prepare event store {target}: {exc.strerror or exc}"
        ) from exc
    # open/mkdir уже обёрнуты в EventError; ошибки самого I/O (flock, write,
    # flush, fsync, close) тоже не должны утекать сырым OSError: ENOSPC или
    # сбой fsync означают, что событие не записано надёжно.
    try:
        with _open_store(target, "a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                handle.seek(0)
                tail = b""
                for index, raw in enumerate(handle):
                    tail = raw[-1:]
                    line = _decode_line(raw, first=index == 0)
                    if line is None:
                        continue
                    try:
                        existing = json.loads(line)
                    except (ValueError, RecursionError):
                        # JSONDecodeError входит в ValueError; лимит int-строки
                        # и глубокая вложенность тоже означают битую строку.
                        continue
                    if (
                        _is_valid_event(existing)
                        and existing["id"] == record["id"]
                    ):
                        return existing, False
                handle.seek(0, os.SEEK_END)
                if tail and tail != b"\n":
                    # Файл без завершающего перевода строки: иначе новая
                    # запись склеится с последней строкой и обе станут
                    # нечитаемыми.
                    payload = b"\n" + payload
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError as exc:
        raise EventError(
            f"cannot write event store {target}: {exc.strerror or exc}"
        ) from exc
    return record, True


def read_events(
    path: str | Path,
    *,
    limit: int = 50,
    after_id: str | None = "",
) -> list[dict[str, Any]]:
    """Прочитать последние валидные события; битые строки пропускаются.

    Отсутствующий файл (хранилище ещё не создано) даёт ``[]``. Битый
    симлинк и прочие ``OSError`` при открытии (каталог вместо файла, нет
    прав) → доменная ``EventError``, как у ``append_event``: молча пустой
    ответ скрывал бы ошибку пути.

    ``after_id`` сравнивается с id записи строго, без ``str()``: int-id 5
    и ``"5"`` — разные id, ровно как в dedup ``append_event``. Допускается
    только str или None (None — как пустой: без фильтра); иначе bool/int
    молча совпали бы с id: ``after_id=True`` == id 1.

    ``limit`` обязан быть int (bool не считается: ``True == 1`` прошёл бы
    как limit 1): ``limit="5"`` падал на сравнении, а ``limit=1.5`` проходил
    проверку ``< 1`` и падал уже на срезе списка.
    """
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise EventError(f"limit must be an integer, got {type(limit).__name__}")
    if limit < 1:
        raise EventError("limit must be positive")
    if after_id is not None and not isinstance(after_id, str):
        raise EventError(
            f"after_id must be a string, got {type(after_id).__name__}"
        )
    target = _store_path(path)
    handle = _open_store_read(target)
    if handle is None:
        return []
    events: list[dict[str, Any]] = []
    found_after = not after_id
    with handle:
        for index, raw in enumerate(handle):
            line = _decode_line(raw, first=index == 0)
            if line is None:
                continue
            try:
                item = json.loads(line)
            except (ValueError, RecursionError):
                # см. append_event: битая строка пропускается, а не валит чтение.
                continue
            if not _is_valid_event(item):
                continue
            if not found_after:
                if item.get("id") == after_id:
                    found_after = True
                continue
            events.append(item)
    return events[-limit:]
