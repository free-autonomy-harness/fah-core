#!/usr/bin/env python3
"""Upsert комментария состояния/плана задачи (harness-state v1).

Действие — изменение комментария: если живой state-комментарий бота уже
есть, он редактируется на месте (PATCH). Новый комментарий создаётся только
первый раз. Это канонический способ записать план, который агент прочитает
в следующей итерации (work/scripts/fetch_issue.py).

Пример:
  python scripts/state.py --repo OWNER/fah-core --issue 10 \
      --state '{"iteration":1,"finished":false,"plan":["шаг 1"],"summary":"", "next":"шаг 1"}'
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    DEFAULT_BOT_LOGIN,
    GitHub,
    HarnessError,
    env,
    normalize_state,
    parse_state_comment,
    upsert_state,
)


MAX_STATE_FILE_BYTES = 1024 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def _read_state_file(path: str) -> str:
    """Прочитать @файл состояния: только обычный файл без symlink/FIFO, с лимитом.

    read_text() следовал symlink (читал чужой файл) и вешал процесс на FIFO;
    не-UTF-8 файл давал сырой UnicodeDecodeError мимо HarnessError.
    """
    p = Path(path)
    try:
        st = p.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file")
        fd = os.open(str(p), os.O_RDONLY | _NOFOLLOW | _NONBLOCK)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                raise OSError("not a regular file")
            if fst.st_size > MAX_STATE_FILE_BYTES:
                raise OSError(
                    f"file too large: {fst.st_size} > {MAX_STATE_FILE_BYTES}"
                )
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(fd, min(65536, MAX_STATE_FILE_BYTES + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > MAX_STATE_FILE_BYTES:
                    raise OSError(f"file too large: > {MAX_STATE_FILE_BYTES}")
        finally:
            os.close(fd)
        return b"".join(chunks).decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        # FileNotFoundError/PermissionError/симлинк/FIFO/не-UTF-8 не должны
        # вылетать трейсбеком мимо harness-ошибки.
        raise HarnessError(f"cannot read state file {path}: {exc}") from exc


def load_state(raw: str) -> dict[str, Any]:
    """--state принимает JSON строку или @путь к файлу."""
    if raw.startswith("@"):
        text = _read_state_file(raw[1:])
    else:
        text = raw
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        # ValueError: JSONDecodeError и лимит 4300 цифр у int; RecursionError:
        # глубокая вложенность. Внешний --state: доменная ошибка, не трейсбек.
        raise HarnessError(f"state is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise HarnessError("state must be a JSON object")
    plan = data.get("plan")
    if plan is not None:
        if not isinstance(plan, list) or not all(isinstance(x, str) for x in plan):
            raise HarnessError("state.plan must be a list of strings")
        data["plan"] = [x.strip() for x in plan if x.strip()]
    if data.get("iteration") is not None:
        try:
            # Та же терпимость, что у normalize_state: "2.0" из модели — это 2.
            data["iteration"] = int(float(data["iteration"]))
        except (TypeError, ValueError, OverflowError) as exc:
            # OverflowError — 1e999 из json.loads парсится в inf.
            raise HarnessError("state.iteration must be an integer") from exc
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/fah-core")
    parser.add_argument("--issue", required=True, type=int)
    parser.add_argument("--state", required=True, help="JSON или @файл с JSON")
    parser.add_argument(
        "--merge",
        action="store_true",
        help="не перезаписывать отсутствующие поля из существующего state",
    )
    args = parser.parse_args(argv)

    api = GitHub()
    state = load_state(args.state)
    comments: list[dict[str, Any]] | None = None
    expected_id: int | None = None
    if args.merge:
        bot = env("HARNESS_BOT_LOGIN") or DEFAULT_BOT_LOGIN
        # Один снапшот на read-modify-write: merge и PATCH смотрят на одни и
        # те же комментарии, второй GET не может подменить базу merge'а.
        comments = api.issue_comments(args.repo, args.issue)
        for comment in reversed(comments):
            author = str((comment.get("user") or {}).get("login") or "")
            if bot and author != bot:
                continue
            previous = parse_state_comment(str(comment.get("body") or ""))
            if previous:
                state = {**previous, **state}
                # compare-and-set: upsert проверит, что самый свежий
                # state-комментарий всё ещё тот, который мы читали.
                if comment.get("id") is not None:
                    expected_id = int(comment["id"])
                break
    # Каноническая форма (finished "да" -> true, iteration "2.0" -> 2, план
    # строкой -> список) до записи: иначе в issue уходит то, что не читается.
    state, warnings = normalize_state(state)
    for warning in warnings:
        print(f"[state] warning: {warning}", file=sys.stderr)
    action = upsert_state(
        api,
        args.repo,
        args.issue,
        state,
        comments=comments,
        expected_comment_id=expected_id,
    )
    print(f"[state] {action} issue #{args.issue}: iteration={state.get('iteration')}, "
          f"plan_steps={len(state.get('plan') or [])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
