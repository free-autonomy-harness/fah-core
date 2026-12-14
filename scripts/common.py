#!/usr/bin/env python3
"""Общие помощники harness: GitHub API, git, манифесты target-репозиториев."""
from __future__ import annotations

import base64
import fnmatch
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parents[1]
TARGETS_DIR = ROOT / "targets"
DEFAULT_API = "https://api.github.com"
USER_AGENT = "free-autonomy-harness"

STATE_MARKER = "<!-- harness-state v1 -->"
DEFAULT_BOT_LOGIN = "free-autonomy-harness-bot[bot]"
# Sub-issues (дизайн docs/plan/SUBISSUES_DESIGN.md): один родительский issue
# на target — `founding_issue` из targets/<alias>.yml. Родитель — umbrella с
# лейблом harness:project (не dispatch'ится); дети помечаются в body маркером
# `Родитель: owner/repo#N` (его же ищет promote_subissues) и линкуются
# нативным sub_issues API. A/B-пары (ab_batch) к родителю не привязываются.
PROJECT_LABEL = "harness:project"
PARENT_MARK = "Родитель: "
AB_PAIR_MARK = "<!-- ab-pair:"
# A2/A4: итерации как концепция уходят — закрытие задачи решает тестирующий
# юзер (вердикт done) и саб-ишью. Остаточный счётчик держим только как
# ЗАПАСНОЙ предохранитель от зацикливания продолжений: превысил -> harness:blocked
# на разбор человеку, а не автозаброс задачи. Override через переменную.
_DEFAULT_MAX_ITERATIONS = 30
_MAX_ITERATIONS_WARNED = False


def max_iterations() -> int:
    """Лимит продолжений: env читается при обращении, битое значение не роняет импорт."""
    global _MAX_ITERATIONS_WARNED
    raw = os.environ.get("HARNESS_MAX_CONTINUES_PER_ISSUE")
    if raw is None or not str(raw).strip():
        return _DEFAULT_MAX_ITERATIONS
    try:
        return max(1, int(str(raw).strip()))
    except (TypeError, ValueError):
        if not _MAX_ITERATIONS_WARNED:
            _MAX_ITERATIONS_WARNED = True
            print(
                f"warning: invalid HARNESS_MAX_CONTINUES_PER_ISSUE={raw!r}, "
                f"using {_DEFAULT_MAX_ITERATIONS}",
                file=sys.stderr,
            )
        return _DEFAULT_MAX_ITERATIONS


def __getattr__(name: str) -> Any:
    # MAX_ITERATIONS остаётся атрибутом модуля для старых импортов
    # (`from scripts.common import MAX_ITERATIONS`), но парсится лениво:
    # битая env-переменная не должна ломать импорт common.
    if name == "MAX_ITERATIONS":
        return max_iterations()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _json_for_fence(data: Any) -> str:
    """JSON для ```json-блока: обратные кавычки экранируются в ``\\u0060``.

    ``` внутри строки (summary с примером кода) закрывал бы fence раньше
    времени: extract_marked_json брал обрезанный JSON и state/progress
    round-trip ломался. ``\\u0060`` — валидный JSON-escape, json.loads
    возвращает исходную строку.
    """
    return json.dumps(data, indent=2, ensure_ascii=False).replace("`", "\\u0060")


def extract_marked_json(body: str, marker: str) -> dict[str, Any] | None:
    """Строго вынуть JSON из fenced-блока сразу после нужного маркера.

    старый вариант брал первый `{` и последний `}` после маркера: если в
    комментарии оказывалось два маркера, JSON ломался и комментарий
    пропускался. Здесь берётся только блок, следующий за конкретным маркером.

    Разбор структурный (JSONDecoder.raw_decode), а не по первому ```:
    ``` внутри JSON-строки не должен обрезать блок.
    """
    if marker not in body:
        return None
    payload = body.split(marker, 1)[1]
    match = re.search(r"```json\s*", payload)
    if match:
        candidate = payload[match.end() :].lstrip()
        try:
            data, _ = json.JSONDecoder().raw_decode(candidate)
        except json.JSONDecodeError:
            # Старый/обрезанный блок: пробуем границу до последнего ```.
            end = candidate.rfind("```")
            if end < 0:
                return None
            try:
                data = json.loads(candidate[:end].strip())
            except json.JSONDecodeError:
                return None
    else:
        # Обратная совместимость со старыми комментариями без обёртки.
        start, end = payload.find("{"), payload.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(payload[start : end + 1])
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


def parse_state_comment(body: str) -> dict[str, Any] | None:
    """Достать JSON состояния из комментария бота, если маркер есть."""
    return extract_marked_json(body, STATE_MARKER)


def latest_marked_comment(
    comments: list[dict[str, Any]], marker: str, bot_login: str = ""
) -> dict[str, Any] | None:
    """Последний комментарий бота с заданным маркером.

    Единственная точка выбора комментария для PATCH: редактируем всегда
    самый свежий живой блок, а не первый попавшийся.
    """
    for comment in reversed(comments):
        author = str((comment.get("user") or {}).get("login") or "")
        if bot_login and author != bot_login:
            continue
        if marker in str(comment.get("body") or ""):
            return comment
    return None


def state_extra(body: str) -> str:
    """Текст ПОСЛЕ JSON-блока state (например, cost-отчёт notify).

    Комментарий state — общий канал: агент пишет план, notify дописывает
    cost-отчёт (P2.3), publish обновляет итог. Если перезаписывать тело
    целиком, чужой «хвост» (cost) стирается — поэтому он сохраняется.

    Живой баг: cost-отчёт был в комментарии сразу после notify, а следующий
    writer (publish) его затирал, и в issue стоимость прогона не была видна.
    """
    marker_at = body.find(STATE_MARKER)
    if marker_at < 0:
        return ""
    rest = body[marker_at + len(STATE_MARKER) :]
    open_at = rest.find("```json")
    if open_at >= 0:
        # Структурный конец JSON: ``` внутри строки (старый комментарий без
        # экранирования) не считается концом блока.
        candidate = rest[open_at + len("```json") :].lstrip()
        try:
            _, end = json.JSONDecoder().raw_decode(candidate)
        except json.JSONDecodeError:
            pass
        else:
            tail = candidate[end:]
            fence_at = tail.find("```")
            return (tail[fence_at + 3 :] if fence_at >= 0 else tail).strip()
    open_at = rest.find("```")
    if open_at < 0:
        return ""
    close_at = rest.find("```", open_at + 3)
    if close_at < 0:
        return ""
    return rest[close_at + 3 :].strip()


def state_comment(state: dict[str, Any]) -> str:
    """Читаемое состояние итерации + маркер с JSON для агента."""
    lines = ["## Harness: состояние итерации", ""]
    if state.get("iteration") is not None:
        lines.append(f"- Продолжение: **{state['iteration']}**")
    if state.get("finished") is not None:
        finished = "да ✅" if truthy(str(state.get("finished"))) else "нет — работа продолжается"
        lines.append(f"- Завершено: **{finished}**")
    sub = state.get("subagents")
    if isinstance(sub, dict):
        calls = sub.get("calls", 0)
        failed = sub.get("failed", 0)
        by_type = sub.get("by_type") or {}
        types = ", ".join(f"{k}={v}" for k, v in sorted(by_type.items())) if isinstance(by_type, dict) else ""
        lines.append(
            f"- Сабагентов за итерацию: **{calls}**"
            + (f" (неудачных: {failed})" if failed else "")
            + (f" — {types}" if types else "")
        )
    plan = state.get("plan")
    if isinstance(plan, list) and plan:
        lines += ["", "План:"] + [f"{i}. {step}" for i, step in enumerate(plan, 1)]
    for key, label in (("summary", "Сделано"), ("next", "Следующий шаг")):
        value = str(state.get(key) or "").strip()
        if value:
            lines.append(f"\n{label}: {value}")
    warnings = state.get("warnings")
    if isinstance(warnings, list) and warnings:
        lines += ["", "### Замечания к формату state (авто-починка)", ""] + [
            f"- {w}" for w in warnings
        ]
    if state.get("failures") is not None:
        try:
            failures = int(state.get("failures") or 0)
        except (TypeError, ValueError):
            failures = 0
        lines.append(f"- Ошибок подряд в этой задаче: **{failures}**")
    return (
        "\n".join(lines)
        + "\n\n"
        + STATE_MARKER
        + "\n```json\n"
        + _json_for_fence(state)
        + "\n```\n"
    )


PLAN_MAX_STEPS = 12
PLAN_STEP_LIMIT = 500
STATE_TEXT_LIMIT = 2000
_MARKDOWN_STEP = re.compile(r"^\s*(?:[-*+]\s+|\[(?: |x|X)\]\s*|\d+[.)]\s+)")


def _clean_step(value: str) -> str:
    """Убрать markdown-маркировку шага и схлопнуть переводы строк."""
    text = str(value or "")
    while True:
        stripped = _MARKDOWN_STEP.sub("", text)
        if stripped == text:
            break
        text = stripped
    return " ".join(text.split())


def normalize_state(
    raw: dict[str, Any], *, previous_iteration: int | None = None
) -> tuple[dict[str, Any], list[str]]:
    """Привести state агента к канонической форме; вернуть (state, warnings).

    Агент пишет harness-state.json как умеет: план одной строкой с
    markdown-нумерацией, iteration "2.0", finished "да". Без нормализации
    такой план молча пропадал из state-комментария (state_comment рисует
    только список) — «план ломано пишется». Нормализация происходит на
    стороне publish, до показа; все поправки видны в комментарии.

    ``previous_iteration`` — номер прошлой опубликованной итерации из
    state-комментария issue. Если он передан, счётчик принадлежит core:
    ``iteration = previous_iteration + 1``, а число, которое модель записала
    (или не записала) сама, больше не влияет на MAX_ITERATIONS.
    """
    warnings: list[str] = []
    state = dict(raw or {})

    raw_iteration = state.get("iteration")
    try:
        state["iteration"] = int(float(raw_iteration))
    except (TypeError, ValueError, OverflowError):
        if raw_iteration is not None:
            warnings.append(f"iteration {raw_iteration!r} не число — поле удалено")
        state.pop("iteration", None)

    if previous_iteration is not None:
        # Core-счётчик, а не самоотчёт модели: иначе iteration=1 в каждом
        # harness-state.json делает MAX_ITERATIONS недостижимым.
        state["iteration"] = int(previous_iteration) + 1

    raw_finished = state.get("finished")
    if isinstance(raw_finished, bool):
        pass
    else:
        text = str(raw_finished or "").strip().lower()
        if text in {"true", "yes", "да", "1", "on", "y"}:
            state["finished"] = True
        elif text in {"false", "no", "нет", "0", "off", "n", ""}:
            state["finished"] = False
        else:
            warnings.append(f"finished {raw_finished!r} не распознано — считаем незавершённым")
            state["finished"] = False

    raw_plan = state.get("plan")
    steps: list[str] = []
    if raw_plan is None:
        pass
    elif isinstance(raw_plan, str):
        steps = [_clean_step(line) for line in raw_plan.splitlines()]
        if len(steps) > 1 or steps and steps[0]:
            warnings.append("plan был строкой — разбит на шаги")
    elif isinstance(raw_plan, list):
        for item in raw_plan:
            if isinstance(item, dict):
                # Агент мог прислать шаги объектами: берём строковые значения.
                joined = "; ".join(
                    str(v) for v in item.values() if isinstance(v, str) and v.strip()
                )
                if joined:
                    warnings.append(f"шаг-объект приведён к строке: {joined[:60]}")
                steps.append(_clean_step(joined))
            else:
                steps.append(_clean_step(item))
    else:
        warnings.append(f"plan {type(raw_plan).__name__} не поддержан — поле удалено")
        steps = []
    steps = [step for step in steps if step]
    if len(steps) > PLAN_MAX_STEPS:
        warnings.append(
            f"шагов в плане {len(steps)} — оставлены первые {PLAN_MAX_STEPS}"
        )
        steps = steps[:PLAN_MAX_STEPS]
    trimmed = []
    for step in steps:
        if len(step) > PLAN_STEP_LIMIT:
            warnings.append(f"шаг длиннее {PLAN_STEP_LIMIT} символов — обрезан")
            step = step[:PLAN_STEP_LIMIT].rstrip() + "…"
        trimmed.append(step)
    state["plan"] = trimmed

    for key in ("summary", "next"):
        value = state.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            warnings.append(f"{key} приведён к строке из {type(value).__name__}")
            value = json.dumps(value, ensure_ascii=False)
        value = value.strip()
        if len(value) > STATE_TEXT_LIMIT:
            warnings.append(f"{key} длиннее {STATE_TEXT_LIMIT} символов — обрезан")
            value = value[:STATE_TEXT_LIMIT].rstrip() + "…"
        state[key] = value

    state["warnings"] = warnings
    return state, warnings


PROGRESS_MARKER = "<!-- harness-progress v1 -->"
PROGRESS_STAGES: list[tuple[str, str]] = [
    ("queued", "Issue в очереди"),
    ("dispatch", "Диспетчер → work/agent"),
    ("agent", "Агент и модель"),
    ("patch", "Патч и guard"),
    ("verify", "Проверки target"),
    ("pr", "Pull request"),
    ("external", "Внешняя проверка"),
    ("merge", "Merge"),
    ("deploy", "Деплой и live-smoke"),
    ("done", "Итог"),
]


def load_progress(comments: list[dict[str, Any]], bot_login: str) -> dict[str, Any]:
    """Достать последний progress-блок, написанный ботом."""
    comment = latest_marked_comment(comments, PROGRESS_MARKER, bot_login)
    if comment is None:
        return {}
    return extract_marked_json(str(comment.get("body") or ""), PROGRESS_MARKER) or {}


def render_progress(progress: dict[str, Any]) -> str:
    icons = {
        "done": "✅",
        "running": "🔄",
        "failed": "❌",
        "skipped": "⏭️",
        "pending": "⏳",
    }
    lines = ["## Harness: что происходит", ""]
    heartbeat_at = str(progress.get("heartbeat_at") or "")
    if heartbeat_at:
        lines += [f"_Обновлено: {heartbeat_at}_", ""]
    for key, label in PROGRESS_STAGES:
        item = progress.get(key) or {}
        state = str(item.get("state") or "pending")
        detail = str(item.get("detail") or "")
        url = str(item.get("url") or "")
        title = label
        if url:
            title = f"[{label}]({url})"
        suffix = f" — {detail}" if detail else ""
        lines.append(f"- {icons.get(state, '⏳')} **{title}**: {state}{suffix}")
    previous = progress.get("previous_run") or {}
    archived = [
        (key, label, previous.get(key) or {})
        for key, label in PROGRESS_STAGES
        if str((previous.get(key) or {}).get("state") or "pending") != "pending"
    ]
    if archived:
        lines += ["", "<details><summary>Предыдущий прогон (архив)</summary>", ""]
        for key, label, item in archived:
            state = str(item.get("state") or "pending")
            detail = truncate(str(item.get("detail") or ""), 120)
            url = str(item.get("url") or "")
            title = f"[{label}]({url})" if url else label
            lines.append(
                f"- {icons.get(state, '⏳')} **{title}**: {state}"
                + (f" — {detail}" if detail else "")
            )
        lines += ["", "</details>"]
    return (
        "\n".join(lines)
        + "\n\n"
        + PROGRESS_MARKER
        + "\n```json\n"
        + _json_for_fence(progress)
        + "\n```\n"
    )


def previous_run_snapshot(progress: dict[str, Any]) -> dict[str, Any]:
    """Резюме прошлого прогона — кладётся в тот же progress-комментарий."""
    stages = {key for key, _ in PROGRESS_STAGES}
    return {
        key: value
        for key, value in progress.items()
        if key in stages
        and isinstance(value, dict)
        and str(value.get("state") or "pending") != "pending"
    }


def normalize_progress_transitions(progress: dict[str, Any]) -> None:
    """Восстановить монотонность ранних этапов после любого heartbeat.

    Dispatch и work/agent обновляют один progress-комментарий независимо.
    Поэтому поздний queued-heartbeat не должен откатывать уже выполненный
    dispatch обратно в «ожидает свободный dispatch» (инцидент #180).
    """
    dispatch = progress.get("dispatch") or {}
    agent = progress.get("agent") or {}
    merge = progress.get("merge") or {}
    done = progress.get("done") or {}
    dispatch_done = str(dispatch.get("state") or "") == "done"
    agent_started = str(agent.get("state") or "") in {
        "running",
        "done",
        "failed",
        "skipped",
    }
    run_finished = (
        str(merge.get("state") or "") == "done"
        or str(done.get("state") or "") in {"done", "failed", "skipped", "give-up"}
    )
    if not dispatch_done and not agent_started and not run_finished:
        return
    queued = progress.setdefault("queued", {})
    # Чиним только конкретный зависший queued-heartbeat. Явные состояния
    # dry-run/failed/blocked/retry имеют собственный смысл и не наследуют
    # dispatch предыдущего прогона.
    stale_queue = (
        str(queued.get("state") or "") == "running"
        and str(queued.get("detail") or "") == "ожидает свободный dispatch"
    )
    if not stale_queue:
        return
    queued["state"] = "done"
    queued["detail"] = "dispatch выполнен, issue в работе"


# Ограниченные попытки read-modify-write для upsert_*: после конфликта
# (409/422) перечитываем комментарий и сливаем ещё раз, а не затираем.
UPSERT_ATTEMPTS = 3


def upsert_progress(api: GitHub, repo: str, issue: int, **updates: dict[str, Any]) -> None:
    """Обновить один комментарий-статус в issue (не создавать новый каждый раз)."""
    try:
        # Installation token не имеет права GET /user (403). Логин бота фиксирован.
        bot_login = env("HARNESS_BOT_LOGIN") or "free-autonomy-harness-bot[bot]"
        # Ссылки на Actions и PR подставляем автоматически, чтобы stages были кликабельными.
        server = env("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
        work_repo = env("WORK_RUN_REPO") or ""
        work_run = env("WORK_RUN_ID") or ""
        publish_run = env("PUBLISH_RUN_ID") or ""
        if "queued" in updates:
            updates["queued"].setdefault("url", f"{server}/{repo}/issues/{issue}")
        # core/dispatch его собственный run — ссылка на него видна сразу.
        if "dispatch" in updates and env("GITHUB_RUN_ID"):
            updates["dispatch"].setdefault(
                "url", f"{server}/{repo}/actions/runs/{env('GITHUB_RUN_ID')}"
            )
        if "agent" in updates and work_repo and work_run:
            updates["agent"].setdefault(
                "url", f"{server}/{work_repo}/actions/runs/{work_run}"
            )
        if "pr" in updates and env("PR_URL"):
            updates["pr"].setdefault("url", env("PR_URL"))
        if "external" in updates and env("VERIFY_RUN_URL"):
            updates["external"].setdefault("url", env("VERIFY_RUN_URL"))
        if "merge" in updates and env("PR_URL"):
            updates["merge"].setdefault("url", env("PR_URL"))
        if "verify" in updates and publish_run:
            updates["verify"].setdefault(
                "url", f"{server}/{repo}/actions/runs/{publish_run}"
            )
        def prepared(comments: list[dict[str, Any]]) -> dict[str, Any]:
            progress = load_progress(comments, bot_login)
            progress.update(updates)
            if "queued" not in updates and (
                {"dispatch", "agent", "merge", "done"} & set(updates)
            ):
                normalize_progress_transitions(progress)
            # Любой существенный переход оставляет видимый heartbeat. Health
            # обновляет тот же комментарий, поэтому оператор видит, что harness жив.
            progress["heartbeat_at"] = utcnow()
            return progress

        # Действие — изменение комментария: PATCH последнего живого блока,
        # POST только если его ещё нет. Иначе при нескольких старых блоках
        # core и work редактируют разные комментарии.
        # Read-modify-write: непосредственно перед PATCH перечитываем ленту и
        # сливаем по ключам с самым свежим блоком (другой writer мог успеть
        # обновить другие stages между нашим GET и PATCH).
        for attempt in range(1, UPSERT_ATTEMPTS + 1):
            comments = api.issue_comments(repo, issue)
            existing = latest_marked_comment(comments, PROGRESS_MARKER, bot_login)
            if existing is None:
                api.comment(repo, issue, render_progress(prepared(comments)))
                return
            fresh = api.issue_comments(repo, issue)
            latest = latest_marked_comment(fresh, PROGRESS_MARKER, bot_login)
            if latest is None:
                # Лента не увидела комментарий (eventual consistency) — не
                # теряем уже прочитанные stages, сливаем с первым чтением.
                fresh = comments
                latest = existing
            body = render_progress(prepared(fresh))
            try:
                api.update_comment(repo, int(latest["id"]), body)
                return
            except GitHubError as exc:
                if exc.status in (404, 410):
                    # Комментарий удалили между GET и PATCH — заводим заново.
                    api.comment(repo, issue, body)
                    return
                if exc.status in (409, 422) and attempt < UPSERT_ATTEMPTS:
                    continue
                raise
    except HarnessError as exc:
        print(f"[progress] cannot update issue: {exc}", file=sys.stderr)


SUMMARY_START = "<!-- harness-summary v1 -->"
SUMMARY_END = "<!-- /harness-summary -->"


def render_issue_summary(state: dict[str, Any]) -> str:
    """Короткий блок в теле issue: он виден сверху, в отличие от отредактированного комментария."""
    finished = "да ✅" if truthy(str(state.get("finished"))) else "нет — работа продолжается"
    lines = [
        SUMMARY_START,
        "## Harness: текущее состояние",
        f"- Продолжение: **{state.get('iteration', 1)}**",
        f"- Завершено: **{finished}**",
    ]
    sub = state.get("subagents")
    if isinstance(sub, dict):
        lines.append(f"- Сабагентов за итерацию: **{sub.get('calls', 0)}**")
    next_step = str(state.get("next") or "").strip()
    if next_step:
        lines.append(f"- Следующий шаг: {next_step[:300]}")
    plan = state.get("plan")
    if isinstance(plan, list) and plan:
        lines.append("- План: " + " | ".join(str(x)[:80] for x in plan[:7]))
    lines.append(SUMMARY_END)
    return "\n".join(lines)


def upsert_issue_summary(api: "GitHub", repo: str, issue: int, state: dict[str, Any]) -> None:
    """Вставить/обновить сводку в теле issue (только между нашими маркерами)."""
    try:
        current = str((api.get_issue(repo, issue) or {}).get("body") or "")
        block = render_issue_summary(state)
        start = current.find(SUMMARY_START)
        if start >= 0:
            end = current.find(SUMMARY_END, start)
            if end > start:
                body = current[:start] + block + current[end + len(SUMMARY_END) :]
            else:
                # Незакрытый блок — обрыв прошлого прогона между записью
                # маркеров: хвост после START это мусор сводки, а не задача.
                # Раньше сюда дописывался второй блок, и в теле навсегда
                # оставался висячий START (обнаружено ревью MiniMax,
                # 2026-12-07; читатели тела вырезают от START до конца).
                body = current[:start].rstrip() + "\n\n" + block + "\n"
        else:
            body = current.rstrip() + "\n\n" + block + "\n"
        api.update_issue(repo, issue, body=body)
    except HarnessError as exc:
        print(f"[summary] cannot update issue body: {exc}", file=sys.stderr)


def upsert_state(
    api: "GitHub",
    repo: str,
    issue: int,
    state: dict[str, Any],
    *,
    bot_login: str | None = None,
) -> str:
    """Опубликовать состояние в одном комментарии (PATCH), вернуть 'updated'/'created'.

    Используется и dispatch (заготовка состояния до прогона), и publish
    (реальный план из патча), и manual `core / state`. Все пишут в одно место.
    """
    bot = bot_login if bot_login is not None else (env("HARNESS_BOT_LOGIN") or DEFAULT_BOT_LOGIN)
    action = "created"
    # Read-modify-write с ограниченными попытками: перед PATCH перечитываем
    # комментарий и сливаем state по ключам (наши ключи побеждают, чужие поля
    # другого writer'а сохраняются). Fallback на POST — только когда
    # комментарий реально исчез (404/410), а не на любую ошибку API.
    for attempt in range(1, UPSERT_ATTEMPTS + 1):
        comments = api.issue_comments(repo, issue)
        existing = latest_marked_comment(comments, STATE_MARKER, bot)
        if existing is None:
            api.comment(repo, issue, state_comment(state))
            action = "created"
            break
        fresh = api.issue_comments(repo, issue)
        latest = latest_marked_comment(fresh, STATE_MARKER, bot)
        if latest is None:
            # Не создаём дубль на неполном чтении: PATCH по первому чтению
            # вернёт 404/410, если комментарий действительно удалён.
            latest = existing
        current = extract_marked_json(str(latest.get("body") or ""), STATE_MARKER) or {}
        merged = dict(current)
        merged.update(state)
        body = state_comment(merged)
        # Сохраняем «хвост» комментария (cost-отчёт notify и т.п.): общий
        # канал не должен терять то, что дописал другой участник конвейера.
        extra = state_extra(str(latest.get("body") or ""))
        if extra:
            body = body.rstrip() + "\n\n" + extra
        try:
            api.update_comment(repo, int(latest["id"]), body)
            action = "updated"
            break
        except GitHubError as exc:
            if exc.status in (404, 410):
                # Комментарий удалили между GET и PATCH: план не теряем.
                api.comment(repo, issue, body)
                action = "created"
                break
            if exc.status in (409, 422) and attempt < UPSERT_ATTEMPTS:
                continue
            raise
    # Комментарий редактируется на месте и не поднимается вверх ленты —
    # дублируем краткую сводку в тело issue, чтобы результат был виден сразу.
    upsert_issue_summary(api, repo, issue, state)
    return action


class HarnessError(RuntimeError):
    """Ошибка harness, которую можно показать в issue."""


class GitHubError(HarnessError):
    def __init__(self, status: int, body: str, url: str = "") -> None:
        self.status = status
        self.body = body
        self.url = url
        super().__init__(f"GitHub API {status} for {url}: {body[:800]}")


class CrossHostRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Редирект на ДРУГОЙ хост — без заголовка Authorization.

    GitHub отдаёт zip артефакта редиректом на pre-signed S3-URL. Заголовок
    `Authorization: Bearer <App-токен>` от api.github.com ломает подпись S3:
    storage отвечает 401 `InvalidAuthenticationInfo` («access token was
    missing or malformed») — живой баг 2026-12-12, run 48955727455: скачивание
    артефакта агента падало всегда, и ab-batch списывал это на «истёкший
    App-токен (TTL 1 ч)». На ТОМ ЖЕ хосте (переименование репо) токен
    оставляем — там редирект остаётся внутри GitHub API.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        method = req.get_method()
        if method not in ("GET", "HEAD"):
            # urllib по умолчанию превращает POST в GET (body теряется) на
            # 301/302/303, а PUT и вовсе отклоняет. Для мутации это опасно:
            # GET-ответ по новому URL вернулся бы вызывающему как «успех»
            # POST/PUT. Переотправляем тем же методом и с тем же body.
            new = urllib.request.Request(
                newurl,
                data=req.data,
                headers=dict(req.header_items()),
                origin_req_host=req.origin_req_host,
                unverifiable=True,
                method=method,
            )
            old_host = urllib.parse.urlsplit(req.full_url).netloc
            new_host = urllib.parse.urlsplit(newurl).netloc
            if new_host != old_host:
                new.remove_header("Authorization")
            return new
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        old_host = urllib.parse.urlsplit(req.full_url).netloc
        new_host = urllib.parse.urlsplit(newurl).netloc
        if new_host != old_host:
            new.headers.pop("Authorization", None)
            new.headers.pop("authorization", None)
        return new


# Один opener на процесс: снимает Authorization только на cross-host редирект.
_HTTP_OPENER = urllib.request.build_opener(CrossHostRedirectHandler())


class CommentPage(list):
    """Список комментариев + метаданные пагинации repo_issue_comments.

    Наследуем list, чтобы старые вызовы/тесты (просто список) не меняли
    контракт. `truncated` говорит, что предохранитель остановил обход раньше
    watermark; `oldest_id` — самый старый id в уже собранных страницах.
    """

    truncated: bool = False
    oldest_id: int | None = None


def _oldest_comment_id(items: Iterable[dict[str, Any]]) -> int | None:
    ids = [
        int(item["id"])
        for item in items
        if isinstance(item, dict) and isinstance(item.get("id"), int)
    ]
    return min(ids) if ids else None


class GitHub:
    """Минимальный клиент GitHub REST API на stdlib."""

    def __init__(self, token: str | None = None, api: str = DEFAULT_API) -> None:
        self.token = (token or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
        self.api = api.rstrip("/")
        self._labels_checked: set[tuple[str, str]] = set()

    # ------------------------------------------------------------------ HTTP
    def _request(
        self,
        method: str,
        path: str,
        data: Any = None,
        *,
        accept: str = "application/vnd.github+json",
        raw: bool = False,
        timeout: int = 60,
    ) -> tuple[Any, Any]:
        url = path if path.startswith("http") else self.api + path
        headers = {
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body = None
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with _HTTP_OPENER.open(req, timeout=timeout) as resp:
                payload = resp.read()
                resp_headers = dict(resp.headers.items())
                status = resp.status
        except urllib.error.HTTPError as exc:
            err = exc.read().decode("utf-8", "replace")
            raise GitHubError(exc.code, err, url) from exc
        except urllib.error.URLError as exc:
            raise HarnessError(f"network error for {url}: {exc.reason}") from exc

        if raw:
            return payload, resp_headers
        if not payload:
            return None, resp_headers
        try:
            return json.loads(payload), resp_headers
        except json.JSONDecodeError as exc:
            raise HarnessError(f"invalid JSON from {url}: {payload[:300]!r}") from exc

    def request(self, method: str, path: str, data: Any = None, **kwargs: Any) -> Any:
        payload, _ = self._request(method, path, data, **kwargs)
        return payload

    def get(self, path: str, **kwargs: Any) -> Any:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, data: Any = None, **kwargs: Any) -> Any:
        return self.request("POST", path, data, **kwargs)

    def patch(self, path: str, data: Any = None, **kwargs: Any) -> Any:
        return self.request("PATCH", path, data, **kwargs)

    def put(self, path: str, data: Any = None, **kwargs: Any) -> Any:
        return self.request("PUT", path, data, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> Any:
        return self.request("DELETE", path, **kwargs)

    # ------------------------------------------------------------------ repos
    def get_repo(self, repo: str) -> dict[str, Any]:
        return self.get(f"/repos/{repo}")

    def default_branch(self, repo: str) -> str:
        return self.get_repo(repo).get("default_branch", "main")

    def branch_sha(self, repo: str, branch: str) -> str:
        # safe='/': имена веток содержат слэши (harness/<task>, fix/<x>) —
        # %2F в пути GitHub не резолвит и отдаёт 404 на существующую ветку.
        quoted = urllib.parse.quote(branch, safe="/")
        try:
            ref = self.get(f"/repos/{repo}/git/ref/heads/{quoted}")
            return ref["object"]["sha"]
        except GitHubError as exc:
            if exc.status != 404:
                raise
            data = self.get(f"/repos/{repo}/branches/{quoted}")
            return data["commit"]["sha"]

    # ----------------------------------------------------------------- issues
    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        """GraphQL для данных, которые REST list может не отдавать сразу."""
        base = self.api.rstrip("/")
        if base.endswith("/api/v3"):
            url = base[: -len("/api/v3")] + "/api/graphql"
        else:
            url = base + "/graphql"
        payload = self.request(
            "POST", url, {"query": query, "variables": variables or {}}
        ) or {}
        if payload.get("errors"):
            raise HarnessError(f"GraphQL error: {payload['errors']}")
        return payload.get("data") or {}

    def _graphql_issues(
        self,
        repo: str,
        *,
        labels: list[str],
        states: list[str],
        limit: int,
    ) -> list[dict[str, Any]]:
        owner, name = repo.split("/", 1)
        query = """
        query($owner:String!, $name:String!, $labels:[String!], $states:[IssueState!], $first:Int!) {
          repository(owner:$owner, name:$name) {
            issues(first:$first, states:$states, labels:$labels,
                   orderBy:{field:CREATED_AT, direction:ASC}) {
              nodes {
                number title body state createdAt updatedAt url authorAssociation
                author { login }
                labels(first:100) { nodes { name } }
              }
            }
          }
        }
        """
        data = self.graphql(
            query,
            {
                "owner": owner,
                "name": name,
                "labels": labels or None,
                "states": states,
                "first": max(1, min(limit, 100)),
            },
        )
        nodes = (((data.get("repository") or {}).get("issues") or {}).get("nodes")) or []
        out: list[dict[str, Any]] = []
        for node in nodes:
            if not isinstance(node, dict) or node.get("number") is None:
                continue
            out.append(
                {
                    "number": int(node["number"]),
                    "title": node.get("title") or "",
                    # body нужен: по нему определяется принадлежность к A/B-паре
                    # (маркер <!-- ab-pair:pairN -->). Без него issue, пришедший
                    # только из GraphQL-ветки, выглядел бы «обычной» задачей —
                    # и daily мог бы отдать A/B-пару в общую очередь.
                    "body": node.get("body") or "",
                    "state": str(node.get("state") or "").lower(),
                    "created_at": node.get("createdAt") or "",
                    "updated_at": node.get("updatedAt") or "",
                    "html_url": node.get("url") or "",
                    "author_association": node.get("authorAssociation") or "",
                    "user": {"login": (node.get("author") or {}).get("login") or ""},
                    "labels": [
                        {"name": item.get("name")}
                        for item in ((node.get("labels") or {}).get("nodes") or [])
                        if isinstance(item, dict) and item.get("name")
                    ],
                }
            )
        return out

    def list_issues(
        self,
        repo: str,
        *,
        labels: str | Iterable[str] | None = None,
        state: str = "open",
        sort: str = "created",
        direction: str = "asc",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        # Принимаем список меток как удобство вызывающего: раньше list уходил
        # в query строкой repr(['a']) — GitHub не находил такой метки и молча
        # отдавал пустой список (живой баг daily workflow, 2026-12-08).
        # Для GraphQL держим именно список: `labels:[String!]` не понимает
        # склеенную через запятую строку (это формат REST-query).
        if labels is None:
            label_list: list[str] = []
        elif isinstance(labels, str):
            label_list = [part.strip() for part in labels.split(",") if part.strip()]
        else:
            label_list = [str(item).strip() for item in labels if str(item).strip()]
        query = {"state": state, "sort": sort, "direction": direction, "per_page": "100"}
        if label_list:
            query["labels"] = ",".join(label_list)
        out: list[dict[str, Any]] = []
        page = 1
        while len(out) < limit:
            query["page"] = str(page)
            path = f"/repos/{repo}/issues?{urllib.parse.urlencode(query)}"
            raw = self.get(path) or []
            batch = [x for x in raw if "pull_request" not in x]
            out.extend(batch)
            if len(raw) < 100:
                break
            page += 1

        # REST list issues иногда не отдаёт только что созданные issue (при
        # миграции репозитория на новый backend индекс отстаёт). GraphQL видит
        # их сразу; добираем недостающие по номеру, чтобы dispatch не терял
        # очередь. Ошибка GraphQL не должна ронять REST-путь.
        # Фолбэк нужен только при недоборе: если REST уже отдал limit,
        # лишний GraphQL-запрос ничего не добавляет.
        if len(out) < limit:
            try:
                states = {
                    "open": ["OPEN"],
                    "closed": ["CLOSED"],
                    "all": ["OPEN", "CLOSED"],
                }.get(state, ["OPEN"])
                extra = self._graphql_issues(
                    repo,
                    labels=label_list,
                    states=states,
                    limit=limit,
                )
            except (HarnessError, GitHubError, KeyError, ValueError):
                extra = []
        else:
            extra = []
        seen = {int(item["number"]) for item in out if item.get("number") is not None}
        merged = out + [item for item in extra if int(item["number"]) not in seen]
        if sort == "created":
            reverse = direction == "desc"
            merged.sort(
                key=lambda item: (str(item.get("created_at") or ""), int(item["number"])),
                reverse=reverse,
            )
        return merged[:limit]

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return self.get(f"/repos/{repo}/issues/{number}")

    def create_issue(
        self,
        repo: str,
        title: str,
        body: str,
        labels: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        """Новое issue: POST /repos/{repo}/issues.

        Метки должен заранее создать вызывающий (ensure_label): GitHub
        отклоняет создание issue с несуществующей меткой.
        """
        payload: dict[str, Any] = {"title": title, "body": body}
        names = [name for name in (labels or []) if name]
        if names:
            payload["labels"] = names
        return self.post(f"/repos/{repo}/issues", payload) or {}

    def update_issue(self, repo: str, number: int, **fields: Any) -> dict[str, Any]:
        return self.patch(f"/repos/{repo}/issues/{number}", fields)

    def close_issue(self, repo: str, number: int) -> dict[str, Any]:
        return self.update_issue(repo, number, state="closed", state_reason="completed")

    # ------------------------------------------------------------------ A4
    def list_sub_issues(self, repo: str, number: int) -> list[dict[str, Any]]:
        """Дочерние саб-ишью: GET /repos/{repo}/issues/{number}/sub_issues.

        Поверхность совпадает с scripts.subissues.GitHub, поэтому
        sync_parent_closure принимает любой из двух клиентов.
        """
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            result = self.get(
                f"/repos/{repo}/issues/{number}/sub_issues?per_page=100&page={page}"
            )
            if not isinstance(result, list):
                break
            out.extend(item for item in result if isinstance(item, dict))
            if len(result) < 100:
                break
            page += 1
        return out

    def add_sub_issue(self, repo: str, parent_number: int, child_issue_id: int) -> Any:
        """Привязать саб-ишью к родителю: POST /repos/{repo}/issues/{n}/sub_issues.

        child_issue_id — внутренний id дочернего issue (поле "id" из ответа
        API), а НЕ его номер: с номером GitHub отвечает 422.
        """
        return self.post(
            f"/repos/{repo}/issues/{parent_number}/sub_issues",
            {"sub_issue_id": int(child_issue_id)},
        )

    def reopen_issue(self, repo: str, number: int) -> Any:
        """Переоткрыть issue: PATCH /repos/{repo}/issues/{number} (state=open).

        Нужно суб-ишью-хелперам (ensure_parent_alive): поверхность общего
        клиента покрывает их сигнатуры, как и list_sub_issues выше.
        """
        return self.update_issue(repo, number, state="open")

    @staticmethod
    def get_issue_state(issue: dict[str, Any] | None) -> str:
        """Нормализованное состояние issue ('open'/'closed') из тела ответа API."""
        return str((issue or {}).get("state") or "").strip().lower()

    def comment(self, repo: str, number: int, body: str) -> dict[str, Any]:
        return self.post(f"/repos/{repo}/issues/{number}/comments", {"body": body})

    def update_comment(self, repo: str, comment_id: int, body: str) -> dict[str, Any]:
        return self.patch(f"/repos/{repo}/issues/comments/{comment_id}", {"body": body})

    def delete_comment(self, repo: str, comment_id: int) -> None:
        self.delete(f"/repos/{repo}/issues/comments/{comment_id}")

    def issue_comments(self, repo: str, number: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            batch = self.get(
                f"/repos/{repo}/issues/{number}/comments?per_page=100&page={page}"
            ) or []
            out.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return out

    def repo_issue_comments(
        self,
        repo: str,
        *,
        sort: str = "created",
        direction: str = "desc",
        max_pages: int = 3,
        stop_at_id: int | None = None,
        safety_max_pages: int = 20,
    ) -> "CommentPage":
        """Свежие комментарии по ВСЕМУ репо (GET /repos/{repo}/issues/comments).

        Нужен dispatch-rescue: потерянные `/harness …`-команды могут лежать в
        любом issue, постраничный обход всех ишью слишком дорог, а один
        repo-список с sort=created даёт их за 1-2 запроса. В каждом элементе
        есть id, issue_url, body, author_association и user — этого хватает,
        чтобы разобрать команду; полный issue при применении читается отдельно.

        Без `stop_at_id` — прежнее поведение: не больше `max_pages` страниц
        (по умолчанию 3), чтобы не раздувать API на bootstrap-скане.

        С `stop_at_id` (watermark rescue-скана) листаем страницы сверху вниз,
        пока не дойдём до страницы, где самый старый комментарий уже
        `<= stop_at_id`; эту страницу дочитываем целиком и останавливаемся.
        Предохранитель — `safety_max_pages` (по умолчанию 20). Если cap
        упёрся раньше watermark, возвращаем `CommentPage.truncated = True`:
        вызывающий не должен двигать watermark мимо непрочитанного разрыва.
        """
        out: "CommentPage" = CommentPage()
        if stop_at_id is not None and int(stop_at_id) > 0 and (
            sort != "created" or direction != "desc"
        ):
            # Watermark-обход листает сверху вниз и останавливается по самому
            # старому id страницы. При sort=updated (или direction=asc) id и
            # порядок не монотонны: можно остановиться выше watermark и
            # потерять непрочитанные команды. Лучше честная ошибка.
            raise HarnessError(
                "repo_issue_comments: stop_at_id requires sort=created and "
                f"direction=desc (got sort={sort!r}, direction={direction!r})"
            )
        if stop_at_id is None or int(stop_at_id) <= 0:
            for page in range(1, max(1, max_pages) + 1):
                batch = self.get(
                    f"/repos/{repo}/issues/comments"
                    f"?per_page=100&page={page}&sort={sort}&direction={direction}"
                ) or []
                out.extend(item for item in batch if isinstance(item, dict))
                if len(batch) < 100:
                    break
            out.oldest_id = _oldest_comment_id(out)
            return out

        stop = int(stop_at_id)
        reached = False
        for page in range(1, max(1, safety_max_pages) + 1):
            batch = self.get(
                f"/repos/{repo}/issues/comments"
                f"?per_page=100&page={page}&sort={sort}&direction={direction}"
            ) or []
            out.extend(item for item in batch if isinstance(item, dict))
            if not batch:
                reached = True
                break
            oldest = _oldest_comment_id(batch)
            if oldest is not None and oldest <= stop:
                # Страница уже дочитана целиком — всё новее watermark собрано.
                reached = True
                break
            if len(batch) < 100:
                # История закончилась: ниже watermark ничего нет.
                reached = True
                break
        out.oldest_id = _oldest_comment_id(out)
        out.truncated = not reached
        if out.truncated:
            print(
                "warning: repo_issue_comments упёрся в safety cap "
                f"{max(1, safety_max_pages)} страниц, watermark {stop} не достигнут "
                "— watermark не двигаем, чтобы не потерять команды",
                file=sys.stderr,
            )
        return out

    def ensure_label(self, repo: str, name: str, color: str = "ededed", description: str = "") -> None:
        key = (repo, name)
        if key in self._labels_checked:
            return
        quoted = urllib.parse.quote(name, safe="")
        try:
            self.get(f"/repos/{repo}/labels/{quoted}")
        except GitHubError as exc:
            if exc.status != 404:
                raise
            try:
                self.post(
                    f"/repos/{repo}/labels",
                    {"name": name, "color": color, "description": description[:100]},
                )
            except GitHubError as create_exc:
                if create_exc.status != 422:
                    raise
                # 422 = метка уже есть (гонка) ИЛИ невалидные name/color.
                # Повторный GET отличает одно от другого: молча продолжать
                # нельзя, иначе add_labels упадёт позже и непонятно почему.
                try:
                    self.get(f"/repos/{repo}/labels/{quoted}")
                except GitHubError as verify_exc:
                    raise HarnessError(
                        f"cannot create label {name!r} in {repo}: "
                        f"{create_exc.body[:300]}"
                    ) from verify_exc
        self._labels_checked.add(key)

    def add_labels(self, repo: str, number: int, names: Iterable[str]) -> Any:
        names = [n for n in names if n]
        for name in names:
            self.ensure_label(repo, name)
        if not names:
            return None
        return self.post(f"/repos/{repo}/issues/{number}/labels", {"labels": names})

    def remove_label(self, repo: str, number: int, name: str) -> None:
        quoted = urllib.parse.quote(name, safe="")
        removed = False
        try:
            self.delete(f"/repos/{repo}/issues/{number}/labels/{quoted}")
            removed = True
        except GitHubError as exc:
            if exc.status == 404:
                removed = True
            elif exc.status < 500:
                raise
        if not removed:
            # GitHub отдаёт 500 на DELETE метки с ':' (живой факт 2026-12-10:
            # `harness:failed` в issue #51 — падал весь dispatch comment-команд).
            # Удаляем через PATCH списка меток: тот же результат без битого
            # endpoint'а. Гонка с параллельным добавлением метки теоретически
            # возможна, но короче, чем оставлять команду невыполненной.
            issue = self.get_issue(repo, number)
            labels = [
                label["name"]
                for label in issue.get("labels") or []
                if isinstance(label, dict) and label.get("name") != name
            ]
            self.update_issue(repo, number, labels=labels)
            removed = True
        if removed and name == "harness:active":
            # Снятие active освобождает slot lease — fail/watchdog/complete/
            # publish/notify сходятся сюда. Ошибка lease не должна ломать
            # удаление метки: мёртвого владельца всё равно снимет TTL.
            try:
                from scripts.slot_lease import release_slot_lease

                release_slot_lease(self, repo, number)
            except Exception as exc:  # noqa: BLE001 — TTL освободит lease позже
                print(
                    f"warning: cannot release slot lease for {repo}#{number}: {exc}",
                    file=sys.stderr,
                )

    # ----------------------------------------------------------------- actions
    def dispatch_workflow(self, repo: str, workflow: str, ref: str, inputs: dict[str, Any]) -> None:
        # workflow_dispatch inputs типизируются строкой: str(True) == "True",
        # а boolean input в GitHub ожидает "true"/"false" (иначе 422 или
        # молчаливое false).
        payload = {
            "ref": ref,
            "inputs": {
                k: ("true" if v else "false") if isinstance(v, bool) else str(v)
                for k, v in inputs.items()
            },
        }
        self.post(
            f"/repos/{repo}/actions/workflows/{urllib.parse.quote(workflow, safe='')}/dispatches",
            payload,
        )

    def get_workflow_run(self, repo: str, run_id: int | str) -> dict[str, Any]:
        return self.get(f"/repos/{repo}/actions/runs/{run_id}")

    def list_run_artifacts(self, repo: str, run_id: int | str) -> list[dict[str, Any]]:
        data = self.get(f"/repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100") or {}
        return data.get("artifacts", [])

    def find_artifact(self, repo: str, run_id: int | str, name: str) -> dict[str, Any] | None:
        for artifact in self.list_run_artifacts(repo, run_id):
            if artifact.get("name") == name and not artifact.get("expired"):
                return artifact
        return None

    def download_artifact(self, repo: str, artifact_id: int, dest: Path) -> Path:
        payload, _ = self._request(
            "GET",
            f"/repos/{repo}/actions/artifacts/{artifact_id}/zip",
            raw=True,
            timeout=120,
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
        return dest

    def download_artifact_named(self, repo: str, run_id: int | str, name: str, dest_dir: Path) -> Path:
        artifact = self.find_artifact(repo, run_id, name)
        if not artifact:
            raise HarnessError(f"artifact {name!r} not found in {repo} run {run_id}")
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        # mkstemp: имя артефакта/run_id не участвуют в пути (иначе имя с '/' или
        # '..' увело бы zip-файл за пределы dest_dir).
        fd, tmp_name = tempfile.mkstemp(prefix="harness-artifact-", suffix=".zip")
        os.close(fd)
        zip_path = Path(tmp_name)
        try:
            self.download_artifact(repo, int(artifact["id"]), zip_path)
            root = dest_dir.resolve()
            with zipfile.ZipFile(zip_path) as zf:
                for member in zf.infolist():
                    target = (root / member.filename).resolve()
                    # Защита от zip-slip: член архива не может выйти из dest_dir
                    # (../evil, абсолютный путь, symlink-цепочка).
                    if target != root and root not in target.parents:
                        raise HarnessError(
                            f"unsafe path in artifact {name!r}: {member.filename!r}"
                        )
                    zf.extract(member, root)
        finally:
            zip_path.unlink(missing_ok=True)
        return dest_dir

    # ------------------------------------------------------------------- pulls
    def create_pull(self, repo: str, title: str, head: str, base: str, body: str) -> dict[str, Any]:
        return self.post(
            f"/repos/{repo}/pulls",
            {"title": title, "head": head, "base": base, "body": body, "draft": False},
        )

    def get_pull(self, repo: str, number: int) -> dict[str, Any]:
        return self.get(f"/repos/{repo}/pulls/{number}")

    def list_pulls(
        self,
        repo: str,
        *,
        state: str = "open",
        head: str | None = None,
        base: str | None = None,
    ) -> list[dict[str, Any]]:
        params = {"state": state, "per_page": 100}
        if head:
            params["head"] = head
        if base:
            params["base"] = base
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            params["page"] = str(page)
            batch = self.get(f"/repos/{repo}/pulls?{urllib.parse.urlencode(params)}") or []
            out.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return out

    def update_pull(self, repo: str, number: int, **fields: Any) -> dict[str, Any]:
        return self.patch(f"/repos/{repo}/pulls/{number}", fields)

    def merge_pull(
        self,
        repo: str,
        number: int,
        sha: str,
        *,
        method: str = "squash",
        title: str | None = None,
        message: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"merge_method": method, "sha": sha}
        if title:
            payload["commit_title"] = title
        if message:
            payload["commit_message"] = message
        return self.put(f"/repos/{repo}/pulls/{number}/merge", payload)

    def delete_branch(self, repo: str, branch: str) -> None:
        try:
            self.delete(f"/repos/{repo}/git/refs/heads/{urllib.parse.quote(branch, safe='/')}")
        except GitHubError as exc:
            if exc.status not in (404, 422):
                raise

    # ---------------------------------------------------------------- statuses
    def create_status(
        self,
        repo: str,
        sha: str,
        context: str,
        state: str,
        description: str = "",
        target_url: str | None = None,
    ) -> dict[str, Any]:
        payload = {"context": context, "state": state, "description": description[:140]}
        if target_url:
            payload["target_url"] = target_url
        return self.post(f"/repos/{repo}/statuses/{sha}", payload)

    def combined_status(self, repo: str, ref: str) -> dict[str, Any]:
        try:
            return self.get(f"/repos/{repo}/commits/{ref}/status")
        except GitHubError as exc:
            if exc.status == 404:
                return {}
            raise

    def list_statuses(self, repo: str, ref: str) -> list[dict[str, Any]]:
        """GET /commits/{ref}/statuses — единственная форма с creator.

        В combined-форме GET /commits/{ref}/status элементы statuses[]
        creator НЕ содержат (drycheck #233), поэтому creator-гейты по ней
        работать не могут. Этот endpoint сам привязан к ref (SHA из пути),
        а каждый статус несёт creator.login.
        """
        try:
            data = self.get(f"/repos/{repo}/commits/{ref}/statuses?per_page=100")
        except GitHubError as exc:
            if exc.status == 404:
                return []
            raise
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            items = data.get("statuses") or []
            if isinstance(items, list):
                return [item for item in items if isinstance(item, dict)]
        return []

    def check_runs(self, repo: str, ref: str) -> list[dict[str, Any]]:
        """Все check-runs коммита: страницы до короткой, а не только первая 100.

        Один per_page=100 отдавал максимум 100 чеков: если падающий чек лежал
        на второй странице, merge-гейт видел только зелёные и пропускал
        сломанный SHA (ложный зелёный).
        """
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            try:
                data = self.get(
                    f"/repos/{repo}/commits/{ref}/check-runs"
                    f"?per_page=100&page={page}"
                )
            except GitHubError as exc:
                if exc.status == 404:
                    return out
                raise
            batch = (data or {}).get("check_runs") or []
            out.extend(item for item in batch if isinstance(item, dict))
            total = (data or {}).get("total_count")
            if len(batch) < 100 or (isinstance(total, int) and len(out) >= total):
                break
            page += 1
        return out

    # --------------------------------------------------------------- variables
    def get_variable(self, repo: str, name: str) -> str | None:
        try:
            data = self.get(f"/repos/{repo}/actions/variables/{urllib.parse.quote(name, safe='')}")
            if not isinstance(data, dict):
                raise HarnessError(
                    f"unexpected response for variable {name} in {repo}: {data!r}"
                )
            return data.get("value")
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise

    def set_variable(self, repo: str, name: str, value: str) -> None:
        payload = {"name": name, "value": value}
        try:
            self.patch(f"/repos/{repo}/actions/variables/{urllib.parse.quote(name, safe='')}", payload)
        except GitHubError as exc:
            if exc.status != 404:
                raise
            self.post(f"/repos/{repo}/actions/variables", payload)

    def delete_variable(self, repo: str, name: str) -> None:
        try:
            self.delete(f"/repos/{repo}/actions/variables/{urllib.parse.quote(name, safe='')}")
        except GitHubError as exc:
            if exc.status != 404:
                raise


# --------------------------------------------------------------------- helpers
def env(name: str, default: str | None = None, *, required: bool = False) -> str:
    value = os.environ.get(name, default)
    if required and not value:
        raise HarnessError(f"required environment variable {name} is not set")
    return value or ""


def truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def redact_secrets(text: str) -> str:
    """Вырезать значения секретов перед публикацией в issue/PR (всё публично)."""
    out = text
    seen: set[str] = set()
    for name, value in os.environ.items():
        upper = name.upper()
        if not (
            upper.endswith(("_TOKEN", "_KEY", "_SECRET", "_PRIVATE_KEY"))
            or upper in {"GH_TOKEN", "GITHUB_TOKEN", "APP_PRIVATE_KEY"}
        ):
            continue
        if not value or len(value) < 8 or value in seen:
            continue
        seen.add(value)
        out = out.replace(value, "***")
    return out


# Высоконадёжные паттерны секретов — env-независимые: покрывают токены,
# которых нет в os.environ (приехали в черновике урока из чужих логов).
SECRET_VALUE_RES = [
    re.compile(r"nvapi-[A-Za-z0-9_-]{20,}"),
    # Все GitHub token-префиксы: ghp (classic), ghs/gho/ghu/ghr (server,
    # oauth, user, refresh) и fine-grained github_pat_.
    re.compile(r"gh[psour]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    # Полный приватный ключ BEGIN..END редится целиком (маркер ниже остаётся
    # для обрезанного/одинокого BEGIN без END).
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
        re.DOTALL,
    ),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]


def contains_secret_value(text: str) -> bool:
    return any(rx.search(text) for rx in SECRET_VALUE_RES)


def redact_secret_values(text: str) -> str:
    out = text
    for rx in SECRET_VALUE_RES:
        out = rx.sub("***", out)
    return out


def redact_obj(obj: Any) -> Any:
    """Рекурсивно отредатить все строки в произвольной структуре."""
    if isinstance(obj, str):
        return redact_secret_values(redact_secrets(obj))
    if isinstance(obj, list):
        return [redact_obj(item) for item in obj]
    if isinstance(obj, dict):
        return {key: redact_obj(value) for key, value in obj.items()}
    return obj


def issue_labels(issue: dict[str, Any]) -> list[str]:
    return [x["name"] if isinstance(x, dict) else str(x) for x in issue.get("labels", [])]


def target_alias(labels: Iterable[str]) -> str | None:
    for label in labels:
        if label.startswith("target:"):
            return label.split(":", 1)[1]
    return None


def target_variable_name(alias: str) -> str:
    """Имя repo variable-моста: `HARNESS_TARGET_<ALIAS>` (дефисы → подчёркивания)."""
    normalized = re.sub(r"[^A-Za-z0-9]+", "_", str(alias)).strip("_").upper()
    return f"HARNESS_TARGET_{normalized}"


# Известные ключи target-манифеста. Опечатка в имени (require_native_c i т.п.)
# раньше молча игнорировалась и target ехал на дефолтах; теперь предупреждаем.
TARGET_MANIFEST_KEYS = {
    "alias",
    "repo",
    "branch",
    "enabled",
    "founding_issue",
    "live_url",
    "auto_labels",
    "allow_guard_paths",
    "require_native_ci",
    "require_external_verify",
    "profile",
    "profiles",
    "profile_options",
    "mode",
    "deployment",
    "verify",
    "kernel_paths",
}


def load_target(
    alias: str, *, bridge: Callable[[str], str | None] | None = None
) -> dict[str, Any]:
    """Манифест target'а: файл `targets/<alias>.yml` или bridge-переменная.

    `bridge` — необязательный getter repo variable (callable: имя переменной →
    JSON-строка манифеста или None). Он вызывается ТОЛЬКО когда YAML-файла
    нет, поэтому офлайн-вызовы без bridge не ходят в сеть. Файл приоритетнее
    переменной: мост — временный, пока PR `target-register` не смержен.
    Невалидный JSON или пустая переменная — HarnessError.
    """
    if not re.fullmatch(r"[a-z0-9_-]+", str(alias)):
        raise HarnessError(f"invalid target alias {alias!r}")
    path = TARGETS_DIR / f"{alias}.yml"
    if path.exists():
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover
            raise HarnessError("PyYAML is required (pip install -r requirements.txt)") from exc
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    elif bridge is not None:
        name = target_variable_name(alias)
        raw = bridge(name)
        if not raw:
            raise HarnessError(
                f"unknown target {alias!r}: {path} not found and repo variable "
                f"{name} is empty"
            )
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise HarnessError(
                f"target {alias}: invalid JSON in repo variable {name}: {exc}"
            ) from exc
    else:
        raise HarnessError(f"unknown target {alias!r}: {path} not found")
    if not isinstance(data, dict):
        raise HarnessError(f"target {alias}: manifest must be a mapping")
    unknown_keys = sorted(set(data) - TARGET_MANIFEST_KEYS)
    if unknown_keys:
        print(
            f"warning: target {alias}: unknown manifest keys {unknown_keys}",
            file=sys.stderr,
        )
    # Манифест, загруженный под чужим alias (опечатка в bridge/файле), не
    # должен молча подменить target.
    if "alias" in data and str(data["alias"]) != alias:
        raise HarnessError(
            f"target {alias}: manifest alias {data['alias']!r} != requested {alias!r}"
        )
    data.setdefault("alias", alias)
    for field in ("repo", "branch"):
        value = data.get(field)
        if not value:
            raise HarnessError(f"target {alias}: missing {field}")
        if not isinstance(value, str):
            raise HarnessError(
                f"target {alias}: {field} must be a string (got {type(value).__name__})"
            )
    if "/" not in data["repo"]:
        raise HarnessError(f"target {alias}: repo must be owner/name")
    data.setdefault("require_native_ci", alias != "sandbox")
    data.setdefault("require_external_verify", False)
    data.setdefault("profile_options", {})

    # verify: список {name, run}; null/строка/объект — ошибка манифеста, а не
    # TypeError на итерации (иначе target падал трейсбеком вместо HarnessError).
    if "verify" not in data:
        data["verify"] = []
    if not isinstance(data["verify"], list):
        raise HarnessError(f"target {alias}: verify must be a list")
    for check in data["verify"]:
        if not isinstance(check, dict) or not check.get("name") or not check.get("run"):
            raise HarnessError(f"target {alias}: each verify entry needs name and run")

    # kernel_paths: список непустых строк (guard сравнивает пути).
    if "kernel_paths" not in data:
        data["kernel_paths"] = []
    if not isinstance(data["kernel_paths"], list) or any(
        not isinstance(item, str) or not item.strip() for item in data["kernel_paths"]
    ):
        raise HarnessError(
            f"target {alias}: kernel_paths must be a list of non-empty strings"
        )

    # Verification profiles: манифест называет только профиль, команды
    # генерирует core/verify/profiles.py. Импорт ленивый, чтобы не было
    # цикла импортов (verify.profiles импортирует scripts.common).
    if "profiles" not in data:
        data["profiles"] = []
    profiles = data["profiles"]
    if not isinstance(profiles, list) or any(
        not isinstance(p, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", p) for p in profiles
    ):
        raise HarnessError(f"target {alias}: profiles must be a list of profile names")
    from verify.profiles import REGISTRY  # noqa: E402

    unknown = [p for p in profiles if p not in REGISTRY]
    if unknown:
        raise HarnessError(
            f"target {alias}: unknown profiles {unknown}; known: {sorted(REGISTRY)}"
        )
    if not isinstance(data["profile_options"], dict):
        raise HarnessError(f"target {alias}: profile_options must be a mapping")

    # Явный профиль target'а: static-site|node-app (синоним node-vite).
    # Неизвестное имя — ошибка загрузки манифеста (fail-closed), а не
    # «профиль не применился, всё зелёное».
    profile = str(data.get("profile") or "").strip()
    if profile:
        from verify.profiles import normalize_profile  # noqa: E402

        try:
            # Сохраняем КАНОНИЧЕСКОЕ имя: node-vite -> node-app, иначе
            # потребители видят алиас, а REGISTRY знает только канон.
            data["profile"] = normalize_profile(profile)
        except HarnessError as exc:
            raise HarnessError(f"target {alias}: {exc}") from exc
    else:
        data["profile"] = ""

    # Явный режим target'а: site|app|python|bot. Неизвестное имя — ошибка
    # загрузки манифеста (fail-closed).
    mode = str(data.get("mode") or "").strip()
    if mode:
        from verify.profiles import normalize_mode  # noqa: E402

        try:
            data["mode"] = normalize_mode(mode)
        except HarnessError as exc:
            raise HarnessError(f"target {alias}: {exc}") from exc
    else:
        data["mode"] = ""

    # Точечные исключения guard'а для target'а: доверенные workflow-файлы,
    # которые агенту разрешено создать (например, часовой news-update.yml).
    # Только точный путь под .github/workflows/, без глобов и '..'.
    allow_guard_paths = data.get("allow_guard_paths", [])
    if not isinstance(allow_guard_paths, list):
        raise HarnessError(f"target {alias}: allow_guard_paths must be a list")
    for entry in allow_guard_paths:
        if not isinstance(entry, str) or not re.fullmatch(
            r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml", entry
        ):
            raise HarnessError(
                f"target {alias}: allow_guard_paths entry must be an exact "
                f".github/workflows/*.yml path (got {entry!r})"
            )
    data["allow_guard_paths"] = allow_guard_paths

    # Опциональный post-deploy gate после merge (deployment на merge_sha +
    # live smoke до record_success/close issue).
    deployment = data.get("deployment")
    if deployment is not None:
        if not isinstance(deployment, dict):
            raise HarnessError(f"target {alias}: deployment must be a mapping")
        if deployment.get("enabled", True) is False:
            data["deployment"] = None
        else:
            if deployment.get("kind") != "github-pages":
                raise HarnessError(
                    f"target {alias}: deployment.kind must be 'github-pages' "
                    f"(got {deployment.get('kind')!r})"
                )
            url = str(deployment.get("url") or "")
            if not url.startswith("https://"):
                raise HarnessError(f"target {alias}: deployment.url must be a https:// URL")
            smoke = deployment.get("smoke") or []
            if not isinstance(smoke, list) or any(
                not isinstance(s, dict) or not s.get("name") for s in smoke
            ):
                raise HarnessError(f"target {alias}: deployment.smoke entries need name")
            browser_verify = deployment.get("browser_verify")
            if browser_verify is not None and not isinstance(browser_verify, (dict, bool)):
                raise HarnessError(
                    f"target {alias}: deployment.browser_verify must be a mapping or bool"
                )
            # Параметры доверенного scaffold'а (core/deploy/scaffold.py).
            workflow_name = deployment.get("workflow_name")
            if workflow_name is not None and (
                not isinstance(workflow_name, str) or not workflow_name.strip()
            ):
                raise HarnessError(
                    f"target {alias}: deployment.workflow_name must be a non-empty string"
                )
            artifact_dir = deployment.get("artifact_dir")
            if artifact_dir is not None and (
                not isinstance(artifact_dir, str)
                or not artifact_dir.strip()
                or artifact_dir.startswith("/")
                or ".." in artifact_dir
            ):
                raise HarnessError(
                    f"target {alias}: deployment.artifact_dir must be a relative path"
                )
            node_version = deployment.get("node_version")
            if node_version is not None and (
                not isinstance(node_version, str) or not node_version.strip()
            ):
                raise HarnessError(
                    f"target {alias}: deployment.node_version must be a non-empty string"
                )
            base_path = deployment.get("base_path")
            if base_path is not None and (
                not isinstance(base_path, str) or not base_path.startswith("/")
            ):
                raise HarnessError(
                    f"target {alias}: deployment.base_path must start with '/'"
                )
    return data


def repo_name(full_name: str) -> str:
    return full_name.split("/", 1)[-1]


def matches_any(path: str, patterns: Iterable[str]) -> bool:
    normalized = path.replace("\\", "/")
    if normalized.startswith("./"):
        normalized = normalized[2:]
    for pattern in patterns or []:
        pattern = str(pattern).strip()
        if not pattern:
            continue
        if pattern.endswith("/"):
            if normalized == pattern[:-1] or normalized.startswith(pattern):
                return True
        elif fnmatch.fnmatch(normalized, pattern):
            return True
        elif "/" not in pattern and fnmatch.fnmatch(Path(normalized).name, pattern):
            return True
    return False


def is_kernel_path(path: str, kernel_paths: Iterable[str]) -> bool:
    return matches_any(path, kernel_paths)


def render_prompt(template: str, values: dict[str, Any]) -> str:
    out = template
    for key, value in values.items():
        out = out.replace("{{" + key + "}}", str(value))
    return out


def git_env(token: str | None = None) -> dict[str, str]:
    result = os.environ.copy()
    result["GIT_TERMINAL_PROMPT"] = "0"
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        result["GIT_CONFIG_COUNT"] = "1"
        result["GIT_CONFIG_KEY_0"] = "http.extraheader"
        result["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {basic}"
    return result


def run(
    args: Iterable[Any],
    *,
    cwd: str | Path | None = None,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    cmd = [str(x) for x in args]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise HarnessError(
            f"command timed out after {timeout}s: {' '.join(cmd[:6])}"
        ) from exc
    if check and proc.returncode != 0:
        # Хвосты stdout/stderr попадают в issue/PR и логи: редитим и env-секреты,
        # и токены/ключи по паттернам, прежде чем показать их.
        raise HarnessError(
            redact_obj(
                f"command failed ({proc.returncode}): {' '.join(cmd[:6])}\n"
                f"stdout:\n{proc.stdout[-4000:]}\nstderr:\n{proc.stderr[-4000:]}"
            )
        )
    return proc


def git(repo: str | Path, *args: Any, token: str | None = None, check: bool = True, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    return run(["git", "-C", str(repo), *args], env=git_env(token), check=check, timeout=timeout)


def write_json(path: str | Path, data: Any) -> None:
    """Атомарная запись JSON: temp в том же каталоге + os.replace.

    Читатель (другой процесс/субагент) не увидит полузаписанный файл:
    p.write_text оставляет окно с пустым/обрезанным содержимым.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, p)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def redact(text: str, secrets: Iterable[str]) -> str:
    result = text
    for secret in secrets:
        if secret and len(secret) >= 4:
            result = result.replace(secret, "***")
    return result


def truncate(text: str, limit: int = 12000) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... truncated {len(text) - limit} chars ..."


def split_csv(value: str | None) -> list[str]:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


# Маркеры явного намерения оператора менять dependency-файлы. Тело issue
# пишет доверенный автор (недоверенных dispatch отклоняет), поэтому явное
# «добавь npm-скрипт в package.json» — это и есть разрешение, которое раньше
# требовало ручного лейбла allow-deps. Агент лейблы выдать себе не может.
AUTO_DEPS_MARKERS = (
    "package.json", "package-lock", "npm-скрипт", "npm script",
    "зависимост", "dependency", "dependencies", "lockfile",
    "requirements.txt", "pyproject.toml", "cargo.toml", "go.mod",
)


def auto_grant_labels(body: str, labels: set[str]) -> list[str]:
    """Лейблы, которые выдаются автоматически по телу задачи (решение владельца
    2026-12-09: «сделать, чтобы сами лейблы брались нужные»).

    allow-tests сюда НЕ входит: это анти-чит гейт (агент не должен ослаблять
    защищённые тесты), его выдаёт только оператор вручную.
    """
    text = (body or "").lower()
    granted: list[str] = []
    if "allow-deps" not in labels and any(marker in text for marker in AUTO_DEPS_MARKERS):
        granted.append("allow-deps")
    return granted


def label_color(name: str) -> str:
    return {
        "harness:task": "1D76DB",
        "harness:active": "FBCA04",
        "harness:failed": "D93F0B",
        "harness:blocked": "B60205",
        "harness:done": "0E8A16",
        "harness:needs-approval": "5319E7",
        "harness:needs-labels": "FBCA04",
        "harness:dry-run": "F9D0C4",
        "allow-tests": "C2E0C6",
        "allow-deps": "C2E0C6",
        "target:fain": "BFD4F2",
        "target:core": "BFD4F2",
    }.get(name, "EDEDED")


def fail(message: str, code: int = 1) -> int:
    print(f"error: {message}", file=sys.stderr)
    return code


