#!/usr/bin/env python3
"""publish/merge: squash merge, обновление base и post-merge verify."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publish.apply import clone_target  # noqa: E402
from publish.pr import (  # noqa: E402
    HeadSyncError,
    MergeConflictError,
    assert_pr_head,
    ensure_up_to_date_branch,
    git_ls_remote,
    resolve_authoritative_head,
)
from scripts.common import (  # noqa: E402
    GitHub,
    GitHubError,
    HarnessError,
    git,
    git_env,
    redact_secret_values,
    run,
)
from verify.run import verify  # noqa: E402

# JSON-файлы, которые генерируются автоматикой target'а и которые можно
# пересобрать из main + дельты PR вместо ручного разрешения конфликта
# (data/news.json, data/tg_state.json и подобные).
REGENERABLE_JSON_PREFIXES: tuple[str, ...] = ("data/",)
# Точные пути JSON, которыми владеет main (часовая генерация в target):
# PR-снимок такого файла при rebase выбрасывается целиком в пользу blob
# из pinned base_head, если снимок PR объясним устаревшей генерацией
# (см. can_discard_pr_news_snapshot). Никаких glob/prefix — только exact.
MAIN_OWNED_JSON_PATHS: frozenset[str] = frozenset({"data/news.json"})
# Ключи, которые генератор перезаписывает при каждом запуске и которые
# поэтому не несут содержимого: сравнение «PR == известный base/main»
# ведётся по нормализованному имени ключа без учёта этих ключей.
_NEWS_VOLATILE_KEYS: frozenset[str] = frozenset({
    "updatedat", "generatedat", "fetchedat", "lastfetchedat",
    "lastupdated", "lastupdatedat", "downloadedat", "checkedat",
    "lastseenat", "refreshedat", "retrievedat", "crawledat",
    "timestamp",
})
# Лимит ленты target'а: и items, и sources ограничены 50 записями (sources
# выводятся из тех же items). Пропажа хвоста из PR-снимка длины >= лимита
# считается штатной ротацией, а не ручной дельтой (решение владельца R3
# по T46); лимит применяется к обоим спискам одинаково. Не-хвостовая
# пропажа остаётся fail-closed.
NEWS_LIST_LIMIT = 50
# Явный предел вложенности news-снимка: валидный JSON может быть глубже
# лимита рекурсии парсера, json.dumps и сравнения. Реальные снимки
# генератора плоские (dict → items → item → поля), 128 — с большим запасом;
# глубже — отказ (fail-closed), а не RecursionError в недрах merge.
NEWS_SNAPSHOT_MAX_DEPTH = 128
# Глубина истории для локального rebase: shallow clone publish не содержит
# merge-base, а тянуть всю историю target'а незачем.
REBASE_FETCH_DEPTH = 200
# Сколько раз пробуем merge, обновляя base между попытками.
MERGE_ATTEMPTS = 3

_MISSING = object()


def ensure_base_updated(
    api: GitHub,
    repo: str,
    pr: dict[str, Any],
    *,
    head: str,
    branch: str | None = None,
    base: str | None = None,
    repo_dir: Path | None = None,
    token: str = "",
    force: bool = False,
    timeout: int = 120,
    poll: int = 5,
) -> tuple[str, dict[str, Any]]:
    """Обновить ветку PR из base; при конфликте попробовать локальный rebase.

    Сначала штатный GitHub update-branch (merge-upstream). Если GitHub
    отвечает 422 «конфликт», а под рукой есть clone target'а, переписываем
    только ветку PR: rebase на актуальный base + регенерация конфликтных
    генерируемых JSON. Base-ветка (main) не переписывается никогда.
    """
    number = int(pr["number"])
    # With a publish checkout every push/rebase/update result is verified
    # against direct remote git before checks can be redispatched.
    ls_remote = git_ls_remote if repo_dir else None
    try:
        return ensure_up_to_date_branch(
            api,
            repo,
            pr,
            head=head,
            timeout=timeout,
            poll=poll,
            force=force,
            branch=branch or "",
            ls_remote=ls_remote,
        )
    except MergeConflictError as exc:
        if not (repo_dir and branch and base):
            raise
        new_head = rebase_pr_branch(Path(repo_dir), branch, base, token)
        if not new_head:
            raise MergeConflictError(
                f"{exc} Локальный rebase на {base} тоже не разрешил конфликт; "
                "PR оставлен открытым для оператора.",
                head=head,
            ) from exc
        fresh = api.get_pull(repo, number) or pr
        if ls_remote is not None and branch:
            new_head, fresh, _ = resolve_authoritative_head(
                api,
                repo,
                fresh,
                pushed_sha=new_head,
                branch=branch,
                timeout=timeout,
                poll=poll,
                ls_remote=ls_remote,
            )
        print(f"[merge] PR #{number} locally rebased onto {base}: {new_head[:12]}",
              file=sys.stderr)
        return new_head, fresh


def is_regenerable_json(
    path: str, prefixes: tuple[str, ...] = REGENERABLE_JSON_PREFIXES
) -> bool:
    normalized = str(path).replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.endswith(".json") and any(
        normalized.startswith(prefix) for prefix in prefixes
    )


def _normalize_repo_path(path: str | Path) -> str:
    normalized = str(path).replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def is_main_owned_json(path: str | Path) -> bool:
    """True только для exact-путей из MAIN_OWNED_JSON_PATHS (без glob).

    Регистр и суффиксы значимы: ``data/News.json`` и ``data/news.json.bak``
    main-owned не являются.
    """
    return _normalize_repo_path(path) in MAIN_OWNED_JSON_PATHS


def _is_volatile_news_key(key: Any) -> bool:
    normalized = str(key).lower().replace("_", "").replace("-", "")
    return normalized in _NEWS_VOLATILE_KEYS


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError, RecursionError):
        # Глубже лимита рекурсии dumps падает: repr итеративен и остаётся
        # детерминированным ключом identity для таких значений.
        return repr(value)


def _news_item_identity(item: Any) -> Any:
    """Hashable identity новости/source-записи или None для не-словаря.

    Приоритет — стабильные ключи генератора (id/link/url/…). Значение
    приводится к hashable: нехешируемое (list/dict) кодируется каноническим
    JSON. Если стабильного ключа нет, identity — всё содержимое записи
    без volatile-ключей, поэтому совпадение означает точное равенство.
    """
    if not isinstance(item, dict):
        return None
    for key in ("id", "link", "url", "guid", "key", "slug", "name"):
        if key not in item:
            continue
        value = item[key]
        if value is None or value == "":
            continue
        try:
            hash(value)
        except TypeError:
            return (key, _canonical_json(value))
        return (key, value)
    content = {
        field: value for field, value in item.items()
        if not _is_volatile_news_key(field)
    }
    return ("__content__", _canonical_json(content))


def _equal_modulo_volatile(pr_value: Any, known_value: Any) -> bool:
    """Равенство словаря известному с точностью до volatile-ключей.

    Неvolatile-ключи обязаны совпадать по составу и значениям: новый или
    удалённый ключ, а также изменённое значение — ручная дельта.
    """
    if isinstance(pr_value, dict) and isinstance(known_value, dict):
        pr_keys = {k for k in pr_value if not _is_volatile_news_key(k)}
        known_keys = {k for k in known_value if not _is_volatile_news_key(k)}
        if pr_keys != known_keys:
            return False
        return all(pr_value[key] == known_value[key] for key in pr_keys)
    return pr_value == known_value


def _news_projected(item: dict[str, Any]) -> dict[str, Any]:
    """Запись без volatile-ключей: ровно то, что сравнивает
    ``_equal_modulo_volatile``."""
    return {
        field: value for field, value in item.items()
        if not _is_volatile_news_key(field)
    }


def _news_freeze(value: Any) -> Any:
    """Hashable ключ значения, совместимый с ``==``, или ``_MISSING``.

    Равные значения дают равные ключи: dict/list замораживаются рекурсивно,
    hashable скаляры возвращаются как есть (их ``==`` и ``hash`` уже
    согласованы). Нехешируемое не-dict/list (set, bytearray) не
    индексируется: ``_MISSING`` означает «сравнивай линейно».
    """
    if isinstance(value, dict):
        pairs = []
        for field, item in value.items():
            frozen_field = _news_freeze(field)
            frozen_item = _news_freeze(item)
            if frozen_field is _MISSING or frozen_item is _MISSING:
                return _MISSING
            pairs.append((frozen_field, frozen_item))
        return ("__dict__", frozenset(pairs))
    if isinstance(value, list):
        frozen = [_news_freeze(item) for item in value]
        if any(item is _MISSING for item in frozen):
            return _MISSING
        return ("__list__", tuple(frozen))
    try:
        hash(value)
    except TypeError:
        return _MISSING
    return value


def _json_too_deep(value: Any, limit: int = NEWS_SNAPSHOT_MAX_DEPTH) -> bool:
    """Глубже ``limit``? Обход итеративный: не зависит от лимита рекурсии."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        if isinstance(current, dict):
            children: list[Any] = list(current.values())
        elif isinstance(current, list):
            children = current
        else:
            continue
        if children and depth >= limit:
            return True
        stack.extend((child, depth + 1) for child in children)
    return False


def _coerce_news_snapshot(value: Any) -> tuple[Any, bool]:
    """Привести снимок (parsed/text/bytes/None/_MISSING) к значению.

    Возвращает (значение, valid); None и _MISSING означают «файла нет».
    Некорректный JSON (в том числе глубже лимита вложенности) —
    (значение-заглушка, False), вызывающий отказывает.
    """
    if value is None or value is _MISSING:
        return _MISSING, True
    if isinstance(value, (str, bytes)):
        try:
            # decode внутри try: невалидные bytes (не UTF-8) — отказ, не падение.
            text = (
                value.decode("utf-8", errors="strict")
                if isinstance(value, bytes)
                else value
            )
            if not text.strip():
                return _MISSING, False
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            # ValueError покрывает JSONDecodeError, UnicodeDecodeError
            # (не-UTF-8 bytes) и лимит 4300 цифр у int; RecursionError —
            # глубокая вложенность. Это невалидный снимок, не падение.
            return _MISSING, False
        return (_MISSING, False) if _json_too_deep(parsed) else (parsed, True)
    return (_MISSING, False) if _json_too_deep(value) else (value, True)


def _news_list_is_known(
    pr_snapshot: dict[str, Any],
    base_snapshot: dict[str, Any],
    main_snapshot: dict[str, Any],
    key: str,
) -> bool:
    """Каждый элемент PR items/sources равен известному (base/main)."""
    pr_value = pr_snapshot.get(key, _MISSING)
    base_value = base_snapshot.get(key, _MISSING)
    main_value = main_snapshot.get(key, _MISSING)
    if pr_value is _MISSING:
        # PR не имел ключа: снимок объясним, только если ключ отсутствовал
        # в base (файл добавили уже на main) или отсутствует на main.
        return base_value is _MISSING or main_value is _MISSING
    if not isinstance(pr_value, list):
        return pr_value == base_value or pr_value == main_value
    known_pool: list[Any] = []
    for known in (base_value, main_value):
        if isinstance(known, list):
            known_pool.extend(known)
    # Identity известного пула считается ОДИН раз за вызов: раньше она
    # пересчитывалась для каждого known на каждый элемент PR
    # (O(|pr|·|known|), на 10k dict-элементах это десятки секунд). Проверки
    # ниже — поиск по индексу, а равенство по-прежнему подтверждается
    # точным сравнением кандидатов (_equal_modulo_volatile / ==).
    # Dict-кандидаты с одинаковой identity дополнительно разложены по
    # не-volatile проекции: иначе ведро дублей identity сканировалось бы
    # на каждый PR-элемент. Если проекцию заморозить нельзя, для этой
    # identity остаётся линейный перебор ведра (fail-closed, не теряем).
    known_dicts: dict[Any, list[dict[str, Any]]] = {}
    known_by_projection: dict[Any, dict[Any, list[dict[str, Any]]]] = {}
    unindexed_identities: set[Any] = set()
    known_others: dict[Any, list[Any]] = {}
    for known in known_pool:
        if not isinstance(known, dict):
            known_others.setdefault(_news_entry_identity(known), []).append(known)
            continue
        identity = _news_item_identity(known)
        known_dicts.setdefault(identity, []).append(known)
        projection = _news_freeze(_news_projected(known))
        if projection is _MISSING:
            unindexed_identities.add(identity)
        else:
            known_by_projection.setdefault(identity, {}).setdefault(
                projection, []
            ).append(known)
    for entry in pr_value:
        if not isinstance(entry, dict):
            candidates = known_others.get(_news_entry_identity(entry), ())
            if not any(entry == known for known in candidates):
                return False
            continue
        identity = _news_item_identity(entry)
        projection = _news_freeze(_news_projected(entry))
        if projection is _MISSING or identity in unindexed_identities:
            candidates = known_dicts.get(identity, ())
        else:
            candidates = known_by_projection.get(identity, {}).get(
                projection, ()
            )
        if not any(_equal_modulo_volatile(entry, cand) for cand in candidates):
            return False
    return True


def _news_entry_identity(entry: Any) -> Any:
    """Hashable identity элемента списка news/sources."""
    identity = _news_item_identity(entry) if isinstance(entry, dict) else entry
    try:
        hash(identity)
    except TypeError:
        return ("__json__", _canonical_json(identity))
    return identity


def _news_list_rotation_explains(
    pr_value: list[Any],
    known_value: list[Any],
    main_value: Any = _MISSING,
) -> bool:
    """Пропавшие из PR известные элементы объяснимы без ручной дельты PR.

    Сравнение ведётся по мультимножествам: identity может встречаться
    несколько раз, и каждая пропавшая копия считается отдельно (set
    скрывал пропажу дубля). Пропавшая копия элемента:

    * не ручная дельта, если main тоже удалил её (main содержит меньше
      копий этой identity, чем known) — «кроме случая, когда main тоже
      удалил»: выбрасывание PR-снимка ничего о ней не теряет;
    * иначе объяснима только ротацией: генератор держит ленту «новые
      первыми» и на лимите (``NEWS_LIST_LIMIT`` = 50) выбрасывает хвост.
      Это пропажа ровно хвоста при снимке PR длины >= лимита; та же
      хвостовая эвристика применяется к items и sources.

    Fail-closed: необъяснимый снимок не выбрасываем. Ничего не пропало →
    True.
    """
    pr_counts = Counter(_news_entry_identity(entry) for entry in pr_value)
    main_counts: Counter[Any] = (
        Counter(_news_entry_identity(entry) for entry in main_value)
        if isinstance(main_value, list)
        else Counter()
    )
    seen: Counter[Any] = Counter()
    last_survivor = -1
    first_missing = len(known_value)
    for index, entry in enumerate(known_value):
        identity = _news_entry_identity(entry)
        seen[identity] += 1
        if seen[identity] <= pr_counts[identity]:
            last_survivor = index
            continue
        if seen[identity] > main_counts[identity]:
            # main тоже удалил эту копию: не ручная дельта PR.
            continue
        if first_missing == len(known_value):
            first_missing = index
    if first_missing == len(known_value):
        return True
    if len(pr_value) < NEWS_LIST_LIMIT:
        return False
    # Все пропавшие обязаны идти после всех выживших: ровно хвост.
    return last_survivor < first_missing


def _news_snapshot_decision(base: Any, main: Any, pr: Any) -> tuple[bool, str]:
    """Решение по PR-снимку data/news.json: (выбрасывать ли, причина).

    Причина короткая и без содержимого новостей: она идёт в stderr-аудит
    (discard/keep/refuse), а не в лог с текстами ленты.

    Fail-closed: валидный JSON глубже лимита рекурсии может упасть уже
    после json.loads (json.dumps в identity, сравнение, Counter).
    RecursionError здесь — такой же невалидный снимок, как JSONDecodeError.
    """
    try:
        return _news_snapshot_decision_inner(base, main, pr)
    except RecursionError:
        return False, "json nesting too deep"


def _news_snapshot_decision_inner(base: Any, main: Any, pr: Any) -> tuple[bool, str]:
    base_value, base_ok = _coerce_news_snapshot(base)
    main_value, main_ok = _coerce_news_snapshot(main)
    pr_value, pr_ok = _coerce_news_snapshot(pr)
    if not (base_ok and main_ok and pr_ok):
        return False, "invalid json snapshot"
    if pr_value is _MISSING:
        if base_value is _MISSING or main_value is _MISSING:
            return True, "pr has no file, base/main has none"
        return False, "pr deleted the file"
    if not (
        isinstance(base_value, dict) and isinstance(main_value, dict)
        and isinstance(pr_value, dict)
    ):
        if pr_value == base_value or pr_value == main_value:
            return True, "pr snapshot equals base or main"
        return False, "pr snapshot differs from base and main"
    for key in sorted(set(base_value) | set(main_value) | set(pr_value), key=str):
        if key in ("items", "sources") or _is_volatile_news_key(key):
            continue
        pr_key_value = pr_value.get(key, _MISSING)
        if pr_key_value == base_value.get(key, _MISSING):
            continue
        if pr_key_value == main_value.get(key, _MISSING):
            continue
        return False, f"top-level {key!r} is a manual delta"
    for key in ("items", "sources"):
        if not _news_list_is_known(pr_value, base_value, main_value, key):
            return False, f"{key} contain unknown or changed entries"
        pr_list = pr_value.get(key, _MISSING)
        base_list = base_value.get(key, _MISSING)
        main_list = main_value.get(key, _MISSING)
        # Удаление судится относительно base: это дельта самого PR.
        # Элементы, которых у PR нет, а main их добавил, не удаление PR.
        # Лимит 50 применяется к обоим спискам (items и sources).
        if (
            isinstance(pr_list, list)
            and isinstance(base_list, list)
            and not _news_list_rotation_explains(
                pr_list, base_list, main_list
            )
        ):
            return False, f"{key} dropped entries without 50-cap rotation"
    return True, "pr snapshot explained by base/main"


def can_discard_pr_news_snapshot(base: Any, main: Any, pr: Any) -> bool:
    """Можно ли выбросить PR-снимок data/news.json ради main-снимка.

    True, только если PR-снимок не несёт информации сверх base/main:
    каждый item/source PR равен известному item/source из base или main
    (с точностью до volatile timestamp-ключей генератора), каждый прочий
    top-level ключ PR равен base- или main-значению, а новых top-level
    ключей у PR нет. Удаление item/source объяснимо только ротацией 50-cap
    (PR-снимок на лимите и пропал ровно хвост — самые старые; лимит общий
    для items и sources) или повтором удаления в main («кроме случая,
    когда main тоже удалил»); иначе это ручная дельта → False. Ручной
    новый item/source, поле или значение → False (fail-closed: main-owned
    путь не применяется).
    Аргументы — parsed-значения, JSON-текст или _MISSING/None («нет файла»).
    """
    return _news_snapshot_decision(base, main, pr)[0]


def _audit_news_decision(path: str, decision: str, reason: str) -> None:
    """stderr-аудит решения по main-owned news.json: discard/keep/refuse."""
    print(f"[merge] news {path}: {decision} PR snapshot ({reason})",
          file=sys.stderr)


def _json_identity_key(items: list[Any]) -> str | None:
    for key in ("id", "key", "slug", "name"):
        if not (items and all(isinstance(item, dict) and key in item for item in items)):
            continue
        try:
            # identity должна быть hashable: list/dict в id уронили бы
            # _merge_json_lists в TypeError вместо конфликта.
            {item[key] for item in items}
        except TypeError:
            continue
        return key
    return None


def _merge_json_lists(
    base: list[Any], main: list[Any], pr: list[Any], key: str
) -> tuple[list[Any], list[str]]:
    try:
        base_by = {item.get(key): item for item in base if isinstance(item, dict)}
        main_by = {item.get(key): item for item in main if isinstance(item, dict)}
        pr_by = {item.get(key): item for item in pr if isinstance(item, dict)}
    except TypeError:
        # Нехешируемая identity (list/dict) — это конфликт, а не падение:
        # вызывающий код обязан оставить PR оператору.
        return pr, [f"unhashable identity {key!r} in list"]
    order: list[Any] = []
    for item in main + pr:
        if isinstance(item, dict) and item.get(key) not in order:
            order.append(item.get(key))
    merged: list[Any] = []
    conflicts: list[str] = []
    for identity in order:
        value, errors = merge_json_three_way(
            base_by.get(identity, _MISSING),
            main_by.get(identity, _MISSING),
            pr_by.get(identity, _MISSING),
        )
        conflicts.extend(errors)
        if value is not _MISSING:
            merged.append(value)
    return merged, conflicts


def merge_json_three_way(
    base: Any, main: Any, pr: Any
) -> tuple[Any, list[str]]:
    """Трёхсторонний merge JSON: main + дельта PR относительно base.

    Возвращает (значение, конфликты). Пустой список конфликтов означает,
    что файл можно безопасно перегенерировать. При конфликте возвращается
    версия PR (для диагностики), но вызывающий код обязан её не применять.
    """
    if main == pr:
        return main, []
    if main == base:
        return pr, []
    if pr == base:
        return main, []
    if isinstance(base, dict) and isinstance(main, dict) and isinstance(pr, dict):
        merged: dict[str, Any] = {}
        conflicts: list[str] = []
        for key in sorted(set(base) | set(main) | set(pr)):
            value, errors = merge_json_three_way(
                base.get(key, _MISSING),
                main.get(key, _MISSING),
                pr.get(key, _MISSING),
            )
            conflicts.extend(f"{key}: {error}" for error in errors)
            if value is not _MISSING:
                merged[key] = value
        return merged, conflicts
    if isinstance(base, list) and isinstance(main, list) and isinstance(pr, list):
        key = _json_identity_key(base + main + pr)
        if key:
            return _merge_json_lists(base, main, pr, key)
        return pr, ["list changed on both sides"]
    return pr, ["both sides changed the same value"]


def _show_blob(repo_dir: Path, rev: str, path: str) -> str | None:
    try:
        proc = git(repo_dir, "show", f"{rev}:{path}", check=False)
    except UnicodeDecodeError:
        # git() декодирует stdout как UTF-8: не-UTF-8 blob — невалидный
        # снимок (fail-closed), а не падение merge.
        return None
    return proc.stdout if proc.returncode == 0 else None


def _rev(repo_dir: Path, ref: str) -> str:
    proc = git(repo_dir, "rev-parse", ref, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def resolve_generated_conflicts(
    repo_dir: Path,
    merge_base: str,
    base_head: str,
    pr_head: str,
    prefixes: tuple[str, ...] = REGENERABLE_JSON_PREFIXES,
) -> bool:
    """Разрешить конфликты rebase только для генерируемых JSON.

    Для каждого conflicted-файла берём три версии (merge-base, актуальный
    base, PR). Main-owned exact-пути (data/news.json) берутся из pinned
    base_head как есть — без переформатирования, — если PR-снимок
    объясним устаревшей генерацией базы; иначе отказ. Прочие
    генерируемые JSON собираются прежним three-way merge
    (main + дельта PR). Сначала проверяются все пути и только потом
    что-либо пишется: любой неразрешимый файл → False (fail-closed,
    ничего не записано, rebase будет отменён вызывающим кодом).
    """
    proc = git(repo_dir, "diff", "--name-only", "--diff-filter=U", check=False)
    conflicted = [line for line in proc.stdout.splitlines() if line.strip()]
    if not conflicted:
        return False
    planned: list[tuple[str, str]] = []  # (normalized path, exact text)
    for raw_path in conflicted:
        path = _normalize_repo_path(raw_path)
        if is_main_owned_json(path):
            # Строго pinned base_head — никогда текущий main-ref/HEAD.
            base_text = _show_blob(repo_dir, merge_base, path)
            main_text = _show_blob(repo_dir, base_head, path)
            pr_text = _show_blob(repo_dir, pr_head, path)
            if main_text is None:
                return False
            try:
                base_value = (
                    json.loads(base_text) if base_text is not None else _MISSING
                )
                main_value = json.loads(main_text)
                pr_value = (
                    json.loads(pr_text) if pr_text is not None else _MISSING
                )
            except (ValueError, TypeError, RecursionError):
                # ValueError покрывает JSONDecodeError и лимит 4300 цифр у int.
                return False
            discard, reason = _news_snapshot_decision(
                base_value, main_value, pr_value
            )
            if not discard:
                _audit_news_decision(path, "refuse", reason)
                return False
            _audit_news_decision(path, "discard", reason)
            planned.append((path, main_text))
            continue
        if not is_regenerable_json(path, prefixes):
            return False
        base_text = _show_blob(repo_dir, merge_base, path)
        main_text = _show_blob(repo_dir, base_head, path)
        pr_text = _show_blob(repo_dir, pr_head, path)
        if main_text is None:
            return False
        try:
            base_value = json.loads(base_text) if base_text is not None else _MISSING
            main_value = json.loads(main_text)
            pr_value = json.loads(pr_text) if pr_text is not None else _MISSING
        except (ValueError, TypeError, RecursionError):
            # ValueError покрывает JSONDecodeError и лимит 4300 цифр у int.
            return False
        try:
            merged, conflicts = merge_json_three_way(base_value, main_value, pr_value)
            if conflicts or merged is _MISSING:
                return False
            merged_text = json.dumps(merged, indent=2, ensure_ascii=False) + "\n"
        except RecursionError:
            # Валидный, но глубже лимита рекурсии JSON: merge/dumps рекурсивны.
            # Это неразрешимый файл, а не падение merge (fail-closed).
            return False
        planned.append((path, merged_text))
    for path, text in planned:
        target = repo_dir / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        git(repo_dir, "add", "--", path, check=False)
    remaining = git(
        repo_dir, "diff", "--name-only", "--diff-filter=U", check=False
    ).stdout.strip()
    return not remaining


def _apply_main_owned_news_after_rebase(
    repo_dir: Path, merge_base: str, base_head: str, pr_head: str
) -> bool:
    """Main-owned news.json после rebase без конфликта — всё равно main.

    Git может авто-смержить расходящиеся правки news.json по разным
    ханкам без конфликта; результат при этом — смесь снимков. Если
    итоговый HEAD отличается от pinned base_head, проверяем исходный
    PR-снимок тем же can_discard_pr_news_snapshot: при необъяснимой
    дельте — False (fail-closed, ветка не пушится), иначе записываем
    blob base_head byte-for-byte и правим HEAD-коммит amend'ом.
    """
    for path in sorted(MAIN_OWNED_JSON_PATHS):
        main_text = _show_blob(repo_dir, base_head, path)
        head_text = _show_blob(repo_dir, "HEAD", path)
        if head_text == main_text:
            _audit_news_decision(path, "keep", "rebase result already equals main")
            continue
        if main_text is None:
            _audit_news_decision(path, "refuse", "main has no file")
            return False
        base_text = _show_blob(repo_dir, merge_base, path)
        pr_text = _show_blob(repo_dir, pr_head, path)
        try:
            base_value = json.loads(base_text) if base_text is not None else _MISSING
            main_value = json.loads(main_text)
            pr_value = json.loads(pr_text) if pr_text is not None else _MISSING
        except (ValueError, TypeError, RecursionError):
            # ValueError покрывает JSONDecodeError и лимит 4300 цифр у int.
            _audit_news_decision(path, "refuse", "invalid json snapshot")
            return False
        discard, reason = _news_snapshot_decision(
            base_value, main_value, pr_value
        )
        if not discard:
            _audit_news_decision(path, "refuse", reason)
            return False
        _audit_news_decision(path, "discard", reason)
        target = repo_dir / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(main_text, encoding="utf-8")
        git(repo_dir, "add", "--", path, check=False)
        # --allow-empty: после замены blob коммит может стать пустым
        # (родитель уже несёт main-снимок) — это no-op, а не ошибка.
        # GIT_EDITOR=true в env: нейтральный редактор независимо от
        # ambient-окружения (GIT_EDITOR=false ломает даже --no-edit).
        env = git_env()
        env["GIT_EDITOR"] = "true"
        env["GIT_SEQUENCE_EDITOR"] = "true"
        amend = run(
            ["git", "-C", str(repo_dir), "-c", "core.editor=true",
             "commit", "--amend", "--no-edit", "--allow-empty"],
            env=env, check=False,
        )
        if amend.returncode != 0:
            _audit_news_decision(path, "refuse", "amend failed")
            return False
    return True


def rebase_pr_branch(
    repo_dir: Path,
    branch: str,
    base: str,
    token: str = "",
    *,
    regenerable_prefixes: tuple[str, ...] = REGENERABLE_JSON_PREFIXES,
    depth: int = REBASE_FETCH_DEPTH,
    timeout: int = 300,
) -> str | None:
    """Переписать только ветку PR: rebase на актуальный base.

    Возвращает новый head SHA после push или None, если конфликт не удалось
    разрешить. Ветка base (main/master/…) не пушится и не переписывается;
    force-with-lease ограничен harness-веткой PR.
    """
    repo_dir = Path(repo_dir)
    if not branch.startswith("harness/") or branch == base:
        return None
    fetch = git(
        repo_dir, "fetch", "--no-tags", f"--depth={depth}", "origin",
        f"+refs/heads/{base}:refs/remotes/origin/{base}",
        f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
        token=token or None, check=False, timeout=timeout,
    )
    if fetch.returncode != 0:
        # stderr git'а может содержать пути/хосты, а при утечке env — и
        # секреты: печатаем через redact_secret_values (паттерны), чтобы
        # токен не попал в лог/артефакт (F5 P4).
        print(f"[merge] cannot fetch {base}/{branch} for rebase: "
              f"{redact_secret_values(fetch.stderr[-600:])}",
              file=sys.stderr)
        return None
    base_head = _rev(repo_dir, f"refs/remotes/origin/{base}")
    pr_head = _rev(repo_dir, f"refs/remotes/origin/{branch}")
    if not base_head or not pr_head:
        return None
    merge_base_proc = git(repo_dir, "merge-base", base_head, pr_head, check=False)
    merge_base = (
        merge_base_proc.stdout.strip() if merge_base_proc.returncode == 0 else ""
    )
    if not merge_base:
        # Shallow-клон не дотянулся до общего предка: один раз углубляем.
        git(repo_dir, "fetch", "--deepen", str(depth), "origin",
            token=token or None, check=False, timeout=timeout)
        proc = git(repo_dir, "merge-base", base_head, pr_head, check=False)
        merge_base = proc.stdout.strip() if proc.returncode == 0 else ""
    if not merge_base:
        return None
    if merge_base == base_head:
        return pr_head  # PR уже стоит на актуальном base
    original = _rev(repo_dir, "HEAD")
    temp_branch = "_publish_merge_rebase"
    git(repo_dir, "checkout", "-B", temp_branch, pr_head, check=False)

    def rebase_git(*args: Any) -> subprocess.CompletedProcess[str]:
        # Rebase вызывает редактор через GIT_SEQUENCE_EDITOR (todo-лист) и
        # GIT_EDITOR (сообщения коммитов); core.editor=true из -c их НЕ
        # перекрывает. Демон может экспортировать GIT_EDITOR=false /
        # GIT_SEQUENCE_EDITOR=false — тогда `rebase --continue` умирает с
        # «there was a problem with the editor 'false'». Ставим нейтральный
        # редактор прямо в env подпроцесса (не через `git config`, чтобы не
        # мутировать репозиторий и не зависеть от ambient-окружения).
        env = git_env()
        env["GIT_EDITOR"] = "true"
        env["GIT_SEQUENCE_EDITOR"] = "true"
        return run(
            ["git", "-C", str(repo_dir), *args],
            env=env, check=False, timeout=timeout,
        )

    try:
        rebase = rebase_git("rebase", base_head)
        # Продолжаем rebase, пока конфликтуют только генерируемые JSON.
        # Пустые после разрешения коммиты (main уже содержал ту же новость)
        # пропускаем: иначе rebase навсегда встанет на «nothing to commit».
        for _ in range(10):
            if rebase.returncode == 0:
                break
            unmerged = git(
                repo_dir, "diff", "--name-only", "--diff-filter=U", check=False
            ).stdout.strip()
            if unmerged:
                if not resolve_generated_conflicts(
                    repo_dir, merge_base, base_head, pr_head, regenerable_prefixes
                ):
                    return None
                rebase = rebase_git("rebase", "--continue")
                continue
            output = (rebase.stdout + rebase.stderr).lower()
            if "nothing to commit" in output or "now empty" in output:
                rebase = rebase_git("rebase", "--skip")
                continue
            return None
        if rebase.returncode != 0:
            return None
        # Rebase мог пройти без конфликта по news.json (авто-merge разных
        # ханков): main-owned путь всё равно обязан совпадать с base_head.
        if not _apply_main_owned_news_after_rebase(
            repo_dir, merge_base, base_head, pr_head
        ):
            return None
        new_head = _rev(repo_dir, "HEAD")
        if not new_head:
            return None
        push = git(
            repo_dir, "push", "origin", f"HEAD:refs/heads/{branch}",
            f"--force-with-lease=refs/heads/{branch}:{pr_head}",
            token=token or None, check=False, timeout=timeout,
        )
        if push.returncode != 0:
            print(f"[merge] cannot push rebased {branch}: "
                  f"{redact_secret_values(push.stderr[-600:])}",
                  file=sys.stderr)
            return None
        return new_head
    finally:
        git(repo_dir, "rebase", "--abort", check=False)
        if original:
            git(repo_dir, "checkout", "--detach", original, check=False)


def _merged_pull(api: GitHub, repo: str, number: int) -> dict[str, Any] | None:
    """PR уже смержен (в т.ч. параллельным прогоном)? Вернуть merge-результат.

    GitHub отвечает 405/409 и на уже смерженный PR, а update-branch для него
    может вернуть 422-конфликт. Без этой проверки publish записал бы
    harness:failed на успешно смерженную задачу.
    """
    try:
        current = api.get_pull(repo, number) or {}
    except HarnessError as exc:
        # Перечитать PR не удалось (транзиентная ошибка API): не превращаем
        # это в harness:failed — пусть решает retry-цикл merge.
        print(f"[merge] cannot re-read PR #{number}: {exc}", file=sys.stderr)
        return None
    merge_sha = str(current.get("merge_commit_sha") or "")
    # GitHub отдаёт непустой merge_commit_sha и у ЗАКРЫТОГО БЕЗ MERGE PR
    # (sha тестового merge-коммита, например cli/cli#15474: closed,
    # merged=false, merge_commit_sha заполнен). state == "closed" сам по себе
    # не доказывает merge: успех — только при явном merged is True.
    if merge_sha and current.get("merged") is True:
        return {
            "merged": True,
            "sha": merge_sha,
            "already_merged": True,
            "head": str((current.get("head") or {}).get("sha") or ""),
            "message": "Pull Request already merged",
        }
    return None
# merge API отказывает по-разному: 405 = политика/чеки, 409 = head уехал или
# конфликт. Вызывающий (publish) по status решает, делать ли retry-цикл.
MERGE_RETRY_STATUSES = frozenset({405, 409})
# Остальные 4xx не ретраятся: повтор не изменит ответ.
MERGE_FATAL_STATUSES = frozenset({400, 401, 403, 404, 422})


class MergeError(MergeConflictError):
    """merge отклонён; ``status``/``reason`` нужны для retry-решения.

    Наследуется от MergeConflictError: вызывающий код (publish), который
    ловит конфликт merge, обязан одинаково видеть оба класса.
    """

    def __init__(
        self, message: str, *, status: int | None = None, reason: str = "", head: str = ""
    ) -> None:
        self.status = status
        self.reason = reason
        super().__init__(message, head=head)


def merge_rejection_reason(status: int, body: str) -> str:
    """Человеческая причина отказа merge API (405 и 409 различаются)."""
    text = (body or "").lower()
    if status == 409:
        if "head branch was modified" in text or "head branch is out of date" in text:
            return "head branch was modified; re-check the new head"
        if "merge conflict" in text:
            return "merge conflict with base"
        return "conflict: head branch changed or does not merge"
    if status == 405:
        if "not mergeable" in text:
            return "pull request is not mergeable (conflicts or incomplete checks)"
        if "required status check" in text or "status check" in text:
            return "required status checks are not satisfied"
        if "review" in text:
            return "required review is missing"
        if "protected branch" in text or "policy" in text:
            return "protected branch policy blocks merge"
        return "merge is not allowed"
    return "merge rejected"


def merge_pr(
    api: GitHub,
    repo: str,
    number: int,
    sha: str,
    *,
    title: str | None = None,
    message: str | None = None,
    retries: int = MERGE_ATTEMPTS,
    branch: str | None = None,
    base: str | None = None,
    repo_dir: Path | None = None,
    token: str = "",
    wait_checks: Callable[[str], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Squash merge с обновлением base между попытками.

    Инвариант: checks и merge всегда относятся к одному HEAD. Если
    update-branch или локальный rebase сдвинул head уже после
    ``wait_for_checks``, перед merge заново вызывается ``wait_checks(new_head)``
    (callback также переопубликовывает статусы на новый SHA). Без callback'а
    merge изменившегося head запрещён.

    Merge 405/409 (base ушёл вперёд / конфликт / PR уже смержен) → обновляем
    base и повторяем. На 405/409 PR перечитывается: если он уже merged
    (merged=true) с merge_commit_sha, возвращается успех, а не
    MergeConflictError. Закрытый без merge PR (state=closed, merged=false, с
    непустым merge_commit_sha — им GitHub заполняет и неслитые PR) успехом не
    считается: закрытый PR → HeadSyncError(pr_closed), иначе MergeError.
    PR при конфликте не закрывается.
    """
    last_error: Exception | None = None
    head = sha
    pr: dict[str, Any] = {"number": number, "head": {"sha": sha}}
    for attempt in range(1, retries + 1):
        before = head
        try:
            head, pr = ensure_base_updated(
                api, repo, pr,
                head=head, branch=branch, base=base, repo_dir=repo_dir,
                token=token, force=attempt > 1,
            )
        except MergeConflictError:
            merged = _merged_pull(api, repo, number)
            if merged:
                return merged
            raise
        if head != before:
            # Head сдвинулся после первичных checks: merge разрешён только
            # после повторной проверки нового HEAD.
            if wait_checks is None:
                raise HarnessError(
                    f"PR #{number}: head changed {before[:12]} → {head[:12]} "
                    "after base update, but no checks callback is wired; "
                    "refusing to merge an unverified head."
                )
            ok, reason = wait_checks(head)
            if not ok:
                raise HarnessError(
                    f"PR #{number}: checks failed on updated head "
                    f"{head[:12]}: {reason}"
                )
        try:
            if branch:
                # The merge API expected_head_sha is necessary but not
                # sufficient: re-read the PR immediately before the write so a
                # late concurrent advance cannot reuse earlier review evidence.
                try:
                    assert_pr_head(api, repo, number, head, branch=branch)
                except HeadSyncError as exc:
                    # A PR closed under us is usually a concurrent run that
                    # already merged it.  That is a success, not a transient
                    # head-sync pause: ask for the merge result before
                    # propagating pr_closed to the caller.
                    if exc.classification != "pr_closed":
                        raise
                    merged = _merged_pull(api, repo, number)
                    if merged:
                        return merged
                    raise
            result = api.merge_pull(
                repo, number, head, method="squash", title=title, message=message
            )
            if result.get("merged"):
                return {**result, "head": head}
            detail = str(result.get("message") or result)
            last_error = MergeError(f"merge not completed: {detail}", head=head)
        except GitHubError as exc:
            reason = merge_rejection_reason(exc.status, exc.body)
            if exc.status in MERGE_RETRY_STATUSES:
                # 405/409: base ушёл вперёд, конфликт или PR уже смержен.
                # Повторяем цикл с update-branch/перечитыванием PR.
                merged = _merged_pull(api, repo, number)
                if merged:
                    return merged
                last_error = MergeError(
                    f"merge rejected (HTTP {exc.status}): {reason}",
                    status=exc.status, reason=reason, head=head,
                )
            elif exc.status in MERGE_FATAL_STATUSES:
                # Остальные 4xx не ретраятся: повтор не изменит ответ.
                raise MergeError(
                    f"merge failed (HTTP {exc.status}): {reason}",
                    status=exc.status, reason=reason, head=head,
                ) from exc
            else:
                last_error = exc
        if attempt < retries:
            time.sleep(min(5 * attempt, 15))
    raise MergeError(
        f"PR #{number}: merge не удался после {retries} попыток: {last_error}. "
        "PR оставлен открытым для оператора.",
        status=getattr(last_error, "status", None),
        reason=getattr(last_error, "reason", ""),
        head=head,
    )


def wait_for_ref(
    api: GitHub,
    repo: str,
    ref: str,
    sha: str,
    *,
    timeout: int = 120,
    poll: int = 5,
) -> bool:
    """Дождаться, пока ветка действительно укажет на замерженный коммит."""
    deadline = time.monotonic() + timeout
    quoted = urllib.parse.quote(ref, safe="")
    while time.monotonic() < deadline:
        try:
            data = api.get(f"/repos/{repo}/git/ref/heads/{quoted}") or {}
            if str(data.get("object", {}).get("sha") or "") == sha:
                return True
        except GitHubError:
            pass
        time.sleep(poll)
    return False


def verify_ref(
    repo: str,
    ref: str,
    manifest: dict[str, Any],
    token: str,
) -> dict[str, Any]:
    workdir = Path(tempfile.mkdtemp(prefix="fah-verify-"))
    target = workdir / "target"
    try:
        clone_target(repo, ref, target, token)
        return verify(target, manifest)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def post_merge_verify(
    repo: str,
    branch: str,
    manifest: dict[str, Any],
    token: str,
) -> dict[str, Any]:
    return verify_ref(repo, branch, manifest, token)
