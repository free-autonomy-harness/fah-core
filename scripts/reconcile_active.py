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
   progress-комментария, state-комментария и slot lease (lease учитывается
   только для своей issue). Если хотя бы один run ещё жив (queued/in_progress)
   или живость доказать нельзя (running-этап без ссылки на run, недавний
   run_started_at/heartbeat, нечитаемый run) — no-op/skip. Если все связанные
   run'ы завершены или не существуют (и самый свежий завершился дольше
   quiet-периода назад) — reconcile: записать честный итог в progress,
   поставить ``harness:failed`` и только потом снять
   ``harness:active``/``task``/``continue``.
2. Очищает ``HARNESS_SLOT_LEASE``, если он истёк по TTL или ссылается на
   завершённый/несуществующий run. Живой lease не трогается, а перед
   удалением holder перечитывается (TOCTOU).
3. Закрытая issue с ``harness:active``: живой run не освобождается; у мёртвого
   снимаются active/task/continue и обновляется progress.
4. Ничего не переоткрывает, не закрывает, не диспатчит и не мержит.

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
    PROGRESS_MARKER,
    PROGRESS_STAGES,
    GitHub,
    GitHubError,
    HarnessError,
    env,
    latest_marked_comment,
    load_progress,
    parse_state_comment,
    render_progress,
    utcnow,
)
from scripts.slot_lease import (  # noqa: E402
    ACTIVE_LABEL,
    DEFAULT_ACTIVE_IDLE_MINUTES,
    SLOT_LEASE_VAR,
    active_idle_limit_minutes,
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
# Этапы, чей URL указывает на Actions run. Только для них «running без URL»
# означает, что живой run мог ещё не попасть в progress (PR#285 review).
RUN_STAGES = frozenset({"dispatch", "agent", "verify", "external"})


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


def unlinked_running_stages(
    progress: dict[str, Any], statuses: list["RunStatus"]
) -> list[str]:
    """Run-этапы в ``running`` без распознаваемой ссылки на run.

    Work/agent run появляется в progress не мгновенно после dispatch. Пока
    ссылки нет (и state-комментарий тоже не дал run для этого этапа), нельзя
    доказать, что run мёртв: такой этап считается unknown, а не основанием
    снимать ``harness:active``.
    """
    linked = {status.ref.stage for status in statuses}
    stages: list[str] = []
    for stage, _label in PROGRESS_STAGES:
        if stage not in RUN_STAGES or stage in linked:
            continue
        item = progress.get(stage) or {}
        if not isinstance(item, dict):
            continue
        if str(item.get("state") or "") != "running":
            continue
        if url_ref(stage, item.get("url")) is None:
            stages.append(stage)
    return stages


def newest_activity(progress: dict[str, Any]) -> datetime | None:
    """Самая свежая метка активности прогона в progress-комментарии.

    ``heartbeat_at`` обновляет ``health.heartbeat()`` каждые ~10 минут, пока
    этап «агент» показывает ``running``, поэтому в этом состоянии он
    доказывает жизнь комментария, а не run'а (инцидент #245). Вне running
    heartbeat остаётся полезным сигналом недавнего старта.
    """
    stamps = [parse_ts(progress.get("run_started_at"))]
    agent = progress.get("agent") or {}
    if str(agent.get("state") or "") != "running":
        stamps.append(parse_ts(progress.get("heartbeat_at")))
    parsed = [stamp for stamp in stamps if stamp is not None]
    return max(parsed) if parsed else None


def recent_activity(progress: dict[str, Any], *, now: datetime, idle: float) -> str:
    """Причина не трогать issue, если прогон стартовал недавно; иначе пусто."""
    newest = newest_activity(progress)
    if newest is None:
        return ""
    age = now - newest
    if age >= timedelta(minutes=idle):
        return ""
    minutes = int(max(0.0, age.total_seconds()) // 60)
    return f"последняя активность {minutes} мин назад — idle-лимит {idle:g} мин"


def collect_run_refs(
    progress: dict[str, Any],
    state: dict[str, Any] | None,
    lease: Any,
    core_repo: str,
    *,
    issue_number: int,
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
    if lease is not None and int(lease.issue) == int(issue_number):
        # Lease чужой issue не описывает этот прогон (PR#285 review).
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
    progress: dict[str, Any] | None = None,
    idle: float = DEFAULT_ACTIVE_IDLE_MINUTES,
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
    if progress is not None:
        # Живой run мог ещё не попасть в progress/state/lease: не снимаем
        # active, пока есть running-этап без ссылки или прогон стартовал
        # недавно (PR#285 review, MAJOR).
        unlinked = unlinked_running_stages(progress, statuses)
        if unlinked:
            return Verdict(
                "skip",
                f"этап {unlinked[0]} running без ссылки на run — живость неизвестна",
            )
        recent = recent_activity(progress, now=now, idle=idle)
        if recent:
            return Verdict("noop", recent)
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


def write_terminal_progress(
    api: Any,
    repo: str,
    number: int,
    bot: str,
    detail: str,
    *,
    create: bool = True,
) -> None:
    """Записать честный итог в progress-комментарий; ошибки пробрасываются.

    ``upsert_progress`` глушит ошибки (fail-soft для heartbeat), но reconcile
    обязан знать, записался ли итог, прежде чем снимать ``harness:active``.
    """
    comments = api.issue_comments(repo, number)
    progress = load_progress(comments, bot)
    for stage, _label in PROGRESS_STAGES:
        item = progress.get(stage) or {}
        if isinstance(item, dict) and str(item.get("state") or "") == "running":
            progress[stage] = {**item, "state": "failed", "detail": detail}
    agent = progress.get("agent") or {}
    if str(agent.get("state") or "") in {"running", "pending"}:
        progress["agent"] = {**agent, "state": "failed", "detail": detail}
    done = progress.get("done") or {}
    progress["done"] = {**done, "state": "failed", "detail": detail}
    progress["run_ended_at"] = utcnow()
    progress["heartbeat_at"] = utcnow()
    body = render_progress(progress)
    existing = latest_marked_comment(comments, PROGRESS_MARKER, bot)
    if existing is not None:
        api.update_comment(repo, int(existing["id"]), body)
    elif create:
        api.comment(repo, number, body)


def closed_issue_blocker(
    progress: dict[str, Any],
    statuses: list[RunStatus],
    *,
    now: datetime,
    idle: float,
) -> tuple[str, str] | None:
    """Почему закрытой issue нельзя снимать active; None — можно."""
    live = [status for status in statuses if status.kind == "live"]
    if live:
        return "noop", f"run {live[0].ref.run_id} ещё выполняется"
    unknown = [status for status in statuses if status.kind == "unknown"]
    if unknown:
        return "skip", f"run {unknown[0].ref.run_id} не удалось проверить: {unknown[0].detail}"
    unlinked = unlinked_running_stages(progress, statuses)
    if unlinked:
        return "skip", f"этап {unlinked[0]} running без ссылки на run"
    recent = recent_activity(progress, now=now, idle=idle)
    if recent:
        return "noop", recent
    return None


def reconcile_issue(
    api: Any,
    repo: str,
    issue: dict[str, Any],
    *,
    apply: bool,
    bot: str,
    now: datetime | None = None,
    quiet: float = DEFAULT_QUIET_MINUTES,
    idle: float = DEFAULT_ACTIVE_IDLE_MINUTES,
) -> dict[str, Any]:
    number = int(issue["number"])
    now = now or datetime.now(timezone.utc)
    labels = {
        str(item.get("name") if isinstance(item, dict) else item)
        for item in issue.get("labels") or []
    }
    result: dict[str, Any] = {"issue": number, "action": "skip", "detail": ""}

    comments = api.issue_comments(repo, number)
    progress = load_progress(comments, bot)
    state = latest_state(comments, bot)
    lease = read_slot_lease(api, repo)
    refs = collect_run_refs(
        progress, state, lease, repo, issue_number=number
    )
    statuses = [resolve_run(api, ref, core_repo=repo) for ref in refs]

    if str(issue.get("state") or "open").lower() == "closed":
        # Закрытая issue не должна держать слот живого run: сначала живость,
        # потом снятие active/task/continue и запись итога в progress.
        blocker = closed_issue_blocker(progress, statuses, now=now, idle=idle)
        if blocker is not None:
            action, reason = blocker
            result.update(
                action=action,
                detail=f"закрытая issue, active оставлен: {reason}",
            )
            return result
        detail = "issue закрыта: active снят, прогон завершён без финального состояния"
        if not apply:
            result.update(action="dry-run", detail=detail)
            return result
        try:
            write_terminal_progress(api, repo, number, bot, detail, create=False)
        except (GitHubError, HarnessError) as exc:
            result.update(
                action="error", detail=f"progress не записан, active оставлен: {exc}"
            )
            return result
        for label in (ACTIVE_LABEL, *QUEUE_LABELS):
            try:
                api.remove_label(repo, number, label)
            except (GitHubError, HarnessError) as exc:
                log(f"issue #{number}: label {label} не снят ({exc})")
        try:
            release_slot_lease(api, repo, number)
        except (GitHubError, HarnessError) as exc:
            log(f"issue #{number}: lease не освобождён ({exc})")
        result.update(action="reconciled", detail=detail)
        return result

    if DRY_RUN_LABEL in labels:
        result["detail"] = "harness:dry-run: A/B-парой управляет ab-batch"
        return result

    verdict = evaluate(
        statuses, now=now, quiet=quiet, progress=progress, idle=idle
    )
    result.update(action=verdict.action, detail=verdict.reason)
    if verdict.action != "reconcile" or verdict.primary is None:
        return result

    detail = outcome_detail(verdict.primary, verdict.dead)
    result["detail"] = detail
    if not apply:
        result["action"] = "dry-run"
        return result

    # Сначала финальное состояние, только потом снятие active: при сбое
    # записи active остаётся у issue, и следующий прогон повторит reconcile.
    try:
        write_terminal_progress(api, repo, number, bot, detail)
    except (GitHubError, HarnessError) as exc:
        result.update(
            action="error", detail=f"progress не записан, active оставлен: {exc}"
        )
        return result
    try:
        api.add_labels(repo, number, [FAILED_LABEL])
    except (GitHubError, HarnessError) as exc:
        result.update(
            action="error", detail=f"{FAILED_LABEL} не поставлен, active оставлен: {exc}"
        )
        return result
    for label in (ACTIVE_LABEL, *QUEUE_LABELS):
        try:
            api.remove_label(repo, number, label)
        except (GitHubError, HarnessError) as exc:
            log(f"issue #{number}: label {label} не снят ({exc})")
    try:
        release_slot_lease(api, repo, number)
    except (GitHubError, HarnessError) as exc:
        log(f"issue #{number}: lease не освобождён ({exc})")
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
    # TOCTOU: между проверкой и удалением lease мог перехватить другой holder.
    fresh = read_slot_lease(api, repo)
    if fresh is None or fresh.holder != lease.holder:
        current = fresh.holder if fresh is not None else "отсутствует"
        return {
            "action": "noop",
            "detail": f"lease изменился до удаления ({lease.holder!r} → {current!r})",
        }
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
        idle = active_idle_limit_minutes(api, repo)
    except (GitHubError, HarnessError) as exc:
        log(f"idle-лимит не прочитать ({exc}), использую default")
        idle = DEFAULT_ACTIVE_IDLE_MINUTES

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
                idle=idle,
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
