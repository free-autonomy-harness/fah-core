#!/usr/bin/env python3
"""Fail-safe reconcile застрявших ``harness:active`` и ``HARNESS_SLOT_LEASE``.

Инцидент fah-core#245: work/agent run был отменён, финальное состояние никто
не записал, issue остался ``harness:active``, progress-комментарий продолжал
показывать «агент выполняется», а ``HARNESS_SLOT_LEASE`` ссылался на давно
завершённый dispatch-run. Health-heartbeat каждые ~10 минут обновляет
``heartbeat_at``, поэтому idle-watchdog в dispatch никогда не срабатывает, а
при ``HARNESS_PAUSED=true`` dispatch вообще пропускает watchdog.

Этот скрипт — независимая страховка из ``core / health``:

1. Для каждой issue с ``harness:active`` собирает связанные run'ы из
   progress-комментария, state-комментария и slot lease. Если хотя бы один run
   ещё жив (queued/in_progress) — no-op. Если все связанные run'ы завершены
   или не существуют (и самый свежий завершился дольше quiet-периода назад) —
   reconcile: снять ``harness:active``/``task``/``continue``, поставить
   ``harness:failed`` и записать в progress честный итог вместо «running».
2. Очищает ``HARNESS_SLOT_LEASE``, если он истёк по TTL или ссылается на
   завершённый/несуществующий run. Живой lease не трогается.
3. Ничего не переоткрывает, не закрывает, не диспатчит и не мержит.

По умолчанию dry-run: без ``--apply`` не пишет ничего.
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    DEFAULT_BOT_LOGIN,
    PROGRESS_STAGES,
    GitHub,
    GitHubError,
    HarnessError,
    env,
    load_progress,
    parse_state_comment,
    upsert_progress,
    utcnow,
)
from scripts.slot_lease import (  # noqa: E402
    ACTIVE_LABEL,
    SLOT_LEASE_VAR,
    lease_is_live,
    lease_ttl_seconds,
    read_slot_lease,
    release_slot_lease,
)

FAILED_LABEL = "harness:failed"
QUEUE_LABELS = ("harness:task", "harness:continue")
DRY_RUN_LABEL = "harness:dry-run"
# Пауза между завершением run и reconcile: publish стартует после work/agent
# не мгновенно, и health не должен помечать failed в этот зазор.
DEFAULT_QUIET_MINUTES = 15.0
QUIET_MINUTES_ENV = "HARNESS_RECONCILE_QUIET_MINUTES"
# https://github.com/owner/repo/actions/runs/123
RUN_URL_RE = re.compile(
    r"https?://[^/\s]+/([^/\s]+/[^/\s]+)/actions/runs/(\d+)"
)
# new_holder() кладёт run id отдельным сегментом: dispatch:<run>:<uuid>,
# ab-batch:<pair>:<mode>:<run>:issue-<n>:<uuid>.
HOLDER_RUN_RE = re.compile(r"^\d{6,15}$")

STAGE_PRIORITY: dict[str, int] = {
    name: index for index, (name, _label) in enumerate(PROGRESS_STAGES)
}
STAGE_PRIORITY["lease"] = len(PROGRESS_STAGES)


def log(message: str) -> None:
    print(f"[reconcile] {message}", flush=True)


def parse_ts(raw: Any) -> datetime | None:
    try:
        value = datetime.fromisoformat(str(raw or "").strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def quiet_minutes() -> float:
    raw = str(env(QUIET_MINUTES_ENV) or "").strip()
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_QUIET_MINUTES
    return value if value >= 0 else DEFAULT_QUIET_MINUTES


@dataclass(frozen=True)
class RunRef:
    """Один связанный run: этап progress + репозиторий, где он выполнялся."""

    stage: str
    repo: str
    run_id: str


@dataclass(frozen=True)
class RunStatus:
    ref: RunRef
    kind: str  # live | completed | missing | unknown
    conclusion: str = ""
    updated_at: datetime | None = None
    detail: str = ""


@dataclass
class Verdict:
    action: str  # reconcile | noop | skip
    reason: str = ""
    primary: RunStatus | None = None
    dead: list[RunStatus] = field(default_factory=list)


def url_ref(stage: str, url: Any) -> RunRef | None:
    match = RUN_URL_RE.search(str(url or ""))
    if not match:
        return None
    return RunRef(stage=stage, repo=match.group(1), run_id=match.group(2))


def holder_run_id(holder: str) -> str | None:
    for part in str(holder or "").split(":"):
        if HOLDER_RUN_RE.fullmatch(part):
            return part
    return None


def latest_state(comments: list[dict[str, Any]], bot: str) -> dict[str, Any] | None:
    for comment in reversed(comments):
        author = str((comment.get("user") or {}).get("login") or "")
        if bot and author != bot:
            continue
        parsed = parse_state_comment(str(comment.get("body") or ""))
        if parsed is not None:
            return parsed
    return None


def collect_run_refs(
    progress: dict[str, Any],
    state: dict[str, Any] | None,
    lease: Any,
    core_repo: str,
) -> list[RunRef]:
    """Связанные run'ы из progress, state (fallback) и slot lease."""
    refs: dict[tuple[str, str], RunRef] = {}

    def add(ref: RunRef | None) -> None:
        if ref is None:
            return
        key = (ref.repo, ref.run_id)
        current = refs.get(key)
        if current is None or STAGE_PRIORITY.get(ref.stage, 99) < STAGE_PRIORITY.get(
            current.stage, 99
        ):
            refs[key] = ref

    for stage, _label in PROGRESS_STAGES:
        item = progress.get(stage) or {}
        if isinstance(item, dict):
            add(url_ref(stage, item.get("url")))
    if not refs and isinstance(state, dict):
        # Старый progress без ссылок: run ledger живёт в state-комментарии.
        add(url_ref("agent", state.get("work_run_url")))
        add(url_ref("verify", state.get("publish_run_url")))
    if lease is not None:
        run_id = holder_run_id(lease.holder)
        if run_id:
            add(RunRef(stage="lease", repo=core_repo, run_id=run_id))
    return sorted(
        refs.values(),
        key=lambda ref: (STAGE_PRIORITY.get(ref.stage, 99), ref.repo, ref.run_id),
    )


def _run_really_missing(api: Any, repo: str, core_repo: str) -> bool:
    """404 по run доказывает отсутствие только при доступе к самому репо."""
    if repo == core_repo:
        return True
    try:
        api.get_repo(repo)
        return True
    except GitHubError:
        # Нет доступа к репо: 404 мог быть от невидимой issue/репозитория.
        return False
    except HarnessError:
        return False


def resolve_run(api: Any, ref: RunRef, *, core_repo: str) -> RunStatus:
    try:
        run = api.get_workflow_run(ref.repo, ref.run_id) or {}
    except GitHubError as exc:
        if exc.status == 404 and _run_really_missing(api, ref.repo, core_repo):
            return RunStatus(ref, "missing", detail="run не найден")
        return RunStatus(ref, "unknown", detail=f"HTTP {exc.status}")
    except HarnessError as exc:
        return RunStatus(ref, "unknown", detail=str(exc)[:160])
    status = str(run.get("status") or "").lower()
    conclusion = str(run.get("conclusion") or "").lower()
    if status != "completed":
        return RunStatus(ref, "live", detail=f"status={status or 'unknown'}")
    return RunStatus(
        ref,
        "completed",
        conclusion=conclusion or "none",
        updated_at=parse_ts(run.get("updated_at")),
        detail=f"conclusion={conclusion or 'none'}",
    )


def evaluate(
    statuses: list[RunStatus],
    *,
    now: datetime,
    quiet: float,
) -> Verdict:
    live = [status for status in statuses if status.kind == "live"]
    if live:
        return Verdict("noop", f"run {live[0].ref.run_id} ещё выполняется ({live[0].detail})")
    unknown = [status for status in statuses if status.kind == "unknown"]
    if unknown:
        return Verdict(
            "skip",
            f"run {unknown[0].ref.run_id} не удалось проверить: {unknown[0].detail}",
        )
    dead = [status for status in statuses if status.kind in {"completed", "missing"}]
    if not dead:
        return Verdict("skip", "нет связанных run в комментариях/lease")
    completions = [
        status.updated_at
        for status in dead
        if status.kind == "completed" and status.updated_at is not None
    ]
    if completions:
        newest = max(completions)
        age = now - newest
        if age < timedelta(minutes=quiet):
            minutes = int(max(0.0, age.total_seconds()) // 60)
            return Verdict(
                "noop",
                f"run завершился {minutes} мин назад — quiet period {quiet:g} мин",
            )
    primary = min(
        dead,
        key=lambda status: (
            # Lease последний: он описывает dispatch, а не работу агента.
            0 if status.ref.stage != "lease" else 1,
            # Поздний этап важнее раннего: об отмене work/agent сообщаем его
            # run'ом, а не завершившимся dispatch'ем.
            -STAGE_PRIORITY.get(status.ref.stage, 99),
            0 if status.kind == "completed" else 1,
        ),
    )
    return Verdict("reconcile", primary=primary, dead=dead)


def outcome_detail(primary: RunStatus, dead: list[RunStatus]) -> str:
    if primary.kind == "missing":
        detail = (
            f"прервано: run {primary.ref.run_id} не существует "
            "(удалён или не запускался) без финального состояния"
        )
    else:
        detail = (
            f"прервано: run {primary.ref.run_id} завершён "
            f"{primary.conclusion} без финального состояния"
        )
    extra = len(dead) - 1
    if extra > 0:
        detail += f" (и ещё {extra} связанных run)"
    return detail


def reconcile_issue(
    api: Any,
    repo: str,
    issue: dict[str, Any],
    *,
    apply: bool,
    bot: str,
    now: datetime | None = None,
    quiet: float = DEFAULT_QUIET_MINUTES,
) -> dict[str, Any]:
    number = int(issue["number"])
    now = now or datetime.now(timezone.utc)
    labels = {
        str(item.get("name") if isinstance(item, dict) else item)
        for item in issue.get("labels") or []
    }
    result: dict[str, Any] = {"issue": number, "action": "skip", "detail": ""}

    if str(issue.get("state") or "open").lower() == "closed":
        result["detail"] = "закрытая issue с harness:active: снимаю active"
        if not apply:
            result["action"] = "dry-run"
            return result
        try:
            api.remove_label(repo, number, ACTIVE_LABEL)
        except (GitHubError, HarnessError) as exc:
            result.update(action="error", detail=f"remove active: {exc}")
            return result
        result["action"] = "reconciled"
        return result

    if DRY_RUN_LABEL in labels:
        result["detail"] = "harness:dry-run: A/B-парой управляет ab-batch"
        return result

    comments = api.issue_comments(repo, number)
    progress = load_progress(comments, bot)
    state = latest_state(comments, bot)
    lease = read_slot_lease(api, repo)
    refs = collect_run_refs(progress, state, lease, repo)
    statuses = [resolve_run(api, ref, core_repo=repo) for ref in refs]
    verdict = evaluate(statuses, now=now, quiet=quiet)
    result.update(action=verdict.action, detail=verdict.reason)
    if verdict.action != "reconcile" or verdict.primary is None:
        return result

    detail = outcome_detail(verdict.primary, verdict.dead)
    result["detail"] = detail
    if not apply:
        result["action"] = "dry-run"
        return result

    try:
        release_slot_lease(api, repo, number)
    except (GitHubError, HarnessError) as exc:
        log(f"issue #{number}: lease не освобождён ({exc})")
    for label in (ACTIVE_LABEL, *QUEUE_LABELS):
        try:
            api.remove_label(repo, number, label)
        except (GitHubError, HarnessError) as exc:
            log(f"issue #{number}: label {label} не снят ({exc})")
    api.add_labels(repo, number, [FAILED_LABEL])

    updates: dict[str, Any] = {}
    for stage, _label in PROGRESS_STAGES:
        item = progress.get(stage) or {}
        if isinstance(item, dict) and str(item.get("state") or "") == "running":
            updates[stage] = {"state": "failed", "detail": detail}
    agent = progress.get("agent") or {}
    if str(agent.get("state") or "") in {"running", "pending"}:
        updates["agent"] = {"state": "failed", "detail": detail}
    updates["done"] = {"state": "failed", "detail": detail}
    updates["run_ended_at"] = utcnow()
    upsert_progress(api, repo, number, **updates)
    result["action"] = "reconciled"
    return result


def reconcile_lease(
    api: Any,
    repo: str,
    *,
    apply: bool,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    lease = read_slot_lease(api, repo)
    if lease is None:
        return {"action": "noop", "detail": "lease отсутствует"}
    if not lease_is_live(
        lease, max_ttl_seconds=lease_ttl_seconds(api, repo), now=now
    ):
        reason = f"TTL истёк (at {lease.at}, ttl {lease.ttl_seconds}s)"
    else:
        run_id = holder_run_id(lease.holder)
        if run_id is None:
            return {
                "action": "noop",
                "detail": f"живой lease {lease.holder!r} без run id",
            }
        status = resolve_run(api, RunRef("lease", repo, run_id), core_repo=repo)
        if status.kind == "completed":
            reason = f"run {run_id} завершён {status.conclusion}"
        elif status.kind == "missing":
            reason = f"run {run_id} не существует"
        else:
            return {
                "action": "noop",
                "detail": f"живой lease: run {run_id} {status.detail}",
            }
    if not apply:
        return {"action": "dry-run", "detail": reason}
    api.delete_variable(repo, SLOT_LEASE_VAR)
    return {"action": "cleared", "detail": reason}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="писать изменения (по умолчанию dry-run)",
    )
    parser.add_argument("--repo", default=env("GITHUB_REPOSITORY"))
    parser.add_argument("--quiet-minutes", type=float, default=quiet_minutes())
    args = parser.parse_args(argv)

    repo = str(args.repo or "").strip()
    if not repo:
        print(
            "reconcile: --repo или GITHUB_REPOSITORY обязателен",
            file=sys.stderr,
        )
        return 2
    bot = env("HARNESS_BOT_LOGIN") or DEFAULT_BOT_LOGIN
    api = GitHub()
    now = datetime.now(timezone.utc)
    log(f"mode: {'apply' if args.apply else 'dry-run (no writes; pass --apply)'}, repo: {repo}")

    counts = {"reconciled": 0, "cleared": 0, "dry-run": 0, "noop": 0, "skip": 0, "error": 0}

    def count(action: str) -> None:
        counts[action if action in counts else "error"] += 1

    try:
        lease = reconcile_lease(api, repo, apply=args.apply, now=now)
    except (GitHubError, HarnessError) as exc:
        lease = {"action": "error", "detail": str(exc)[:300]}
    count(lease["action"])
    log(f"lease: {lease['action']} — {lease['detail']}")

    try:
        issues = api.list_issues(repo, labels=ACTIVE_LABEL, state="all")
    except (GitHubError, HarnessError) as exc:
        log(f"active issues не прочитать: {exc}")
        return 1

    for issue in issues:
        try:
            result = reconcile_issue(
                api,
                repo,
                issue,
                apply=args.apply,
                bot=bot,
                now=now,
                quiet=max(0.0, float(args.quiet_minutes)),
            )
        except Exception as exc:  # noqa: BLE001 — одна issue не роняет reconcile
            result = {
                "issue": int(issue.get("number") or 0),
                "action": "error",
                "detail": str(exc)[:300],
            }
        count(result["action"])
        log(f"issue #{result['issue']}: {result['action']} — {result['detail']}")

    log("summary: " + ", ".join(f"{key}={value}" for key, value in counts.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
