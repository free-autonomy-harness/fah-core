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


def validate_meta(meta: dict[str, Any], *, target: str, issue: int) -> None:
    if str(meta.get("target")) != target:
        raise HarnessError(f"meta target {meta.get('target')!r} != {target!r}")
    try:
        meta_issue = int(meta.get("issue"))
    except (TypeError, ValueError) as exc:
        raise HarnessError(f"invalid issue in meta: {meta.get('issue')!r}") from exc
    if meta_issue != issue:
        raise HarnessError(f"meta issue {meta_issue} != {issue}")
    status = str(meta.get("status") or "")
    if status not in PUBLISHABLE_STATUSES:
        attempts = meta.get("attempts") or []
        detail = "; ".join(
            f"{a.get('route')}: {a.get('error') or a.get('exit')}" for a in attempts[-4:]
        )
        raise HarnessError(f"agent failed: {meta.get('error') or detail or 'unknown error'}")
    if status == "partial" and not (meta.get("files") or []):
        raise HarnessError("partial result carries no files")
    if not meta.get("base_sha"):
        raise HarnessError("meta.json has no base_sha")


def load_patch(artifact_dir: Path) -> Path:
    for name in ("patch.diff", "patch"):
        path = artifact_dir / name
        if path.exists() and path.stat().st_size > 0:
            return path
    raise HarnessError(f"patch not found in {artifact_dir}")
