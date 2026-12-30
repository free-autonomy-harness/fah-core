"""Саб-ишью для harness (A4 groundwork): библиотека поверх GitHub REST API.

Только stdlib, без сторонних зависимостей. Модуль самодостаточен и
намеренно не зависит от scripts.common: это groundwork для работы с
sub-issues, он не должен тянуть за собой весь общий клиент GitHub.
Существующий код (scripts.common.GitHub и его GitHubError) не меняется.

Схема работы (A4): большая задача (родитель) разбивается на проверяемые
саб-ишью; родитель закрывается только тогда, когда закрыты все его дети.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_API = "https://api.github.com"
USER_AGENT = "free-autonomy-harness"
API_VERSION = "2022-11-28"
ACCEPT = "application/vnd.github+json"
REQUEST_TIMEOUT = 30
# Предел тела ответа GitHub API: ответы — единицы-десятки КБ, 4 МиБ — тот же
# запас, что scripts.common.MAX_JSON_BYTES (read_json) и
# publish/prepare.MAX_META_BYTES / scripts/diary_archive.MAX_RESPONSE_BYTES.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024

PRIORITY_DEFAULT = "normal"


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> tuple[str, str, object]:
    """(scheme, host, port) с нормализованными регистром и портом по умолчанию.

    Невалидный порт (нечисловой или вне 0..65535) — fail-closed: возвращаем
    уникальный sentinel, который не равен ни порту по умолчанию, ни другому
    sentinel'у, поэтому такой URL никогда не совпадёт с каноническим origin.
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
    """Редирект на другой origin (scheme+host+port) — без заголовка Authorization.

    Контракт строже, чем у scripts.common.CrossHostRedirectHandler (там
    сейчас сравнивается только netloc, #485 переведёт его на origin
    отдельно): здесь сравнивается весь origin (scheme+host+port), токен
    остаётся только при точном совпадении origin (например, переименование
    репозитория или явный порт по умолчанию :443). Уход на другой
    хост/порт или даунгрейд https://api.github.com -> http://api.github.com
    (тот же хост, но plain HTTP) снимает Authorization, чтобы токен не ушёл
    открытым текстом. Невалидный порт трактуется fail-closed (см. _origin).
    Модуль держим самодостаточным, поэтому handler локальный.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        # Токен уходит только при точном совпадении scheme+host+port; любой
        # downgrade https->http или смена хоста/порта снимает его.
        if _origin(newurl) != _origin(req.full_url):
            new.headers.pop("Authorization", None)
            new.headers.pop("authorization", None)
        return new


# Один opener на процесс: снимает Authorization при любом изменении origin
# (scheme+host+port), включая даунгрейд https->http на том же хосте.
_HTTP_OPENER = urllib.request.build_opener(CrossHostRedirectHandler())


class SubissueError(RuntimeError):
    """Ошибка GitHub API или некорректных данных саб-ишью."""


def _state(issue: dict[str, Any] | None) -> str:
    """Нормализованное состояние issue: 'open' или 'closed' (строчными)."""
    return str((issue or {}).get("state") or "").strip().lower()


class GitHub:
    """Минимальный клиент GitHub REST API на stdlib urllib (для саб-ишью)."""

    def __init__(self, token: str | None = None, api: str = DEFAULT_API) -> None:
        """token=None → взять GH_TOKEN/GITHUB_TOKEN из окружения; token="" → без авторизации."""
        if token is None:
            token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        self.token = token.strip()
        self.api = api.rstrip("/")

    # ------------------------------------------------------------------ HTTP
    def _headers(self) -> dict[str, str]:
        """Заголовки, которые уходят с каждым запросом к GitHub API."""
        headers = {
            "Accept": ACCEPT,
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": API_VERSION,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _request(self, method: str, path: str, payload: Any = None) -> Any:
        """Один запрос к API; HTTPError оборачивается в SubissueError."""
        url = self.api + path
        data = None
        headers = self._headers()
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with _HTTP_OPENER.open(req, timeout=REQUEST_TIMEOUT) as resp:
                body = resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise SubissueError(f"GitHub API {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise SubissueError(f"GitHub API network error for {url}: {exc.reason}") from exc
        if len(body) > MAX_RESPONSE_BYTES:
            # Ответ больше лимита не разбираем: fail-closed, а не OOM.
            raise SubissueError(
                f"GitHub API response for {url} exceeds {MAX_RESPONSE_BYTES} bytes"
            )
        if not body:
            return None
        try:
            return json.loads(body)
        except (ValueError, RecursionError) as exc:
            # ValueError покрывает JSONDecodeError и лимит 4300 цифр у int;
            # RecursionError — глубокая вложенность. Ответ API внешний.
            raise SubissueError(f"GitHub API invalid JSON from {url}") from exc

    # ----------------------------------------------------------------- issues
    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        """Одно issue: GET /repos/{repo}/issues/{number}."""
        return self._request("GET", f"/repos/{repo}/issues/{number}")

    def create_issue(
        self,
        repo: str,
        title: str,
        body: str,
        labels: list[str] | None = None,
    ) -> dict[str, Any]:
        """Новое issue: POST /repos/{repo}/issues."""
        payload: dict[str, Any] = {"title": title, "body": body}
        if labels:
            payload["labels"] = list(labels)
        return self._request("POST", f"/repos/{repo}/issues", payload)

    def add_sub_issue(self, parent_repo: str, parent_number: int, child_issue_id: int) -> dict[str, Any]:
        """Привязать саб-ишью к родителю: POST /repos/{repo}/issues/{n}/sub_issues.

        child_issue_id — внутренний id дочернего issue (поле "id" из ответа
        API), а не его номер.
        """
        return self._request(
            "POST",
            f"/repos/{parent_repo}/issues/{parent_number}/sub_issues",
            {"sub_issue_id": int(child_issue_id)},
        )

    def list_sub_issues(self, repo: str, number: int) -> list[dict[str, Any]]:
        """Дочерние issue: GET /repos/{repo}/issues/{number}/sub_issues."""
        result = self._request("GET", f"/repos/{repo}/issues/{number}/sub_issues")
        if not isinstance(result, list):
            return []
        return [item for item in result if isinstance(item, dict)]

    def close_issue(self, repo: str, number: int) -> dict[str, Any]:
        """Закрыть issue: PATCH /repos/{repo}/issues/{number} (state=closed)."""
        return self._request("PATCH", f"/repos/{repo}/issues/{number}", {"state": "closed"})

    def reopen_issue(self, repo: str, number: int) -> dict[str, Any]:
        """Переоткрыть issue: PATCH ... (state=open)."""
        return self._request("PATCH", f"/repos/{repo}/issues/{number}", {"state": "open"})

    def add_label(self, repo: str, number: int, name: str) -> Any:
        """Добавить лейбл: POST /repos/{repo}/issues/{number}/labels."""
        return self._request(
            "POST", f"/repos/{repo}/issues/{number}/labels", {"labels": [name]}
        )

    def remove_label(self, repo: str, number: int, name: str) -> Any:
        """Снять лейбл: DELETE /repos/{repo}/issues/{number}/labels/{name}."""
        quoted = urllib.parse.quote(name, safe="")
        return self._request(
            "DELETE", f"/repos/{repo}/issues/{number}/labels/{quoted}"
        )

    @staticmethod
    def get_issue_state(issue: dict[str, Any]) -> str:
        """Состояние issue ('open'/'closed') из тела ответа API."""
        return _state(issue)


def parent_is_finished(children: list[dict[str, Any]]) -> bool:
    """Родитель закончен, только если дети есть и все закрыты.

    Пустой список означает «детей ещё нет» — закрывать родителя нельзя,
    иначе свежесозданный родитель закрылся бы сразу же.
    """
    return bool(children) and all(_state(child) == "closed" for child in children)


def render_task_body(task: dict[str, Any], *, parent_repo: str, parent_number: int) -> str:
    """Тело саб-ишью по задаче-словарю.

    Ожидаемые поля task (лишние игнорируются):
      what / details / description — что сделать (обязательно);
      done_when / acceptance — проверяемый критерий готовности (обязателен:
        саб-ишью без проверяемого критерия нельзя принять — в этом смысл A4);
      priority — приоритет (по умолчанию "normal");
      constraints — необязательные ограничения.

    Родитель указывается ссылкой вида ``owner/repo#N`` (GitHub связывает
    такие ссылки с issue автоматически).
    """
    def first(*keys: str) -> str:
        for key in keys:
            value = str(task.get(key) or "").strip()
            if value:
                return value
        return ""

    what = first("what", "details", "description")
    done_when = first("done_when", "acceptance")
    priority = first("priority") or PRIORITY_DEFAULT
    source_note = first("source") or "тестирующий юзер (скриншот-ревью живого проекта)"
    if not what:
        raise SubissueError("sub-issue task needs 'what' (что сделать)")
    if not done_when:
        raise SubissueError("sub-issue task needs a checkable 'done_when' criterion")
    if "/" not in parent_repo:
        raise SubissueError(f"parent_repo must be 'owner/name', got {parent_repo!r}")

    lines = [
        "## Что сделать",
        "",
        what,
        "",
        "## Done when",
        "",
        # Ровно один содержательный критерий: coverage-отчёт P2.5 сопоставляет
        # пункты этой секции с выполненными проверками, поэтому служебные
        # строки («Приоритет», «Источник») живут в отдельной секции.
        f"- [ ] {done_when}",
        "",
        "## Мета",
        "",
        f"- Приоритет: {priority}",
        f"- Источник: {source_note}",
        "",
        f"Родитель: {parent_repo}#{parent_number}",
    ]
    constraints = str(task.get("constraints") or "").strip()
    if constraints:
        lines += ["", "## Ограничения", "", constraints]
    return "\n".join(lines) + "\n"


def ensure_parent_alive(
    gh: GitHub,
    repo: str,
    parent_number: int,
    *,
    done_label: str = "harness:done",
) -> dict[str, Any]:
    """Переоткрыть родителя, пока у него есть открытые дети (A4, FSM).

    Жизненный цикл: тестирующий юзер находит расхождение и создаёт задачу
    как саб-ишью. Если родитель к этому моменту закрыт (`harness:done`), он
    переоткрывается: **родитель живёт, пока есть открытые саб-ишью**
    (1 уровень глубины). Лейбл `harness:done` снимается — иначе диспетчер
    будет считать задачу завершённой.

    Возвращает сводку:
      {"children": N, "open_children": M, "reopened": bool, "action": ...}
    action: "reopened" — родитель был закрыт и переоткрыт;
    "kept_open" — родитель уже открыт; "no_children" — детей нет;
    "closed_parent" — все дети закрыты, родитель закрыт ( reopen не нужен).
    """
    children = gh.list_sub_issues(repo, parent_number)
    open_children = sum(1 for child in children if _state(child) != "closed")
    summary: dict[str, Any] = {
        "children": len(children),
        "open_children": open_children,
        "reopened": False,
        "action": "kept_open",
    }
    if not children:
        summary["action"] = "no_children"
        return summary
    if open_children == 0:
        summary["action"] = "closed_parent"
        return summary
    parent = gh.get_issue(repo, parent_number)
    if _state(parent) == "closed":
        gh.reopen_issue(repo, parent_number)
        summary["reopened"] = True
        summary["action"] = "reopened"
    if done_label:
        try:
            gh.remove_label(repo, parent_number, done_label)
        except SubissueError:
            # лейбла может не быть — это не повод падать
            pass
    return summary


def sync_parent_closure(gh: GitHub, repo: str, parent_number: int) -> dict[str, Any]:
    """Синхронизировать закрытие родителя с состоянием его саб-ишью.

    Дети собираются через list_sub_issues; если дети есть и все закрыты,
    а родитель ещё открыт — родитель закрывается (close_issue). Уже
    закрытый родитель повторно не трогается. Возвращает сводку:

      {"children": N, "closed_children": M, "parent_closed": bool,
       "action": "closed" | "kept_open" | "no_children"}

    action: "closed" — родитель в итоге закрыт (закрыт сейчас или уже был
    закрыт ранее); "kept_open" — остались открытые дети, родитель остался
    открыт; "no_children" — детей нет, закрывать рано.
    """
    children = gh.list_sub_issues(repo, parent_number)
    closed_children = sum(1 for child in children if gh.get_issue_state(child) == "closed")
    summary: dict[str, Any] = {
        "children": len(children),
        "closed_children": closed_children,
        "parent_closed": False,
        "action": "kept_open",
    }
    if not children:
        summary["action"] = "no_children"
        return summary
    if not parent_is_finished(children):
        return summary
    parent = gh.get_issue(repo, parent_number)
    if _state(parent) != "closed":
        gh.close_issue(repo, parent_number)
        # Симметрия с ensure_parent_alive: закрытый родитель снова «done».
        try:
            gh.add_label(repo, parent_number, "harness:done")
        except SubissueError:
            pass
    summary["parent_closed"] = True
    summary["action"] = "closed"
    return summary
