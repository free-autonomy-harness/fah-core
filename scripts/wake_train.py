#!/usr/bin/env python3
"""fah-core → manage / merge-train: явный wake через repository_dispatch.

Зачем: merge-train (manage-репо харнесса, роль ``manage`` в fah.config.yml)
слушает ``workflow_run completed``
только для workflow СВОЕГО репозитория (``manage / manual-dev-merge``, ``ci``),
плюс ``repository_dispatch producer-complete`` и голодающий ``schedule``
(GitHub коалесцирует ``*/15`` до часов). Событие ``ci``/``verify-pr.yml`` в
fah-core до manage-репо не доходит, поэтому PR ждёт часами следующего тика.
Здесь workflow fah-core сами шлют ``repository_dispatch producer-complete`` в
manage-репо (``POST /repos/{target}/dispatches``) — только сигнал «проснись»:
решения train принимает заново по API, payload исключительно advisory.

Контракт payload продублирован с ``merge_train.producer_complete_payload``:
  repository: ``owner/name`` (PR-репозиторий, здесь fah-core)
  pr:         положительный int
  head_sha:   ровно 40 lowercase hex
  workflow:   необязательная непустая строка (имя workflow-источника, <=200)
  run_id:     необязательный положительный int (id прогона-источника)
Невалидные координаты → POST не отправляется (fail-closed по payload'у).

Fail-soft: ``main()`` всегда возвращает 0; ошибки сети/API/конфига только
логируются (redacted, значения секретов не печатаются). Пустой токен
(``WAKE_TOKEN``) → пропуск с одной строкой лога, без HTTP-вызова.

Target (manage-репо) не захардкожен: env-оверрайд ``HARNESS_MANAGE_REPO``
(конвенция publish/dispatch, полное ``owner/name`` или роль из
``fah.config.yml``) либо ``canonical_repo("manage")`` из fah.config.yml.
Имя события — именованная константа ``PRODUCER_COMPLETE_EVENT`` (+ env
``HARNESS_WAKE_EVENT_TYPE``), лимиты/таймаут — именованные константы/env.

CLI: ``python3 scripts/wake_train.py`` — выполнить wake по env;
``python3 scripts/wake_train.py --print-target`` — вывести ``repo=`` и
``name=`` (для шага resolve, который скоупит App-токен на manage-репо).
"""
from __future__ import annotations

import argparse
import math
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    GitHub,
    canonical_repo,
    redact_text,
)

# Роль manage-репо в fah.config.yml (repos.manage) — без литерала имени.
MANAGE_ROLE = "manage"
# env-оверрайд target'а (та же конвенция, что HARNESS_MANAGE_REPO в
# publish.yml/dispatch.py): полное owner/name или роль из fah.config.yml.
ENV_MANAGE_REPO = "HARNESS_MANAGE_REPO"
# Входные env-и шага wake (значения передаются только через env, не в run).
ENV_TOKEN = "WAKE_TOKEN"
ENV_REPOSITORY = "WAKE_REPOSITORY"
ENV_PR = "WAKE_PR"
ENV_HEAD_SHA = "WAKE_HEAD_SHA"
ENV_WORKFLOW = "WAKE_WORKFLOW"
ENV_RUN_ID = "WAKE_RUN_ID"
ENV_EVENT_TYPE = "HARNESS_WAKE_EVENT_TYPE"
ENV_TIMEOUT = "HARNESS_WAKE_TIMEOUT"

# Событие, которое слушает manage / merge-train (merge_train.py:
# PRODUCER_COMPLETE_ACTION). Именованная константа, не литерал по коду.
PRODUCER_COMPLETE_EVENT = "producer-complete"
DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_TIMEOUT_SECONDS = 120.0
# Лимит поля workflow — контракт merge_train.producer_complete_payload (<=200).
MAX_WORKFLOW_LEN = 200
# Предел цифр в числовых env-полях (защита int() от гигантских строк).
MAX_INT_DIGITS = 32
MAX_LOG_TEXT = 300

REPO_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$"
)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
EVENT_TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class WakeError(ValueError):
    """Ошибка конфигурации/координат wake (fail-closed: POST не шлётся)."""


class WakePayloadError(WakeError):
    """Невалидный payload для producer-complete."""


def _display(value: Any, limit: int = 80) -> str:
    """Безопасное короткое представление значения для лога ошибки."""
    text = repr(value)
    text = CONTROL_RE.sub("", text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _safe_text(value: Any, *, token: str = "", limit: int = MAX_LOG_TEXT) -> str:
    """Redaction-пайплайн для лога: env-секреты, паттерны и явный токен."""
    text = str(value if value is not None else "")
    text = redact_text(text)
    if token:
        text = text.replace(token, "***")
    text = CONTROL_RE.sub("", text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _env_text(environ: Mapping[str, str], name: str) -> str:
    return str(environ.get(name) or "").strip()


def _parse_positive_int(
    raw: Any, field: str, *, required: bool
) -> int | None:
    text = str(raw if raw is not None else "").strip()
    if not text:
        if required:
            raise WakePayloadError(f"{field} не задан")
        return None
    if len(text) > MAX_INT_DIGITS or not re.fullmatch(r"[0-9]+", text):
        raise WakePayloadError(
            f"{field} должен быть положительным целым, получено {_display(raw)}"
        )
    try:
        value = int(text)
    except ValueError as exc:  # pragma: no cover — защита от лимита int()
        raise WakePayloadError(f"{field}: не число") from exc
    if value <= 0:
        raise WakePayloadError(
            f"{field} должен быть положительным целым, получено {_display(raw)}"
        )
    return value


def _timeout_from_env(environ: Mapping[str, str]) -> float:
    raw = _env_text(environ, ENV_TIMEOUT)
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_TIMEOUT_SECONDS
    return min(value, MAX_TIMEOUT_SECONDS)


def resolve_manage_repo(
    environ: Mapping[str, str] | None = None,
    config: Mapping[str, Any] | None = None,
) -> str:
    """Полное имя manage-репо (owner/name) из env-оверрайда или конфига.

    Приоритет: ``HARNESS_MANAGE_REPO`` (полное owner/name — валидируется
    строго; иное имя — роль из fah.config.yml) → ``canonical_repo("manage")``
    (fah.config.yml, сверяется с REPO_ANCHOR-пином). Литерала repo в коде нет.
    """
    env_map: Mapping[str, str] = os.environ if environ is None else environ
    raw = _env_text(env_map, ENV_MANAGE_REPO)
    if raw and "/" in raw:
        if not REPO_RE.fullmatch(raw):
            raise WakeError(
                f"{ENV_MANAGE_REPO}: невалидный repo {_display(raw)}"
            )
        return raw
    role = raw or MANAGE_ROLE
    try:
        if config is None:
            return canonical_repo(role)
        return canonical_repo(role, dict(config) if config else config)
    except ValueError as exc:
        raise WakeError(f"manage repo не разрешён: {exc}") from exc


def build_client_payload(
    *,
    repository: Any,
    pr: Any,
    head_sha: Any,
    workflow: Any = None,
    run_id: Any = None,
) -> dict[str, Any]:
    """Чистая валидация координат → ``client_payload`` producer-complete.

    Строгость зеркалит merge_train.producer_complete_payload: неверный тип
    или форма отклоняют весь payload (train не должен получить мусор).
    """
    if not isinstance(repository, str) or not REPO_RE.fullmatch(repository):
        raise WakePayloadError(
            f"repository должен быть owner/name, получено {_display(repository)}"
        )
    if isinstance(pr, bool) or not isinstance(pr, int) or pr <= 0:
        raise WakePayloadError(
            f"pr должен быть положительным int, получено {_display(pr)}"
        )
    if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha):
        raise WakePayloadError(
            f"head_sha должен быть 40 lowercase hex, получено {_display(head_sha)}"
        )
    client_payload: dict[str, Any] = {
        "repository": repository,
        "pr": pr,
        "head_sha": head_sha,
    }
    if workflow is not None:
        if not isinstance(workflow, str):
            raise WakePayloadError("workflow должен быть строкой")
        clean_workflow = workflow.strip()
        if (
            not clean_workflow
            or len(clean_workflow) > MAX_WORKFLOW_LEN
            or CONTROL_RE.search(clean_workflow)
        ):
            raise WakePayloadError(
                f"workflow: непустая строка <= {MAX_WORKFLOW_LEN} без control "
                f"chars, получено {_display(workflow)}"
            )
        client_payload["workflow"] = clean_workflow
    if run_id is not None:
        if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0:
            raise WakePayloadError(
                f"run_id должен быть положительным int, получено {_display(run_id)}"
            )
        client_payload["run_id"] = run_id
    return client_payload


def build_dispatch_payload(
    *,
    repository: Any,
    pr: Any,
    head_sha: Any,
    workflow: Any = None,
    run_id: Any = None,
    event_type: str = PRODUCER_COMPLETE_EVENT,
) -> dict[str, Any]:
    """Полное тело ``POST /repos/{target}/dispatches`` (чистая функция)."""
    if (
        not isinstance(event_type, str)
        or not EVENT_TYPE_RE.fullmatch(event_type)
    ):
        raise WakePayloadError(
            f"event_type невалиден: {_display(event_type)}"
        )
    return {
        "event_type": event_type,
        "client_payload": build_client_payload(
            repository=repository,
            pr=pr,
            head_sha=head_sha,
            workflow=workflow,
            run_id=run_id,
        ),
    }


def wake_train(
    api: Any,
    *,
    target_repo: str,
    repository: str,
    pr: int,
    head_sha: str,
    workflow: str | None = None,
    run_id: int | None = None,
    event_type: str = PRODUCER_COMPLETE_EVENT,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[bool, str]:
    """Отправить producer-complete в target_repo; НИКОГДА не бросает.

    Возвращает ``(ok, message)``: ``ok=False`` — невалидные координаты или
    ошибка HTTP/API (fail-soft, сообщение redacted); ``ok=True`` — dispatch
    принят (GitHub отвечает 204).
    """
    token = str(getattr(api, "token", "") or "")
    if not token:
        return False, "[wake-train] токен пуст — пропуск (fail-soft)"
    try:
        if not isinstance(target_repo, str) or not REPO_RE.fullmatch(target_repo):
            raise WakePayloadError(
                f"target repo должен быть owner/name, получено {_display(target_repo)}"
            )
        payload = build_dispatch_payload(
            repository=repository,
            pr=pr,
            head_sha=head_sha,
            workflow=workflow,
            run_id=run_id,
            event_type=event_type,
        )
    except WakeError as exc:
        return False, f"[wake-train] пропуск: {_safe_text(exc, token=token)}"
    try:
        api.post(
            f"/repos/{target_repo}/dispatches",
            payload,
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 — fail-soft: wake не роняет CI
        return False, (
            f"[wake-train] dispatch в {target_repo} не принят "
            f"({_safe_text(exc, token=token)}); fail-soft"
        )
    inner = payload["client_payload"]
    wf = inner.get("workflow") or "-"
    return True, (
        f"[wake-train] {payload['event_type']} -> {target_repo} "
        f"(repository={inner['repository']}, pr={inner['pr']}, "
        f"head_sha={inner['head_sha'][:12]}, workflow={wf})"
    )


def _print_target() -> int:
    try:
        target = resolve_manage_repo()
    except Exception as exc:  # noqa: BLE001 — CLI-режим resolve, без секретов
        print(
            f"[wake-train] не удалось определить manage repo: {_safe_text(exc)}",
            file=sys.stderr,
        )
        return 1
    print(f"repo={target}")
    print(f"name={target.split('/', 1)[1]}")
    return 0


def _run_wake() -> int:
    environ = os.environ
    token = _env_text(environ, ENV_TOKEN)
    if not token:
        # Секрет не задан (нет APP_ID/установки App) — тихий пропуск.
        print(
            "[wake-train] WAKE_TOKEN пуст (APP_ID/секрет недоступен) — "
            "пропуск (fail-soft)"
        )
        return 0
    try:
        target_repo = resolve_manage_repo(environ)
    except Exception as exc:  # noqa: BLE001 — fail-soft
        print(
            f"[wake-train] manage repo не разрешён "
            f"({_safe_text(exc, token=token)}) — пропуск (fail-soft)"
        )
        return 0
    try:
        repository = _env_text(environ, ENV_REPOSITORY)
        pr = _parse_positive_int(
            _env_text(environ, ENV_PR), ENV_PR, required=True
        )
        head_sha = _env_text(environ, ENV_HEAD_SHA)
        workflow = _env_text(environ, ENV_WORKFLOW) or None
        run_id = _parse_positive_int(
            _env_text(environ, ENV_RUN_ID), ENV_RUN_ID, required=False
        )
        event_type = (
            _env_text(environ, ENV_EVENT_TYPE) or PRODUCER_COMPLETE_EVENT
        )
        timeout = _timeout_from_env(environ)
        api = GitHub(token)
    except Exception as exc:  # noqa: BLE001 — fail-soft
        print(
            f"[wake-train] пропуск: {_safe_text(exc, token=token)}"
        )
        return 0
    ok, message = wake_train(
        api,
        target_repo=target_repo,
        repository=repository,
        pr=pr if pr is not None else 0,
        head_sha=head_sha,
        workflow=workflow,
        run_id=run_id,
        event_type=event_type,
        timeout=timeout,
    )
    print(message)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа; fail-soft (всегда 0 в режиме wake)."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--print-target",
        action="store_true",
        help="вывести repo= и name= manage-репозитория (для resolve-шага)",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.print_target:
        return _print_target()
    try:
        return _run_wake()
    except Exception as exc:  # noqa: BLE001 — fail-soft по построению
        print(f"[wake-train] fail-soft: {_safe_text(exc)}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
