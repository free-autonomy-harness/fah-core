#!/usr/bin/env python3
"""publish/prepare: чтение и проверка meta.json от work/agent."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import HarnessError, read_json  # noqa: E402


def load_meta(artifact_dir: Path) -> dict[str, Any]:
    path = artifact_dir / "meta.json"
    if not path.exists():
        raise HarnessError(f"artifact meta.json not found in {artifact_dir}")
    try:
        data = read_json(path)
    except (OSError, ValueError, RecursionError) as exc:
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


def _clip(value: Any, limit: int = MAX_ERROR_TEXT) -> str:
    """Короткий безопасный текст внешнего значения для сообщения об ошибке."""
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
        target_matches = str(meta_target) == target
    except RecursionError:
        # Глубокая вложенность внешнего значения: сравнить нечего, это mismatch.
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
    route = meta.get("route")
    if route is not None and not isinstance(route, str):
        raise HarnessError(f"invalid route in meta: {_clip(route, 80)}")
    # model тоже уходит в f-string pr_body: глубокое значение дало бы
    # RecursionError вместо доменной ошибки.
    model = meta.get("model")
    if model is not None and not isinstance(model, str):
        raise HarnessError(f"invalid model in meta: {_clip(model, 80)}")


def load_patch(artifact_dir: Path) -> Path:
    for name in ("patch.diff", "patch"):
        path = artifact_dir / name
        if path.exists() and path.stat().st_size > 0:
            return path
    raise HarnessError(f"patch not found in {artifact_dir}")
