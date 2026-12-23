#!/usr/bin/env python3
"""Target-register: авто-регистрация target'а, umbrella-ишью и гигиена моста.

Авто-регистрация target'а и umbrella-ишью проекта.

Решение владельца 2026-12-14: когда в организации появляется новый
репозиторий (штатный ``manage / repo-new`` или перенос), харнес сам заводит
манифест ``core/targets/<alias>.yml`` и umbrella-ишью с лейблами
``harness:project`` + ``target:<alias>`` + ``allow-deps``. Владелец сразу
может писать задачи по target-лейблу и получать функции FAH без ручной
регистрации.

Идемпотентность:

- ``ensure_target``: существующий манифест не перезаписывается (no-op);
- ``ensure_umbrella_issue``: открытая umbrella ищется по точным лейблам;
  тело обновляется только если изменилось. Umbrella без маркера
  ``<!-- harness-umbrella:auto -->`` (например, fain #25) не трогается:
  её тело курирует владелец.

Fail-closed: ошибка GitHub API при детекте режима → дефолтный манифест;
ошибка при umbrella → сообщение в stderr и ``error`` вместо исключения
(регистрация target'а не должна падать из-за вспомогательного ишью).

Гигиена variable-моста ``HARNESS_TARGET_<ALIAS>`` (issue #88): пока PR
регистрации target'а не смержен, ``load_target`` читает манифест из repo
variable-моста. После merge файл ``targets/<alias>.yml`` приоритетнее
(``common.load_target``: файл первичен), поэтому мост становится устаревшим:

- ``cleanup`` — удалить мост одного alias'а после merge его PR регистрации;
- ``reconcile`` — пройти по всем мостам и удалить те, чей alias уже имеет
  файл ``targets/<alias>.yml``.

Fail-closed: мост без файла манифеста (target ещё не мигрирован) не
удаляется, ошибки API только логируются и не ломают регистрацию.

CLI::

    python3 scripts/target_register.py cleanup --repo owner/name --alias foo
    python3 scripts/target_register.py reconcile --repo owner/name [--json]
    python3 scripts/target_register.py ensure-target --alias foo --repo owner/name
    python3 scripts/target_register.py ensure-umbrella --core-repo owner/core \\
        --alias foo --repo owner/name
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    ALIAS_RE,
    PROJECT_LABEL,
    TARGETS_DIR,
    GitHub,
    GitHubError,
    HarnessError,
    issue_labels,
    label_color,
    target_variable_name,
)

BRIDGE_PREFIX = "HARNESS_TARGET_"
# Маркер «эту umbrella ведёт харнес»: тело можно обновлять. Umbrella без
# маркера (fain #25) не трогаем, чтобы не затереть курируемый владельцем текст.
UMBRELLA_MARKER = "<!-- harness-umbrella:auto -->"
# Карточку проекта в umbrella пишет test_user (work/scripts/test_user.py).
TEST_USER_CARD_MARKER = "<!-- test-user-card v1 -->"
UMBRELLA_TITLE = "[{alias}] Umbrella проекта {repo}"
CHRONICLE_URL = "https://free-autonomy-harness.github.io/fah-chronicle/"
CONSOLE_URL = "https://free-autonomy-harness.github.io/harness-console/"
# ALIAS_RE один на весь харнес: он живёт в scripts/repo_new.py и приходит
# сюда через scripts/common.py (load_target проверяет им же).
REPO_RE = re.compile(r"^[^/\s]+/[^/\s]+$")

# Маркеры содержимого репозитория для автодетекта режима/профиля.
PYTHON_MARKERS = frozenset(
    {"pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "Pipfile", "tox.ini"}
)
NODE_MARKERS = frozenset({"package.json"})
SITE_MARKERS = frozenset({"index.html"})


def log(message: str) -> None:
    """Предупреждение в stderr: stdout занят результатом CLI."""
    print(f"target-register: {message}", file=sys.stderr)


# ------------------------------------------------------- variable-мост (issue #88)
def manifest_aliases(targets_dir: str | Path | None = None) -> list[str]:
    """Alias'ы, для которых файл ``targets/<alias>.yml`` уже существует."""
    return sorted(path.stem for path in Path(targets_dir or TARGETS_DIR).glob("*.yml"))


def bridge_variables(variable_names: Iterable[str]) -> list[str]:
    """Только имена мостов ``HARNESS_TARGET_*`` из списка repo variables."""
    return sorted(
        {
            str(name)
            for name in variable_names
            if str(name).startswith(BRIDGE_PREFIX)
        }
    )


def stale_bridge_variables(
    variable_names: Iterable[str], migrated_aliases: Iterable[str]
) -> list[str]:
    """Мосты, чьё имя совпадает с мигрированным alias'ом (без чтения значения).

    Это грубый фильтр по имени; ``reconcile`` дополнительно сверяет alias из
    JSON, чтобы не удалить мост другого alias'а с той же нормализованной
    формой имени (``my-project`` и ``my_project`` → ``MY_PROJECT``).
    """
    migrated = {target_variable_name(alias) for alias in migrated_aliases}
    return [name for name in bridge_variables(variable_names) if name in migrated]


def bridge_alias(raw: str | None) -> str | None:
    """Alias из JSON-значения моста; None, если значение не разобрать."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        # ValueError покрывает JSONDecodeError и лимит 4300 цифр у int;
        # RecursionError — глубокая вложенность значения repo variable.
        return None
    if not isinstance(data, dict):
        return None
    alias = data.get("alias")
    return str(alias) if alias else None


def cleanup_bridge(
    api: Any,
    repo: str,
    alias: str,
    *,
    targets_dir: str | Path | None = None,
    force: bool = False,
) -> bool:
    """Удалить мост alias'а; True только при успешном удалении.

    Без ``targets/<alias>.yml`` переменная не трогается (``force`` снимает
    только эту проверку): иначе cleanup мог бы осиротить ещё не
    мигрированный target. Значение переменной читается и распаковывается как
    JSON: удаляем, только если оно называет ровно запрошенный alias (иначе
    при коллизии нормализации ``my-project``/``my_project`` можно снести
    чужой мост). Ошибка чтения переменной пробрасывается (это не удаление),
    ошибка DELETE логируется и возвращает False (fail-soft только delete).
    """
    name = target_variable_name(alias)
    manifest = Path(targets_dir or TARGETS_DIR) / f"{alias}.yml"
    if not force and not manifest.exists():
        log(f"skip {name}: {manifest} отсутствует, мост ещё нужен")
        return False
    try:
        raw = api.get_variable(repo, name)
    except (GitHubError, HarnessError) as exc:
        if int(getattr(exc, "status", 0) or 0) == 404:
            log(f"skip {name}: переменной нет в {repo}")
            return False
        raise
    named = bridge_alias(raw)
    if named != alias:
        log(
            f"keep {name}: значение называет alias {named!r}, "
            f"а чистим {alias!r} — чужой мост не трогаем"
        )
        return False
    try:
        api.delete_variable(repo, name)
    except (GitHubError, HarnessError) as exc:
        log(f"warning: {name} не удалена в {repo}: {exc}")
        return False
    log(f"{name} удалена в {repo} (манифест уже в main)")
    return True


@dataclass
class ReconcileReport:
    """Итог reconcile: что видели, что удалили и что осталось."""

    aliases: list[str] = field(default_factory=list)
    bridges: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    remaining: list[str] = field(default_factory=list)
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "aliases": self.aliases,
            "bridges": self.bridges,
            "deleted": self.deleted,
            "remaining": self.remaining,
            "error": self.error,
        }


def reconcile(
    api: Any, repo: str, targets_dir: str | Path | None = None
) -> ReconcileReport:
    """Удалить мосты target'ов, у которых уже есть файл манифеста.

    Мост удаляется, только если его JSON называет alias с существующим
    ``targets/<alias>.yml``. Переменные ещё не мигрированных alias'ов, чужие
    alias'ы при коллизии нормализации имени и нечитаемые значения остаются.
    Ошибки API логируются: reconcile никогда не бросает.
    """
    aliases = manifest_aliases(targets_dir)
    migrated = set(aliases)
    report = ReconcileReport(aliases=aliases)
    try:
        variables = api.list_variables(repo)
    except (GitHubError, HarnessError) as exc:
        report.error = str(exc)
        log(f"warning: не удалось прочитать variables в {repo}: {exc}")
        return report
    report.bridges = bridge_variables(variables)
    for name in report.bridges:
        try:
            raw = api.get_variable(repo, name)
        except (GitHubError, HarnessError) as exc:
            # Fail-soft только DELETE: ошибка чтения моста попадает в
            # report.error и делает exit code ненулевым (main).
            log(f"warning: {name}: значение не прочитано ({exc}) — оставляю")
            report.remaining.append(name)
            if not report.error:
                report.error = f"{name}: {exc}"
            continue
        alias = bridge_alias(raw)
        if alias is None or alias not in migrated:
            log(f"keep {name}: alias {alias!r} ещё без файла манифеста")
            report.remaining.append(name)
            continue
        try:
            api.delete_variable(repo, name)
        except (GitHubError, HarnessError) as exc:
            log(f"warning: {name} не удалена в {repo}: {exc}")
            report.remaining.append(name)
            continue
        report.deleted.append(name)
    return report


# ------------------------------------------------------------- auto-registration
def _validate(alias: str, repo: str) -> None:
    if not ALIAS_RE.fullmatch(str(alias or "")):
        raise HarnessError(f"invalid target alias {alias!r}")
    if not REPO_RE.fullmatch(str(repo or "")):
        raise HarnessError(f"invalid target repo {repo!r}: expected owner/name")


def detect_mode_profile(entries: Iterable[str]) -> tuple[str, str]:
    """Режим и профиль verify по корню репозитория (mode, profile).

    Порядок важен: Node-приложение (package.json) приоритетнее index.html
    (Vite кладёт index.html в корень), статический сайт — index.html без
    package.json; Python — по маркерам или ``*.py``. Неизвестное содержимое
    → ``app`` без профиля (минимальный манифест, как у свежих репо).
    """
    names = {str(name) for name in entries}
    if names & NODE_MARKERS:
        return "app", "node-app"
    if names & SITE_MARKERS:
        return "site", "static-site"
    if names & PYTHON_MARKERS or any(name.endswith(".py") for name in names):
        return "python", ""
    return "app", ""


def repo_contents(gh: Any, repo: str) -> list[str]:
    """Имена файлов/каталогов в корне репозитория (contents API).

    Пустой репозиторий отдаёт 404 («This repository is empty») — это не
    ошибка, а пустой список: только что созданное репо ещё без коммита.
    """
    try:
        payload = gh.get(f"/repos/{repo}/contents/")
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", 0) == 404:
            return []
        raise
    if not isinstance(payload, list):
        return []
    return [
        str(item.get("name") or "")
        for item in payload
        if isinstance(item, dict) and item.get("name")
    ]


def new_target_manifest(
    alias: str,
    repo: str,
    branch: str = "main",
    *,
    mode: str = "app",
    profile: str = "",
    require_native_ci: bool = False,
) -> dict[str, Any]:
    """Минимальный манифест нового target'а.

    ``allow-tests`` разрешаем сразу: новый проект приходит без тестов, и
    guard иначе остановил бы первый же патч. ``require_external_verify`` —
    как в target-register workflow: мост до merge не должен быть слабее
    файла. ``require_native_ci`` по умолчанию false: до первого bootstrap PR
    native CI ещё не существует (guard не даёт агенту создать workflow).
    Как только CI в target-репо появился, ensure_target поднимает флаг в
    уже сохранённом манифесте (не «залипаем» на false).
    """
    manifest: dict[str, Any] = {
        "alias": alias,
        "repo": repo,
        "branch": branch or "main",
        "mode": mode or "app",
    }
    if profile:
        manifest["profile"] = profile
    manifest.update(
        {
            "verify": [],
            "auto_labels": ["allow-tests"],
            "require_external_verify": True,
            "require_native_ci": bool(require_native_ci),
        }
    )
    return manifest


# Бюджет разворачивания манифеста. safe_load разрешает YAML-алиасы в общие
# объекты (DAG), а json.dumps копирует каждый алиас целиком: 393-байтный YAML
# с ×10 на уровень разворачивается в 58 MB строки на 6 уровнях (сотни MiB RSS,
# секунды), дальше — OOM. Считаем развёрнутый размер с memo по id: стоимость
# DAG считается за O(уникальных узлов), даже когда развёрнутый размер
# экспоненциален. Легитимный манифест (verify-команды, лейблы) на порядки
# меньше лимита.
MANIFEST_MAX_NODES = 10_000
# Top-level ключ манифеста — имя поля, а не данные: легитимные ключи
# (repo/branch/verify/auto_labels/...) короче 20 символов. Ключ длиннее
# лимита раздувает YAML без пользы, поэтому это доменная ошибка.
MANIFEST_MAX_KEY_CHARS = 200


def _expanded_nodes(value: Any, memo: dict[int, int], active: set[int]) -> int:
    """Развёрнутый размер значения (алиасы считаются повторно), с memo.

    ``memo`` по id объекта делает обход линейным по уникальным узлам;
    ``active`` ловит цикл якорей (json.dumps на нём тоже падает).
    Сумма обрезается на превышении бюджета: точное значение не нужно,
    а гигантские int'ы экспоненциальной глубины не накапливаются.
    """
    if isinstance(value, str):
        # Скаляр копируется на каждое вхождение алиаса: 1MB-строка x1000
        # вхождений даёт 1GB при 1000 "узлах". Заряжаем длину.
        return 1 + len(value) // 64
    if isinstance(value, (bytes, bytearray)):
        return 1 + len(value) // 64
    if not isinstance(value, (dict, list, tuple)):
        return 1
    key = id(value)
    if key in memo:
        return memo[key]
    if key in active:
        raise HarnessError("цикл из YAML-якорей")
    active.add(key)
    total = 1
    try:
        if isinstance(value, dict):
            for item_key, item_value in value.items():
                total += _expanded_nodes(item_key, memo, active)
                total += _expanded_nodes(item_value, memo, active)
                if total > MANIFEST_MAX_NODES:
                    break
        else:
            for item in value:
                total += _expanded_nodes(item, memo, active)
                if total > MANIFEST_MAX_NODES:
                    break
    finally:
        active.discard(key)
    memo[key] = total
    return total


def _field_segment(key: Any) -> str:
    """Сегмент пути для сообщения об ошибке (str() ключа-экзотики может падать)."""
    try:
        return str(key)
    except (TypeError, ValueError):  # int больше 4300 цифр и подобное
        return type(key).__name__


def _key_text(key: Any, alias: str) -> str:
    """Строка top-level ключа манифеста: fail-closed вместо ValueError.

    ``str()`` int'а больше лимита 4300 цифр бросает ValueError, а ключ
    длиннее ``MANIFEST_MAX_KEY_CHARS`` раздувает YAML без пользы. Оба
    случая недостижимы через ensure_target/CLI, но render — публичная
    функция, и падение голым ValueError из f-строки недопустимо.
    """
    try:
        text = str(key)
    except (TypeError, ValueError) as exc:
        raise HarnessError(
            f"target {alias}: top-level ключ манифеста ({type(key).__name__}) "
            f"не приводится к строке ({type(exc).__name__})"
        ) from exc
    if len(text) > MANIFEST_MAX_KEY_CHARS:
        raise HarnessError(
            f"target {alias}: top-level ключ манифеста ({type(key).__name__}) "
            f"длиннее {MANIFEST_MAX_KEY_CHARS} символов"
        )
    return text


def _check_finite(
    value: Any, alias: str, *, _where: str = "manifest", _seen: set[int] | None = None
) -> None:
    """Fail-closed: в манифесте не должно быть non-finite float (``.nan``/``.inf``).

    YAML ``.nan``/``.inf`` дают float nan/inf, а ``json.dumps`` по умолчанию
    пишет их как NaN/Infinity — расширение JSON, которое не принимает строгий
    потребитель (variable-мост, ``--json-out``). ``render`` дополнительно
    ловит это через allow_nan=False и вызывает этот обход сам, но путь
    «манифест уже существует» (status exists) ничего не рендерит. Обход с
    memo по id: YAML-алиасы и циклы якорей не разворачиваются бесконечно.
    """
    if isinstance(value, float):
        if not math.isfinite(value):
            raise HarnessError(
                f"target {alias}: манифест содержит нефинитный float "
                f"({value!r}) в {_where} — JSON-мост требует конечных чисел"
            )
        return
    if not isinstance(value, (dict, list, tuple)):
        return
    if _seen is None:
        _seen = set()
    marker = id(value)
    if marker in _seen:
        return
    _seen.add(marker)
    if isinstance(value, dict):
        for item_key, item_value in value.items():
            where = f"{_where}.{_field_segment(item_key)}"
            _check_finite(item_key, alias, _where=where, _seen=_seen)
            _check_finite(item_value, alias, _where=where, _seen=_seen)
    else:
        for index, item in enumerate(value):
            _check_finite(item, alias, _where=f"{_where}[{index}]", _seen=_seen)


def _check_manifest_budget(manifest: dict[str, Any], alias: str) -> None:
    """Fail-closed бюджет разворачивания: вызывается до str()/json.dumps."""
    try:
        nodes = _expanded_nodes(manifest, {}, set())
    except HarnessError as exc:
        raise HarnessError(f"target {alias}: {exc}") from exc
    except RecursionError as exc:
        raise HarnessError(
            f"target {alias}: манифест слишком глубоко вложен"
        ) from exc
    if nodes > MANIFEST_MAX_NODES:
        raise HarnessError(
            f"target {alias}: манифест разворачивается больше чем в "
            f"{MANIFEST_MAX_NODES} узлов (вероятный alias-bomb)"
        )


def render_target_manifest(manifest: dict[str, Any]) -> str:
    """YAML-файл манифеста: простой ``key: <json>`` без PyYAML.

    JSON-значения (строка/список/объект) — валидный YAML-flow, поэтому
    target-register workflow может писать файл на раннере без установки
    зависимостей. ``alias`` опускается: он выводится из имени файла.
    """
    alias = _field_segment(manifest.get("alias") or "")
    # Бюджет до _check_finite: оба обхода рекурсивны, но бюджет уже
    # превращает RecursionError глубокого манифеста в HarnessError.
    _check_manifest_budget(manifest, alias)
    # Весь манифест, включая top-level ключи: json.dumps сериализует только
    # значения, а ключ-float `inf` рендерился как валидная YAML-строка `inf: 1`.
    try:
        _check_finite(manifest, alias)
    except RecursionError as exc:
        raise HarnessError(f"target {alias}: манифест слишком глубоко вложен") from exc
    lines = [
        f"# Target `{alias}`: репозиторий зарегистрирован харнесом автоматически.",
        "# Манифест минимальный: verify/профили дополняются по мере bootstrap.",
    ]
    for key, value in manifest.items():
        if key == "alias":
            continue
        key_text = _key_text(key, alias)
        try:
            # allow_nan=False: YAML `.nan`/`.inf` дают float nan/inf, а
            # json.dumps по умолчанию пишет NaN/Infinity — JSON-расширение,
            # которое YAML обратно читает строкой (не round-trip). Строгий
            # JSON вместо этого отказывает доменной ошибкой.
            encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        except (TypeError, RecursionError, ValueError) as exc:
            # YAML-дата (TypeError), слишком глубокая вложенность
            # (RecursionError), цикл из YAML-якорей или нефинитный float
            # (ValueError) — доменная ошибка манифеста, а не падение рендера.
            # repr(key) для huge int сам бросает ValueError: только сегмент.
            raise HarnessError(
                f"target {alias}: не удалось сериализовать поле "
                f"{_field_segment(key)!r}: {exc}"
            ) from exc
        lines.append(f"{key_text}: {encoded}")
    return "\n".join(lines) + "\n"


def _repo_has_ci(gh: Any, repo: str, entries: Iterable[str]) -> bool:
    """Есть ли в target-репо workflow'ы (``.github/workflows``)."""
    if ".github" not in {str(name) for name in entries}:
        return False
    try:
        payload = gh.get(f"/repos/{repo}/contents/.github/workflows")
    except Exception as exc:  # noqa: BLE001
        if int(getattr(exc, "status", 0) or 0) == 404:
            return False
        raise
    return bool(payload)


def _read_manifest(path: Path, alias: str) -> dict[str, Any]:
    """Прочитать уже сохранённый манифест (YAML) без подмены дефолтами."""
    import yaml  # лениво: не всем потребителям target_register нужен YAML

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise HarnessError(f"target {alias}: не удалось прочитать {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise HarnessError(f"target {alias}: invalid YAML in {path}: {exc}") from exc
    except (ValueError, RecursionError) as exc:
        # ValueError покрывает лимит 4300 цифр у int, битый UTF-8 файла
        # (UnicodeDecodeError) и ошибки конструкторов YAML; RecursionError —
        # глубокая вложенность: парсер упирается в лимит рекурсии.
        raise HarnessError(
            f"target {alias}: YAML в {path} не разбирается "
            f"({type(exc).__name__}: {exc})"
        ) from exc
    if not isinstance(data, dict):
        raise HarnessError(f"target {alias}: {path} must be a mapping")
    data.setdefault("alias", alias)
    return data


def _verify_manifest(
    manifest: dict[str, Any], alias: str, repo: str, branch: str
) -> None:
    """Fail-closed: манифест alias'а обязан указывать на тот же repo/branch."""
    declared_repo = str(manifest.get("repo") or "").strip()
    if declared_repo != repo:
        raise HarnessError(
            f"target {alias}: манифест указывает repo {declared_repo!r}, "
            f"а запрошен {repo!r} — регистрация требует проверки оператором"
        )
    declared_branch = str(manifest.get("branch") or "").strip()
    if branch and declared_branch != branch:
        raise HarnessError(
            f"target {alias}: манифест указывает branch {declared_branch!r}, "
            f"а запрошена {branch!r} — регистрация требует проверки оператором"
        )


def ensure_target(
    repo: str,
    alias: str,
    *,
    gh: Any | None = None,
    targets_dir: Path | str | None = None,
    branch: str = "main",
) -> tuple[str, dict[str, Any]]:
    """Создать ``targets/<alias>.yml``, если его ещё нет.

    Возвращает ``(status, manifest)``: ``created`` после записи файла,
    ``updated`` если у уже зарегистрированного target'а появился CI и
    require_native_ci поднят с false на true, ``exists`` иначе (реальный
    манифест из файла, не синтетический дефолт).

    Режим/профиль определяются по содержимому репозитория. Ошибка детекта не
    маскируется дефолтным ``app``: 404 get_repo и прочие ошибки API → ошибка
    (регистрация требует проверки оператором), иначе молчаливый app-манифест
    скрыл бы сломанный target. Существующий манифест сверяется с запрошенными
    repo/branch (fail-closed при расхождении).
    """
    _validate(alias, repo)
    directory = Path(targets_dir) if targets_dir is not None else TARGETS_DIR
    path = directory / f"{alias}.yml"
    if path.is_symlink() and not path.exists():
        # exists() идёт по симлинку: у битого он False, и write_text ниже
        # создал бы файл в цели симлинка (вне targets/) как «created».
        # Fail-closed: битый манифест-симлинк не чиним молча.
        raise HarnessError(
            f"target {alias}: {path} — битый симлинк; манифест не пишется в его цель"
        )
    if path.exists():
        manifest = _read_manifest(path, alias)
        # YAML `.nan`/`.inf` в уже существующем манифесте: status exists
        # ничего не рендерит, и --json-out писал бы нестрогий JSON
        # (NaN/Infinity). Доменная ошибка до бюджета и сверки repo/branch.
        _check_finite(manifest, alias)
        # Бюджет до str() полей (_verify_manifest) и до --json-out:
        # render проверяет его только на пути перезаписи.
        _check_manifest_budget(manifest, alias)
        _verify_manifest(manifest, alias, repo, branch)
        if gh is not None and not bool(manifest.get("require_native_ci")):
            if _repo_has_ci(gh, repo, repo_contents(gh, repo)):
                manifest["require_native_ci"] = True
                path.write_text(render_target_manifest(manifest), encoding="utf-8")
                log(f"target {alias}: CI появился — require_native_ci -> true")
                return "updated", manifest
        return "exists", manifest

    mode, profile, has_ci = "app", "", False
    if gh is not None:
        try:
            gh.get_repo(repo)
        except GitHubError as exc:
            if exc.status == 404:
                raise HarnessError(f"target repo {repo} not found (404)") from exc
            raise HarnessError(
                f"target {alias}: не удалось проверить {repo} ({exc}) — "
                "регистрация требует проверки оператором"
            ) from exc
        try:
            entries = repo_contents(gh, repo)
            mode, profile = detect_mode_profile(entries)
            has_ci = _repo_has_ci(gh, repo, entries)
        except (GitHubError, HarnessError) as exc:
            raise HarnessError(
                f"target {alias}: не удалось определить режим по {repo} "
                f"({exc}) — регистрация требует проверки оператором"
            ) from exc
    manifest = new_target_manifest(
        alias,
        repo,
        branch,
        mode=mode,
        profile=profile,
        require_native_ci=has_ci,
    )
    directory.mkdir(parents=True, exist_ok=True)
    path.write_text(render_target_manifest(manifest), encoding="utf-8")
    log(f"target {alias}: created {path} (mode {mode or 'app'}, profile {profile or '-'})")
    return "created", manifest


# -------------------------------------------------------------------- umbrella
def umbrella_body(
    alias: str,
    repo: str,
    *,
    tasks: Iterable[dict[str, Any]] = (),
    test_user: str = "",
) -> str:
    """Тело авто-umbrella: ссылки проекта + открытые задачи + test-user.

    Тело детерминировано (без timestamp): повторный вызов не меняет текст
    без причины, поэтому PATCH уходит только при реальном изменении.
    """
    task_lines: list[str] = []
    for task in tasks:
        try:
            number = int(task.get("number") or 0)
        except (TypeError, ValueError):
            continue
        if not number:
            continue
        title = str(task.get("title") or "").strip()
        task_lines.append(f"- [ ] #{number} {title}".rstrip())
    lines = [
        UMBRELLA_MARKER,
        f"## Umbrella проекта `{alias}`",
        "",
        f"- Репозиторий: https://github.com/{repo}",
        f"- Target-манифест: `core/targets/{alias}.yml`",
        f"- Хроника: {CHRONICLE_URL}#r-{alias}",
        f"- Консоль: {CONSOLE_URL}",
        f"- Вердикты test-user: {test_user or 'пока нет (карточка проекта появится после первого прогона)'}",
        "",
        "### Открытые задачи",
        *(task_lines or ["- —"]),
        "",
        "_Umbrella ведётся харнесом: тело обновляется идемпотентно, "
        "комментарии (карточка test-user) не трогаются._",
    ]
    return "\n".join(lines) + "\n"


def _target_tasks(
    gh: Any, core_repo: str, alias: str, *, exclude: int = 0, limit: int = 20
) -> list[dict[str, Any]]:
    """Открытые задачи target'а для umbrella (сама umbrella исключена).

    Ошибка списка не роняет umbrella: секция остаётся с «—», следующий
    прогон обновит тело.
    """
    try:
        items = gh.list_issues(
            core_repo, labels=[f"target:{alias}"], state="open", limit=100
        )
    except Exception as exc:  # noqa: BLE001
        log(f"umbrella {alias}: tasks list failed ({exc})")
        return []
    out: list[dict[str, Any]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        number = int(item.get("number") or 0)
        if not number or number == exclude:
            continue
        if PROJECT_LABEL in issue_labels(item):
            continue
        out.append(item)
        if len(out) >= limit:
            break
    return out


def _test_user_summary(gh: Any, core_repo: str, number: int) -> str:
    """Последний вердикт test-user из карточки проекта (если уже есть).

    Карточка редактируется на месте, но в истории ленты могут остаться её
    старые версии: комментарии читаем от новых к старым и возвращаем вердикт
    из самой свежей карточки (внутри карточки — последнюю строку вердикта),
    а не первый попавшийся из старых.
    """
    try:
        comments = list(gh.issue_comments(core_repo, number) or [])
    except Exception as exc:  # noqa: BLE001
        log(f"umbrella #{number}: comments read failed ({exc})")
        return ""
    for comment in reversed(comments):
        body = str((comment or {}).get("body") or "")
        if TEST_USER_CARD_MARKER not in body:
            continue
        verdict = ""
        for line in body.splitlines():
            text = line.strip().lstrip("-").strip()
            if text.startswith("Последний вердикт:"):
                verdict = text
        if verdict:
            return verdict
    return ""


def _ensure_umbrella_issue(
    gh: Any,
    core_repo: str,
    alias: str,
    repo: str,
    *,
    task_limit: int = 20,
) -> str:
    _validate(alias, repo)
    target_label = f"target:{alias}"
    labels = [PROJECT_LABEL, target_label, "allow-deps"]
    for name in labels:
        gh.ensure_label(core_repo, name, label_color(name))

    found = [
        item
        for item in gh.list_issues(
            core_repo, labels=[PROJECT_LABEL, target_label], state="open"
        )
        or []
        if isinstance(item, dict)
    ]
    found.sort(
        key=lambda item: (
            str(item.get("created_at") or ""),
            int(item.get("number") or 0),
        )
    )
    managed = [item for item in found if UMBRELLA_MARKER in str(item.get("body") or "")]
    if found and not managed:
        # Курируемая вручную umbrella (fain #25): не перезаписываем тело
        # и не плодим вторую.
        log(
            f"umbrella {alias}: #{int(found[0].get('number') or 0)} без маркера "
            "авто-umbrella — не трогаю"
        )
        return "kept"
    if managed:
        issue = managed[0]
        number = int(issue.get("number") or 0)
        body = str(issue.get("body") or "")
        current = set(issue_labels(issue))
        missing = [name for name in labels if name not in current]
        if missing:
            gh.add_labels(core_repo, number, missing)
        tasks = _target_tasks(gh, core_repo, alias, exclude=number, limit=task_limit)
        body_new = umbrella_body(
            alias,
            repo,
            tasks=tasks,
            test_user=_test_user_summary(gh, core_repo, number),
        )
        if body_new.strip() != body.strip():
            gh.update_issue(core_repo, number, body=body_new)
            return "updated"
        return "exists"

    tasks = _target_tasks(gh, core_repo, alias, limit=task_limit)
    created = gh.create_issue(
        core_repo,
        UMBRELLA_TITLE.format(alias=alias, repo=repo),
        umbrella_body(alias, repo, tasks=tasks),
        labels=labels,
    )
    number = int(created.get("number") or 0) if isinstance(created, dict) else 0
    log(f"umbrella {alias}: created #{number or '?'} in {core_repo}")
    return "created"


def ensure_umbrella_issue(
    gh: Any,
    core_repo: str,
    alias: str,
    repo: str,
    *,
    task_limit: int = 20,
    strict: bool = False,
) -> str:
    """Создать/обновить umbrella-ишью target'а; ошибка API не роняет поток.

    Возвращает ``created``/``updated``/``exists``/``kept``/``error``.
    ``kept`` — открытая umbrella без маркера (ручная, не наша). При
    ``strict=True`` ошибка API пробрасывается (для тестов/CLI с проверкой).
    """
    try:
        return _ensure_umbrella_issue(
            gh, core_repo, alias, repo, task_limit=task_limit
        )
    except Exception as exc:  # noqa: BLE001 — fail-soft: регистрация важнее umbrella
        log(f"umbrella {alias}: skipped after API error: {exc}")
        if strict:
            raise
        return "error"


# ------------------------------------------------------------------------ CLI
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    cleanup = sub.add_parser("cleanup", help="удалить мост alias'а после merge")
    cleanup.add_argument("--repo", required=True, help="owner/name репо core")
    cleanup.add_argument("--alias", required=True)
    cleanup.add_argument("--targets-dir", default=str(TARGETS_DIR))
    cleanup.add_argument(
        "--force", action="store_true", help="удалить даже без targets/<alias>.yml"
    )

    rec = sub.add_parser("reconcile", help="удалить устаревшие мосты всех target'ов")
    rec.add_argument("--repo", required=True, help="owner/name репо core")
    rec.add_argument("--targets-dir", default=str(TARGETS_DIR))
    rec.add_argument("--json", action="store_true")

    target = sub.add_parser(
        "ensure-target", help="создать targets/<alias>.yml, если его ещё нет"
    )
    target.add_argument("--alias", required=True)
    target.add_argument("--repo", required=True)
    target.add_argument("--branch", default="main")
    target.add_argument(
        "--json-out", default="", help="куда сохранить JSON манифеста (variable-мост)"
    )

    umbrella = sub.add_parser(
        "ensure-umbrella", help="создать/обновить umbrella-ишью target'а"
    )
    umbrella.add_argument("--core-repo", required=True, help="owner/name очереди задач")
    umbrella.add_argument("--alias", required=True)
    umbrella.add_argument("--repo", required=True)

    args = parser.parse_args(argv)
    if args.command == "cleanup":
        try:
            cleanup_bridge(
                GitHub(),
                args.repo,
                args.alias,
                targets_dir=args.targets_dir,
                force=args.force,
            )
        except (GitHubError, HarnessError) as exc:
            # Fail-soft только у самого DELETE; ошибка чтения моста — exit 1.
            log(f"cleanup failed: {exc}")
            return 1
        return 0
    if args.command == "reconcile":
        report = reconcile(GitHub(), args.repo, args.targets_dir)
        if args.json:
            print(json.dumps(report.as_dict(), ensure_ascii=False, sort_keys=True))
        else:
            print(
                "target-register reconcile: "
                f"targets={len(report.aliases)} bridges={len(report.bridges)} "
                f"deleted={','.join(report.deleted) or '-'} "
                f"remaining={','.join(report.remaining) or '-'}"
            )
        # Ошибки list/read (report.error) роняют job; ошибки отдельных DELETE
        # остаются fail-soft и видны в remaining.
        return 1 if report.error else 0
    if args.command == "ensure-target":
        status, manifest = ensure_target(
            args.repo, args.alias, gh=GitHub(), branch=args.branch
        )
        if args.json_out:
            try:
                # allow_nan=False: мост обязан получить строгий JSON. Выше
                # ensure_target уже отклонил нефинитные float, это второй барьер.
                payload = json.dumps(manifest, ensure_ascii=False, allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise HarnessError(
                    f"target {args.alias}: манифест не сериализуется в строгий "
                    f"JSON: {exc}"
                ) from exc
            Path(args.json_out).write_text(payload, encoding="utf-8")
        print(f"target {args.alias}: {status}")
        return 0
    status = ensure_umbrella_issue(
        GitHub(), args.core_repo, args.alias, args.repo
    )
    print(f"umbrella {args.alias}: {status}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
