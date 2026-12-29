#!/usr/bin/env python3
"""A5 groundwork: библиотека создания репо под задачу (только stdlib).

`plan_repo_bootstrap` — чистая функция без сети: строит план создания
(create_repo → settings → initial_commit → labels → variables →
first_issue), чтобы workflow показал план человеку до выполнения.
`GitHub` — минимальный urllib-клиент REST для самих шагов;
`create_initial_commit` кладёт README.md через Contents API.

Зачем `initial_commit`: репо, созданное через API без auto-init, пустое —
ни одной ветки нет. branch protection и Pages тогда получают 404 «Branch
not found», а агент не может checkoutнуть base SHA. README.md, созданный
Contents API, заодно создаёт default-ветку.

Важно: target-репозиторий содержит только код/PR/SPEC, а очередь задач
живёт в core (`<org>/fah-core`). Поэтому `first_issue` создаётся
в `issue_repo` (по умолчанию `<org>/fah-core`), а не в новом репо.

Шаблоны плана (только явные; #228 — без default, неизвестное значение
отклоняется до плана):
- `vite` — target-репо под задачу: очередь задач в core,
  target-лейблы, Actions variables, первое issue, манифест
  `core/targets/<alias>.yml` (его заводит оператор).
- `leaf` — служебный лист (хроника, интеграции): create_repo (public,
  auto_init → default-ветка с README) + Pages «Deploy from a branch»
  (ветка `main`, путь `/`). Без первого issue, без target-лейблов и
  variables, без манифеста target'а: у листа нет очереди задач, контент
  попадает в репо только доверенными PR из core.

Homepage (P4.4): шаг `create_repo` в обоих шаблонах несёт `homepage` =
Pages URL (`https://<owner>.github.io/<repo>/` — имя репо, не target
alias; пусто, если owner неизвестен). Клиент отдаёт его в POST создания
репо, а `GitHub.ensure_homepage` идемпотентно догоняет homepage уже
существующего репо (совпадение с точностью до завершающего `/` —
без PATCH; ошибки API пробрасываются, не маскируются под успех).
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

API = "https://api.github.com"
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

    Токен остаётся только при точном совпадении origin (rename репо на том же
    https); смена хоста/порта или даунгрейд https->http снимает заголовок.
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
# Тело HTTP-ошибки внешнего API не ограничено: RepoError хранит его целиком
# (в сообщение попадают первые 600 символов), поэтому читаем не больше
# 64 KiB — гигабайтное тело не должно съесть память до редакции токена.
MAX_ERROR_BODY = 64 * 1024
# Лимит тела 2xx-ответа API: гигабайтный ответ не должен съесть память.
MAX_RESPONSE_BODY = 10 * 1024 * 1024
# Лимит страниц пагинации в list_labels / list_open_issues (защита от
# бесконечного цикла при баге/атаке со стороны API).
MAX_LIST_PAGES = 100
# URL в тексте ошибки: path caller-controlled (2MB path → 2MB сообщение),
# в отчёт/лог показываем только начало.
MAX_ERROR_URL = 300
# reason/timeout/текст HTTPException тоже внешние: та же редакция токена и cap.
MAX_ERROR_REASON = 300
# Имя репо, шаблон и full_name в тексте ошибки тоже caller-controlled
# (2MB имя → 2MB сообщение): тот же cap, что у URL.
MAX_ERROR_FIELD = 300
# Сниппет невалидного JSON: repr(200 байт) раздувается до 800 символов
# (\xNN escapes). Вместе с capped URL и префиксом сообщение должно
# оставаться ≤1000 символов.
MAX_ERROR_SNIPPET = 500
# Финальный cap сообщения RepoError: несколько capped полей вместе
# (full_name + branch + path) не должны давать больше 1000 символов.
MAX_ERROR_MESSAGE = 1000


def _clip(text: str, limit: int) -> str:
    """Обрезать внешний текст для сообщения об ошибке (не для логики)."""
    if len(text) <= limit:
        return text
    return text[:limit] + f"...[{len(text) - limit} chars clipped]"


def _cap_message(text: str, limit: int = MAX_ERROR_MESSAGE) -> str:
    """Финальный cap сообщения: суффикс входит в лимит, len(result) ≤ limit."""
    if len(text) <= limit:
        return text
    suffix = "...[truncated]"
    return text[: limit - len(suffix)] + suffix


# Минимальный хвостовой префикс секрета, который считаем утечкой: короткие
# совпадения (1-3 символа) слишком вероятны в обычном тексте.
MIN_SECRET_TAIL = 4


def _secret_tail_size(text: str | bytes, secret: str | bytes) -> int:
    """Длина хвоста text, совпадающего с префиксом секрета (0 — нет)."""
    limit = min(len(secret) - 1, len(text))
    for size in range(limit, MIN_SECRET_TAIL - 1, -1):
        if text.endswith(secret[:size]):
            return size
    return 0


def _mask_secret_tail(text: str, secret: str) -> str:
    """Замаскировать хвост text, если это префикс секрета (токен разрезан cap'ом).

    Тело ответа читается с лимитом MAX_ERROR_BODY: токен на границе может
    выжить частично (например, первые 8 символов). Полное вхождение к этому
    моменту уже заменено; здесь добиваем именно хвостовой огрызок.
    """
    if not secret:
        return text
    size = _secret_tail_size(text, secret)
    return text[:-size] + "***" if size else text


REPO_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,38}$")
FULL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
# Единственный канонический формат target alias: lowercase slug без пробелов.
# Его же импортирует scripts/common.py (load_target) и target_register.py.
ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
# Маркер bootstrap-ишью: по нему ищется уже созданная задача (идемпотентность).
BOOTSTRAP_ISSUE_MARKER = "<!-- harness-bootstrap-issue:v1 -->"
# Авторы доверенных bootstrap-ишью: их создаёт manage App
# (free-autonomy-harness-settings) через manage / repo-new; основной
# harness-бот оставлен для совместимости. Ишью с тем же title от любого
# другого автора (человек, сторонний бот) не переписываются и не закрываются.
BOOTSTRAP_ISSUE_BOT_LOGINS = frozenset(
    {
        "free-autonomy-harness-bot[bot]",
        "free-autonomy-harness-settings[bot]",
    }
)
# Единый цвет всех target-лейблов (совпадает с common.label_color).
TARGET_LABEL_COLOR = "BFD4F2"
# Лейблы состояния задачи: ишью с ними в работе/на разборе закрывать нельзя.
STATE_LABELS = frozenset(
    {"harness:active", "harness:failed", "harness:blocked", "harness:done"}
)
# Runtime-счётчики: при повторном repo-new их значения не перезаписываются.
CREATE_ONLY_VARIABLES = frozenset({"HARNESS_FAILURES", "HARNESS_MAX_ITERATIONS"})


class RepoError(RuntimeError):
    """Ошибка создания репо: GitHub API или валидация имени.

    Для ошибок API сообщение содержит «GitHub API {status}».
    """

    def __init__(
        self, message: str, *, status: int = 0, body: str = "", url: str = ""
    ) -> None:
        super().__init__(_cap_message(message))
        self.status = status
        self.body = body
        self.url = url

    @classmethod
    def api(cls, status: int, body: str, url: str) -> "RepoError":
        """Ошибка ответа GitHub API со статусом и телом (обрезанным)."""
        return cls(
            f"GitHub API {status} for {_clip(url, MAX_ERROR_URL)}: {body[:600]}",
            status=status,
            body=body,
            url=url,
        )


class GitHub:
    """Минимальный клиент GitHub REST API на urllib для создания репо."""

    def __init__(self, token: str | None = None, api: str = API) -> None:
        self.token = (
            token
            or os.environ.get("GH_TOKEN")
            or os.environ.get("GITHUB_TOKEN")
            or ""
        ).strip()
        self.api = api.rstrip("/")

    # ------------------------------------------------------------------ HTTP
    def _redact(self, text: str) -> str:
        """Убрать токен из внешнего текста ошибки (defense-in-depth)."""
        if self.token:
            return text.replace(self.token, "***")
        return text

    def _display_url(self, url: str) -> str:
        """URL для текста ошибки: без токена и с cap (path caller-controlled)."""
        return _clip(self._redact(url), MAX_ERROR_URL)

    def request(self, method: str, path: str, data: Any = None) -> Any:
        """Один запрос к API; JSON-ответ или RepoError со статусом."""
        if path.lower().startswith(("http://", "https://")):
            api_parts = urllib.parse.urlsplit(self.api)
            url_parts = urllib.parse.urlsplit(path)
            api_path = api_parts.path.rstrip("/")
            same_origin = (
                url_parts.scheme.lower() == api_parts.scheme.lower()
                and url_parts.netloc.lower() == api_parts.netloc.lower()
            )
            same_prefix = not api_path or (
                url_parts.path == api_path
                or url_parts.path.startswith(api_path + "/")
            )
            if not (same_origin and same_prefix):
                shown_path = self._display_url(path)
                raise RepoError(
                    f"refusing request to untrusted URL {shown_path}: "
                    f"expected {api_parts.scheme}://{api_parts.netloc}",
                    url=shown_path,
                )
            url = path
        else:
            url = self.api + path
        shown_url = self._display_url(url)
        headers = {
            "Accept": "application/vnd.github+json",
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
            with _HTTP_OPENER.open(req, timeout=60) as resp:
                payload = resp.read(MAX_RESPONSE_BODY + 1)
        except urllib.error.HTTPError as exc:
            # Тело ошибки читаем с cap: оно внешнее и может быть любого размера.
            try:
                raw_body = exc.read(MAX_ERROR_BODY)
            except (http.client.IncompleteRead, OSError, ValueError) as read_exc:
                # Усечённое/битое тело не должно вылетать наружу сырым
                # исключением: короткий RepoError. Статус сохраняем — на него
                # смотрят идемпотентные ветки ensure_*/put_repo_variable.
                raise RepoError.api(
                    exc.code,
                    f"<error body unreadable: {type(read_exc).__name__}>",
                    shown_url,
                ) from exc
            body = raw_body.decode("utf-8", "replace")
            if self.token:
                # Тело ответа внешнее: токен не должен попасть в текст ошибки.
                body = body.replace(self.token, "***")
                # Cap мог разрезать токен на границе чтения: хвостовой
                # префикс секрета тоже не показываем.
                body = _mask_secret_tail(body, self.token)
            raise RepoError.api(exc.code, body, shown_url) from exc
        except urllib.error.URLError as exc:
            # reason внешний: редактируем токен и обрезаем, как URL.
            reason = _clip(self._redact(str(exc.reason)), MAX_ERROR_REASON)
            raise RepoError(
                f"GitHub API network error for {shown_url}: {reason}",
                url=shown_url,
            ) from exc
        except TimeoutError as exc:
            # socket timeout (urllib может не завернуть его в URLError).
            detail = _clip(self._redact(str(exc)), MAX_ERROR_REASON)
            raise RepoError(
                f"GitHub API timeout for {shown_url}: {detail}", url=shown_url
            ) from exc
        except http.client.HTTPException as exc:
            # RemoteDisconnected/IncompleteRead/BadStatusLine/InvalidURL и т.п.
            # str(exc) внешний: у InvalidURL он несёт весь URL (path
            # caller-controlled). Поэтому не {exc!r} целиком, а редакция
            # токена + cap, как у URL.
            detail = _clip(self._redact(str(exc)), MAX_ERROR_REASON)
            raise RepoError(
                f"GitHub API protocol error for {shown_url}: "
                f"{type(exc).__name__}: {detail}",
                url=shown_url,
            ) from exc
        except OSError as exc:
            # ConnectionResetError и прочие OSError на resp.read() успешного
            # ответа: соединение может оборваться уже после заголовков.
            # URLError/TimeoutError (тоже OSError) пойманы выше.
            detail = _clip(self._redact(str(exc)), MAX_ERROR_REASON)
            raise RepoError(
                f"GitHub API network error for {shown_url}: "
                f"{type(exc).__name__}: {detail}",
                url=shown_url,
            ) from exc
        if len(payload) > MAX_RESPONSE_BODY:
            raise RepoError(
                f"GitHub API response too large for {shown_url}: "
                f">{MAX_RESPONSE_BODY} bytes",
                url=shown_url,
            )
        if not payload:
            return None
        try:
            return json.loads(payload)
        except (ValueError, RecursionError) as exc:
            # ValueError покрывает JSONDecodeError и лимит 4300 цифр у int;
            # RecursionError — глубокая вложенность. Ответ API внешний.
            prefix = payload[:200]
            if self.token:
                # Редактируем токен в bytes ДО repr(prefix), чтобы спецсимволы
                # (кавычки, обратный слэш, не-ASCII) не ломали замену после
                # repr, и прячем хвостовой префикс секрета на границе 200 байт.
                secret = self.token.encode("utf-8", "replace")
                prefix = prefix.replace(secret, b"***")
                size = _secret_tail_size(prefix, secret)
                if size:
                    prefix = prefix[:-size] + b"***"
            snippet = _clip(repr(prefix), MAX_ERROR_SNIPPET)
            raise RepoError(
                f"invalid JSON from {shown_url}: {snippet}", url=shown_url
            ) from exc

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def post(self, path: str, data: Any = None) -> Any:
        return self.request("POST", path, data)

    def patch(self, path: str, data: Any = None) -> Any:
        return self.request("PATCH", path, data)

    # ------------------------------------------------------------------ repos
    def create_repo(
        self,
        name: str,
        *,
        description: str = "",
        private: bool = False,
        org: str = "",
        auto_init: bool = False,
        homepage: str = "",
    ) -> dict[str, Any]:
        """Создать репозиторий: в организации (org) или в аккаунте юзера.

        `auto_init=True` просит GitHub сразу создать default-ветку с
        README (нужно leaf-репо: Pages «Deploy from a branch» требует
        существующей ветки). `homepage` (P4.4) уходит в тело только
        непустым: пустое поле не выдумываем, а без него и без auto_init
        тело запроса остаётся байт-в-байт прежним. Если ответ GitHub не
        подтверждает homepage, вызываем `ensure_homepage` как fallback:
        молчаливый пробел контракта не считается успехом.
        """
        path = (
            f"/orgs/{urllib.parse.quote(org, safe='')}/repos"
            if org
            else "/user/repos"
        )
        payload: dict[str, Any] = {
            "name": name,
            "description": description,
            "private": private,
        }
        if auto_init:
            payload["auto_init"] = True
        if homepage:
            # P4.4: сайт репозитория — ссылка на его GitHub Pages
            payload["homepage"] = homepage
        result = self.request("POST", path, payload) or {}
        if homepage:
            actual = str(result.get("homepage") or "").strip()
            if actual.rstrip("/") != homepage.rstrip("/"):
                full_name = str(result.get("full_name") or (f"{org}/{name}" if org else name))
                self.ensure_homepage(full_name, homepage)
        return result

    def get_repo(self, full_name: str) -> dict[str, Any]:
        """Получить репозиторий по full_name (owner/name)."""
        full_name = _validate_full_name(full_name)
        return self.get(f"/repos/{full_name}") or {}

    def ensure_homepage(self, full_name: str, homepage: str) -> str:
        """Идемпотентно поставить homepage репозитория (P4.4).

        Читаем репозиторий: текущий homepage совпал с ожидаемым с
        точностью до завершающего `/` → 'exists' (PATCH не шлём —
        корректное значение не перезаписываем без нужды). Иначе PATCH
        /repos/{full} с новым homepage → 'updated'. Пустой ожидаемый
        homepage — явный RepoError до любых запросов (URL не
        выдумываем). Ошибки чтения/PATCH пробрасываются RepoError:
        неуспех не маскируется под 'exists'/'updated'.
        """
        expected = str(homepage or "").strip()
        if not expected:
            raise RepoError(
                f"ensure_homepage {_clip(str(full_name), MAX_ERROR_FIELD)}: "
                "пустой homepage — "
                "Pages URL неизвестен (owner пуст), ставить нечего"
            )
        full_name = _validate_full_name(full_name)
        current = str((self.get_repo(full_name) or {}).get("homepage") or "").strip()
        if current.rstrip("/") == expected.rstrip("/"):
            return "exists"
        self.patch(f"/repos/{full_name}", {"homepage": expected})
        return "updated"

    # ------------------------------------------------------------------ pages
    def enable_pages_from_branch(
        self, full_name: str, branch: str = "main", path: str = "/"
    ) -> str:
        """Включить Pages «Deploy from a branch» (ветка, путь).

        POST /repos/{full}/pages с `source` — это legacy-сборка из ветки
        (в UI: «Deploy from a branch»). 409/422 (Pages уже включены) →
        смотрим текущие настройки: та же ветка → 'exists'; иначе PUT с
        новым `source` → 'updated'. Сайт на workflow-сборке не понижаем
        молча: для leaf-репо branch-деплой обязателен, поэтому это ошибка
        (fail-closed), а не тихий 'kept'. Прочие ошибки — RepoError.
        """
        full_name = _validate_full_name(full_name)
        body = {"source": {"branch": branch, "path": path}}
        try:
            self.post(f"/repos/{full_name}/pages", body)
            return "created"
        except RepoError as exc:
            if exc.status not in (409, 422):
                raise
        current = self.get(f"/repos/{full_name}/pages") or {}
        if str(current.get("build_type") or "") == "workflow":
            raise RepoError(
                f"Pages для {_clip(str(full_name), MAX_ERROR_FIELD)} уже на "
                f"workflow-сборке: branch-деплой "
                f"({_clip(str(branch), MAX_ERROR_FIELD)}"
                f"{_clip(str(path), MAX_ERROR_FIELD)}) включить нельзя — "
                "отключите workflow Pages "
                "или выберите другой репозиторий/имя"
            )
        source = current.get("source") or {}
        if (
            str(source.get("branch") or "") == branch
            and str(source.get("path") or "") == path
        ):
            return "exists"
        self.request("PUT", f"/repos/{full_name}/pages", body)
        return "updated"

    def put_repo_variable(
        self, full_name: str, name: str, value: str, *, create_only: bool = False
    ) -> str:
        """Создать Actions variable; 409 (уже есть) → PATCH значения.

        PATCH шлёт и `name`, и `value`: GitHub требует оба поля в теле
        обновления переменной. `create_only=True` (или имя из
        CREATE_ONLY_VARIABLES) не перезаписывает существующее значение:
        повторный repo-new не должен сбрасывать HARNESS_FAILURES/
        HARNESS_MAX_ITERATIONS. Возвращает 'created', 'updated' или
        'exists' (create-only и переменная уже есть).
        """
        create_path = f"/repos/{_validate_full_name(full_name)}/actions/variables"
        try:
            self.post(create_path, {"name": name, "value": value})
            return "created"
        except RepoError as exc:
            if exc.status != 409:
                raise
            if create_only or name in CREATE_ONLY_VARIABLES:
                return "exists"
            quoted = urllib.parse.quote(name, safe="")
            self.patch(
                f"/repos/{full_name}/actions/variables/{quoted}",
                {"name": name, "value": value},
            )
            return "updated"

    # ----------------------------------------------------------------- labels
    def list_labels(
        self, full_name: str, *, max_pages: int = MAX_LIST_PAGES
    ) -> list[dict[str, Any]]:
        """Все лейблы репозитория (по страницам, per_page=100)."""
        full_name = _validate_full_name(full_name)
        out: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            batch = (
                self.get(f"/repos/{full_name}/labels?per_page=100&page={page}")
                or []
            )
            out.extend(batch)
            if len(batch) < 100:
                return out
        raise RepoError(
            f"list_labels {_clip(full_name, MAX_ERROR_FIELD)}: "
            f"exceeded max_pages={max_pages}"
        )

    def ensure_label(
        self, full_name: str, name: str, color: str, description: str = ""
    ) -> str:
        """Создать лейбл; 422/409 → проверить, что он реально есть.

        409/422 от POST могут значить и «уже есть», и «невалидное имя/
        цвет». Поэтому после них читаем GET /labels/{name}: только 200
        даёт 'exists'; 404 (лейбла нет) и прочие ошибки пробрасывают
        исходную ошибку создания. Успех → 'created'.
        """
        full_name = _validate_full_name(full_name)
        try:
            self.post(
                f"/repos/{full_name}/labels",
                {"name": name, "color": color, "description": description[:100]},
            )
            return "created"
        except RepoError as exc:
            if exc.status not in (409, 422):
                raise
            quoted = urllib.parse.quote(name, safe="")
            try:
                self.get(f"/repos/{full_name}/labels/{quoted}")
            except RepoError as get_exc:
                if get_exc.status == 404:
                    raise exc from get_exc
                raise
            return "exists"

    # ----------------------------------------------------------------- issues
    def create_issue(
        self,
        full_name: str,
        title: str,
        body: str,
        labels: list[str] | None = None,
    ) -> dict[str, Any]:
        """Создать issue (с лейблами, если они переданы)."""
        full_name = _validate_full_name(full_name)
        payload: dict[str, Any] = {"title": title, "body": body}
        if labels:
            payload["labels"] = list(labels)
        return self.post(f"/repos/{full_name}/issues", payload) or {}

    def list_open_issues(
        self,
        full_name: str,
        labels: list[str] | None = None,
        *,
        max_pages: int = MAX_LIST_PAGES,
    ) -> list[dict[str, Any]]:
        """Открытые issues, у которых есть все указанные label'ы (пагинация).

        GitHub фильтрует по «все перечисленные», а не по точному набору:
        лишние лейблы (harness:active и т.п.) у ишью остаются. Точное
        совпадение набора проверяет вызывающий.
        """
        full_name = _validate_full_name(full_name)
        query = ["state=open", "per_page=100"]
        if labels:
            query.append("labels=" + urllib.parse.quote(",".join(labels), safe=","))
        out: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            batch = (
                self.get(f"/repos/{full_name}/issues?{'&'.join(query)}&page={page}")
                or []
            )
            # PR в issues API тоже приходят — к task-дубликатам они не относятся.
            out.extend(item for item in batch if isinstance(item, dict) and "pull_request" not in item)
            if len(batch) < 100:
                return out
        raise RepoError(
            f"list_open_issues {_clip(full_name, MAX_ERROR_FIELD)}: "
            f"exceeded max_pages={max_pages}"
        )

    def update_issue(
        self, full_name: str, number: int, body: str | None = None, **fields: Any
    ) -> dict[str, Any]:
        """PATCH issue: тело и/или другие поля (лейблы, состояние)."""
        full_name = _validate_full_name(full_name)
        payload = dict(fields)
        if body is not None:
            payload["body"] = body
        return self.patch(f"/repos/{full_name}/issues/{number}", payload) or {}

    def close_issue(self, full_name: str, number: int, body: str) -> None:
        """Закрыть issue как дубликат и оставить объяснение в комментарии."""
        full_name = _validate_full_name(full_name)
        self.post(f"/repos/{full_name}/issues/{number}/comments", {"body": body})
        self.patch(
            f"/repos/{full_name}/issues/{number}",
            {"state": "closed", "state_reason": "not_planned"},
        )


# --------------------------------------------------------- initial commit
def create_initial_commit(gh: GitHub, full_name: str, step: dict[str, Any]) -> str:
    """Создать initial commit (файл из шага плана) через Contents API.

    Репо, созданное через API без auto-init, пустое: ни одной ветки нет,
    поэтому protection и Pages получают 404 «Branch not found», а агент не
    может checkoutнуть base SHA. PUT contents создаёт файл и вместе с ним
    самую первую ветку — default.

    `step` — данные из плана: path, content, message; ветка — default
    branch репозитория (ключ `branch` шага переопределяет, иначе GET
    /repos/{full_name}). Ответ 409/422 сам по себе не значит «уже есть»:
    проверяем GET contents по этому же path/ветке; файл существует →
    идемпотентный пропуск ('exists'), иначе пробрасываем исходную ошибку.
    Успех → 'created'; прочие ошибки — RepoError (fail-closed).
    """
    full_name = _validate_full_name(full_name)
    path = str(step.get("path") or "README.md").strip().lstrip("/")
    content = str(step.get("content") or "")
    message = str(step.get("message") or "bootstrap: initial commit").strip()
    branch = str(step.get("branch") or "").strip()
    if not branch:
        repo = gh.get_repo(full_name) or {}
        branch = str(repo.get("default_branch") or "").strip() or "main"
    payload = {
        "message": message,
        "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
        "branch": branch,
    }
    quoted = urllib.parse.quote(path, safe="/")
    try:
        gh.request("PUT", f"/repos/{full_name}/contents/{quoted}", payload)
        return "created"
    except RepoError as exc:
        if exc.status not in (409, 422):
            raise
        # 409/422: файл уже мог быть создан прошлым прогоном. Сверяемся с
        # Contents API: только реально существующий файл → 'exists'.
        ref = urllib.parse.quote(branch, safe="")
        try:
            gh.get(f"/repos/{full_name}/contents/{quoted}?ref={ref}")
        except RepoError as get_exc:
            if get_exc.status == 404:
                raise exc from get_exc
            raise
        return "exists"


# ----------------------------------------------------------------- plan (pure)
REPO_DESCRIPTION = "free-autonomy-harness: задача {alias} (template {template})"

# Шаблоны (только явные, #228): vite — target-репо под задачу, leaf —
# служебный лист (хроника, интеграции): не target, у него нет очереди
# задач — контент публикуется только доверенными PR из core.
TEMPLATE_VITE = "vite"
TEMPLATE_LEAF = "leaf"
LEAF_DESCRIPTION = (
    "free-autonomy-harness: служебный лист (leaf) — содержимое публикуется "
    "только доверенными PR"
)
LEAF_PAGES_BRANCH = "main"
LEAF_PAGES_PATH = "/"

LABELS: list[dict[str, str]] = [
    {"name": "harness:task", "color": "1D76DB", "description": "Открытая задача для агента"},
    {"name": "harness:backlog", "color": "D4C5F9", "description": "В очереди, не брать"},
    {"name": "harness:active", "color": "FBCA04", "description": "Взята в работу"},
    {"name": "harness:failed", "color": "D93F0B", "description": "Была ошибка"},
    {"name": "harness:blocked", "color": "B60205", "description": "Вторая ошибка, не брать"},
    {"name": "harness:done", "color": "0E8A16", "description": "Закрыта"},
    {"name": "harness:needs-approval", "color": "5319E7", "description": "PR ждёт ручного approve"},
    {"name": "harness:needs-labels", "color": "FBCA04", "description": "Guard ждёт allow-deps / allow-tests"},
    {"name": "allow-tests", "color": "C2E0C6", "description": "Разрешить менять tests"},
    {"name": "allow-deps", "color": "C2E0C6", "description": "Разрешить менять dependency-файлы"},
]


def pages_homepage(org: str, name: str) -> str:
    """Pages URL репозитория: `https://<owner>.github.io/<repo>/`.

    P4.4: homepage репозитория = ссылка на его GitHub Pages. Сегмент
    пути — имя репозитория (base_path `/<repo>/` у target'ов в
    `targets/*.yml`), НЕ target alias: alias `console` → репо
    `fah-console` → `.../fah-console/`. Owner пустой → '' (URL не
    выдумываем заглушкой: пустота в плане честно означает «homepage
    неизвестен»); невалидное имя — RepoError (fail-explicit, проверяется
    и при неизвестном owner).
    """
    repo_name = validate_repo_name(name)
    owner = str(org or "").strip()
    if not owner:
        return ""
    return f"https://{owner}.github.io/{repo_name}/"


def _variables(alias: str, template: str) -> list[dict[str, Any]]:
    """Заглушки Actions variables для нового репо (HARNESS_*).

    ``create_only`` у runtime-счётчиков: повторный repo-new (репо уже есть)
    не должен сбрасывать накопленные FAILURES/MAX_ITERATIONS.
    """
    return [
        {"name": "HARNESS_TARGET", "value": alias, "note": "target alias для dispatch"},
        {"name": "HARNESS_TEMPLATE", "value": template, "note": "scaffold-шаблон"},
        {
            "name": "HARNESS_MAX_ITERATIONS",
            "value": "7",
            "note": "лимит итераций агента",
            "create_only": True,
        },
        {
            "name": "HARNESS_FAILURES",
            "value": "0",
            "note": "счётчик ошибок подряд",
            "create_only": True,
        },
    ]


def _first_issue(
    full_name: str, name: str, alias: str, template: str, issue_repo: str
) -> dict[str, Any]:
    """Первое issue: задача агента с локально проверяемым Done when.

    Issue живёт в очереди (`issue_repo`, по умолчанию core), а не в новом
    target-репо: target содержит только код/PR/SPEC, задачи — только core.

    Критерии — только те, что агент может проверить сам на первом прогоне:
    deploy-workflow у нового репо ещё нет (его доставляет доверенный
    `core / scaffold` после первого зелёного PR, а менять
    `.github/workflows/**` агент не может — guard), поэтому «workflow
    зелёный» и «страница отвечает 200» в Done when не попадают — иначе
    bootstrap-задача никогда не закроется без PR (вечный harness:continue).
    """
    owner = full_name.split("/", 1)[0] if "/" in full_name else ""
    # Та же формула, что у homepage плана (pages_homepage); заглушка
    # OWNER — только текстовая подсказка человеку, не значение homepage.
    site_url = pages_homepage(owner, name) or f"https://OWNER.github.io/{name}/"
    title = f"[{alias}] Bootstrap {full_name}: репозиторий к работе"
    body = (
        "## Что сделать\n"
        f"Репозиторий создан автоматически (target: {alias}, template: {template}).\n"
        f"Target-репозиторий (код, PR, SPEC): {full_name}\n"
        "Создать минимальное Vite-приложение с нуля:\n"
        "- `package.json` со скриптами `typecheck`, `test`, `build`;\n"
        "- lockfile, закоммиченный вместе с `package.json`;\n"
        "- минимальный тест и `README.md`;\n"
        f"- base path `/{name}/` (Vite `base`: страница будет доступна "
        "по этому пути).\n"
        "\n"
        "Важно: `.github/workflows/**` не создавать — guard это запрещает; "
        "deploy-workflow доставит доверенный `core / scaffold` после "
        "первого зелёного PR.\n"
        "\n"
        "## Done when\n"
        "- [ ] `npm ci`, `npm run typecheck`, `npm test`, `npm run build` "
        "проходят без ошибок\n"
        "- [ ] Production HTML в `dist` не ссылается на `/src/main.tsx`, "
        f"пути ассетов учитывают base path `/{name}/`\n"
        "- [ ] В `package.json` есть devDependency `@playwright/test` и "
        "lockfile закоммичен — иначе внешний профиль node-app падает "
        "(fail-closed)\n"
        "\n"
        f"Live URL после scaffold: {site_url}\n"
    )
    if not owner:
        body += (
            "\nOWNER неизвестен: подставьте логин владельца репо в URL выше.\n"
        )
    return {
        "repo": issue_repo,
        "title": title,
        "body": body,
        "labels": ["harness:task", f"target:{alias}"],
    }


def issue_label_color(name: str) -> str:
    """Цвет лейбла founding/bootstrap-ишью: target:* всегда один и тот же."""
    label = str(name or "")
    if label.startswith("target:"):
        return TARGET_LABEL_COLOR
    return {
        "harness:task": "1D76DB",
        "harness:project": "5319E7",
        "allow-deps": "C2E0C6",
        "allow-tests": "C2E0C6",
    }.get(label, "EDEDED")


def _label_names(item: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for raw in item.get("labels") or []:
        name = str(raw.get("name") or "") if isinstance(raw, dict) else str(raw)
        if name:
            names.append(name)
    return names


def _has_bootstrap_marker(body: str) -> bool:
    """Маркер bootstrap-ишью стоит в начале тела (не где-то в середине)."""
    return str(body or "").lstrip().startswith(BOOTSTRAP_ISSUE_MARKER)


def _trusted_bootstrap_author(item: dict[str, Any]) -> bool:
    """Автор ишью — один из доверенных ботов, создающих bootstrap."""
    user = item.get("user")
    if not isinstance(user, dict):
        return False
    login = str(user.get("login") or "").strip().casefold()
    if not login:
        return False
    return login in {name.casefold() for name in BOOTSTRAP_ISSUE_BOT_LOGINS}


def _bootstrap_body(body: str) -> str:
    """Тело bootstrap-ишью с маркером в начале: по нему ишью ищется идемпотентно."""
    text = str(body or "")
    if _has_bootstrap_marker(text):
        return text
    return f"{BOOTSTRAP_ISSUE_MARKER}\n\n{text}" if text else BOOTSTRAP_ISSUE_MARKER


def _reconcile_first_issue(
    gh: GitHub, issue: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    """Идемпотентно оставить ровно одну open bootstrap-task по target.

    repo-new может запускаться повторно (создание репо отменили/удалили и
    пересоздали, retry, concurrency-перезапуск). Повторный success обязан не
    плодить одинаковый bootstrap-ишу. Поиск идемпотентный: по маркеру в теле
    или точному title; canonical выбирается среди ишью с ТОЧНЫМ набором
    label'ов. Тело canonical обновляется до канонического, если отличается
    (маркер сохраняется). Дубли закрываются только без state-лейблов
    (harness:active/failed/blocked/done не трогаем). Перед созданием все
    лейблы заводятся через ensure_label. Возвращает (outcome,
    issue_payload): created|updated|deduplicated|existing.
    """
    if not issue:
        return "skipped", {}
    issue_repo = str(issue.get("repo") or "").strip()
    title = str(issue.get("title") or "")
    labels = [str(item) for item in (issue.get("labels") or [])]
    body = _bootstrap_body(str(issue.get("body") or ""))
    wanted = set(labels)
    # Трогаем только доверенные bootstrap-ишью: автор — бот из allowlist,
    # а совпадение — либо точный title, либо маркер В НАЧАЛЕ тела. Ишью
    # человека с тем же title (или с маркером в середине/в цитате) остаётся
    # нетронутой: её тело не PATCH-ится и она не закрывается как дубликат.
    matches = [
        item
        for item in gh.list_open_issues(issue_repo, labels=labels)
        if _trusted_bootstrap_author(item)
        and (
            str(item.get("title") or "") == title
            or _has_bootstrap_marker(str(item.get("body") or ""))
        )
    ]
    if not matches:
        # GitHub отклоняет create_issue с несуществующим лейблом: заводим все.
        for name in labels:
            gh.ensure_label(issue_repo, name, issue_label_color(name))
        return "created", gh.create_issue(
            issue_repo, title, body, labels=labels or None
        )
    exact = [item for item in matches if set(_label_names(item)) == wanted]
    canonical = min(
        exact or matches,
        key=lambda item: (
            str(item.get("created_at") or ""),
            int(item.get("number") or 0),
        ),
    )
    canonical_number = int(canonical.get("number") or 0)
    canonical_state = set(_label_names(canonical)) & STATE_LABELS
    updated = False
    if (
        not canonical_state
        and canonical_number > 0
        and str(canonical.get("body") or "").strip() != body.strip()
    ):
        gh.update_issue(issue_repo, canonical_number, body=body)
        updated = True
    closed = False
    duplicates = sorted(
        (item for item in matches if item is not canonical),
        key=lambda item: str(item.get("created_at") or ""),
        reverse=True,
    )
    for duplicate in duplicates:
        number = int(duplicate.get("number") or 0)
        if number <= 0:
            continue
        if set(_label_names(duplicate)) & STATE_LABELS:
            # Задача уже в работе/на разборе: закрывать её как дубликат нельзя.
            continue
        gh.close_issue(
            issue_repo,
            number,
            "Harness: закрыто как дубликат bootstrap-задачи; "
            f"актуальная задача — #{canonical_number} "
            "(тот же target и title).",
        )
        closed = True
    if closed:
        return "deduplicated", canonical
    if updated:
        return "updated", canonical
    return "existing", canonical


def _initial_commit(name: str, alias: str) -> dict[str, str]:
    """Данные initial commit: README.md с указателем на очередь задач в core."""
    return {
        "path": "README.md",
        "content": (
            f"# {name}\n\n"
            "Target-репозиторий harness; задачи и надзор — в `fah-core` "
            f"(target:{alias}).\n"
        ),
        "message": f"bootstrap: initial commit for target {name}",
    }


def _leaf_plan(name: str, *, org: str, alias: str) -> dict[str, Any]:
    """План служебного листа: create_repo (public, auto_init) + Pages.

    Лист — не target: у него нет очереди задач, поэтому в плане НЕТ
    первого issue (в `fah-core`), НЕТ target-лейблов и Actions
    variables, НЕТ шага `settings` с task-настройками и НЕТ обязательного
    `initial_commit` (default-ветку с README создаёт сам GitHub при
    `auto_init`). Манифест `core/targets/<alias>.yml` для листа тоже не
    нужен: диспетчер читает только target'ы.

    `pages_branch` — Pages «Deploy from a branch»: ветка `main`, путь `/`
    (в API: POST /repos/{full}/pages с `source`).

    `homepage` (P4.4) = Pages URL листа — тот же URL, что отдаёт Pages
    из ветки; пустой, если owner неизвестен.
    """
    full_name = f"{org}/{name}" if org else name
    homepage = pages_homepage(org, name)
    return {
        "name": name,
        "full_name": full_name,
        "org": org,
        "alias": alias,
        "template": TEMPLATE_LEAF,
        "homepage": homepage,
        "issue_repo": "",
        "steps": [
            {
                "id": "create_repo",
                "summary": (
                    "Создать репозиторий (public, auto_init — default-ветка)"
                ),
                "repo": full_name,
                "description": LEAF_DESCRIPTION,
                "private": False,
                "auto_init": True,
                "homepage": homepage,
            },
            {
                "id": "pages_branch",
                "summary": (
                    "Pages: Deploy from a branch "
                    f"({LEAF_PAGES_BRANCH}, {LEAF_PAGES_PATH})"
                ),
                "repo": full_name,
                "source": {
                    "branch": LEAF_PAGES_BRANCH,
                    "path": LEAF_PAGES_PATH,
                },
            },
        ],
        "labels": [],
        "variables": [],
        "first_issue": {},
        "initial_commit": {},
    }


def plan_repo_bootstrap(
    name: str,
    *,
    org: str,
    alias: str,
    template: str,
    issue_repo: str = "",
) -> dict[str, Any]:
    """План создания репо под задачу — чистая функция, без сети.

    Шаблоны (только явные, #228: без default; неизвестное значение —
    RepoError ДО любых мутаций):
    - `vite` — target-репо под задачу. Шаги строго по
      порядку: create_repo, settings, initial_commit, labels, variables,
      first_issue (последний). Имя проверяется validate_repo_name
      заранее. `initial_commit` обязателен: без него только что созданное
      репо пустое (без default-ветки) — protection и Pages получают 404
      «Branch not found». `issue_repo` — где живёт очередь задач harness;
      по умолчанию `<org>/fah-core`. Первое issue создаётся там, а не
      в новом target-репо (target-репо — только код/PR/SPEC).
    - `leaf` — служебный лист (хроника, интеграции): create_repo (public,
      auto_init → default-ветка с README) + pages_branch (Pages «Deploy
      from a branch»: main, /). БЕЗ первого issue в `fah-core`, БЕЗ
      target-лейблов и variables, БЕЗ манифеста `core/targets/<alias>.yml`:
      у листа нет очереди задач, контент попадает в репо только
      доверенными PR из core. Alias у листа необязателен (пустой → имя
      репо), `issue_repo` игнорируется.

    В обоих шаблонах шаг `create_repo` (и топ-левел плана) несёт
    `homepage` = Pages URL из `pages_homepage(org, name)` (P4.4);
    шаги `settings` homepage специально не дублируют: PATCH settings
    исполнитель шлёт всегда, а homepage существующего репо догоняется
    идемпотентно через `GitHub.ensure_homepage`.
    """
    if template not in (TEMPLATE_VITE, TEMPLATE_LEAF):
        raise RepoError(
            f"unsupported template {_clip(repr(template), MAX_ERROR_FIELD)}: "
            f"expected "
            f"'{TEMPLATE_VITE}' or '{TEMPLATE_LEAF}' (#228: template обязателен "
            "и валидируется до плана)"
        )
    name = validate_repo_name(name)
    if template not in ("vite", TEMPLATE_LEAF):
        raise RepoError(
            f"invalid template {_clip(repr(template), MAX_ERROR_FIELD)}: "
            "ожидается 'vite' или 'leaf'"
        )
    if template == TEMPLATE_LEAF:
        leaf_alias = str(alias or "").strip()
        if leaf_alias and not ALIAS_RE.fullmatch(leaf_alias):
            raise RepoError(
                f"invalid target alias {_clip(repr(alias), MAX_ERROR_FIELD)}"
            )
        return _leaf_plan(name, org=org, alias=leaf_alias or name)
    if not ALIAS_RE.fullmatch(str(alias or "")):
        raise RepoError(
            f"invalid target alias {_clip(repr(alias), MAX_ERROR_FIELD)}"
        )
    full_name = f"{org}/{name}" if org else name
    issue_repo = str(issue_repo or "").strip() or (
        f"{org}/fah-core" if org else "fah-core"
    )
    description = REPO_DESCRIPTION.format(alias=alias, template=template)
    # P4.4: homepage = Pages URL (`/<repo>/`, как base_path target'а);
    # пустой при неизвестном owner — create_repo тогда поле не шлёт.
    homepage = pages_homepage(org, name)
    labels = [dict(item) for item in LABELS]
    variables = _variables(alias, template)
    issue = _first_issue(full_name, name, alias, template, issue_repo)
    initial_commit = _initial_commit(name, alias)
    return {
        "name": name,
        "full_name": full_name,
        "org": org,
        "alias": alias,
        "template": template,
        "homepage": homepage,
        "issue_repo": issue_repo,
        "steps": [
            {
                "id": "create_repo",
                "summary": "Создать репозиторий",
                "repo": full_name,
                "description": description,
                "private": False,
                "homepage": homepage,
            },
            {
                "id": "settings",
                "summary": "Настройки репозитория (PATCH /repos)",
                "settings": {
                    "description": description,
                    "has_issues": True,
                    "has_wiki": False,
                    "has_projects": False,
                    "delete_branch_on_merge": True,
                    "allow_squash_merge": True,
                    "allow_merge_commit": False,
                    "allow_rebase_merge": False,
                },
            },
            {
                "id": "initial_commit",
                "summary": "Initial commit (README.md) — создать default-ветку пустого репо",
                **initial_commit,
            },
            {
                "id": "labels",
                "summary": "Создать лейблы harness:* и allow-*",
                "labels": labels,
            },
            {
                "id": "variables",
                "summary": "Создать Actions variables (заглушки HARNESS_*)",
                "variables": variables,
            },
            {
                "id": "first_issue",
                "summary": "Открыть первое issue задачи",
                **issue,
            },
        ],
        "labels": labels,
        "variables": variables,
        "first_issue": issue,
        "initial_commit": dict(initial_commit),
    }


def _validate_full_name(full_name: str) -> str:
    """Проверить формат owner/repo без path traversal (..)."""
    value = str(full_name or "")
    if not FULL_NAME_RE.fullmatch(value) or ".." in value:
        raise RepoError(
            f"invalid repo full_name {_clip(repr(full_name), MAX_ERROR_FIELD)}: "
            "expected owner/repo"
        )
    owner, repo = value.split("/", 1)
    if owner in (".", "..") or repo in (".", ".."):
        raise RepoError(
            f"invalid repo full_name {_clip(repr(full_name), MAX_ERROR_FIELD)}: "
            "expected owner/repo"
        )
    return value


def validate_repo_name(name: str) -> str:
    """Проверить имя репо: lowercase, ^[a-z0-9][a-z0-9._-]{1,38}$.

    Возвращает имя без внешних пробелов; иначе RepoError. Uppercase,
    пробелы внутри, точка/дефис в начале и длина больше 39 запрещены.
    """
    cleaned = str(name or "").strip()
    if not REPO_NAME_RE.fullmatch(cleaned):
        raise RepoError(
            f"invalid repo name {_clip(repr(name), MAX_ERROR_FIELD)}: "
            "ожидается lowercase "
            "^[a-z0-9][a-z0-9._-]{1,38}$"
        )
    return cleaned
