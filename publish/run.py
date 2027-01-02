#!/usr/bin/env python3
"""publish/run: оркестрация publish pipeline.

prepare -> clone -> apply -> guard -> verify -> PR -> status -> merge ->
post-merge verify -> close issue. Любая ошибка: labels, comment, pause после двух.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import time
import traceback
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from guard.check import check as guard_check  # noqa: E402
from guard.check import load_rules  # noqa: E402
from publish.apply import (  # noqa: E402
    apply_patch,
    changed_files,
    checkout_ref,
    clone_target,
    commit_all,
    has_staged_changes,
    head_sha,
    push_branch,
    take_state,
)
from publish.deploy import (  # noqa: E402
    DeploymentError,
    DeploymentTimeout,
    publish_wait_budgets,
    run_deployment_gate,
)
from publish.merge import (  # noqa: E402
    MergeConflictError,
    ensure_base_updated,
    merge_pr,
    post_merge_verify,
    wait_for_ref,
)
from publish.pr import (  # noqa: E402
    EXTERNAL_CONTEXT,
    HeadSyncError,
    assert_pr_head,
    attempts_count,
    close_pr,
    create_pr,
    find_open_pr,
    guard_non_empty_pr,
    pr_body,
    refresh_pr_body,
    resolve_authoritative_head,
    set_status,
    status_marker,
    wait_for_checks,
)
from publish.prepare import (  # noqa: E402
    MAX_ERROR_TEXT,
    load_artifact_state,
    load_meta,
    load_patch,
    validate_meta,
)
from publish.revert import revert_merge  # noqa: E402
from scripts import progress_check  # noqa: E402
from scripts.common import (  # noqa: E402
    DEFAULT_BOT_LOGIN,
    GIVE_UP_DETAIL,
    GIVE_UP_LABEL,
    MAX_ITERATIONS,
    GitHub,
    HarnessError,
    auto_grant_labels,
    env,
    git,
    repo_full_for_owner,
    issue_labels,
    label_color,
    live_issue_labels,
    load_progress,
    load_target,
    normalize_state,
    parse_state_comment,
    redact_text,
    upsert_progress,
    upsert_state,
    truncate,
    truthy,
    write_json,
)
from scripts.done_when_coverage import (  # noqa: E402
    build_coverage,
    coverage_comment_body,
    parse_done_when,
    render_coverage,
)
from scripts.deps import DependencyChecker, DepStatus  # noqa: E402
from scripts.failures import (  # noqa: E402
    BLOCK_AFTER,
    GLOBAL_PAUSE_AFTER,
    increment_failure,
    reset_failures,
)
from scripts.premerge_gate import (  # noqa: E402
    ReviewerUnavailableError,
    collect_premerge_inputs,
    dispatch_and_wait_meta_review,
    fetch_pull_changed_files,
    gate_block_error,
    gate_verdict,
    premerge_gate,
    select_review_mode,
)
from scripts.review_stream_dispatch import (  # noqa: E402
    select_review_stream,
    stream_payload_fields,
)
from scripts.slot_lease import release_slot_lease  # noqa: E402
from verify.run import verify  # noqa: E402

FAILURE_VAR = "HARNESS_FAILURES"
PAUSE_VAR = "HARNESS_PAUSED"
# state уходит в state_comment с indent=2: глубже cap не сериализуем.
MAX_STATE_DEPTH = 100
# HARNESS_SUBAGENTS уходит в каждый git-субпроцесс: execve отклоняет одну
# env-строку от 128 KiB (E2BIG, MAX_ARG_STRLEN), поэтому держим JSON вдвое
# короче с запасом на остальной env.
MAX_SUBAGENTS_ENV_BYTES = 64 * 1024


class ProgressContradictionError(HarnessError):
    """Отчёт state/progress противоречит себе: merge запрещён (fail-closed).

    PR и ветка не закрываются: код может быть в порядке, чинить нужно
    отчёт и решение оператора, а не выбрасывать накопленную работу.
    """


FORCED_MERGE_NOTE = (
    "Внимание: исходный merge выполнен с FORCE_MERGE — premerge gate был обойдён "
    "(свидетельства были неполными, см. merge commit)."
)
FORCED_REVERT_NOTE = (
    "Внимание: revert merge выполнен с FORCE_MERGE — premerge gate был обойдён "
    "(свидетельства были неполными, см. merge commit)."
)


def forced_merge_evidence(
    *,
    merge_forced: bool,
    forced_revert: bool,
) -> tuple[list[str], list[str]]:
    """Return issue notes and progress details for every forced merge.

    The original merge and a forced revert are separate bypasses.  Neither may
    disappear when post-merge verification fails or the revert itself fails.
    """
    issue_notes: list[str] = []
    stage_notes: list[str] = []
    if merge_forced:
        issue_notes.append(FORCED_MERGE_NOTE)
        stage_notes.append("исходный merge выполнен с FORCE_MERGE")
    if forced_revert:
        issue_notes.append(FORCED_REVERT_NOTE)
        stage_notes.append(
            "revert merge выполнен с FORCE_MERGE — premerge gate обойдён"
        )
    return issue_notes, stage_notes


def log(message: str) -> None:
    print(f"[publish] {redact_text(message)}", flush=True)


def _int_or(value: Any, default: int) -> int:
    """``int`` из внешнего JSON без падения на Infinity/NaN и мусоре.

    ``int(float('inf'))`` бросает OverflowError, а не ValueError: без него
    исключение из разбора state закрывало PR и удаляло ветку вместо keep_pr.
    """
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def state_iteration(state: dict[str, Any]) -> int:
    """Номер итерации для лимита: мусор/Infinity → 1, 0 и False тоже 1.

    Прежнее ``int(state.get("iteration") or 1)`` считало 0 и False первой
    итерацией; ``or 1`` сохраняет это, а ``_int_or`` убирает OverflowError.
    """
    return _int_or(state.get("iteration"), 1) or 1


def subagents_calls_count(subagents: Any) -> int:
    """Вызовы сабагентов для отчёта verify: Infinity/NaN/мусор → 0."""
    if not isinstance(subagents, dict):
        return 0
    return _int_or(subagents.get("calls"), 0)


def merge_pr_with_gate(
    api: GitHub,
    repo: str,
    number: int,
    sha: str,
    *,
    core: GitHub,
    issue_repo: str,
    issue_number: int,
    gate_inputs: dict[str, Any],
    title: str | None = None,
    message: str | None = None,
    branch: str | None = None,
    base: str | None = None,
    repo_dir: Path | None = None,
    token: str = "",
    wait_checks: Callable[[str], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Merge only after the shared deterministic pre-merge gate passes.

    On block the error carries the structured gate verdict (ok/forced/reasons);
    on a forced merge the verdict is returned in the result so the caller can
    report the bypass visibly in issue/progress.
    """
    forced = truthy(str(gate_inputs.get("force_merge")))
    if not forced and str(gate_inputs.get("head_sha") or "") != sha:
        raise HarnessError(
            "premerge gate blocked merge: head_sha does not match merge SHA"
        )

    ok, reasons = premerge_gate(gate_inputs)
    if not ok:
        raise gate_block_error("merge", gate_inputs, (ok, list(reasons)))

    # Terminal guard принадлежит самому merge-helper, а не только верхнему
    # publish-flow: прямой вызов и FORCE_MERGE тоже обязаны быть fail-closed.
    if give_up_is_active(core, issue_repo, issue_number):
        raise HarnessError(
            f"issue #{issue_number}: merge blocked by {GIVE_UP_LABEL} "
            "or unavailable live labels"
        )

    if forced:
        marker = "Premerge gate: forced merge (FORCE_MERGE)."
        message = f"{message}\n\n{marker}" if message else marker
        log("premerge gate: forced merge (FORCE_MERGE)")
    else:
        log("premerge gate: passed")
    result = merge_pr(
        api,
        repo,
        number,
        sha,
        title=title,
        message=message,
        branch=branch,
        base=base,
        repo_dir=repo_dir,
        token=token,
        wait_checks=wait_checks,
    )
    if isinstance(result, dict):
        result = {**result, "premerge_gate": gate_verdict(gate_inputs, (ok, list(reasons)))}
    return result


def _give_up_live_state(
    core: GitHub,
    repo: str,
    issue: int,
    *,
    labels: set[str] | None = None,
) -> bool | None:
    """Tri-state give-up: True — terminal, False — нет, None — unknown.

    Unknown (ошибка live-read) отличается от позитивного give-up только там,
    где от этого зависит exit code: штатный give-up — не красный run (0),
    а неспособность проверить terminal — настоящая неопределённость (1).
    Для запрета мутаций оба случая fail-closed (см. give_up_is_active).
    """
    if labels is not None:
        return GIVE_UP_LABEL in labels
    try:
        live = live_issue_labels(core, repo, issue)
    except Exception as exc:  # noqa: BLE001 — terminal guard обязан быть fail-closed
        log(
            f"issue #{issue}: cannot verify {GIVE_UP_LABEL} live labels "
            f"({exc}); fail-closed"
        )
        return None
    return GIVE_UP_LABEL in live


def give_up_is_active(
    core: GitHub,
    repo: str,
    issue: int,
    *,
    labels: set[str] | None = None,
) -> bool:
    """Проверить terminal give-up по live-labels; ошибка чтения — fail-closed.

    Проверка кэшированного snapshot недостаточна: give-up может появиться,
    пока publish уже выполняет verify или ждёт checks.  Если live-read не
    удался, merge/dispatch запрещаются — отсутствие доказательства не должно
    превращаться в разрешение на запись в main.
    """
    return _give_up_live_state(core, repo, issue, labels=labels) is not False


def release_give_up_slot(core: GitHub, repo: str, issue: int) -> None:
    """Fallback-освобождение lease, даже если снятие active-label упало."""
    try:
        release_slot_lease(core, repo, issue)
    except Exception as exc:  # noqa: BLE001 — TTL останется последним страховочным
        log(f"issue #{issue}: slot lease не освобождён ({exc}) — освободит TTL")


def external_verify_enabled(manifest: dict[str, Any]) -> bool:
    """Внешняя проверка включается до первого upsert_progress с её статусом."""
    return bool(
        env("VERIFY_REPO")
        and env("VERIFY_TOKEN")
        and manifest.get("require_external_verify", False)
    )


def dispatch_external_verify(
    api: GitHub,
    repo: str,
    head: str,
    *,
    target: str,
    run_id: str,
    issue: int,
    verify_repo: str = "",
    verify_token: str = "",
    publish_url: str | None = None,
    pr_number: int | None = None,
    branch: str = "",
) -> str | None:
    """Поставить external/verify=pending и задиспатчить проверку для head.

    Возвращает ``created_at`` pending-статуса: по нему wait_for_checks
    отсекает stale-статусы прошлых прогонов на том же SHA. Вызывается и при
    первом merge, и повторно, если head сдвинулся после update-branch/rebase.
    """
    if pr_number is not None:
        # The pending status and repository_dispatch must name the same fresh
        # PR head; in particular never dispatch the stale value returned by a
        # read-after-write PR-cache response.
        assert_pr_head(api, repo, int(pr_number), head, branch=branch)
    since = None
    try:
        pending = set_status(
            api, repo, head, "pending", "external verify dispatched",
            publish_url, context=EXTERNAL_CONTEXT,
        )
        since = status_marker(pending)
    except HarnessError as exc:
        # Без pending-маркера свежесть external/verify недоказуема: старый
        # success на том же SHA мог бы закрыть merge без новой проверки.
        raise HarnessError(
            f"cannot set {EXTERNAL_CONTEXT}=pending before dispatch: {exc}; "
            "merge is not allowed without a fresh external check"
        ) from exc
    GitHub(verify_token).post(
        f"/repos/{verify_repo}/dispatches",
        {
            "event_type": "verify-patch",
            "client_payload": {
                "target": target,
                "target_repo": repo,
                "work_repo": env("WORK_REPO") or "",
                "run_id": run_id,
                "head_sha": head,
                "issue": issue,
            },
        },
    )
    log(f"external verify dispatched: {verify_repo} @ {head[:12]}")
    return since


def state_finished(state: dict[str, Any] | None) -> bool:
    """Fail-closed: задача завершена, только если агент явно написал finished.

    ``harness-state.json`` отсутствует (агент не прислал state) или
    ``finished`` не распознан — finished недоказуем, merge блокируется
    premerge gate-ом.
    """
    return bool(state and truthy(str(state.get("finished"))))


def merge_progress_blockers(
    core: GitHub,
    issue_repo: str,
    issue_number: int,
    labels: Iterable[str] = (),
) -> list[str]:
    """Противоречия progress/state, при которых merge запрещён (D4).

    ``progress_check`` и раньше публиковал противоречия комментарием из
    health, но merge шёл дальше. Здесь те же живые комментарии issue
    проверяются жёстким набором правил (``find_merge_blockers``):
    failed-этап при done-утверждении, ``finished: true`` вместе с
    ``harness:failed``, «всё готово» с непустым next, невозможные счётчики.
    Pending/running pr/external/merge не блокируют: их ведёт текущий publish.

    Ошибка чтения комментариев тоже блокирует merge (fail-closed): «не смогли
    проверить» не равно «противоречий нет». Она оборачивается в
    ``ProgressContradictionError``, поэтому PR и ветка сохраняются (keep_pr):
    чинится инфраструктура, а не накопленная работа агента.
    """
    bot = env("HARNESS_BOT_LOGIN") or DEFAULT_BOT_LOGIN
    try:
        comments = core.issue_comments(issue_repo, issue_number)
    except HarnessError as exc:
        raise ProgressContradictionError(
            f"cannot validate progress/state before merge: {exc}"
        ) from exc
    if not isinstance(comments, list):
        # Ответ не той формы — это не доказательство чистоты отчёта.
        # Fail-closed, но с сохранением PR: чинится инфраструктура, а не
        # накопленная работа агента.
        raise ProgressContradictionError(
            "cannot validate progress/state before merge: issue comments "
            f"response is {type(comments).__name__}, not a list"
        )
    return progress_check.scan_merge_blockers(comments, labels, bot=bot)


def record_failure(
    core: GitHub,
    issue_repo: str,
    issue_number: int,
    reason: str,
    *,
    run_url: str | None = None,
    target_api: GitHub | None = None,
    target_repo: str | None = None,
    head: str | None = None,
    pr: dict[str, Any] | None = None,
    branch: str | None = None,
    keep_pr: bool = False,

    stage_detail: str | None = None,
) -> int:
    # Give-up — терминальный результат, а не transient failure.  In-flight
    # publish не имеет права превращать его в failed/blocked, закрывать PR или
    # удалять накопленную ветку.  Ошибка чтения live-labels также означает
    # fail-closed: не трогаем issue, который не можем безопасно классифицировать.
    if give_up_is_active(core, issue_repo, issue_number):
        log(f"issue #{issue_number}: failure skipped because give-up is terminal")
        return 1
    if target_api and target_repo and head:
        try:
            set_status(target_api, target_repo, head, "failure", "harness publish failed", run_url)
        except HarnessError as exc:
            log(f"cannot set failure status: {exc}")
    if target_api and target_repo and pr:
        if give_up_is_active(core, issue_repo, issue_number):
            log(f"issue #{issue_number}: PR left open because give-up is terminal")
            return 1
        if not keep_pr:
            try:
                close_pr(target_api, target_repo, int(pr["number"]))
            except HarnessError as exc:
                log(f"cannot close PR: {exc}")
    if target_api and target_repo and pr and keep_pr:
        # Merge-конфликт: PR оставляем открытым для оператора/повторного
        # прогона, но диагностика должна быть видна в самом PR, а не только
        # в issue.
        try:
            target_api.post(
                f"/repos/{target_repo}/issues/{int(pr['number'])}/comments",
                {
                    "body": redact_text(
                        "## Harness: merge остановлен\n\n"
                        "PR не закрыт: publish не смог привести ветку к mergeable.\n\n"
                        f"```\n{truncate(redact_text(reason), 3000)}\n```"
                    )
                },
            )
        except HarnessError as exc:
            log(f"cannot comment on PR: {exc}")
    # Ветку многошаговой задачи сохраняем: в ней лежит накопленный патч.
    # При merge-конфликте ветка тоже нужна: в ней диагностика и ручное
    # разрешение оператором.
    if target_api and target_repo and branch and not branch.endswith("-continue"):
        if give_up_is_active(core, issue_repo, issue_number):
            log(f"issue #{issue_number}: branch left intact because give-up is terminal")
            return 1
        if not keep_pr:
            try:
                target_api.delete_branch(target_repo, branch)
            except HarnessError as exc:
                log(f"cannot delete branch: {exc}")

    failed_stage = "patch"
    lowered = reason.lower()
    if "external/verify" in lowered or "checks failed" in lowered:
        failed_stage = "external"
    elif "deploy" in lowered or "live verify" in lowered:
        failed_stage = "deploy"
    elif "merge" in lowered or "post-merge" in lowered:
        failed_stage = "merge"
    elif "verify failed" in lowered:
        failed_stage = "verify"
    # Повторная live-проверка непосредственно перед записью failed-state:
    # give-up мог появиться во время закрытия PR/удаления ветки.
    if give_up_is_active(core, issue_repo, issue_number):
        log(f"issue #{issue_number}: failed progress skipped because give-up is terminal")
        return 1
    upsert_progress(
        core,
        issue_repo,
        issue_number,
        **{failed_stage: {"state": "failed", "detail": truncate(redact_text(stage_detail or reason), 180)}},
        done={"state": "failed", "detail": "pipeline остановлен; нужен разбор или manual retry"},
    )

    body = "## Harness: ошибка\n\n"
    body += f"```\n{truncate(redact_text(reason), 6000)}\n```\n"
    if "requires label" in reason:
        body += (
            "\nGuard требует лейблы на issue: `allow-deps` для dependency-файлов "
            "(`package.json`, `package-lock.json`, `requirements*.txt`, …) и "
            "`allow-tests` для тестов. Добавьте нужный лейбл вручную и "
            "перезапустите `core / publish` с тем же `run_id`."
        )
    if run_url:
        body += f"\nRun: {run_url}\n"
    if give_up_is_active(core, issue_repo, issue_number):
        log(f"issue #{issue_number}: failed labels skipped because give-up is terminal")
        return 1
    try:
        core.add_labels(issue_repo, issue_number, ["harness:failed"])
        for label in ("harness:active", "harness:task", "harness:continue", "harness:dry-run", "harness:needs-labels"):
            core.remove_label(issue_repo, issue_number, label)
        core.comment(issue_repo, issue_number, redact_text(body))
    except HarnessError as exc:
        log(f"cannot update issue: {exc}")

    try:
        # P2.1: счётчик ошибок — per issue (в её state-комментарии).
        # Ошибка в issue A больше не двигает счётчик issue B.
        if give_up_is_active(core, issue_repo, issue_number):
            log(f"issue #{issue_number}: failure counter skipped because give-up is terminal")
            return 1
        failures = increment_failure(core, issue_repo, issue_number)
        # Глобальная переменная — агрегат для health, не триггер блокировки.
        # Значение переменной оператор мог испортить вручную: мусор в ней не
        # должен ронять publish мимо except Exception в main().
        raw_total = core.get_variable(issue_repo, FAILURE_VAR)
        try:
            current = int(str(raw_total or "0").strip() or "0")
        except ValueError:
            current = 0
        core.set_variable(issue_repo, FAILURE_VAR, str(current + 1))
        if failures >= BLOCK_AFTER:
            core.add_labels(issue_repo, issue_number, ["harness:blocked"])
            if failures >= GLOBAL_PAUSE_AFTER:
                # Страховка: одна и та же issue падает третий раз — это уже
                # похоже на системную поломку, а не на ошибку задачи.
                core.set_variable(issue_repo, PAUSE_VAR, "true")
            core.comment(
                issue_repo,
                issue_number,
                "## Harness остановлен для этой задачи\n\n"
                f"Две ошибки подряд в этой задаче (счётчик: {failures}). "
                "Добавлен `harness:blocked` — остальные задачи продолжают работу. "
                "Разберите лог и запустите `core / resume`."
                + (
                    " Глобальная пауза `HARNESS_PAUSED=true` включена: "
                    "третья ошибка в одной задаче."
                    if failures >= GLOBAL_PAUSE_AFTER
                    else ""
                ),
            )
    except Exception as exc:  # noqa: BLE001 — счётчик не должен ронять publish
        log(f"cannot update failure counter: {exc}")
    return 1


def record_transient(
    core: GitHub,
    issue_repo: str,
    issue_number: int,
    reason: str,
    *,
    run_url: str | None = None,
    target_api: GitHub | None = None,
    target_repo: str | None = None,
    pr: dict[str, Any] | None = None,
    branch: str | None = None,
    head: str | None = None,
    state: dict[str, Any] | None = None,
    iteration: int = 0,
    run_id: str = "",
) -> int:
    """Keep PR/branch and continue-state on transient sync/reviewer outages.

    Unlike ``record_failure`` this path performs no destructive cleanup, adds
    no ``harness:failed`` label and never touches either failure counter.
    """
    try:
        upsert_progress(
            core,
            issue_repo,
            issue_number,
            merge={
                "state": "running",
                "detail": f"transient; повтор publish на exact head: {truncate(redact_text(reason), 150)}",
            },
            done={
                "state": "running",
                "detail": "PR и ветка сохранены; нужен retry publish/review",
            },
        )
    except Exception as exc:  # noqa: BLE001 — reporting must not become destructive
        log(f"cannot update transient progress: {exc}")

    body = (
        "## Harness: временная пауза перед merge\n\n"
        "Точный head SHA не подтверждён или независимый reviewer временно "
        "недоступен. Это не reject задачи: PR и ветка оставлены открытыми, "
        "`harness:failed` и счётчик ошибок не изменяются.\n\n"
        f"```\n{truncate(redact_text(reason), 4000)}\n```\n\n"
        "Что дальше: повторный publish заново сверит PR API с remote git и "
        "запустит checks/meta-review только на authoritative head."
    )
    if branch:
        body += f"\n\nВетка `{branch}` сохранена."
    if head:
        body += f" Ожидаемый head: `{head}`."
    if run_url:
        body += f"\nRun: {run_url}\n"
    try:
        core.add_labels(issue_repo, issue_number, ["harness:continue"])
        for label in (
            "harness:active",
            "harness:task",
            "harness:failed",
            "harness:blocked",
            "harness:needs-labels",
        ):
            core.remove_label(issue_repo, issue_number, label)
        core.comment(issue_repo, issue_number, redact_text(body))
    except Exception as exc:  # noqa: BLE001
        log(f"cannot update issue after transient: {exc}")

    if target_api and target_repo and pr:
        try:
            target_api.post(
                f"/repos/{target_repo}/issues/{int(pr['number'])}/comments",
                {
                    "body": redact_text(
                        "## Harness: transient exact-SHA/reviewer pause\n\n"
                        "PR остаётся открытым, ветка не удаляется. Force/rebase "
                        "по этой ошибке не выполняются. Следующий publish "
                        "повторит sync и review на authoritative head.\n\n"
                        f"```\n{truncate(redact_text(reason), 2500)}\n```"
                    )
                },
            )
        except Exception as exc:  # noqa: BLE001
            log(f"cannot comment transient on PR: {exc}")

    # Preserve a real continue-state even for an artifact without a prior
    # state file.  No next-iteration dispatch is triggered from the error
    # handler: scheduled/manual retry must first obtain an exact head.
    transient_state = dict(
        state
        or {
            "iteration": max(1, iteration),
            "finished": False,
            "plan": [],
        }
    )
    # The per-issue failure counter lives in the same single state comment that
    # post_state replaces wholesale.  Dropping it here would silently reset the
    # counter (two transient outages would never block a broken task).  Keep
    # the published value; the artifact cannot be more authoritative than it.
    published = latest_published_state(core, issue_repo, issue_number) or {}
    if published.get("failures") is not None:
        transient_state["failures"] = published["failures"]
    transient_state["next"] = (
        "Retry publish: resolve authoritative PR head and rerun exact-SHA checks/review."
    )
    try:
        post_state(
            core,
            issue_repo,
            issue_number,
            transient_state,
            max(1, iteration),
            pr_url=(pr or {}).get("html_url"),
            head=head,
            run_id=run_id,
            verify="transient head/reviewer pause; retry required",
        )
    except Exception as exc:  # noqa: BLE001
        log(f"cannot save transient continue-state: {exc}")
    return 0


def label_only_violations(violations: list[str]) -> list[str]:
    """Лейблы, которых не хватило, если других причин отказа guard нет."""
    needed: set[str] = set()
    for violation in violations:
        if violation.startswith("dependency file requires label "):
            needed.add("allow-deps")
        elif violation.startswith("test file requires label "):
            needed.add("allow-tests")
        else:
            return []
    return sorted(needed)


def record_needs_labels(
    core: GitHub,
    issue_repo: str,
    issue_number: int,
    reason: str,
    *,
    needed: list[str],
    run_id: str,
    run_url: str | None,
) -> int:
    """Отказ только из-за лейблов — это конфигурация, не сбой агента.

    Не увеличивает HARNESS_FAILURES и не ставит harness:failed/harness:blocked:
    две такие задачи подряд не должны останавливать весь харнес.
    """
    if give_up_is_active(core, issue_repo, issue_number):
        log(f"issue #{issue_number}: needs-labels skipped because give-up is terminal")
        return 0
    upsert_progress(
        core,
        issue_repo,
        issue_number,
        patch={"state": "failed", "detail": truncate(redact_text(reason), 180)},
        done={
            "state": "running",
            "detail": "ожидает allow-deps/allow-tests и повтор publish с тем же run_id",
        },
    )
    labels = ", ".join(f"`{name}`" for name in needed) or "—"
    body = (
        "## Harness: нужны лейблы\n\n"
        f"Guard отклонил патч только из-за отсутствующих лейблов: {labels}. "
        "Это настройка задачи, а не ошибка модели — счётчик ошибок не увеличен.\n\n"
        f"```\n{truncate(redact_text(reason), 4000)}\n```\n\n"
        "Что сделать:\n"
        "1. Добавьте перечисленные лейблы в issue.\n"
        "2. Перезапустите `core / publish` с теми же `target`, `issue`, "
        f"`run_id={run_id}` и `work_repo` "
        "(`force_merge=true`, если включён `HARNESS_DRY_RUN`).\n"
    )
    if run_url:
        body += f"\nRun: {run_url}\n"
    if give_up_is_active(core, issue_repo, issue_number):
        log(f"issue #{issue_number}: needs-labels labels skipped because give-up is terminal")
        return 0
    try:
        core.add_labels(issue_repo, issue_number, ["harness:needs-labels"])
        for label in ("harness:active", "harness:task", "harness:continue"):
            core.remove_label(issue_repo, issue_number, label)
        core.comment(issue_repo, issue_number, redact_text(body))
    except HarnessError as exc:
        log(f"cannot update issue: {exc}")
    return 0


def park_for_dependencies(
    core: GitHub,
    issue_repo: str,
    issue_number: int,
    status: DepStatus,
    *,
    run_url: str | None = None,
) -> int:
    """Неудовлетворённые Depends-on: работа сохранена, issue запаркован.

    Это НЕ ``record_failure``: PR не закрывается, ветка не удаляется,
    счётчик ошибок не растёт. Issue уходит в ``harness:publish`` —
    ``core / dispatch`` (resume_publish) повторит publish для открытого
    PR, когда зависимости выполнятся. Лейбл publish ставится ДО снятия
    queue-лейблов, а ``harness:active`` снимается ПОСЛЕДНИМ (R1=b,
    владелец 2026-12-20), чтобы issue ни на миг не осталась без
    queue-маркера.
    """
    # redact до усечения: токен на границе 180 не должен остаться сырым префиксом.
    detail = truncate(redact_text(status.detail()), 180)
    # preserve_terminal: give-up мог появиться между live-проверкой
    # вызывающего и этой записью. Парковка не должна ни перезаписать
    # терминальный done=give-up, ни вернуть issue в очередь лейблом
    # harness:publish (resume_publish воскресил бы задачу).
    if not upsert_progress(
        core,
        issue_repo,
        issue_number,
        preserve_terminal=True,
        merge={
            "state": "pending",
            "detail": truncate(redact_text(f"Depends-on не выполнены: {detail}"), 180),
        },
        done={
            "state": "running",
            "detail": "issue запаркован в harness:publish до выполнения Depends-on",
        },
    ):
        log(
            f"issue #{issue_number}: dependency park skipped because progress "
            "was not written (give-up is terminal or API error)"
        )
        return 0
    body = (
        "## Harness: ожидание зависимостей Depends-on\n\n"
        "Publish не завершён: не выполнены зависимости из тела issue.\n\n"
        f"```\n{truncate(redact_text(detail), 1000)}\n```\n\n"
        "PR не закрыт, ветка не удалена. Issue переведён в `harness:publish`: "
        "когда зависимости будут закрыты с лейблом `harness:done`, "
        "`core / dispatch` (resume publish) повторит publish для открытого PR.\n"
    )
    if run_url:
        body += f"\nRun: {run_url}\n"
    try:
        core.add_labels(issue_repo, issue_number, ["harness:publish"])
        # R1=b (владелец 2026-12-20): active снимается последним, после
        # task/continue. R2=a: harness:dry-run НЕ снимается — resume
        # восстанавливает dry-run-парковку вместо forced merge (см.
        # resume_publish в scripts/dispatch.py).
        for label in ("harness:task", "harness:continue", "harness:active"):
            core.remove_label(issue_repo, issue_number, label)
        core.comment(issue_repo, issue_number, redact_text(body))
    except HarnessError as exc:
        log(f"cannot park issue for dependencies: {exc}")
    return 0


def sync_parent_after_close(core: GitHub, issue_repo: str, issue_number: int) -> None:
    """A4: после закрытия issue синхронизировать закрытие её родителя.

    Вызывается после каждого успешного закрытия issue: если у неё есть
    саб-ишью и все они закрыты, родитель-ишью закроется сам. Отсутствие
    детей (action="no_children") — норма. Любая ошибка синхронизации
    логируется и не роняет publish: issue уже закрыта, а sync повторится
    при закрытии следующей sibling-задачи.
    """
    try:
        # Ленивый импорт: scripts.subissues самодостаточен, а мок в тестах
        # ставится на scripts.subissues.sync_parent_closure.
        from scripts.subissues import sync_parent_closure

        summary = sync_parent_closure(core, issue_repo, issue_number)
        log(
            f"parent closure sync for #{issue_number}: "
            f"{summary.get('action')} "
            f"({summary.get('closed_children')}/{summary.get('children')} children closed)"
        )
    except Exception as exc:  # noqa: BLE001
        log(f"cannot sync parent closure for #{issue_number}: {exc}")


def pr_files_for_summary(
    target_api: GitHub, target_repo: str, pr: dict[str, Any]
) -> list[str]:
    """Список файлов PR из API — запасной источник для итогового блока.

    Локальный diff пустеет на финальных state-only/reuse_pr_only итерациях
    (base_sha — это tip накопленной ветки, то есть сам PR head), и список
    файлов в блоке выглядел как «—». API отдаёт фактический состав PR.
    Любой сбой лишь оставляет прежнее «—»: блок вспомогательный.
    """
    try:
        data = target_api.get(
            f"/repos/{target_repo}/pulls/{int(pr['number'])}/files?per_page=100"
        )
        if not isinstance(data, list):
            return []
        return [
            str(item["filename"])
            for item in data
            if isinstance(item, dict) and item.get("filename")
        ]
    except Exception as exc:  # noqa: BLE001
        log(f"cannot fetch PR files for merge summary: {exc}")
        return []


def pr_changed_files(
    target_dir: Path,
    report_base: str,
    base_ref: str,
    target_api: GitHub | None = None,
    target_repo: str = "",
    pr: dict[str, Any] | None = None,
) -> list[str]:
    """Файлы PR для итогового блока: что реально изменилось в PR.

    Порядок источников:
    1. diff против ветки-базы (``origin/<base>``) — полный состав PR;
    2. diff против ``report_base`` (base_sha) — запасной локальный вариант;
    3. состав PR из API — последний рубеж, когда в shallow-клоне нет нужных
       ref'ов (финальная state-only итерация переиспользует PR прошлой).

    Живой баг (core#24, PR sandbox#23): в continue-итерации ``base_sha`` — это
    tip накопленной ветки, то есть сам PR head, поэтому ``git diff base_sha
    HEAD`` пуст и в блоке было «Файлы: —».
    """
    for base in (base_ref, report_base):
        files = changed_files(target_dir, base)
        if files:
            return files
    if target_api is not None and pr and pr.get("number") and target_repo:
        return pr_files_for_summary(target_api, target_repo, pr)
    return []


def merge_summary_block(
    *,
    issue_title: str,
    issue_body: str,
    pr: dict[str, Any],
    route: str | None,
    files: list[str],
    verify_report: dict[str, Any],
    external_enabled: bool = True,
    deploy: Any = None,
    merge_sha: str = "",
    manual_evidence: str = "",
    forced: bool = False,
) -> str:
    """P2.6: человеческий итог закрытия по PR — «Сделано / Проверено / Осталось».

    Блок вспомогательный: вызывающая сторона оборачивает его в try/except,
    чтобы ошибка разбора/рендера не помешала закрытию issue. Данные берутся
    из уже имеющихся аргументов publish — без новых сетевых вызовов.
    """
    checks = ", ".join(
        f"{c['name']}={'ok' if c['ok'] else 'fail'}"
        for c in verify_report.get("checks", [])
    )
    performed = [
        str(check.get("command") or check.get("name") or "")
        for check in verify_report.get("checks", [])
        if check.get("ok")
    ]
    coverage = build_coverage(
        parse_done_when(str(issue_body or "")),
        performed,
        manual_evidence=manual_evidence,
    )
    # Подтверждённое агентом вручную не является «осталось»: пункт уходит в
    # «Проверено» с явной пометкой, что подтверждение не автоматическое.
    uncovered = [
        item for item in coverage.get("items", [])
        if str(item.get("status")) not in ("covered", "manual")
    ]
    confirmed = [
        item for item in coverage.get("items", [])
        if str(item.get("status")) == "manual"
    ]
    deploy_info = deploy if isinstance(deploy, dict) else {}
    deploy_state = str(deploy_info.get("state") or "не выполнялся")
    deploy_detail = str(deploy_info.get("detail") or "").strip()
    deploy_url = str(deploy_info.get("url") or "").strip()
    deploy_line = deploy_state + (f" — {deploy_detail}" if deploy_detail else "")
    if deploy_url:
        deploy_line += f" ({deploy_url})"
    external_line = "пройдена" if external_enabled else "выключена (manifest)"
    merge_line = f" (`{merge_sha[:12]}`)" if merge_sha else ""
    file_names = [str(name) for name in files]
    if len(file_names) > 20:
        file_names = file_names[:20] + [f"…и ещё {len(file_names) - 20}"]

    summary = coverage.get("summary") or {}
    total = int(summary.get("total") or 0)
    covered_count = int(summary.get("covered") or 0)
    done_when_line = "- Done when: —"
    if total:
        parts = [f"{covered_count}/{total} покрыто проверками"]
        if confirmed:
            parts.append(f"{len(confirmed)} подтверждено отчётом агента")
        if uncovered:
            parts.append(f"{len(uncovered)} без покрытия")
        done_when_line = "- Done when: " + ", ".join(parts)

    lines = [
        "### Сделано",
        "",
        f"- Задача: {issue_title or '—'}",
        f"- PR: {pr.get('html_url') or '—'}{merge_line}",
        f"- Маршрут: `{route or 'unknown'}`",
        f"- Файлы: {', '.join(file_names) or '—'}",
        "",
        "### Проверено",
        "",
        f"- Verify: {checks or '—'}",
        f"- Внешняя проверка: {external_line}",
        f"- Deploy: {deploy_line}",
        done_when_line,
    ]
    if forced:
        # Bypass FORCE_MERGE обязан оставаться видимым в итоговом отчёте.
        lines.append(
            "- Premerge gate: **обойдён FORCE_MERGE** — merge без полного набора "
            "гейт-свидетельств (см. merge commit)"
        )
    for item in confirmed:
        lines.append(
            f"- Ручная проверка агента: {item.get('text') or '—'} "
            "(подтверждено отчётом агента)"
        )
    lines += ["", "### Осталось", ""]
    if uncovered:
        lines.extend(
            f"- [ ] {item.get('text') or '—'} — {item.get('status')}"
            for item in uncovered
        )
    else:
        lines.append("- —")
    return "\n".join(lines)


PAIR_MARKER_RE = re.compile(r"<!--\s*ab-pair:([A-Za-z0-9_.-]+)\s*-->")


def is_ab_pair(issue: dict[str, Any]) -> bool:
    """A/B-пару узнаём по маркеру `<!-- ab-pair:... -->` в теле issue.

    Переменная `HARNESS_DRY_RUN=true` действует только на такие issue:
    обычные задачи при переменной=true идут LIVE (merge). Старые A/B-issues
    без маркера в body, но с лейблом `harness:dry-run`, остаются в dry-run
    через лейбл — эта функция их не трогает (лейбл проверяется отдельно).
    """
    return bool(PAIR_MARKER_RE.search(str(issue.get("body") or "")))


def compute_issue_dry_run(
    *,
    labels: set[str],
    issue: dict[str, Any],
    dry_run_var: bool,
    dry_run_all_var: bool,
    force_merge: bool,
) -> bool:
    """Dry-run за issue (per-issue, не глобально).

    - лейбл `harness:dry-run` — всегда dry-run (оператор / ab_batch);
    - `HARNESS_DRY_RUN_ALL=true` — явный глобальный dry-run (старое поведение);
    - `HARNESS_DRY_RUN=true` — только A/B-issues (маркер `<!-- ab-pair:` в body);
      обычные задачи при переменной=true идут LIVE (merge), не ломаются батчем.
    `force_merge` выключает любой dry-run.
    """
    if force_merge:
        return False
    if "harness:dry-run" in labels:
        return True
    if dry_run_all_var:
        return True
    if dry_run_var and is_ab_pair(issue):
        return True
    return False


def apply_dry_run_labels(core: GitHub, issue_repo: str, issue_number: int) -> None:
    """Метки issue после dry-run publish (PR создан, merge отложен).

    PR создан и проверен — прежний terminal-failed (например, после
    упавшего dispatch) больше не описывает состояние задачи.
    Живой факт 2026-12-07: issues 18–23 после повторного publish остались
    с `harness:failed` рядом с `harness:dry-run`, и очередь выглядела
    как «упавшие, ждут retry».
    """
    if give_up_is_active(core, issue_repo, issue_number):
        log(f"issue #{issue_number}: dry-run labels skipped because give-up is terminal")
        return
    core.add_labels(issue_repo, issue_number, ["harness:dry-run"])
    core.remove_label(issue_repo, issue_number, "harness:active")
    core.remove_label(issue_repo, issue_number, "harness:failed")


def record_success(
    core: GitHub,
    issue_repo: str,
    issue_number: int,
    *,
    pr: dict[str, Any],
    route: str | None,
    files: list[str],
    verify_report: dict[str, Any],
    external_enabled: bool = True,
    issue_title: str = "",
    issue_body: str = "",
    deploy: Any = None,
    merge_sha: str = "",
    manual_evidence: str = "",
    forced: bool = False,
) -> None:
    merge_detail = f"PR #{pr['number']} замержен"
    if forced:
        # Bypass FORCE_MERGE обязан быть виден и в progress-блоке issue.
        merge_detail += " (FORCE_MERGE: premerge gate обойдён)"
    # Даже если give-up появился буквально после merge, issue не должна быть
    # переведена в done/closed поверх терминального состояния.
    if give_up_is_active(core, issue_repo, issue_number):
        log(f"issue #{issue_number}: success finalization skipped because give-up is terminal")
        return
    success_updates: dict[str, Any] = {
        "merge": {"state": "done", "detail": merge_detail},
    }
    if external_enabled:
        success_updates["external"] = {
            "state": "done", "detail": "внешняя проверка пройдена"
        }
    upsert_progress(
        core,
        issue_repo,
        issue_number,
        **success_updates,
        done={
            "state": "done",
            "detail": "issue закрыта после merge",
            "url": (
                f"{env('GITHUB_SERVER_URL', 'https://github.com').rstrip('/')}"
                f"/{issue_repo}/issues/{issue_number}"
            ),
        },
    )
    try:
        summary = merge_summary_block(
            issue_title=issue_title,
            issue_body=issue_body,
            pr=pr,
            route=route,
            files=files,
            verify_report=verify_report,
            external_enabled=external_enabled,
            deploy=deploy,
            merge_sha=merge_sha,
            manual_evidence=manual_evidence,
            forced=forced,
        )
    except Exception as exc:  # noqa: BLE001
        # Итог вспомогательный: его сбой не должен отменять закрытие issue.
        log(f"cannot build merge summary: {exc}")
        checks = ", ".join(
            f"{c['name']}={'ok' if c['ok'] else 'fail'}"
            for c in verify_report.get("checks", [])
        )
        summary = (
            f"- PR: {pr.get('html_url')}\n"
            f"- Маршрут: `{route or 'unknown'}`\n"
            f"- Файлы: {', '.join(files) or '—'}\n"
            f"- Verify: {checks or '—'}\n"
        )
        if forced:
            summary += "- Premerge gate: **обойдён FORCE_MERGE**\n"
    body = "## Harness: готово\n\n" + summary + "\n"
    # Вторая live-проверка непосредственно перед done/close: give-up мог
    # появиться после merge, пока строился summary. Merge уже в main, но
    # issue поверх terminal не закрываем и done не ставим.
    if give_up_is_active(core, issue_repo, issue_number):
        log(f"issue #{issue_number}: success labels skipped because give-up is terminal")
        return
    try:
        core.add_labels(issue_repo, issue_number, ["harness:done"])
        for label in (
            "harness:active",
            "harness:failed",
            "harness:blocked",
            "harness:needs-approval",
            "harness:needs-labels",
            "harness:dry-run",
            "harness:task",
            "harness:continue",
        ):
            core.remove_label(issue_repo, issue_number, label)
        core.comment(
            issue_repo, issue_number, redact_text(body)
        )
        core.close_issue(issue_repo, issue_number)
        sync_parent_after_close(core, issue_repo, issue_number)
    except HarnessError as exc:
        log(f"cannot finalize issue: {exc}")
    try:
        reset_failures(core, issue_repo, issue_number)
    except HarnessError as exc:
        log(f"cannot reset failure counter: {exc}")


def record_approval(
    core: GitHub,
    issue_repo: str,
    issue_number: int,
    *,
    pr: dict[str, Any],
    approval_paths: list[str],
    run_url: str | None,
) -> None:
    body = (
        "## Harness: нужен approve\n\n"
        f"PR: {pr.get('html_url')}\n\n"
        "Патч затрагивает kernel-пути core:\n"
        + "\n".join(f"- `{p}`" for p in approval_paths)
        + "\n\nMerge только вручную. После merge закрой issue."
    )
    if run_url:
        body += f"\n\nRun: {run_url}"
    # Единственная live-проверка стоит ДО progress-записи и меток: иначе
    # терминальный done=give-up перезаписывался бы на approval/running, а
    # отказ от меток приходил уже после порчи терминала. preserve_terminal
    # закрывает остаточную гонку между проверкой и записью.
    state = _give_up_live_state(core, issue_repo, issue_number)
    if state is True:
        log(f"issue #{issue_number}: approval skipped because give-up is terminal")
        return
    if state is None:
        log(f"issue #{issue_number}: approval deferred because live labels unavailable")
        return
    if not upsert_progress(
        core,
        issue_repo,
        issue_number,
        preserve_terminal=True,
        merge={"state": "running", "detail": "ждёт ручного approve/merge kernel PR"},
        done={"state": "running", "detail": "автономный pipeline остановлен до approve"},
    ):
        log(f"issue #{issue_number}: approval labels skipped because progress was not written")
        return
    try:
        core.add_labels(issue_repo, issue_number, ["harness:needs-approval"])
        for label in ("harness:active", "harness:task", "harness:continue", "harness:dry-run", "harness:needs-labels"):
            core.remove_label(issue_repo, issue_number, label)
        core.comment(issue_repo, issue_number, redact_text(body))
    except HarnessError as exc:
        log(f"cannot update approval issue: {exc}")
    # Approve — не успешное завершение задачи: счётчик ошибок не сбрасываем.


def kernel_auto_merge_enabled() -> bool:
    """HARNESS_KERNEL_AUTO_MERGE: по умолчанию включён; пустое/мусор — default."""
    raw = env("HARNESS_KERNEL_AUTO_MERGE", "true").strip().lower()
    if not raw:
        return True
    return raw in {"1", "true", "yes", "on"}


def dispatch_kernel_merge(
    core: GitHub,
    target_api: GitHub,
    issue_repo: str,
    issue_number: int,
    *,
    target_repo: str,
    pr: dict[str, Any],
    head: str,
    approval_paths: list[str],
    run_url: str | None,
) -> bool:
    """Dispatch независимого AI-review и доверенного merge вместо ручного approve.

    Два события:
      1. `meta-review` в fah-verify (payload: repo/pr/head_sha) —
         check run `meta-review` на head SHA ставит независимый ревьюер;
      2. `kernel-merge` в manage-репо из fah.config.yml (роль manage;
         payload: repo/pr/head_sha/issue) —
         доверенный мерджер сливает PR только при зелёных гейтах
         (review success от App ревьюера, harness/verify + external/verify +
         native `test`, immune-пути, kill switches).

    Возвращает True, если оба dispatch'а отправлены. Иначе False — вызывающий
    код обязан откатиться к record_approval (needs-approval), чтобы контур
    не завис молча.
    """
    verify_repo = env("VERIFY_REPO").strip()
    verify_token = env("VERIFY_TOKEN").strip()
    # Fallback имени manage-репо — из fah.config.yml (роль manage), не
    # литералом: rename = правка конфига + пина во всех репо.
    manage_repo = env("HARNESS_MANAGE_REPO").strip() or repo_full_for_owner(
        target_repo.split("/", 1)[0], "manage"
    )
    manage_token = env("MANAGE_TOKEN").strip()
    missing = [
        name
        for name, value in (
            ("VERIFY_REPO", verify_repo),
            ("VERIFY_TOKEN", verify_token),
            ("MANAGE_TOKEN", manage_token),
        )
        if not value
    ]
    if missing:
        log(
            "kernel auto-merge отключён: не заданы "
            + ", ".join(missing)
            + " — fallback на needs-approval"
        )
        return False

    pr_number = int(pr["number"])
    pr_url = str(pr.get("html_url") or "")
    head_sha = str(head)
    branch = str((pr.get("head") or {}).get("ref") or "")
    # Both kernel dispatches are independent writes; each needs its own fresh
    # exact-head proof rather than reusing a check from the previous dispatch.
    assert_pr_head(target_api, target_repo, pr_number, head_sha, branch=branch)
    if give_up_is_active(core, issue_repo, issue_number):
        log(f"issue #{issue_number}: meta-review skipped because give-up is terminal")
        return False
    try:
        verify_gh = GitHub(verify_token)
        # Выбор потока ревью (схема владельца 2026-12-17): свободный поток
        # с наименьшим номером по live active meta-review runs. Сбой API —
        # dispatch без stream-полей (ревьюер выберет поток сам).
        stream, assumed_active, fallback_streams = select_review_stream(
            verify_gh, verify_repo
        )
        client_payload: dict[str, Any] = {
            "repo": target_repo,
            "pr": pr_number,
            "head_sha": head_sha,
        }
        client_payload.update(
            stream_payload_fields(stream, assumed_active, fallback_streams)
        )
        verify_gh.post(
            f"/repos/{verify_repo}/dispatches",
            {
                "event_type": "meta-review",
                "client_payload": client_payload,
            },
        )
        if stream is not None:
            log(
                f"meta-review stream selected: stream={stream} "
                f"(assumed_active={assumed_active}, fallback={fallback_streams})"
            )
        elif assumed_active is None:
            log(
                "meta-review stream selection failed (verify API unavailable); "
                "dispatching without stream"
            )
        else:
            log(
                f"meta-review streams exhausted (busy={assumed_active}); "
                "dispatching without stream"
            )
        log(f"meta-review dispatched: {verify_repo} for {target_repo}#{pr_number} @ {head_sha[:12]}")
    except Exception as exc:  # noqa: BLE001 — dispatch не должен ронять publish
        log(f"cannot dispatch meta-review for {target_repo}#{pr_number}: {exc}")
        return False
    assert_pr_head(target_api, target_repo, pr_number, head_sha, branch=branch)
    # Trusted merge — запись в main. Между review и merge terminal мог
    # появиться, поэтому проверяем live-labels ещё раз непосредственно перед
    # kernel-merge dispatch.
    if give_up_is_active(core, issue_repo, issue_number):
        log(f"issue #{issue_number}: kernel-merge skipped because give-up is terminal")
        return False
    try:
        GitHub(manage_token).post(
            f"/repos/{manage_repo}/dispatches",
            {
                "event_type": "kernel-merge",
                "client_payload": {
                    "repo": target_repo,
                    "pr": pr_number,
                    "head_sha": head_sha,
                    "issue": issue_number,
                    "issue_repo": issue_repo,
                },
            },
        )
        log(f"kernel-merge dispatched: {manage_repo} for {target_repo}#{pr_number} @ {head_sha[:12]}")
    except Exception as exc:  # noqa: BLE001 — dispatch не должен ронять publish
        log(f"cannot dispatch kernel-merge for {target_repo}#{pr_number}: {exc}")
        return False

    # Merge dispatch уже отправлен, но issue-level state нельзя переписывать
    # поверх появившегося give-up. Возвращаем True: fallback в needs-approval
    # не нужен, потому что trusted-merge contour уже запущен.
    if give_up_is_active(core, issue_repo, issue_number):
        log(
            f"issue #{issue_number}: kernel merge comments skipped because "
            "give-up is terminal"
        )
        return True

    paths = "\n".join(f"- `{p}`" for p in approval_paths) or "- (не определены)"
    body = (
        "## Harness: kernel PR — независимый AI review → trusted merge\n\n"
        f"PR: {pr_url}\n\n"
        "Патч затрагивает kernel-пути core:\n"
        f"{paths}\n\n"
        "Вместо ручного approve запущен контур:\n"
        "1. `verify / meta-review` — независимый AI-ревьюер ставит check run "
        "`meta-review` на head SHA (дифф против задачи из issue, immune-пути запрещены);\n"
        "2. `manage / kernel-merge` — доверенный мерджер: сольёт PR только при "
        "`meta-review` = success от App ревьюера, зелёных `harness/verify` + "
        "`external/verify` + нативном `test`, отсутствии immune-путей и "
        "выключенных kill switch (`HARNESS_META_EDIT_PAUSE` / `HARNESS_PAUSED`).\n\n"
        "Ручной merge не требуется. Если ревью отклонит PR или гейт не пройдёт — "
        "PR останется открытым, причина будет в check run / комментарии в PR."
    )
    if run_url:
        body += f"\n\nRun: {run_url}"
    try:
        core.comment(issue_repo, issue_number, redact_text(body))
        for label in ("harness:active", "harness:task", "harness:continue", "harness:dry-run", "harness:needs-labels"):
            core.remove_label(issue_repo, issue_number, label)
    except HarnessError as exc:
        log(f"cannot comment kernel merge dispatch on issue: {exc}")
    try:
        target_api.post(
            f"/repos/{target_repo}/issues/{pr_number}/comments",
            {
                "body": (
                    "kernel PR: запущен независимый AI review → trusted merge "
                    "(`verify / meta-review` + `manage / kernel-merge`). "
                    "Ручной merge не требуется; статус — в check run `meta-review`."
                )
            },
        )
    except Exception as exc:  # noqa: BLE001 — комментарий в PR не критичен
        log(f"cannot comment kernel merge dispatch on PR: {exc}")
    if give_up_is_active(core, issue_repo, issue_number):
        log(f"issue #{issue_number}: kernel progress skipped because give-up is terminal")
        return True
    upsert_progress(
        core,
        issue_repo,
        issue_number,
        merge={"state": "running", "detail": "независимый AI review → trusted merge"},
        done={"state": "running", "detail": "kernel PR: ждём ревью и доверенный merge"},
    )
    return True


_MISSING = object()


def _json_too_deep(value: Any, limit: int = MAX_STATE_DEPTH) -> bool:
    """Итеративно: превышает ли JSON-значение depth-limit (без str/repr).

    ``str()``/``repr()`` глубокого значения стоит сотни миллисекунд до
    RecursionError, поэтому глубину проверяем до печати. Стек итераторов:
    память O(depth), а не O(width) на плоском широком списке.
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


def _check_json_depth(
    value: Any, label: str = "harness state", limit: int = MAX_STATE_DEPTH
) -> None:
    """Итеративно проверить вложенность внешнего JSON-значения до дампа.

    ``state_comment`` сериализует state с ``indent=2``: размер вывода
    квадратичен по глубине (глубина 40000 → гигабайты), а на Python 3.12
    рекурсивный энкодер ещё и падает RecursionError. common.py держат другие
    PR, поэтому guard стоит на стороне вызывающего. Обход итеративный: на
    том же входе рекурсивная проверка упала бы сама.
    """
    if _json_too_deep(value, limit):
        raise HarnessError(
            f"{label} is nested too deeply (limit {limit}); "
            "refusing to serialize it"
        )


def _check_state_depth(value: Any, limit: int = MAX_STATE_DEPTH) -> None:
    _check_json_depth(value, label="harness state", limit=limit)


def _subagents_env_value(subagents: Any) -> str:
    """JSON для HARNESS_SUBAGENTS: только dict, depth-guard и size-cap.

    meta.json пишет агент: 40000-вложенный subagents проходит load_meta и
    validate_meta, а json.dumps на нём падает RecursionError, чьё сообщение
    содержит repr объекта (сотни килобайт). Guard итеративный, а сообщение
    об ошибке короткое и без исходного исключения.

    Size-cap: значение уходит в каждый git-субпроцесс через git_env(), а
    execve отклоняет одну env-строку от 128 KiB (E2BIG). Плоский 10MB dict
    проходит depth-guard (глубина 1), поэтому длину JSON в utf-8 ограничиваем
    MAX_SUBAGENTS_ENV_BYTES. Превышение — HarnessError, как и depth-guard:
    publish() превращает её в record_failure, а невалидный env не создаётся.
    """
    if not isinstance(subagents, dict):
        return "{}"
    _check_json_depth(subagents, label="artifact subagents")
    try:
        serialized = json.dumps(subagents)
    except RecursionError:
        raise HarnessError(
            "artifact subagents is nested too deeply to serialize"
        ) from None
    except ValueError:
        # int длиннее 4300 цифр: str() бросает ValueError ещё до записи
        # результата; исходное сообщение не пробрасываем.
        raise HarnessError(
            "artifact subagents contains a value too large to serialize"
        ) from None
    size = len(serialized.encode("utf-8"))
    if size > MAX_SUBAGENTS_ENV_BYTES:
        raise HarnessError(
            "artifact subagents is too large for the environment "
            f"({size} bytes > {MAX_SUBAGENTS_ENV_BYTES}); refusing to export it"
        )
    return serialized


def post_state(
    core: GitHub,
    repo: str,
    issue: int,
    state: dict[str, Any],
    iteration: int,
    *,
    pr_url: str | None = None,
    head: str | None = None,
    run_id: str | None = None,
    verify: str = "ok",
) -> None:
    """Опубликовать состояние итерации, чтобы ход задачи был виден в issue.

    Комментарий один и обновляется на месте: state, поставленный сразу после
    take_state(), не теряется при падении guard/verify и не дублируется.
    """
    if give_up_is_active(core, repo, issue):
        log(f"issue #{issue}: state skipped because give-up is terminal")
        return
    try:
        posted_subagents = json.loads(os.environ.get("HARNESS_SUBAGENTS") or "{}")
    except (ValueError, RecursionError):
        # Битый env: ValueError (включая JSONDecodeError и лимит цифр int)
        # или RecursionError на глубокой вложенности. Не роняем state-post.
        posted_subagents = {}
    if not isinstance(posted_subagents, dict):
        posted_subagents = {}
    posted_state = {
        **(state or {}),
        "subagents": posted_subagents or state.get("subagents"),
        "iteration": iteration,
        "verify": verify,
        "pr": pr_url if pr_url is not None else state.get("pr"),
        # Run ledger: по issue можно восстановить всю цепочку.
        "run_id": run_id,
        "head_sha": head,
        "work_run_url": env("WORK_RUN_URL") or None,
        "publish_run_url": env("PUBLISH_RUN_URL") or None,
    }
    try:
        # Глубокий state нельзя отдавать state_comment: json.dumps(indent=2)
        # квадратичен по глубине, а на Python 3.12 ещё и рекурсивен.
        _check_state_depth(posted_state)
        # Тот же upsert, что dispatch/state: один state-комментарий и живая
        # summary в теле issue, без отдельной расходящейся реализации PATCH.
        upsert_state(core, repo, issue, posted_state)
    except HarnessError as exc:
        log(f"cannot post harness state: {exc}")
    except RecursionError:
        # Defense-in-depth: common.py держат другие PR, его дамп не обёрнут.
        log("cannot post harness state: state is nested too deeply to serialize")


def transition_to_continue(core: GitHub, repo: str, issue: int) -> bool:
    """Опубликовать continue, затем завершить cleanup старого active.

    Ранний issues:labeled увидит active и выйдет. Следующую итерацию запускает
    explicit dispatch_next_iteration после окончательных state/progress updates.

    Возвращает False (без мутаций) при terminal give-up / unknown live-state:
    continue поверх give-up вернул бы задачу в очередь.
    """
    if give_up_is_active(core, repo, issue):
        log(f"issue #{issue}: continue transition skipped because give-up is terminal")
        return False
    core.add_labels(repo, issue, ["harness:continue"])
    for label in (
        "harness:active",
        "harness:task",
        "harness:dry-run",
        "harness:needs-labels",
        "harness:failed",
    ):
        core.remove_label(repo, issue, label)
    return True


def dispatch_next_iteration(core: GitHub, repo: str, issue: int, iteration: int) -> None:
    """Разбудить dispatch только после полного перехода active -> continue.

    Ранний issues:labeled мог выйти из-за ещё живого active; этот вызов после
    смены labels/state/progress закрывает также потерянное event и случай, когда
    continue уже был на issue и нового issues:labeled вообще не возникло.
    Cron остаётся резервом при сетевой ошибке самого wake-up.

    Live-guard обязателен: wake-up после give-up не нужен даже при живом
    continue (dispatch его пропустит, но progress/labels уже не трогаем).
    Ошибка live-read — fail-closed: wake-up выполнит scheduled dispatch.
    """
    if give_up_is_active(core, repo, issue):
        log(f"issue #{issue}: next dispatch skipped because give-up is terminal")
        return
    try:
        core.dispatch_workflow(repo, "dispatch.yml", core.default_branch(repo), {})
        log(f"iteration {iteration}: next dispatch requested for issue #{issue}")
    except HarnessError as exc:
        log(f"cannot request next dispatch for issue #{issue}: {exc}")
        if give_up_is_active(core, repo, issue):
            log(f"issue #{issue}: pending progress skipped because give-up is terminal")
            return
        upsert_progress(
            core,
            repo,
            issue,
            dispatch={
                "state": "pending",
                "detail": "continue сохранён; следующий запуск выполнит scheduled dispatch",
            },
        )


def record_iteration_limit(core: GitHub, repo: str, issue: int, iteration: int, run_url: str | None) -> int:
    # Live-проверка стоит ДО progress-записи: терминальный done=give-up не
    # должен перезаписываться на failed, а метки блокируются уже после неё.
    state = _give_up_live_state(core, repo, issue)
    if state is True:
        log(f"issue #{issue}: iteration limit skipped because give-up is terminal")
        return 1
    if state is None:
        log(f"issue #{issue}: iteration limit deferred because live labels unavailable")
        return 1
    body = (
        f"## Harness: запасной лимит продолжений\n\n"
        f"Задача не завершена за {MAX_ITERATIONS} продолжений (текущее: {iteration}). "
        "Добавлен `harness:blocked`. Итерации как концепция убраны: закрытие задачи "
        "решает тестирующий юзер (вердикт done) и саб-ишью, а этот счётчик — только "
        "предохранитель от зацикливания. Требуется разбор человека: посмотрите "
        "вердикты тестирующего юзера и state, затем `core / resume` или переформулируйте задачу."
    )
    if run_url:
        body += f"\n\nRun: {run_url}"
    # preserve_terminal: если give-up появился между live-проверкой и этой
    # записью, failed не перезапишет done=give-up (см. upsert_progress).
    if not upsert_progress(
        core,
        repo,
        issue,
        preserve_terminal=True,
        done={"state": "failed", "detail": f"исчерпан запасной лимит {MAX_ITERATIONS} продолжений"},
    ):
        log(f"issue #{issue}: iteration-limit labels skipped because progress was not written")
        return 1
    try:
        core.add_labels(repo, issue, ["harness:blocked", "harness:failed"])
        # Лимит итераций —terminal: continue снимаем, иначе resume зациклится.
        for label in ("harness:active", "harness:task", "harness:continue"):
            core.remove_label(repo, issue, label)
        core.comment(repo, issue, redact_text(body))
    except HarnessError as exc:
        log(f"cannot update issue on iteration limit: {exc}")
    return 1


# Две итерации подряд без изменений кода при зелёном verify и finished=false —
# это уже петля, а не легальный многошаговый прогресс. Одна такая итерация
# бывает законной (финальная проверка/интеграция), поэтому порог 2, а не 1:
# останавливаемся до того, как агент потратит 5+ прогонов (issue #65).
STAGNATION_LIMIT = 2


def latest_published_state(core: GitHub, repo: str, issue: int) -> dict[str, Any] | None:
    """Последний state из комментария issue — источник core-счётчиков.

    Числа в harness-state.json пишет модель, поэтому iteration и
    nochange_streak берём из опубликованного state-комментария (его пишет
    publish) и не доверяем самоотчёту текущей итерации.
    """
    try:
        bot_login = env("HARNESS_BOT_LOGIN") or "free-autonomy-harness-bot[bot]"
        for comment in reversed(core.issue_comments(repo, issue)):
            author = str((comment.get("user") or {}).get("login") or "")
            if bot_login and author != bot_login:
                continue
            parsed = parse_state_comment(str(comment.get("body") or ""))
            if parsed is not None:
                return parsed
    except (HarnessError, TypeError) as exc:
        log(f"cannot read previous state for issue #{issue}: {exc}")
    return None


def previous_iteration_of(state: dict[str, Any] | None) -> int | None:
    """Номер прошлой опубликованной итерации; None — предыдущего state нет.

    Dispatch оставляет заготовку с iteration=1 до первого publish: это не
    завершённая итерация, поэтому считаем её нулём (первый publish = 1).
    Старые state без run-ledger полей сохраняют своё число, кроме заготовки.
    """
    if state is None:
        return None
    value = _int_or(state.get("iteration"), 0)
    if value <= 0:
        return 0
    published = any(
        state.get(key)
        for key in ("run_id", "head_sha", "publish_run_url", "verify", "nochange_streak")
    )
    if not published and value == 1:
        return 0
    return value


def previous_nochange_streak(state: dict[str, Any] | None) -> int:
    if not state:
        return 0
    return max(0, _int_or(state.get("nochange_streak"), 0))


def next_nochange_streak(
    previous: int, *, state_only: bool, verify_ok: bool, finished: bool
) -> int:
    """Streak растёт только на «пустых» итерациях; любой прогресс его сбрасывает."""
    if not state_only or not verify_ok or finished:
        return 0
    return previous + 1


GIVE_UP_CLEANUP_LABELS = (
    "harness:active",
    "harness:task",
    "harness:continue",
    "harness:failed",
    "harness:dry-run",
    "harness:needs-labels",
    "harness:publish",
    "harness:blocked",
    "harness:needs-approval",
)


# Описание канонического terminal-лейбла (как в bootstrap_labels); цвет
# берётся из единого реестра label_color.
GIVE_UP_LABEL_DESCRIPTION = "Терминальная остановка; снимает оператор"

# Канонические env-имена репозиториев give-up-пути. Первое имя в кортеже
# основное, остальные — совместимые алиасы: publish.yml задаёт WORK_REPO, а
# dispatch выставляет WORK_RUN_REPO в рантайме; HARNESS_MANAGE_REPO — канон
# конфига, MANAGE_REPO остаётся у publish-шага. Все чтения идут через
# _repo_env, чтобы три места одного пути не расходились в приоритете.
WORK_REPO_ENVS = ("WORK_RUN_REPO", "WORK_REPO")
MANAGE_REPO_ENVS = ("HARNESS_MANAGE_REPO", "MANAGE_REPO")


def _repo_env(names: tuple[str, ...]) -> str:
    """Первое непустое значение env из канонического списка имён."""
    for name in names:
        value = env(name).strip()
        if value:
            return value
    return ""


def _rollback_give_up_label(core: GitHub, repo: str, issue: int) -> None:
    """Убрать невалидный terminal, если обязательное объяснение не записалось."""
    try:
        core.remove_label(repo, issue, GIVE_UP_LABEL)
    except Exception as exc:  # noqa: BLE001 — о невозможности rollback сообщаем в лог
        log(f"cannot roll back invalid give-up label on issue #{issue}: {exc}")


def _cleanup_give_up_issue(core: GitHub, repo: str, issue: int) -> None:
    """Снять queue/lifecycle-лейблы и гарантированно попытаться освободить slot."""
    for label in GIVE_UP_CLEANUP_LABELS:
        try:
            core.remove_label(repo, issue, label)
        except Exception as exc:  # noqa: BLE001 — cleanup каждого label независим
            log(f"cannot remove {label} from give-up issue #{issue}: {exc}")
    # remove_label(active) уже пытается release_slot_lease, но его hook
    # fail-soft.  Явный fallback гарантирует попытку даже после ошибки DELETE.
    release_give_up_slot(core, repo, issue)


# --- Отмена live runs при give-up (#200 slice 2) ---------------------------
#
# Терминальный лейбл останавливает *новые* dispatch, но уже запущенный
# work/agent или publish run продолжает работу до своей следующей проверки
# harness:give-up.  Поэтому после подтверждённого terminal здесь best-effort
# запрашивается отмена активных runs, связанных с этим issue.  Отмена —
# вспомогательный эффект: её ошибки/пропуски никогда не откатывают give-up,
# а только записываются в лог и (кратко) в progress ``done.detail``.

ACTIVE_RUN_STATUSES = frozenset(
    {"queued", "in_progress", "waiting", "requested", "pending"}
)
_RUN_URL_RE = re.compile(r"([^/\s]+/[^/\s]+)/actions/runs/(\d+)")
_ISSUE_BRANCH_RE = re.compile(r"^harness/issue-(\d+)(?:-(?:\d+|continue))?$")


def _run_id_int(value: Any) -> int | None:
    text = str(value or "").strip()
    return int(text) if text.isdigit() else None


def _is_issue_head_branch(branch: str, issue: int) -> bool:
    match = _ISSUE_BRANCH_RE.match(str(branch or "").strip())
    return bool(match and int(match.group(1)) == issue)


def _foreign_issue_head_branch(branch: str, issue: int) -> bool:
    match = _ISSUE_BRANCH_RE.match(str(branch or "").strip())
    return bool(match and int(match.group(1)) != issue)


def _self_run_refs(repo: str) -> set[tuple[str, int]]:
    """Собственные run'ы текущего процесса — их отменять нельзя никогда."""
    refs: set[tuple[str, int]] = set()
    pairs = (
        (env("GITHUB_REPOSITORY"), env("GITHUB_RUN_ID")),
        (_repo_env(WORK_REPO_ENVS), env("WORK_RUN_ID")),
        (repo, env("PUBLISH_RUN_ID")),
    )
    for run_repo, run_id_text in pairs:
        run_id = _run_id_int(run_id_text)
        if run_repo and run_id is not None:
            refs.add((run_repo, run_id))
    return refs


def _cancel_client_for(
    core: GitHub,
    run_repo: str,
    cancel_clients: Mapping[str, GitHub] | None,
) -> GitHub:
    """Клиент только для одного cancel-вызова в ``run_repo``.

    Специализированный токен под конкретный репозиторий-кандидат
    подмешивается лишь на list/get/cancel runs; основной ``core``-клиент
    (issues/variables/confidential) этим не расширяется.  Нет записи для
    репозитория — прежнее поведение slice 2: вызов идёт ``core``-клиентом
    и возможный 403 честно пишется в лог/progress.
    """
    if cancel_clients:
        client = cancel_clients.get(run_repo)
        if client is not None:
            return client
    return core


def build_give_up_cancel_clients(
    issue_repo: str, target_repo: str = ""
) -> dict[str, GitHub] | None:
    """Cancel-клиенты publish-пути из env-токенов (slice 3), или ``None``.

    Источники — только уже существующие/целевые токены publish job:
    ``WORK_CANCEL_TOKEN`` (отдельный шаг, actions: write только на
    work-репо) для ``WORK_RUN_REPO``/``WORK_REPO`` и ``MANAGE_TOKEN``
    (actions: write только на manage-репо) для ``HARNESS_MANAGE_REPO``/
    ``MANAGE_REPO``/``<owner>/<repos.manage>`` (fah.config.yml).  Имена репозиториев
    резолвятся через _repo_env (единый приоритет с discovery).  Пустой токен
    клиент не создаёт: ``GitHub("")`` молча подхватил бы ``GH_TOKEN`` из env и
    специализированный клиент превратился бы в основной.
    """
    clients: dict[str, GitHub] = {}
    work_token = env("WORK_CANCEL_TOKEN").strip()
    work_repo = _repo_env(WORK_REPO_ENVS)
    if work_token and work_repo:
        clients[work_repo] = GitHub(work_token)
    manage_token = env("MANAGE_TOKEN").strip()
    manage_repo = _repo_env(MANAGE_REPO_ENVS)
    if not manage_repo:
        owner_repo = target_repo or issue_repo
        if "/" in owner_repo:
            manage_repo = repo_full_for_owner(owner_repo.split("/", 1)[0], "manage")
    if manage_token and manage_repo:
        clients[manage_repo] = GitHub(manage_token)
    return clients or None


def _discover_issue_run_candidates(
    core: GitHub,
    repo: str,
    issue: int,
    *,
    cancel_clients: Mapping[str, GitHub] | None = None,
) -> tuple[dict[tuple[str, int], dict[str, Any] | None], set[tuple[str, int]], list[str]]:
    """Кандидаты на отмену: (repo, run_id) -> уже известный run или None.

    Источники (только привязка к этому issue, без широкого sweep'а):
    - URL'ы стадий progress-комментария (dispatch/agent/verify/...);
    - ``repo_create.run_id`` marker'а (run в manage-репо);
    - ``run_id`` из state-комментариев бота (repo — из agent-URL того же
      run'а, либо WORK_RUN_REPO, либо issue-репо);
    - свежий список runs репозиториев выше, отфильтрованный по head branch
      ``harness/issue-<n>[-...]`` этого issue или по явным id.
    Второй результат — доверенные пары (URL/marker/branch-match): по голому
    state ``run_id`` (без URL-привязки) repo угадывается, и такой кандидат
    обязан дополнительно подтвердиться метаданными run'а при отмене.
    Ошибки discovery собираются в список и возвращаются, а не бросаются:
    отмена best-effort и не должна ломать состоявшийся give-up.
    """
    candidates: dict[tuple[str, int], dict[str, Any] | None] = {}
    trusted: set[tuple[str, int]] = set()
    errors: list[str] = []
    explicit_pairs: set[tuple[str, int]] = set()
    list_repos: list[str] = []

    def note_repo(run_repo: str) -> None:
        if run_repo and run_repo not in list_repos:
            list_repos.append(run_repo)

    def add_candidate(
        run_repo: str,
        run_id: int | None,
        *,
        is_trusted: bool = False,
    ) -> None:
        if not run_repo or run_id is None:
            return
        key = (run_repo, run_id)
        explicit_pairs.add(key)
        if is_trusted:
            trusted.add(key)
        note_repo(run_repo)
        candidates.setdefault(key, None)

    bot = env("HARNESS_BOT_LOGIN") or DEFAULT_BOT_LOGIN
    url_repo_by_id: dict[int, str] = {}
    try:
        comments = core.issue_comments(repo, issue)
    except Exception as exc:  # noqa: BLE001 — discovery best-effort
        errors.append(f"комментарии issue не прочитаны: {exc}")
        comments = []
    if not isinstance(comments, list):
        comments = []
    try:
        progress = load_progress(comments, bot) if comments else {}
    except Exception as exc:  # noqa: BLE001 — discovery best-effort
        errors.append(f"progress issue не разобран: {exc}")
        progress = {}
    if isinstance(progress, dict):
        for stage in progress.values():
            if not isinstance(stage, dict):
                continue
            url = str(stage.get("url") or "")
            match = _RUN_URL_RE.search(url)
            if match:
                run_id = _run_id_int(match.group(2))
                if run_id is not None:
                    url_repo_by_id[run_id] = match.group(1)
                add_candidate(match.group(1), run_id, is_trusted=True)
        marker = progress.get("repo_create")
        if isinstance(marker, dict):
            manage_repo = _repo_env(MANAGE_REPO_ENVS)
            if not manage_repo and "/" in repo:
                manage_repo = repo_full_for_owner(repo.split("/", 1)[0], "manage")
            add_candidate(
                manage_repo or "", _run_id_int(marker.get("run_id")), is_trusted=True
            )
    # state-комментарии: run_id последней итерации (repo восстанавливаем по
    # тому же id в progress-URL'ах, иначе env/issue-репо).
    for comment in reversed(comments):
        if not isinstance(comment, dict):
            continue
        author = str((comment.get("user") or {}).get("login") or "")
        if bot and author and author != bot:
            continue
        try:
            parsed = parse_state_comment(str(comment.get("body") or ""))
        except Exception:  # noqa: BLE001 — один битый комментарий не повод падать
            continue
        run_id = _run_id_int((parsed or {}).get("run_id"))
        if run_id is None:
            continue
        run_repo = url_repo_by_id.get(run_id) or _repo_env(WORK_REPO_ENVS) or repo
        # Доверен только если repo взят из progress-URL того же id; угаданный
        # repo дополнительно подтвердится метаданными run'а при отмене.
        add_candidate(run_repo, run_id, is_trusted=run_id in url_repo_by_id)

    note_repo(repo)
    work_repo = _repo_env(WORK_REPO_ENVS)
    if work_repo:
        note_repo(work_repo)
    for run_repo in list_repos:
        try:
            runs = _cancel_client_for(core, run_repo, cancel_clients).list_workflow_runs(
                run_repo
            )
        except Exception as exc:  # noqa: BLE001 — discovery best-effort
            errors.append(f"runs {run_repo} не перечислены: {exc}")
            continue
        if not isinstance(runs, list):
            continue
        for run in runs:
            if not isinstance(run, dict):
                continue
            run_id = _run_id_int(run.get("id"))
            if run_id is None:
                continue
            branch = str(run.get("head_branch") or "")
            if _is_issue_head_branch(branch, issue) or (run_repo, run_id) in explicit_pairs:
                key = (run_repo, run_id)
                explicit_pairs.add(key)
                if _is_issue_head_branch(branch, issue):
                    trusted.add(key)
                if key not in candidates or candidates[key] is None:
                    candidates[key] = run
    return candidates, trusted, errors


def _cancel_live_issue_runs(
    core: GitHub,
    repo: str,
    issue: int,
    *,
    cancel_clients: Mapping[str, GitHub] | None = None,
) -> dict[str, Any]:
    """Best-effort отмена активных runs этого issue; никогда не бросает.

    Идемпотентность: завершённые run'ы пропускаются (повторный вызов на уже
    terminal issue вообще не доходит сюда — slice 1 no-op), собственный run
    текущего процесса исключён, run чужого issue (head branch другого
    ``harness/issue-<m>``) не трогается.  Ошибки отмены/чтения копятся в
    summary для progress-детали, а не откатывают give-up.
    """
    summary: dict[str, Any] = {"cancelled": [], "skipped_completed": [], "errors": []}
    try:
        candidates, trusted, errors = _discover_issue_run_candidates(
            core, repo, issue, cancel_clients=cancel_clients
        )
    except Exception as exc:  # noqa: BLE001 — отмена не повод откатывать terminal
        log(f"issue #{issue}: поиск live runs для отмены упал ({exc})")
        summary["errors"].append(f"поиск runs не выполнен: {exc}")
        return summary
    summary["errors"].extend(errors)
    self_refs = _self_run_refs(repo)
    for (run_repo, run_id), known_run in candidates.items():
        label = f"run {run_id} ({run_repo})"
        if (run_repo, run_id) in self_refs:
            log(f"issue #{issue}: {label} — собственный run, отмену пропускаем")
            continue
        run = known_run
        if run is None:
            try:
                fresh = _cancel_client_for(core, run_repo, cancel_clients).get_workflow_run(
                    run_repo, run_id
                )
            except Exception as exc:  # noqa: BLE001 — пропуск, не отмена вслепую
                log(f"issue #{issue}: {label}: статус не прочитан ({exc}) — пропускаем")
                summary["errors"].append(f"{label}: статус не прочитан: {exc}")
                continue
            if not isinstance(fresh, dict) or not fresh:
                log(f"issue #{issue}: {label}: пустой статус — пропускаем")
                summary["errors"].append(f"{label}: пустой статус, отмена пропущена")
                continue
            run = fresh
        status = str(run.get("status") or "").strip().lower()
        conclusion = str(run.get("conclusion") or "").strip().lower()
        if status == "completed" or conclusion:
            summary["skipped_completed"].append((run_repo, run_id))
            continue
        if status not in ACTIVE_RUN_STATUSES:
            log(f"issue #{issue}: {label}: статус {status or '<empty>'} — пропускаем")
            summary["errors"].append(f"{label}: статус {status or 'неизвестен'}")
            continue
        if _foreign_issue_head_branch(str(run.get("head_branch") or ""), issue):
            log(f"issue #{issue}: {label}: ветка другого issue — пропускаем")
            continue
        if (run_repo, run_id) not in trusted:
            # Кандидат только по голому state run_id c угаданным repo: id
            # может совпасть с чужим run в этом репо. Отменяем лишь когда
            # метаданные подтверждают agent-run либо ветку этого issue.
            branch = str(run.get("head_branch") or "")
            workflow = (
                f"{run.get('name') or ''} {run.get('path') or ''}".lower()
            )
            if "agent" not in workflow and not _is_issue_head_branch(branch, issue):
                log(
                    f"issue #{issue}: {label}: не подтверждён как run этого "
                    "issue — пропускаем"
                )
                summary["errors"].append(
                    f"{label}: не подтверждён как run этого issue"
                )
                continue
        try:
            _cancel_client_for(core, run_repo, cancel_clients).cancel_workflow_run(
                run_repo, run_id
            )
        except Exception as exc:  # noqa: BLE001 — ошибка отмены не откатывает give-up
            log(f"issue #{issue}: {label}: отмена не запрошена ({exc})")
            summary["errors"].append(f"{label}: отмена не запрошена: {exc}")
            continue
        summary["cancelled"].append((run_repo, run_id))
        log(f"issue #{issue}: запрошена отмена {label} (give-up)")
    return summary


def _cancel_summary_detail(summary: dict[str, Any]) -> str:
    """Однострочный итог отмены для progress ``done.detail`` (без секретов)."""
    parts: list[str] = []
    cancelled = summary.get("cancelled") or []
    if cancelled:
        rendered = ", ".join(f"{rid} ({r})" for r, rid in cancelled[:5])
        parts.append(f"запрошена отмена live runs: {rendered}")
    skipped = summary.get("skipped_completed") or []
    if skipped:
        parts.append(f"завершённых runs пропущено: {len(skipped)}")
    errors = summary.get("errors") or []
    if errors:
        rendered = redact_text("; ".join(str(e) for e in errors[:3]))
        parts.append(f"ошибки отмены runs: {truncate(rendered, 200)}")
    return "; ".join(parts)


def give_up_issue(
    core: GitHub,
    repo: str,
    issue: int,
    reason: str,
    *,
    run_url: str | None = None,
    cancel_clients: Mapping[str, GitHub] | None = None,
) -> int:
    """Перевести issue в терминальное состояние ``harness:give-up``.

    Это управляемый safe exit, а не ошибка пайплайна.  Терминал валиден только
    вместе с непустой причиной в issue и progress ``done.state="give-up"``.
    Если обязательное объяснение записать не удалось, terminal-лейбл откатывается;
    queue cleanup и освобождение slot всё равно выполняются (fail-closed).
    Идемпотентно: если ``harness:give-up`` уже стоит, повторный вызов только
    дочищает lifecycle-лейблы/slot и не пишет второй комментарий/progress.
    ``cancel_clients`` (slice 3) — специализированные клиенты только под
    list/get/cancel runs в своих репозиториях; основной ``core`` ими не
    расширяется, а без записи для репозитория действует прежний fallback.

    Возвращает 0, когда terminal подтверждён (успех или идемпотентный no-op),
    и 1 при отказе: live-read недоступен, лейбл/причина/progress не записались.
    Ошибки отмены runs terminal не откатывают и код не меняют.
    """
    reason_text = str(reason or "").strip()
    if not reason_text:
        raise ValueError("give-up reason must not be blank")
    reason_text = truncate(redact_text(reason_text), 6000).strip()
    if not reason_text:
        raise ValueError("give-up reason is blank after redaction")

    # Идемпотентность (#200 slice 1): повторный вызов (операторский trigger,
    # повторный publish после стагнации) не плодит второй комментарий и не
    # переписывает уже записанную причину. Live-read обязателен: без него
    # нельзя отличить «уже terminal» от «ещё нет». Ошибка чтения — fail-closed:
    # никаких мутаций вслепую.
    try:
        live = live_issue_labels(core, repo, issue)
    except Exception as exc:  # noqa: BLE001 — fail-closed, без мутаций
        log(
            f"issue #{issue}: cannot verify existing give-up state ({exc}); "
            "give-up aborted without mutation"
        )
        return 1
    if GIVE_UP_LABEL in live:
        log(f"issue #{issue}: harness:give-up already set; idempotent no-op")
        _cleanup_give_up_issue(core, repo, issue)
        return 0

    body = (
        "## Harness: give-up\n\n"
        f"{reason_text}\n\n"
        f"Добавлен `{GIVE_UP_LABEL}`; задача оставлена открытой, но следующий "
        "dispatch её не возьмёт. Чтобы вернуть задачу в очередь, оператор должен "
        f"снять `{GIVE_UP_LABEL}` и добавить `harness:task` или "
        "`harness:continue`."
    )
    if run_url:
        body += f"\n\nRun: {run_url}"

    try:
        # Terminal-лейбл ставится первым: он немедленно блокирует dispatch,
        # publish и retry, пока причина/progress записываются. ensure_label
        # создаёт его с каноническим цветом/описанием на чистом репозитории:
        # add_labels сам гарантирует только имя (дефолтный серый лейбл).
        core.ensure_label(
            repo,
            GIVE_UP_LABEL,
            label_color(GIVE_UP_LABEL),
            GIVE_UP_LABEL_DESCRIPTION,
        )
        core.add_labels(repo, issue, [GIVE_UP_LABEL])
    except Exception as exc:  # noqa: BLE001 — без terminal safe exit не состоялся
        log(f"cannot set give-up label on issue #{issue}: {exc}")
        _cleanup_give_up_issue(core, repo, issue)
        return 1

    try:
        core.comment(repo, issue, redact_text(body))
    except Exception as exc:  # noqa: BLE001 — без объяснения terminal невалиден
        log(f"cannot comment give-up issue #{issue}: {exc}")
        _rollback_give_up_label(core, repo, issue)
        _cleanup_give_up_issue(core, repo, issue)
        return 1

    try:
        persisted = upsert_progress(
            core,
            repo,
            issue,
            queued={"state": "done", "detail": GIVE_UP_DETAIL},
            done={"state": "give-up", "detail": truncate(reason_text, 180)},
        )
    except Exception as exc:  # noqa: BLE001 — strict terminal transition
        log(f"cannot persist give-up progress on issue #{issue}: {exc}")
        persisted = False
    if persisted is False:
        # upsert_progress теперь сообщает об ошибке; старые mock/обёртки могли
        # вернуть None — это считаем успехом, а явный False — отказом записи.
        log(f"give-up progress was not persisted on issue #{issue}")
        _rollback_give_up_label(core, repo, issue)
        _cleanup_give_up_issue(core, repo, issue)
        return 1

    # Slice 2: terminal уже подтверждён (лейбл+причина+progress), поэтому
    # отмена live runs — только вспомогательный эффект после него.  Ошибки
    # отмены не откатывают give-up, а кратко дописываются в progress; если
    # дописать не удалось — только лог (terminal остаётся валидным).
    # Повторный вызов сюда не доходит (already-give-up no-op в slice 1),
    # поэтому отмена не дублируется.
    cancel_summary = _cancel_live_issue_runs(
        core, repo, issue, cancel_clients=cancel_clients
    )
    cancel_note = _cancel_summary_detail(cancel_summary)
    if cancel_note:
        try:
            noted = upsert_progress(
                core,
                repo,
                issue,
                done={
                    "state": "give-up",
                    "detail": truncate(f"{reason_text} {cancel_note}", 400),
                },
            )
        except Exception as exc:  # noqa: BLE001 — terminal уже валиден
            log(f"issue #{issue}: cancel note not persisted ({exc})")
            noted = False
        if noted is False:
            log(f"issue #{issue}: cancel note was not persisted")

    _cleanup_give_up_issue(core, repo, issue)
    return 0


def record_stagnation(
    core: GitHub,
    repo: str,
    issue: int,
    iteration: int,
    streak: int,
    next_step: str,
    run_url: str | None,
    *,
    cancel_clients: Mapping[str, GitHub] | None = None,
) -> int:
    """Остановить цикл без изменений кода через терминальный give-up.

    Это не ошибка агента и не auto-merge: внешние пункты (live-проверка после
    деплоя, merge, ручное подтверждение) решает оператор/test-user. Задача
    остаётся открытой, следующая итерация не диспатчится.
    """
    next_text = next_step or "внешние пункты Done when (см. issue)"
    reason = (
        f"Код не менялся {streak} итерации подряд, verify зелёный, "
        "`finished=false`. Следующая итерация не запускается: повторная проверка "
        "без изменений кода не приближает задачу.\n\n"
        f"Остались внешние пункты: {next_text}"
    )
    return give_up_issue(
        core,
        repo,
        issue,
        reason,
        run_url=run_url,
        cancel_clients=cancel_clients,
    )


def verify_in_copy(target_dir: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    workdir = Path(tempfile.mkdtemp(prefix="fah-verify-copy-"))
    copy = workdir / "target"
    try:
        # Копируем вместе с .git: тестам может понадобиться git-контекст.
        # Копия одноразовая, поэтому мусор тестов не попадёт в патч.
        shutil.copytree(target_dir, copy)
        return verify(copy, manifest)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def recheck_updated_head(
    target_dir: Path,
    manifest: dict[str, Any],
    *,
    target: str,
    labels: set[str],
    rules: dict[str, Any],
    patch_path: Path,
    base_ref: str,
    fallback_ref: str,
    head: str,
    token: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Перегнать guard/verify на новом head после update-branch.

    update-branch мержит base в PR-ветку и меняет head: прежний verify-report
    относится к старому дереву, и harness/verify=success на новом head без
    повторной проверки был бы ложным доказательством.

    Guard гоняется на diff base..head: checkout head, затем soft-reset HEAD на
    base (индекс остаётся деревом head), поэтому ``git diff --cached`` guard'а
    видит именно изменения PR, а не всю базу. После guard HEAD возвращается на
    head. ``fallback_ref`` (base-ветка) нужен, если exact base SHA недоступен
    в shallow clone.
    """
    checkout_ref(target_dir, head, token)
    try:
        git(target_dir, "fetch", "origin", base_ref, token=token, timeout=300)
    except HarnessError:
        git(target_dir, "fetch", "origin", fallback_ref, token=token, timeout=300)
    git(target_dir, "reset", "--soft", "FETCH_HEAD")
    try:
        diff_text = git(target_dir, "diff", "--cached", "--binary").stdout
        guard_report = guard_check(
            target_dir,
            target=target,
            labels=labels,
            rules=rules,
            patch_bytes=len(diff_text.encode("utf-8")),
            kernel_paths=list(manifest.get("kernel_paths", [])),
            allow_paths=list(manifest.get("allow_guard_paths", [])),
            use_gitleaks=True,
            patch_path=patch_path,
        )
    finally:
        git(target_dir, "reset", "--soft", head, check=False)
    verify_report = verify_in_copy(target_dir, manifest)
    return guard_report, verify_report


AGENT_REPORT_MAX_CHARS = 4000


def _evidence_text(value: Any, label: str) -> str:
    """str() внешнего значения для evidence: глубина не должна ронять publish.

    ``transcript``/``summary`` пишет агент: на 100k-вложенном JSON ``str``
    падает RecursionError ещё до обрезки. Возвращаем короткий маркер вместо
    исходного текста, чтобы evidence-блок не терял остальные части.
    """
    if _json_too_deep(value):
        return f"<{label}: слишком глубокая вложенность, текст не показан>"
    try:
        return str(value or "").strip()
    except ValueError:
        return f"<{label}: число слишком длинное, текст не показан>"
    except RecursionError:
        return f"<{label}: слишком глубокая вложенность, текст не показан>"


# Ярлык источника evidence (route/exit) — одна короткая строка, не полотно.
MAX_EVIDENCE_LABEL = 80


def _evidence_label(value: Any, label: str) -> str:
    """Короткий скаляр для строки-источника evidence: длина и глубина не злят."""
    if _json_too_deep(value):
        return f"<{label}: слишком глубокая вложенность>"
    try:
        text = str(value)
    except ValueError:
        return f"<{label}: слишком длинное число>"
    except RecursionError:
        return f"<{label}: слишком глубокая вложенность>"
    if len(text) > MAX_EVIDENCE_LABEL:
        return text[: MAX_EVIDENCE_LABEL - 1] + "…"
    return text


def agent_evidence_parts(
    meta: dict[str, Any], state: dict[str, Any] | None, artifact_dir: Path
) -> tuple[list[str], list[str]]:
    """Evidence агента из уже загруженного artifact: (тексты, источники).

    Тексты: ``transcript`` последнего route-attempt в meta.json, финальный
    ответ ``route-*-answer.md`` из artifact, ``summary`` из harness-state.json.
    Никаких сетевых вызовов. Пустой список — evidence отсутствует.
    """
    parts: list[str] = []
    sources: list[str] = []
    raw_attempts = meta.get("attempts")
    # meta.json внешний: скаляр в attempts иначе даёт TypeError на итерации.
    attempts = (
        [a for a in raw_attempts if isinstance(a, dict)]
        if isinstance(raw_attempts, list)
        else []
    )
    for attempt in reversed(attempts):
        if attempt.get("kind") not in (None, "route"):
            continue
        text = _evidence_text(attempt.get("transcript"), "transcript")
        if text:
            route = _evidence_label(attempt.get("route") or "?", "route")
            exit_code = _evidence_label(attempt.get("exit"), "exit")
            sources.append(
                f"transcript route `{route}` (exit {exit_code}) из meta.json"
            )
            parts.append(text)
            break
    try:
        candidates = sorted(Path(artifact_dir).glob("route-*-answer.md"))
        if candidates:
            answer = candidates[-1].read_text(encoding="utf-8").strip()
            if answer:
                sources.append(f"финальный ответ `{candidates[-1].name}` из artifact")
                parts.append(answer)
    except OSError:
        pass
    summary = _evidence_text((state or {}).get("summary"), "summary")
    if summary:
        sources.append("summary из harness-state.json")
        parts.append(summary)
    return parts, sources


def agent_evidence_text(
    meta: dict[str, Any], state: dict[str, Any] | None, artifact_dir: Path
) -> str:
    """Сырой текст ручного evidence агента (для сопоставления с Done when)."""
    parts, _sources = agent_evidence_parts(meta, state, artifact_dir)
    return "\n\n---\n\n".join(parts)


def agent_report_block(
    meta: dict[str, Any], state: dict[str, Any] | None, artifact_dir: Path
) -> str:
    """Блок «Что проверил агент» для финального комментария закрытия без PR.

    Evidence берётся только из уже загруженного artifact (сетевых вызовов
    нет): ``transcript`` последнего route-attempt в meta.json, финальный
    ответ ``route-*-answer.md`` из artifact, ``summary`` из harness-state.json.
    Если ничего нет — честная заметка об отсутствии отчёта. Текст обрезается
    до AGENT_REPORT_MAX_CHARS и проходит redact_text.
    """
    parts, sources = agent_evidence_parts(meta, state, artifact_dir)
    if not parts:
        return (
            "## Что проверил агент\n\n"
            "Отчёт агента отсутствует: в meta.json нет transcript route-attempt, "
            "в artifact нет route-*-answer.md, в state нет summary. Закрытие без "
            "PR опирается только на пройденный verify.\n"
        )
    text = redact_text("\n\n---\n\n".join(parts))
    note = ""
    if len(text) > AGENT_REPORT_MAX_CHARS:
        note = f", обрезано до {AGENT_REPORT_MAX_CHARS} символов"
        text = text[:AGENT_REPORT_MAX_CHARS] + "\n… (обрезано)"
    return (
        "## Что проверил агент\n\n"
        f"Источник: {'; '.join(sources)}{note}.\n\n"
        "<details><summary>Финальный отчёт агента</summary>\n\n"
        f"{text}\n\n</details>\n"
    )


def done_when_coverage_block(
    issue_body: str,
    verify_report: dict[str, Any],
    manual_evidence: str = "",
) -> str:
    """Информационный coverage-блок «Done when» для закрытия issue без PR.

    Пункты берутся из тела issue, покрытие — по фактически пройденным
    проверкам ``verify_report["checks"]`` (модуль scripts.done_when_coverage,
    эвристики не дублируются) и по ручному отчёту агента (``manual_evidence``,
    если он есть). Это эвристика для ручной оценки, а не доказательство
    качества и не повод блокировать закрытие. Без пунктов возвращает пустую
    строку (обратная совместимость старых задач). Ошибка fail-soft: publish не
    падает, блок честно пишет, что coverage не построен.
    """
    try:
        performed_checks = [
            str(check.get("command") or check.get("name") or "")
            for check in verify_report.get("checks", [])
            if check.get("ok")
        ]
        coverage = build_coverage(
            parse_done_when(issue_body),
            performed_checks,
            manual_evidence=manual_evidence,
        )
        if not coverage.get("items"):
            return ""
        return "## Покрытие Done when\n\n" + render_coverage(coverage)
    except Exception as exc:  # noqa: BLE001
        # Как в PR-комментарии: отчёт не должен ронять publish, но при ошибке
        # нельзя объявлять критерии покрытыми — это честно пишем в блоке.
        log(f"cannot build Done when coverage for no-PR close: {exc}")
        return (
            "## Покрытие Done when\n\n"
            "Не удалось построить coverage по телу issue "
            f"(ошибка: `{truncate(redact_text(str(exc)), 500)}`). Критерии **не** считаются "
            "автоматически покрытыми — требуется ручная оценка.\n"
        )


def _tree_sha(api: GitHub, repo: str, ref: str) -> str:
    data = api.get(f"/repos/{repo}/commits/{ref}") or {}
    tree = (data.get("commit") or {}).get("tree") or {}
    return str(tree.get("sha") or "")


def base_merged_into(
    api: GitHub, repo: str, base_sha: str, default_branch: str
) -> bool:
    """True, если base уже входит в default-ветку (мержить нечего).

    GitHub compare ``base...default``: status ``ahead``/``identical`` означает,
    что default содержит base (или равен ему). ``behind``/``diverged`` —
    в base есть коммиты, которых нет в default: это continue-ветка с
    накопленным кодом, закрывать issue без PR нельзя.

    Squash merge переписывает историю: base не предок default, compare даёт
    ``diverged``, хотя код уже в main. Поэтому дополнительно сравниваем
    деревья: одинаковое дерево = содержимое base уже в default.
    """
    try:
        data = api.get(f"/repos/{repo}/compare/{base_sha}...{default_branch}")
        if str(data.get("status") or "") in ("ahead", "identical"):
            return True
    except HarnessError:
        pass
    try:
        base_tree = _tree_sha(api, repo, base_sha)
        main_tree = _tree_sha(api, repo, default_branch)
    except HarnessError:
        return False
    return bool(base_tree) and base_tree == main_tree


def record_deploy_escalation(
    core: GitHub,
    issue_repo: str,
    issue_number: int,
    *,
    pr: dict[str, Any] | None,
    reason: str,
    run_url: str | None = None,
    deploy: dict[str, Any] | None = None,
) -> None:
    """Таймаут/учётный сбой gate: merge оставляем, зовём человека.

    Это не ошибка агента и не повод для revert: deployment мог быть просто
    медленным, а progress-сбой вообще не относится к коду. Поэтому счётчик
    ошибок не увеличиваем, PR и ветку не трогаем, issue не закрываем.
    """
    detail = truncate(redact_text(reason), 300)
    pr_number = None
    if pr and pr.get("number") is not None:
        try:
            pr_number = int(pr["number"])
        except (TypeError, ValueError):
            pr_number = None
    merge_update = (
        {"state": "done", "detail": f"PR #{pr_number} замержен"}
        if pr_number is not None
        else {"state": "done", "detail": "merge выполнен"}
    )
    try:
        upsert_progress(
            core,
            issue_repo,
            issue_number,
            deploy=deploy or {"state": "timeout", "detail": detail},
            merge=merge_update,
            done={
                "state": "running",
                "detail": "деплой не подтверждён; нужен разбор или approve",
            },
        )
    except Exception as exc:  # noqa: BLE001 — эскалация не должна ронять publish
        log(f"cannot update progress on deploy escalation: {exc}")
    body = (
        "## Harness: деплой не подтверждён\n\n"
        f"PR: {(pr or {}).get('html_url') or '—'}\n\n"
        "Merge оставлен в силе: таймаут ожидания или сбой учёта внутри gate "
        "не доказывают, что деплой сломан, поэтому автоматический revert не "
        "выполнялся.\n\n"
        f"```\n{truncate(redact_text(reason), 4000)}\n```\n"
    )
    if run_url:
        body += f"\nRun: {run_url}\n"
    body += (
        "\nЧто дальше: проверьте deployment/live вручную. Если деплой "
        "действительно упал (или live-проверка красная) — нужен revert или "
        "повторный publish; если всё зелёное, снимите "
        "`harness:needs-approval` и закройте issue."
    )
    try:
        core.add_labels(issue_repo, issue_number, ["harness:needs-approval"])
        for label in (
            "harness:active",
            "harness:task",
            "harness:continue",
            "harness:dry-run",
            "harness:needs-labels",
        ):
            core.remove_label(issue_repo, issue_number, label)
        core.comment(issue_repo, issue_number, redact_text(body))
    except Exception as exc:  # noqa: BLE001 — эскалация не должна ронять publish
        log(f"cannot escalate unconfirmed deploy: {exc}")


def revert_after_merge_failure(
    *,
    core: GitHub,
    issue_repo: str,
    issue_number: int,
    target_api: GitHub,
    target_repo: str,
    target_token: str,
    manifest: dict[str, Any],
    merge_sha: str,
    branch_name: str,
    branch: str,
    head: str | None,
    pr: dict[str, Any] | None,
    reason: str,
    run_url: str | None,
) -> int:
    """Подтверждённый сбой после merge: revert PR и обычный record_failure."""
    try:
        revert_merge(
            target_api,
            target_repo,
            merge_sha,
            branch_name,
            target_token,
            manifest,
            reason,
            run_url,
            core=core,
            issue_repo=issue_repo,
            issue_number=issue_number,
        )
        reason += "\nRevert PR создан и смержен."
    except HarnessError as revert_exc:
        reason += f"\nRevert не удался: {revert_exc}"
        try:
            core.set_variable(issue_repo, PAUSE_VAR, "true")
        except HarnessError:
            pass
    return record_failure(
        core,
        issue_repo,
        issue_number,
        reason,
        run_url=run_url,
        target_api=target_api,
        target_repo=target_repo,
        head=head,
        pr=pr,
        branch=branch,
    )


def publish(args: argparse.Namespace) -> int:
    issue_repo = env("ISSUE_REPO", required=True)
    target_repo = env("TARGET_REPO", required=True)
    target_token = env("TARGET_TOKEN", required=True)
    core_token = env("CORE_TOKEN", required=True)
    run_url = env("WORK_RUN_URL") or None
    publish_url = env("PUBLISH_RUN_URL") or run_url
    # Ссылки на этапы в issue: publish/PR/verify становятся кликабельными.
    os.environ["PUBLISH_RUN_ID"] = str(env("GITHUB_RUN_ID") or "")
    if env("VERIFY_REPO"):
        os.environ["VERIFY_RUN_URL"] = (
            f"{env('GITHUB_SERVER_URL', 'https://github.com').rstrip('/')}"
            f"/{env('VERIFY_REPO')}/actions/workflows/verify.yml"
        )

    core = GitHub(core_token)
    target_api = GitHub(target_token)
    manifest = load_target(args.target)
    external_enabled = external_verify_enabled(manifest)
    if manifest["repo"] != target_repo:
        raise HarnessError(f"target repo mismatch: manifest={manifest['repo']} input={target_repo}")
    branch_name = manifest["branch"]

    issue = core.get_issue(issue_repo, args.issue)
    labels = set(issue_labels(issue))
    if give_up_is_active(core, issue_repo, args.issue, labels=labels):
        log(f"issue #{args.issue}: publish skipped because give-up is terminal")
        return 0
    # Авто-выдача allow-deps по телу задачи (явное намерение оператора):
    # publish больше не встаёт в needs-labels там, где задача сама просит
    # правки dependency-файлов. allow-tests остаётся ручным (анти-чит).
    granted = auto_grant_labels(str(issue.get("body") or ""), labels)
    if granted:
        core.add_labels(issue_repo, args.issue, granted)
        labels.update(granted)
        log(f"auto-granted labels по телу задачи: {', '.join(granted)}")
    title = str(issue.get("title") or f"issue {args.issue}")

    # Ранний Depends-on gate (сразу после чтения issue): неудовлетворённая
    # зависимость паркует issue в harness:publish до любых clone/PR/merge
    # действий. Кросс-репо ошибки API здесь не блокируют (publish-токен
    # может не видеть чужой репозиторий) — pending там блокирует как обычно.
    dep_checker = DependencyChecker(core)
    dep_status = dep_checker.check(
        issue_repo,
        args.issue,
        str(issue.get("body") or ""),
        tolerate_cross_repo_errors=True,
    )
    if not dep_status.ok:
        log(f"issue #{args.issue}: Depends-on не выполнены ({dep_status.detail()}) — park")
        return park_for_dependencies(
            core, issue_repo, args.issue, dep_status, run_url=publish_url
        )

    artifact_dir = Path(args.artifact_dir).resolve()
    try:
        # download-artifact намеренно continue-on-error: отсутствующий meta.json
        # тоже обязан пройти обычный transition -> failed, а не только fatal log.
        meta = load_meta(artifact_dir)
        validate_meta(meta, target=args.target, issue=args.issue)
        patch = load_patch(artifact_dir)
    except HarnessError as exc:
        return record_failure(
            core,
            issue_repo,
            args.issue,
            str(exc),
            run_url=run_url,
            target_api=target_api,
            target_repo=target_repo,
        )

    # Счётчик сабагентов из артефакта должен дойти и до state-комментария.
    # subagents — внешний JSON: depth-guard и короткая ошибка до json.dumps,
    # иначе 40000-вложенный объект роняет publish неотловленным RecursionError.
    subagents = meta.get("subagents")
    try:
        os.environ["HARNESS_SUBAGENTS"] = _subagents_env_value(subagents)
    except HarnessError as exc:
        return record_failure(
            core,
            issue_repo,
            args.issue,
            str(exc),
            run_url=run_url,
            target_api=target_api,
            target_repo=target_repo,
        )
    base_sha = str(meta["base_sha"])
    route = meta.get("route")
    # partial: маршруты не закончили задачу, но правки сохранены. Такой PR
    # публикуется, но не мержатся — иначе недоделанная работа попадёт в main.
    partial = str(meta.get("status") or "") == "partial"
    # route уже нормализован validate_meta (str/None), но он внешний: капнем
    # в лог, чтобы не печатать мегабайты.
    route_text = route[:MAX_ERROR_TEXT] if isinstance(route, str) else "unknown"
    log(
        f"issue #{args.issue} target={args.target} base={base_sha[:12]} "
        f"route={route_text}{' partial' if partial else ''}"
    )
    # Live re-read после снимка на входе: give-up мог появиться, пока
    # грузились meta/patch. Snapshot-проверка наверху не покрывает этот лаг.
    if give_up_is_active(core, issue_repo, args.issue):
        log(f"issue #{args.issue}: publish stopped before progress because give-up is terminal")
        return 0
    upsert_progress(
        core, issue_repo, args.issue,
        verify={"state": "running", "detail": "guard + verify в чистом clone"},
    )

    workdir = Path(tempfile.mkdtemp(prefix="harness-publish-"))
    target_dir = workdir / "target"
    branch = f"harness/issue-{args.issue}-{args.run_id}"
    state: dict[str, Any] | None = None
    iteration = 0
    pr: dict[str, Any] | None = None
    head: str | None = None
    # Core-счётчики читаем из опубликованного state, а не из harness-state.json:
    # модель может писать iteration=1 и finished=false бесконечно (issue #65).
    previous_state = latest_published_state(core, issue_repo, args.issue)
    previous_iteration = previous_iteration_of(previous_state)
    previous_streak = previous_nochange_streak(previous_state)
    try:
        clone_target(target_repo, base_sha, target_dir, target_token)
        apply_patch(target_dir, patch)
        state = take_state(target_dir)
        if state is None:
            # Живой баг 2026-12-28: fah-work исключил harness-state.json из
            # patch.diff, поэтому авторитетный state агента ищем в корне
            # артефакта (рядом с meta.json/patch.diff). State из патча имеет
            # приоритет (обратная совместимость). Отсутствие файла — state
            # остаётся None (fail-closed premerge gate), битый файл —
            # HarnessError ниже в общем except -> record_failure.
            state = load_artifact_state(artifact_dir)
        # Итерация может легально не менять код (только обновить state/проверить
        # интеграцию). Тогда guard на пустом diff падать не должен.
        state_only = state is not None and not has_staged_changes(target_dir)
        if state:
            # Агент пишет state как умеет (план строкой, iteration "2.0"):
            # приводим к канону ДО показа, иначе план молча пропадает из issue.
            # previous_iteration делает номер итерации core-счётчиком.
            state, state_warnings = normalize_state(
                state, previous_iteration=previous_iteration
            )
            for warning in state_warnings:
                log(f"state normalized: {warning}")
            # Любой прогресс кода сбрасывает серию пустых итераций; иначе
            # продолжаем серию из опубликованного ранее state.
            state["nochange_streak"] = previous_streak if state_only else 0
            iteration = state_iteration(state)
            branch = f"harness/issue-{args.issue}-continue"
            log(f"iterative task: iteration={iteration} finished={state.get('finished')}")
            # План первой итерации должен быть виден в issue сразу, даже если
            # guard/verify позже упадёт: иначе состояние теряется бесследно.
            post_state(
                core, issue_repo, args.issue, state, iteration,
                run_id=str(args.run_id), verify="ожидаем проверок",
            )
            if iteration > MAX_ITERATIONS:
                return record_iteration_limit(core, issue_repo, args.issue, iteration, run_url)
        elif partial:
            # Частичный результат без state-файла: нумерацию итерации берём из
            # последнего state-комментария issue, иначе цикл продолжений не
            # ограничен лимитом итераций.
            iteration = (previous_iteration or 0) + 1
            branch = f"harness/issue-{args.issue}-continue"
            log(f"partial result: iteration={iteration}, branch={branch}")
            if iteration > MAX_ITERATIONS:
                return record_iteration_limit(core, issue_repo, args.issue, iteration, run_url)
        reuse_pr_only = False
        report_base = base_sha
        message = f"harness: {title} (#{args.issue})"
        if partial:
            message = f"harness [partial]: {title} (#{args.issue})"

        # Перечитываем labels: пользователь мог добавить allow-tests/allow-deps
        # уже после dispatch; give-up здесь уже означает запрет verify/merge.
        labels = set(issue_labels(core.get_issue(issue_repo, args.issue)))
        if give_up_is_active(core, issue_repo, args.issue, labels=labels):
            log(f"issue #{args.issue}: publish stopped before verify because give-up is terminal")
            return 0
        # Политика target: sandbox одобряет deps/ассеты сам, core — только вручную.
        labels |= {
            str(name).strip()
            for name in manifest.get("auto_labels", [])
            if str(name).strip()
        }
        rules = load_rules(ROOT / "guard" / "rules.yml")
        if state_only:
            guard_report = {
                "ok": True,
                "target": args.target,
                "violations": [],
                "requires_approval": False,
                "approval_paths": [],
                "files": [],
            }
            log("iteration changed no target files; skip guard")
        else:
            guard_report = guard_check(
                target_dir,
                target=args.target,
                labels=labels,
                rules=rules,
                patch_bytes=patch.stat().st_size,
                kernel_paths=list(manifest.get("kernel_paths", [])),
                allow_paths=list(manifest.get("allow_guard_paths", [])),
                use_gitleaks=True,
                patch_path=patch,
            )
        write_json(workdir / "guard.json", guard_report)
        if not guard_report["ok"]:
            reason = "guard failed:\n" + "\n".join(guard_report["violations"])
            needed = label_only_violations(list(guard_report["violations"]))
            if needed:
                if give_up_is_active(core, issue_repo, args.issue):
                    log(
                        f"issue #{args.issue}: needs-labels transition skipped "
                        "because give-up is terminal"
                    )
                    return 0
                return record_needs_labels(
                    core,
                    issue_repo,
                    args.issue,
                    reason,
                    needed=needed,
                    run_id=str(args.run_id),
                    run_url=publish_url,
                )
            raise HarnessError(reason)

        # Последний guard непосредственно перед verify: terminal не должен
        # запускать даже проверки, не говоря о merge.
        if give_up_is_active(core, issue_repo, args.issue):
            log(f"issue #{args.issue}: verify skipped because give-up is terminal")
            return 0
        verify_report = verify_in_copy(target_dir, manifest)
        write_json(workdir / "verify.json", verify_report)
        if give_up_is_active(core, issue_repo, args.issue):
            log(f"issue #{args.issue}: publish stopped after verify because give-up is terminal")
            return 0
        checks_short = ", ".join(
            f"{c['name']}={'ok' if c['ok'] else 'fail'}"
            for c in verify_report.get("checks", [])
        )
        upsert_progress(
            core, issue_repo, args.issue,
            verify={"state": "done", "detail": truncate(redact_text(checks_short), 250)},
        )
        if not verify_report["ok"]:
            failed = [c for c in verify_report.get("checks", []) if not c["ok"]]
            details = "\n".join(
                f"- {c['name']}: exit={c.get('exit_code')} timeout={c.get('timed_out')}\n"
                f"  stderr: {truncate(redact_text(c.get('stderr') or ''), 2000)}"
                for c in failed
            )
            raise HarnessError("verify failed:\n" + details)

        if state_only:
            reset_failures(core, issue_repo, args.issue)
            finished = truthy(str(state.get("finished")))
            # Счётчик пустых итераций пишет core: агент может «забыть» его в
            # harness-state.json, а прошлое значение уже взято из issue.
            streak = next_nochange_streak(
                previous_streak, state_only=True, verify_ok=True, finished=finished
            )
            state["nochange_streak"] = streak
            if finished:
                post_state(
                    core, issue_repo, args.issue, state, iteration,
                    head=head or None, run_id=args.run_id,
                )
                # Накопленный код лежит в PR прошлой итерации. Закрывать issue
                # нельзя, пока этот PR не замержен: иначе задача «успешна»,
                # а main не получил ни одного файла.
                existing = find_open_pr(target_api, target_repo, head=branch, base=branch_name)
                if existing:
                    guard_non_empty_pr(
                        target_api, target_repo, existing, base_branch=branch_name
                    )
                    head = str(existing.get("head", {}).get("sha") or "")
                    # Финальные тесты на НАКОПЛЕННОМ коде: клон стоит на base,
                    # и без этого verify гонялся бы вхолостую на пустой базе,
                    # а не на PR head («нужны запуски тестов после завершения
                    # работы ишью»).
                    upsert_progress(
                        core, issue_repo, args.issue,
                        verify={"state": "running",
                                "detail": f"финальные тесты на PR head {head[:12]}"},
                    )
                    if give_up_is_active(core, issue_repo, args.issue):
                        log(
                            f"issue #{args.issue}: final PR-head verify skipped "
                            "because give-up is terminal"
                        )
                        return 0
                    checkout_ref(target_dir, head, target_token)
                    final_verify = verify_in_copy(target_dir, manifest)
                    write_json(workdir / "verify-final.json", final_verify)
                    if give_up_is_active(core, issue_repo, args.issue):
                        log(
                            f"issue #{args.issue}: publish stopped after final verify "
                            "because give-up is terminal"
                        )
                        return 0
                    final_short = ", ".join(
                        f"{c['name']}={'ok' if c['ok'] else 'fail'}"
                        for c in final_verify.get("checks", [])
                    )
                    upsert_progress(
                        core, issue_repo, args.issue,
                        verify={
                            "state": "done" if final_verify["ok"] else "failed",
                            "detail": f"final on PR head: {truncate(redact_text(final_short), 250)}",
                        },
                    )
                    if not final_verify["ok"]:
                        failed_final = [
                            c for c in final_verify.get("checks", []) if not c["ok"]
                        ]
                        details = "\n".join(
                            f"- {c['name']}: exit={c.get('exit_code')}"
                            f" timeout={c.get('timed_out')}\n"
                            f"  stderr: {truncate(redact_text(c.get('stderr') or ''), 2000)}"
                            for c in failed_final
                        )
                        raise HarnessError(
                            "final verify on PR head failed:\n" + details
                        )
                    pr = existing
                    reuse_pr_only = True
                    log(
                        f"final state-only iteration: finishing PR #{pr['number']} "
                        "(final verify ok)"
                    )
                elif state.get("pr"):
                    if give_up_is_active(core, issue_repo, args.issue):
                        log(f"issue #{args.issue}: failed labels skipped because give-up is terminal")
                        return 0
                    core.add_labels(issue_repo, args.issue, ["harness:failed"])
                    for label in ("harness:active", "harness:continue", "harness:dry-run"):
                        core.remove_label(issue_repo, args.issue, label)
                    core.comment(
                        issue_repo,
                        args.issue,
                        "## Harness: ошибка\n\nФинальная итерация не изменила файлы, "
                        f"но PR {state.get('pr')} из прошлой итерации не найден открытым. "
                        "Issue оставлен открытым — проверьте PR вручную.",
                    )
                    return 0
                else:
                    # Код никогда не создавался: закрывать без merge безопасно,
                    # но только если base уже в main. Если base — continue-ветка
                    # (код накоплен, но не смержен), закрытие потеряет работу:
                    # открываем PR из накопленной ветки и идём обычным путём
                    # проверок/merge (например, прошлый PR закрыт после падения
                    # external/verify, а повторная итерация код не меняла).
                    if not base_merged_into(
                        target_api, target_repo, base_sha, branch_name
                    ):
                        body = pr_body(
                            issue_repo=issue_repo,
                            issue=args.issue,
                            target=args.target,
                            route=route,
                            model=meta.get("model"),
                            attempts=attempts_count(meta),
                            base_sha=base_sha,
                            head=base_sha,
                            partial=partial,
                        )
                        pr = create_pr(
                            target_api,
                            target_repo,
                            title=message,
                            head=branch,
                            base=branch_name,
                            body=body,
                        )
                        head = base_sha
                        reuse_pr_only = True
                        # Отчёт о файлах — относительно main, а не самой ветки:
                        # diff с base_sha здесь всегда пустой.
                        report_base = f"origin/{branch_name}"
                        log(
                            f"state-only final: recovered accumulated branch "
                            f"{branch} as PR #{pr['number']}"
                        )
                        post_state(
                            core, issue_repo, args.issue, state, iteration,
                            pr_url=pr.get("html_url"), head=head,
                            run_id=str(args.run_id),
                        )
                    else:
                        # В финальный комментарий добавляем видимое evidence для
                        # ручной оценки: отчёт агента из уже загруженного artifact
                        # и информационный coverage по Done when (эвристика, а не
                        # доказательство качества — закрывать по ней не запрещаем).
                        evidence = agent_report_block(meta, state, artifact_dir)
                        coverage_block = done_when_coverage_block(
                            str(issue.get("body") or ""),
                            verify_report,
                            manual_evidence=agent_evidence_text(meta, state, artifact_dir),
                        )
                        if coverage_block:
                            evidence += "\n" + coverage_block
                        if give_up_is_active(core, issue_repo, args.issue):
                            log(f"issue #{args.issue}: close-without-PR skipped because give-up is terminal")
                            return 0
                        for label in (
                            "harness:active", "harness:continue", "harness:task",
                            "harness:dry-run", "harness:failed", "harness:needs-approval",
                            "harness:needs-labels", "harness:blocked",
                        ):
                            core.remove_label(issue_repo, args.issue, label)
                        core.add_labels(issue_repo, args.issue, ["harness:done"])
                        core.comment(
                            issue_repo,
                            args.issue,
                            redact_text(
                                "## Harness: готово\n\nПоследняя итерация не изменила файлы, "
                                "verify пройден, PR не 요구ется — задача закрыта без PR.\n\n"
                                f"{evidence}"
                            ),
                        )
                        core.close_issue(issue_repo, args.issue)
                        sync_parent_after_close(core, issue_repo, args.issue)
                        upsert_progress(
                            core,
                            issue_repo,
                            args.issue,
                            merge={"state": "skipped", "detail": "PR не требуется"},
                            # Живой баг аудита: этап deploy оставался "running"
                            # от прошлого прогона и висел в уже закрытом issue.
                            deploy={"state": "skipped", "detail": "деплой не запускался (закрытие без PR)"},
                            done={"state": "done", "detail": "issue закрыта без PR"},
                        )
                        reset_failures(core, issue_repo, args.issue)
                        return 0
            else:
                if streak >= STAGNATION_LIMIT:
                    plan = state.get("plan")
                    next_step = str(state.get("next") or "").strip()
                    if not next_step and previous_state:
                        next_step = str(previous_state.get("next") or "").strip()
                    if not next_step and isinstance(plan, list) and plan:
                        next_step = str(plan[-1])
                    post_state(
                        core, issue_repo, args.issue, state, iteration,
                        pr_url=state.get("pr"), head=head or None,
                        run_id=str(args.run_id),
                        verify=f"stagnation: no code changes x{streak}",
                    )
                    log(
                        f"iteration {iteration}: no code changes for {streak} "
                        "iterations in a row — escalating instead of dispatching"
                    )
                    return record_stagnation(
                        core, issue_repo, args.issue, iteration, streak,
                        next_step, run_url,
                        cancel_clients=build_give_up_cancel_clients(
                            issue_repo, target_repo
                        ),
                    )
                if give_up_is_active(core, issue_repo, args.issue):
                    log(
                        f"issue #{args.issue}: continue transition skipped "
                        "because give-up is terminal"
                    )
                    return 0
                transition_to_continue(core, issue_repo, args.issue)
                if give_up_is_active(core, issue_repo, args.issue):
                    log(
                        f"issue #{args.issue}: publish stopped after continue "
                        "transition because give-up is terminal"
                    )
                    return 0
                post_state(
                    core, issue_repo, args.issue, state, iteration,
                    pr_url=state.get("pr"), head=head or None, run_id=str(args.run_id),
                )
                if give_up_is_active(core, issue_repo, args.issue):
                    log(f"issue #{args.issue}: continue progress skipped because give-up is terminal")
                    return 0
                upsert_progress(
                    core, issue_repo, args.issue,
                    queued={"state": "running", "detail": f"итерация {iteration + 1} готова к запуску"},
                    dispatch={"state": "running", "detail": "запрашиваем следующий core/dispatch"},
                    agent={"state": "pending", "detail": f"ожидаем итерацию {iteration + 1}"},
                    done={"state": "running", "detail": f"итерация {iteration} завершена"},
                )
                dispatch_next_iteration(core, issue_repo, args.issue, iteration)
                log(f"iteration {iteration} produced no code changes, state saved")
                return 0

        # Guard перед созданием/обновлением PR: verify мог занять минуты,
        # give-up за это время не должен получать новый PR от этого publish.
        if give_up_is_active(core, issue_repo, args.issue):
            log(f"issue #{args.issue}: PR creation skipped because give-up is terminal")
            return 0
        if not reuse_pr_only:
            commit_all(target_dir, message)
            head = head_sha(target_dir)

            # Повторный publish того же artifact (например, после снятия dry-run)
            # не должен падать с «PR already exists»: используем открытый PR и
            # обновляем его ветку, если коммит пересоздан.
            body = pr_body(
                issue_repo=issue_repo,
                issue=args.issue,
                target=args.target,
                route=route,
                model=meta.get("model"),
                attempts=attempts_count(meta),
                base_sha=base_sha,
                head=head,
                partial=partial,
            )
            existing = find_open_pr(target_api, target_repo, head=branch, base=branch_name)
            if existing:
                guard_non_empty_pr(
                    target_api, target_repo, existing, base_branch=branch_name
                )
                log(f"reusing open PR #{existing['number']} for {branch}")
                # Resume: удалённая continue-ветка могла уйти вперёд после
                # прошлой попытки. push_branch совмещает истории и возвращает
                # фактический HEAD (может стать удалённым коммитом).
                head = push_branch(target_dir, branch, target_token, force=True)
                pr = existing
                refresh_pr_body(target_api, target_repo, pr, body)
            else:
                head = push_branch(target_dir, branch, target_token)
                pr = create_pr(
                    target_api,
                    target_repo,
                    title=message,
                    head=branch,
                    base=branch_name,
                    body=body,
                )
        # PR мог стать dirty, пока шла проверка: base ушла вперёд (например,
        # смержены чужие PR с пересечениями). Перед статусами/checks/merge
        # подтягиваем base в ветку (merge-upstream или локальный rebase), чтобы
        # все последующие проверки и сам merge относились к финальному HEAD.
        previous_head = head
        head, pr = ensure_base_updated(
            target_api,
            target_repo,
            pr,
            head=head,
            branch=branch,
            base=branch_name,
            repo_dir=target_dir,
            token=target_token,
        )
        if head != previous_head:
            # update-branch/rebase изменил дерево PR: старые guard/verify
            # относятся к прежнему head. До harness/verify=success обязателен
            # повторный прогон минимум guard+verify на новом head.
            log(
                f"PR head moved {str(previous_head)[:12]} -> {head[:12]}: "
                "re-running guard/verify before success status"
            )
            guard_report, verify_report = recheck_updated_head(
                target_dir,
                manifest,
                target=args.target,
                labels=labels,
                rules=rules,
                patch_path=patch,
                base_ref=str((pr.get("base") or {}).get("sha") or branch_name),
                fallback_ref=branch_name,
                head=head,
                token=target_token,
            )
            write_json(workdir / "guard.json", guard_report)
            write_json(workdir / "verify.json", verify_report)
            if not guard_report["ok"]:
                raise HarnessError(
                    "guard failed on updated head:\n"
                    + "\n".join(guard_report["violations"])
                )
            if not verify_report["ok"]:
                failed = [c for c in verify_report.get("checks", []) if not c["ok"]]
                details = "\n".join(
                    f"- {c['name']}: exit={c.get('exit_code')} "
                    f"timeout={c.get('timed_out')}\n"
                    f"  stderr: {truncate(redact_text(c.get('stderr') or ''), 2000)}"
                    for c in failed
                )
                raise HarnessError("verify failed on updated head:\n" + details)
        if pr.get("html_url"):
            os.environ["PR_URL"] = str(pr["html_url"])
        if give_up_is_active(core, issue_repo, args.issue):
            log(f"issue #{args.issue}: PR status skipped because give-up is terminal")
            return 0
        set_status(target_api, target_repo, head, "success", "guard + verify passed", publish_url)
        upsert_progress(
            core, issue_repo, args.issue,
            pr={"state": "done", "detail": f"PR #{pr['number']} создан/обновлён"},
            external={"state": "running" if external_enabled else "skipped", "detail": "ожидаем external/verify" if external_enabled else "выключен"},
        )

        # Отчёт проверок в PR: раньше verify-json удалялся вместе с tempdir.
        checks_line = ", ".join(
            f"{c['name']}={'ok' if c['ok'] else 'fail'}"
            for c in verify_report.get("checks", [])
        )
        # Состав PR: локальный diff против ветки-базы, иначе (shallow clone на
        # финальной state-only итерации) — состав PR из API. Раньше здесь был
        # только guard-отчёт текущей итерации: на итерации без изменений он
        # пуст, и в PR-комментарии было «Files: —».
        pr_files = pr_changed_files(
            target_dir,
            report_base,
            f"origin/{branch_name}",
            target_api=target_api,
            target_repo=target_repo,
            pr=pr,
        )
        files_line = ", ".join(pr_files) or ", ".join(
            str(name) for name in guard_report.get("files", [])
        ) or "—"
        # Ручной отчёт агента — источник подтверждения пунктов Done when,
        # которые агент проверил сам (в manifest verify их нет).
        manual_evidence = agent_evidence_text(meta, state, artifact_dir)
        # verify/run возвращает фактические command + ok; для node-app это
        # npm run typecheck/test:coverage/build и т.п. Добавляем coverage в уже
        # существующий PR-комментарий: новых сетевых вызовов не требуется.
        done_when_block = ""
        try:
            performed_checks = [
                str(check.get("command") or check.get("name") or "")
                for check in verify_report.get("checks", [])
                if check.get("ok")
            ]
            done_when_block = "\n\n" + coverage_comment_body(
                str(issue.get("body") or ""),
                performed_checks,
                manual_evidence=manual_evidence,
            )
        except Exception as exc:  # noqa: BLE001
            # Отчёт вспомогательный: ни его разбор, ни рендер не должны
            # остановить уже успешно выполненный publish.
            log(f"cannot build Done when coverage: {exc}")
        try:
            target_api.post(
                f"/repos/{target_repo}/issues/{int(pr['number'])}/comments",
                {
                    "body": redact_text(
                        "## Harness verify\n\n"
                        f"- Guard: {'ok' if guard_report['ok'] else 'fail'}\n"
                        f"- Verify: {checks_line or '—'}\n"
                        f"- Files: {files_line}\n"
                        f"- State: iteration {iteration}, finished={state.get('finished') if state else 'n/a'}\n"
                        f"- Subagents: {subagents_calls_count(subagents)}\n"
                        f"- Publish: {publish_url}{done_when_block}"
                    )
                },
            )
        except HarnessError as exc:
            log(f"cannot post verify report to PR: {exc}")

        if give_up_is_active(core, issue_repo, args.issue):
            log(f"issue #{args.issue}: external verify skipped because give-up is terminal")
            return 0
        verify_repo = env("VERIFY_REPO") or ""
        external_since = None

        def resolve_after_head_mismatch(expected_head: str) -> tuple[str, dict[str, Any], str]:
            resolved = resolve_authoritative_head(
                target_api,
                target_repo,
                pr,
                pushed_sha=expected_head,
                branch=branch,
                base=branch_name,
            )
            log(
                f"head sync class={resolved[2]}: {expected_head[:12]} -> "
                f"{resolved[0][:12]}"
            )
            return resolved

        def dispatch_external_synced() -> None:
            nonlocal head, pr, external_since
            for attempt in range(2):
                try:
                    external_since = dispatch_external_verify(
                        target_api,
                        target_repo,
                        head,
                        target=args.target,
                        run_id=str(args.run_id),
                        issue=args.issue,
                        verify_repo=verify_repo,
                        verify_token=env("VERIFY_TOKEN") or "",
                        publish_url=publish_url,
                        pr_number=int(pr["number"]),
                        branch=branch,
                    )
                    return
                except HeadSyncError:
                    if attempt:
                        raise
                    previous_head = head
                    head, pr, _ = resolve_after_head_mismatch(head)
                    if head != previous_head:
                        # Checks/review on the previous tip are never reused.
                        set_status(
                            target_api,
                            target_repo,
                            head,
                            "success",
                            "guard + verify passed (head advanced)",
                            publish_url,
                        )
            raise HeadSyncError(
                "external verify head did not stabilize",
                classification="stale_api",
                head=head,
            )

        if external_enabled:
            # На одном SHA мог остаться external/verify=failure от прошлого
            # прогона (retry publish того же коммита). Сбрасываем в pending до
            # dispatch, иначе wait_for_checks увидит stale failure и упадёт
            # мгновенно, не дождавшись новой проверки.
            dispatch_external_synced()

        if partial and not reuse_pr_only:
            # Частичный результат: PR создан, но автоматический merge запрещён
            # — работа не завершена. Сохраняем состояние, отдаём задачу на
            # следующую итерацию (ветка continue) и ограничиваем их число.
            state = {
                **(state or {}),
                "iteration": iteration,
                "finished": False,
                "nochange_streak": 0,
                "summary": (
                    "Partial result: маршруты не завершили задачу, сделанное сохранено "
                    f"в PR #{pr.get('number')} (ветка {branch})."
                ),
                "next": (
                    "Продолжить с этой ветки: доделать оставшиеся пункты задачи "
                    "и добиться полного успеха маршрута."
                ),
            }
            if give_up_is_active(core, issue_repo, args.issue):
                log(
                    f"issue #{args.issue}: partial transition skipped because "
                    "give-up is terminal"
                )
                return 0
            transition_to_continue(core, issue_repo, args.issue)
            if give_up_is_active(core, issue_repo, args.issue):
                log(
                    f"issue #{args.issue}: publish stopped after partial "
                    "transition because give-up is terminal"
                )
                return 0
            post_state(
                core, issue_repo, args.issue, state, iteration,
                pr_url=pr.get("html_url"), head=head, run_id=str(args.run_id),
                verify="partial — ждём следующую итерацию",
            )
            if give_up_is_active(core, issue_repo, args.issue):
                log(f"issue #{args.issue}: partial progress skipped because give-up is terminal")
                return 0
            upsert_progress(
                core, issue_repo, args.issue,
                queued={"state": "running", "detail": f"итерация {iteration + 1} готова к запуску"},
                dispatch={"state": "running", "detail": "запрашиваем следующий core/dispatch"},
                agent={"state": "pending", "detail": f"ожидаем итерацию {iteration + 1}"},
                merge={"state": "skipped", "detail": "partial result — merge только после полного успеха"},
                done={"state": "running", "detail": f"итерация {iteration}: частичный результат"},
            )
            reset_failures(core, issue_repo, args.issue)
            dispatch_next_iteration(core, issue_repo, args.issue, iteration)
            log(
                f"partial result published as PR #{pr.get('number')} "
                f"(iteration {iteration}) — waiting for next run"
            )
            return 0

        # Финальная итерация тоже оставляет state в issue: иначе последний
        # план/summary теряется и по комментариям нельзя восстановить число
        # прогонов (при finished=true publish уходит сразу к merge/dry-run).
        if state and truthy(str(state.get("finished"))) and not reuse_pr_only:
            post_state(
                core,
                issue_repo,
                args.issue,
                state,
                iteration,
                pr_url=pr.get("html_url"),
                head=head,
                run_id=args.run_id,
            )

        # Многошаговая задача: PR остаётся открытым, состояние уходит в issue,
        # а после ближайшего прогона с finished=true пройдёт обычный merge.
        if state and not truthy(str(state.get("finished"))):
            if give_up_is_active(core, issue_repo, args.issue):
                log(
                    f"issue #{args.issue}: continue transition skipped "
                    "because give-up is terminal"
                )
                return 0
            transition_to_continue(core, issue_repo, args.issue)
            if give_up_is_active(core, issue_repo, args.issue):
                log(
                    f"issue #{args.issue}: publish stopped after continue "
                    "transition because give-up is terminal"
                )
                return 0
            post_state(
                core, issue_repo, args.issue, state, iteration,
                pr_url=pr.get("html_url"), head=head, run_id=str(args.run_id),
            )
            if give_up_is_active(core, issue_repo, args.issue):
                log(f"issue #{args.issue}: continue progress skipped because give-up is terminal")
                return 0
            upsert_progress(
                core, issue_repo, args.issue,
                queued={"state": "running", "detail": f"итерация {iteration + 1} готова к запуску"},
                dispatch={"state": "running", "detail": "запрашиваем следующий core/dispatch"},
                agent={"state": "pending", "detail": f"ожидаем итерацию {iteration + 1}"},
                done={"state": "running", "detail": f"итерация {iteration} завершена"},
            )
            reset_failures(core, issue_repo, args.issue)
            dispatch_next_iteration(core, issue_repo, args.issue, iteration)
            log(f"iteration {iteration} stored, waiting for next run")
            return 0

        force_merge = truthy(env("FORCE_MERGE"))
        dry_run = compute_issue_dry_run(
            labels=labels,
            issue=issue,
            dry_run_var=truthy(env("HARNESS_DRY_RUN"))
            or truthy(core.get_variable(issue_repo, "HARNESS_DRY_RUN")),
            dry_run_all_var=truthy(env("HARNESS_DRY_RUN_ALL")),
            force_merge=force_merge,
        )
        # Guard перед любым merge-путём: dry-run, kernel trusted merge и
        # обычный merge ниже не должны запускаться после give-up.
        if give_up_is_active(core, issue_repo, args.issue):
            log(f"issue #{args.issue}: merge path skipped because give-up is terminal")
            return 0
        if dry_run:
            apply_dry_run_labels(core, issue_repo, args.issue)
            if give_up_is_active(core, issue_repo, args.issue):
                log(f"issue #{args.issue}: dry-run progress skipped because give-up is terminal")
                return 0
            upsert_progress(
                core, issue_repo, args.issue,
                external={"state": "done", "detail": "диспатч внешней проверки"},
                merge={"state": "skipped", "detail": "HARNESS_DRY_RUN"},
                done={"state": "running", "detail": "PR ожидает действий оператора"},
            )
            core.comment(
                issue_repo,
                args.issue,
                redact_text(
                    f"## Dry-run\n\nPR создан без merge: {pr.get('html_url')}\n\n"
                    "Снимите `HARNESS_DRY_RUN`, чтобы разрешить merge."
                ),
            )
            return 0

        # D4: противоречивый отчёт не даёт разрешения на merge. Валидатор
        # progress_check раньше только комментировал такие отчёты из health;
        # здесь и kernel-dispatch, и прямой merge блокируются до записи в
        # main. Pending/running pr/external/merge не считаются блокерами
        # (их ведёт этот самый publish), failed и ложные утверждения — да.
        blockers = merge_progress_blockers(core, issue_repo, args.issue, labels)
        if blockers:
            raise ProgressContradictionError(
                "progress/state противоречат друг другу, merge запрещён: "
                + "; ".join(blockers)
            )

        if guard_report.get("requires_approval"):
            # Trusted kernel-merge — отдельный путь записи в main, поэтому
            # terminal проверяется непосредственно перед его dispatch.
            if give_up_is_active(core, issue_repo, args.issue):
                log(
                    f"issue #{args.issue}: kernel merge skipped because "
                    "give-up is terminal"
                )
                return 0
            if kernel_auto_merge_enabled() and dispatch_kernel_merge(
                core,
                target_api,
                issue_repo,
                args.issue,
                target_repo=target_repo,
                pr=pr,
                head=head,
                approval_paths=list(guard_report.get("approval_paths", [])),
                run_url=publish_url,
            ):
                return 0
            # Fallback: kernel auto-merge отключён или dispatch не удался —
            # контур не должен зависать молча. Но give-up остаётся terminal:
            # needs-approval/progress поверх него не записываем.
            if give_up_is_active(core, issue_repo, args.issue):
                log(
                    f"issue #{args.issue}: approval fallback skipped because "
                    "give-up is terminal"
                )
                return 0
            record_approval(
                core,
                issue_repo,
                args.issue,
                pr=pr,
                approval_paths=list(guard_report.get("approval_paths", [])),
                run_url=publish_url,
            )
            return 0

        # Direct merge needs a fresh independent verdict on the exact SHA that
        # will be merged.  Any concurrent advance restarts external checks and
        # review; a verdict for the previous tip is never reused.
        review_mode = select_review_mode(
            issue_repo=issue_repo,
            target_repo=target_repo,
            branch=branch,
            issue_number=args.issue,
        )
        review_channel = str(
            manifest.get("alias") or args.target or target_repo.split("/", 1)[-1]
        ).strip().lower()
        verify_budget = publish_wait_budgets()["verify"]
        # The verify budget starts when checks are first awaited (after the
        # independent review, as before).  It is scoped to one head: when the
        # tip moves (ff advance, post-review/post-checks sync, merge recheck)
        # the next round starts a fresh budget.  A shared deadline let the
        # second round inherit the already-consumed budget, so checks timed
        # out, `checks failed` became record_failure and the PR was closed --
        # exactly the outcome this fix must prevent.  Starting the deadline
        # before meta-review would instead let a long review eat the checks
        # budget and fail a healthy PR.
        verify_deadline: float | None = None
        verify_deadline_head = ""

        def verify_timeout(for_head: str) -> int:
            """Seconds left for checks on ``for_head`` (fresh on head change)."""
            nonlocal verify_deadline, verify_deadline_head
            if verify_deadline is None or verify_deadline_head != for_head:
                verify_deadline = time.monotonic() + verify_budget
                verify_deadline_head = for_head
            return max(1, int(verify_deadline - time.monotonic()))
        review_run = None
        review_sync_retries = 0
        reviewer_unavailable_retries = 0
        for _gate_round in range(4):
            try:
                pr = assert_pr_head(
                    target_api, target_repo, int(pr["number"]), head, branch=branch
                )
            except HeadSyncError:
                previous_head = head
                head, pr, _ = resolve_after_head_mismatch(head)
                if head != previous_head:
                    set_status(
                        target_api, target_repo, head, "success",
                        "guard + verify passed (head advanced)", publish_url,
                    )
                    if external_enabled:
                        dispatch_external_synced()

            round_head = head
            if not force_merge:
                try:
                    review_run = dispatch_and_wait_meta_review(
                        target_api,
                        env("VERIFY_REPO"),
                        env("VERIFY_TOKEN"),
                        target_repo,
                        int(pr["number"]),
                        head,
                        timeout=int(env("META_REVIEW_WAIT_SECONDS", "1800")),
                        mode=review_mode,
                        channel_id=review_channel,
                        issue_repo=issue_repo,
                        issue_number=args.issue,
                        head_ref=branch,
                    )
                except HeadSyncError:
                    # One re-sync + one fresh review is allowed for the
                    # reviewer's own head-mismatch failure.  A substantive
                    # HarnessError reject is deliberately not caught here.
                    review_sync_retries += 1
                    if review_sync_retries > 1:
                        raise
                    previous_head = head
                    head, pr, _ = resolve_after_head_mismatch(head)
                    if head != previous_head:
                        set_status(
                            target_api, target_repo, head, "success",
                            "guard + verify passed (review head changed)", publish_url,
                        )
                        if external_enabled:
                            dispatch_external_synced()
                    review_run = None
                    continue
                except ReviewerUnavailableError:
                    reviewer_unavailable_retries += 1
                    if reviewer_unavailable_retries > 1:
                        raise
                    # A missing/unavailable verdict is not a cached reject:
                    # one retry is permitted, still guarded by a fresh PR GET.
                    assert_pr_head(
                        target_api, target_repo, int(pr["number"]), head, branch=branch
                    )
                    continue

            # Do not reuse the just-finished review if the PR moved while the
            # reviewer was running.  A stale API read is resolved, not trusted.
            try:
                pr = assert_pr_head(
                    target_api, target_repo, int(pr["number"]), head, branch=branch
                )
            except HeadSyncError:
                previous_head = head
                head, pr, _ = resolve_after_head_mismatch(head)
            if head != round_head:
                review_run = None
                set_status(
                    target_api, target_repo, head, "success",
                    "guard + verify passed (post-review head changed)", publish_url,
                )
                if external_enabled:
                    dispatch_external_synced()
                continue

            ok, message_checks = wait_for_checks(
                target_api,
                target_repo,
                head,
                require_native_ci=bool(manifest.get("require_native_ci", True)),
                require_external=external_enabled,
                external_since=external_since,
                allow_skipped=truthy(env("HARNESS_ALLOW_SKIPPED", "1")),
                pr_number=int(pr["number"]),
                timeout=verify_timeout(head),
            )
            if not ok:
                raise HarnessError(f"checks failed: {message_checks}")

            checked_head = head
            try:
                pr = assert_pr_head(
                    target_api, target_repo, int(pr["number"]), head, branch=branch
                )
            except HeadSyncError:
                head, pr, _ = resolve_after_head_mismatch(head)
            if head != checked_head:
                review_run = None
                set_status(
                    target_api, target_repo, head, "success",
                    "guard + verify passed (post-checks head changed)", publish_url,
                )
                if external_enabled:
                    dispatch_external_synced()
                continue
            break
        else:
            raise HeadSyncError(
                f"PR #{pr.get('number')} head kept advancing; checks/review were not reused",
                classification="ff_advance",
                head=head,
            )
        # wait_for_checks может длиться минуты. Этот guard останавливает
        # merge до дорогого recheck; финальные проверки стоят непосредственно
        # перед merge_pr_with_gate и в конце recheck_after_head_change ниже.
        if give_up_is_active(core, issue_repo, args.issue):
            log(f"issue #{args.issue}: merge skipped because give-up is terminal")
            return 0

        def recheck_after_head_change(new_head: str) -> tuple[bool, str]:
            """Full external + fresh-review + gate recheck on an updated tip."""
            nonlocal head, pr, review_run, external_since
            try:
                pr = assert_pr_head(
                    target_api, target_repo, int(pr["number"]), new_head, branch=branch
                )
            except HeadSyncError:
                resolved_head, pr, classification = resolve_after_head_mismatch(new_head)
                if resolved_head != new_head:
                    raise HeadSyncError(
                        f"head advanced again during merge recheck: {new_head} -> {resolved_head}",
                        classification="ff_advance",
                        head=resolved_head,
                    )
                log(f"merge recheck head sync class={classification}")
            head = new_head
            set_status(
                target_api, target_repo, new_head, "success",
                "guard + verify passed (base updated)", publish_url,
            )
            if external_enabled:
                dispatch_external_synced()
                if head != new_head:
                    raise HeadSyncError(
                        "head advanced during external recheck",
                        classification="ff_advance",
                        head=head,
                    )
            if not force_merge:
                review_run = dispatch_and_wait_meta_review(
                    target_api,
                    env("VERIFY_REPO"),
                    env("VERIFY_TOKEN"),
                    target_repo,
                    int(pr["number"]),
                    new_head,
                    timeout=int(env("META_REVIEW_WAIT_SECONDS", "1800")),
                    mode=review_mode,
                    channel_id=review_channel,
                    issue_repo=issue_repo,
                    issue_number=args.issue,
                    head_ref=branch,
                )
            ok, reason = wait_for_checks(
                target_api,
                target_repo,
                new_head,
                require_native_ci=bool(manifest.get("require_native_ci", True)),
                require_external=external_enabled,
                external_since=external_since,
                allow_skipped=truthy(env("HARNESS_ALLOW_SKIPPED", "1")),
                pr_number=int(pr["number"]),
                timeout=verify_timeout(new_head),
            )
            if not ok:
                return False, reason
            pr = assert_pr_head(
                target_api, target_repo, int(pr["number"]), new_head, branch=branch
            )
            # The outer deterministic gate ran before merge_pr attempted its
            # update.  Rebuild and evaluate it for the new exact SHA now; the
            # previous head's review_run_id is intentionally replaced.
            updated_files = fetch_pull_changed_files(
                target_api,
                target_repo,
                int(pr["number"]),
                expected_count=pr.get("changed_files"),
            )
            updated_inputs = collect_premerge_inputs(
                target_api,
                target_repo,
                new_head,
                finished=state_finished(state),
                force_merge=force_merge,
                review_run_id=(review_run or {}).get("id"),
                review_repo=env("VERIFY_REPO"),
                require_native_ci=bool(manifest.get("require_native_ci", True)),
                require_external=external_enabled,
                changed_files=updated_files,
                changed_files_complete=True,
                immune_paths=list(manifest.get("immune_paths") or ()),
            )
            gate_ok, reasons = premerge_gate(updated_inputs)
            if not gate_ok:
                raise gate_block_error(
                    "updated-head merge", updated_inputs, (gate_ok, list(reasons))
                )
            gate_inputs.clear()
            gate_inputs.update(updated_inputs)
            # Recheck длился минуты (external/review/checks): give-up,
            # активированный в этом окне, останавливает merge последним
            # контролем перед возвратом True в merge_pr_with_gate.
            if give_up_is_active(core, issue_repo, args.issue):
                return False, "give-up terminal during merge recheck"
            return True, reason

        # Для merge-гейта состав PR берётся только из полного paginated API.
        # Ошибка/обрыв пагинации/пустой список не могут превратиться в
        # «immune paths не затронуты» и блокируют merge до сбора evidence.
        # Фетч обязателен и при FORCE_MERGE: immune-пути gate проверяет ДО
        # forced-bypass, без полного списка forced merge fail-closed.
        gate_files = fetch_pull_changed_files(
            target_api,
            target_repo,
            int(pr["number"]),
            expected_count=pr.get("changed_files"),
        )
        gate_files_complete = True
        gate_inputs = collect_premerge_inputs(
            target_api,
            target_repo,
            head,
            # Fail-closed: merge только при явном finished=true из state агента.
            # Нет state (агент не написал harness-state.json) — finished
            # недоказуем, merge блокируется gate-ом.
            finished=state_finished(state),
            force_merge=force_merge,
            review_run_id=(review_run or {}).get("id"),
            review_repo=env("VERIFY_REPO"),
            require_native_ci=bool(manifest.get("require_native_ci", True)),
            require_external=external_enabled,
            changed_files=gate_files,
            changed_files_complete=gate_files_complete,
            immune_paths=list(manifest.get("immune_paths") or ()),
        )
        # Поздний Depends-on gate: зависимость могла измениться (или тело
        # issue — отредактировано), пока шли verify/wait_for_checks.
        # Кэш checker'а сбрасываем, чтобы перечитать issue из API, а не
        # ранний снимок. PR при этом НЕ закрываем и ветку НЕ удаляем.
        # Fail-closed: ошибка чтения issue, payload не словарь, отсутствующий
        # ключ body или не-строковое body — это ошибка, а НЕ повод проверять по
        # старому телу: иначе добавленные перед merge Depends-on можно
        # пропустить. Исключение: body=None — легальное пустое тело issue
        # (GitHub отдаёт null), а не ошибка чтения; трактовать None как ошибку
        # нельзя: park->resume->park зациклил бы publish на пустом теле.
        dep_checker.clear_cache()
        late_body: str | None = None
        late_read_error = ""
        try:
            fresh_issue = core.get_issue(issue_repo, args.issue)
        except Exception as exc:  # noqa: BLE001 - любая ошибка чтения = fail-closed
            late_read_error = f"{type(exc).__name__}: {exc}"
        else:
            if isinstance(fresh_issue, dict):
                if "body" not in fresh_issue:
                    late_read_error = "в issue отсутствует поле body"
                else:
                    raw_body = fresh_issue.get("body")
                    if raw_body is None:
                        late_body = ""
                    elif isinstance(raw_body, str):
                        late_body = raw_body
                    else:
                        late_read_error = (
                            "неожиданный тип body: "
                            f"{type(raw_body).__name__}"
                        )
            else:
                late_read_error = (
                    "неожиданный payload issue: "
                    f"{type(fresh_issue).__name__}"
                )
        if late_body is None:
            late_dep_status = DepStatus(
                state="error",
                errors=[
                    f"не удалось перечитать issue #{args.issue}: {late_read_error}"
                ],
            )
        else:
            late_dep_status = dep_checker.check(
                issue_repo,
                args.issue,
                late_body,
                tolerate_cross_repo_errors=True,
            )
        if not late_dep_status.ok:
            log(
                f"issue #{args.issue}: Depends-on gate перед merge не пройден "
                f"({late_dep_status.detail()}) — park"
            )
            return park_for_dependencies(
                core, issue_repo, args.issue, late_dep_status, run_url=publish_url
            )

        # Финальный live-guard непосредственно перед merge-вызовом: между
        # guard'ом после wait_for_checks и записью в main лежат сбор
        # gate_files/gate_inputs и возможный долгий recheck внутри
        # merge_pr_with_gate (его конец также прикрыт guard'ом в callback).
        if give_up_is_active(core, issue_repo, args.issue):
            log(f"issue #{args.issue}: merge skipped because give-up is terminal")
            return 0
        merge_result = merge_pr_with_gate(
            target_api,
            target_repo,
            int(pr["number"]),
            head,
            core=core,
            issue_repo=issue_repo,
            issue_number=args.issue,
            gate_inputs=gate_inputs,
            title=message,
            message=f"Harness issue #{args.issue}, route {route or 'unknown'}",
            branch=branch,
            base=branch_name,
            repo_dir=target_dir,
            token=target_token,
            wait_checks=recheck_after_head_change,
        )
        head = str(merge_result.get("head") or head)

        merge_forced = bool(
            (merge_result.get("premerge_gate") or {}).get("forced")
        )
        merge_sha = str(merge_result.get("sha") or "")
        # GitHub отдаёт merge API раньше, чем обновляет git-ref. Verify должен
        # читать именно замерженное дерево, а не прежний tip ветки.
        if merge_sha and not wait_for_ref(
            target_api, target_repo, branch_name, merge_sha,
            timeout=publish_wait_budgets()["merge_ref"],
        ):
            raise HarnessError(
                f"branch {branch_name} did not reach merge sha {merge_sha[:12]} in time"
            )

        try:
            post = post_merge_verify(target_repo, branch_name, manifest, target_token)
            write_json(workdir / "post-merge-verify.json", post)
            if not post["ok"]:
                failed = [c["name"] for c in post.get("checks", []) if not c["ok"]]
                raise HarnessError(f"post-merge verify failed: {', '.join(failed)}")
        except Exception as exc:  # noqa: BLE001
            # Merge-код не проходит проверку на замерженном дереве: это
            # реальный сбой, путь отката штатный.
            return revert_after_merge_failure(
                core=core,
                issue_repo=issue_repo,
                issue_number=args.issue,
                target_api=target_api,
                target_repo=target_repo,
                target_token=target_token,
                manifest=manifest,
                merge_sha=merge_sha,
                branch_name=branch_name,
                branch=branch,
                head=head,
                pr=pr,
                reason=str(exc),
                run_url=run_url,
            )

        try:
            deploy_info = run_deployment_gate(
                target_api=target_api,
                target_repo=target_repo,
                merge_sha=merge_sha,
                manifest=manifest,
                verify_repo=env("VERIFY_REPO") or "",
                verify_token=env("VERIFY_TOKEN") or "",
                core=core,
                issue_repo=issue_repo,
                issue=args.issue,
            )
        except DeploymentError as exc:
            # Единственный случай, когда post-deploy gate откатывает merge:
            # подтверждённый failure деплоя или live-проверки.
            failure_reason = str(exc)
            original_notes, _ = forced_merge_evidence(
                merge_forced=merge_forced,
                forced_revert=False,
            )
            # FORCE-свидетельство исходного merge нельзя потерять, даже если
            # post-merge verify упал или последующий revert не завершился.
            # Notes идут в начале: failure reason может быть длинным и не
            # должен вытеснить bypass evidence при truncation отчёта.
            revert_reason = "\n".join([*original_notes, failure_reason])
            forced_revert = False
            revert_summary = ""
            try:
                revert_result = revert_merge(
                    target_api,
                    target_repo,
                    merge_sha,
                    branch_name,
                    target_token,
                    manifest,
                    revert_reason,
                    publish_url,
                    core=core,
                    issue_repo=issue_repo,
                    issue_number=args.issue,
                )
                forced_revert = bool(
                    isinstance(revert_result, dict) and revert_result.get("forced")
                )
                revert_summary = "Revert PR создан и смержен."
            except HarnessError as revert_exc:
                revert_summary = f"Revert не удался: {revert_exc}"
                try:
                    core.set_variable(issue_repo, PAUSE_VAR, "true")
                except HarnessError:
                    pass
            issue_notes, stage_notes = forced_merge_evidence(
                merge_forced=merge_forced,
                forced_revert=forced_revert,
            )
            reason = "\n".join([*issue_notes, failure_reason, revert_summary])
            stage_detail = "; ".join(stage_notes) or None
            return record_failure(
                core,
                issue_repo,
                args.issue,
                reason,
                run_url=run_url,
                target_api=target_api,
                target_repo=target_repo,
                head=head,
                pr=pr,
                branch=branch,
                stage_detail=stage_detail,
            )
        except DeploymentTimeout as exc:
            # Таймаут не доказывает сбой: merge и код остаются, задача
            # эскалируется человеку/test-user'у через needs-approval.
            log(f"deploy not confirmed, merge kept: {exc}")
            record_deploy_escalation(
                core,
                issue_repo,
                args.issue,
                pr=pr,
                reason=f"deploy timeout: {exc}",
                run_url=run_url,
            )
            return 0
        except Exception as exc:  # noqa: BLE001
            # Bookkeeping/неизвестный сбой gate (progress, кривой env, API):
            # это не доказательство сбоя деплоя, revert запрещён.
            log(f"deploy gate bookkeeping error: {type(exc).__name__}: {exc}")
            record_deploy_escalation(
                core,
                issue_repo,
                args.issue,
                pr=pr,
                reason=f"deploy gate bookkeeping error: {type(exc).__name__}: {exc}",
                run_url=run_url,
                deploy={
                    "state": "failed",
                    "detail": truncate(
                        redact_text(f"учёт/конфигурация gate: {type(exc).__name__}: {exc}"), 300
                    ),
                },
            )
            return 0

        record_success(
            core,
            issue_repo,
            args.issue,
            pr=pr,
            route=route,
            files=pr_files,
            verify_report=verify_report,
            external_enabled=external_enabled,
            issue_title=str(issue.get("title") or ""),
            issue_body=str(issue.get("body") or ""),
            deploy=deploy_info,
            merge_sha=merge_sha,
            manual_evidence=manual_evidence,
            forced=merge_forced,
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        # F4 P4 (аудит 2026-12-26): сырой traceback необработанного исключения
        # печатает в лог URL/пути/фрагменты внешних данных и секреты мимо
        # redact_text (ветки ниже идут через запись с редактированием).
        # Печатаем только тип + отредактированный и усечённый текст; полный
        # traceback — лишь под явным отладочным флагом FAH_DEBUG_TRACEBACK=1.
        if truthy(env("FAH_DEBUG_TRACEBACK")):
            traceback.print_exc()
        else:
            log(
                "unhandled exception: "
                f"{type(exc).__name__}: "
                f"{truncate(redact_text(str(exc)), 2000)}"
            )
        if isinstance(exc, (HeadSyncError, ReviewerUnavailableError)):
            if getattr(exc, "head", ""):
                head = exc.head
            return record_transient(
                core,
                issue_repo,
                args.issue,
                f"{type(exc).__name__}: {exc}",
                run_url=run_url,
                target_api=target_api,
                target_repo=target_repo,
                pr=pr,
                branch=branch,
                head=head,
                state=state,
                iteration=iteration,
                run_id=str(args.run_id),
            )
        keep_pr = isinstance(exc, (MergeConflictError, ProgressContradictionError))
        if keep_pr and getattr(exc, "head", ""):
            head = exc.head
        return record_failure(
            core,
            issue_repo,
            args.issue,
            f"{type(exc).__name__}: {exc}",
            run_url=run_url,
            target_api=target_api,
            target_repo=target_repo,
            head=head,
            pr=pr,
            branch=branch,
            keep_pr=keep_pr,
        )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-dir", default="artifact")
    parser.add_argument("--target", required=True)
    parser.add_argument("--issue", required=True, type=int)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args(argv)
    # run_id — это Actions run id, всегда число; он попадает в имена refs
    # `harness/issue-{n}-{run_id}`, поэтому валидируем fail-closed сразу здесь.
    # Само значение не печатаем: оно приходит из workflow_dispatch и может быть произвольным.
    if not re.fullmatch(r"[0-9]+", args.run_id):
        print(
            "ошибка: --run-id должен быть числовым идентификатором Actions run; "
            "получено пустое или нечисловое значение",
            file=sys.stderr,
        )
        return 2
    try:
        return publish(args)
    except Exception as exc:  # noqa: BLE001
        # Аудит fah-core P1 #1 (2026-12-27): fatal-строка печатается в stderr
        # мимо redaction (внешний except, отдельно от внутреннего в publish).
        # Сначала единый redact-text (env-значения + паттерны), потом усечение.
        message = truncate(redact_text(str(exc)), 2000)
        print(f"fatal: {type(exc).__name__}: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
