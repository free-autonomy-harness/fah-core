#!/usr/bin/env python3
"""Общие помощники harness: GitHub API, git, манифесты target-репозиториев."""
from __future__ import annotations

import base64
import errno
import fnmatch
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

# Единственный канонический regex alias'а target'а: определён в
# scripts/repo_new.py (stdlib-only библиотека bootstrap'а) и переиспользуется
# здесь, в target_register и repo_new — без трёх разных копий.
from scripts.repo_new import ALIAS_RE, TARGET_LABEL_COLOR  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
TARGETS_DIR = ROOT / "targets"
# Дрейф legacy alias'ов после переименования репозиториев: одна канонизация
# на все пути (`target_alias`, `load_target`, хроника). Идемпотентна;
# хроника импортирует эту же карту, чтобы соответствия не разъехались.
TARGET_ALIAS_DRIFT = {
    "connection": "integrations",
    "oauth-worker": "oauth-worker-tool",
}


def canonical_target_alias(alias: str) -> str:
    """Канонический target alias: legacy-имена → актуальные (идемпотентно)."""
    return TARGET_ALIAS_DRIFT.get(str(alias), str(alias))


# --- A-39: identity репозиториев из fah.config.yml -------------------------
# Карта owner/repos живёт в fah.config.yml КАЖДОГО репо; здесь — её пин
# (REPO_ANCHOR + хеш), как STREAM_ANCHOR в review_stream_dispatch.py:
# копии карты в репо расходятся — валидация на импорте + сверка конфига
# в canonical_repo() падают fail-closed, а не молча берут чужое имя.
# Rename (напр. manage) = правка конфигов и пина одним проходом.
FAH_CONFIG_FILE = ROOT / "fah.config.yml"
REPO_ANCHOR = {
    "owner": "free-autonomy-harness",
    "repos": {
        "core": "fah-core",
        "manage": "fah-manage-settings",
        "verify": "fah-verify",
        "work": "fah-work",
        "shell": "fah-shell",
        "docs": "fah-docs",
        "connection": "fah-connection",
        "console": "fah-console",
        "proxy": "fah-proxy",
    },
}
# sha256 канонического JSON карты (sort_keys, separators=(",", ":")) выше.
REPO_MAP_SHA256 = (
    "4c3f6fc9ca0d09f0b64d98b0a8904f66f1bed7e7a11831d7bbfb400cf4c2a269"
)
_REPO_ANCHOR_ROLES = frozenset(REPO_ANCHOR["repos"])
_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class RepoConfigError(ValueError):
    """fah.config.yml отсутствует/битый или карта owner/repos разошлась с пином."""


def _repo_map_digest(owner: Any, repos: Any) -> str:
    payload = json.dumps(
        {"owner": owner, "repos": repos}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_repo_anchor(anchor: Any = None) -> dict:
    """Строгая проверка пина карты: точный набор ключей/ролей, regex имён,
    уникальность значений, хеш == REPO_MAP_SHA256. Любое отклонение —
    RepoConfigError (fail-closed), не значение по умолчанию."""
    anchor = REPO_ANCHOR if anchor is None else anchor
    if not isinstance(anchor, dict) or set(anchor) != {"owner", "repos"}:
        raise RepoConfigError("REPO_ANCHOR: нужны ровно ключи owner/repos")
    owner, repos = anchor.get("owner"), anchor.get("repos")
    if not isinstance(owner, str) or not _REPO_NAME_RE.match(owner):
        raise RepoConfigError(f"REPO_ANCHOR: битый owner {owner!r}")
    if not isinstance(repos, dict) or set(repos) != _REPO_ANCHOR_ROLES:
        raise RepoConfigError(
            f"REPO_ANCHOR: роли {sorted(repos or {})} != {sorted(_REPO_ANCHOR_ROLES)}"
        )
    for role, name in repos.items():
        if not isinstance(name, str) or not _REPO_NAME_RE.match(name):
            raise RepoConfigError(f"REPO_ANCHOR: битое имя роли {role}={name!r}")
    if len(set(repos.values())) != len(repos):
        raise RepoConfigError("REPO_ANCHOR: дубли канонических имён")
    if _repo_map_digest(owner, repos) != REPO_MAP_SHA256:
        raise RepoConfigError("REPO_ANCHOR: хеш карты не совпал с REPO_MAP_SHA256")
    return anchor


validate_repo_anchor()
_FAH_CONFIG_CACHE: dict | None = None


def load_fah_config(path: Path | None = None) -> dict:
    """Ленивый загрузчик fah.config.yml (как dispatch._load_fah_config):
    нет файла/битый YAML/не-mapping → {}. Для identity-путей используйте
    canonical_repo(): она поверх этого строго сверяет карту с пином."""
    global _FAH_CONFIG_CACHE
    if path is None and _FAH_CONFIG_CACHE is not None:
        return _FAH_CONFIG_CACHE
    cfg_path = FAH_CONFIG_FILE if path is None else Path(path)
    data: dict = {}
    try:
        import yaml  # ленивый импорт: common импортируется везде

        loaded = yaml.safe_load(
            _read_nofollow_bytes(cfg_path, MAX_CONFIG_BYTES)
            .decode("utf-8")
        )
        if isinstance(loaded, dict):
            data = loaded
    except Exception:
        data = {}
    if path is None:
        _FAH_CONFIG_CACHE = data
    return data


def canonical_repo(role: str, config: dict | None = None) -> str:
    """Канонический full_name репо по роли из fah.config.yml.

    Fail-closed: конфига нет, нет owner/repos, карта разошлась с
    REPO_ANCHOR-пином или роль неизвестна → RepoConfigError."""
    cfg = load_fah_config() if config is None else config
    owner, repos = cfg.get("owner"), cfg.get("repos")
    if not isinstance(owner, str) or not isinstance(repos, dict) or not repos:
        raise RepoConfigError(
            "fah.config.yml: нет owner/repos — canonical_repo недоступен"
        )
    if owner != REPO_ANCHOR["owner"] or dict(repos) != REPO_ANCHOR["repos"]:
        raise RepoConfigError(
            "fah.config.yml: карта owner/repos разошлась с REPO_ANCHOR-пином"
        )
    if role not in repos:
        # Переходный период (A-39): алиас (старое имя) резолвится в канон.
        resolved = normalize_repo(role, cfg)
        if resolved.casefold() != str(role).strip().casefold():
            return resolved
        raise RepoConfigError(
            f"неизвестная роль репо {role!r}; роли: {sorted(repos)}"
        )
    return f"{owner}/{repos[role]}"


def normalize_repo(value: Any, config: dict | None = None) -> str:
    """Переходная нормализация имени репо к каноническому full_name (A-39).

    Известное имя — каноническое или алиас из ``repo_aliases`` конфига
    (``{"owner/old": "role"}``, ``{"old": "owner/new"}``) — сводится к
    каноническому; неизвестное внешнее имя возвращается как есть.
    Карта owner/repos при этом строго сверяется с пином (дрейф = ошибка).
    Сравнения имён в коде — только через same_repo()."""
    cfg = load_fah_config() if config is None else config
    owner, repos = cfg.get("owner"), cfg.get("repos")
    if not isinstance(owner, str) or not isinstance(repos, dict) or not repos:
        raise RepoConfigError("fah.config.yml: нет owner/repos — normalize_repo недоступен")
    if owner != REPO_ANCHOR["owner"] or dict(repos) != REPO_ANCHOR["repos"]:
        raise RepoConfigError("fah.config.yml: карта owner/repos разошлась с REPO_ANCHOR-пином")
    text = str(value or "").strip()
    if not text:
        return text
    by_full = {f"{owner}/{name}".casefold(): f"{owner}/{name}" for name in repos.values()}
    by_bare = {name.casefold(): full for name, full in
               ((name, f"{owner}/{name}") for name in repos.values())}
    low = text.casefold()
    if low in by_full:
        return by_full[low]
    if low in by_bare:
        return by_bare[low]
    aliases = cfg.get("repo_aliases") or {}
    if isinstance(aliases, dict):
        for alias_key, target in aliases.items():
            if str(alias_key).strip().casefold() != low:
                continue
            tgt = str(target).strip()
            if tgt in repos:
                return f"{owner}/{repos[tgt]}"
            if tgt.casefold() in by_full:
                return by_full[tgt.casefold()]
            if tgt.casefold() in by_bare:
                return by_bare[tgt.casefold()]
            raise RepoConfigError(f"repo_aliases: битый target {target!r} для {alias_key!r}")
    return text


def same_repo(left: Any, right: Any, config: dict | None = None) -> bool:
    """Сравнение имён репо с нормализацией обеих сторон (алиасы-канон)."""
    return normalize_repo(left, config).casefold() == normalize_repo(right, config).casefold()


def canonical_owner(config: dict | None = None) -> str:
    """Owner из той же сверенной карты (canonical_repo('core')-стиль)."""
    cfg = load_fah_config() if config is None else config
    canonical_repo("core", cfg)  # полная сверка карты с пином
    return str(cfg["owner"])


def repo_full_for_owner(owner: str, role: str) -> str:
    """owner/репо по роли из сверенной с пином карты (config-only rename).

    Нужен скриптам, которые в реальном GitHub API-вызове исторически
    склеивали имя репо из произвольного owner (fork/форк-совместимость,
    напр. ``publish/run.py``). После rename роли ``manage`` достаточно
    правки ``fah.config.yml`` + пина: литерал ``fah-manage-settings`` в
    таком fallback жить не должен. Неизвестная роль/пустой owner —
    RepoConfigError (fail-closed, не молчаливый default)."""
    owner_text = str(owner or "").strip()
    if not owner_text or "/" in owner_text:
        raise RepoConfigError(f"repo_full_for_owner: битый owner {owner!r}")
    bare = REPO_ANCHOR["repos"].get(str(role))
    if not bare:
        raise RepoConfigError(
            f"repo_full_for_owner: неизвестная роль {role!r}; "
            f"роли: {sorted(REPO_ANCHOR['repos'])}"
        )
    return f"{owner_text}/{bare}"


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
# Терминальная остановка задачи. Снимать этот лейбл может только оператор;
# автоматические retry/resume не возвращают такую задачу в очередь.
GIVE_UP_LABEL = "harness:give-up"
GIVE_UP_DETAIL = "give-up: задача остановлена; вернуть в очередь может только оператор"
PARENT_MARK = "Родитель: "
AB_PAIR_MARK = "<!-- ab-pair:"
# A2/A4: итерации как концепция уходят — закрытие задачи решает тестирующий
# юзер (вердикт done) и саб-ишью. Остаточный счётчик держим только как
# ЗАПАСНОЙ предохранитель от зацикливания продолжений: превысил -> harness:blocked
# на разбор человеку, а не автозаброс задачи. Override через переменную.
MAX_ITERATIONS = int(os.environ.get("HARNESS_MAX_CONTINUES_PER_ISSUE", "30"))


def extract_marked_json(body: str, marker: str) -> dict[str, Any] | None:
    """Строго вынуть JSON из fenced-блока сразу после нужного маркера.

    старый вариант брал первый `{` и последний `}` после маркера: если в
    комментарии оказывалось два маркера, JSON ломался и комментарий
    пропускался. Здесь берётся только блок, следующий за конкретным маркером.
    """
    if marker not in body:
        return None
    payload = body.split(marker, 1)[1]
    match = re.search(r"```json\s*(.*?)\s*```", payload, re.DOTALL)
    if match:
        # Берём всё содержимое блока: JSON с вложенными объектами ({...})
        # не должен обрезаться на первой закрывающей скобке.
        match_payload = match.group(1).strip()
    else:
        # Обратная совместимость со старыми комментариями без обёртки.
        start, end = payload.find("{"), payload.rfind("}")
        if start < 0 or end <= start:
            return None
        match_payload = payload[start : end + 1]
    try:
        data = json.loads(match_payload)
    except (ValueError, RecursionError):
        # ValueError: JSONDecodeError и лимит 4300 цифр у int; RecursionError:
        # глубокая вложенность. Комментарий — внешний ввод, не падаем.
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
        except (TypeError, ValueError, OverflowError):
            # OverflowError — Infinity из json.loads: мусор в счётчике, не сбой.
            failures = 0
        lines.append(f"- Ошибок подряд в этой задаче: **{failures}**")
    return (
        "\n".join(lines)
        + "\n\n"
        + STATE_MARKER
        + "\n```json\n"
        + json.dumps(state, indent=2, ensure_ascii=False)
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
        # OverflowError — Infinity/огромное число из json.loads: это мусор,
        # а не сбой publish (int(float('inf')) не ValueError).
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
        "give-up": "⏹️",
        "pending": "⏳",
    }
    lines = ["## Текущее состояние", ""]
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
        + json.dumps(progress, indent=2, ensure_ascii=False)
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


def pending_stage_updates(*, keep: Iterable[str] = ()) -> dict[str, dict[str, str]]:
    """Сбросить этапы прошлого прогона в pending перед возвратом issue в очередь.

    core / resume возвращает задачу из blocked/failed/dry-run в очередь, но
    старые этапы (agent running, verify failed, merge done, ...) оставались в
    progress-комментарии и читались как состояние нового прогона. Один общий
    helper вместо ручного списка в каждом вызывающем.
    """
    kept = set(keep)
    return {
        key: {"state": "pending"}
        for key, _label in PROGRESS_STAGES
        if key not in kept
    }


def upsert_progress(
    api: GitHub,
    repo: str,
    issue: int,
    *,
    bump_heartbeat: bool = True,
    expected: dict[str, str] | None = None,
    preserve_terminal: bool = False,
    **updates: dict[str, Any],
) -> bool:
    """Обновить один комментарий-статус в issue (не создавать новый каждый раз).

    ``bump_heartbeat=False`` не трогает ``heartbeat_at``: health-обзор не
    должен выглядеть как признак жизни прогона (idle watchdog dispatch
    считает именно ``heartbeat_at``).

    ``expected`` — compare-and-set: писать только если у перечисленных этапов
    в свежем progress-блоке всё ещё ожидаемое состояние. Иначе запись
    пропускается (не воскрешаем ``running`` поверх уже завершённого этапа) и
    возвращается False.

    ``preserve_terminal`` не даёт перезаписать терминальный ``done=give-up``:
    если в свежем progress-блоке он уже стоит, а updates не подтверждают его
    явно, запись пропускается. Это закрывает гонку «live-check сказал нет →
    give_up_issue записал терминал → поздняя ветка пишет failed/running поверх».
    Явная запись ``done.state=give-up`` (сам give_up_issue, его cleanup-note)
    разрешена.

    Возвращает ``True`` при успешной записи и ``False`` при ошибке API.  Большинство
    вызывающих путей намеренно fail-soft и игнорирует результат, но терминальные
    переходы (например ``harness:give-up``) обязаны отличать успешно записанную
    причину от молча проглоченной ошибки.
    """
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
        comments = api.issue_comments(repo, issue)
        progress = load_progress(comments, bot_login)
        if expected:
            moved = {
                key: {
                    "expected": want,
                    "actual": str((progress.get(key) or {}).get("state") or ""),
                }
                for key, want in expected.items()
                if str((progress.get(key) or {}).get("state") or "") != want
            }
            if moved:
                print(
                    f"[progress] skip {repo}#{issue}: state moved on: {moved}",
                    file=sys.stderr,
                )
                return False
        if preserve_terminal:
            current_done = str((progress.get("done") or {}).get("state") or "")
            next_done = str((updates.get("done") or {}).get("state") or "")
            if current_done == "give-up" and next_done != "give-up":
                print(
                    f"[progress] skip {repo}#{issue}: done=give-up is terminal",
                    file=sys.stderr,
                )
                return False
        progress.update(updates)
        if "queued" not in updates and ({"dispatch", "agent", "merge", "done"} & set(updates)):
            normalize_progress_transitions(progress)
        # Любой существенный переход оставляет видимый heartbeat. Health
        # обновляет тот же комментарий, поэтому оператор видит, что harness жив.
        if bump_heartbeat:
            progress["heartbeat_at"] = utcnow()
        body = render_progress(progress)
        # Действие — изменение комментария: PATCH последнего живого блока,
        # POST только если его ещё нет. Иначе при нескольких старых блоках
        # core и work редактируют разные комментарии.
        existing = latest_marked_comment(comments, PROGRESS_MARKER, bot_login)
        if existing is not None:
            api.update_comment(repo, int(existing["id"]), body)
        else:
            api.comment(repo, issue, body)
        return True
    except HarnessError as exc:
        print(f"[progress] cannot update issue: {redact_text(exc)}", file=sys.stderr)
        return False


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
        print(f"[summary] cannot update issue body: {redact_text(exc)}", file=sys.stderr)


def _comment_id(value: Any) -> int | None:
    """id комментария из JSON API: Infinity/мусор → None, без трейсбека."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def upsert_state(
    api: "GitHub",
    repo: str,
    issue: int,
    state: dict[str, Any],
    *,
    bot_login: str | None = None,
    comments: list[dict[str, Any]] | None = None,
    expected_comment_id: int | None = None,
) -> str:
    """Опубликовать состояние в одном комментарии (PATCH), вернуть 'updated'/'created'.

    Используется и dispatch (заготовка состояния до прогона), и publish
    (реальный план из патча), и manual `core / state`. Все пишут в одно место.

    ``comments`` позволяет передать уже скачанный снапшот комментариев (один
    GET на read-modify-write вместо двух). ``expected_comment_id`` добавляет
    compare-and-set: если самый свежий state-комментарий в снапшоте уже не
    тот, который читал вызывающий, запись отменяется с HarnessError вместо
    затирания чужого обновления.
    """
    bot = bot_login if bot_login is not None else (env("HARNESS_BOT_LOGIN") or DEFAULT_BOT_LOGIN)
    if comments is None:
        comments = api.issue_comments(repo, issue)
    existing = latest_marked_comment(comments, STATE_MARKER, bot)
    if expected_comment_id is not None:
        actual_id = (
            _comment_id(existing.get("id")) if existing is not None else None
        )
        expected_id = _comment_id(expected_comment_id)
        if expected_id is None or actual_id != expected_id:
            raise HarnessError(
                "state comment changed concurrently: "
                f"expected {expected_comment_id}, latest {actual_id}; retry"
            )
    body = state_comment(state)
    if existing is not None:
        # Сохраняем «хвост» комментария (cost-отчёт notify и т.п.): общий
        # канал не должен терять то, что дописал другой участник конвейера.
        extra = state_extra(str(existing.get("body") or ""))
        if extra:
            body = body.rstrip() + "\n\n" + extra
    # id из API может быть нечислом (Infinity из json.loads): PATCH тогда
    # невозможен, но план не теряем — публикуем новый комментарий.
    comment_id = _comment_id(existing.get("id")) if existing is not None else None
    if comment_id is not None:
        try:
            api.update_comment(repo, comment_id, body)
            action = "updated"
        except HarnessError:
            # Комментарий могли удалить между GET и PATCH: план не теряем.
            api.comment(repo, issue, body)
            action = "created"
    else:
        api.comment(repo, issue, body)
        action = "created"
    # Комментарий редактируется на месте и не поднимается вверх ленты —
    # дублируем краткую сводку в тело issue, чтобы результат был виден сразу.
    upsert_issue_summary(api, repo, issue, state)
    return action


class HarnessError(RuntimeError):
    """Ошибка harness, которую можно показать в issue."""


class GitHubError(HarnessError):
    def __init__(self, status: int, body: str, url: str = "") -> None:
        self.status = status
        # Тело ответа API может эхом вернуть токен из запроса/лог; любой
        # print(exc) и чтение exc.body не должны утекать секретом (P2 #7).
        clean = redact_text(body)
        self.body = clean
        self.url = url
        super().__init__(f"GitHub API {status} for {url}: {clean[:800]}")


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> tuple[str, str, object]:
    """(scheme, host, port) с нормализованными регистром и портом по умолчанию.

    Невалидный порт (нечисловой/вне 0..65535) — уникальный sentinel: origin
    никогда не совпадёт с каноническим (fail-closed).
    """
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        return scheme, host, object()
    if port is None:
        port = _DEFAULT_PORTS.get(scheme)
    return scheme, host, port


class CrossHostRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Редирект на ДРУГОЙ origin (scheme+host+port) — без заголовка Authorization.

    GitHub отдаёт zip артефакта редиректом на pre-signed S3-URL. Заголовок
    `Authorization: Bearer <App-токен>` от api.github.com ломает подпись S3:
    storage отвечает 401 `InvalidAuthenticationInfo` («access token was
    missing or malformed») — живой баг 2026-12-12, run 48955727455: скачивание
    артефакта агента падало всегда, и ab-batch списывал это на «истёкший
    App-токен (TTL 1 ч)». Токен остаётся ТОЛЬКО при точном совпадении origin
    (переименование репо на том же https) — смена хоста/порта или даунгрейд
    https->http на том же хосте снимает его (как в subissues #486).
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        if _origin(newurl) != _origin(req.full_url):
            new.headers.pop("Authorization", None)
            new.headers.pop("authorization", None)
        return new


# Один opener на процесс: снимает Authorization при смене origin (вкл. downgrade).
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
        except (ValueError, RecursionError) as exc:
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
        try:
            ref = self.get(f"/repos/{repo}/git/ref/heads/{urllib.parse.quote(branch, safe='')}")
            return ref["object"]["sha"]
        except GitHubError as exc:
            if exc.status != 404:
                raise
            data = self.get(f"/repos/{repo}/branches/{urllib.parse.quote(branch, safe='')}")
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
        limit: int | str = 100,
    ) -> list[dict[str, Any]]:
        # limit="all" — обойти все страницы (гигиена ишью должна видеть весь
        # open-набор, а не первые 100). Число по-прежнему ограничивает выдачу.
        unlimited = isinstance(limit, str) and limit.strip().lower() == "all"
        max_items = None if unlimited else max(0, int(limit))
        # Принимаем список меток как удобство вызывающего: раньше list уходил
        # в query строкой repr(['a']) — GitHub не находил такой метки и молча
        # отдавал пустой список (живой баг daily workflow, 2026-12-08).
        if isinstance(labels, (list, tuple)):
            labels = ",".join(
                str(item).strip() for item in labels if str(item).strip()
            )
        elif labels is not None:
            labels = str(labels).strip()
        query = {"state": state, "sort": sort, "direction": direction, "per_page": "100"}
        if labels:
            query["labels"] = labels
        out: list[dict[str, Any]] = []
        page = 1
        while max_items is None or len(out) < max_items:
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
        try:
            states = {
                "open": ["OPEN"],
                "closed": ["CLOSED"],
                "all": ["OPEN", "CLOSED"],
            }.get(state, ["OPEN"])
            extra = self._graphql_issues(
                repo,
                labels=[labels] if labels else [],
                states=states,
                limit=100 if unlimited else max_items or 0,
            )
        except (HarnessError, GitHubError, KeyError, ValueError):
            extra = []
        seen = {int(item["number"]) for item in out if item.get("number") is not None}
        merged = out + [item for item in extra if int(item["number"]) not in seen]
        if sort == "created":
            reverse = direction == "desc"
            merged.sort(
                key=lambda item: (str(item.get("created_at") or ""), int(item["number"])),
                reverse=reverse,
            )
        return merged if unlimited else merged[:max_items]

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
        result = self.get(f"/repos/{repo}/issues/{number}/sub_issues")
        if not isinstance(result, list):
            return []
        return [item for item in result if isinstance(item, dict)]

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

    def issue_comments(
        self, repo: str, number: int, *, max_pages: int | None = None
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        limit = None if max_pages is None else max(0, int(max_pages))
        if limit == 0:
            return out
        page = 1
        while limit is None or page <= limit:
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
        if stop_at_id is None or int(stop_at_id) <= 0:
            complete = False
            for page in range(1, max(1, max_pages) + 1):
                batch = self.get(
                    f"/repos/{repo}/issues/comments"
                    f"?per_page=100&page={page}&sort={sort}&direction={direction}"
                ) or []
                out.extend(item for item in batch if isinstance(item, dict))
                if len(batch) < 100:
                    complete = True
                    break
            out.oldest_id = _oldest_comment_id(out)
            # Упёрлись в max_pages на полной странице: за ней могли остаться
            # свежие команды. Bootstrap-скан (без watermark) не должен молча
            # считать окно прочитанным целиком.
            out.truncated = not complete
            if out.truncated:
                print(
                    "warning: repo_issue_comments упёрся в max_pages "
                    f"{max(1, max_pages)} (bootstrap, без watermark) — "
                    "окно прочитано не полностью",
                    file=sys.stderr,
                )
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
                    f"warning: cannot release slot lease for {repo}#{number}: {redact_text(exc)}",
                    file=sys.stderr,
                )

    # ----------------------------------------------------------------- actions
    def dispatch_workflow(self, repo: str, workflow: str, ref: str, inputs: dict[str, Any]) -> None:
        payload = {"ref": ref, "inputs": {k: str(v) for k, v in inputs.items()}}
        self.post(
            f"/repos/{repo}/actions/workflows/{urllib.parse.quote(workflow, safe='')}/dispatches",
            payload,
        )

    def get_workflow_run(self, repo: str, run_id: int | str) -> dict[str, Any]:
        return self.get(f"/repos/{repo}/actions/runs/{run_id}")

    def list_workflow_runs(
        self, repo: str, *, per_page: int = 100
    ) -> list[dict[str, Any]]:
        """Последние workflow runs репозитория (GET /repos/{repo}/actions/runs)."""
        per_page = max(1, min(int(per_page or 100), 100))
        data = self.get(f"/repos/{repo}/actions/runs?per_page={per_page}") or {}
        runs = data.get("workflow_runs") if isinstance(data, dict) else []
        return [run for run in (runs or []) if isinstance(run, dict)]

    def cancel_workflow_run(self, repo: str, run_id: int | str) -> None:
        """Запросить отмену workflow run (POST .../actions/runs/{id}/cancel)."""
        self.post(f"/repos/{repo}/actions/runs/{run_id}/cancel", None)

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
        zip_path = dest_dir.parent / f"{name}-{run_id}.zip"
        self.download_artifact(repo, int(artifact["id"]), zip_path)
        dest_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(dest_dir)
        return dest_dir

    # ------------------------------------------------------------------- pulls
    def create_pull(self, repo: str, title: str, head: str, base: str, body: str) -> dict[str, Any]:
        return self.post(
            f"/repos/{repo}/pulls",
            {"title": title, "head": head, "base": base, "body": body, "draft": False},
        )

    def get_pull(self, repo: str, number: int) -> dict[str, Any]:
        return self.get(f"/repos/{repo}/pulls/{number}")

    def pull_files(
        self,
        repo: str,
        number: int,
        *,
        max_pages: int = 100,
    ) -> list[dict[str, Any]]:
        """Return every page of a PR's changed-file list.

        The merge gate treats this list as security evidence (immune paths),
        so pagination exhaustion and malformed responses must fail closed
        instead of silently returning the first page (or an empty list).
        """
        if int(number) <= 0:
            raise HarnessError(f"invalid PR number for changed files: {number}")
        if int(max_pages) <= 0:
            raise HarnessError("invalid max_pages for changed files")
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            data = self.get(
                f"/repos/{repo}/pulls/{int(number)}/files?per_page=100&page={page}"
            )
            if not isinstance(data, list):
                raise HarnessError(
                    f"GitHub returned a non-list PR files payload for {repo}#{number}"
                )
            if any(not isinstance(item, dict) for item in data):
                raise HarnessError(
                    f"GitHub returned a malformed PR files payload for {repo}#{number}"
                )
            out.extend(data)
            if len(data) < 100:
                break
            page += 1
            if page > int(max_pages):
                raise HarnessError(
                    f"PR files pagination exceeded {max_pages} pages for {repo}#{number}"
                )
        return out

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
        """Combined status payload for ``ref`` (signature/shape unchanged).

        NOTE: the combined payload carries the commit SHA only at the top
        level and its per-status entries have no ``sha`` and no ``creator``.
        Trusted evidence paths must therefore use :meth:`commit_statuses`,
        whose endpoint is bound to the exact SHA and returns creators.
        """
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

        Страницы обходятся целиком (per_page=100): выбор «самого нового»
        статуса не должен зависеть от того, на какую страницу попал status.
        """
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            try:
                data = self.get(
                    f"/repos/{repo}/commits/{ref}/statuses?per_page=100&page={page}"
                )
            except GitHubError as exc:
                if exc.status == 404:
                    return out
                raise
            if isinstance(data, dict):
                batch = [
                    item for item in (data.get("statuses") or []) if isinstance(item, dict)
                ]
            elif isinstance(data, list):
                batch = [item for item in data if isinstance(item, dict)]
            else:
                batch = []
            out.extend(batch)
            if len(batch) < 100:
                return out
            page += 1

    def commit_statuses(self, repo: str, ref: str) -> list[dict[str, Any]]:
        """Creator-bearing commit statuses for one exact ``ref``/SHA.

        ``GET /repos/{repo}/commits/{ref}/statuses`` lists every status for
        that SHA — unlike the combined endpoint each entry carries
        ``creator.login`` (and no per-status ``sha``: binding to the SHA is
        guaranteed by the endpoint itself).  Callers that prove provenance
        (premerge gate, channel/native-CI evidence) must use this
        list instead of the combined payload.

        Alias of :meth:`list_statuses` (the name introduced on main); kept
        because the premerge-gate call sites spell it this way.
        """
        return self.list_statuses(repo, ref)

    def check_runs(self, repo: str, ref: str) -> list[dict[str, Any]]:
        """GET /commits/{ref}/check-runs со всеми страницами.

        Один PR может иметь >100 check-runs (матрица job'ов): первая
        страница не должна решать, что «всё completed».
        """
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            try:
                data = self.get(
                    f"/repos/{repo}/commits/{ref}/check-runs?per_page=100&page={page}"
                )
            except GitHubError as exc:
                if exc.status == 404:
                    return out
                raise
            payload = data if isinstance(data, dict) else {}
            batch = [
                item for item in (payload.get("check_runs") or []) if isinstance(item, dict)
            ]
            out.extend(batch)
            total = payload.get("total_count")
            if len(batch) < 100:
                return out
            if isinstance(total, int) and not isinstance(total, bool) and len(out) >= total:
                return out
            page += 1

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

    def list_variables(self, repo: str) -> list[str]:
        """Имена repo variables (Actions API, все страницы)."""
        names: list[str] = []
        page = 1
        while True:
            data = self.get(
                f"/repos/{repo}/actions/variables?per_page=100&page={page}"
            )
            if data is None:
                return names
            if not isinstance(data, dict):
                raise HarnessError(
                    f"unexpected variables response for {repo}: {data!r}"
                )
            items = data.get("variables") or []
            if not isinstance(items, list):
                raise HarnessError(
                    f"unexpected variables list for {repo}: {items!r}"
                )
            names.extend(
                str(item["name"])
                for item in items
                if isinstance(item, dict) and item.get("name")
            )
            if len(items) < 100:
                return names
            page += 1


# --------------------------------------------------------------------- helpers
def env(name: str, default: str | None = None, *, required: bool = False) -> str:
    value = os.environ.get(name, default)
    if required and not value:
        raise HarnessError(f"required environment variable {name} is not set")
    return value or ""


def truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


SECRET_ENV_SUFFIXES = ("_TOKEN", "_KEY", "_SECRET", "_PRIVATE_KEY")
SECRET_ENV_NAMES = frozenset({"GH_TOKEN", "GITHUB_TOKEN", "APP_PRIVATE_KEY"})
_ENV_INDEX_SUFFIX = re.compile(r"_\d+$")


def secret_env_base(name: str) -> str | None:
    """Base-имя секрета для env-переменной или None, если это не секрет.

    Индексированные имена провайдерских ключей (`NVIDIA_API_KEY_2`,
    `SUBQ_API_KEY_2`: 1 ключ = 1 слот) распознаются по base-имени без
    числового суффикса. Верхней границы у суффикса нет: любой `_<числа>`
    маскируется fail-closed, чтобы будущий `_17` не утёк в лог молча.
    """
    upper = name.upper()
    if upper in SECRET_ENV_NAMES or upper.endswith(SECRET_ENV_SUFFIXES):
        return upper
    base = _ENV_INDEX_SUFFIX.sub("", upper)
    if base != upper and (
        base in SECRET_ENV_NAMES or base.endswith(SECRET_ENV_SUFFIXES)
    ):
        return base
    return None


def redact_secrets(text: str) -> str:
    """Вырезать значения секретов перед публикацией в issue/PR (всё публично)."""
    values: dict[str, None] = {}
    for name, value in os.environ.items():
        if secret_env_base(name) is None or not value or len(value) < 8:
            continue
        values[value] = None
    out = text
    # longest-first: короткое значение-подстрока длинного не оставит хвост.
    for value in sorted(values, key=len, reverse=True):
        out = out.replace(value, "***")
    return out


# Высоконадёжные паттерны секретов — env-независимые: покрывают токены,
# которых нет в os.environ (приехали в черновике урока из чужих логов).
SECRET_VALUE_RES = [
    re.compile(r"nvapi-[A-Za-z0-9_-]{20,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]


def contains_secret_value(text: str) -> bool:
    return any(rx.search(text) for rx in SECRET_VALUE_RES)


def redact_secret_values(text: str) -> str:
    out = text
    for rx in SECRET_VALUE_RES:
        out = rx.sub("***", out)
    return out


def redact_text(text: Any) -> str:
    """Единый redaction-пайплайн для текста ошибок/логов: env + паттерны."""
    return redact_secret_values(redact_secrets(str(text)))


def redact_obj(obj: Any) -> Any:
    """Рекурсивно отредатить все строки в произвольной структуре."""
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, list):
        return [redact_obj(item) for item in obj]
    if isinstance(obj, dict):
        return {key: redact_obj(value) for key, value in obj.items()}
    return obj


def issue_labels(issue: dict[str, Any]) -> list[str]:
    return [x["name"] if isinstance(x, dict) else str(x) for x in issue.get("labels", [])]


def live_issue_labels(api: Any, repo: str, issue: int) -> set[str]:
    """Прочитать **живые** лейблы issue или выбросить ``HarnessError``.

    Снимок очереди может устареть: пока dispatch разбирает issue, оператор или
    safe-exit может поставить терминальный лейбл.  Все guard'ы перед lease,
    active-label и workflow-dispatch обязаны использовать этот fresh-read.
    Невалидный ответ API считается ошибкой, а не «лейблов нет».
    """
    data = api.get_issue(repo, int(issue))
    if not isinstance(data, dict):
        raise HarnessError(f"invalid issue response for {repo}#{issue}")
    try:
        return set(issue_labels(data))
    except (KeyError, TypeError) as exc:
        raise HarnessError(f"invalid issue labels for {repo}#{issue}: {exc}") from exc


# Лимит локальных YAML-конфигов (fah.config.yml, targets/*.yml): реальные
# файлы — единицы КБ, 256 КиБ с большим запасом (как module_manifest).
MAX_CONFIG_BYTES = 256 * 1024
MAX_MANIFEST_BYTES = 256 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def _read_nofollow_bytes(path: Path, max_bytes: int | None = None) -> bytes:
    """Прочитать регулярный файл без следования симлинку и с лимитом байт.

    fah.config.yml и targets/*.yml — файлы рабочего дерева (checkout/PR):
    симлинк или не обычный файл (каталог/FIFO/устройство) не открываются
    (lstat + O_NOFOLLOW|O_NONBLOCK + fstat(S_ISREG)), лимит проверяется до
    чтения целиком; повторная проверка длины ловит гонку роста. Ошибки —
    ValueError/OSError (вызывающий маппит в свою доменную ошибку).
    """
    lst = os.lstat(path)
    if stat.S_ISLNK(lst.st_mode):
        raise ValueError(f"{path}: symlink refused (fail-closed)")
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW | _NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"{path}: symlink refused (fail-closed)") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{path}: not a regular file (fail-closed)")
        if max_bytes is not None and st.st_size > max_bytes:
            raise ValueError(
                f"{path}: file too large ({st.st_size} bytes > {max_bytes})"
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read() if max_bytes is None else fh.read(max_bytes + 1)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if max_bytes is not None and len(raw) > max_bytes:
        raise ValueError(f"{path}: file too large (> {max_bytes} bytes)")
    return raw


def _manifest_file_data(path: Path) -> dict[str, Any]:
    """Сырой YAML манифеста target'а (без defaults и полной валидации).

    Отдельно от `load_target`, чтобы резолв имени (`fah-work` → `work`) не
    рекурсировал в полную проверку манифеста, которую сам же и запускает.
    """
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover
        raise HarnessError("PyYAML is required (pip install -r requirements.txt)") from exc
    try:
        raw = _read_nofollow_bytes(path, MAX_MANIFEST_BYTES)
        data = yaml.safe_load(raw.decode("utf-8")) or {}
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise HarnessError(f"target {path.stem}: cannot read manifest: {exc}") from exc
    except yaml.YAMLError as exc:
        raise HarnessError(f"target {path.stem}: invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise HarnessError(f"target {path.stem}: manifest must be a mapping")
    return data


def target_name_index() -> dict[str, str]:
    """Все известные имена target'а (lowercase) → канонический alias.

    Один проект живёт под несколькими именами: alias (`work`), имя файла
    манифеста (`fah-docs`) и имя репозитория (`fah-work`). Лейбл `target:*`
    ставит человек или старый dispatch, поэтому имя могло пережить
    переименование (issue #323: `target:fah-work` при alias `work`).
    Ошибка одного манифеста не прячет остальные: stem файла остаётся известным.
    """
    index: dict[str, str] = {}
    for path in sorted(TARGETS_DIR.glob("*.yml")):
        stem = path.stem.lower()
        try:
            data = _manifest_file_data(path)
        except (HarnessError, OSError):
            index.setdefault(stem, stem)
            continue
        alias = str(data.get("alias") or path.stem)
        index.setdefault(stem, alias)
        index.setdefault(alias.lower(), alias)
        repo = str(data.get("repo") or "")
        if "/" in repo:
            index.setdefault(repo.split("/", 1)[1].lower(), alias)
    return index


def resolve_target_alias(alias: str) -> str:
    """Имя target'а → канонический alias манифеста (идемпотентно).

    Принимает legacy-alias (`connection`), alias, stem файла и repo-name
    (`fah-work` → `work`). Неизвестное имя возвращается как есть: понятную
    ошибку с подсказкой выдаёт `load_target`, когда манифеста правда нет.
    """
    name = canonical_target_alias(str(alias))
    if not name:
        return name
    if (TARGETS_DIR / f"{name}.yml").exists():
        return name
    return target_name_index().get(name.lower(), name)


def unknown_target_hint() -> str:
    """Подсказка к ошибке unknown target: известные alias'ы и repo-имена."""
    index = target_name_index()
    aliases = sorted(set(index.values()))
    repo_names = [
        f"{name}→{alias}" for name, alias in sorted(index.items()) if name != alias
    ]
    hint = f"known targets: {', '.join(aliases)}" if aliases else "known targets: none"
    if repo_names:
        hint += f"; repo-имена тоже принимаются: {', '.join(repo_names)}"
    return hint


def target_alias(labels: Iterable[str]) -> str | None:
    """Target из `target:*`-лейблов: первый резолвящийся, иначе первый.

    Несколько target-лейблов на issue (legacy + актуальный, issue #323) не
    должны вести в неизвестный target, если рядом есть живой манифест.
    """
    candidates = [
        resolve_target_alias(label.split(":", 1)[1])
        for label in labels
        if label.startswith("target:")
    ]
    if not candidates:
        return None
    for alias in candidates:
        if (TARGETS_DIR / f"{alias}.yml").exists():
            return alias
    return candidates[0]


def target_variable_name(alias: str) -> str:
    """Имя repo variable-моста: `HARNESS_TARGET_<ALIAS>` (дефисы → подчёркивания)."""
    normalized = re.sub(r"[^A-Za-z0-9]+", "_", str(alias)).strip("_").upper()
    return f"HARNESS_TARGET_{normalized}"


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
    # Защитно: прямой вызов с legacy alias или repo-name тоже резолвится в
    # актуальный манифест (валидация — по уже канонизированному значению).
    alias = resolve_target_alias(str(alias))
    if not ALIAS_RE.fullmatch(alias):
        raise HarnessError(f"invalid target alias {alias!r}")
    path = TARGETS_DIR / f"{alias}.yml"
    if path.exists():
        data = _manifest_file_data(path)
    elif bridge is not None:
        name = target_variable_name(alias)
        raw = bridge(name)
        if not raw:
            raise HarnessError(
                f"unknown target {alias!r}: {path} not found and repo variable "
                f"{name} is empty; {unknown_target_hint()}"
            )
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            # ValueError: JSONDecodeError и лимит 4300 цифр у int;
            # RecursionError: глубокая вложенность значения переменной.
            raise HarnessError(
                f"target {alias}: invalid JSON in repo variable {name}: {exc}"
            ) from exc
    else:
        raise HarnessError(
            f"unknown target {alias!r}: {path} not found; {unknown_target_hint()}"
        )
    if not isinstance(data, dict):
        raise HarnessError(f"target {alias}: manifest must be a mapping")
    # Манифест не должен отвечать за другой target: иначе чужой repo/branch
    # молча уехал бы в dispatch под запрошенным alias'ом.
    declared = str(data.get("alias") or "").strip()
    if declared and declared != alias:
        raise HarnessError(
            f"target {alias}: manifest declares alias {declared!r}, "
            f"requested {alias!r}"
        )
    data.setdefault("alias", alias)
    for field in ("repo", "branch"):
        if not data.get(field):
            raise HarnessError(f"target {alias}: missing {field}")
    if "/" not in str(data["repo"]):
        raise HarnessError(f"target {alias}: repo must be owner/name")
    data.setdefault("verify", [])
    data.setdefault("kernel_paths", [])
    data.setdefault("require_native_ci", alias != "sandbox")
    data.setdefault("require_external_verify", False)
    data.setdefault("profiles", [])
    data.setdefault("profile_options", {})
    data.setdefault("profile", "")
    # Явный запрет агентского dispatch для инфра/доверенных target'ов
    # (fah-verify, fah-manage-settings, fah-proxy): задача маршрутизируется
    # в PR/gate-контур, а не в work/agent. Строгий bool: мусор — ошибка
    # загрузки манифеста (fail-closed), отсутствие поля — true (прежнее
    # поведение).
    agent_dispatch = data.get("agent_dispatch", True)
    if not isinstance(agent_dispatch, bool):
        raise HarnessError(
            f"target {alias}: agent_dispatch must be a boolean "
            f"(true/false), got {type(agent_dispatch).__name__}"
        )
    data["agent_dispatch"] = agent_dispatch
    for check in data["verify"]:
        if not isinstance(check, dict) or not check.get("name") or not check.get("run"):
            raise HarnessError(f"target {alias}: each verify entry needs name and run")

    # Verification profiles: манифест называет только профиль, команды
    # генерирует core/verify/profiles.py. Импорт ленивый, чтобы не было
    # цикла импортов (verify.profiles импортирует scripts.common).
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
            normalize_profile(profile)
        except HarnessError as exc:
            raise HarnessError(f"target {alias}: {exc}") from exc
        data["profile"] = profile
    else:
        data["profile"] = ""

    # Явный режим target'а: site|app|python|bot. Неизвестное имя — ошибка
    # загрузки манифеста (fail-closed).
    mode = str(data.get("mode") or "").strip()
    if mode:
        from verify.profiles import normalize_mode  # noqa: E402

        try:
            normalize_mode(mode)
        except HarnessError as exc:
            raise HarnessError(f"target {alias}: {exc}") from exc
        data["mode"] = mode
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
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise HarnessError(
            f"command failed ({proc.returncode}): {' '.join(cmd[:6])}\n"
            f"stdout:\n{proc.stdout[-4000:]}\nstderr:\n{proc.stderr[-4000:]}"
        )
    return proc


def git(repo: str | Path, *args: Any, token: str | None = None, check: bool = True, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    return run(["git", "-C", str(repo), *args], env=git_env(token), check=check, timeout=timeout)


def write_json(path: str | Path, data: Any) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# Дефолтный предел чтения JSON-файла: реальные plan/result/state/manifest —
# единицы-десятки КБ, 4 МиБ с большим запасом. Файл больше лимита не
# читается целиком: ValueError (fail-closed; вызывающие уже ловят ValueError).
MAX_JSON_BYTES = 4 * 1024 * 1024


def read_json(path: str | Path, *, max_bytes: int | None = MAX_JSON_BYTES) -> Any:
    p = Path(path)
    if max_bytes is not None:
        if max_bytes < 0:
            raise ValueError(f"max_bytes must be non-negative: {max_bytes}")
        try:
            size = p.stat().st_size
        except OSError as exc:
            # Файл исчез/битый симлинк: доменная ошибка, не сырой OSError.
            raise ValueError(f"cannot read JSON file: {exc}") from exc
        if size > max_bytes:
            raise ValueError(f"JSON file too large: {size} bytes > {max_bytes}")
    try:
        raw = _read_nofollow_bytes(p, max_bytes)
    except OSError as exc:
        raise ValueError(f"cannot read JSON file: {exc}") from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except RecursionError as exc:
        raise ValueError("invalid JSON: nesting too deep") from exc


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
    if str(name).startswith("target:"):
        # Все target-лейблы одного цвета (fain/core и новые target:*).
        return TARGET_LABEL_COLOR
    return {
        "harness:task": "1D76DB",
        "harness:active": "FBCA04",
        "harness:failed": "D93F0B",
        "harness:blocked": "B60205",
        "harness:give-up": "B60205",
        "harness:done": "0E8A16",
        "harness:needs-approval": "5319E7",
        "harness:needs-labels": "FBCA04",
        "harness:dry-run": "F9D0C4",
        "allow-tests": "C2E0C6",
        "allow-deps": "C2E0C6",
    }.get(name, "EDEDED")


def fail(message: str, code: int = 1) -> int:
    print(f"error: {message}", file=sys.stderr)
    return code


