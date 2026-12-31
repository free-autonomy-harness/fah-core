#!/usr/bin/env python3
"""P2.9: проектный отчёт для человека — «что произошло с живыми проектами».

Проблема (формулировка владельца 2026-12-07): коммиты в sandbox/lab есть,
issues закрыты, и непонятно, что вообще произошло. Разрозненные артефакты
(PR в target-репо, merge sha, закрытые issue в core, вердикты тест-юзера на
founding-issue) никто не складывал в одну картинку.

Скрипт собирает по каждому target-проекту и рендерит короткий markdown:

- последний вердикт тестирующего юзера на founding-issue (✅/⚠️ + дата);
- слитые PR (новые сверху): PR → задача (issue из ветки `harness/issue-N`
  или `harness/spec-N`) → merge sha;
- свежие коммиты main (в т.ч. вне PR-мержей — scaffold/bot-коммиты);
- задачи проекта: открытые (очередь) и закрытые (сделано).

Только сбор фактов и рендер — решений скрипт не принимает. Самодостаточен:
только stdlib; GitHub-клиент инжектится (утка, как в `scripts/daily.py`).

CLI::

    python scripts/project_report.py --issue-repo o/core \
        --targets core/targets --out report.md [--comment-issue N]

При ``--comment-issue`` отчёт публикуется комментарием в дневник; при
``--comment-if-changed`` — только если текст изменился относительно последнего
комментария с маркером (сравнение без «плавающей» даты заголовка).

P4.7 «Карточка проекта» (``--card``): в umbrella-ишью каждого проекта
(``founding_issue`` из ``targets/<alias>.yml``) держится ОДНО сообщение с
маркером ``<!-- harness-project-card v1 -->`` (плюс legacy-маркер
``<!-- test-user-card v1 -->`` для ``target_register._test_user_summary``:
карточку пишет только core): ссылки на проект, консоль и хронику проекта (канонический URL
сайта + анкор ``#r-<alias>`` — контракт хроники S4), статус надзора
(``SPEC.md`` проекта на ветке манифеста / исходное ишью / «неизвестно», если
target-репо не виден токену), последний вердикт тест-юзера и открытые задачи
проекта с состоянием.
Сообщение обновляется на месте (PATCH), а не плодится новыми комментариями;
повторный прогон с теми же фактами ничего не пишет. Fail-closed: если
текущие комментарии карточки прочитать не удалось, новое сообщение не
публикуется (дубль хуже ошибки), а шаг завершается ошибкой.
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import re
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

API_URL = "https://api.github.com"
USER_AGENT = "free-autonomy-harness"

_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> tuple[str, str, object]:
    """(scheme, host, port) с нормализованными регистром и портом по умолчанию."""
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
    """Редирект на другой origin (scheme+host+port) — без Authorization.

    Токен остаётся только при точном совпадении origin; смена хоста/порта или
    даунгрейд https->http снимает заголовок.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        if _origin(newurl) != _origin(req.full_url):
            new.headers.pop("Authorization", None)
            new.headers.pop("authorization", None)
        return new


# Один opener на процесс: снимает Authorization при смене origin.
_HTTP_OPENER = urllib.request.build_opener(CrossHostRedirectHandler())
ACCEPT = "application/vnd.github+json"
API_VERSION = "2022-11-28"
REQUEST_TIMEOUT = 30
# Предел чтения ответа API: защита от бесконечного/огромного тела.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
# Паттерны секретов и имена env-секретов (как в scripts/common.py), но
# локально: скрипт самодостаточен (только stdlib) и запускается напрямую.
_SECRET_VALUE_RES = (
    re.compile(r"nvapi-[A-Za-z0-9_-]{20,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)
_SECRET_ENV_SUFFIXES = ("_TOKEN", "_KEY", "_SECRET", "_PRIVATE_KEY")
_SECRET_ENV_NAMES = frozenset({"GH_TOKEN", "GITHUB_TOKEN", "APP_PRIVATE_KEY"})
_SECRET_ENV_INDEX = re.compile(r"_\d+$")


def _redact_text(text: Any) -> str:
    """Redact env-секреты и известные token-паттерны (standalone-версия)."""
    out = str(text)
    values: dict[str, None] = {}
    for name, value in os.environ.items():
        upper = name.upper()
        index_base = _SECRET_ENV_INDEX.sub("", upper)
        is_secret = (
            upper in _SECRET_ENV_NAMES
            or upper.endswith(_SECRET_ENV_SUFFIXES)
            or index_base in _SECRET_ENV_NAMES
            or index_base.endswith(_SECRET_ENV_SUFFIXES)
        )
        if not is_secret or len(value) < 8:
            continue
        values[value] = None
    for value in sorted(values, key=len, reverse=True):
        out = out.replace(value, "***")
    for rx in _SECRET_VALUE_RES:
        out = rx.sub("***", out)
    return out


def _redact_explicit(text: str, secrets: list[str]) -> str:
    out = str(text)
    for secret in sorted(
        (s for s in secrets if s and len(s) >= 4), key=len, reverse=True
    ):
        out = out.replace(secret, "***")
    return out
# Автор официального вердикта тест-юзера (пишет work/test-user через App
# бота; GitHub отдаёт login с суффиксом [bot]).  Комментарий с явно чужим
# автором не принимается даже с правильным заголовком.
VERDICT_BOT_LOGINS = frozenset({
    "free-autonomy-harness-bot[bot]",
    "free-autonomy-harness-bot",
})

# Маркер проектного отчёта в дневнике (P2.9): по нему дневной дайджест и
# архиватор (`scripts/diary_archive.py`) опознают однотипные комментарии.
PROJECT_REPORT_MARKER = "<!-- harness-project-report v1 -->"

PRS_LIMIT = 12
COMMITS_LIMIT = 10
# Сколько строк списка показывает отчёт. Списки задач и PR собираются полностью
# (счётчики в отчёте — настоящие числа), а компактный вид даёт рендер:
# верхушка списка + «…и ещё M».
ISSUES_RENDER_LIMIT = 5
# Дневник разрастается: для поиска последнего отчёта первой страницы REST
# недостаточно (GitHub отдаёт комментарии от старых к новым).
MAX_COMMENT_PAGES = 20
# Списки GitHub (саб-ишью, задачи проекта) пагинируются так же: одна
# страница REST отдаёт максимум 100 элементов, а отчёт и карточка обязаны
# видеть весь список, а не его первую сотню.
MAX_LIST_PAGES = 20
# Вердикт тест-юзера: `## ✅ Тестовый пользователь: …` / `## ⚠️ Тестовый
# пользователь: …` на founding-issue (пишет `work / test-user`).
VERDICT_OK = "✅"
VERDICT_WARN = "⚠️"
VERDICT_TITLE = "Тестовый пользователь"
EXCERPT_LIMIT = 220
# Ветка PR → задача (issue в репо задач). Харнес называет ветки так:
#   `harness/issue-<N>` / `harness/issue-<N>-continue` / `harness/issue-<N>-<run_id>`
#   (ветки кода, publish/publish-retry) и `harness/spec-<N>` (ветка SPEC.md).
# Живой баг (2026-12-08): ловили только `harness/spec-N`, поэтому все кодовые
# PR показывались как «без привязанной задачи» (в живом отчёте sandbox#10 —
# задача #13, sandbox#8 — задача #10). Реверт-ветки (`revert-...-harness/...`)
# задачей не считаются — якорь `^harness/`.
BRANCH_ISSUE_RE = re.compile(r"^harness/(?:issue|spec)-(\d+)(?:[-/].*)?$")

# P4.7: карточка проекта живёт одним комментарием в umbrella-ишью. Маркер
# отличает её от обычных комментариев; update-in-place ищет именно его.
PROJECT_CARD_MARKER = "<!-- harness-project-card v1 -->"
# Legacy-маркер `<!-- test-user-card v1 -->`: по нему
# `target_register._test_user_summary` находит карточку в umbrella и читает
# последнюю строку `Последний вердикт:`. Исторический писатель test-user
# удалён (fah-work#15, merged f322e534): карточку пишет только core.
# Рендер несёт оба маркера, чтобы umbrella продолжал видеть вердикт.
LEGACY_CARD_MARKER = "<!-- test-user-card v1 -->"
CARD_MARKERS = (PROJECT_CARD_MARKER, LEGACY_CARD_MARKER)
# Контракт ссылок на хронику (S4): канонический адрес сайта хроники и якоря
# `#r-<alias>` (секция репозитория) / `#d-<alias>-<YYYY-MM-DD>` (карточка дня).
# Сайт: репо `fah-chronicle`; `harness-chronicle` — устаревшее имя.
CHRONICLE_URL = "https://free-autonomy-harness.github.io/fah-chronicle/"
# Откуда брать ссылку на консоль: deployment.url манифеста этого target'а.
CONSOLE_ALIAS = "console"
# Вердикты тест-юзера (заголовок комментария): ✅ соответствует, ⚠️ пробелы,
# 🧪 основное сделано, но найдены доработки.
VERDICT_NEW_TASKS = "🧪"
VERDICT_LABELS = {
    VERDICT_OK: "результат соответствует ишью",
    VERDICT_WARN: "остались пробелы",
    VERDICT_NEW_TASKS: "найдены доработки",
}
# Сколько открытых задач показывает карточка (остаток объявлен явно).
CARD_TASKS_RENDER_LIMIT = 20
# Метки состояния задачи в карточке: первая найденная важнее следующей.
CARD_STATE_LABELS = (
    "harness:active",
    "harness:blocked",
    "harness:failed",
    "harness:task",
    "harness:continue",
    "harness:backlog",
    "harness:done",
)



class GitHubError(RuntimeError):
    """Ошибка GitHub API (статус и URL), безопасная для показа в логах.

    ``status`` нужен вызывающим, которые различают «нет ресурса» (404) и
    настоящую ошибку (например, проверка SPEC.md в проекте). 0 — статус
    неизвестен (искусственно брошенная ошибка в тестах/старом коде).
    """

    def __init__(self, message: str, status: int = 0) -> None:
        self.status = int(status or 0)
        super().__init__(message)


class GitHub:
    """Минимальный клиент GitHub API (тот же стиль, что в scripts/daily.py)."""

    def __init__(self, token: str | None = None, api: str = API_URL) -> None:
        self.token = token or os.environ.get("GH_TOKEN", "")
        self.api = api.rstrip("/")

    def _redact(self, text: Any) -> str:
        """Redact token/env-секреты и известные паттерны перед логом/ошибкой."""
        out = _redact_text(str(text))
        if self.token:
            out = _redact_explicit(out, [self.token])
        return out

    def _safe_url(self, path: str) -> str:
        """Allowlist: только относительные пути или URL этого же API.

        ``Authorization: Bearer`` уходит лишь на ``self.api`` (или его
        origin-совместимый префикс); произвольный http(s)-URL — ошибка, а не
        повод отправить токен на чужой хост.
        """
        if not path.startswith("http"):
            return self.api + path
        base = self.api
        parsed = urllib.parse.urlsplit(path)
        expected = urllib.parse.urlsplit(base)
        if (
            parsed.scheme.lower() != expected.scheme.lower()
            or parsed.netloc.lower() != expected.netloc.lower()
            or not (parsed.path == expected.path
                    or parsed.path.startswith(expected.path.rstrip("/") + "/"))
        ):
            raise GitHubError(
                "refusing to send credentials to non-API URL: "
                f"{self._redact(path)[:200]}"
            )
        return path

    def _request(self, method: str, path: str, data: Any = None) -> Any:
        url = self._safe_url(path)
        body = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request(url, data=body, method=method)
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", ACCEPT)
        req.add_header("X-GitHub-Api-Version", API_VERSION)
        req.add_header("User-Agent", USER_AGENT)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with _HTTP_OPENER.open(req, timeout=REQUEST_TIMEOUT) as resp:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise GitHubError(
                        f"response too large for {self._redact(url)}: "
                        f"> {MAX_RESPONSE_BYTES} bytes"
                    )
                if not raw:
                    return None
                try:
                    return json.loads(raw)
                except (ValueError, RecursionError) as exc:
                    # ValueError: битый JSON и лимит 4300 цифр у int;
                    # RecursionError: глубокая вложенность. Ответ API внешний.
                    raise GitHubError(
                        f"invalid JSON from {self._redact(url)}: {type(exc).__name__}"
                    ) from exc
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read(4096)
            except Exception:  # noqa: BLE001 — тело ошибки не должно маскировать статус
                detail = b""
            detail_repr = self._redact(repr(detail[:200]))
            raise GitHubError(
                f"HTTP {exc.code} for {self._redact(url)}: {detail_repr}",
                exc.code,
            ) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise GitHubError(
                f"network error for {self._redact(url)}: {self._redact(exc)}"
            ) from exc

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return self._request("GET", f"/repos/{repo}/issues/{int(number)}") or {}

    def issue_comments(
        self, repo: str, number: int, per_page: int = 100
    ) -> list[dict[str, Any]]:
        """Все комментарии issue: последний отчёт может быть не на 1-й странице."""
        return self._paginate(
            f"/repos/{repo}/issues/{int(number)}/comments", per_page, MAX_COMMENT_PAGES
        )

    def _paginate(
        self, path: str, per_page: int = 100, max_pages: int = MAX_LIST_PAGES
    ) -> list[dict[str, Any]]:
        """Все страницы списка GitHub (per_page=100 + page=N до короткой страницы).

        REST отдаёт списки страницами: один запрос без пагинации видит только
        первые 100 элементов и молча теряет остальные (блокер ревью P4.7).
        Останавливаемся на первой неполной странице; ``max_pages`` защищает
        от бесконечного роста.
        """
        items: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            sep = "&" if "?" in path else "?"
            data = self._request(
                "GET", f"{path}{sep}per_page={int(per_page)}&page={page}"
            )
            if not isinstance(data, list):
                break
            items.extend(item for item in data if isinstance(item, dict))
            if len(data) < per_page:
                break
        return items

    def list_pulls(self, repo: str, state: str = "closed", per_page: int = 100) -> list[dict[str, Any]]:
        """Все PR репозитория постранично (не только первая сотня)."""
        return self._paginate(
            f"/repos/{repo}/pulls?state={state}&sort=updated&direction=desc",
            per_page,
        )

    def list_commits(self, repo: str, sha: str = "main", per_page: int = 30) -> list[dict[str, Any]]:
        data = self._request(
            "GET", f"/repos/{repo}/commits?sha={sha}&per_page={per_page}"
        )
        return data if isinstance(data, list) else []

    def list_target_issues(
        self, repo: str, alias: str, per_page: int = 100
    ) -> list[dict[str, Any]]:
        """Все issue проекта (открытые и закрытые) с лейблом target:<alias>.

        Полный список: счётчики отчёта и карточки обязаны видеть все задачи,
        а не первые 100 (REST отдаёт страницы).
        """
        issues = self._paginate(
            f"/repos/{repo}/issues?state=all&labels=target:{alias}"
            f"&sort=created&direction=desc",
            per_page,
        )
        return [i for i in issues if not i.get("pull_request")]

    def comment(self, repo: str, number: int, body: str) -> Any:
        """Комментарий в issue: POST /repos/{repo}/issues/{number}/comments."""
        return self._request(
            "POST", f"/repos/{repo}/issues/{int(number)}/comments", {"body": body}
        )

    def update_comment(self, repo: str, comment_id: int, body: str) -> Any:
        """Обновить комментарий на месте: PATCH /repos/{repo}/issues/comments/{id}."""
        return self._request(
            "PATCH", f"/repos/{repo}/issues/comments/{int(comment_id)}", {"body": body}
        )

    def delete_comment(self, repo: str, comment_id: int) -> Any:
        """Удалить комментарий: DELETE /repos/{repo}/issues/comments/{id}."""
        return self._request("DELETE", f"/repos/{repo}/issues/comments/{int(comment_id)}")

    def list_sub_issues(
        self, repo: str, number: int, per_page: int = 100
    ) -> list[dict[str, Any]]:
        """Все дочерние саб-ишью: GET /repos/{repo}/issues/{number}/sub_issues.

        Umbrella живёт годами и обрастает детьми: одна страница REST (100)
        теряла бы остальные, а карточка показывала бы неполный счётчик.
        """
        return self._paginate(
            f"/repos/{repo}/issues/{int(number)}/sub_issues", per_page
        )

    def file_exists(self, repo: str, path: str, ref: str | None = None) -> bool:
        """Есть ли файл в репо на ``ref`` (404 — нет; прочие ошибки пробрасываются).

        ``ref`` важен для target-проектов: SPEC.md живёт не обязательно на
        дефолтной ветке, а на ветке из манифеста (``branch``). 404 неотличим
        от «нет доступа» — это разрешает вызывающий (``spec_presence``).
        """
        query = f"?ref={urllib.parse.quote(str(ref))}" if ref else ""
        try:
            self._request("GET", f"/repos/{repo}/contents/{path}{query}")
        except GitHubError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    def repo_accessible(self, repo: str) -> bool:
        """Читается ли репозиторий этим токеном (403/404 → нет).

        Нужен, чтобы отличить «файла нет» от «репо не видно токену»: core-token
        в daily имеет scope только на harness-core, и без этого различия
        карточка писала бы ложное «надзор от исходного ишью» навсегда.
        """
        try:
            self._request("GET", f"/repos/{repo}")
        except GitHubError as exc:
            if exc.status in (403, 404):
                return False
            raise
        return True


# Лимит локального манифеста target'а: реальные файлы — единицы КБ, 256 КиБ
# с запасом (как module_manifest/daily). Симлинк/FIFO/не-файл не читаются.
MAX_MANIFEST_BYTES = 256 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def _read_manifest_text(path: Path) -> str:
    """Прочитать манифест без следования симлинку и не больше лимита."""
    try:
        lst = os.lstat(path)
    except OSError as exc:
        raise GitHubError(f"cannot stat {path}: {exc}") from exc
    if stat.S_ISLNK(lst.st_mode):
        raise GitHubError(f"{path}: symlink refused (fail-closed)")
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW | _NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise GitHubError(f"{path}: symlink refused (fail-closed)") from exc
        raise GitHubError(f"cannot read {path}: {exc}") from exc
    try:
        try:
            st = os.fstat(fd)
        except OSError as exc:
            raise GitHubError(f"cannot stat {path}: {exc}") from exc
        if not stat.S_ISREG(st.st_mode):
            raise GitHubError(f"{path}: not a regular file (fail-closed)")
        if st.st_size > MAX_MANIFEST_BYTES:
            raise GitHubError(
                f"{path}: file too large ({st.st_size} bytes > {MAX_MANIFEST_BYTES})"
            )
        try:
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                raw = fh.read(MAX_MANIFEST_BYTES + 1)
        except OSError as exc:
            raise GitHubError(f"cannot read {path}: {exc}") from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) > MAX_MANIFEST_BYTES:
        raise GitHubError(f"{path}: file too large (> {MAX_MANIFEST_BYTES} bytes)")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GitHubError(f"{path}: invalid UTF-8: {exc}") from exc


def _manifest_int(value: Any) -> int:
    """founding_issue как int; huge-int/мусор → 0 (не роняем весь отчёт)."""
    if isinstance(value, bool):
        return 0
    try:
        number = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    return number if 0 <= number < 10 ** 18 else 0


def _manifest_str(value: Any, path: Path, field: str, default: str = "") -> str:
    """Строковое поле манифеста: huge-int (>4300 цифр) → GitHubError.

    ``str(int)`` в Python 3.11+ кидает ValueError на int длиннее лимита
    int→str; сырой ValueError не должен уходить мимо доменной ошибки.
    """
    if not value:
        return default
    try:
        return str(value)
    except (TypeError, ValueError) as exc:
        raise GitHubError(
            f"{path}: field {field!r} is not a valid string: {type(exc).__name__}"
        ) from exc


def _safe_exc_text(exc: BaseException, limit: int = 200) -> str:
    try:
        return str(exc)[:limit]
    except (TypeError, ValueError):
        return type(exc).__name__


def load_projects(targets_dir: Path) -> list[dict[str, Any]]:
    """Манифесты target-проектов: alias, repo, founding_issue, url (если есть)."""
    try:
        import yaml  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("PyYAML is required for --targets") from exc

    projects: list[dict[str, Any]] = []
    for path in sorted(targets_dir.glob("*.yml")):
        text = _read_manifest_text(path)
        try:
            doc = yaml.safe_load(text) or {}
        except (yaml.YAMLError, ValueError, RecursionError) as exc:
            raise GitHubError(
                f"cannot parse {path}: {type(exc).__name__}: "
                f"{_safe_exc_text(exc)}"
            ) from exc
        if not isinstance(doc, dict) or not doc.get("repo"):
            continue
        # Архивные target'ы (sandbox/lab) — фикстуры: их репозиториев нет,
        # отчёт не должен ходить в 404 на каждом прогоне.
        if doc.get("enabled") is False:
            continue
        deployment = doc.get("deployment") or {}
        if not isinstance(deployment, dict):
            deployment = {}
        projects.append({
            "alias": _manifest_str(
                doc.get("alias"), path, "alias", default=path.stem
            ),
            "repo": _manifest_str(doc["repo"], path, "repo"),
            # SPEC.md читается с ветки проекта из манифеста (как test_user
            # --spec-branch), а не с угаданного main.
            "branch": _manifest_str(
                doc.get("branch"), path, "branch", default="main"
            ),
            "founding_issue": _manifest_int(doc.get("founding_issue")),
            "url": _manifest_str(
                deployment.get("url"), path, "deployment.url"
            ),
        })
    return projects


def _issue_from_head_ref(head_ref: str) -> int:
    """Номер задачи (issue) из имени ветки PR; 0 — ветка не харнесовская."""
    match = BRANCH_ISSUE_RE.match(str(head_ref or ""))
    return int(match.group(1)) if match else 0


def collect_merged_prs(
    gh: Any, target_repo: str, *, limit: int | None = PRS_LIMIT
) -> list[dict[str, Any]]:
    """Слитые PR проекта, новые сверху; issue берём из ветки `harness/...`.

    ``limit=None`` — без обрезки: счётчик «всего слито PR» в отчёте должен
    показывать настоящее число, а не число показанных строк (согласованность
    отчётов, P4.3). Обрезка до ``PRS_LIMIT`` делается при отрисовке, и о ней
    сказано в тексте («…и ещё M»).
    """
    out: list[dict[str, Any]] = []
    for pr in gh.list_pulls(target_repo, state="closed"):
        if not pr.get("merged_at"):
            continue
        out.append({
            "number": int(pr.get("number") or 0),
            "title": str(pr.get("title") or ""),
            "merged_at": str(pr.get("merged_at") or ""),
            "merge_sha": str(pr.get("merge_commit_sha") or ""),
            "url": str(pr.get("html_url") or ""),
            "issue": _issue_from_head_ref((pr.get("head") or {}).get("ref") or ""),
        })
        if limit is not None and len(out) >= limit:
            break
    return out


def collect_recent_commits(
    gh: Any, target_repo: str, *, limit: int = COMMITS_LIMIT
) -> list[dict[str, Any]]:
    """Свежие коммиты main: sha7, дата, автор, первая строка сообщения."""
    out: list[dict[str, Any]] = []
    for commit in gh.list_commits(target_repo):
        info = commit.get("commit") or {}
        message = str(info.get("message") or "").splitlines()
        out.append({
            "sha": str(commit.get("sha") or "")[:7],
            "date": str((info.get("author") or {}).get("date") or ""),
            "author": str(((commit.get("author") or {}).get("login")) or "unknown"),
            "message": (message[0] if message else "")[:120],
        })
        if len(out) >= limit:
            break
    return out


def _verdict_mark(body: str) -> str:
    """Значок вердикта из заголовка комментария (✅/⚠️/🧪); '' если нет."""
    first = body.splitlines()[0] if body.splitlines() else body
    for mark in (VERDICT_OK, VERDICT_WARN, VERDICT_NEW_TASKS):
        if mark in first:
            return mark
    return ""


def _is_trusted_verdict_author(comment: dict[str, Any]) -> bool:
    """Вердикт официальный только от бота harness/test-user, не от любого автора.

    Комментарий-подделка с ``## ✅ Тестовый пользователь: …`` от чужого
    логина (или без автора) отклоняется: нужен ``user.login`` бота harness
    (``free-autonomy-harness-bot[bot]`` или настроенный ``HARNESS_BOT_LOGIN``).
    """
    if "user" not in comment:
        return False
    user = comment.get("user")
    if not isinstance(user, dict):
        return False
    login = str(user.get("login") or "").strip().lower()
    if not login:
        return False
    allowed = {name.lower() for name in VERDICT_BOT_LOGINS}
    bot_env = str(os.environ.get("HARNESS_BOT_LOGIN") or "").strip().lower()
    if bot_env:
        allowed.add(bot_env)
        allowed.add(bot_env.removesuffix("[bot]"))
    return login in allowed


VERDICT_HEADER_RE = re.compile(
    r"^\s*#{1,6}\s*(?P<header>[^\n]*)$"
)


def _verdict_header(body: str) -> str:
    """Заголовок вердикта: первая строка — markdown-заголовок ``# ...``.

    Официальный формат: ``## ✅ Тестовый пользователь: ...``.  Цитата или
    текст с заголовком в глубине строки/комментария не принимаются.
    """
    lines = str(body or "").splitlines()
    first = lines[0] if lines else ""
    match = VERDICT_HEADER_RE.match(first)
    return match.group("header").strip() if match else ""


def collect_last_verdict(
    gh: Any, issue_repo: str, founding_issue: int, *, strict: bool = False
) -> dict[str, Any] | None:
    """Последний вердикт тест-юзера на founding-issue (✅/⚠️/🧪).

    Официальный вердикт: автор — бот harness/test-user, а заголовок
    ``Тестовый пользователь`` и значок стоят в ПЕРВОЙ строке комментария.
    Комментарий любого другого автора или цитата в глубине текста не
    принимаются (иначе карточку/дневник можно подделать обычным постом).

    ``strict=True`` (карточка P4.7) пробрасывает ошибку чтения комментариев:
    карточка не должна молча соврать «вердиктов нет», если API не ответил.
    Для проектного отчёта (P2.9) поведение прежнее — fail-soft, None.
    """
    if not founding_issue:
        return None
    try:
        comments = gh.issue_comments(issue_repo, int(founding_issue))
    except GitHubError:
        if strict:
            raise
        return None
    for comment in reversed(comments or []):
        if not isinstance(comment, dict):
            continue
        if not _is_trusted_verdict_author(comment):
            continue
        body = str(comment.get("body") or "")
        header = _verdict_header(body)
        if VERDICT_TITLE not in header:
            continue
        mark = _verdict_mark(body)
        if not mark:
            continue
        ok = VERDICT_OK in header
        excerpt = " ".join(body.split())[:EXCERPT_LIMIT]
        return {
            "at": str(comment.get("created_at") or ""),
            "ok": ok,
            "mark": mark,
            "url": str(comment.get("html_url") or ""),
            "excerpt": excerpt,
        }
    return None


def collect_project_activity(
    gh: Any,
    issue_repo: str,
    project: dict[str, Any],
    *,
    commits_limit: int = COMMITS_LIMIT,
) -> dict[str, Any]:
    """Сводка одного проекта: задачи, PR, коммиты, вердикт тест-юзера.

    Списки задач и PR собираются полностью: счётчики отчёта («Закрытые задачи
    (N)», «всего слито PR: N», «в работе задач: N») обязаны совпадать с
    фактическим числом, иначе отчёт противоречит сам себе (P4.3). Компактный
    вид даёт рендер: верхушка списка + «…и ещё M».
    """
    alias = str(project.get("alias") or "")
    repo = str(project.get("repo") or "")
    issues = gh.list_target_issues(issue_repo, alias)
    open_issues = [
        {"number": int(i["number"]), "title": str(i.get("title") or ""),
         "url": str(i.get("html_url") or "")}
        for i in issues if i.get("state") == "open"
    ]
    closed_issues = [
        {"number": int(i["number"]), "title": str(i.get("title") or ""),
         "url": str(i.get("html_url") or ""),
         "closed_at": str(i.get("closed_at") or "")}
        for i in issues if i.get("state") == "closed"
    ]
    titles = {item["number"]: item["title"] for item in open_issues + closed_issues}
    prs = collect_merged_prs(gh, repo, limit=None)
    for pr in prs:
        pr["issue_title"] = titles.get(pr["issue"], "")
    return {
        "alias": alias,
        "repo": repo,
        "url": str(project.get("url") or ""),
        "founding_issue": int(project.get("founding_issue") or 0),
        "verdict": collect_last_verdict(gh, issue_repo, int(project.get("founding_issue") or 0)),
        "open_issues": open_issues,
        "closed_issues": closed_issues,
        "prs": prs,
        "commits": collect_recent_commits(gh, repo, limit=commits_limit),
    }


def build_report(
    gh: Any, issue_repo: str, projects: list[dict[str, Any]], **kwargs: Any
) -> list[dict[str, Any]]:
    return [
        collect_project_activity(gh, issue_repo, project, **kwargs)
        for project in projects
    ]


def _fmt_date(value: str) -> str:
    return (value or "").replace("T", " ")[:16] or "—"


def _closed_issues_line(closed_issues: list[dict[str, Any]]) -> str:
    """Согласованная строка «Закрытые задачи (N): …» с «…и ещё M».

    N — настоящее число закрытых задач проекта, а список урезан до
    ``ISSUES_RENDER_LIMIT`` строк; остаток объявлен явно, чтобы счётчик не
    противоречил списку.
    """
    shown = closed_issues[:ISSUES_RENDER_LIMIT]
    rendered = ", ".join(f"#{i['number']} {i['title']}" for i in shown)
    more = len(closed_issues) - len(shown)
    return (
        f"Закрытые задачи ({len(closed_issues)}): {rendered}"
        + (f" …и ещё {more}" if more > 0 else "")
    )


def render_project(project: dict[str, Any]) -> str:
    alias = project["alias"]
    open_issues = project.get("open_issues") or []
    closed_issues = project.get("closed_issues") or []
    prs = project.get("prs") or []
    verdict = project.get("verdict")

    # Суть одной строкой, человеческим языком.
    summary_parts: list[str] = []
    if prs:
        last = prs[0]
        task = f"#{last['issue']}" if last.get("issue") else "без привязанной задачи"
        summary_parts.append(
            f"всего слито PR: {len(prs)}; последний — #{last['number']} "
            f"({task}, {_fmt_date(last['merged_at'])})"
        )
    else:
        summary_parts.append("PR пока не сливались")
    if verdict:
        mark = "тест-юзер подтвердил результат ✅" if verdict.get("ok") \
            else "тест-юзер нашёл расхождения ⚠️"
        summary_parts.append(f"{mark} ({_fmt_date(verdict.get('at', ''))})")
    if open_issues:
        summary_parts.append(f"в работе задач: {len(open_issues)}")
    else:
        summary_parts.append("в работе задач нет")
    lines = [
        f"### {alias} — {project.get('url') or f'`{project['repo']}`'}",
        f"**Итог:** {'; '.join(summary_parts)}.",
    ]

    if verdict:
        lines.append(f"> {verdict.get('excerpt', '')}")

    if open_issues:
        lines.append("")
        lines.append("Сейчас в работе:")
        for item in open_issues[:ISSUES_RENDER_LIMIT]:
            lines.append(f"- [#{item['number']}]({item['url']}) — {item['title']}")
        if len(open_issues) > ISSUES_RENDER_LIMIT:
            lines.append(
                f"- …и ещё {len(open_issues) - ISSUES_RENDER_LIMIT} (см. репо задач)"
            )

    if prs:
        lines.append("")
        lines.append("Что слито (новые сверху; sha — коммит в проекте):")
        lines.append("| дата | PR | задача | sha |")
        lines.append("|---|---|---|---|")
        for pr in prs[:PRS_LIMIT]:
            issue = pr.get("issue") or 0
            # Вертикальная черта в заголовке issue ломает markdown-таблицу.
            issue_title = str(pr.get("issue_title") or "").replace("|", "\\|")
            pr_title = str(pr.get("title") or "").replace("|", "\\|")
            task = f"#{issue} {issue_title}" if issue else pr_title
            lines.append(
                f"| {_fmt_date(pr['merged_at'])} | [#{pr['number']}]({pr['url']}) "
                f"| {task} | `{(pr['merge_sha'] or '')[:10]}` |"
            )
        more_prs = len(prs) - min(len(prs), PRS_LIMIT)
        if more_prs > 0:
            # Счётчик выше говорит «всего слито PR: N» — показываем, сколько
            # строк не влезло, иначе отчёт противоречит сам себе.
            lines.append(f"- …и ещё {more_prs} PR")
        if closed_issues:
            lines.append("")
            lines.append(_closed_issues_line(closed_issues))
    elif closed_issues:
        # Без PR список закрытых задач всё равно должен быть виден — иначе
        # «закрыто 9», а в отчёте пусто (живой повод от владельца).
        lines.append("")
        lines.append(_closed_issues_line(closed_issues))
    return "\n".join(lines)


def render_report(report: list[dict[str, Any]], *, date_iso: str) -> str:
    lines = [
        PROJECT_REPORT_MARKER,
        "",
        f"# Проектный отчёт — {_fmt_date(date_iso)}",
        "",
        "Собрано скриптом `core/scripts/project_report.py` (P2.9): что слилось "
        "в живые проекты, чем это закончилось по мнению тест-юзера, что в "
        "очереди. Только факты из GitHub.",
    ]
    for project in report:
        lines.append("")
        lines.append(render_project(project))
    return "\n".join(lines) + "\n"


REPORT_TITLE_RE = re.compile(r"^\s*#\s+Проектный отчёт\s+—\s+.*$", re.MULTILINE)


def normalize_report(text: str) -> str:
    """Текст отчёта без «плавающей» даты в заголовке — для сравнения.

    Отчёт собирается раз в сутки: если контент не изменился, единственное
    отличие — дата в заголовке. Без нормализации «постить только при
    изменении» всегда давало бы «изменился» и плодило комментарии.
    """
    return REPORT_TITLE_RE.sub("# Проектный отчёт", str(text or "")).strip()


def find_last_report_comment(comments: list[dict[str, Any]]) -> str | None:
    """Тело последнего комментария с маркером проектного отчёта (или None)."""
    for comment in reversed(comments or []):
        body = str((comment or {}).get("body") or "")
        if PROJECT_REPORT_MARKER in body:
            return body
    return None


def post_report_if_changed(gh: Any, issue_repo: str, issue: int, text: str) -> bool:
    """Постить отчёт в дневник только если он отличается от предыдущего.

    Сравнение — по normalize_report (без даты заголовка). Возвращает True,
    если комментарий опубликован, False — если текст не изменился. Ошибка
    чтения истории пробрасывается: без предыдущего текста нельзя доказать,
    что публикация нужна, а fail-open плодил бы дубли.
    """
    issue = int(issue)
    comments = gh.issue_comments(issue_repo, issue)
    last = find_last_report_comment(comments)
    if last is not None and normalize_report(last) == normalize_report(text):
        return False
    gh.comment(issue_repo, issue, text)
    return True


# --------------------------------------------------- P4.7 карточка проекта
# Umbrella-ишью проекта (founding_issue) не закрывается после done: это
# карточка. Одно сообщение с маркером PROJECT_CARD_MARKER обновляется на
# месте; новые вердикты не плодят комментарии.


def chronicle_project_url(alias: str, chronicle_url: str = CHRONICLE_URL) -> str:
    """Ссылка на секцию проекта в хронике: канонический URL + ``#r-<alias>``.

    Анкоры сайта хроники (контракт S4): ``#r-<alias>`` — секция репозитория,
    ``#d-<alias>-<YYYY-MM-DD>`` — карточка дня. Alias в якоре не переписываем:
    id на странице ровно ``r-<alias>``; quote не трогает unreserved-символы
    (буквы/цифры/``-._~``), поэтому для slug'ов вида ``oauth-worker`` строка
    совпадает побайтово.
    """
    base = str(chronicle_url or CHRONICLE_URL).rstrip("/") + "/"
    return f"{base}#r-{urllib.parse.quote(str(alias or ''), safe='-._~')}"


def _task_state(issue: dict[str, Any]) -> str:
    """Самая важная harness-метка задачи для карточки (или '')."""
    labels = {
        str(label.get("name") or "")
        for label in (issue.get("labels") or [])
        if isinstance(label, dict)
    }
    return next((name for name in CARD_STATE_LABELS if name in labels), "")


def _task_row(issue: dict[str, Any], *, linked: bool) -> dict[str, Any]:
    """Одна строка списка задач карточки: номер, заголовок, URL, состояние."""
    return {
        "number": int(issue.get("number") or 0),
        "title": str(issue.get("title") or ""),
        "url": str(issue.get("html_url") or ""),
        "state": str(issue.get("state") or ""),
        "label": _task_state(issue),
        "linked": bool(linked),
    }


def spec_presence(gh: Any, repo: str, branch: str = "main") -> bool | None:
    """Есть ли SPEC.md на ветке проекта: True / False / None (неизвестно).

    ``None`` честнее ложного факта: core-token в daily имеет scope только на
    harness-core, и target-репо ему может быть не виден вовсе. 404 contents
    API не отличает «файла нет» от «репо не видно токену» — поэтому при 404
    дополнительно проверяем доступность самого репо: доступен → файла
    действительно нет (False), недоступен → неизвестно (None). Остальные
    ошибки API пробрасываются: карточка fail-closed.
    """
    if not repo:
        return None
    try:
        present = gh.file_exists(repo, "SPEC.md", ref=branch)
    except GitHubError as exc:
        if exc.status not in (403, 404):
            raise
        present = False
    if present:
        return True
    try:
        accessible = gh.repo_accessible(repo)
    except GitHubError as exc:
        if exc.status not in (403, 404):
            raise
        accessible = False
    return False if accessible else None


def collect_project_card(
    gh: Any,
    issue_repo: str,
    project: dict[str, Any],
    *,
    chronicle_url: str = CHRONICLE_URL,
    console_url: str = "",
) -> dict[str, Any]:
    """Факты карточки одного проекта (без записи куда-либо).

    Открытые задачи = саб-ишью umbrella + открытые issue с ``target:<alias>``,
    ещё не привязанные к карточке (dedupe по номеру): карточка не должна
    показывать «0 задач», пока реальные задачи проекта открыты. Любая ошибка
    чтения пробрасывается: карточка fail-closed, лучше не обновить, чем
    показать неполные факты.
    """
    alias = str(project.get("alias") or "")
    repo = str(project.get("repo") or "")
    branch = str(project.get("branch") or "main")
    founding = int(project.get("founding_issue") or 0)
    if not alias:
        raise ValueError("project alias is required for a card")
    if not founding:
        raise ValueError(f"target {alias!r} has no founding_issue: карточке негде жить")

    children = gh.list_sub_issues(issue_repo, founding)
    children_by_number: dict[int, dict[str, Any]] = {}
    for child in children:
        if isinstance(child, dict) and child.get("number") is not None:
            children_by_number[int(child["number"])] = child

    open_tasks: list[dict[str, Any]] = []
    closed_children = 0
    for number, child in children_by_number.items():
        if str(child.get("state") or "").lower() == "closed":
            closed_children += 1
            continue
        open_tasks.append(_task_row(child, linked=True))
    for issue in gh.list_target_issues(issue_repo, alias):
        number = int(issue.get("number") or 0)
        if (
            not number
            or number == founding
            or number in children_by_number
            or str(issue.get("state") or "").lower() != "open"
        ):
            continue
        open_tasks.append(_task_row(issue, linked=False))
    open_tasks.sort(key=lambda item: item["number"])

    return {
        "alias": alias,
        "repo": repo,
        "url": str(project.get("url") or ""),
        "founding_issue": founding,
        "chronicle_url": chronicle_project_url(alias, chronicle_url),
        "console_url": str(console_url or ""),
        "spec_present": spec_presence(gh, repo, branch),
        "verdict": collect_last_verdict(gh, issue_repo, founding, strict=True),
        "open_tasks": open_tasks,
        "children": len(children_by_number),
        "closed_children": closed_children,
    }


def render_project_card(card: dict[str, Any]) -> str:
    """Markdown карточки: детерминированный (без времени сборки).

    Детерминизм важен для идемпотентности: если факты не менялись, тело
    совпадает побайтово и upsert не делает PATCH.
    """
    alias = str(card.get("alias") or "")
    lines = [
        PROJECT_CARD_MARKER,
        LEGACY_CARD_MARKER,
        "",
        f"## Карточка проекта: `{alias}`",
        "",
    ]

    meta: list[str] = []
    repo = str(card.get("repo") or "")
    if repo:
        meta.append(f"репозиторий: [{repo}](https://github.com/{repo})")
    if card.get("url"):
        meta.append(f"живой проект: {card['url']}")
    if meta:
        lines.append("- " + " · ".join(meta))
    lines.append(f"- Хроника проекта: {card.get('chronicle_url') or CHRONICLE_URL}")
    if card.get("console_url"):
        lines.append(f"- Консоль: {card['console_url']}")

    # Надзор за проектом: от SPEC.md target-репо, от исходного ишью или
    # «неизвестно», если target токену недоступен (не выдаём догадку за факт).
    if card.get("spec_present") is None:
        supervision = "неизвестно (нет доступа к target)"
    elif card.get("spec_present"):
        supervision = "от SPEC.md"
    else:
        supervision = "от исходного ишью"
    verdict = card.get("verdict") or {}
    if verdict:
        mark = str(verdict.get("mark") or (VERDICT_OK if verdict.get("ok") else VERDICT_WARN))
        label = VERDICT_LABELS.get(mark, "вердикт")
        at = _fmt_date(str(verdict.get("at") or ""))
        url = str(verdict.get("url") or "")
        where = f"[комментарий]({url})" if url else "комментарий"
        lines.append(
            f"- Надзор: {supervision} · последний вердикт тест-юзера: "
            f"{mark} {label} ({at}, {where})"
        )
        # Совместимость с work/test-user: target_register._test_user_summary
        # читает из карточки последнюю строку `Последний вердикт:` для umbrella.
        lines.append(f"- Последний вердикт: {mark} {label} ({at})")
    else:
        lines.append(
            f"- Надзор: {supervision} · вердиктов тест-юзера ещё нет"
        )

    tasks = card.get("open_tasks") or []
    lines += ["", f"### Открытые задачи ({len(tasks)})"]
    if tasks:
        for task in tasks[:CARD_TASKS_RENDER_LIMIT]:
            details = []
            if task.get("label"):
                details.append(f"`{task['label']}`")
            if not task.get("linked"):
                details.append("не привязана к карточке")
            suffix = (" · " + " · ".join(details)) if details else ""
            lines.append(
                f"- [#{task['number']}]({task['url']}) {task['title']}{suffix}"
            )
        more = len(tasks) - CARD_TASKS_RENDER_LIMIT
        if more > 0:
            lines.append(f"- …и ещё {more}")
    else:
        lines.append("- нет открытых задач")

    lines += [
        "",
        f"Саб-ишью: {int(card.get('children') or 0)} "
        f"(закрыто {int(card.get('closed_children') or 0)}) · "
        f"открытых задач проекта: {len(tasks)}.",
        "",
        "_Обновляется автоматически (`core / daily`), одно сообщение на проект; "
        "не редактировать вручную._",
    ]
    return "\n".join(lines) + "\n"


def upsert_project_card(
    gh: Any,
    issue_repo: str,
    card: dict[str, Any],
    *,
    markers: tuple[str, ...] = CARD_MARKERS,
) -> str:
    """Одно сообщение карточки: создать, обновить на месте или не трогать.

    Возвращает ``created`` / ``updated`` / ``unchanged``.

    Fail-closed: ошибка чтения комментариев или PATCH пробрасывается, новое
    сообщение в этом случае НЕ создаётся (дубль хуже видимой ошибки). Старые
    дубли карточек консолидируются: оставляем самый свежий, остальные удаляем
    (только комментарии, начинающиеся с маркера карточки, — чужой текст, где
    маркер процитирован, не удаляется).
    """
    parent = int(card.get("founding_issue") or 0)
    if not parent:
        raise ValueError("card has no founding_issue")
    body = render_project_card(card)
    comments = gh.issue_comments(issue_repo, parent)
    # Только комментарии, НАЧИНАЮЩИЕСЯ с маркера карточки (нашего или
    # общего с test-user): это карточка целиком. Если маркер где-то
    # процитирован в человеческом тексте, редактировать или удалять такой
    # комментарий нельзя.
    cards = [
        comment for comment in comments
        if any(
            str(comment.get("body") or "").lstrip().startswith(marker)
            for marker in markers
        )
    ]
    if not cards:
        gh.comment(issue_repo, parent, body)
        return "created"

    newest = cards[-1]
    if str(newest.get("body") or "") == body:
        action = "unchanged"
    else:
        gh.update_comment(issue_repo, int(newest["id"]), body)
        action = "updated"
    for old in cards[:-1]:
        if any(
            str(old.get("body") or "").lstrip().startswith(marker)
            for marker in markers
        ):
            gh.delete_comment(issue_repo, int(old["id"]))
    return action


def update_project_cards(
    gh: Any, issue_repo: str, projects: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Обновить карточки всех проектов; ошибка одного не отменяет остальные.

    Fail-closed на уровне проекта: при ошибке карточка этого проекта не
    пишется (никаких частичных/угаданных данных), ошибка попадает в отчёт, а
    итоговый код выхода — ненулевой (шаг видно красным).
    """
    console_url = next(
        (str(project.get("url") or "") for project in projects
         if str(project.get("alias") or "") == CONSOLE_ALIAS),
        "",
    )
    results: list[dict[str, Any]] = []
    for project in projects:
        alias = str(project.get("alias") or "")
        if not int(project.get("founding_issue") or 0):
            # У target'а нет umbrella-ишью (служебные/leaf-проекты) — карточке
            # негде жить. Это не ошибка: пропускаем, остальные обновляются.
            results.append({"alias": alias, "action": "skipped_no_parent"})
            continue
        try:
            card = collect_project_card(
                gh, issue_repo, project, console_url=console_url
            )
            action = upsert_project_card(gh, issue_repo, card)
        except Exception as exc:  # noqa: BLE001 — один проект не отменяет остальные
            results.append({"alias": alias, "action": "error", "error": str(exc)})
            continue
        results.append({"alias": alias, "action": action})
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issue-repo", required=True, help="owner/fah-core")
    parser.add_argument("--targets", type=Path, help="каталог targets/*.yml")
    parser.add_argument("--out", type=Path, help="записать markdown в файл")
    parser.add_argument("--comment-issue", type=int, help="опубликовать отчёт комментарием")
    parser.add_argument(
        "--comment-if-changed", type=int, default=None,
        help="опубликовать отчёт только если он отличается от последнего "
             "комментария с маркером (для daily workflow)",
    )
    parser.add_argument("--json", action="store_true", help="печатать JSON вместо markdown")
    parser.add_argument(
        "--card", action="store_true",
        help="P4.7: обновить карточки проектов в umbrella-ишью (update-in-place)",
    )
    args = parser.parse_args(argv)

    if args.targets:
        projects = load_projects(args.targets)
    else:
        print("error: --targets is required", file=sys.stderr)
        return 1
    if not projects:
        print("error: no target manifests found", file=sys.stderr)
        return 1

    gh = GitHub()
    if args.card:
        # Отдельный режим: только карточки, без отчёта в дневник. Ошибка
        # любого проекта делает шаг красным (fail-closed), но не отменяет
        # карточки остальных.
        results = update_project_cards(gh, args.issue_repo, projects)
        for row in results:
            detail = f" ({row['error']})" if row.get("error") else ""
            print(f"[card] {row['alias']}: {row['action']}{detail}", file=sys.stderr)
        return 1 if any(row["action"] == "error" for row in results) else 0

    report = build_report(gh, args.issue_repo, projects)
    if args.json:
        text = json.dumps(report, ensure_ascii=False, indent=1)
    else:
        text = render_report(
            report, date_iso=datetime.now(timezone.utc).isoformat()
        )
    print(text)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    if args.comment_issue:
        gh.comment(args.issue_repo, args.comment_issue, text)
    if args.comment_if_changed:
        posted = post_report_if_changed(gh, args.issue_repo, args.comment_if_changed, text)
        print(
            f"report {'posted' if posted else 'skipped (unchanged)'} "
            f"-> {args.issue_repo}#{args.comment_if_changed}",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except GitHubError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)
