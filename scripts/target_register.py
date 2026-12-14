#!/usr/bin/env python3
"""Авто-регистрация target'а и umbrella-ишью проекта.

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
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    PROJECT_LABEL,
    TARGETS_DIR,
    GitHub,
    HarnessError,
    issue_labels,
    label_color,
)

# Маркер «эту umbrella ведёт харнес»: тело можно обновлять. Umbrella без
# маркера (fain #25) не трогаем, чтобы не затереть курируемый владельцем текст.
UMBRELLA_MARKER = "<!-- harness-umbrella:auto -->"
# Карточку проекта в umbrella пишет test_user (work/scripts/test_user.py).
TEST_USER_CARD_MARKER = "<!-- test-user-card v1 -->"
UMBRELLA_TITLE = "[{alias}] Umbrella проекта {repo}"
CHRONICLE_URL = "https://free-autonomy-harness.github.io/fah-chronicle/"
CONSOLE_URL = "https://free-autonomy-harness.github.io/harness-console/"
ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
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


def _validate(alias: str, repo: str) -> None:
    if not ALIAS_RE.fullmatch(str(alias or "")):
        raise HarnessError(f"invalid target alias {alias!r}")
    if not REPO_RE.fullmatch(str(repo or "")):
        raise HarnessError(f"invalid target repo {repo!r}: expected owner/name")


# ------------------------------------------------------------------ detection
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


# ------------------------------------------------------------------- manifest
def new_target_manifest(
    alias: str,
    repo: str,
    branch: str = "main",
    *,
    mode: str = "app",
    profile: str = "",
) -> dict[str, Any]:
    """Минимальный манифест нового target'а.

    ``allow-tests`` разрешаем сразу: новый проект приходит без тестов, и
    guard иначе остановил бы первый же патч. ``require_external_verify`` —
    как в target-register workflow: мост до merge не должен быть слабее
    файла. ``require_native_ci: false`` — до первого bootstrap PR native CI
    ещё не существует (guard не даёт агенту создать workflow).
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
            "require_native_ci": False,
        }
    )
    return manifest


def render_target_manifest(manifest: dict[str, Any]) -> str:
    """YAML-файл манифеста: простой ``key: <json>`` без PyYAML.

    JSON-значения (строка/список/объект) — валидный YAML-flow, поэтому
    target-register workflow может писать файл на раннере без установки
    зависимостей. ``alias`` опускается: он выводится из имени файла.
    """
    alias = str(manifest.get("alias") or "")
    lines = [
        f"# Target `{alias}`: репозиторий зарегистрирован харнесом автоматически.",
        "# Манифест минимальный: verify/профили дополняются по мере bootstrap.",
    ]
    for key, value in manifest.items():
        if key == "alias":
            continue
        lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    return "\n".join(lines) + "\n"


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
    ``exists`` для уже зарегистрированного target'а (файл не трогается).
    Режим/профиль определяются по содержимому репозитория; ошибка API
    детекта не мешает регистрации — пишется дефолтный ``app``-манифест.
    """
    _validate(alias, repo)
    directory = Path(targets_dir) if targets_dir is not None else TARGETS_DIR
    path = directory / f"{alias}.yml"
    if path.exists():
        return "exists", new_target_manifest(alias, repo, branch)

    mode, profile = "app", ""
    if gh is not None:
        try:
            mode, profile = detect_mode_profile(repo_contents(gh, repo))
        except Exception as exc:  # noqa: BLE001 — детект не должен блокировать регистрацию
            log(f"detect mode for {repo} failed ({exc}); default mode app")
    manifest = new_target_manifest(alias, repo, branch, mode=mode, profile=profile)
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
    """Последний вердикт test-user из карточки проекта (если уже есть)."""
    try:
        comments = list(gh.issue_comments(core_repo, number) or [])
    except Exception as exc:  # noqa: BLE001
        log(f"umbrella #{number}: comments read failed ({exc})")
        return ""
    for comment in comments:
        body = str((comment or {}).get("body") or "")
        if TEST_USER_CARD_MARKER not in body:
            continue
        for line in body.splitlines():
            text = line.strip().lstrip("-").strip()
            if text.startswith("Последний вердикт:"):
                return text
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
    if args.command == "ensure-target":
        status, manifest = ensure_target(
            args.repo, args.alias, gh=GitHub(), branch=args.branch
        )
        if args.json_out:
            Path(args.json_out).write_text(
                json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
            )
        print(f"target {args.alias}: {status}")
        return 0
    status = ensure_umbrella_issue(
        GitHub(), args.core_repo, args.alias, args.repo
    )
    print(f"umbrella {args.alias}: {status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
