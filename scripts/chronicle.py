#!/usr/bin/env python3
"""P4.1 «Хроника»: помесячный архив того, что харнес сделал за каждый день.

Задача владельца (2026-12-07): «отдельный репо, по месяцам складывать за каждый
день, что сделал харнес, потом обернуть в удобный сайт» — раздробленность
(issue/SPEC) неудобна, на сайте читается легче.

Три команды:

- ``day``  — собрать факты дня из GitHub и записать ``YYYY-MM/YYYY-MM-DD.md``;
- ``site`` — из дерева месячных md собрать один статический ``index.html``;
- ``sync`` — положить дерево в репозиторий-хронику через ветку+PR.

Сайт и анкоры: канонический URL хроники —
https://free-autonomy-harness.github.io/fah-chronicle/ (репозиторий
``fah-chronicle``, не ``harness-chronicle``). Анкоры сайта стабильны и являются
контрактом для карточки проекта (P4.7) и консоли: ``#r-<alias>`` — секция
репозитория, ``#d-<alias>-<YYYY-MM-DD>`` — карточка дня.

Что попадает в день (P4.6 «Хроника v2» — только факты, без шума):

- секция на каждый репозиторий (target-репо из ``core/targets/*.yml`` +
  ``fah-core``), внутри — дни;
- по репозиторию: задачи тест-юзера (создана/взята/PR/merge) и закрытые
  ``harness:done`` с их финальным блоком «Сделано/Проверено/Осталось»
  (пишет ``core/publish/run.py``);
- провалы с ``harness:failed`` и текст ошибки;
- вердикты тестирующего юзера (маркер ``<!-- test-user:verdict -->``).

Чего в хронике нет (фоновый шум): прогоны Actions, «дневной дайджест»,
комментарии дневника, dispatch-кики, health. Владелец смотрел хронику,
чтобы видеть задачи тест-юзера по каждому проекту — прогонов там быть
не должно.

Идемпотентность: файл дня перезаписывается целиком, повторный запуск обновляет
его, а не дописывает дубль. Контент детерминирован (без «времени сборки»), так
что два запуска дают побайтово одинаковый файл.

Секреты: всё, что пришло из GitHub, проходит ``redact_secrets`` +
``redact_secret_values`` из ``scripts/common.py`` — и в md, и в PR. Перед
публикацией содержимое проверяется на остаточные секреты (fail-closed).

Merge PR хроники (``sync --merge``) идёт только через общий premerge gate
(``scripts/premerge_gate.py``): свежий meta-review на exact head SHA
sync-коммита, собранное evidence и pinned merge по этому SHA. Без gate-
конфига/evidence merge запрещён (fail-closed, PR остаётся открытым);
`require_native_ci=False`, потому что fah-chronicle — статичный контентный
репозиторий без CI. Аттестацию `harness/verify` хроника ставит сама — только
после подтверждённого свежего успешного meta-review на exact head SHA (как
scaffold для доверенного шаблона), а не безусловно.

Самодостаточен по стилю соседних скриптов: argparse, stdlib, GitHub-клиент
инжектится (в проде — ``scripts.common.GitHub``).

CLI::

    python scripts/chronicle.py day  --issue-repo o/fah-core --diary-issue 15 \
        --date 2026-12-07 --out chronicle
    python scripts/chronicle.py site --out chronicle
    python scripts/chronicle.py sync --out chronicle --repo o/fah-chronicle
"""
from __future__ import annotations

import argparse
import base64
import errno
import html
import json
import os
import re
import stat
import sys
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    GitHub,
    HarnessError,
    TARGETS_DIR,
    canonical_repo,
    TARGET_ALIAS_DRIFT,
    contains_secret_value,
    env,
    issue_labels,
    load_target,
    redact_secret_values,
    redact_secrets,
    target_alias,
    truthy,
)
from scripts.premerge_gate import (  # noqa: E402
    HARNESS_CONTEXT,
    REVIEW_MODE_MANUAL_CHANNEL,
    collect_premerge_inputs,
    dispatch_and_wait_meta_review,
    gate_block_error,
    gate_verdict,
    premerge_gate,
)
from scripts.daily import TEST_USER_MARKER, parse_test_user_fields  # noqa: E402
from scripts.repo_new import RepoError, _validate_full_name  # noqa: E402

DEFAULT_ISSUE_REPO = canonical_repo("core")
DEFAULT_DIARY_ISSUE = 15
DEFAULT_CHRONICLE_REPO = "fah-chronicle"
CHRONICLE_REPO_ENV = "HARNESS_CHRONICLE_REPO"
ISSUE_REPO_ENV = "HARNESS_ISSUE_REPO"
DIARY_ISSUE_ENV = "HARNESS_DIARY_ISSUE"
DEFAULT_SYNC_BRANCH = "harness/chronicle"

# Описание статуса harness/verify для хроники. Короткое (common.create_status
# режет до 140 символов), без секретов; фиксирует основание аттестации —
# свежий успешный meta-review на exact head SHA sync-коммита.
CHRONICLE_ATTEST_DESCRIPTION = (
    "harness chronicle: sync attested after fresh successful meta-review"
)

DONE_LABEL = "harness:done"
FAILED_LABEL = "harness:failed"

# Проект по умолчанию: харнес сам (target `core`). Всё, что не привязано
# к target-репо, попадает в его секцию.
TARGET_CORE_ALIAS = "core"

# Дрейф alias'ов: issue и вердикты тест-юзера могли пережить переименование
# репозитория (`oauth-worker` → `oauth-worker-tool`, legacy-лейбл
# `connection` по имени репо `fah-connection` → `integrations`). Карта живёт
# в scripts/common.py (TARGET_ALIAS_DRIFT) и общая для всех путей; здесь она
# не дублируется, чтобы соответствия не разъехались. Без канонизации один
# проект разъезжается на две секции хроники (в т.ч. фантомную с пустым repo).

# Маркер машинного блока в файле дня: сайт собирается из фактов, а не из
# разбора markdown (парсер markdown ломался бы на первой же правке формата).
#
# v2 (P4.6): факты сгруппированы по репозиториям (alias → задачи/провалы/
# вердикты). Старый маркер v1 остаётся в константе LEGACY_DAY_MARKER: уже
# опубликованные дни читаются как есть (история не переписывается), но шум
# (прогоны Actions, «дневной дайджест») на сайте больше не показывается.
DAY_MARKER = "<!-- chronicle-day v2 -->"
LEGACY_DAY_MARKER = "<!-- chronicle-day v1 -->"
# Маркер валиден только отдельной строкой: тот же текст внутри JSON-строки
# (например, в заголовке задачи) не должен разрезать машинный блок.
DAY_MARKER_RE = re.compile(
    r"^[^\S\n]*(?:%s|%s)[^\S\n]*$"
    % (re.escape(DAY_MARKER), re.escape(LEGACY_DAY_MARKER)),
    re.MULTILINE,
)
FACTS_VERSION = 2

DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
DAY_FILE_RE = re.compile(r"^(\d{4}-\d{2})/(\d{4}-\d{2}-\d{2})\.md$")
# Ссылка на issue строго вида https://github.com/<owner>/<repo>/issues/<n>.
# Всё остальное (относительные ссылки, gist, произвольный текст из дневника)
# считается ненадёжным и отбрасывается — выдуманных URL не бывает.
ISSUE_URL_RE = re.compile(
    r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/issues/(\d+)/?$"
)
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

# Управляемый sync'ем кусок дерева репозитория-хроники: только месячные
# файлы дня и index.html. Всё остальное (README владельца, workflow Pages)
# не трогаем — sync никогда не удаляет чужие файлы.
MANAGED_PATTERNS = (
    re.compile(r"^\d{4}-\d{2}/\d{4}-\d{2}-\d{2}\.md$"),
    re.compile(r"^index\.html$"),
)

ISSUE_LIMIT = 200

# Файлы дерева хроники пишет агент/прогон (недоверенный вход): реальный файл
# дня — единицы-десятки КБ, 4 МиБ с большим запасом. Лимит выровнен с
# scripts.common.MAX_JSON_BYTES и publish/prepare.MAX_META_BYTES (4 МиБ);
# больше — fail-closed HarnessError до чтения целиком (как _read_capped).
MAX_TREE_FILE_BYTES = 4 * 1024 * 1024
# Глубина JSON-блока фактов в файле дня: реальные факты — 3-5 уровней,
# 100 как scripts.decision_model.MAX_JSON_DEPTH и publish/prepare.MAX_STR_DEPTH.
# Глубже — блок отвергается до рендера (без RecursionError в недрах).
MAX_DAY_JSON_DEPTH = 100

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _read_regular_nofollow(
    path: Path, *, max_bytes: int = MAX_TREE_FILE_BYTES
) -> str | None:
    """Прочитать UTF-8 файл дерева без следования симлинку и с лимитом байт.

    ``rglob``/``is_file``/``read_text`` следуют симлинку и читают файл любого
    размера. Здесь lstat + O_NOFOLLOW + fstat(S_ISREG): симлинк (в т.ч.
    подменённый после проверки пути) или не обычный файл не открываются —
    возвращаем None (для обхода дерева это тот же skip, что у
    ``_is_safe_tree_path``). Слишком большой файл — fail-closed HarnessError
    до чтения целиком; повторная проверка длины ловит гонку роста после stat.
    """
    lst = os.lstat(path)
    if stat.S_ISLNK(lst.st_mode):
        return None
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOENT):
            # ELOOP — подмена на симлинк между lstat и open.
            return None
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if st.st_size > max_bytes:
            raise HarnessError(
                f"{path}: file too large ({st.st_size} bytes > {max_bytes}; fail-closed)"
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(max_bytes + 1)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) > max_bytes:
        raise HarnessError(
            f"{path}: file too large (> {max_bytes} bytes; fail-closed)"
        )
    return raw.decode("utf-8")


_MISSING = object()


def _json_too_deep(value: Any, limit: int = MAX_DAY_JSON_DEPTH) -> bool:
    """Итеративно: превышает ли JSON-значение depth-limit (как в prepare.py).

    Стек итераторов, а не узлов: память O(depth), а не O(width). Без
    рекурсии и без str()/repr() — на вложенной бомбе проверка дешёвая.
    """
    stack: list[tuple[Any, int]] = [(iter((value,)), 0)]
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


# --------------------------------------------------------------------- утилиты
def redact_text(text: Any) -> str:
    """Текст без секретов: env-значения + высоконадёжные паттерны."""
    return redact_secret_values(redact_secrets(str(text or "")))


def validate_day(value: str) -> str:
    """Нормализовать день в ``YYYY-MM-DD`` (пусто → сегодня, UTC)."""
    raw = str(value or "").strip()
    if not raw:
        return datetime.now(timezone.utc).date().isoformat()
    if not DAY_RE.match(raw):
        raise HarnessError(f"invalid date {value!r}; expected YYYY-MM-DD")
    try:
        date.fromisoformat(raw)
    except ValueError as exc:
        raise HarnessError(f"invalid date {value!r}: {exc}") from exc
    return raw


def _issue_number(issue: dict[str, Any]) -> int:
    try:
        return int(issue.get("number") or 0)
    except (TypeError, ValueError):
        return 0


# ------------------------------------------------------------------ разбор блока
def parse_merge_summary(body: str) -> dict[str, Any]:
    """Разобрать финальный блок «Сделано/Проверено/Осталось».

    Блок пишет ``core/publish/run.py`` (``merge_summary_block``) в комментарий
    ``## Harness: готово``. Разбор устойчив к отсутствию секций: недостающая
    секция → пустой список, а не исключение.

    Возвращает::

        {"done": [...], "verified": [...], "remaining": [...],
         "pr_url": "...", "merge_sha": "..."}
    """
    sections: dict[str, list[str]] = {"done": [], "verified": [], "remaining": []}
    aliases = {
        "сделано": "done",
        "проверено": "verified",
        "осталось": "remaining",
    }
    current: str | None = None
    for raw_line in str(body or "").splitlines():
        line = raw_line.strip()
        if line.startswith("### "):
            current = aliases.get(line[4:].strip().lower())
            continue
        # HTML-маркеры (progress/state) — не часть блока «Сделано/…».
        if line.startswith("<!--"):
            current = None
            continue
        if not line or current is None:
            continue
        if line.startswith(("- ", "* ")):
            sections[current].append(line[2:].strip())
        else:
            sections[current].append(line)

    pr_url = ""
    merge_sha = ""
    for item in sections["done"]:
        match = re.match(r"PR:\s*(\S+)(?:\s*\(`([0-9a-fA-F]+)`\))?", item)
        if match:
            pr_url = match.group(1) if match.group(1) != "—" else ""
            merge_sha = match.group(2) or ""
            break
    return {
        "done": sections["done"],
        "verified": sections["verified"],
        "remaining": sections["remaining"],
        "pr_url": pr_url,
        "merge_sha": merge_sha,
    }


def parse_failure_error(body: str) -> str:
    """Первая строка code-блока из секции «## Harness: ошибка»."""
    text = str(body or "")
    if "## Harness: ошибка" not in text:
        return ""
    in_code = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("```"):
            in_code = not in_code
            continue
        if in_code and line:
            return line
    return ""


def summarize_task(task: dict[str, Any]) -> str:
    """Одна человеческая строка по закрытой задаче (как в project_report.py)."""
    parts: list[str] = []
    pr_url = str(task.get("pr_url") or "")
    if pr_url:
        tail = pr_url.rstrip("/").rsplit("/", 1)[-1]
        label = f"PR {tail}" if tail.isdigit() else f"PR {pr_url}"
        sha = str(task.get("merge_sha") or "")
        parts.append(f"{label} ({sha})" if sha else label)
    else:
        parts.append("без PR")
    done = len(task.get("done") or [])
    verified = len(task.get("verified") or [])
    remaining = len(task.get("remaining") or [])
    parts.append(f"сделано: {done}, проверено: {verified}, осталось: {remaining}")
    return "; ".join(parts)


# ------------------------------------------------------------------- сбор фактов
def _safe_comments(gh: Any, repo: str, number: int) -> list[dict[str, Any]]:
    """Комментарии issue; ошибка API не роняет весь день."""
    try:
        return list(gh.issue_comments(repo, number) or [])
    except HarnessError:
        return []


EVENTS_MAX_PAGES = 10


def _safe_events(
    gh: Any, repo: str, number: int, *, max_pages: int = EVENTS_MAX_PAGES
) -> list[dict[str, Any]]:
    """События issue (label/closed/cross-reference) с датами.

    Это источник точной хронологии задачи: когда issue взяли в работу
    (``harness:active``), когда закрыли (``harness:done``) и когда
    появилась ссылка на PR. Ошибка API не роняет день — событий не будет.

    У долгой задачи событий бывает больше одной страницы, поэтому
    страницы докручиваются (``per_page=100``) до неполной/пустой или до
    ``max_pages``: иначе события после первой сотни терялись бы вместе с
    PR-ссылками и закрытием.
    """
    events: list[dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        try:
            raw = gh.get(
                f"/repos/{repo}/issues/{int(number)}/events"
                f"?per_page=100&page={page}"
            )
        except HarnessError:
            break
        if not isinstance(raw, list) or not raw:
            break
        events.extend(item for item in raw if isinstance(item, dict))
        if len(raw) < 100:
            break
    return events


def list_issues_by_label(
    gh: Any,
    repo: str,
    label: str,
    day: str,
    *,
    state: str = "all",
    limit: int = ISSUE_LIMIT,
    max_pages: int = 10,
) -> list[dict[str, Any]]:
    """Issue с меткой, обновлённые не раньше ``day - 1``.

    Граница ``since`` берётся с запасом (начало предыдущих суток): точная
    дата события проверяется по событиям issue, а ``updated_at`` может быть
    позже самого дня (например, PR-ссылка обновила issue на следующий день).

    Pull request'ы (тот же эндпоинт) отбрасываются.
    """
    margin = (date.fromisoformat(day) - timedelta(days=1)).isoformat() + "T00:00:00Z"
    collected: list[dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        query = urllib.parse.urlencode({
            "state": state,
            "labels": label,
            "since": margin,
            "sort": "updated",
            "direction": "asc",
            "per_page": "100",
            "page": str(page),
        })
        try:
            raw = gh.get(f"/repos/{repo}/issues?{query}") or []
        except HarnessError as exc:
            # Молчаливый break прятал сбой API: хроника выглядела пустой,
            # а причина не видна ни владельцу, ни в логах прогона.
            print(
                "chronicle: issues by label "
                f"{label!r} in {repo} not read: {redact_text(str(exc))}",
                file=sys.stderr,
            )
            break
        batch = [
            item for item in raw
            if isinstance(item, dict) and "pull_request" not in item
        ]
        collected.extend(batch)
        if len(raw) < 100 or len(collected) >= limit:
            break
    return collected[:limit]


def load_target_manifests() -> list[dict[str, Any]]:
    """Метаданные target-репозиториев из ``core/targets/*.yml``.

    Chronicle показывает владельцу «проект → что сделано», поэтому для
    каждого alias нужны: репозиторий, живая ссылка и родительское ишью.
    Битый манифест пропускается (хроника не должна падать из-за одного
    target'а) — но пустой список означает «секций нет».

    Отсутствие PyYAML — не «битый манифест», а сломанное окружение:
    молчаливый ``[]`` прятал бы все секции репозиториев. Поэтому это
    громкий ``HarnessError`` (P4.6 S1), а fail-soft остаётся только
    для пофайловых ошибок манифестов.
    """
    try:
        import yaml  # noqa: F401
    except ImportError as exc:
        raise HarnessError(
            "PyYAML is required (pip install -r requirements.txt)"
        ) from exc
    manifests: list[dict[str, Any]] = []
    for path in sorted(TARGETS_DIR.glob("*.yml")):
        alias = path.stem
        try:
            data = load_target(alias)
        except HarnessError as exc:
            # load_target тоже маппит ImportError yaml в HarnessError —
            # такой случай нельзя глотать как битый отдельный манифест.
            if "PyYAML" in str(exc):
                raise
            continue
        deployment = data.get("deployment")
        live_url = ""
        if isinstance(deployment, dict):
            live_url = str(deployment.get("url") or "")
        try:
            founding_issue = int(data.get("founding_issue") or 0)
        except (TypeError, ValueError):
            founding_issue = 0
        manifests.append({
            "alias": str(data.get("alias") or alias),
            "repo": str(data.get("repo") or ""),
            "live_url": live_url,
            "founding_issue": founding_issue,
        })
    return manifests


def canonical_alias(alias: str, known: Any = None) -> str:
    """Каноническое имя alias'а: дрейф после переименования → имя проекта.

    ``known`` — известные alias'ы (target-манифесты + ``core``). Канон из
    ``TARGET_ALIAS_DRIFT`` применяется только если он есть в ``known``: иначе
    старый alias остаётся как есть, чтобы проект не пропал из хроники.
    """
    alias = str(alias or "").strip()
    if not alias:
        return ""
    canonical = TARGET_ALIAS_DRIFT.get(alias, alias)
    if canonical == alias:
        return alias
    known_set = {str(item) for item in (known or ()) if item}
    if known_set and canonical not in known_set:
        return alias
    return canonical


def _issue_group_alias(issue: dict[str, Any], known: Any = None) -> str:
    """Alias проекта, которому принадлежит issue.

    Основной источник — лейбл ``target:<alias>`` (его ставит test-юзер и
    dispatch). Fallback — префикс ``[alias]`` в заголовке: так же, как
    ``scripts/dispatch.py``, — чтобы старые issue, созданные до появления
    лейбла, не терялись.

    Префикс считается проектом только если alias есть в ``known``
    (target-манифесты + ``core``) или канонизируется в известный: служебные
    маркеры вроде ``[smoke]`` и неизвестные префиксы не создают фантомных
    секций, а попадают в секцию ``core``.
    """
    alias = target_alias(issue_labels(issue))
    if alias:
        return alias
    match = re.match(r"\s*\[([a-z0-9_-]+)\]", str(issue.get("title") or ""), re.IGNORECASE)
    if match:
        prefix = match.group(1).lower()
        known_set = {str(item) for item in (known or ()) if item}
        if (
            not known_set
            or prefix in known_set
            or canonical_alias(prefix, known_set) in known_set
        ):
            return prefix
    return TARGET_CORE_ALIAS


def _event_rows(
    issue: dict[str, Any],
    events: list[dict[str, Any]],
    day: str,
) -> list[dict[str, Any]]:
    """События задачи за конкретный день — то, что интересует владельца.

    Отбрасывается весь фоновый шум: heartbeat прогресса, служебные
    комментарии, повторные пины диспетчера. Остаются только факты
    жизненного цикла: создана, взята в работу, PR, merge, закрытие.
    """
    labels = set(issue_labels(issue))
    rows: list[dict[str, Any]] = []
    merges: dict[str, dict[str, Any]] = {}

    def add_merge(at: str, url: str, title: str) -> None:
        """Merge-строка дня с дедупом по времени и PR-ссылке.

        Один и тот же PR может быть виден и как ``merged``-событие, и как
        ``merged_at`` cross-reference'а, и сослаться несколько раз — в
        хронике merge должен быть одной строкой.
        """
        if at[:10] != day:
            return
        if url and any(str(item.get("url") or "") == url for item in merges.values()):
            return
        for existing in merges.values():
            if str(existing.get("at") or "") != at:
                continue
            if url and not existing.get("url"):
                existing["url"] = url
                existing["title"] = title
            return
        merges[url or at] = {"kind": "merge", "at": at, "url": url, "title": title}

    created_at = str(issue.get("created_at") or "")
    if created_at[:10] == day:
        rows.append({"kind": "создана", "at": created_at, "url": str(issue.get("html_url") or "")})
    for event in events:
        at = str(event.get("created_at") or "")
        name = str(event.get("event") or "")
        label = str((event.get("label") or {}).get("name") or "")
        source = (event.get("source") or {}).get("issue") or {}
        pull = source.get("pull_request") if name == "cross-referenced" else None
        title = redact_text(str(source.get("title") or "")) if pull else ""
        url = str(source.get("html_url") or "") if pull else ""
        # Merge датируется ``merged_at``, а не днём cross-reference: PR мог
        # быть сослан вчера, а смержен сегодня. Поэтому merge проверяется
        # до фильтра по дню самого события.
        if pull:
            merged_at = str(
                (pull if isinstance(pull, dict) else {}).get("merged_at") or ""
            )
            add_merge(merged_at, url, title)
        if at[:10] != day:
            continue
        if name == "labeled":
            if label == "harness:active":
                rows.append({"kind": "взята в работу", "at": at, "url": ""})
            elif label in ("harness:task", "harness:continue"):
                rows.append({"kind": "в очередь", "at": at, "url": ""})
            elif label == "harness:done":
                rows.append({"kind": "закрыта", "at": at, "url": ""})
            elif label == "harness:failed":
                rows.append({"kind": "провал", "at": at, "url": ""})
        elif name == "closed":
            kind = "закрыта" if "harness:done" in labels else "закрыта"
            rows.append({"kind": kind, "at": at, "url": ""})
        elif name == "cross-referenced":
            if not pull:
                continue
            rows.append({"kind": "PR", "at": at, "url": url, "title": title})
        elif name == "merged":
            # Timeline issue может содержать merged-событие PR напрямую.
            add_merge(at, "", "")
    rows.extend(merges.values())
    rows.sort(key=lambda item: (str(item.get("at") or ""), str(item.get("kind") or "")))
    return rows


def _task_status(rows: list[dict[str, Any]], issue: dict[str, Any]) -> str:
    """Итоговый статус задачи по её событиям."""
    kinds = [str(row.get("kind") or "") for row in rows]
    labels = set(issue_labels(issue))
    # При обеих метках (`harness:done` + `harness:failed`) приоритет у
    # `done` — как в дневном дайджесте (scripts/daily.py). Иначе один и тот
    # же issue в хронике был бы провалом, а в дайджесте — успехом
    # (согласованность отчётов, P4.3).
    if "закрыта" in kinds or "harness:done" in labels:
        return "закрыта"
    if "harness:failed" in labels:
        return "провал"
    if "merge" in kinds:
        return "смержена"
    if "PR" in kinds:
        return "PR"
    if "взята в работу" in kinds:
        return "в работе"
    if "в очередь" in kinds:
        return "в очереди"
    if "создана" in kinds:
        return "создана"
    return "в работе"


def collect_day_facts(
    gh: Any,
    *,
    issue_repo: str,
    diary_issue: int | None = DEFAULT_DIARY_ISSUE,
    day: str,
    issue_limit: int = ISSUE_LIMIT,
    targets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Собрать факты одного дня, сгруппированные по репозиториям.

    Возвращает словарь::

        {"version": 2, "date": "2026-12-08", "issue_repo": "...",
         "diary_issue": 15,
         "repos": [{"alias": "sandbox", "repo": "owner/name",
                    "live_url": "...", "founding_issue": 13,
                    "tasks": [...], "failures": [...], "verdicts": [...]}]}

    Без фонового шума: прогонов Actions, «дневного дайджеста» и прочих
    комментариев дневника в фактах нет вообще. Ошибка чтения одного issue
    не роняет день: такой issue просто не попадает в отчёт (fail-soft, как
    в ``scripts/daily.py``).
    """
    day = validate_day(day)
    manifests = list(targets) if targets is not None else load_target_manifests()

    groups: dict[str, dict[str, Any]] = {}
    for manifest in manifests:
        alias = str(manifest.get("alias") or "")
        if not alias:
            continue
        groups[alias] = {
            "alias": alias,
            "repo": str(manifest.get("repo") or ""),
            "live_url": str(manifest.get("live_url") or ""),
            "founding_issue": int(manifest.get("founding_issue") or 0),
            "tasks": [],
            "failures": [],
            "verdicts": [],
        }
    if TARGET_CORE_ALIAS not in groups:
        groups[TARGET_CORE_ALIAS] = {
            "alias": TARGET_CORE_ALIAS,
            "repo": issue_repo,
            "live_url": "",
            "founding_issue": 0,
            "tasks": [],
            "failures": [],
            "verdicts": [],
        }
    # Канонические имена проектов для склейки дрейфа alias'ов.
    known_aliases = set(groups)

    # Кандидаты: issue по меткам проектов и по служебным меткам харнеса.
    labels_to_query: list[str] = [f"target:{alias}" for alias in sorted(groups)]
    # Старые имена проектов тоже запрашиваем: issue с `target:oauth-worker`
    # должны попасть в каноническую секцию, а не потеряться.
    labels_to_query += [
        f"target:{legacy}" for legacy, canonical in sorted(TARGET_ALIAS_DRIFT.items())
        if canonical in groups
    ]
    labels_to_query += [
        DONE_LABEL, FAILED_LABEL, "harness:task", "harness:active",
        "harness:backlog", "harness:continue",
    ]
    issues: dict[int, dict[str, Any]] = {}
    for label in labels_to_query:
        for issue in list_issues_by_label(gh, issue_repo, label, day, limit=issue_limit):
            number = _issue_number(issue)
            if number:
                issues.setdefault(number, issue)
    # Кандидатов может быть много (история issue одного проекта), а на
    # каждый нужны события. Режем список по времени обновления: свежие
    # события дня важнее старых.
    if len(issues) > issue_limit:
        ordered = sorted(
            issues.items(),
            key=lambda item: str(item[1].get("updated_at") or ""),
            reverse=True,
        )
        issues = dict(ordered[:issue_limit])

    for number in sorted(issues):
        issue = issues[number]
        alias = canonical_alias(_issue_group_alias(issue, known_aliases), known_aliases)
        group = groups.setdefault(alias, {
            "alias": alias,
            "repo": "",
            "live_url": "",
            "founding_issue": 0,
            "tasks": [],
            "failures": [],
            "verdicts": [],
        })
        comments = _safe_comments(gh, issue_repo, number)
        events = _safe_events(gh, issue_repo, number)
        rows = _event_rows(issue, events, day)
        labels = set(issue_labels(issue))

        summary: dict[str, Any] = {}
        for comment in reversed(comments):
            body = str(comment.get("body") or "")
            if "### Сделано" in body:
                summary = parse_merge_summary(body)
                break
        error = ""
        for comment in reversed(comments):
            error = parse_failure_error(str(comment.get("body") or ""))
            if error:
                break

        closed_at = str(issue.get("closed_at") or "")
        is_failed = FAILED_LABEL in labels
        is_done = DONE_LABEL in labels
        # Метки могут стоять одновременно: задача падала и позже закрылась.
        # Приоритет у `harness:done` (как в scripts/daily.py), иначе хроника
        # называла бы провалом то, что дайджест считает успехом (P4.3).
        if is_done:
            is_failed = False
        touched = bool(rows) or closed_at[:10] == day
        if not touched:
            continue

        if is_failed:
            group["failures"].append({
                "number": number,
                "title": redact_text(issue.get("title") or ""),
                "url": str(issue.get("html_url") or ""),
                "closed_at": closed_at,
                "error": redact_text(error),
            })
            continue

        pr_url = str(summary.get("pr_url") or "")
        if not pr_url:
            for row in rows:
                if row.get("kind") == "PR" and row.get("url"):
                    pr_url = str(row["url"])
                    break
        task = {
            "number": number,
            "title": redact_text(issue.get("title") or ""),
            "url": str(issue.get("html_url") or ""),
            "created_at": str(issue.get("created_at") or ""),
            "closed_at": closed_at,
            "status": _task_status(rows, issue),
            "events": rows,
            "done": [redact_text(x) for x in summary.get("done") or []],
            "verified": [redact_text(x) for x in summary.get("verified") or []],
            "remaining": [redact_text(x) for x in summary.get("remaining") or []],
            "pr_url": pr_url,
            "merge_sha": str(summary.get("merge_sha") or ""),
            "is_done": is_done,
        }
        task["summary"] = summarize_task(task)
        group["tasks"].append(task)

    for group in groups.values():
        group["tasks"].sort(key=lambda item: (str(item.get("created_at") or ""), item["number"]))
        group["failures"].sort(key=lambda item: (str(item.get("closed_at") or ""), item["number"]))

    # Вердикты тестирующего юзера — по проекту (поле «Проект»).
    if diary_issue:
        for comment in _safe_comments(gh, issue_repo, int(diary_issue)):
            body = str(comment.get("body") or "")
            created_at = str(comment.get("created_at") or "")
            if created_at[:10] != day or TEST_USER_MARKER not in body:
                continue
            fields = {
                key: redact_text(value)
                for key, value in parse_test_user_fields(body).items()
            }
            project = str(fields.get("project") or "").strip()
            alias = canonical_alias(project or TARGET_CORE_ALIAS, known_aliases)
            group = groups.setdefault(alias, {
                "alias": alias,
                "repo": "",
                "live_url": "",
                "founding_issue": 0,
                "tasks": [],
                "failures": [],
                "verdicts": [],
            })
            verdict = {
                "at": created_at,
                "url": str(comment.get("html_url") or ""),
                "summary": ", ".join(
                    f"{key}={value}" for key, value in fields.items() if value
                ),
            }
            verdict.update(fields)
            # Ссылка на issue, где опубликован вердикт: сначала из самой
            # сводки («- Ишью: …»), иначе — родительское ишью проекта.
            verdict["issue_url"] = verdict_issue_url(
                verdict,
                founding_issue=int(group.get("founding_issue") or 0),
                issue_repo=issue_repo,
            )
            group["verdicts"].append(verdict)
    for group in groups.values():
        group["verdicts"].sort(key=lambda item: str(item.get("at") or ""))

    # Пустые секции в день не попадают: в файле дня остаются только
    # репозитории, где в этот день что-то происходило. Иначе каждый день
    # раздувался бы пустыми «Задачи — / Провалы — / Вердикты —».
    repos = [
        group for group in groups.values()
        if group["tasks"] or group["failures"] or group["verdicts"]
    ]

    return {
        "version": FACTS_VERSION,
        "date": day,
        "issue_repo": issue_repo,
        "diary_issue": int(diary_issue or 0),
        "repos": sorted(repos, key=lambda group: group["alias"]),
        "audit": audit_facts(
            gh, day=day, issue_repo=issue_repo, diary_issue=int(diary_issue or 0)
        ),
    }


def audit_facts(
    gh: Any, *, day: str, issue_repo: str, diary_issue: int = DEFAULT_DIARY_ISSUE
) -> dict[str, Any]:
    """A6-аудит — автоматически в хронике, без ручных запусков (P4.6).

    Лёгкая версия audit_autonomy: cap-нарушения и kernel-push за 7 дней.
    Любая ошибка — пустой факт со статусом ``error`` (и ``passed: false``):
    хроника не падает, но ошибка аудита не маскируется под PASS.
    """
    try:
        from scripts import audit_autonomy  # локальный импорт: тяжёлый модуль
        report = audit_autonomy.audit(
            gh, days=7, now=datetime.now(timezone.utc), diary_issue=diary_issue,
            issue_repo=issue_repo,
        )
        # Ошибка внутри audit_autonomy (status=error/error/passed=false) не
        # должна теряться при свёртке в факты дня: иначе старый/частичный отчёт
        # с passed=True и ошибкой выглядел бы как PASS. Пробрасываем error и
        # status как есть, passed — только если ошибки нет.
        status = str(report.get("status") or "ok")
        error = str(report.get("error") or "")
        if status == "error" or error:
            status = "error"
            passed = False
        else:
            passed = bool(report.get("passed"))
        result: dict[str, Any] = {
            "status": status,
            "cap_violations": report.get("cap_violations") or [],
            "kernel_pushes": report.get("kernel_pushes") or [],
            "passed": passed,
        }
        if error:
            result["error"] = redact_text(error)[:200]
        return result
    except Exception as exc:  # noqa: BLE001 — аудит не должен ронять хронику
        return {
            "status": "error",
            # redact до усечения: секрет, наезжающий на границу [:200],
            # иначе остаётся в префиксе частично (и уходит в md файла дня).
            "error": redact_text(str(exc))[:200],
            "cap_violations": [],
            "kernel_pushes": [],
            "passed": False,
        }


def _audit_badge(audit: dict[str, Any]) -> str:
    """Бейдж аудита: PASS / FAIL / ОШИБКА (ошибка аудита ≠ провал проверки).

    Fail-closed: при ``status == "error"`` или непустом ``error`` бейдж —
    всегда «ОШИБКА», даже если старые/частичные факты сохранили
    ``passed: true``. Один и тот же бейдж в файле дня (md) и на сайте.
    """
    status = str(audit.get("status") or "")
    if status == "error" or audit.get("error"):
        return "ОШИБКА"
    if audit.get("passed"):
        return "PASS"
    return "FAIL"


# --------------------------------------------------------------------- рендер md
_MD_URL_UNSAFE_RE = re.compile(r'[\x00-\x20<>"()\\`]')


def _safe_str(value: Any) -> str:
    """Безопасная строка для рендера: None → "", ValueError → «…».

    Факты дня — JSON из файла дня (внешнее дерево): гигантский int внутри
    значения/контейнера не должен ронять render_site/render_day_markdown
    ValueError'ом из int→str.
    """
    if value is None:
        return ""
    try:
        return str(value)
    except (TypeError, ValueError):
        return "…"


def _safe_int(value: Any) -> int:
    """Целый из недоверенных фактов: мусор/huge-int → 0."""
    if isinstance(value, bool):
        return 0
    try:
        number = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    return number if 0 <= number < 10 ** 18 else 0


def _dict_items(value: Any) -> list[dict[str, Any]]:
    """Только dict-элементы списка (не-dict в фактах не роняет рендер)."""
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in value if isinstance(item, dict)]


def _list_items(value: Any) -> list[Any]:
    """Список для рендера: list/tuple → как есть, иное → []."""
    return list(value) if isinstance(value, (list, tuple)) else []


def _md_esc(text: Any) -> str:
    """Экранировать HTML-метасимволы в markdown-файле дня.

    Файлы дней рендерит GitHub Pages (Jekyll) как markdown с raw HTML без
    санитайза: ``<img src=x onerror=...>`` в заголовке issue или тексте
    ошибки исполнился бы на странице дня. Экранируем только ``<``/``>``/``&``:
    обычный текст (без них) остаётся байт-в-байт, а markdown-структура,
    ссылки и списки не ломаются.
    """
    return (
        _safe_str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _md_url(url: Any) -> str:
    """URL для markdown-ссылки/текста: опасные символы percent-encode.

    Нормальный URL не меняется байт-в-байт; ``)``/пробел/``<``/``>``/``"``
    и управляющие символы кодируются, чтобы не разорвать ``[label](url)``
    и не внести raw HTML.
    """
    raw = _safe_str(url).strip()
    return _MD_URL_UNSAFE_RE.sub(
        lambda match: urllib.parse.quote(match.group(0), safe=""), raw
    )


def _md_cell(value: Any) -> str:
    """Текст ячейки markdown-таблицы: html-escape + защита разделителя ``|``."""
    return _md_esc(value).replace("|", "&#124;")


def _bullets(items: list[str], *, empty: str = "—") -> list[str]:
    if not items:
        return [empty]
    return [f"- {item}" for item in items]


def _repo_title(group: dict[str, Any]) -> str:
    """Заголовок секции репозитория: alias + полное имя."""
    alias_raw = str(group.get("alias") or "")
    repo_raw = str(group.get("repo") or "")
    alias = _md_esc(alias_raw)
    repo = _md_esc(repo_raw)
    if repo_raw and repo_raw != alias_raw:
        return f"{alias} (`{repo}`)"
    return alias or "core"


def render_repo_markdown(group: dict[str, Any], issue_repo: str = "") -> list[str]:
    """Markdown одной секции репозитория (задачи, провалы, вердикты)."""
    alias = str(group.get("alias") or TARGET_CORE_ALIAS)
    lines: list[str] = [f"## {_repo_title(group)}", ""]
    live_url = _md_url(group.get("live_url") or "")
    founding_issue = _safe_int(group.get("founding_issue"))
    meta: list[str] = []
    if live_url:
        meta.append(f"живой сайт: {live_url}")
    if founding_issue:
        meta.append(f"родительское ишью: #{founding_issue}")
    if meta:
        lines.append("_" + " · ".join(meta) + "_")
        lines.append("")

    tasks = _dict_items(group.get("tasks"))
    lines.extend(["### Задачи", ""])
    if tasks:
        for task in tasks:
            title = f"#{_md_esc(task.get('number'))} {_md_esc(task.get('title') or '')}".rstrip()
            lines.append(f"#### {title}")
            lines.append("")
            lines.append(f"- Issue: {_md_url(task.get('url') or '') or '—'}")
            lines.append(f"- Статус: {_md_esc(task.get('status') or '—')}")
            if task.get("pr_url"):
                sha = f" (`{_md_esc(task['merge_sha'])}`)" if task.get("merge_sha") else ""
                lines.append(f"- PR: {_md_url(task['pr_url'])}{sha}")
            events = _dict_items(task.get("events"))
            if events:
                trail = " → ".join(
                    f"{_md_esc(event.get('kind') or '')} "
                    f"{_md_esc(str(event.get('at') or '')[:16])}"
                    for event in events
                )
                lines.append(f"- События: {trail}")
            lines.append(f"- Итог: {_md_esc(task.get('summary') or '—')}")
            lines.append("")
            lines.append("**Сделано**")
            lines.append("")
            lines.extend(_bullets([_md_esc(item) for item in _list_items(task.get("done"))]))
            lines.append("")
            lines.append("**Проверено**")
            lines.append("")
            lines.extend(_bullets([_md_esc(item) for item in _list_items(task.get("verified"))]))
            lines.append("")
            lines.append("**Осталось**")
            lines.append("")
            lines.extend(_bullets([_md_esc(item) for item in _list_items(task.get("remaining"))]))
            lines.append("")
    else:
        lines.extend(["—", ""])

    lines.extend(["### Провалы и найденные баги", ""])
    failures = _dict_items(group.get("failures"))
    if failures:
        for failure in failures:
            lines.append(
                f"#### #{_md_esc(failure.get('number'))} {_md_esc(failure.get('title') or '')}".rstrip()
            )
            lines.append("")
            lines.append(f"- Issue: {_md_url(failure.get('url') or '') or '—'}")
            lines.append(f"- Ошибка: {_md_esc(failure.get('error') or '—')}")
            lines.append("")
    else:
        lines.extend(["—", ""])

    lines.extend(["### Вердикты тестирующего юзера", ""])
    verdicts = _dict_items(group.get("verdicts"))
    if verdicts:
        lines.append("| вердикт | расхождений | задач | ссылка |")
        lines.append("|---|---|---|---|")
        for verdict in verdicts:
            issue_url = verdict_issue_url(
                verdict,
                founding_issue=_safe_int(group.get("founding_issue")),
                issue_repo=issue_repo,
            )
            ref = _issue_ref(issue_url)
            link = f"[{_md_esc(ref)}]({_md_url(issue_url)})" if issue_url else "—"
            lines.append(
                f"| {_md_cell(verdict.get('verdict') or '—')} "
                f"| {_md_cell(verdict.get('mismatches') or '—')} "
                f"| {_md_cell(verdict.get('tasks') or '—')} | {link} |"
            )
        lines.append("")
    else:
        lines.extend(["—", ""])
    return lines


def render_day_markdown(facts: dict[str, Any]) -> str:
    """Markdown файла дня. Детерминирован: одинаковые факты → одинаковый текст.

    Структура v2: секция на каждый репозиторий, внутри — его задачи,
    провалы и вердикты тест-юзера. Фонового шума (прогоны Actions,
    «дневной дайджест») в файле нет.
    """
    day = _safe_str(facts.get("date"))
    issue_repo = _safe_str(facts.get("issue_repo"))
    diary_issue = _safe_int(facts.get("diary_issue"))
    lines: list[str] = [
        f"# Хроника {day}",
        "",
        f"_Источник: `{_md_esc(issue_repo)}`, дневник #{diary_issue}. Файл генерируется "
        "автоматически (`core/scripts/chronicle.py day`) — руками не правится._",
        "",
    ]

    repos = _dict_items(facts.get("repos"))
    if repos:
        for group in repos:
            lines.extend(render_repo_markdown(group, issue_repo=issue_repo))
    else:
        lines.extend(["## Проекты", "", "—", ""])

    # A6-аудит — автоматически в хронике (без ручных запусков).
    audit = facts.get("audit") or {}
    if audit:
        lines.extend(["## Аудит автономии", ""])
        lines.append(f"- Итог за 7 дней: **{_audit_badge(audit)}**")
        caps = audit.get("cap_violations") or []
        lines.append(f"- cap-нарушений: {len(caps)}")
        for item in caps:
            lines.append(
                f"  - {_md_esc(item.get('date'))} {_md_esc(item.get('project'))}: "
                f"{_md_esc(item.get('count'))}/день"
            )
        pushes = audit.get("kernel_pushes") or []
        lines.append(f"- kernel-push вне PR: {len(pushes)}")
        for item in pushes:
            lines.append(
                f"  - {_md_esc(item.get('repo'))} {_md_esc(item.get('sha'))} "
                f"{_md_esc(item.get('date'))}"
            )
        if audit.get("error"):
            lines.append(f"- ошибка аудита: {_md_esc(audit['error'])}")
        lines.append("")

    lines.append(DAY_MARKER)
    lines.append("")
    # Машинный JSON-блок: сырые данные (title/error) не html-экранируем, иначе
    # сломается parse_day_file/json; но если в данных есть ```, обычный fence
    # закрылся бы раньше времени и остаток JSON стал бы markdown/HTML. Поэтому
    # длина забора больше любого run'а обратных кавычек в payload.
    payload = json.dumps(facts, ensure_ascii=False, indent=2, sort_keys=True)
    fence_len = max(3, max((len(m.group(0)) for m in re.finditer(r"`+", payload)), default=0) + 1)
    fence = "`" * fence_len
    lines.append(f"{fence}json")
    lines.append(payload)
    lines.append(fence)
    lines.append("")
    return "\n".join(lines)


def day_path(root: Path, day: str) -> Path:
    """Путь файла дня в дереве: ``YYYY-MM/YYYY-MM-DD.md``."""
    day = validate_day(day)
    return Path(root) / day[:7] / f"{day}.md"


def write_day(root: Path, facts: dict[str, Any]) -> Path:
    """Записать (перезаписать) файл дня. Повторный запуск обновляет файл."""
    path = day_path(root, str(facts.get("date") or ""))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_day_markdown(facts), encoding="utf-8")
    return path


def parse_day_file(path: Path) -> tuple[str, dict[str, Any] | None, str]:
    """Прочитать файл дня: (дата, факты из json-блока, сырой текст).

    Поддерживаются оба маркера: ``v2`` (текущий формат, факты по
    репозиториям) и ``v1`` (уже опубликованные дни — их история не
    переписывается, а сайт продолжает их показывать).
    """
    raw = _read_regular_nofollow(Path(path))
    if raw is None:
        raise HarnessError(f"{path}: not a regular file (symlink rejected; fail-closed)")
    day = Path(path).stem
    haystack = raw
    matches = list(DAY_MARKER_RE.finditer(haystack))
    if not matches:
        return day, None, raw
    # Берём последний валидный маркер в haystack: цитата старого маркера в теле
    # дня или несколько маркеров в одном файле не перебивают актуальный блок.
    # JSONDecoder читает ровно один объект и знает границы строк: ``` внутри
    # JSON не обрезает payload, а текст после closing fence (есть у части v1)
    # не попадает в json.loads. Closing fence обязателен, но не обязан быть EOF.
    for marker in reversed(matches):
        payload = haystack[marker.end():]
        opening = re.search(r"(?m)^[^\S\r\n]*(`{3,})json[^\S\r\n]*\r?\n", payload)
        if not opening:
            continue
        fence_len = len(opening.group(1))
        start = opening.end() + len(re.match(r"\s*", payload[opening.end():]).group(0))
        try:
            facts, end = json.JSONDecoder().raw_decode(payload, start)
        except (ValueError, RecursionError):
            # ValueError покрывает JSONDecodeError и лимит 4300 цифр у int;
            # RecursionError — глубокая вложенность: блок невалиден, не падаем.
            continue
        if not isinstance(facts, dict):
            continue
        if _json_too_deep(facts):
            continue
        if not re.match(
            r"\s*`{%d,}[^\S\r\n]*(?:\r?\n|$)" % fence_len, payload[end:]
        ):
            continue
        return day, facts, raw
    return day, None, raw


# ------------------------------------------------------------------------ сайт
def _esc(text: Any) -> str:
    return html.escape(_safe_str(text), quote=True)


def _link(url: str, label: str = "") -> str:
    if not url:
        return "—"
    return f'<a href="{_esc(url)}">{_esc(label or url)}</a>'


def valid_issue_url(url: Any) -> str:
    """Нормализовать ссылку на issue или вернуть ``""``, если она ненадёжна."""
    match = ISSUE_URL_RE.match(str(url or "").strip())
    if not match:
        return ""
    return f"https://github.com/{match.group(1)}/{match.group(2)}/issues/{int(match.group(3))}"


def verdict_issue_url(
    verdict: dict[str, Any],
    *,
    founding_issue: int = 0,
    issue_repo: str = "",
) -> str:
    """Куда вести ссылку вердикта тест-юзера.

    Сначала — поле ``Ишью`` из самой сводки тест-юзера (дневник,
    ``parse_test_user_fields``): это номер issue, в котором вердикт
    опубликован (например, fain#25 или саб-issue). Если его нет или он не
    похож на ссылку GitHub-issue — родительское (учредительное) ишью
    проекта из манифеста (``founding_issue`` живёт в ``issue_repo``).
    Если и его нет — ``""``: лучше никакой ссылки, чем выдуманная.
    """
    url = valid_issue_url(verdict.get("issue_url"))
    if url:
        return url
    try:
        founding = int(founding_issue or 0)
    except (TypeError, ValueError, OverflowError):
        founding = 0
    repo = str(issue_repo or "").strip()
    if founding > 0 and REPO_SLUG_RE.match(repo):
        return f"https://github.com/{repo}/issues/{founding}"
    return ""


def _issue_ref(url: str) -> str:
    """``#13`` из валидной ссылки на issue (для подписи ссылки)."""
    match = ISSUE_URL_RE.match(str(url or ""))
    return f"#{int(match.group(3))}" if match else ""


def day_repos(
    entry: dict[str, Any], *, known: Any = None
) -> list[dict[str, Any]]:
    """Секции репозиториев одного дня.

    v2-файлы уже сгруппированы по репозиториям. Старые (v1) дни приводим
    к тому же виду: задачи и провалы относятся к fah-core, вердикты
    раскладываются по проекту из поля «Проект» (пусто → core), пустые
    группы отбрасываются, порядок групп — по alias. Фоновые разделы
    (прогоны Actions, «дневной дайджест») не переносятся — владельцу они
    не нужны, и в новых днях их нет.
    """
    facts = entry.get("facts")
    if not facts:
        return []
    repos = facts.get("repos")
    if isinstance(repos, list):
        return [group for group in repos if isinstance(group, dict)]
    tasks = _dict_items(facts.get("tasks"))
    failures = _dict_items(facts.get("failures"))
    verdicts = _dict_items(facts.get("verdicts"))
    if not tasks and not failures and not verdicts:
        return []
    # v1: задачи и провалы относятся к fah-core (v1 не знал про проекты),
    # а вердикты тест-юзера раскладываем по проекту из поля «Проект»
    # (пусто → core). Пустые группы отбрасываем, порядок — по alias.
    groups: dict[str, dict[str, Any]] = {}

    def _group(alias: str) -> dict[str, Any]:
        return groups.setdefault(alias, {
            "alias": alias,
            "repo": str(facts.get("issue_repo") or "") if alias == TARGET_CORE_ALIAS else "",
            "live_url": "",
            "founding_issue": 0,
            "tasks": [],
            "failures": [],
            "verdicts": [],
        })

    if tasks or failures:
        core = _group(TARGET_CORE_ALIAS)
        core["tasks"] = tasks
        core["failures"] = failures
    for verdict in verdicts:
        if not isinstance(verdict, dict):
            continue
        project = str(verdict.get("project") or "").strip() or TARGET_CORE_ALIAS
        alias = canonical_alias(project, known)
        _group(alias)["verdicts"].append(verdict)
    groups = {
        alias: group for alias, group in groups.items()
        if group["tasks"] or group["failures"] or group["verdicts"]
    }
    return [groups[alias] for alias in sorted(groups)]


def render_site(days: list[dict[str, Any]], *, known: Any = None) -> str:
    """Единый статический ``index.html``: репозитории → дни + поиск.

    ``days`` — список словарей ``{"date", "facts", "raw"}`` (см.
    ``parse_day_file``). Внешних зависимостей нет: CSS и JS встроены, поиск —
    фильтрация карточек по тексту. Фонового шума (прогоны Actions,
    комментарии дневника) на сайте нет.
    """
    # Репозитории → дни: индексируем факты по alias'у.
    # Аудит один на день: показываем его только в первой (по порядку
    # репозиториев) карточке этого дня, иначе он дублировался бы в каждой
    # секции репозитория.
    audit_shown: set[str] = set()
    repo_days: dict[str, list[dict[str, Any]]] = {}
    repo_meta: dict[str, dict[str, Any]] = {}
    for entry in days:
        for group in day_repos(entry, known=known):
            alias = str(group.get("alias") or TARGET_CORE_ALIAS)
            repo_meta.setdefault(alias, group)
            repo_days.setdefault(alias, []).append({
                "date": str(entry.get("date") or ""),
                "group": group,
                "facts": entry.get("facts") or {},
                "raw": str(entry.get("raw") or ""),
            })
    repo_order = sorted(repo_days)
    for alias in repo_order:
        repo_days[alias].sort(key=lambda item: item["date"], reverse=True)

    nav_items: list[str] = []
    for alias in repo_order:
        meta = repo_meta.get(alias) or {}
        entries = repo_days[alias]
        links = " · ".join(
            _link(f"#d-{_esc(alias)}-{_esc(item['date'])}", item["date"]) for item in entries
        )
        nav_items.append(
            f'<li><a class="repo" href="#r-{_esc(alias)}">{_esc(alias)}</a> '
            f'<span class="days">{links}</span></li>'
        )

    body: list[str] = []
    total_tasks = 0
    total_verdicts = 0
    total_failures = 0
    for alias in repo_order:
        meta = repo_meta.get(alias) or {}
        body.append(f'<section class="repo-block" id="r-{_esc(alias)}">')
        title = alias
        repo = str(meta.get("repo") or "")
        if repo and repo != alias:
            title = f"{alias} — {repo}"
        body.append(f"<h2>{_esc(title)}</h2>")
        extra: list[str] = []
        live_url = str(meta.get("live_url") or "")
        if live_url:
            extra.append(_link(live_url, "живой сайт"))
        founding_issue = _safe_int(meta.get("founding_issue"))
        if founding_issue:
            extra.append(f"родительское ишью: #{founding_issue}")
        if extra:
            body.append(f'<p class="meta">{" · ".join(extra)}</p>')
        for item in repo_days[alias]:
            date = str(item.get("date") or "")
            show_audit = date not in audit_shown
            if (item.get("facts") or {}).get("audit"):
                audit_shown.add(date)
            body.extend(_render_day_card(alias, item, show_audit=show_audit))
            group = item["group"]
            total_tasks += len(group.get("tasks") or [])
            total_verdicts += len(group.get("verdicts") or [])
            total_failures += len(group.get("failures") or [])
        body.append("</section>")

    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Хроника harness</title>
<style>
:root {{ color-scheme: light dark; }}
* {{ box-sizing: border-box; }}
body {{ margin: 0; padding: 0 0 3rem; font: 16px/1.55 -apple-system, "Segoe UI", Roboto, sans-serif; }}
header {{ padding: 1.5rem 1.25rem 1rem; border-bottom: 1px solid #8884; }}
.header-top {{ display: flex; align-items: center; justify-content: space-between; gap: 1rem; margin: 0 0 .35rem; }}
h1 {{ margin: 0; font-size: 1.6rem; }}
.github-link {{ flex: none; font-weight: 600; }}
.meta {{ margin: 0 0 .9rem; opacity: .75; font-size: .92rem; }}
#q {{ width: 100%; max-width: 34rem; padding: .55rem .7rem; font-size: 1rem; }}
nav {{ padding: .9rem 1.25rem; border-bottom: 1px solid #8884; }}
nav ul {{ margin: 0; padding: 0; list-style: none; }}
nav li {{ margin: .2rem 0; font-size: .92rem; }}
nav .repo {{ font-weight: 600; margin-right: .5rem; }}
nav .days {{ opacity: .85; }}
main {{ padding: 1.25rem; max-width: 62rem; margin: 0 auto; }}
.repo-block h2 {{ margin: 1.8rem 0 .6rem; padding-bottom: .3rem; border-bottom: 1px solid #8884; }}
.day-card {{ border: 1px solid #8884; border-radius: 10px; padding: .9rem 1.1rem; margin: 0 0 1rem; }}
.day-card h3 {{ margin: 0 0 .5rem; font-size: 1.12rem; }}
.day-card h4 {{ margin: .8rem 0 .3rem; font-size: .95rem; opacity: .8; }}
.day-card ul {{ margin: .2rem 0 .5rem; padding-left: 1.2rem; }}
.day-card details {{ margin: .35rem 0; }}
.day-card summary {{ cursor: pointer; opacity: .85; }}
.day-card .empty {{ opacity: .6; }}
.counts {{ display: flex; flex-wrap: wrap; gap: .5rem; margin: .2rem 0 .6rem; font-size: .85rem; }}
.counts span {{ border: 1px solid #8884; border-radius: 999px; padding: .05rem .6rem; opacity: .8; }}
a {{ color: inherit; }}
code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: .88em; }}
.hidden {{ display: none !important; }}
</style>
</head>
<body>
<header>
<div class="header-top">
<h1>Хроника harness</h1>
<a class="github-link" href="https://github.com/free-autonomy-harness">GitHub</a>
</div>
<p class="meta">Репозиториев: {len(repo_order)} · дней: {len(days)} · задач: {total_tasks} ·
провалов: {total_failures} · вердиктов тест-юзера: {total_verdicts}</p>
<input id="q" type="search" placeholder="Поиск по дате или тексту…" aria-label="Поиск по хронике">
</header>
<nav><ul>
{"".join(nav_items)}
</ul></nav>
<main>
{"".join(body)}
</main>
<script>
(function () {{
  var input = document.getElementById("q");
  var cards = Array.prototype.slice.call(document.querySelectorAll(".day-card"));
  input.addEventListener("input", function () {{
    var query = input.value.trim().toLowerCase();
    cards.forEach(function (card) {{
      var haystack = (card.getAttribute("data-search") || "") + " " + card.textContent.toLowerCase();
      card.classList.toggle("hidden", query !== "" && haystack.indexOf(query) === -1);
    }});
    Array.prototype.slice.call(document.querySelectorAll(".repo-block")).forEach(function (block) {{
      var visible = block.querySelectorAll(".day-card:not(.hidden)").length;
      block.classList.toggle("hidden", visible === 0 && query !== "");
    }});
  }});
}})();
</script>
</body>
</html>
"""


def _task_done(task: dict[str, Any]) -> bool:
    """Вернуть ``True``, если задача выполнена.

    Условие: истинное ``task["is_done"]`` (метка ``harness:done``) либо
    ``task["status"]`` равно ``"закрыта"`` или ``"смержена"``; иначе ``False``.
    """
    if task.get("is_done"):
        return True
    return str(task.get("status") or "") in ("закрыта", "смержена")


def _task_details_html(task: dict[str, Any]) -> str:
    """Свёрнутый блок задачи: PR/merge SHA и «Сделано/Проверено/Осталось»."""
    pr_url = str(task.get("pr_url") or "")
    merge_sha = str(task.get("merge_sha") or "")
    sections = (
        ("Сделано", _list_items(task.get("done"))),
        ("Проверено", _list_items(task.get("verified"))),
        ("Осталось", _list_items(task.get("remaining"))),
    )
    body: list[str] = []
    if pr_url:
        sha = f" (<code>{_esc(merge_sha)}</code>)" if merge_sha else ""
        body.append(f"<p>PR: {_link(pr_url, pr_url)}{sha}</p>")
    for title, items in sections:
        if not items:
            continue
        body.append(f"<p><strong>{title}</strong></p><ul>")
        body.extend(f"<li>{_esc(item)}</li>" for item in items)
        body.append("</ul>")
    if not body:
        return ""
    label = (
        "Сделано/Проверено/Осталось"
        if any(items for _, items in sections) else "PR"
    )
    return f"<details><summary>{label}</summary>{''.join(body)}</details>"


def _render_day_card(
    alias: str, item: dict[str, Any], show_audit: bool = True
) -> list[str]:
    """Карточка дня внутри секции репозитория.

    ``show_audit=False`` — аудит на этой дате уже показан в другой секции
    (аудит один на день, не по разу на репозиторий).
    """
    day = _safe_str(item.get("date"))
    group = item.get("group") or {}
    if not isinstance(group, dict):
        group = {}
    anchor = f"d-{alias}-{day}"
    tasks = _dict_items(group.get("tasks"))
    failures = _dict_items(group.get("failures"))
    verdicts = _dict_items(group.get("verdicts"))
    done_count = sum(1 for task in tasks if _task_done(task))
    active_count = len(tasks) - done_count

    haystack = " ".join(
        [day, alias]
        + [str(task.get("title") or "") for task in tasks]
        + [str(task.get("summary") or "") for task in tasks]
        + [str(task.get("status") or "") for task in tasks]
        + [str(verdict.get("summary") or "") for verdict in verdicts]
        + [str(verdict.get("issue_url") or "") for verdict in verdicts]
    )

    parts: list[str] = [
        f'<article class="day-card" id="{_esc(anchor)}" data-search="{_esc(haystack)}">',
        f"<h3>{_esc(day)}</h3>",
        '<div class="counts">'
        f"<span>задач: {len(tasks)}</span>"
        f"<span>выполнено: {done_count}</span>"
        f"<span>в работе: {active_count}</span>"
        f"<span>провалов: {len(failures)}</span>"
        f"<span>вердиктов: {len(verdicts)}</span>"
        "</div>",
    ]

    # A6-аудит — автоматически в карточке (без ручных запусков).
    audit = (item.get("facts") or {}).get("audit") or {}
    if audit and show_audit:
        caps = audit.get("cap_violations") or []
        pushes = audit.get("kernel_pushes") or []
        parts.append(
            '<div class="counts">'
            f'<span>аудит: {_audit_badge(audit)}</span>'
            f"<span>cap: {len(caps)}</span>"
            f"<span>push вне PR: {len(pushes)}</span>"
            "</div>"
        )

    if tasks:
        parts.append("<h4>Задачи</h4><ul>")
        for task in tasks:
            title = f"#{_safe_str(task.get('number'))} {_safe_str(task.get('title'))}".strip()
            link = _link(str(task.get("url") or ""), title)
            status = f" — {_esc(task.get('status') or '')}" if task.get("status") else ""
            parts.append(
                f"<li>{link}{status} — {_esc(task.get('summary') or '')}"
                f"{_task_details_html(task)}</li>"
            )
        parts.append("</ul>")
    if failures:
        parts.append("<h4>Провалы и найденные баги</h4><ul>")
        for failure in failures:
            title = f"#{_safe_str(failure.get('number'))} {_safe_str(failure.get('title'))}".strip()
            parts.append(
                f"<li>{_link(str(failure.get('url') or ''), title)} — "
                f"{_esc(failure.get('error') or '—')}</li>"
            )
        parts.append("</ul>")
    if verdicts:
        issue_repo = str((item.get("facts") or {}).get("issue_repo") or "")
        founding_issue = _safe_int(group.get("founding_issue"))
        parts.append("<h4>Вердикты тестирующего юзера</h4><ul>")
        for verdict in verdicts:
            issue_url = verdict_issue_url(
                verdict, founding_issue=founding_issue, issue_repo=issue_repo
            )
            verdict_text = _esc(verdict.get("verdict") or "—")
            if issue_url:
                ref = _issue_ref(issue_url)
                verdict_html = f'<a href="{_esc(issue_url)}">{verdict_text}</a>'
                if ref:
                    verdict_html += f' <a href="{_esc(issue_url)}">{_esc(ref)}</a>'
            else:
                verdict_html = verdict_text
            parts.append(
                f"<li>{verdict_html} "
                f"(расхождений: {_esc(verdict.get('mismatches') or '—')})</li>"
            )
        parts.append("</ul>")

    parts.append("</article>")
    return parts


def _is_safe_tree_path(path: Path, root: Path, root_resolved: Path) -> bool:
    """Файл дерева без symlink'ов в пути и с целью внутри ``root``.

    ``rglob``/``is_file``/``read_text`` следуют symlink'у: подсунутый в дерево
    ``2026-12/2026-12-27.md -> secret.txt`` читал бы внешний файл, а sync
    отправил бы его в публичный репозиторий хроники. Пропускаем любой путь,
    где хотя бы один компонент (сам файл или каталог) — symlink, и любую
    цель, которая после ``resolve()`` выходит за пределы корня дерева.
    """
    candidate = path
    while True:
        if candidate.is_symlink():
            return False
        if candidate == root or candidate.parent == candidate:
            break
        candidate = candidate.parent
    try:
        path.resolve().relative_to(root_resolved)
    except (OSError, ValueError):
        return False
    return True


def collect_days(root: Path) -> list[dict[str, Any]]:
    """Прочитать дерево месячных md: список дней (по убыванию даты)."""
    days: list[dict[str, Any]] = []
    root = Path(root)
    if not root.is_dir():
        return days
    root_resolved = root.resolve()
    for path in sorted(root.rglob("*.md")):
        if not _is_safe_tree_path(path, root, root_resolved):
            continue
        rel = path.relative_to(root).as_posix()
        if not DAY_FILE_RE.match(rel):
            continue
        day, facts, raw = parse_day_file(path)
        days.append({"date": day, "facts": facts, "raw": raw, "path": rel})
    days.sort(key=lambda item: str(item.get("date") or ""), reverse=True)
    return days


def build_site(root: Path, *, index_path: Path | None = None) -> Path:
    """Собрать ``index.html`` по дереву месячных md. Возвращает путь к файлу."""
    days = collect_days(root)
    target = Path(index_path) if index_path is not None else Path(root) / "index.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_site(days), encoding="utf-8")
    return target


# -------------------------------------------------------------------------- sync
def resolve_repo(spec: str, *, default_owner: str = "") -> str:
    """Имя репозитория → ``owner/name`` (без owner — берётся default_owner).

    Валидация — общий канон ``repo_new._validate_full_name``: ровно один
    ``/``, owner/name из ``[A-Za-z0-9._-]``, без ``..`` и компонентов
    ``.``/``..``. Значение подставляется в путь GitHub API
    (``/repos/{repo}/...``), поэтому сырой ввод (traversal, query, fragment,
    пробелы, ``%2f``, лишние слэши) отклоняется до запроса.
    """
    raw = str(spec or "").strip()
    if not raw:
        raise HarnessError("repository name is empty")
    candidate = f"{default_owner}/{raw}" if (default_owner and "/" not in raw) else raw
    try:
        return _validate_full_name(candidate)
    except RepoError:
        raise HarnessError(
            f"invalid repository {spec!r}; expected owner/name"
        ) from None


def _managed(path: str) -> bool:
    return any(pattern.match(path) for pattern in MANAGED_PATTERNS)


def collect_tree_files(root: Path, *, redact: bool = True) -> dict[str, str]:
    """Файлы дерева для публикации: путь → текст.

    ``redact=True`` (по умолчанию) — содержимое проходит ``redact_text``:
    публикуемый контент не может содержать секрет. С ``redact=False``
    возвращается сырой текст — так sync проверяет «до redact», чтобы утечка
    была громкой ошибкой, а не тихо искажённым текстом.
    """
    files: dict[str, str] = {}
    root = Path(root)
    if not root.is_dir():
        return files
    root_resolved = root.resolve()
    for path in sorted(root.rglob("*")):
        if not _is_safe_tree_path(path, root, root_resolved):
            continue
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if any(part.startswith(".") for part in path.relative_to(root).parts):
            continue
        try:
            content = _read_regular_nofollow(path)
        except HarnessError:
            raise
        except (OSError, UnicodeDecodeError):
            continue
        if content is None:
            # Симлинк/не обычный файл (в т.ч. подмена между проверкой пути и
            # open): не читаем, как и прежний skip в обходе дерева.
            continue
        files[rel] = redact_text(content) if redact else content
    return files


def _git_blob(gh: Any, repo: str, content: str) -> str:
    payload = gh.post(
        f"/repos/{repo}/git/blobs",
        {
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "encoding": "base64",
        },
    )
    sha = str((payload or {}).get("sha") or "")
    if not sha:
        raise HarnessError(f"blob creation returned no sha for {repo}")
    return sha


def _remote_tree_paths(gh: Any, repo: str, sha: str) -> dict[str, str]:
    """Пути→sha файлов удалённого дерева (только blob'ы)."""
    try:
        payload = gh.get(f"/repos/{repo}/git/trees/{sha}?recursive=1")
    except HarnessError:
        return {}
    out: dict[str, str] = {}
    for entry in ((payload or {}).get("tree") or []):
        path = str(entry.get("path") or "")
        if path and entry.get("type") == "blob":
            out[path] = str(entry.get("sha") or "")
    return out


def _existing_pull(gh: Any, repo: str, branch: str) -> dict[str, Any] | None:
    """Открытый PR для ветки (если есть) — чтобы не плодить дубли."""
    try:
        pulls = gh.list_pulls(repo, state="open", head=branch)
    except HarnessError:
        return None
    for pull in pulls or []:
        if str(pull.get("number") or ""):
            return pull
    return None


def sync_tree(
    gh: Any,
    *,
    repo: str,
    root: Path,
    base: str = "",
    branch: str = DEFAULT_SYNC_BRANCH,
    title: str = "",
    body: str = "",
    dry_run: bool = False,
    prune: bool = False,
) -> dict[str, Any]:
    """Положить дерево хроники в репозиторий через ветку+PR (без merge).

    Путь: blob'ы → tree (на базе текущего base) → commit → ref → PR. Merge не
    выполняется: оператор смотрит diff (правило CV115 — в репозитории хроники
    никто не пишет руками, только доверенный sync PR-ом).

    Публикуются только файлы под управлением sync'а (месячные md и
    ``index.html``); чужие файлы репозитория (README, workflow Pages) не
    трогаются и не удаляются.

    По умолчанию sync **аддитивен**: управляемый файл, который уже есть в
    репозитории, но отсутствует локально, сохраняется (иначе ежедневный
    прогон с одним новым файлом стёр бы историю). Удаление — только явным
    ``prune=True`` (``--prune`` в CLI): это осознанное действие оператора.
    """
    repo = resolve_repo(repo)
    all_files = collect_tree_files(root, redact=False)
    if not all_files:
        raise HarnessError(f"nothing to publish: {root} is empty")
    # Публикуем только управляемые пути (месячные md + index.html): README
    # владельца и workflow Pages в репозитории-хронике — не наши, их не
    # перезаписываем (правило «в чужом репо руками не пишем»).
    raw_files = {path: content for path, content in all_files.items() if _managed(path)}
    if not raw_files:
        raise HarnessError(
            f"nothing to publish: no managed files in {root} "
            "(expected YYYY-MM/YYYY-MM-DD.md or index.html)"
        )
    # Fail-closed: секрет в контенте дерева — это утечка, а не «скрипт должен
    # был вычистить». Публиковать такое нельзя; файл чинится на стороне
    # источника (redact в scripts/common.py), а не молча искажается тут.
    leaked = sorted(path for path, content in raw_files.items() if contains_secret_value(content))
    if leaked:
        raise HarnessError(
            "refusing to publish: secret-like content in " + ", ".join(leaked)
        )
    files = {path: redact_text(content) for path, content in raw_files.items()}

    base_branch = base or gh.default_branch(repo)
    base_sha = gh.branch_sha(repo, base_branch)
    commit_info = gh.get(f"/repos/{repo}/git/commits/{base_sha}") or {}
    base_tree = str((commit_info.get("tree") or {}).get("sha") or "")
    if not base_tree:
        raise HarnessError(f"cannot resolve base tree for {repo}@{base_branch}")

    remote = _remote_tree_paths(gh, repo, base_tree)
    removed = sorted(
        path for path in remote
        if prune and _managed(path) and path not in files
    )

    if dry_run:
        return {
            "repo": repo,
            "base": base_branch,
            "branch": branch,
            "files": sorted(files),
            "removed": removed,
            "dry_run": True,
            "pr_number": 0,
            "pr_url": "",
        }

    tree_entries: list[dict[str, Any]] = []
    for path, content in sorted(files.items()):
        tree_entries.append({
            "path": path,
            "mode": "100644",
            "type": "blob",
            "sha": _git_blob(gh, repo, content),
        })
    for path in removed:
        tree_entries.append({"path": path, "mode": "100644", "type": "blob", "sha": None})

    tree_payload = gh.post(
        f"/repos/{repo}/git/trees",
        {"base_tree": base_tree, "tree": tree_entries},
    ) or {}
    tree_sha = str(tree_payload.get("sha") or "")
    if not tree_sha:
        raise HarnessError(f"tree creation returned no sha for {repo}")

    message = title or "chronicle: обновление хроники"
    commit_payload = gh.post(
        f"/repos/{repo}/git/commits",
        {"message": message, "tree": tree_sha, "parents": [base_sha]},
    ) or {}
    commit_sha = str(commit_payload.get("sha") or "")
    if not commit_sha:
        raise HarnessError(f"commit creation returned no sha for {repo}")

    ref_body = {"sha": commit_sha, "force": True}
    try:
        gh.post(f"/repos/{repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit_sha})
        ref_created = True
    except HarnessError as exc:
        status = getattr(exc, "status", 0)
        if status not in (409, 422):
            raise
        # Ветка уже существует и могла пережить squash-merge предыдущего PR:
        # её head больше не предок нового коммита, поэтому обновление
        # обязано быть форсированным (без force GitHub отдаёт 422
        # "Update is not a fast forward" — живой случай второго прогона
        # 2026-12-08 после merge PR fah-chronicle#1).
        gh.patch(f"/repos/{repo}/git/refs/heads/{branch}", ref_body)
        ref_created = False

    existing = _existing_pull(gh, repo, branch)
    if not body:
        body = build_pr_body({
            "repo": repo,
            "base": base_branch,
            "branch": branch,
            "files": sorted(files),
            "removed": removed,
        })
    if existing:
        pull = existing
        created_pull = False
        try:
            gh.update_pull(repo, int(pull["number"]), title=message, body=body)
        except HarnessError:
            pass
    else:
        pull = gh.create_pull(repo, message, branch, base_branch, body) or {}
        created_pull = True

    return {
        "repo": repo,
        "base": base_branch,
        "branch": branch,
        "files": sorted(files),
        "removed": removed,
        "commit_sha": commit_sha,
        "ref_created": ref_created,
        "pr_created": created_pull,
        "pr_number": int(pull.get("number") or 0),
        "pr_url": str(pull.get("html_url") or ""),
        "dry_run": False,
    }


def build_pr_body(result: dict[str, Any], facts_date: str = "") -> str:
    """Тело PR хроники: что опубликовано и как читать."""
    files = list(result.get("files") or [])
    removed = list(result.get("removed") or [])
    lines = [
        "## Хроника harness (P4.1)",
        "",
        "Доверенная публикация из `core / chronicle`: дерево месячных файлов "
        "`YYYY-MM/YYYY-MM-DD.md` и статический `index.html`.",
        "",
        f"- Репозиторий: `{result.get('repo')}`",
        f"- Ветка: `{result.get('branch')}` → base `{result.get('base')}`",
        f"- Файлов опубликовано: {len(files)}",
        f"- Удалено из репозитория: {len(removed)}",
    ]
    if facts_date:
        lines.append(f"- День в фокусе: `{facts_date}`")
    lines += [
        "",
        "Автоматический merge (`sync --merge`) выполняется лишь после "
        "premerge gate на exact head SHA коммита этого PR; без gate PR "
        "остаётся открытым для оператора. Содержимое прошло redact "
        "секретов (`scripts/common.py`).",
        "",
    ]
    if files:
        lines.append("Опубликовано:")
        lines.append("")
        lines.extend(f"- `{path}`" for path in files[:50])
        if len(files) > 50:
            lines.append(f"- …и ещё {len(files) - 50}")
        lines.append("")
    if removed:
        lines.append("Удалено:")
        lines.append("")
        lines.extend(f"- `{path}`" for path in removed[:50])
        if len(removed) > 50:
            lines.append(f"- …и ещё {len(removed) - 50}")
        lines.append("")
    return "\n".join(lines)


def merge_chronicle_pr(
    api: Any,
    repo: str,
    pr_number: int,
    head_sha: str,
    *,
    branch: str = DEFAULT_SYNC_BRANCH,
) -> dict[str, Any]:
    """Merge своего sync PR только через premerge gate, по exact head SHA.

    Fail-closed: без exact SHA, без gate-конфига
    (``VERIFY_REPO``/``VERIFY_TOKEN``/``META_REVIEW_APP_ID``) или при
    непрохождении gate merge не выполняется — поднимается ``HarnessError``
    (с structured verdict для blocked gate), PR остаётся открытым и
    следующий запуск обновит ветку/PR. Прямой PUT merge без ``sha`` pin'а
    запрещён: ``merge_pull`` всегда отправляет exact head SHA.

    ``require_native_ci=False``: fah-chronicle — статичный контентный
    репозиторий (md + index.html), native CI на head PR нет.
    ``require_external=False``: external/verify producer репозиторий
    хроники не покрывает. Evidence = свежий meta-review (manual-channel,
    канал ``chronicle``) + обязательный gate-канал ``harness/verify``.
    ``harness/verify`` для хроники — аттестация sync-коммита (как scaffold
    для доверенного шаблона), а не decoration: статус ставится ТОЛЬКО после
    того, как первый сбор evidence подтвердил ``review_success is True`` для
    свежего успешного meta-review на exact head SHA (id прогона взят из
    ``dispatch_and_wait_meta_review``, который исключает pre-dispatch run'ы;
    при неуспехе/недоступности ревьюера он поднимает исключение и до
    аттестации дело не доходит). Без подтверждения статус не постится и
    gate блокирует merge как раньше (fail-closed).
    ``FORCE_MERGE`` — единственный явный bypass (как в publish): без
    dispatch, без сбора evidence и без аттестации; PR мержится pinned по
    exact head SHA.
    """
    head_sha = str(head_sha or "").strip()
    if not head_sha:
        raise HarnessError(
            "chronicle merge blocked: exact head SHA is missing (sync commit_sha)"
        )
    if not callable(getattr(api, "merge_pull", None)):
        raise HarnessError(
            "chronicle merge blocked: GitHub client cannot merge_pull with exact head pin"
        )
    force_merge = truthy(env("FORCE_MERGE"))
    verify_repo = str(env("VERIFY_REPO") or "").strip()
    verify_token = str(env("VERIFY_TOKEN") or "").strip()
    review_run = None
    if not force_merge:
        if not verify_repo or not verify_token:
            raise HarnessError(
                "chronicle merge blocked: premerge gate unavailable "
                "(VERIFY_REPO/VERIFY_TOKEN not configured); PR left open"
            )
        review_run = dispatch_and_wait_meta_review(
            api,
            verify_repo,
            verify_token,
            repo,
            int(pr_number),
            head_sha,
            timeout=int(env("META_REVIEW_WAIT_SECONDS", "600")),
            mode=REVIEW_MODE_MANUAL_CHANNEL,
            channel_id="chronicle",
            issue_repo="",
            issue_number=0,
            head_ref=branch,
        )
    def _collect() -> dict[str, Any]:
        return collect_premerge_inputs(
            api,
            repo,
            head_sha,
            finished=True,
            force_merge=force_merge,
            review_run_id=(review_run or {}).get("id"),
            review_repo=verify_repo,
            require_native_ci=False,
            require_external=False,
        )

    gate_inputs = _collect()
    attested = False
    if not force_merge and gate_inputs.get("review_success") is True:
        # harness/verify — аттестация sync-коммита хроники, а НЕ decoration.
        # Основание: свежий успешный meta-review на exact head SHA (dispatch
        # выше исключает старые run'ы и падает при неуспехе/недоступности
        # ревьюера), подтверждённый первым сбором evidence по exact
        # review_run_id. Без подтверждения статус не постится (fail-closed).
        create_status = getattr(api, "create_status", None)
        if not callable(create_status):
            raise HarnessError(
                "chronicle merge blocked: GitHub client cannot attest "
                f"{HARNESS_CONTEXT} status"
            )
        create_status(
            repo,
            head_sha,
            HARNESS_CONTEXT,
            "success",
            CHRONICLE_ATTEST_DESCRIPTION,
        )
        attested = True
        # Пересборка evidence: gate обязан увидеть только что поставленный
        # статус harness/verify (с creator'ом из SHA-bound endpoint'а), а не
        # синтетическую запись; заодно review_success проверяется повторно.
        gate_inputs = _collect()
    gate_ok, gate_reasons = premerge_gate(gate_inputs)
    if not gate_ok:
        raise gate_block_error(
            "chronicle merge", gate_inputs, (gate_ok, list(gate_reasons))
        )
    verdict = gate_verdict(gate_inputs, (gate_ok, list(gate_reasons)))
    merged = api.merge_pull(repo, int(pr_number), head_sha, method="squash")
    if not isinstance(merged, dict) or not merged.get("merged"):
        raise HarnessError(
            f"chronicle merge blocked: merge_pull did not merge PR #{pr_number}: {merged}"
        )
    return {
        "merged": True,
        "premerge_gate": verdict,
        "harness_verify_attested": attested,
        "head_sha": head_sha,
    }


# ---------------------------------------------------------------------------- CLI
def _default_issue_repo() -> str:
    return os.environ.get(ISSUE_REPO_ENV, DEFAULT_ISSUE_REPO).strip() or DEFAULT_ISSUE_REPO


def _default_diary_issue() -> int:
    raw = os.environ.get(DIARY_ISSUE_ENV, str(DEFAULT_DIARY_ISSUE)).strip()
    try:
        return int(raw or DEFAULT_DIARY_ISSUE)
    except ValueError:
        return DEFAULT_DIARY_ISSUE


def _default_chronicle_repo() -> str:
    return (
        os.environ.get(CHRONICLE_REPO_ENV, DEFAULT_CHRONICLE_REPO).strip()
        or DEFAULT_CHRONICLE_REPO
    )


def _cmd_day(args: argparse.Namespace) -> int:
    gh = GitHub()
    facts = collect_day_facts(
        gh,
        issue_repo=args.issue_repo,
        diary_issue=args.diary_issue,
        day=args.date,
    )
    path = write_day(args.out, facts)
    if args.json:
        print(json.dumps(facts, ensure_ascii=False, indent=2))
    else:
        print(render_day_markdown(facts), end="")
    print(f"chronicle day written: {path}", file=sys.stderr)
    return 0


def _cmd_site(args: argparse.Namespace) -> int:
    path = build_site(args.out, index_path=args.index)
    days = collect_days(args.out)
    print(f"chronicle site written: {path} ({len(days)} days)", file=sys.stderr)
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    gh = GitHub()
    repo = resolve_repo(args.repo, default_owner=args.issue_repo.split("/", 1)[0])
    result = sync_tree(
        gh,
        repo=repo,
        root=args.out,
        base=args.base,
        branch=args.branch,
        title=args.title,
        dry_run=args.dry_run,
        prune=args.prune,
    )
    if args.merge and result.get("pr_number"):
        # Автономный режим (решение владельца 2026-12-08: «обновления —
        # задача харнеса»): PR хроники мержит сам прогон — но только своего
        # PR, только что созданного/обновлённого sync'ом, только по exact
        # head SHA sync-коммита и только после premerge gate
        # (merge_chronicle_pr). Если gate недоступен/заблокировал merge или
        # merge невозможен (например dirty), PR остаётся открытым —
        # следующий прогон обновит ветку и повторит gate на новом head.
        pr_number = int(result["pr_number"])
        try:
            gate_result = merge_chronicle_pr(
                gh,
                repo,
                pr_number,
                str(result.get("commit_sha") or ""),
                branch=args.branch,
            )
            result["merged"] = bool(gate_result.get("merged"))
            result["premerge_gate"] = gate_result.get("premerge_gate")
        except HarnessError as exc:
            result["merged"] = False
            # F3 P3 (2026-12-26): merge_blocked печатается json.dumps-ом в
            # stdout прогона, а HarnessError может нести тело GitHub API —
            # редактим секреты, как весь остальной вывод модуля (redact_text).
            result["merge_blocked"] = redact_text(str(exc))
            # F3 P3 (2026-12-27): тот же секрет не должен течь и в stderr.
            print(
                f"chronicle merge PR #{pr_number} не выполнен: "
                f"{redact_text(str(exc))}",
                file=sys.stderr,
            )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    """CLI в стиле соседних скриптов (argparse + подкоманды)."""
    parser = argparse.ArgumentParser(
        description="Хроника harness: дневные файлы по месяцам + сайт (P4.1)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    day = sub.add_parser("day", help="собрать факты дня → YYYY-MM/YYYY-MM-DD.md")
    day.add_argument("--issue-repo", default=_default_issue_repo(),
                     help="owner/fah-core (источник фактов)")
    day.add_argument("--diary-issue", type=int, default=_default_diary_issue(),
                     help="issue-дневник в fah-core (по умолчанию 15)")
    day.add_argument("--date", default="",
                     help="день YYYY-MM-DD (пусто = сегодня, UTC)")
    day.add_argument("--out", type=Path, default=Path("chronicle"),
                     help="корень дерева хроники (по умолчанию ./chronicle)")
    day.add_argument("--json", action="store_true", help="печатать факты JSON-ом")
    day.set_defaults(func=_cmd_day)

    site = sub.add_parser("site", help="собрать index.html по дереву месячных md")
    site.add_argument("--out", type=Path, default=Path("chronicle"),
                      help="корень дерева хроники (по умолчанию ./chronicle)")
    site.add_argument("--index", type=Path, default=None,
                      help="куда писать index.html (по умолчанию <out>/index.html)")
    site.set_defaults(func=_cmd_site)

    sync = sub.add_parser("sync", help="опубликовать дерево в репозиторий-хронику (PR)")
    sync.add_argument("--out", type=Path, default=Path("chronicle"),
                      help="корень дерева хроники (по умолчанию ./chronicle)")
    sync.add_argument("--repo", default=_default_chronicle_repo(),
                      help="owner/fah-chronicle (env HARNESS_CHRONICLE_REPO)")
    sync.add_argument("--issue-repo", default=_default_issue_repo(),
                      help="owner/fah-core (владелец по умолчанию для --repo)")
    sync.add_argument("--base", default="", help="base-ветка (по умолчанию default branch)")
    sync.add_argument("--branch", default=DEFAULT_SYNC_BRANCH,
                      help="ветка для PR (по умолчанию harness/chronicle)")
    sync.add_argument("--title", default="", help="заголовок PR/коммита")
    sync.add_argument("--prune", action="store_true",
                      help="удалить управляемые файлы, которых нет локально "
                           "(по умолчанию sync аддитивен и историю не трогает)")
    sync.add_argument("--dry-run", action="store_true",
                      help="собрать план публикации, ничего не отправляя")
    sync.add_argument("--merge", action="store_true",
                      help="squash-merge своего PR после sync только через "
                           "premerge gate по exact head SHA (fail-closed без gate)")
    sync.set_defaults(func=_cmd_sync)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except HarnessError as exc:
        print(f"error: {redact_text(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
