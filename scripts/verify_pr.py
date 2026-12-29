#!/usr/bin/env python3
"""Trusted producer статуса `harness/verify` для уже существующего PR.

Модель доверия v3 — три отдельных job в `.github/workflows/verify-pr.yml`
(запускается только с ветки `main`; код, манифест и guard rules —
всегда из доверенного checkout main, не из проверяемого PR):

1. prepare (trusted): валидация PR по exact pin из 40 lowercase hex
   (open, не draft, same-repo — fork отклоняется, base — main/default
   того же репозитория, доверенный author_association; отсутствие поля
   author_association — fail-closed отказ). Код PR не исполняется:
   только clone exact head и guard по staged diff доверенным кодом main
   (git diff/gitleaks читают дерево как данные). Публикует
   внешний `external/verify=pending`, затем dispatch `verify-ref`.
   Outputs: guard_pass, head_sha, base_sha, pending_status_id,
   prepare_started_at (+ plan_json — строгий план без секретов для
   downstream trusted job; это вывод завершённого prepare, код PR на
   него повлиять не может). Идемпотентен: если на exact SHA последний
   harness/verify уже success, фаза ничего не делает
   (already_verified=true, без pending и dispatch). Кап попыток
   (HARNESS_MAX_PRODUCER_ATTEMPTS; пусто/мусор = без капа) считается по
   истории статусов exact SHA в скользящем окне
   HARNESS_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES (default 60, min 1.0).
   Исчерпание капа — non-terminal deferred skip: статус НЕ пишется
   (fail-closed, exit 1, producer_deferred=true), новый head SHA получает
   свежий бюджет, тот же head пересматривается после cooldown.
2. check (без write-токенов вообще; только read-only GH_TOKEN
   окружения workflow): clone exact head, `verify_in_copy` на нём —
   недоверенный код PR исполняется только здесь и только как advisory
   evidence. Результат — строгая JSON-схема в artifact: passing чек —
   ровно name/ok; упавший — name/ok/timeout/detail, где detail это
   редакченный и ограниченный по размеру хвост stdout/stderr (имена
   упавших тестов, без значений секретов). Сам по себе этот результат
   основанием для success НЕ является.
3. report (отдельный job, свежий checkout main, токены только в
   trusted job; запускается при не-cancelled prepare): скачивает
   artifact, строго валидирует схему (неизвестные/лишние поля →
   failure), перепроверяет PR и base_sha из plan против текущего
   base.sha PR, затем требует ВСЁ сразу: guard_pass==true из outputs
   prepare, advisory pass по валидной схеме и свежий
   `external/verify=success` на exact SHA от бота
   `free-autonomy-harness-bot` (id статуса > pending_status_id ИЛИ
   created_at >= prepare_started_at). Только после всех проверок
   постится `harness/verify=success`; при любой ошибке — сначала
   best-effort `harness/verify=failure`, затем exit 1 (fail-closed).

Никаких merge/labels/comments/force: producer только ставит статусы
и (в prepare) диспатчит внешнюю проверку; merge остаётся за
независимым reviewer + trusted merger по тому же exact SHA.
Provenance self-check прежней модели убран: он не доказательство —
доказательством служат guard из prepare, строгая advisory-схема и
свежий external-статус от бота, проверенные до поста success.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from guard.check import check as guard_check  # noqa: E402
from guard.check import load_rules  # noqa: E402
from publish.apply import clone_target  # noqa: E402
from publish.pr import CONTEXT, EXTERNAL_CONTEXT, set_status  # noqa: E402
from publish.run import verify_in_copy  # noqa: E402
from scripts.common import (  # noqa: E402
    GitHub,
    GitHubError,
    HarnessError,
    env,
    git,
    load_target,
    read_json,
    redact_secret_values,
    redact_secrets,
    truncate,
    utcnow,
    write_json,
)

TARGET_ALIAS = "core"
BASE_REF = "main"
# Pin — строго 40 lowercase hex: верхний регистр/пробелы не нормализуем,
# а отказываем fail-closed, чтобы pin из inputs был однозначен.
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# Control characters (включая \n/\r) запрещены в полях плана, попадающих
# в GITHUB_OUTPUT: иначе \n инъецирует новые outputs в доверенный prepare-шаг.
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
PLAN_SCHEMA = "core.verify-pr.plan/v2"
RESULT_SCHEMA = "core.verify-pr.result/v3"
# Свежий external/verify=success обязан быть от нашего бота; GitHub
# отдаёт логин App-бота с суффиксом [bot], допускаем и голое имя.
EXTERNAL_CREATOR_ALLOWLIST = frozenset(
    {"free-autonomy-harness-bot[bot]", "free-autonomy-harness-bot"}
)
# Тот же список, что ALLOWED_TASK_AUTHORS/TRUSTED_BOT_AUTHORS в dispatch:
# участники org и явные боты харнеса.
TRUSTED_AUTHOR_ASSOCIATIONS = frozenset(
    {"OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR"}
)
TRUSTED_BOT_AUTHORS = frozenset(
    {"free-autonomy-harness-bot[bot]", "free-autonomy-harness-settings[bot]"}
)
PLAN_FIELDS = frozenset(
    {
        "schema",
        "target",
        "repo",
        "pr",
        "head_sha",
        "base_sha",
        "base_ref",
        "head_ref",
        "labels",
    }
)
RESULT_FIELDS = frozenset({"schema", "repo", "pr", "head_sha", "base_sha", "checks", "ok"})
CHECK_FIELDS = frozenset({"name", "ok"})
# Упавший чек несёт причину для разбора: явный timeout-флаг и
# санитизированную сводку (redacted хвост вывода, жёсткий лимит).
# Passing чек остаётся строго name/ok — никаких лишних полей.
FAILED_CHECK_FIELDS = frozenset({"name", "ok", "timeout", "detail"})
MAX_CHECK_DETAIL = 2000
MAX_DETAIL_LINES = 25
MAX_DETAIL_LINE = 300
MAX_DETAIL_STDERR = 900
MAX_DETAIL_STDOUT = 600
MAX_FAILED_TEST_NAMES = 8
# Классы failure-статуса producer'а: description всегда несёт ровно один из
# них, чтобы retry-политика решала по статусу, не разбирая свободный текст.
# infra -- сбой окружения/API/внешней проверки (повтор может помочь);
# content -- детерминированный исход по PR/конфигу (повтор не поможет).
ERROR_CLASS_INFRA = "infra"
ERROR_CLASS_CONTENT = "content"
ERROR_CLASSES = (ERROR_CLASS_INFRA, ERROR_CLASS_CONTENT)
_FAILURE_CLASS_RE = re.compile(r"\[(infra|content)\]\s*$")
# common.GitHub.create_status режет description[:140]; класс должен
# пережить эту обрезку, поэтому длину держим сами.
MAX_STATUS_DESCRIPTION = 140
# Бюджет producer-попыток на exact head SHA -- скользящее окно cooldown'а
# (симметрично fah-manage merge.retry). Пусто/мусор/0/отрицательное/NaN/меньше
# минимума -> default 60 минут; минимум 1.0 защищает от tight-loop.
PRODUCER_ATTEMPTS_COOLDOWN_ENV = "HARNESS_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES"
DEFAULT_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES = 60.0
MIN_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES = 1.0


def redact_text(value: Any) -> str:
    """Секреты (env-значения + известные паттерны) вырезаются до печати/усечения."""
    return redact_secret_values(redact_secrets(str(value)))


def _print_stderr(prefix: str, value: Any, *, limit: int = 500) -> None:
    """Печать ошибки в stderr: сначала redaction, затем усечение до limit."""
    print(f"{prefix}{truncate(redact_text(value), limit)}", file=sys.stderr)


class _FailurePosted(HarnessError):
    """HarnessError после уже опубликованного best-effort failure."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.failure_posted = True


class _ProducerDeferred(HarnessError):
    """Non-terminal deferred skip: кап попыток исчерпан, статус НЕ пишется.

    Latest harness/verify на exact SHA остаётся прежним; manage видит
    retryable/исчерпанный бюджет и откладывает повтор до cooldown'а или
    нового head SHA, а не хоронит задачу [content]-классом.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.producer_deferred = True


@contextmanager
def _without_env(*names: str) -> Iterator[None]:
    """Временно убрать имена из окружения (токены не для дочерних процессов)."""
    saved = {name: os.environ.pop(name) for name in names if name in os.environ}
    try:
        yield
    finally:
        os.environ.update(saved)


def _pin(value: Any) -> str:
    pin = str(value or "")
    if not SHA_RE.fullmatch(pin):
        raise HarnessError(
            f"head_sha pin must be a 40-char lowercase hex SHA, got {value!r}"
        )
    return pin


def _norm_sha(value: Any) -> str:
    return str(value or "").strip().lower()


def _repo_full_name(node: Any) -> str:
    if not isinstance(node, dict):
        return ""
    return str(node.get("full_name") or "").strip().lower()


def _pr_author_login(pr: dict[str, Any]) -> str:
    for key in ("user", "author"):
        node = pr.get(key)
        if isinstance(node, dict) and node.get("login"):
            return str(node["login"]).strip().lower()
        if isinstance(node, str) and node.strip():
            return node.strip().lower()
    return ""


def _check_author_trusted(pr: dict[str, Any]) -> str:
    """Доверенный автор; отсутствие author_association — fail-closed."""
    raw = pr.get("author_association")
    if raw is None or not str(raw).strip():
        number = pr.get("number")
        raise HarnessError(
            f"PR #{number}: author_association is missing (fail-closed)"
        )
    association = str(raw).strip().upper()
    if association in TRUSTED_AUTHOR_ASSOCIATIONS:
        return association
    if _pr_author_login(pr) in TRUSTED_BOT_AUTHORS:
        return association
    number = pr.get("number")
    raise HarnessError(
        f"PR #{number}: author association {association!r} is not trusted"
    )


def _pr_labels(pr: dict[str, Any]) -> list[str]:
    labels: set[str] = set()
    for item in pr.get("labels") or []:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
        else:
            name = str(item or "").strip()
        if name:
            labels.add(name)
    return sorted(labels)


def _get_pull(api: Any, repo: str, pr_number: int) -> dict[str, Any]:
    """PR этого репозитория с понятной ошибкой вместо голого 404-стека.

    Номера PR уникальны только внутри репозитория: dispatch verify-pr для
    PR #N ДРУГОГО репо раньше отдавал в лог сырой `GitHub API 404 .../pulls/N`
    (живой инцидент). Явно говорим, что PR в `repo` не существует, и не
    даём принять чужой номер за наш.
    """
    try:
        pr = api.get_pull(repo, pr_number)
    except GitHubError as exc:
        if exc.status == 404:
            raise HarnessError(
                f"PR #{pr_number} does not exist in {repo} (GitHub API 404); "
                "verify-pr only accepts PR numbers of this repository "
                "(PR numbers are per-repository, not global)"
            ) from exc
        raise HarnessError(
            f"cannot read PR #{pr_number} from {repo}: GitHub API {exc.status}"
        ) from exc
    if not isinstance(pr, dict) or not pr:
        raise HarnessError(
            f"PR #{pr_number} does not exist in {repo} (empty API payload)"
        )
    return pr


def validate_pr(
    pr: dict[str, Any],
    *,
    expected_repo: str,
    expected_head_sha: str,
    default_branch: str = BASE_REF,
) -> dict[str, str]:
    """Fail-closed валидация PR против pin.

    Вернуть {head_sha, base_sha, head_ref, base_ref, author_association}.
    """
    pin = _pin(expected_head_sha)
    expected = expected_repo.strip().lower()
    if "/" not in expected:
        raise HarnessError(f"expected repo must be owner/name, got {expected_repo!r}")
    if not isinstance(pr, dict) or not pr:
        raise HarnessError("pull request payload is empty")
    number = pr.get("number")
    if str(pr.get("state") or "").lower() != "open":
        raise HarnessError(f"PR #{number}: state is {pr.get('state')!r}, expected 'open'")
    if pr.get("draft"):
        raise HarnessError(f"PR #{number}: draft PRs are not verified")

    base = pr.get("base") or {}
    allowed_bases = {BASE_REF, str(default_branch or "").strip()}
    allowed_bases.discard("")
    if str(base.get("ref") or "") not in allowed_bases:
        raise HarnessError(
            f"PR #{number}: base ref is {base.get('ref')!r}, "
            f"expected one of {sorted(allowed_bases)!r}"
        )
    if _repo_full_name(base.get("repo")) != expected:
        raise HarnessError(
            f"PR #{number}: base repo is {_repo_full_name(base.get('repo'))!r}, "
            f"expected {expected!r}"
        )

    head = pr.get("head") or {}
    if _repo_full_name(head.get("repo")) != expected:
        raise HarnessError(
            f"PR #{number}: head repo is {_repo_full_name(head.get('repo'))!r}, "
            f"expected same-repo {expected!r} (fork PRs are refused)"
        )
    head_sha = _norm_sha(head.get("sha"))
    if head_sha != pin:
        raise HarnessError(
            f"PR #{number}: head sha {head_sha!r} does not match pinned head_sha {pin!r}"
        )
    base_sha = _norm_sha(base.get("sha"))
    if not SHA_RE.fullmatch(base_sha):
        raise HarnessError(f"PR #{number}: base sha is missing or malformed: {base.get('sha')!r}")
    return {
        "head_sha": head_sha,
        "base_sha": base_sha,
        "head_ref": str(head.get("ref") or ""),
        "base_ref": str(base.get("ref") or ""),
        "author_association": _check_author_trusted(pr),
    }


def stage_pr_diff(repo_dir: Path, *, base_ref: str = BASE_REF) -> Path:
    """Застейджить diff `<base_ref>...HEAD` для guard.check; вернуть файл патча.

    `guard.check` читает `--cached` diff (index против HEAD), поэтому после
    checkout exact head сдвигаем HEAD на merge-base через `reset --soft`:
    index и рабочее дерево остаются head-деревом, staged diff становится
    ровно `merge-base..head` == `<base_ref>...head`.
    """
    proc = git(repo_dir, "merge-base", f"origin/{base_ref}", "HEAD", check=False)
    merge_base = proc.stdout.strip()
    if proc.returncode != 0 or not SHA_RE.fullmatch(merge_base):
        raise HarnessError(
            f"cannot find merge-base of origin/{base_ref} and HEAD in clone: "
            f"{(proc.stderr or '').strip()[:500]}"
        )
    diff = git(repo_dir, "diff", "--binary", f"origin/{base_ref}...HEAD")
    patch_path = repo_dir.parent / "pr-diff.patch"
    patch_path.write_text(diff.stdout, encoding="utf-8")
    git(repo_dir, "reset", "--soft", merge_base)
    return patch_path


def _restore_head(repo_dir: Path, head_sha: str) -> None:
    git(repo_dir, "reset", "--hard", head_sha)


def _manifest_for(
    target: str,
    manifest: dict[str, Any] | None,
    *,
    expected_repo: str = "",
) -> dict[str, Any]:
    if target != TARGET_ALIAS:
        raise HarnessError(
            f"verify-pr producer supports only target {TARGET_ALIAS!r}, got {target!r}"
        )
    data = dict(manifest) if manifest is not None else load_target(target)
    repo = str(data.get("repo") or "")
    if "/" not in repo:
        raise HarnessError(f"target {target}: manifest repo must be owner/name")
    if expected_repo and repo.strip().lower() != expected_repo.strip().lower():
        raise HarnessError(
            f"target {target}: manifest repo is {repo!r}, "
            f"expected plan repo {expected_repo!r}"
        )
    return data


def _default_branch(api: Any, repo: str, fallback: str) -> str:
    """Default branch репозитория по API; без метода/поля — fallback (main)."""
    get_repo = getattr(api, "get_repo", None)
    if callable(get_repo):
        data = get_repo(repo) or {}
        value = str(data.get("default_branch") or "").strip() if isinstance(data, dict) else ""
        if value:
            return value
        return fallback
    getter = getattr(api, "default_branch", None)
    if callable(getter):
        value = str(getter(repo) or "").strip()
        if value:
            return value
    return fallback


def _validate_plan(plan: Any) -> dict[str, Any]:
    """Строгая валидация plan: точный набор полей, без лишних."""
    if not isinstance(plan, dict) or not plan:
        raise HarnessError("verify-pr plan is missing or malformed")
    extra = set(plan) - PLAN_FIELDS
    missing = PLAN_FIELDS - set(plan)
    if extra or missing:
        raise HarnessError(
            f"verify-pr plan fields are invalid: extra={sorted(extra)!r} missing={sorted(missing)!r}"
        )
    if plan.get("schema") != PLAN_SCHEMA:
        raise HarnessError(f"verify-pr plan schema is {plan.get('schema')!r}, expected {PLAN_SCHEMA!r}")
    target = str(plan.get("target") or "")
    if target != TARGET_ALIAS:
        raise HarnessError(f"verify-pr plan target is {target!r}, expected {TARGET_ALIAS!r}")
    repo = str(plan.get("repo") or "").strip()
    if not REPO_RE.fullmatch(repo):
        raise HarnessError(f"verify-pr plan repo must be owner/name, got {plan.get('repo')!r}")
    pr_number = plan.get("pr")
    if not isinstance(pr_number, int) or isinstance(pr_number, bool) or pr_number <= 0:
        raise HarnessError(f"verify-pr plan pr must be a positive int, got {pr_number!r}")
    head_sha = _pin(plan.get("head_sha"))
    base_sha = _norm_sha(plan.get("base_sha"))
    if not SHA_RE.fullmatch(base_sha):
        raise HarnessError(f"verify-pr plan base_sha is malformed: {plan.get('base_sha')!r}")
    base_ref = str(plan.get("base_ref") or "").strip()
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", base_ref)
        or ".." in base_ref
        or base_ref.endswith("/")
    ):
        raise HarnessError(f"verify-pr plan base_ref is malformed: {plan.get('base_ref')!r}")
    if not isinstance(plan.get("head_ref"), str):
        raise HarnessError("verify-pr plan head_ref must be a string")
    if CONTROL_RE.search(plan["head_ref"]):
        raise HarnessError(
            f"verify-pr plan head_ref contains control characters: {plan['head_ref']!r}"
        )
    raw_labels = plan.get("labels")
    if not isinstance(raw_labels, list) or any(not isinstance(x, str) for x in raw_labels):
        raise HarnessError("verify-pr plan labels must be a list of strings")
    for label in raw_labels:
        if CONTROL_RE.search(label):
            raise HarnessError(
                f"verify-pr plan label contains control characters: {label!r}"
            )
    return {
        "schema": PLAN_SCHEMA,
        "target": target,
        "repo": repo,
        "pr": pr_number,
        "head_sha": head_sha,
        "base_sha": base_sha,
        "base_ref": base_ref,
        "head_ref": plan["head_ref"],
        "labels": sorted({x.strip() for x in raw_labels if x.strip()}),
    }


def _validate_verify_repo(verify_repo: Any) -> str:
    value = str(verify_repo or "").strip()
    if not REPO_RE.fullmatch(value):
        raise HarnessError(
            f"verify repo (owner/name) is required for external verify, got {verify_repo!r}"
        )
    return value


def _status_id(status: Any) -> int | None:
    if not isinstance(status, dict):
        return None
    raw = status.get("id")
    if isinstance(raw, bool):
        return None
    try:
        value = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _creator_login(status: Any) -> str:
    """creator.login из /commits/{sha}/statuses; всё остальное — "".

    Реальная форма combined /commits/{sha}/status creator не содержит,
    а user/author/creator_login — не creator: гейт обязан требовать
    именно creator.login, иначе отсутствующий creator молча подменяется.
    """
    if not isinstance(status, dict):
        return ""
    node = status.get("creator")
    if isinstance(node, dict) and node.get("login"):
        return str(node["login"]).strip().lower()
    return ""


def _statuses_for(api: Any, repo: str, sha: str, context: str) -> list[dict[str, Any]]:
    # Только /commits/{sha}/statuses: endpoint сам привязывает статусы
    # к exact SHA из пути, а creator.login присутствует в каждом статусе.
    # Combined /commits/{sha}/status здесь сознательно НЕ используется:
    # его statuses[] в реальном GitHub API без creator (drycheck #233),
    # гейт по нему в проде всегда падал бы fail-closed.
    list_statuses = getattr(api, "list_statuses", None)
    if not callable(list_statuses):
        raise HarnessError("status lookup unavailable: api lacks list_statuses (/statuses)")
    data = list_statuses(repo, sha)
    if isinstance(data, dict):
        items = data.get("statuses") or []
    elif isinstance(data, list):
        items = data
    else:
        items = []
    if not isinstance(items, list):
        return []
    return [
        item
        for item in items
        if isinstance(item, dict) and str(item.get("context") or "") == context
    ]


def _status_sort_key(item: dict[str, Any]) -> tuple[int, float, str]:
    parsed = _parse_ts(item.get("updated_at") or item.get("created_at"))
    return (
        _status_id(item) or -1,
        parsed.timestamp() if parsed is not None else 0.0,
        str(item.get("created_at") or ""),
    )


def _status_history(
    api: Any, repo: str, sha: str, context: str
) -> list[dict[str, Any]]:
    """Все статусы context на exact SHA, новые первыми (по id/времени)."""
    return sorted(
        _statuses_for(api, repo, sha, context), key=_status_sort_key, reverse=True
    )


def _latest_status(api: Any, repo: str, sha: str, context: str) -> dict[str, Any] | None:
    history = _status_history(api, repo, sha, context)
    return history[0] if history else None


def _status_timestamp(item: dict[str, Any]) -> float | None:
    """Unix-время commit status'а (updated_at/created_at); None -- даты нет."""
    parsed = _parse_ts(item.get("updated_at") or item.get("created_at"))
    return parsed.timestamp() if parsed is not None else None


def _parse_producer_cooldown_minutes(value: Any) -> float:
    """Cooldown-окно бюджета попыток, минуты (default 60, минимум 1.0).

    Мусор/пусто/0/отрицательное/NaN/inf/меньше минимума -> default:
    fail-safe от tight-loop, симметрично manage RetryPolicy.
    """
    text = str(value if value is not None else "").strip()
    if not text:
        return DEFAULT_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES
    try:
        minutes = float(text)
    except ValueError:
        return DEFAULT_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES
    if (
        not math.isfinite(minutes)
        or minutes < MIN_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES
    ):
        return DEFAULT_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES
    return minutes


def _producer_attempts(
    history: list[dict[str, Any]],
    *,
    cooldown_minutes: float = DEFAULT_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES,
    now: float | None = None,
) -> int:
    """Сколько попыток producer'а уже было на SHA в окне cooldown'а.

    Каждая попытка ставит pending (prepare), а завершившаяся неудачей --
    ещё и failure (report). Берём max(), а не сумму: pending+failure одной
    попытки не должны считаться двумя; незавершённая попытка видна только
    по pending, а failure без pending (prepare упал до поста) -- тоже
    попытка. History -- статусы exact SHA, поэтому новый head SHA начинает
    бюджет заново. В окно входят только попытки не старше
    ``cooldown_minutes``; статусы без timestamp считаются консервативно
    (в окне), чтобы отсутствие даты не открывало tight-loop.
    """
    current = time.time() if now is None else now
    window_seconds = max(
        0.0, float(cooldown_minutes)
    ) * 60.0
    in_window: list[dict[str, Any]] = []
    for item in history:
        stamp = _status_timestamp(item)
        if stamp is None:
            in_window.append(item)
            continue
        age = max(0.0, current - stamp)
        if window_seconds <= 0 or age < window_seconds:
            in_window.append(item)
    pending = sum(
        1 for item in in_window if str(item.get("state") or "") == "pending"
    )
    failed = sum(
        1
        for item in in_window
        if str(item.get("state") or "") in ("failure", "error")
    )
    return max(pending, failed)


def _failure_class(description: Any) -> str:
    """Класс [infra|content] из description статуса; "" если класса нет."""
    match = _FAILURE_CLASS_RE.search(str(description or ""))
    return match.group(1) if match else ""


def _api_failure(exc: BaseException) -> bool:
    """Сбой GitHub API в цепочке причин: retryable, класс infra.

    ``_get_pull`` заворачивает ``GitHubError`` в ``HarnessError`` (с
    ``from``), поэтому одного isinstance на верхнем исключении мало.
    """
    current: BaseException | None = exc
    for _ in range(3):
        if current is None:
            return False
        if isinstance(current, GitHubError):
            return True
        current = current.__cause__ or current.__context__
    return False


def _failure_description(message: Any, error_class: str = ERROR_CLASS_INFRA) -> str:
    """Description failure-статуса с ровно одним классом в конце.

    Текст ужимается так, чтобы суффикс класса пережил обрезку
    ``description[:140]`` в ``GitHub.create_status`` (common.py):
    иначе длинная ошибка отрежет класс и failure станет неклассифицируемым.
    """
    text = _FAILURE_CLASS_RE.sub("", str(message or "").strip()).strip()
    text = text or "verify-pr failed"
    cls = error_class if error_class in ERROR_CLASSES else ERROR_CLASS_INFRA
    suffix = f" [{cls}]"
    budget = MAX_STATUS_DESCRIPTION - len(suffix)
    if len(text) > budget:
        text = text[:budget].rstrip()
    return f"{text}{suffix}"


def _post_failure_best_effort(
    api: Any, repo: str, pin: str, description: str, run_url: str
) -> None:
    """Best-effort failure: description всегда несёт класс (default infra)."""
    description = _failure_description(
        description, _failure_class(description) or ERROR_CLASS_INFRA
    )
    try:
        set_status(api, repo, pin, "failure", description, run_url or None, context=CONTEXT)
    except Exception:  # noqa: BLE001 — best-effort: не падаем поверх исходной ошибки
        pass


def _fail_closed(
    api: Any,
    repo: str,
    pin: str,
    description: str,
    message: str,
    run_url: str,
    *,
    error_class: str = ERROR_CLASS_INFRA,
) -> Any:
    """Сначала best-effort failure с классом, затем _FailurePosted (exit 1)."""
    _post_failure_best_effort(
        api, repo, pin, _failure_description(description, error_class), run_url
    )
    raise _FailurePosted(message)


# --------------------------------------------------------------------- prepare


def _run_guard(
    plan: dict[str, Any],
    data: dict[str, Any],
    *,
    token: str = "",
    workdir: Path | None = None,
    rules: dict[str, Any] | None = None,
) -> bool:
    """Guard exact head доверенным кодом main; False при любом сбое.

    Дерево PR читается как данные (clone, staged diff, gitleaks);
    код PR не исполняется.
    """
    if rules is None:
        rules = load_rules(ROOT / "guard" / "rules.yml")
    pin = plan["head_sha"]
    tmp: tempfile.TemporaryDirectory[str] | None = None
    if workdir is None:
        tmp = tempfile.TemporaryDirectory(prefix="fah-verify-pr-guard-")
        root_dir = Path(tmp.name)
    else:
        root_dir = Path(workdir)
        root_dir.mkdir(parents=True, exist_ok=True)
    try:
        repo_dir = root_dir / "target"
        clone_target(plan["repo"], pin, repo_dir, token, depth=0)
        cloned_head = git(repo_dir, "rev-parse", "HEAD").stdout.strip().lower()
        if cloned_head != pin:
            print(
                f"[verify-pr] guard failed: cloned HEAD {cloned_head!r} "
                f"!= pinned {pin!r}",
                file=sys.stderr,
            )
            return False
        patch_path = stage_pr_diff(repo_dir, base_ref=plan["base_ref"])
        guard_report = guard_check(
            repo_dir,
            target=plan["target"],
            labels=set(plan["labels"]),
            rules=rules,
            patch_bytes=patch_path.stat().st_size if patch_path.exists() else 0,
            kernel_paths=list(data.get("kernel_paths", [])),
            allow_paths=list(data.get("allow_guard_paths", [])),
            use_gitleaks=True,
            patch_path=patch_path,
        )
        if isinstance(guard_report, dict) and guard_report.get("ok") is True:
            return True
        # Иначе причина guard_pass=false не видна в CI-логе вообще:
        # violations уже редакчены (gitleaks --redact), дополнительно
        # прогоняем через redact_* перед stderr.
        violations = (
            guard_report.get("violations") if isinstance(guard_report, dict) else None
        )
        if violations:
            for violation in violations:
                text = redact_text(violation)
                print(f"[verify-pr] guard violation: {truncate(text, 500)}", file=sys.stderr)
        else:
            print("[verify-pr] guard failed: no violations reported", file=sys.stderr)
        return False
    except Exception as exc:  # noqa: BLE001 — guard сбой = guard_pass false (fail-closed)
        _print_stderr("[verify-pr] guard failed: ", exc)
        return False
    finally:
        if tmp is not None:
            tmp.cleanup()


def prepare_phase(
    api: Any,
    verify_api: Any = None,
    *,
    verify_repo: str = "",
    pr_number: int,
    head_sha: str,
    target: str = TARGET_ALIAS,
    manifest: dict[str, Any] | None = None,
    run_url: str = "",
    clone_token: str = "",
    workdir: Path | None = None,
    rules: dict[str, Any] | None = None,
    started_at: str = "",
    max_attempts: int | None = None,
    cooldown_minutes: float | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Фаза prepare (trusted): валидация + guard + external pending/dispatch.

    Никакой код из PR здесь не исполняется. Возвращает record:
    {plan, guard_pass, pending_status_id, prepare_started_at,
    external_dispatched, verify_repo, already_verified}. External-конфиг
    валидируется ДО любых статусов и dispatch; pending external стоит ДО
    dispatch. При guard_pass=False external не диспатчится (исход уже failure),
    record всё равно возвращается — report увидит guard_pass=false.
    Идемпотентность: последний harness/verify на exact SHA уже success —
    фаза ничего не делает (already_verified=True, без pending и dispatch).
    max_attempts (None/<=0 — без капа) превышен по истории статусов exact SHA
    в окне cooldown_minutes — non-terminal deferred skip: статус не пишется,
    _ProducerDeferred (exit 1); below cap поведение прежнее.
    """
    if cooldown_minutes is None:
        cooldown_minutes = _parse_producer_cooldown_minutes(
            env(PRODUCER_ATTEMPTS_COOLDOWN_ENV)
        )
    else:
        cooldown_minutes = _parse_producer_cooldown_minutes(cooldown_minutes)
    started = started_at or utcnow()
    if _parse_ts(started) is None:
        raise HarnessError(f"prepare_started_at is malformed: {started!r}")
    if not isinstance(pr_number, int) or isinstance(pr_number, bool) or pr_number <= 0:
        raise HarnessError(f"pr number must be positive, got {pr_number!r}")
    if api is None:
        raise HarnessError("target API client is required")
    pin = _pin(head_sha)
    verify_repo = _validate_verify_repo(verify_repo)
    if verify_api is None:
        raise HarnessError(
            "verify API client is required for external dispatch "
            "(VERIFY_TOKEN is not configured)"
        )
    data = _manifest_for(target, manifest)
    repo = str(data.get("repo") or "")
    default_branch = _default_branch(api, repo, str(data.get("branch") or BASE_REF))
    branch = str(data.get("branch") or "")
    if branch not in {BASE_REF, default_branch}:
        raise HarnessError(
            f"target {target}: manifest branch is {branch!r}, "
            f"expected {BASE_REF!r} or default branch {default_branch!r}"
        )

    pr = _get_pull(api, repo, pr_number)
    info = validate_pr(
        pr, expected_repo=repo, expected_head_sha=pin, default_branch=default_branch
    )
    plan = _validate_plan(
        {
            "schema": PLAN_SCHEMA,
            "target": target,
            "repo": repo,
            "pr": pr_number,
            "head_sha": pin,
            "base_sha": info["base_sha"],
            "base_ref": info["base_ref"],
            "head_ref": info["head_ref"],
            "labels": _pr_labels(pr),
        }
    )

    # Идемпотентность и бюджет попыток — ДО постановки pending (:658 старой
    # нумерации): повторный запуск на exact SHA, где harness/verify уже
    # success, не должен перезаписывать success pending'ом и заново
    # диспатчить external. Latest-статус, а не «когда-либо success»: после
    # failure retry на том же SHA легитимен (success мог быть перекрыт).
    history = _status_history(api, repo, pin, CONTEXT)
    latest = history[0] if history else None
    if latest is not None and str(latest.get("state") or "") == "success":
        print(
            f"[verify-pr] harness/verify is already success on {pin[:12]}; "
            "no-op (idempotent)"
        )
        return {
            "plan": plan,
            "guard_pass": True,
            "pending_status_id": None,
            "prepare_started_at": started,
            "external_dispatched": False,
            "verify_repo": verify_repo,
            "already_verified": True,
        }
    if max_attempts is not None and max_attempts > 0:
        attempts = _producer_attempts(
            history, cooldown_minutes=cooldown_minutes, now=now
        )
        if attempts >= max_attempts:
            # Кап исчерпан в окне cooldown'а на этом exact SHA: НЕ пишем
            # терминальный [content] failure (он хоронит задачу в manage).
            # Non-terminal deferred skip: latest-статус остаётся прежним,
            # новый head SHA получает свежий бюджет, тот же head -- повтор
            # после cooldown'а. Workflow job всё равно падает (exit 1).
            raise _ProducerDeferred(
                f"producer attempt cap reached for PR #{pr_number} @ {pin[:12]}: "
                f"{attempts} attempts >= HARNESS_MAX_PRODUCER_ATTEMPTS="
                f"{max_attempts} within {cooldown_minutes:g} min cooldown "
                "window; deferred (non-terminal): no status posted, retry "
                "after cooldown or on a new head SHA"
            )

    set_status(
        api, repo, pin, "pending", "verify-pr pending", run_url or None, context=CONTEXT
    )
    with _without_env("TARGET_TOKEN", "VERIFY_TOKEN", "GH_TOKEN"):
        guard_pass = _run_guard(
            plan, data, token=clone_token, workdir=workdir, rules=rules
        )
    record: dict[str, Any] = {
        "plan": plan,
        "guard_pass": guard_pass,
        "pending_status_id": None,
        "prepare_started_at": started,
        "external_dispatched": False,
        "verify_repo": verify_repo,
        "already_verified": False,
    }
    if not guard_pass:
        return record

    pending = set_status(
        api, repo, pin, "pending", "external verify dispatched",
        run_url or None, context=EXTERNAL_CONTEXT,
    )
    pending_id = _status_id(pending)
    if pending_id is None:
        pending_id = _status_id(_latest_status(api, repo, pin, EXTERNAL_CONTEXT))
    record["pending_status_id"] = pending_id
    verify_api.post(
        f"/repos/{verify_repo}/dispatches",
        {
            "event_type": "verify-ref",
            "client_payload": {
                "mode": "ref",
                "target": plan["target"],
                "target_repo": repo,
                "head_sha": pin,
            },
        },
    )
    record["external_dispatched"] = True
    return record


# ----------------------------------------------------------------------- check


def _empty_checks() -> list[dict[str, Any]]:
    return []


# Имена упавших тестов из unittest-вывода: "FAIL: test_x (...)" / "ERROR: ...".
_FAILED_TEST_RE = re.compile(r"^(?:FAIL|ERROR):\s+(\S+)", re.MULTILINE)
# KEY=value / KEY: value для ключей-секретов: значение не публикуем даже
# если его нет в окружении (belt-and-suspenders к redact_secrets).
_SECRET_ASSIGN_RE = re.compile(
    r"\b([A-Za-z0-9_.-]*"
    r"(?:TOKEN|SECRET|PASSWORD|PASSWD|APIKEY|API_KEY|PRIVATE_KEY|ACCESS_KEY|CREDENTIALS?)"
    r"[A-Za-z0-9_.-]*)"
    r"\s*[:=]\s*(\"[^\"]*\"|'[^']*'|[^\s,;]+)",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"\b(Bearer)\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)


def _mask_key_values(text: str) -> str:
    """Замаскировать значения секретных KEY=value и Bearer-токенов."""
    masked = _SECRET_ASSIGN_RE.sub(lambda m: f"{m.group(1)}=***", text)
    return _BEARER_RE.sub(lambda m: f"{m.group(1)} ***", masked)


def _clean_text(text: Any) -> str:
    """Redaction + нормализация управляющих символов; только str."""
    if not isinstance(text, str) or not text:
        return ""
    clean = redact_text(text)
    clean = _mask_key_values(clean)
    clean = clean.replace("\r\n", "\n").replace("\r", "\n").replace("\0", "")
    return "".join(ch for ch in clean if ch == "\n" or ch.isprintable() or ch == "\t")


def _tail_excerpt(text: Any, *, limit: int) -> str:
    """Последние строки вывода, redacted, с лимитами на строку и объём."""
    clean = _clean_text(text)
    if not clean:
        return ""
    lines = [line.rstrip()[:MAX_DETAIL_LINE] for line in clean.splitlines()]
    joined = "\n".join(lines[-MAX_DETAIL_LINES:])
    return joined[-limit:].strip() if limit > 0 else ""


def _failed_test_names(*texts: Any) -> list[str]:
    names: list[str] = []
    for text in texts:
        clean = _clean_text(text)
        for match in _FAILED_TEST_RE.finditer(clean):
            name = match.group(1)[:200]
            if name and name not in names:
                names.append(name)
        if len(names) >= MAX_FAILED_TEST_NAMES:
            break
    return names[:MAX_FAILED_TEST_NAMES]


def _bounded_detail(parts: list[str]) -> str:
    """Собрать detail в порядке приоритета, не превышая MAX_CHECK_DETAIL."""
    out: list[str] = []
    used = 0
    for part in parts:
        if not part:
            continue
        sep = 1 if out else 0
        remaining = MAX_CHECK_DETAIL - used - sep
        if remaining <= 0:
            break
        out.append(part[:remaining])
        used += min(len(part), remaining) + sep
    return "\n".join(out)


def _failure_detail(item: dict[str, Any], *, timed_out: bool) -> str:
    """Санитизированная причина упавшего чека: тесты + хвосты stderr/stdout."""
    names = _failed_test_names(item.get("stderr"), item.get("stdout"))
    parts = ["failed tests: " + ", ".join(names)] if names else []
    if timed_out:
        parts.append("timeout: true")
    stderr_tail = _tail_excerpt(item.get("stderr"), limit=MAX_DETAIL_STDERR)
    if stderr_tail:
        parts.append("stderr tail:\n" + stderr_tail)
    stdout_tail = _tail_excerpt(item.get("stdout"), limit=MAX_DETAIL_STDOUT)
    if stdout_tail:
        parts.append("stdout tail:\n" + stdout_tail)
    return _bounded_detail(parts) or "no failure output captured"


def _check_name(value: Any) -> str:
    """Имя чека для result: печатаемое, без переводов строк, <= 200."""
    text = str(value or "?")
    text = "".join(ch if ch.isprintable() else " " for ch in text).strip()
    return (text or "?")[:200]


def _sanitize_checks(report: Any) -> list[dict[str, Any]]:
    """Строгая сводка чеков: passing — name/ok, failed — + timeout/detail.

    command/stdout/stderr целиком в result не попадают: только
    редакченный и ограниченный по размеру хвост вывода. Detail —
    advisory-данные для разбора, report их никогда не использует
    в решении о статусе.
    """
    if not isinstance(report, dict):
        return []
    checks: list[dict[str, Any]] = []
    for item in report.get("checks") or []:
        if not isinstance(item, dict):
            # Битый элемент не выбрасываем молча: он обязан ронять aggregate.
            checks.append({
                "name": "?",
                "ok": False,
                "timeout": False,
                "detail": "malformed check entry",
            })
            continue
        name = _check_name(item.get("name"))
        if item.get("ok") is True:
            checks.append({"name": name, "ok": True})
            continue
        timed_out = item.get("timed_out") is True
        checks.append({
            "name": name,
            "ok": False,
            "timeout": timed_out,
            "detail": _failure_detail(item, timed_out=timed_out),
        })
    return checks


def _result(plan: dict[str, Any], checks: list[dict[str, Any]]) -> dict[str, Any]:
    ok = bool(checks) and all(c.get("ok") is True for c in checks)
    return {
        "schema": RESULT_SCHEMA,
        "repo": plan["repo"],
        "pr": plan["pr"],
        "head_sha": plan["head_sha"],
        "base_sha": plan["base_sha"],
        "checks": checks,
        "ok": ok,
    }


def check_phase(
    plan: Any,
    *,
    token: str = "",
    workdir: Path | None = None,
    manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Фаза check (без write-токенов): только advisory verify_in_copy.

    `token` — read-only GH_TOKEN окружения workflow для clone;
    вызывающий не должен передавать сюда App-токены. Любые падения
    clone/verify превращаются в result с ok=False и пустым checks
    (fail-closed). Результат — advisory evidence для report, не
    основание для success сам по себе.
    """
    clean = _validate_plan(plan)
    data = _manifest_for(clean["target"], manifest, expected_repo=clean["repo"])
    pin = clean["head_sha"]
    checks: list[dict[str, Any]] = []
    tmp: tempfile.TemporaryDirectory[str] | None = None
    if workdir is None:
        tmp = tempfile.TemporaryDirectory(prefix="fah-verify-pr-check-")
        root_dir = Path(tmp.name)
    else:
        root_dir = Path(workdir)
        root_dir.mkdir(parents=True, exist_ok=True)
    try:
        repo_dir = root_dir / "target"
        clone_target(clean["repo"], pin, repo_dir, token, depth=0)
        cloned_head = git(repo_dir, "rev-parse", "HEAD").stdout.strip().lower()
        if cloned_head != pin:
            return _result(clean, checks)
        # Недоверенный код PR не должен видеть токены/пути result в env.
        with _without_env(
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "TARGET_TOKEN",
            "VERIFY_TOKEN",
            "PLAN_PATH",
            "RESULT_PATH",
        ):
            verify_report = verify_in_copy(repo_dir, data)
        checks = _sanitize_checks(verify_report)
        return _result(clean, checks)
    except Exception as exc:  # noqa: BLE001 — фаза обязана вернуть fail-closed result
        _print_stderr("[verify-pr] check failed: ", exc)
        return _result(clean, checks)
    finally:
        if tmp is not None:
            tmp.cleanup()


# ---------------------------------------------------------------------- report


def _validate_result(result: Any, plan: dict[str, Any]) -> dict[str, Any]:
    """Строгая схема advisory result: лишние/неизвестные поля — failure."""
    if not isinstance(result, dict) or not result:
        if result is None:
            raise HarnessError(
                "verify-pr result is missing: artifact 'verify-pr-result' was "
                "not produced (check job skipped or failed before upload) or "
                "was not downloaded"
            )
        raise HarnessError("verify-pr result is missing or malformed")
    extra = set(result) - RESULT_FIELDS
    missing = RESULT_FIELDS - set(result)
    if extra or missing:
        raise HarnessError(
            f"verify-pr result fields are invalid: extra={sorted(extra)!r} "
            f"missing={sorted(missing)!r}"
        )
    if result.get("schema") != RESULT_SCHEMA:
        raise HarnessError(
            f"verify-pr result schema is {result.get('schema')!r}, expected {RESULT_SCHEMA!r}"
        )
    for field in ("repo", "pr", "head_sha", "base_sha"):
        if result.get(field) != plan[field]:
            raise HarnessError(
                f"verify-pr result {field} is {result.get(field)!r}, "
                f"expected plan value {plan[field]!r}"
            )
    checks = result.get("checks")
    if not isinstance(checks, list) or not checks:
        raise HarnessError("verify-pr result checks must be a non-empty list")
    seen: set[str] = set()
    for item in checks:
        if not isinstance(item, dict):
            raise HarnessError("verify-pr result check must be an object")
        fields = set(item)
        if fields not in (CHECK_FIELDS, FAILED_CHECK_FIELDS):
            raise HarnessError(
                f"verify-pr result check fields are invalid: {sorted(fields)!r}, "
                f"expected {sorted(CHECK_FIELDS)!r} for a passing check or "
                f"{sorted(FAILED_CHECK_FIELDS)!r} for a failed one"
            )
        name = item.get("name")
        if (
            not isinstance(name, str)
            or not name
            or len(name) > 200
            or any(ch in name for ch in ("\n", "\r", "\0"))
        ):
            raise HarnessError(f"verify-pr result check name is malformed: {name!r}")
        if name in seen:
            raise HarnessError(f"verify-pr result check name is duplicated: {name!r}")
        seen.add(name)
        if type(item.get("ok")) is not bool:
            raise HarnessError("verify-pr result check ok must be a boolean")
        if fields == CHECK_FIELDS:
            if item["ok"] is not True:
                raise HarnessError(
                    "verify-pr result check for a failed check must carry "
                    "timeout/detail fields"
                )
            continue
        # Failed check: явный timeout-флаг и bounded redacted detail.
        # Detail — только advisory для разбора; гейты его не читают.
        if item["ok"] is not False:
            raise HarnessError(
                "verify-pr result check timeout/detail are only allowed for a failed check"
            )
        if type(item.get("timeout")) is not bool:
            raise HarnessError("verify-pr result check timeout must be a boolean")
        detail = item.get("detail")
        if (
            not isinstance(detail, str)
            or not detail
            or len(detail) > MAX_CHECK_DETAIL
        ):
            raise HarnessError(
                "verify-pr result check detail must be a non-empty string of at most "
                f"{MAX_CHECK_DETAIL} chars"
            )
        if "\r" in detail or "\0" in detail:
            raise HarnessError(
                "verify-pr result check detail must not contain CR/NUL"
            )
    if type(result.get("ok")) is not bool:
        raise HarnessError("verify-pr result ok must be a boolean")
    expected_ok = all(c["ok"] is True for c in checks)
    if result["ok"] is not expected_ok:
        raise HarnessError(
            f"verify-pr result ok is {result['ok']!r}, expected {expected_ok!r} "
            "from per-check results"
        )
    return result


def _advisory_ok(result: dict[str, Any]) -> bool:
    checks = result.get("checks") or []
    return bool(
        result.get("ok") is True
        and isinstance(checks, list)
        and bool(checks)
        and all(isinstance(c, dict) and c.get("ok") is True for c in checks)
    )


def _fresh_external_ok(
    api: Any,
    repo: str,
    pin: str,
    *,
    pending_status_id: int | None,
    prepare_started_at: str,
) -> tuple[bool, str]:
    """Свежий external/verify=success от бота: latest по /statuses на SHA.

    Статусы берутся через /commits/{pin}/statuses (привязка к SHA —
    самим endpoint'ом), creator.login обязателен и должен быть в
    EXTERNAL_CREATOR_ALLOWLIST; combined-форма без creator не годится.
    """
    try:
        latest = _latest_status(api, repo, pin, EXTERNAL_CONTEXT)
    except HarnessError as exc:
        return False, f"external status lookup failed: {exc}"
    if latest is None:
        return False, "external/verify status is missing"
    if str(latest.get("state") or "") != "success":
        return False, f"external/verify state is {latest.get('state')!r}, expected 'success'"
    creator = _creator_login(latest)
    if creator not in EXTERNAL_CREATOR_ALLOWLIST:
        return False, f"external/verify creator {creator!r} is not the harness bot"
    status_id = _status_id(latest)
    id_fresh = (
        pending_status_id is not None
        and status_id is not None
        and status_id > pending_status_id
    )
    created = _parse_ts(latest.get("created_at") or latest.get("updated_at"))
    started = _parse_ts(prepare_started_at)
    time_fresh = created is not None and started is not None and created >= started
    if not (id_fresh or time_fresh):
        return False, "external/verify success is stale (predates prepare pending)"
    return True, "fresh"


def _extract_plan_identity(plan: Any) -> tuple[str, str] | None:
    """Lenient (repo, pin) из сырого plan для generic failure поста."""
    if not isinstance(plan, dict):
        return None
    repo = str(plan.get("repo") or "").strip()
    pin = plan.get("head_sha")
    if REPO_RE.fullmatch(repo) and isinstance(pin, str) and SHA_RE.fullmatch(pin):
        return repo, pin
    return None


def report_phase(
    api: Any,
    *,
    plan: Any,
    result: Any,
    guard_pass: Any,
    pending_status_id: Any,
    prepare_started_at: Any,
    verify_repo: str = "",
    run_url: str = "",
) -> dict[str, Any]:
    """Фаза report (status-токен): финальный вердикт — только при всём сразу.

    External-конфиг и все гейты проверяются ДО поста success. При
    любой ошибке сначала best-effort `harness/verify=failure`, затем
    HarnessError (CLI → exit 1). Dispatch здесь нет: его делал prepare.
    """
    try:
        return _report_phase_inner(
            api,
            plan=plan,
            result=result,
            guard_pass=guard_pass,
            pending_status_id=pending_status_id,
            prepare_started_at=prepare_started_at,
            verify_repo=verify_repo,
            run_url=run_url,
        )
    except _FailurePosted:
        raise
    except HarnessError as exc:
        identity = _extract_plan_identity(plan)
        if identity is not None and api is not None:
            repo, pin = identity
            _post_failure_best_effort(
                api, repo, pin,
                _failure_description("verify-pr failed", ERROR_CLASS_CONTENT),
                run_url,
            )
            raise _FailurePosted(f"{exc}") from exc
        raise
    except Exception as exc:  # noqa: BLE001 — любая ошибка report = failure + exit 1
        identity = _extract_plan_identity(plan)
        if identity is not None and api is not None:
            repo, pin = identity
            _post_failure_best_effort(
                api, repo, pin,
                _failure_description("verify-pr failed", ERROR_CLASS_INFRA),
                run_url,
            )
            raise _FailurePosted(f"verify-pr report failed: {exc}") from exc
        raise HarnessError(f"verify-pr report failed: {exc}") from exc


def _report_phase_inner(
    api: Any,
    *,
    plan: Any,
    result: Any,
    guard_pass: Any,
    pending_status_id: Any,
    prepare_started_at: Any,
    verify_repo: str,
    run_url: str,
) -> dict[str, Any]:
    clean = _validate_plan(plan)
    if api is None:
        raise HarnessError("target API client is required")
    repo = clean["repo"]
    pin = clean["head_sha"]
    pr_number = clean["pr"]

    # External-конфиг — ДО success (fail-open запрещён). VERIFY_TOKEN
    # потреблялся в prepare при dispatch; здесь доказательством
    # конфигурации служат валидный verify_repo плюс маркеры prepare
    # (pending_status_id / prepare_started_at), которые prepare ставит
    # только после успешной валидации конфига и dispatch.
    try:
        _validate_verify_repo(verify_repo)
    except HarnessError as exc:
        _fail_closed(
            api, repo, pin, "external verify not configured",
            f"external verify is not configured for PR #{pr_number}: {exc}", run_url,
            error_class=ERROR_CLASS_CONTENT,
        )

    if guard_pass is not True:
        _fail_closed(
            api, repo, pin, "guard failed",
            f"guard did not pass for PR #{pr_number} @ {pin[:12]} "
            f"(guard_pass={guard_pass!r})",
            run_url,
            error_class=ERROR_CLASS_CONTENT,
        )

    if (
        isinstance(pending_status_id, bool)
        or not isinstance(pending_status_id, int)
        or pending_status_id <= 0
    ):
        _fail_closed(
            api, repo, pin, "external verify not dispatched",
            f"external verify was not dispatched by prepare for PR #{pr_number} "
            f"(pending_status_id={pending_status_id!r})",
            run_url,
        )
    started_dt = _parse_ts(prepare_started_at)
    if started_dt is None:
        _fail_closed(
            api, repo, pin, "external verify not dispatched",
            f"prepare_started_at is missing or malformed for PR #{pr_number}: "
            f"{prepare_started_at!r}",
            run_url,
        )

    try:
        default_branch = _default_branch(api, repo, clean["base_ref"])
        info = validate_pr(
            _get_pull(api, repo, pr_number),
            expected_repo=repo,
            expected_head_sha=pin,
            default_branch=default_branch,
        )
    except GitHubError as exc:
        # Сбой GitHub API на revalidation (5xx/429/сеть) retryable: класс
        # infra, не content -- повтор может помочь.
        _fail_closed(
            api, repo, pin, "PR validation failed",
            f"PR #{pr_number}: revalidation failed: {exc}", run_url,
            error_class=ERROR_CLASS_INFRA,
        )
    except HarnessError as exc:
        _fail_closed(
            api, repo, pin, "PR validation failed",
            f"PR #{pr_number}: revalidation failed: {exc}", run_url,
            error_class=(
                ERROR_CLASS_INFRA if _api_failure(exc) else ERROR_CLASS_CONTENT
            ),
        )
    if info["base_sha"] != clean["base_sha"]:
        _fail_closed(
            api, repo, pin, "base changed",
            f"PR #{pr_number}: base sha changed since prepare: "
            f"plan {clean['base_sha']!r} != current {info['base_sha']!r}",
            run_url,
            error_class=ERROR_CLASS_CONTENT,
        )

    try:
        checked = _validate_result(result, clean)
    except HarnessError as exc:
        _fail_closed(
            api, repo, pin, "check result invalid",
            f"verify-pr result invalid for PR #{pr_number}: {exc}", run_url,
            error_class=(
                ERROR_CLASS_INFRA if result is None else ERROR_CLASS_CONTENT
            ),
        )

    if not _advisory_ok(checked):
        _fail_closed(
            api, repo, pin, "advisory check failed",
            f"advisory check did not pass for PR #{pr_number} @ {pin[:12]}",
            run_url,
            error_class=ERROR_CLASS_CONTENT,
        )

    fresh, reason = _fresh_external_ok(
        api,
        repo,
        pin,
        pending_status_id=pending_status_id,
        prepare_started_at=str(prepare_started_at),
    )
    if not fresh:
        _fail_closed(
            api, repo, pin, "external verify not fresh",
            f"external verify is not fresh for PR #{pr_number} @ {pin[:12]}: {reason}",
            run_url,
        )

    # Success — только сейчас, после всех гейтов, и ничего после него.
    try:
        set_status(
            api, repo, pin, "success", "guard + verify passed", run_url or None,
            context=CONTEXT,
        )
    except HarnessError as exc:
        _fail_closed(
            api, repo, pin, "verify-pr failed",
            f"cannot post harness/verify success for PR #{pr_number}: {exc}", run_url,
        )
    return {
        "pr": pr_number,
        "repo": repo,
        "head_sha": pin,
        "base_sha": clean["base_sha"],
        "harness_status": "success",
        "external_status": "success",
        "external_dispatched": False,
        "guard_pass": True,
        "advisory_ok": True,
    }


# ------------------------------------------------------------------------- CLI


def _write_step_outputs(record: dict[str, Any]) -> None:
    path = env("GITHUB_OUTPUT")
    if not path:
        return
    plan = record["plan"]
    pending = record.get("pending_status_id")
    # plan_json пишется через heredoc-делимитер: даже если в значении
    # окажется перевод строки, GitHub не разберёт его как новые outputs.
    plan_json = json.dumps(plan, separators=(",", ":"), ensure_ascii=False)
    delimiter = "VERIFY_PR_PLAN_JSON_EOF"
    while delimiter in plan_json:
        delimiter += "_"
    lines = [
        f"guard_pass={'true' if record.get('guard_pass') is True else 'false'}",
        f"head_sha={plan['head_sha']}",
        f"base_sha={plan['base_sha']}",
        f"pending_status_id={pending if pending is not None else ''}",
        f"prepare_started_at={record['prepare_started_at']}",
        f"already_verified={'true' if record.get('already_verified') is True else 'false'}",
        f"plan_json<<{delimiter}",
        plan_json,
        delimiter,
    ]
    with Path(path).open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def _parse_bool_env(value: str) -> bool | None:
    if value == "true":
        return True
    if value == "false":
        return False
    return None


def _parse_int_env(value: str) -> int | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _write_producer_deferred_output() -> None:
    """Отметить prepare-output producer_deferred=true (report job пропускается)."""
    path = env("GITHUB_OUTPUT")
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as fh:
        fh.write("producer_deferred=true\n")


def _cmd_prepare(args: argparse.Namespace) -> int:
    target_token = env("TARGET_TOKEN")
    if not target_token:
        print("error: TARGET_TOKEN is required", file=sys.stderr)
        return 1
    try:
        verify_token = env("VERIFY_TOKEN")
        record = prepare_phase(
            GitHub(target_token),
            GitHub(verify_token) if verify_token else None,
            verify_repo=env("VERIFY_REPO"),
            pr_number=args.pr,
            head_sha=args.head_sha,
            run_url=env("VERIFY_PR_RUN_URL"),
            clone_token=env("GH_TOKEN"),
            max_attempts=_parse_int_env(env("HARNESS_MAX_PRODUCER_ATTEMPTS")),
            cooldown_minutes=_parse_producer_cooldown_minutes(
                env(PRODUCER_ATTEMPTS_COOLDOWN_ENV)
            ),
        )
        write_json(args.plan, record["plan"])
        _write_step_outputs(record)
    except _ProducerDeferred as exc:
        # Non-terminal deferred skip: НЕ постим failure-статус и помечаем
        # output, чтобы report job не превратил пропуск в generic [content]
        # failure; шаг всё равно падает (exit 1) и виден в CI.
        _write_producer_deferred_output()
        _print_stderr("error: ", exc)
        return 1
    except (HarnessError, OSError, ValueError) as exc:
        _print_stderr("error: ", exc)
        return 1
    print(json.dumps(record, indent=2, ensure_ascii=False))
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    try:
        plan = read_json(args.plan)
    except (OSError, ValueError) as exc:
        _print_stderr("error: cannot read plan: ", exc)
        return 1
    # Только GH_TOKEN: fallback на GITHUB_TOKEN запрещён — в check job
    # write-токенов нет, а подмешанный GITHUB_TOKEN не должен молча
    # подхватываться как read-токен clone.
    token = env("GH_TOKEN")
    try:
        result = check_phase(plan, token=token)
    except Exception as exc:  # noqa: BLE001 — result-файл нужен в любом случае
        _print_stderr("error: ", exc)
        try:
            clean = _validate_plan(plan)
        except HarnessError:
            return 1
        result = _result(clean, _empty_checks())
    try:
        write_json(args.result, result)
    except OSError as exc:
        _print_stderr("error: cannot write result: ", exc)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result.get("ok") else 1


def _generic_failure_post(api: Any) -> None:
    """Best-effort failure по inputs, когда plan недоступен/невалиден.

    Статус ставится только если PR реально существует в этом репозитории:
    номер приходит из inputs и может принадлежать ДРУГОМУ репо (живой
    инцидент с 404). Приписывать failure чужому pin в нашем репо нельзя.
    """
    pin_raw = env("HEAD_SHA_PIN")
    pr_raw = env("PR_NUMBER")
    try:
        pin = _pin(pin_raw)
        pr_number = int(str(pr_raw or "").strip())
        repo = str(load_target(TARGET_ALIAS).get("repo") or "")
    except (HarnessError, ValueError):
        return
    if pr_number <= 0 or not REPO_RE.fullmatch(repo):
        return
    try:
        api.get_pull(repo, pr_number)
    except GitHubError as exc:
        if exc.status == 404:
            print(
                f"[verify-pr] PR #{pr_number} does not exist in {repo}: "
                "no failure status posted",
                file=sys.stderr,
            )
            return
        # Прочие ошибки API не отменяют best-effort пост ниже.
    except HarnessError:
        # Сетевой/иной сбой чтения PR: пост ниже всё равно best-effort.
        pass
    _post_failure_best_effort(
        api, repo, pin,
        _failure_description(
            "verify-pr failed",
            _latest_failure_class(api, repo, pin) or ERROR_CLASS_INFRA,
        ),
        env("VERIFY_PR_RUN_URL"),
    )


def _latest_failure_class(api: Any, repo: str, pin: str) -> str:
    """Класс последнего failure-статуса harness/verify ("" если его нет).

    Если report при недоступном plan постит generic failure поверх
    классифицированного failure'а, без переноса класса финальный статус
    врал бы про infra.
    """
    try:
        latest = _latest_status(api, repo, pin, CONTEXT)
    except HarnessError:
        return ""
    if latest is None or str(latest.get("state") or "") not in ("failure", "error"):
        return ""
    return _failure_class(latest.get("description"))


def _cmd_report(args: argparse.Namespace) -> int:
    target_token = env("TARGET_TOKEN")
    if not target_token:
        print("error: TARGET_TOKEN is required", file=sys.stderr)
        return 1
    if env("PRODUCER_DEFERRED") == "true":
        # Prepare отложил прогон по капу попыток (non-terminal deferred):
        # report не должен превращать пропуск в новый failure-статус.
        print(
            "[verify-pr] prepare deferred (producer attempt cap): "
            "no failure status posted",
            file=sys.stderr,
        )
        return 1
    api = GitHub(target_token)
    try:
        plan = read_json(args.plan)
    except (OSError, ValueError) as exc:
        _print_stderr(
            f"error: cannot read plan {redact_text(args.plan)}: ",
            f"{exc}; prepare did not "
            "produce a plan (its job failed before writing outputs), so the "
            "advisory result artifact 'verify-pr-result' cannot be validated "
            "either",
        )
        _generic_failure_post(api)
        return 1
    try:
        result = read_json(args.result)
    except (OSError, ValueError):
        result = None
    try:
        summary = report_phase(
            api,
            plan=plan,
            result=result,
            guard_pass=_parse_bool_env(env("GUARD_PASS")),
            pending_status_id=_parse_int_env(env("PENDING_STATUS_ID")),
            prepare_started_at=env("PREPARE_STARTED_AT"),
            verify_repo=env("VERIFY_REPO"),
            run_url=env("VERIFY_PR_RUN_URL"),
        )
    except HarnessError as exc:
        _print_stderr("error: ", exc)
        if not getattr(exc, "failure_posted", False):
            # report_phase не смогла определить repo/pin из plan —
            # generic failure по inputs+manifest (best-effort).
            _generic_failure_post(api)
        return 1
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="phase", required=True)

    p_prepare = sub.add_parser("prepare", help="фаза 1: валидация PR + guard + external dispatch")
    p_prepare.add_argument("--pr", type=int, required=True, help="номер существующего PR")
    p_prepare.add_argument("--head-sha", required=True, help="pin: exact head SHA PR (40 lowercase hex)")
    p_prepare.add_argument("--plan", required=True, help="куда записать plan JSON")
    p_prepare.set_defaults(func=_cmd_prepare)

    p_check = sub.add_parser("check", help="фаза 2: advisory verify без write-токенов")
    p_check.add_argument("--plan", required=True, help="plan JSON фазы prepare")
    p_check.add_argument("--result", required=True, help="куда записать result JSON")
    p_check.set_defaults(func=_cmd_check)

    p_report = sub.add_parser("report", help="фаза 3: финальный статус по всем гейтам")
    p_report.add_argument("--plan", required=True, help="plan JSON фазы prepare")
    p_report.add_argument("--result", required=True, help="result JSON фазы check")
    p_report.set_defaults(func=_cmd_report)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
