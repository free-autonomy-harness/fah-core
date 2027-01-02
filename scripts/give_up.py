#!/usr/bin/env python3
"""Operator trigger терминального safe exit ``harness:give-up`` (#200, slice 1).

Единственный доверенный путь ручного give-up вне ``record_stagnation``:
workflow ``core / give-up`` (``workflow_dispatch``, только main) вызывает
``publish.run.give_up_issue``. Гейты fail-closed и стоят ДО создания GitHub
клиента и любых мутаций:

- actor == ``HARNESS_OPERATOR`` (vars; пустая переменная — отказ);
- issue — положительное целое, reason — непустой;
- необязательный head pin: если задан, checkout HEAD обязан совпасть точно.

Повторный запуск идемпотентен: ``give_up_issue`` при уже стоящем лейбле только
дочищает lifecycle-лейблы/slot, а этот CLI завершается 0, когда live-labels
подтверждают terminal (успех и повтор не различимы намеренно). Terminal state
не является обычным failure: publish/dispatch/retry после него запрещены,
поэтому safe exit не превращается в очередь повторных попыток.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publish.run import give_up_issue  # noqa: E402
from scripts.common import (  # noqa: E402
    GIVE_UP_LABEL,
    GitHub,
    env,
    live_issue_labels,
    repo_full_for_owner,
)

HEAD_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def operator_allowed(actor: str | None, operator: str | None) -> bool:
    """Actor-гейт: оба значения непусты и совпадают точно (fail-closed)."""
    actor_text = str(actor or "").strip()
    operator_text = str(operator or "").strip()
    return bool(actor_text and operator_text) and actor_text == operator_text


def validate_head_pin(expected: str | None, actual: str | None) -> None:
    """Пустой pin допустим; непустой обязан быть 40 lowercase hex и совпасть."""
    pin = str(expected or "").strip()
    if not pin:
        return
    if not HEAD_SHA_RE.match(pin):
        raise ValueError("expected_head_sha must be 40 lowercase hex characters")
    if str(actual or "").strip() != pin:
        raise ValueError(
            f"head pin mismatch: expected {pin}, actual {str(actual or '').strip() or '<empty>'}"
        )


def current_head_sha() -> str:
    """HEAD чекаута (доверенного main) для проверки pin; ошибка — ValueError."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"cannot resolve checkout HEAD for head pin: {exc}") from exc
    return result.stdout.strip()


def cancel_clients_for(repo: str) -> dict[str, GitHub] | None:
    """Cancel-only клиенты operator trigger из ``GIVE_UP_CANCEL_TOKEN``.

    Workflow ``core / give-up`` выдаёт отдельный узкий токен
    (``permission-actions: write``, репозитории — только кандидаты отмены
    slice 2: этот core-репо, work-репо и manage-репо из fah.config.yml).
    Основной токен шага он не сужает и не расширяет: тот по-прежнему
    нужен give-up для issues/variables.  Токен пуст (шаг токена упал
    fail-soft или env не задан) — ``None``: отмена идёт прежним
    ``core``-клиентом и cross-repo 403 честно ляжет в лог/progress,
    не откатывая terminal.
    """
    token = env("GIVE_UP_CANCEL_TOKEN").strip()
    if not token or "/" not in repo:
        return None
    owner = repo.split("/", 1)[0]
    # Имена cancel-кандидатов — из fah.config.yml (роли work/manage), не
    # литералами: rename manage = правка конфига + пина, список кандидатов
    # не разъезжается с canonical_repo().
    return {
        repo: GitHub(token),
        repo_full_for_owner(owner, "work"): GitHub(token),
        repo_full_for_owner(owner, "manage"): GitHub(token),
    }


def _run_url(repo: str) -> str | None:
    server = (env("GITHUB_SERVER_URL") or "https://github.com").rstrip("/")
    run_id = env("GITHUB_RUN_ID")
    if not run_id:
        return None
    return f"{server}/{repo}/actions/runs/{run_id}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issue", required=True, help="номер issue в core-репо")
    parser.add_argument("--reason", required=True, help="причина give-up (непустая)")
    parser.add_argument("--expected-head-sha", default="", help="опциональный exact pin HEAD main")
    parser.add_argument("--actor", default=None, help="github actor (по умолчанию env)")
    parser.add_argument("--operator", default=None, help="HARNESS_OPERATOR (по умолчанию env)")
    args = parser.parse_args(argv)

    actor = args.actor or env("ACTOR") or env("GITHUB_ACTOR")
    operator = args.operator or env("HARNESS_OPERATOR")
    if not operator_allowed(actor, operator):
        print(
            "give-up denied: actor does not match HARNESS_OPERATOR (fail-closed)",
            file=sys.stderr,
        )
        return 2

    try:
        issue = int(str(args.issue).strip())
    except (TypeError, ValueError):
        print(f"give-up denied: invalid issue {args.issue!r}", file=sys.stderr)
        return 2
    if issue <= 0:
        print("give-up denied: issue must be positive", file=sys.stderr)
        return 2
    if not str(args.reason or "").strip():
        print("give-up denied: reason must not be blank", file=sys.stderr)
        return 2
    try:
        pin = str(args.expected_head_sha or "").strip()
        validate_head_pin(pin, current_head_sha() if pin else None)
    except ValueError as exc:
        print(f"give-up denied: {exc}", file=sys.stderr)
        return 2

    repo = env("GITHUB_REPOSITORY", required=True)
    api = GitHub()
    give_up_issue(
        api,
        repo,
        issue,
        str(args.reason),
        run_url=_run_url(repo),
        cancel_clients=cancel_clients_for(repo),
    )
    # give_up_issue возвращает 1 и при успехе, и при отказе (контракт
    # record_stagnation). Для operator trigger истина — live-label после
    # вызова: лейбл есть только при состоявшемся terminal (при ошибке записи
    # give_up_issue его откатывает).
    try:
        live = live_issue_labels(api, repo, issue)
    except Exception as exc:  # noqa: BLE001 — без подтверждения не зелёный
        print(f"give-up not confirmed for #{issue}: live labels unavailable ({exc})", file=sys.stderr)
        return 1
    if GIVE_UP_LABEL not in live:
        print(f"give-up failed for #{issue}: {GIVE_UP_LABEL} is not set", file=sys.stderr)
        return 1
    print(f"issue #{issue}: {GIVE_UP_LABEL} confirmed (idempotent)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
