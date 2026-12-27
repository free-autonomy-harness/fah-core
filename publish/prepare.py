#!/usr/bin/env python3
"""publish/prepare: чтение и проверка meta.json от work/agent."""
from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import HarnessError  # noqa: E402

# meta.json пишет агент: внешний файл может быть любого размера, реальные
# meta — единицы-десятки КБ. Файл больше 4 МиБ не читается целиком: ошибка
# fail-closed HarnessError (publish переходит в failed, без трейсбека).
MAX_META_BYTES = 4 * 1024 * 1024
# patch.diff не читается в Python до apply, но guard/apply/verify дальше
# читают его как файл: guard rule max_patch_bytes = 2 МиБ, 16 МиБ — запас
# на патч до guard. Больше — fail-closed до git apply/чтения.
MAX_PATCH_BYTES = 16 * 1024 * 1024


class _FileTooLarge(ValueError):
    """Файл артефакта больше допустимого лимита."""


def _read_capped(path: Path, max_bytes: int) -> bytes:
    """Прочитать файл не больше max_bytes байт (stat + чтение max_bytes+1).

    stat отсекает гигантский файл до open/read; повторная проверка длины
    ловит гонку роста файла после stat. Превышение — _FileTooLarge.
    """
    size = path.stat().st_size
    if size > max_bytes:
        raise _FileTooLarge(f"{size} bytes > {max_bytes} bytes")
    with path.open("rb") as fh:
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise _FileTooLarge(f"> {max_bytes} bytes")
    return raw


def load_meta(artifact_dir: Path) -> dict[str, Any]:
    path = artifact_dir / "meta.json"
    if not path.exists():
        raise HarnessError(f"artifact meta.json not found in {artifact_dir}")
    try:
        raw = _read_capped(path, MAX_META_BYTES)
    except _FileTooLarge as exc:
        raise HarnessError(
            f"artifact meta.json too large in {artifact_dir} "
            f"(max {MAX_META_BYTES} bytes): {exc}"
        ) from exc
    except OSError as exc:
        raise HarnessError(f"invalid artifact meta.json in {artifact_dir}: {exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        # ValueError покрывает и JSONDecodeError, и лимит 4300 цифр у int;
        # RecursionError — глубокая вложенность. Это битый внешний файл.
        raise HarnessError(f"invalid artifact meta.json in {artifact_dir}: {exc}") from exc
    if not isinstance(data, dict):
        raise HarnessError("meta.json must be an object")
    return data


# partial — маршруты не завершились, но правки сохранены и патч отдан.
# Такой результат публикуется как PR, но НЕ мержатся автоматически.
PUBLISHABLE_STATUSES = ("success", "partial")

# meta.json пишет агент: его тексты недоверенные и могут быть любого размера.
MAX_ERROR_TEXT = 300

# base_sha уходит аргументом в git: компонент ref ограничен 255 байтами,
# а execve отклоняет один аргумент от 128 KiB (E2BIG, OSError мимо run()).
MAX_BASE_SHA_LEN = 255
# model/route печатаются в логах и теле PR: длинное имя допустимо, полотно нет.
MAX_META_NAME_LEN = 1024

# base_sha уходит refspec'ом в `git fetch origin <base_sha>` и в путь GitHub
# API: ':' превращает аргумент в refspec (`main:refs/heads/x`) и пишет
# локальный ref в одноразовый clone, пробелы/control-символы ломают URL,
# ведущий '-' git разбирает как опцию. Разрешён только безопасный алфавит
# SHA/ref; остальное отклоняется до git/API.
BASE_SHA_RE = re.compile(r"^[A-Za-z0-9._/-]+$")

# str() глубокой вложенности стоит сотни миллисекунд до RecursionError, хотя
# результат всё равно отбрасывается: depth-guard итеративный и ДО str().
MAX_STR_DEPTH = 100


_MISSING = object()


def _too_deep(value: Any, limit: int = MAX_STR_DEPTH) -> bool:
    """Итеративно: превышает ли JSON-значение depth-limit (без str/repr).

    Стек итераторов, а не узлов: память O(depth), а не O(width). Плоский
    список шириной 2M держал в стеке все сиблинги (сотни MiB пика).
    """
    stack: list[tuple[Iterator[Any], int]] = [(iter((value,)), 0)]
    while stack:
        iterator, depth = stack[-1]
        node = next(iterator, _MISSING)
        if node is _MISSING:
            stack.pop()
        elif depth > limit:
            return True
        elif isinstance(node, dict):
            stack.append((iter(node.values()), depth + 1))
        elif isinstance(node, (list, tuple)):
            stack.append((iter(node), depth + 1))
    return False


def _invalid_base_sha(text: str) -> bool:
    """Небезопасный или невалидный ref для git fetch / GitHub API."""
    if not BASE_SHA_RE.fullmatch(text):
        return True
    if text.startswith(("-", "/", ".")) or text.endswith(("/", ".", ".lock")):
        return True
    return ".." in text or "//" in text


def _too_long(value: Any, limit: int) -> bool:
    """Длина скаляра в UTF-8 байтах без str() на гигантском int или глубине.

    Байты, не символы: лимиты (ref-компонент, argv) заданы в байтах.
    """
    if _too_deep(value):
        return True
    try:
        return len(str(value).encode("utf-8")) > limit
    except (ValueError, RecursionError):
        return True


def _clip(value: Any, limit: int = MAX_ERROR_TEXT) -> str:
    """Короткий безопасный текст внешнего значения для сообщения об ошибке."""
    if _too_deep(value):
        return "<unprintable>"
    try:
        text = str(value)
    except (TypeError, ValueError, RecursionError):
        return "<unprintable>"
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _attempts_detail(attempts: Any) -> str:
    """Последние попытки агента; не-список и не-словари из meta игнорируются."""
    if not isinstance(attempts, list):
        return ""
    items = [item for item in attempts[-4:] if isinstance(item, dict)]
    parts = []
    for item in items:
        route = _clip(item.get("route"), 100)
        reason = _clip(item.get("error") or item.get("exit"), 200)
        parts.append(f"{route}: {reason}")
    return _clip("; ".join(parts))


def validate_meta(meta: dict[str, Any], *, target: str, issue: int) -> None:
    meta_target = meta.get("target")
    try:
        # Глубокий target не равен строковому alias: не тратим str() впустую.
        target_matches = not _too_deep(meta_target) and str(meta_target) == target
    except (ValueError, RecursionError):
        # ValueError: int > 4300 цифр; RecursionError: глубокая вложенность.
        # Внешнее значение сравнить не с чем, это mismatch.
        target_matches = False
    if not target_matches:
        raise HarnessError(f"meta target {_clip(meta_target)} != {_clip(target)}")
    try:
        meta_issue = int(meta.get("issue"))
    except (TypeError, ValueError, OverflowError) as exc:
        # OverflowError: JSON 1e999 парсится как inf, int(inf) бросает его.
        raise HarnessError(
            f"invalid issue in meta: {_clip(meta.get('issue'), 80)}"
        ) from exc
    if meta_issue != issue:
        raise HarnessError(f"meta issue {_clip(meta_issue)} != {_clip(issue)}")
    status = _clip(meta.get("status") or "")
    if status not in PUBLISHABLE_STATUSES:
        detail = _attempts_detail(meta.get("attempts"))
        reason = _clip(meta.get("error") or detail or "unknown error")
        raise HarnessError(_clip(f"agent failed: {reason}"))
    if status == "partial" and not (meta.get("files") or []):
        raise HarnessError("partial result carries no files")
    # base_sha/route идут дальше в str(), f-string логов и clone: принимаем
    # только скалярные типы контракта. bool — не SHA, глубокий объект не str.
    base_sha = meta.get("base_sha")
    if isinstance(base_sha, bool) or not isinstance(base_sha, (str, int)):
        raise HarnessError(f"invalid base_sha in meta: {_clip(base_sha, 80)}")
    if not base_sha:
        raise HarnessError("meta.json has no base_sha")
    if _too_long(base_sha, MAX_BASE_SHA_LEN):
        raise HarnessError(
            f"base_sha too long in meta: {_clip(base_sha, 80)} "
            f"(max {MAX_BASE_SHA_LEN} bytes)"
        )
    # base_sha уходит refspec'ом в `git fetch origin <base_sha>` и в путь
    # GitHub API: значение с ведущим "-" git разбирает как опцию (проверено:
    # --upload-pack), ':' делает аргумент refspec'ом (git fetch пишет
    # локальный ref в одноразовый clone), пробелы/control ломают URL.
    # SHA/ref их не содержит, поэтому fail-closed до git/API.
    sha_text = str(base_sha)
    if _invalid_base_sha(sha_text):
        raise HarnessError(f"invalid base_sha in meta: {_clip(base_sha, 80)}")
    route = meta.get("route")
    if route is not None and not isinstance(route, str):
        raise HarnessError(f"invalid route in meta: {_clip(route, 80)}")
    if route is not None and len(route) > MAX_META_NAME_LEN:
        raise HarnessError(
            f"route too long in meta: {len(route)} chars (max {MAX_META_NAME_LEN})"
        )
    # model тоже уходит в f-string pr_body: глубокое значение дало бы
    # RecursionError вместо доменной ошибки.
    model = meta.get("model")
    if model is not None and not isinstance(model, str):
        raise HarnessError(f"invalid model in meta: {_clip(model, 80)}")
    if model is not None and len(model) > MAX_META_NAME_LEN:
        raise HarnessError(
            f"model too long in meta: {len(model)} chars (max {MAX_META_NAME_LEN})"
        )


def load_patch(artifact_dir: Path) -> Path:
    for name in ("patch.diff", "patch"):
        path = artifact_dir / name
        if not path.exists():
            continue
        size = path.stat().st_size
        if size > MAX_PATCH_BYTES:
            raise HarnessError(
                f"patch too large in {artifact_dir}: {name} is {size} bytes "
                f"(max {MAX_PATCH_BYTES} bytes)"
            )
        if size > 0:
            return path
    raise HarnessError(f"patch not found in {artifact_dir}")
