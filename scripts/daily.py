#!/usr/bin/env python3
"""A3 groundwork: дневной дайджест автономного цикла harness.

Скрипт только собирает факты из GitHub и рендерит их в короткий
markdown-дайджест для оператора (никаких решений он не принимает):

- Очередь: открытые issue с меткой ``harness:backlog`` (количество + строка
  на issue «#N title», компактный рендер — до 5 строк);
- Активные: открытые issue с ``harness:task`` или ``harness:continue``
  (issue с обеими метками попадает в список один раз; до 5 строк);
- Провалы: открытые issue с ``harness:failed`` + провалы, закрытые в окне
  (до 5 строк + «…и ещё M»);
- Итоги дня: закрытые issue, закрытые с вчерашнего дня (счётчик + таблица);
- Последние прогоны: workflow runs target-репозитория (в рендере до 5);
- Тестирующий юзер: сводки вердиктов из дневника (счётчик + таблица);
- Стоимость (A3+): usage-артефакты свежих прогонов cost_repo (в проде
  work-репо) агрегируются scripts/usage.aggregate — цена/токены/вызовы;
  нет артефактов или доступа — честное «н/д», не ноль;
- Канареечный вопрос недели (A3+): новые задачи за 7 дней против закрытий
  за те же 7 дней — растёт ли очередь быстрее, чем закрывается харнес.

Компактный рендер (гигиена дневника, 2026-12-07): новые лимиты («максимум 5
+ «…и ещё M»») применяются только при отрисовке. Существующие пределы
сборки (titles/runs до 10) сохранены; у очереди отдельно хранится полный count,
поэтому «…и ещё M» согласовано с фактическим количеством.

Согласованность отчётов (P4.3): сборщики «Итогов дня» и «Тестирующего
юзера» отдают полные списки, а рендер показывает верхушку таблицы вместе со
счётчиком и «…и ещё M». Ни закрытая задача, ни провал, ни вердикт не теряются
по дороге, и счётчик никогда не расходится со списком.

Модуль самодостаточен: только stdlib (urllib), без scripts.common.

CLI::

    python scripts/daily.py --issue-repo o/core --target-repo o/sandbox \
        --comment-issue N [--cost-repo o/fah-work] [--out file.md]

Дайджест печатается в stdout, при ``--out`` дополнительно записывается в
файл, при ``--comment-issue`` публикуется комментарием в указанный issue
репозитория ``--issue-repo``.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import math
import os
import stat
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

# Стоимость считается тем же кодом, что и везде в харнесе (usage.aggregate:
# estimated_cost/estimated_cost_usd, unknown ≠ 0). Прямой запуск
# ``python scripts/daily.py`` кладёт scripts/ в sys.path, а не корень репо —
# поэтому fallback добавляет корень.
try:
    from scripts.usage import aggregate as usage_aggregate
except ImportError:  # pragma: no cover - зависит от точки входа
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts.usage import aggregate as usage_aggregate

_DEFAULT_PORTS = {"http": 80, "https": 443}

# Пределы чтения локальных YAML-файлов (fah.config.yml и targets/*.yml):
# реальные файлы — единицы КБ, 256 КиБ с большим запасом. Выровнено с
# scripts/module_manifest.MAX_MANIFEST_BYTES (256 КиБ для YAML-манифестов);
# файл больше лимита не читается целиком (fail-closed OSError до open/read).
MAX_CONFIG_BYTES = 256 * 1024
MAX_TARGET_MANIFEST_BYTES = 256 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_ARTIFACT_BYTES = 128 * 1024 * 1024
MAX_ERROR_BODY_BYTES = 64 * 1024
# O_NOFOLLOW закрывает гонку подмены файла симлинком после lstat-проверки.
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _read_regular_nofollow(path: Path, *, max_bytes: int) -> str:
    """Прочитать UTF-8 файл без следования симлинку и не больше max_bytes.

    fah.config.yml и targets/*.yml — файлы рабочего дерева (могут прийти из
    checkout/PR): симлинк или не обычный файл (каталог/FIFO/устройство)
    отклоняются до open/read (lstat + O_NOFOLLOW + fstat(S_ISREG), как в
    chronicle._read_regular_nofollow / publish/prepare._read_regular_nofollow).
    Превышение размера — OSError(errno.EFBIG) до чтения целиком; повторное
    чтение max_bytes+1 ловит гонку роста файла после fstat. Ошибки — OSError
    (errno), вызывающий маппит их в свою доменную ошибку.
    """
    lst = path.lstat()
    if stat.S_ISLNK(lst.st_mode):
        raise OSError(errno.ELOOP, f"{path.name} is a symlink")
    if not stat.S_ISREG(lst.st_mode):
        raise OSError(errno.EINVAL, f"{path.name} is not a regular file")
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"{path.name} is not a regular file")
        if st.st_size > max_bytes:
            raise OSError(
                errno.EFBIG,
                f"{path.name}: file too large "
                f"({st.st_size} bytes > {max_bytes}; fail-closed)",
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
        raise OSError(
            errno.EFBIG,
            f"{path.name}: file too large (> {max_bytes} bytes; fail-closed)",
        )
    return raw.decode("utf-8")


def _origin(url: str) -> tuple[str, str, object]:
    """(scheme, host, port) с нормализованными регистром и портом по умолчанию.

    Невалидный порт — уникальный sentinel: origin никогда не совпадёт.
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


class _CrossHostRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Редирект на другой origin (scheme+host+port) — без Authorization.

    Модуль документированно самодостаточен (только stdlib, без scripts.common),
    поэтому handler локальный. Bearer остаётся только при точном совпадении
    origin (rename репо на том же https), иначе 302/даунгрейд https->http
    уносит токен в открытый канал/на чужой хост.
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
_HTTP_OPENER = urllib.request.build_opener(_CrossHostRedirectHandler())

API_URL = "https://api.github.com"
USER_AGENT = "free-autonomy-harness"
API_VERSION = "2022-11-28"
ACCEPT = "application/vnd.github+json"
REQUEST_TIMEOUT = 30

BACKLOG_LABEL = "harness:backlog"
ACTIVE_LABELS = ("harness:task", "harness:continue")
FAILED_LABEL = "harness:failed"
BACKLOG_TITLES_LIMIT = 10
RUNS_LIMIT = 10
# P2.7: «Итоги дня» — закрытые issue за окно (сутки + запас на пропуск cron).
OUTCOMES_LOOKBACK_HOURS = 36
# Сколько строк таблицы «Итоги дня» показывает рендер. Сборщик отдаёт ВСЕ
# закрытые issue окна: иначе счётчик разошёлся бы со списком, а провал
# мог бы молча пропасть из дайджеста (согласованность отчётов, P4.3).
OUTCOMES_LIMIT = 10
OUTCOME_SUMMARY_LIMIT = 160
# Гигиена дневника (2026-12-07, владелец): дайджест должен читаться за 15
# секунд. Компактный рендер: максимум 5 строк на секцию очереди/активных/
# провалов (+ «…и ещё M») и 5 строк таблицы прогонов; новые лимиты — только
# в рендере, прежние пределы сборщиков не меняются.
COMPACT_LIMIT = 5
RUNS_RENDER_LIMIT = 5
# Маркер сводок тестирующего юзера в дневнике (A3).
TEST_USER_MARKER = "<!-- test-user:verdict -->"
# Сколько строк таблицы «Тестирующий юзер» показывает рендер; сборщик
# отдаёт все сводки дневника (иначе часть вердиктов терялась бы по пути).
TEST_USER_LIMIT = 10
# A-39: identity-карта owner/repos — в fah.config.yml; канонический
# загрузчик живёт в scripts/common.py, но этот модуль документированно
# самодостаточен (только stdlib, без scripts.common), поэтому здесь
# зеркальный мини-парсер того же блока + тот же хеш-пин карты
# (REPO_MAP_SHA256 в common.py; расхождение = fail-closed).
_REPO_MAP_SHA256 = (
    "4c3f6fc9ca0d09f0b64d98b0a8904f66f1bed7e7a11831d7bbfb400cf4c2a269"
)


def _canonical_repo(role: str, *, config_path: Path | None = None) -> str:
    cfg = (
        Path(config_path)
        if config_path is not None
        else Path(__file__).resolve().parents[1] / "fah.config.yml"
    )
    owner = ""
    repos: dict[str, str] = {}
    in_repos = False
    for raw in _read_regular_nofollow(
        cfg, max_bytes=MAX_CONFIG_BYTES
    ).splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not line.startswith((" ", "\t")):
            in_repos = line.strip() == "repos:"
            if line.startswith("owner:"):
                owner = line.split(":", 1)[1].strip().strip("\"'")
            continue
        if in_repos and ":" in line:
            key, _, val = line.partition(":")
            repos[key.strip()] = val.strip().strip("\"'")
    digest = hashlib.sha256(
        json.dumps(
            {"owner": owner, "repos": repos}, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()
    if not owner or role not in repos or digest != _REPO_MAP_SHA256:
        raise ValueError(f"daily: карта owner/repos в fah.config.yml не сходится с пином (role={role})")
    return f"{owner}/{repos[role]}"


# P4.2: внешний integrations-лист (роль connection в карте), куда
# daily шлёт repository_dispatch. Отдельный от core токен обязателен:
# core-scoped GH_TOKEN на внешнем репо отвечает 403.
INTEGRATIONS_DEFAULT_REPO = _canonical_repo("connection")
INTEGRATIONS_EVENT_TYPE = "harness-event"

# A/B-эксперименты (пары памяти) — issue с маркером `<!-- ab-pair:pairN -->`.
# Их ведёт A/B-батч (scripts/ab_batch.py), обычная очередь dispatch такие issue
# не берёт: парковка — harness:dry-run + harness:backlog (+ target:<alias>),
# и НИКОГДА harness:task/harness:continue. Живой баг 2026-12-11: daily
# продвигал A/B-ишью из backlog в task (как любую очередь) — #46/#47/#70
# получили harness:task, а #70 ещё и потерял harness:backlog.
AB_MARKER = "<!-- ab-pair:"
AB_PARK_LABEL = "harness:dry-run"
AB_BACKLOG_LABEL = "harness:backlog"
AB_QUEUE_LABELS = ("harness:task", "harness:continue")
AB_ACTIVE_LABEL = "harness:active"

# A3+: стоимость дня. LLM-прогоны харнеса живут в work-репо (run_agent пишет
# usage*.json, workflow кладёт их в артефакт); дайджест скачивает артефакты
# свежих прогонов и агрегирует цену scripts/usage.aggregate. Окно — то же,
# что у «Итогов дня» (сутки + запас на пропуск cron). Всё fail-soft: нет
# артефактов/доступа — в дайджесте честное «н/д», а не ноль.
COST_WINDOW_HOURS = OUTCOMES_LOOKBACK_HOURS
COST_RUNS_LIMIT = 5
# id прогона длиннее 20 цифр — уже не id, а мусор: f-string с таким int
# упирается в лимит цифр int→str (ValueError, Python 3.11+), а имя временной
# папки упирается в лимит длины файла (OSError с 4+ КБ цифр в тексте).
RUN_ID_MAX_DIGITS = 20
# Счётчики и ячейки таблиц: int больше 10**20 (или отрицательный счётчик) —
# уже не число отчёта. Огромный int нельзя ни отформатировать, ни
# сериализовать: str()/json.dumps упираются в лимит цифр int→str
# (ValueError на 10**5000), а float() — в OverflowError. Кап держит рендер
# и json.dumps(cost, allow_nan=False) безопасными для любых totals.
COUNT_MAX = 10 ** RUN_ID_MAX_DIGITS
USAGE_ARTIFACT_EXACT = ("harness-output",)
USAGE_ARTIFACT_CONTAINS = "usage"
ARTIFACT_DOWNLOAD_TIMEOUT = 120

# A3+: канареечный вопрос недели — не растёт ли число backlog-задач быстрее,
# чем закрываются. «Новые» — issue, созданные в окне и несущие любую служебную
# метку харнеса (созданный задачей intake ставит harness:backlog; уехавшая за
# неделю в done/failed остаётся с этими метками). «Закрытия» — закрытые за
# окно с harness:done/harness:failed (тот же сборщик, что у «Итогов дня»).
CANARY_WINDOW_DAYS = 7
CANARY_ADDITION_LABELS = (
    BACKLOG_LABEL,
    "harness:task",
    "harness:continue",
    AB_ACTIVE_LABEL,
    "harness:done",
    FAILED_LABEL,
)
CANARY_ITEMS_LIMIT = 5


class GitHubError(RuntimeError):
    """Ошибка GitHub API (статус и URL), безопасная для показа в логах."""


class GitHub:
    """Минимальный клиент GitHub REST API на stdlib urllib.

    Заголовки каждого запроса: Bearer-токен (если есть), Accept
    ``application/vnd.github+json``, User-Agent ``free-autonomy-harness``,
    ``X-GitHub-Api-Version: 2022-11-28``.
    """

    def __init__(self, token: str | None = None, api: str = API_URL) -> None:
        self.token = (
            token
            or os.environ.get("GH_TOKEN")
            or os.environ.get("GITHUB_TOKEN")
            or ""
        ).strip()
        self.api = api.rstrip("/")

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        data: Any = None,
        timeout: int = REQUEST_TIMEOUT,
        raw: bool = False,
    ) -> Any:
        """Один HTTP-запрос; вернуть разобранный JSON (None для пустого тела).

        ``raw=True`` — бинарный ответ (zip артефакта) как bytes, без
        json.loads и без «None для пустого тела».
        """
        url = path if path.startswith("http") else self.api + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {
            "Accept": ACCEPT,
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": API_VERSION,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body = None
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        limit = MAX_ARTIFACT_BYTES if raw else MAX_RESPONSE_BYTES
        try:
            with _HTTP_OPENER.open(request, timeout=timeout) as response:
                try:
                    payload = response.read(limit + 1)
                except TypeError:
                    payload = response.read()
        except urllib.error.HTTPError as exc:
            try:
                detail_bytes = exc.read(MAX_ERROR_BODY_BYTES)
            except TypeError:
                detail_bytes = exc.read()[:MAX_ERROR_BODY_BYTES]
            detail = detail_bytes.decode("utf-8", "replace")
            raise GitHubError(f"GitHub API {exc.code} for {url}: {detail[:500]}") from exc
        except urllib.error.URLError as exc:
            raise GitHubError(f"network error for {url}: {exc.reason}") from exc
        if len(payload) > limit:
            raise GitHubError(f"GitHub API response for {url} exceeded {limit} bytes")
        if raw:
            return payload
        if not payload:
            return None
        try:
            return json.loads(payload)
        except (ValueError, RecursionError) as exc:
            # ValueError: битый JSON и лимит 4300 цифр у int; RecursionError:
            # глубокая вложенность. Ответ API внешний.
            raise GitHubError(f"invalid JSON from {url}: {type(exc).__name__}") from exc

    # ------------------------------------------------------------------ issues
    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        """Одно issue: GET /repos/{repo}/issues/{number}."""
        return self._request("GET", f"/repos/{repo}/issues/{number}")

    def list_issues(
        self,
        repo: str,
        labels: list[str] | None = None,
        state: str = "open",
        since: str | None = None,
    ) -> list[dict[str, Any]]:
        """Список issue; метки передаются одной строкой через запятую.

        GitHub отдаёт issue, у которых есть ВСЕ перечисленные метки, поэтому
        разнородные группы (task/continue) запрашиваются по одной метке.
        Pull request'ы (тот же эндпоинт) отфильтровываются по ключу pull_request.
        ``since`` (ISO-время) — фильтр GitHub по ``updated_at``; используется
        для «Итогов дня» (P2.7), чтобы не тянуть всю историю закрытых issue.
        """
        params = {"state": state, "per_page": "100"}
        if labels:
            params["labels"] = ",".join(labels)
        if since:
            params["since"] = since
        raw = self._request("GET", f"/repos/{repo}/issues", params=params) or []
        return [item for item in raw if "pull_request" not in item]

    def comment(self, repo: str, number: int, body: str) -> dict[str, Any]:
        """Комментарий в issue: POST /repos/{repo}/issues/{number}/comments."""
        return self._request(
            "POST", f"/repos/{repo}/issues/{number}/comments", data={"body": body}
        )

    def issue_comments(self, repo: str, number: int, per_page: int = 100) -> list[dict[str, Any]]:
        """Комментарии issue: GET /repos/{repo}/issues/{number}/comments.

        Пагинация обязательна: дневник копит сотни записей (дайджесты, вердикты
        тест-юзера, отчёты), а раньше читалась только первая страница — самые
        свежие комментарии молча не попадали в дайджест («итоги дня» и вердикты
        показывали устаревшие данные). Потолок — 10 страниц (1000 комментариев).
        """
        out: list[dict[str, Any]] = []
        per_page = max(1, int(per_page))
        for page in range(1, 11):
            batch = self._request(
                "GET",
                f"/repos/{repo}/issues/{number}/comments",
                params={"per_page": str(per_page), "page": str(page)},
            ) or []
            if not isinstance(batch, list):
                break
            out.extend(item for item in batch if isinstance(item, dict))
            if len(batch) < per_page:
                break
        return out

    # ----------------------------------------------------------------- actions
    def list_workflow_runs(self, repo: str, per_page: int = 30) -> dict[str, Any]:
        """Последние прогоны Actions: GET /repos/{repo}/actions/runs."""
        return self._request(
            "GET",
            f"/repos/{repo}/actions/runs",
            params={"per_page": str(int(per_page))},
        ) or {}

    def dispatch_event(self, repo: str, payload: dict[str, Any]) -> None:
        """repository_dispatch: POST /repos/{repo}/dispatches (204, пустое тело).

        Успех — без исключения; 403/404 и сетевые ошибки поднимаются как
        GitHubError (вызывающий код гасит их fail-soft).
        """
        return self._request("POST", f"/repos/{repo}/dispatches", data=payload)

    # ------------------------------------------------------------- артефакты
    def list_run_artifacts(self, repo: str, run_id: int | str) -> list[dict[str, Any]]:
        """Артефакты прогона: GET /repos/{repo}/actions/runs/{id}/artifacts."""
        payload = self._request(
            "GET",
            f"/repos/{repo}/actions/runs/{int(run_id)}/artifacts",
            params={"per_page": "100"},
        ) or {}
        return [
            item
            for item in (payload.get("artifacts") or [])
            if isinstance(item, dict)
        ]

    def download_artifact(self, repo: str, artifact_id: int, dest: Path) -> Path:
        """Скачать zip артефакта в ``dest`` (бинарный ответ, не JSON)."""
        payload = self._request(
            "GET",
            f"/repos/{repo}/actions/artifacts/{int(artifact_id)}/zip",
            timeout=ARTIFACT_DOWNLOAD_TIMEOUT,
            raw=True,
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
        return dest


# Ключи полей в сводке тест-юзера (русские подписи -> технические ключи).
TEST_USER_FIELDS = {
    "Проект": "project",
    "Вердикт": "verdict",
    "Дата": "date",
    "Расхождений": "mismatches",
    "Новых задач": "tasks",
    "Живой URL": "live_url",
    "Ишью": "issue_url",
}


def parse_test_user_fields(body: str) -> dict[str, str]:
    """Разобрать сводку тест-юзера в словарь полей.

    Формат (пишет `work/scripts/test_user.py`):

        <!-- test-user:verdict -->
        - Проект: sandbox
        - Вердикт: done ✅
        - Расхождений: 0

    Неизвестные подписи игнорируются, числа-«слова» остаются строками —
    парсер не должен падать из-за формата.
    """
    fields: dict[str, str] = {}
    for line in body.splitlines():
        text = line.strip()
        if not text.startswith("-"):
            continue
        text = text.lstrip("-").strip()
        if ":" not in text:
            continue
        label, value = text.split(":", 1)
        key = TEST_USER_FIELDS.get(label.strip())
        if key:
            fields[key] = value.strip()
    return fields


def collect_test_user_verdicts(
    gh: GitHub,
    issue_repo: str,
    diary_issue: int | None,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Последние вердикты тестирующего юзера из дневника.

    Тест-юзер пишет в дневник короткую сводку с маркером
    `<!-- test-user:verdict -->` — отсюда дневной дайджест знает, что
    произошло с живыми проектами (A3: интеграция test-user в diary).

    По умолчанию возвращаются ВСЕ сводки: обрезка — дело рендера
    (``TEST_USER_LIMIT``), иначе часть вердиктов терялась бы по пути, а
    счётчик в дайджесте разошёлся бы с хроникой дня. ``limit`` оставлен для
    вызывающих, которым нужен короткий срез.
    """
    if not diary_issue:
        return []
    try:
        comments = gh.issue_comments(issue_repo, int(diary_issue))
    except GitHubError:
        return []
    out: list[dict[str, Any]] = []
    for comment in reversed(comments):
        body = str(comment.get("body") or "")
        if TEST_USER_MARKER not in body:
            continue
        fields = parse_test_user_fields(body)
        out.append({
            "at": str(comment.get("created_at") or ""),
            "url": str(comment.get("html_url") or ""),
            "summary": ", ".join(
                f"{key}={value}" for key, value in fields.items() if value
            ),
            **fields,
        })
        if limit is not None and len(out) >= limit:
            break
    return out


def _summary_from_body(body: str, status: str = "") -> str:
    """Одна строка «что сделано / что упало» из финального комментария.

    Смысл зависит от статуса, иначе легко взять чужой старый комментарий:

    - ``done`` — только P2.6-блок merge-пути («- Задача: …»); иначе пусто
      (рендер покажет заголовок issue); старые технические шапки
      («PR: #12», «Состояние: …», «Ветка: …») сутью не считаются;
    - ``failed`` — текст ошибки из «## Harness: ошибка» (первая строка
      code-блока); иначе пусто по той же причине.
    """
    if status == "done":
        for line in body.splitlines():
            text = line.strip()
            if text.startswith("- Задача:"):
                return text[len("- Задача:"):].strip()
        return ""

    if status == "failed" and "## Harness: ошибка" in body:
        in_code = False
        for line in body.splitlines():
            text = line.strip()
            if text.startswith("```"):
                if in_code:
                    break
                in_code = True
                continue
            if in_code and text:
                return text
    return ""


def _truncate(text: str, limit: int = OUTCOME_SUMMARY_LIMIT) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _outcome_summary(
    gh: GitHub, issue_repo: str, number: int, status: str = ""
) -> str:
    """Сводка закрытого issue; ошибка API не ломает весь дайджест."""
    try:
        comments = gh.issue_comments(issue_repo, int(number))
    except GitHubError:
        return ""
    for comment in reversed(comments):
        summary = _summary_from_body(str(comment.get("body") or ""), status)
        if summary:
            return _truncate(summary)
    return ""


def collect_outcomes(
    gh: GitHub,
    issue_repo: str,
    *,
    since: datetime | None = None,
    summary_limit: int = OUTCOMES_LIMIT,
) -> list[dict[str, Any]]:
    """«Итоги дня»: issue, закрытые за окно, с метками done/failed.

    Окно — ``OUTCOMES_LOOKBACK_HOURS`` (сутки + запас, чтобы пропуск cron не
    терял записи). GitHub фильтрует по ``updated_at`` (``since``), поэтому
    после ответа дополнительно сверяем ``closed_at``. При обеих метках
    приоритет у ``done``. Ошибка API по одной метке не роняет дайджест.

    Возвращаются ВСЕ закрытые issue окна — без тихой обрезки. Обрезка до
    ``OUTCOMES_LIMIT`` делается при отрисовке (и видна в ней: «…и ещё M»):
    иначе счётчик «Всего закрыто» разошёлся бы со списком, а закрытый
    провал мог бы вообще исчезнуть из дайджеста (согласованность, P4.3).
    ``summary_limit`` ограничивает только обогащение сутью («что сделано»):
    это один вызов API на issue.
    """
    since_dt = since or (
        datetime.now(timezone.utc) - timedelta(hours=OUTCOMES_LOOKBACK_HOURS)
    )
    since_iso = since_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    found: dict[int, dict[str, Any]] = {}
    for label, status in (("harness:done", "done"), ("harness:failed", "failed")):
        try:
            issues = gh.list_issues(
                issue_repo, labels=[label], state="closed", since=since_iso
            )
        except GitHubError:
            continue
        for issue in issues or []:
            number = int(issue.get("number") or 0)
            if not number:
                continue
            closed_at = str(issue.get("closed_at") or "")
            if closed_at and closed_at < since_iso:
                continue
            previous = found.get(number)
            if previous and previous.get("status") == "done" and status == "failed":
                continue
            found[number] = {
                "number": number,
                "status": status,
                "title": _title(issue),
                "url": str(issue.get("html_url") or ""),
                "closed_at": closed_at,
            }
    ordered = sorted(
        found.values(), key=lambda item: str(item.get("closed_at") or ""), reverse=True
    )
    for item in ordered[:summary_limit]:
        item["summary"] = _outcome_summary(
            gh, issue_repo, int(item["number"]), str(item.get("status") or "")
        )
    return ordered


def _safe_text(value: Any) -> str:
    """Строка без исключений: None → "", огромный int/мусор → «…».

    ``str(10**5000)`` упирается в лимит цифр int→str (ValueError), а
    ``str([10**5000])`` падает так же внутри контейнера. Метаданные из
    API и аргументы harness-event не должны из-за этого ронять цикл.
    """
    if value is None:
        return ""
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and abs(value) > COUNT_MAX
    ):
        return "…"
    try:
        return str(value)
    except (TypeError, ValueError):
        return "…"


def pick_usage_artifact(artifacts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Артефакт с usage-файлами прогона или None.

    Work-прогоны кладут usage*.json в артефакт ``harness-output`` (то же имя
    читает A/B-батч); запасной вариант — любой непросроченный артефакт,
    в чьём имени есть ``usage``. Иначе None: прогон без артефакта — не
    ошибка, а «стоимости за этот прогон нет».
    """
    alive = [
        artifact
        for artifact in artifacts or []
        if isinstance(artifact, dict) and not artifact.get("expired")
    ]
    for artifact in alive:
        if _safe_text(artifact.get("name")) in USAGE_ARTIFACT_EXACT:
            return artifact
    for artifact in alive:
        if USAGE_ARTIFACT_CONTAINS in _safe_text(artifact.get("name")).lower():
            return artifact
    return None


def _run_number(value: Any) -> int | None:
    """id прогона как целое или None (fail-soft, без усечения).

    Принимаются только ``int`` (не ``bool``) и строки из ASCII-цифр:
    ``1.5`` не превращается в ``1``, ``[1]``/``{...}``/``"abc"``/суррогат
    не бросают исключение, а пропускают прогон. Длиннее
    ``RUN_ID_MAX_DIGITS`` цифр — не id: такой int нельзя безопасно
    превратить в строку/имя папки, поэтому прогон пропускается.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 < value < 10 ** RUN_ID_MAX_DIGITS else None
    if isinstance(value, str):
        digits = value.strip()
        if digits and digits.isascii() and digits.isdigit():
            if len(digits) > RUN_ID_MAX_DIGITS:
                return None
            try:
                number = int(digits)
            except ValueError:  # лимит длины int()-строки (Python 3.11+)
                return None
            # "0"/"00" — не id прогона: тот же контракт, что у int-ветки.
            return number if number > 0 else None
    return None


def _count(value: Any) -> int:
    """Счётчик как int; ``nan``/``inf``/мусор/минус → 0, кап ``COUNT_MAX``.

    ``int(nan)``/``int(inf)`` бросают ValueError/OverflowError, а totals
    приходят из разобранных usage-файлов: подменённые значения не должны
    ронять дайджест. Огромный int (10**5000) не форматируется и не
    сериализуется в JSON, поэтому кап; отрицательный счётчик бессмысленен.
    Конечные float усекаются как ``int()``, bool → 0/1.

    Строки сначала парсятся как int: float теряет точность на длинных
    decimal-строках (``"12345678901234567890"`` → ...7168), а ``int()``
    точен. Дробные/экспоненциальные строки идут через float, как раньше.

    Граница int-лимита (Python 3.11+) рваная, и это осознанно принято:
    ``"9" * 4300`` ещё парсится как int → кап ``COUNT_MAX``, а
    ``"9" * 4301`` уже ValueError → float inf → 0. Оба значения — мусор,
    а не счётчик, поэтому согласованный кап на границе не гарантируется.
    """
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        try:
            number = int(value.strip())
        except ValueError:
            try:
                number = float(value)
            except (ValueError, OverflowError):
                return 0
            if not math.isfinite(number):
                return 0
            number = int(number)
    else:
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return 0
        if not math.isfinite(number):
            return 0
        number = int(number)
    if number < 0:
        return 0
    return number if number <= COUNT_MAX else COUNT_MAX


def _finite_cost(value: Any) -> float | None:
    """Цена как конечное неотрицательное число; ``inf``/``nan``/минус → None.

    Отрицательная цена — не «известный итог», а мусор: показывать её как
    $ -1.0000 нельзя, честнее unknown.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (math.isfinite(result) and result >= 0):
        return None
    # -0.0 проходит >= 0, но рендерится как «-0.0000»: канонизируем в 0.0.
    return 0.0 if result == 0 else result


def collect_cost(
    gh: Any,
    repo: str,
    *,
    now: datetime | None = None,
    runs: list[dict[str, Any]] | None = None,
    window_hours: int = COST_WINDOW_HOURS,
    max_runs: int = COST_RUNS_LIMIT,
) -> dict[str, Any]:
    """Стоимость LLM-прогонов из usage-артефактов (A3+, fail-soft).

    Источник — ``usage*.json`` внутри артефактов прогонов ``repo`` (в
    проде это work-репо: там живёт run_agent с ценами estimated_cost_usd).
    Прогоны старше окна (``window_hours``, как у «Итогов дня») не
    сканируются; идущие прогоны (нет conclusion) пропускаются — артефакта
    у них ещё нет. На каждый сканируемый прогон — не больше двух вызовов
    API (список артефактов + скачивание), сверху кап ``max_runs``.

    Ошибки API/скачивания не роняют дайджест: они попадают в ``errors``,
    а статус остаётся честным (``error``/``no-data``), без нуля вместо
    неизвестной цены (согласовано с cost-отчётами: unknown ≠ 0).
    """
    now = now or datetime.now(timezone.utc)
    window_start = now - timedelta(hours=int(window_hours))
    since_iso = window_start.strftime("%Y-%m-%dT%H:%M:%SZ")

    def _result(**extra: Any) -> dict[str, Any]:
        base = {
            "status": "no-data",
            "repo": repo,
            "window_hours": int(window_hours),
            "since": since_iso,
            "runs_in_window": 0,
            "runs_scanned": 0,
            "api_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "estimated_cost_usd": None,
            "cost_unknown_count": 0,
            "sum_overflow": False,
            "rows": [],
            "errors": [],
            "detail": "",
        }
        base.update(extra)
        return base

    if not str(repo or "").strip():
        return _result(status="off", detail="источник стоимости не задан")

    if runs is None:
        try:
            payload = gh.list_workflow_runs(repo, per_page=30) or {}
        except GitHubError as exc:
            return _result(status="error", detail=f"прогоны не прочитаны: {exc}")
        runs = (payload.get("workflow_runs") if isinstance(payload, dict) else None) or []

    candidates: list[dict[str, Any]] = []
    for run in runs or []:
        if not isinstance(run, dict) or not run.get("id"):
            continue
        created_at = _safe_text(run.get("created_at"))
        if created_at and created_at < since_iso:
            continue
        if not (run.get("conclusion") or run.get("status")):
            continue
        candidates.append(run)
    candidates.sort(key=lambda run: _safe_text(run.get("created_at")), reverse=True)
    window_total = len(candidates)
    # Прогоны с невалидным id в цикле пропускаются: не считаем их сканированными.
    candidates = [
        run for run in candidates if _run_number(run.get("id")) is not None
    ][: max(0, int(max_runs))]

    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    api_calls = input_tokens = output_tokens = 0
    cost_sum = 0.0
    cost_known = cost_unknown = 0
    for run in candidates:
        run_id = _run_number(run.get("id"))
        if run_id is None:
            continue
        try:
            artifacts = gh.list_run_artifacts(repo, run_id)
        except GitHubError as exc:
            errors.append(f"run {run_id}: {exc}")
            continue
        artifact = pick_usage_artifact(artifacts or [])
        if artifact is None:
            continue
        artifact_id = _run_number(artifact.get("id"))
        if artifact_id is None:
            errors.append(f"run {run_id}: у usage-артефакта нет валидного id")
            continue
        try:
            with tempfile.TemporaryDirectory(prefix=f"cost-{run_id}-") as tmp:
                zip_path = Path(tmp) / f"artifact-{run_id}.zip"
                gh.download_artifact(repo, artifact_id, zip_path)
                out_dir = Path(tmp) / "usage"
                with zipfile.ZipFile(zip_path) as archive:
                    archive.extractall(out_dir)
                report = usage_aggregate(out_dir)
        except (
            GitHubError, zipfile.BadZipFile, OSError, OverflowError, ValueError,
            TypeError, zlib.error, RuntimeError,
        ) as exc:
            # OverflowError/ValueError — от usage-файлов с гигантскими
            # числами: float(huge) в _int_field и json.loads литерала
            # длиннее int→str лимита; zlib.error/RuntimeError — битый или
            # зашифрованный член zip-архива. Прогон пропускается, дайджест живёт.
            errors.append(f"run {run_id}: {exc}")
            continue
        totals = report.get("totals") or {}
        run_calls = _count(totals.get("api_calls"))
        run_in = _count(totals.get("input_tokens"))
        run_out = _count(totals.get("output_tokens"))
        # aggregate подставляет 0.0, когда цены в usage-файлах нет (тот же
        # приём, что в ab_batch.usage_cost_usd): прогон «с известной ценой»
        # только если в его отчёте есть хоть один usage-файл с ценой.
        run_known = any(
            isinstance(item, dict) and item.get("estimated_cost_usd") is not None
            for item in (report.get("rows") or [])
        )
        run_cost = _finite_cost(totals.get("estimated_cost_usd")) if run_known else None
        unknown = _count(totals.get("cost_unknown_count"))
        rows.append({
            "run_id": run_id,
            "name": _safe_text(run.get("name")),
            "created_at": _safe_text(run.get("created_at")),
            "api_calls": run_calls,
            "input_tokens": run_in,
            "output_tokens": run_out,
            "estimated_cost_usd": run_cost,
            "cost_unknown_count": unknown,
        })
        api_calls += run_calls
        input_tokens += run_in
        output_tokens += run_out
        if run_known and run_cost is not None:
            if unknown:
                # Часть usage-файлов прогона без цены: сумма — нижняя граница.
                cost_unknown += unknown
            cost_sum += float(run_cost)
            cost_known += 1
        else:
            # Нет цены или итог не конечен (None/inf/nan): не включаем.
            cost_unknown += 1

    status = "ok" if rows else "no-data"
    if errors and not rows:
        status = "error"
    # Сумма конечных цен сама может переполниться (1e308 + 1e308 = inf):
    # не показываем «$inf» как известный итог. Переполнение считается
    # «неизвестным», иначе рендер скажет «цены отсутствуют», хотя они есть.
    sum_overflow = bool(cost_known) and not math.isfinite(cost_sum)
    if sum_overflow:
        cost_unknown += 1
    total: float | None = None
    if cost_known and not sum_overflow:
        total = round(cost_sum, 6)
    detail = ""
    if status == "no-data" and not errors:
        detail = "в окне нет usage-артефактов"
    return _result(
        status=status,
        runs_in_window=window_total,
        runs_scanned=len(candidates),
        api_calls=api_calls,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        estimated_cost_usd=total,
        cost_unknown_count=cost_unknown,
        sum_overflow=sum_overflow,
        rows=rows,
        errors=errors,
        detail=detail,
    )


def collect_backlog_canary(
    gh: Any,
    issue_repo: str,
    *,
    now: datetime | None = None,
    days: int = CANARY_WINDOW_DAYS,
    backlog_count: int = 0,
) -> dict[str, Any]:
    """Канареечный вопрос недели (A3+): новые задачи vs закрытия.

    Вопрос владельца: «не растёт ли число backlog-задач быстрее, чем
    закрываются». Считается за окно ``days`` дней:

    - ``additions`` — issue, созданные в окне и несущие служебную метку
      харнеса (intake ставит harness:backlog при создании; успевшая за
      неделю доехать до done/failed остаётся с этими метками). Список
      ``CANARY_ADDITION_LABELS`` запрашивается по одной метке с
      ``since`` (updated_at), лишние кандидаты отбрасываются по
      ``created_at`` — так не нужны per-issue запросы событий;
    - ``closed`` — закрытые в окне с harness:done/harness:failed
      (``collect_outcomes`` с недельным окном и без обогащения сутью).

    ``growing`` — прямое сравнение потоков: additions > closed значит,
    новые backlog-задачи появляются быстрее, чем закрываются. Ошибки API
    не роняют дайджест — статус ``error`` с причиной, без «всё ок».
    """
    now = now or datetime.now(timezone.utc)
    window_start = now - timedelta(days=int(days))
    since_iso = window_start.strftime("%Y-%m-%dT%H:%M:%SZ")

    def _result(**extra: Any) -> dict[str, Any]:
        base = {
            "status": "ok",
            "window_days": int(days),
            "since": since_iso[:10],
            "additions": 0,
            "additions_items": [],
            "closed": 0,
            "closed_done": 0,
            "closed_failed": 0,
            "backlog_now": int(backlog_count or 0),
            "growing": False,
            "error": "",
        }
        base.update(extra)
        return base

    additions: dict[int, dict[str, Any]] = {}
    for label in CANARY_ADDITION_LABELS:
        try:
            issues = gh.list_issues(issue_repo, labels=[label], state="all", since=since_iso)
        except GitHubError as exc:
            return _result(status="error", error=f"{label}: {exc}")
        for issue in issues or []:
            number = int(issue.get("number") or 0)
            created_at = str(issue.get("created_at") or "")
            if not number or not created_at or created_at < since_iso:
                continue
            additions[number] = {
                "number": number,
                "title": _title(issue),
                "created_at": created_at,
            }

    try:
        outcomes = collect_outcomes(gh, issue_repo, since=window_start, summary_limit=0)
    except GitHubError as exc:
        return _result(status="error", error=f"outcomes: {exc}")

    ordered = sorted(
        additions.values(), key=lambda item: str(item.get("created_at") or ""), reverse=True
    )
    closed_done = sum(1 for item in outcomes if item.get("status") == "done")
    closed_failed = sum(1 for item in outcomes if item.get("status") == "failed")
    return _result(
        additions=len(additions),
        additions_items=ordered[:CANARY_ITEMS_LIMIT],
        closed=len(outcomes),
        closed_done=closed_done,
        closed_failed=closed_failed,
        growing=len(additions) > len(outcomes),
    )


def _project_entry(
    alias: str, project: dict[str, Any], run: dict[str, Any] | None
) -> dict[str, Any]:
    if run:
        status = str(run.get("conclusion") or run.get("status") or "—")
        last_run = f"{run.get('name')} #{run.get('id')}"
    else:
        status = "нет прогонов"
        last_run = ""
    return {
        "alias": alias,
        "live_url": str(project.get("live_url") or ""),
        "last_run": last_run,
        "status": status,
    }


def collect_project_status(
    projects: list[dict[str, Any]] | None,
    sources: list[dict[str, Any]],
    runs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Статус живых проектов: alias, live URL, последний прогон, conclusion.

    ``runs`` — уже слитые прогоны (свежие сверху, без обрезки до RUNS_LIMIT),
    поэтому у каждого проекта берётся именно его последний прогон. Если
    манифесты не переданы — список строится из ``run_sources``.
    """
    latest: dict[str, dict[str, Any]] = {}
    for run in runs:
        alias = str(run.get("project") or "")
        if alias and alias not in latest:
            latest[alias] = run

    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for project in projects or []:
        alias = str(project.get("alias") or project.get("repo") or "").strip()
        if not alias or alias in seen:
            continue
        seen.add(alias)
        entries.append(_project_entry(alias, project, latest.get(alias)))
    if projects:
        return entries

    for source in sources:
        alias = str(source.get("alias") or "").strip()
        if not alias or alias in seen:
            continue
        seen.add(alias)
        entries.append(_project_entry(alias, source, latest.get(alias)))
    return entries


def _title(issue: dict[str, Any]) -> str:
    """Безопасно достать заголовок issue (API может вернуть null)."""
    return str(issue.get("title") or "")


# ---------------------------------------------------------------- A/B-пары
def is_ab_experiment(issue: dict[str, Any]) -> bool:
    """A/B-пара памяти: маркер `<!-- ab-pair:... -->` в теле issue."""
    return AB_MARKER in str(issue.get("body") or "")


def issue_label_names(issue: dict[str, Any]) -> set[str]:
    """Имена меток issue (битые записи игнорируются)."""
    return {
        str(item.get("name") or "")
        for item in (issue.get("labels") or [])
        if isinstance(item, dict)
    }


def pick_backlog_candidate(issues: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Самый старый issue backlog, который можно продвинуть в очередь.

    Исключены:
    - A/B-эксперименты (маркер `<!-- ab-pair:pairN -->` в body): у них
      harness:dry-run, обычный dispatch их всё равно пропустит, а метка
      harness:task сломала бы инвариант A/B-issue (создаётся без task —
      scripts/ab_batch.py, --create-issues);
    - любые issue с harness:dry-run (парковка: PR ждёт решения оператора) —
      dispatch их пропускает по dry-run, а promotion снял бы harness:backlog;
    - PR.

    Проверка по метке не зависит от наличия body в ответе списка: issue,
    пришедшая только из GraphQL-ветки list_issues, раньше теряла body — и
    пара (#70, 2026-12-12) попадала в обычную очередь.
    """
    candidates = [
        issue
        for issue in issues
        if "pull_request" not in issue
        and not is_ab_experiment(issue)
        and AB_PARK_LABEL not in issue_label_names(issue)
    ]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda issue: (
            str(issue.get("created_at") or ""),
            int(issue.get("number") or 0),
        ),
    )


def ab_label_plan(issue: dict[str, Any]) -> dict[str, list[str]]:
    """Метки A/B-issue, которые надо добавить/снять (инвариант пары).

    Паркованная пара: harness:dry-run + harness:backlog (+ target:<alias>),
    и НИКОГДА harness:task/harness:continue — иначе обычная очередь подхватит
    пару и сломает A/B-эксперимент. Идёт работа (harness:active) — не трогаем;
    issue без harness:dry-run (``core / resume`` вернул пару в очередь) — тоже.
    """
    labels = issue_label_names(issue)
    if AB_PARK_LABEL not in labels or AB_ACTIVE_LABEL in labels:
        return {"add": [], "remove": []}
    add = [] if AB_BACKLOG_LABEL in labels else [AB_BACKLOG_LABEL]
    remove = [name for name in AB_QUEUE_LABELS if name in labels]
    return {"add": add, "remove": remove}


def collect_digest(
    gh: GitHub,
    issue_repo: str,
    target_repo: str,
    diary_issue: int | None = None,
    run_sources: list[dict[str, Any]] | None = None,
    projects: list[dict[str, Any]] | None = None,
    *,
    cost_repo: str = "",
    cost_client: GitHub | None = None,
) -> dict[str, Any]:
    """Собрать факты для дневного дайджеста (без интерпретации).

    Возвращает словарь вида::

        {
            "issue_repo": "o/core",
            "target_repo": "o/sandbox",
            "backlog": {"count": 3, "titles": ["...", ...],   # titles/items: до 10
                        "items": [{"number": 7, "title": "..."}]},
            "active": ["задача A", "продолжение B"],  # task/continue, без дублей
            "active_issues": [{"number": 4, "title": "задача A"}],
            "failed": ["упавшая C"],
            "failed_issues": [{"number": 5, "title": "упавшая C"}],
            "failed_closed_issues": [{"number": 6, "title": "упавшая D (закрыт)"}],
            "runs": [{"id": ..., "name": ..., "status": ...,
                      "conclusion": ..., "created_at": ...,
                      "project": "sandbox"}, ...],  # до 10
            "outcomes": [{"number": ..., "status": "done|failed",
                          "title": ..., "summary": ..., "closed_at": ...}, ...],
            "projects": [{"alias": ..., "live_url": ..., "last_run": ...,
                          "status": ...}, ...],
            "test_user": [{"project": ..., "verdict": ..., ...}, ...],
            "cost": {"status": "ok|no-data|error|off", "rows": [...],
                     "estimated_cost_usd": float | None, ...},   # A3+
            "canary": {"additions": int, "closed": int, "growing": bool,
                       ...},                                     # A3+
        }

    Активные запрашиваются двумя вызовами (по одной метке) и схлопываются
    по номеру issue: иначе issue с метками task+continue дублировалось бы
    в списке. `run_sources` — список ``{"alias": ..., "repo": ...}`` живых
    проектов: прогоны сливаются со всех репозиториев, сортируются по времени
    (свежие сверху) и обрезаются до RUNS_LIMIT. Живой баг мульти-target:
    раньше брали только первый проект из `targets/*.yml` — с появлением
    второй песочницы (`lab`) прогоны sandbox пропадали из дайджеста.
    Без `run_sources` используется один `target_repo` (совместимость,
    project = короткое имя репо). `diary_issue` — issue-дневник со сводками
    тестирующего юзера (A3); отсутствие дневника не ломает дайджест.
    """
    backlog_issues = gh.list_issues(issue_repo, labels=[BACKLOG_LABEL], state="open")
    active_issues: dict[int, str] = {}
    for label in ACTIVE_LABELS:
        for issue in gh.list_issues(issue_repo, labels=[label], state="open"):
            number = int(issue.get("number") or 0)
            if number and number not in active_issues:
                active_issues[number] = _title(issue)
    failed_issues = gh.list_issues(issue_repo, labels=[FAILED_LABEL], state="open")
    # Компактный рендер печатает «#N title»: номера идут рядом с заголовками
    # (titles сохранены для обратной совместимости).
    backlog_items = [
        {"number": int(issue.get("number") or 0), "title": _title(issue)}
        for issue in backlog_issues[:BACKLOG_TITLES_LIMIT]
    ]
    sources = run_sources if run_sources else [
        {"alias": str(target_repo).rsplit("/", 1)[-1], "repo": target_repo},
    ]
    merged_runs: list[dict[str, Any]] = []
    seen_run_ids: set[Any] = set()
    for source in sources:
        alias = str(source.get("alias") or "").strip()
        repo = str(source.get("repo") or "").strip()
        if not repo:
            continue
        payload = gh.list_workflow_runs(repo)
        for run in (payload or {}).get("workflow_runs") or []:
            run_id = run.get("id")
            if run_id in seen_run_ids:
                continue
            seen_run_ids.add(run_id)
            merged_runs.append(
                {
                    "id": run_id,
                    "name": run.get("name"),
                    "status": run.get("status"),
                    "conclusion": run.get("conclusion"),
                    "created_at": run.get("created_at"),
                    "project": alias or repo,
                }
            )
    merged_runs.sort(
        key=lambda run: str(run.get("created_at") or ""), reverse=True
    )
    runs = merged_runs[:RUNS_LIMIT]
    test_user = collect_test_user_verdicts(gh, issue_repo, diary_issue)
    outcomes = collect_outcomes(gh, issue_repo)
    # Провалы, закрытые в окне, — тоже провалы: без них закрытый провал мог
    # бы не попасть в дайджест вовсе (согласованность отчётов, P4.3).
    failed_closed_items = [
        {
            "number": int(item.get("number") or 0),
            "title": f"{_title(item).strip()} (закрыт)".strip(),
        }
        for item in outcomes
        if item.get("status") == "failed"
    ]
    project_status = collect_project_status(projects, sources, merged_runs)
    # A3+: стоимость дня — из usage-артефактов прогонов cost_repo (в проде
    # work-репо; токен может быть отдельным — cost_client). Пустой cost_repo
    # означает «источник не задан»: секция честно покажет «н/д».
    cost = collect_cost(cost_client or gh, cost_repo)
    # A3+: канареечный вопрос недели — новые задачи vs закрытия.
    canary = collect_backlog_canary(
        gh, issue_repo, backlog_count=len(backlog_issues)
    )
    return {
        "issue_repo": issue_repo,
        "target_repo": target_repo,
        "backlog": {
            "count": len(backlog_issues),
            "titles": [item["title"] for item in backlog_items],
            "items": backlog_items,
        },
        "active": list(active_issues.values()),
        "active_issues": [
            {"number": number, "title": title}
            for number, title in active_issues.items()
        ],
        "failed": [_title(issue) for issue in failed_issues],
        "failed_issues": [
            {"number": int(issue.get("number") or 0), "title": _title(issue)}
            for issue in failed_issues
        ],
        "failed_closed_issues": failed_closed_items,
        "runs": runs,
        "outcomes": outcomes,
        "projects": project_status,
        "test_user": test_user,
        "cost": cost,
        "canary": canary,
    }


def _cell(value: Any) -> str:
    """Значение ячейки markdown-таблицы: None/пустое → «—», '|' экранируем.

    Огромный int не превращается в строку: int→str упирается в лимит цифр
    (ValueError на 10**5000). |value| > ``COUNT_MAX`` рендерится как «…».
    """
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and abs(value) > COUNT_MAX
    ):
        value = "…"
    if isinstance(value, float) and not math.isfinite(value):
        value = "…"
    try:
        text = "" if value is None else str(value).strip()
    except ValueError:  # int→str лимит внутри контейнера, например [10**5000]
        text = "…"
    text = text.replace("|", "\\|")
    return text or "—"


def _issue_lines(
    items: list[Any], *, limit: int = COMPACT_LIMIT, total: int | None = None
) -> list[str]:
    """Компактные строки «#N title»: максимум limit + «…и ещё M».

    items — словари {number, title}; простые строки (старые ручные данные)
    рендерятся как есть. total — полное количество записей (у очереди это
    count, который больше обрезанного списка): «ещё» считается от него,
    иначе скрытых строк никто бы не увидел.
    """
    total = len(items) if total is None else _count(total)
    shown = list(items)[:limit]
    lines: list[str] = []
    for item in shown:
        if isinstance(item, dict):
            number = _count(item.get("number"))
            title = _cell(item.get("title")) if item.get("title") else ""
            lines.append(f"- #{number} {title}".rstrip() if number else f"- {title}".rstrip())
        else:
            # Мусорный элемент (огромный int, список, ...) не должен ронять
            # рендер: _cell отдаёт «…»/строку вместо исключения.
            lines.append(f"- {_cell(item)}")
    more = total - len(shown)
    if more > 0:
        lines.append(f"- …и ещё {more}")
    return lines


def _recent_outcomes(outcomes: list[dict[str, Any]], *, date_iso: str) -> list[dict[str, Any]]:
    """«Итоги дня» — только issue, закрытые с вчерашнего дня (включительно).

    Сборщик тянет окно 36 ч (запас на пропуск cron), поэтому без фильтра в
    дайджест утренним прогоном попадала бы позавчерашняя дата. Записи без
    closed_at не фильтруются (сборщик их не отдаёт — не наказываем за редкий
    сбой API). Не-dict элементы пропускаются, не-строковый closed_at считается
    отсутствующим: мусор в списке не должен ронять рендер.
    """
    items = (
        [item for item in outcomes if isinstance(item, dict)]
        if isinstance(outcomes, (list, tuple))
        else []
    )
    try:
        today = date.fromisoformat(str(date_iso)[:10])
    except ValueError:
        return items
    min_closed = (today - timedelta(days=1)).isoformat()

    def _closed(item: dict[str, Any]) -> str:
        value = item.get("closed_at")
        return value[:10] if isinstance(value, str) else ""

    return [
        item for item in items
        if not _closed(item) or _closed(item) >= min_closed
    ]


def _usd(value: float) -> str:
    """Цена для таблицы: 4 знака, огромные суммы — экспонентой; мусор → «н/д».

    ``f"{1e300:.4f}"`` разворачивается в 300+ цифр: при ``|value| >= 1e15``
    переходим на ``:.4e`` (NIT ревью #4). Обычные цены не меняются.
    ``nan``/``inf`` не печатаем как «nan»/«inf», а слишком большой int
    (``float(10**5000)`` переполняется) не роняем: честное «н/д».
    """
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return "н/д"
    if not math.isfinite(number):
        return "н/д"
    return f"{number:.4e}" if abs(number) >= 10 ** 15 else f"{number:.4f}"


def _cost_section(cost: dict[str, Any]) -> list[str]:
    """Markdown секции «Стоимость» (A3+): честно к unknown и пустым данным.

    ``н/д`` — когда цены нет (unknown) или источник недоступен; явный 0
    остаётся $0.0000. Частично известная сумма помечается как нижняя
    граница (прогоны без цены в неё не входят).
    """
    lines = ["## Стоимость"]
    cost = cost if isinstance(cost, dict) else {}
    status = _cell(cost.get("status") or "off")
    raw_rows = cost.get("rows") or []
    rows = list(raw_rows) if isinstance(raw_rows, (list, tuple)) else []
    if status != "ok" or not rows:
        reason = _cell(cost.get("detail")) if cost.get("detail") else ""
        if status == "off":
            reason = "источник стоимости не задан"
        elif status == "no-data" and not reason:
            reason = "в окне нет usage-артефактов"
        elif status == "error":
            raw_errors = cost.get("errors") or []
            errors = list(raw_errors) if isinstance(raw_errors, (list, tuple)) else []
            reason = _cell(errors[0]) if errors else reason
        lines.append("н/д" + (f" ({reason})" if reason else ""))
        return lines

    lines.append(
        f"Окно {_count(cost.get('window_hours'))} ч "
        f"(с {_cell(cost.get('since'))[:16]}), прогоны "
        f"{_cell(cost.get('repo'))}: {_count(cost.get('runs_scanned'))} из "
        f"{_count(cost.get('runs_in_window'))} сканировано."
    )
    lines += [
        "| прогон | workflow | создан | вызовы | токены in | токены out | usd |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        if not isinstance(row, dict):
            continue
        run_cost = _finite_cost(row.get("estimated_cost_usd"))
        lines.append(
            f"| {_cell(row.get('run_id'))} | {_cell(row.get('name'))} "
            f"| {_cell(row.get('created_at'))[:16]} "
            f"| {_cell(row.get('api_calls'))} | {_cell(row.get('input_tokens'))} "
            f"| {_cell(row.get('output_tokens'))} "
            f"| {_cell(_usd(run_cost) if run_cost is not None else 'н/д')} |"
        )
    unknown = _count(cost.get("cost_unknown_count"))
    total = _finite_cost(cost.get("estimated_cost_usd"))
    if total is None:
        reason = (
            "сумма цен переполнена"
            if cost.get("sum_overflow")
            else "цена в usage-артефактах отсутствует"
        )
        lines.append(f"Всего: н/д ({reason})")
    else:
        lines.append(f"Всего: ${_usd(total)}")
    if unknown:
        if cost.get("sum_overflow"):
            lines.append(
                f"({unknown}: сумма цен переполнена, часть прогонов "
                "не включена — это нижняя граница)"
            )
        else:
            lines.append(
                f"({unknown} прогон(ов) без цены в сумму не включены — "
                "это нижняя граница)"
            )
    raw_errors = cost.get("errors") or []
    errors = list(raw_errors) if isinstance(raw_errors, (list, tuple)) else []
    if errors:
        lines.append(f"Ошибки чтения артефактов: {len(errors)} (см. лог прогона)")
    return lines


def _canary_section(canary: dict[str, Any]) -> list[str]:
    """Markdown секции «Канареечный вопрос недели» (A3+).

    Вопрос: не растёт ли число backlog-задач быстрее, чем закрываются.
    Пустые данные — не «всё ок», а явная строка «новых 0, закрыто 0».
    """
    lines = ["## Канареечный вопрос недели"]
    canary = canary if isinstance(canary, dict) else {}
    if _cell(canary.get("status")) == "error":
        error = _cell(canary.get("error")) if canary.get("error") else "ошибка API"
        lines.append(f"нет данных ({error})")
        return lines
    additions = _count(canary.get("additions"))
    closed = _count(canary.get("closed"))
    lines.append(
        f"Окно {_count(canary.get('window_days'))} дн "
        f"(с {_cell(canary.get('since'))}): новых задач {additions}, "
        f"закрыто {closed} "
        f"(done {_count(canary.get('closed_done'))} / "
        f"failed {_count(canary.get('closed_failed'))}), "
        f"в backlog сейчас {_count(canary.get('backlog_now'))}."
    )
    if bool(canary.get("growing")):
        lines.append(
            "⚠️ Новые backlog-задачи появляются быстрее, чем закрываются "
            f"({additions} > {closed}) — очередь растёт."
        )
    elif additions == 0 and closed == 0:
        lines.append("— за неделю не было ни новых задач, ни закрытий.")
    else:
        lines.append(
            f"✅ Закрытия не отстают от новых задач ({closed} ≥ {additions})."
        )
    raw_additions = canary.get("additions_items") or []
    additions_items = raw_additions if isinstance(raw_additions, (list, tuple)) else []
    for item in additions_items:
        if not isinstance(item, dict):
            continue
        number = _count(item.get("number"))
        title = _cell(item.get("title")) if item.get("title") else ""
        lines.append(f"- новая #{number} {title}".rstrip())
    return lines


def render_digest(digest: dict[str, Any], *, date_iso: str) -> str:
    """Собрать markdown дайджеста; пустые секции помечаются «—».

    Компактный рендер (гигиена дневника): очереди/активные/провалы — строка
    на issue «#N title», максимум COMPACT_LIMIT строк + «…и ещё M»;
    «Итоги дня» — только закрытые с вчерашнего дня; «Последние прогоны» —
    максимум RUNS_RENDER_LIMIT строк. date_iso (например ``2026-12-03``)
    подставляется в заголовок и задаёт границу «вчера» для итогов дня.
    """
    lines: list[str] = [f"# Дневной дайджест {date_iso}"]

    backlog = digest.get("backlog") or {}
    backlog = backlog if isinstance(backlog, dict) else {}
    raw_items = backlog.get("items") or []
    backlog_items = list(raw_items) if isinstance(raw_items, (list, tuple)) else []
    if not backlog_items:
        raw_titles = backlog.get("titles") or []
        titles = raw_titles if isinstance(raw_titles, (list, tuple)) else []
        backlog_items = [{"title": title} for title in titles]
    count = _count(backlog.get("count"))
    lines += ["", "## Очередь"]
    if count or backlog_items:
        total = count or len(backlog_items)
        lines.append(f"Всего в очереди: {total}")
        lines.extend(_issue_lines(backlog_items, total=total))
    else:
        lines.append("—")

    for section, key, items_key, extra_key in (
        ("Активные", "active", "active_issues", ""),
        ("Провалы", "failed", "failed_issues", "failed_closed_issues"),
    ):
        raw_items = digest.get(items_key) or []
        items = list(raw_items) if isinstance(raw_items, (list, tuple)) else []
        if not items:
            raw_legacy = digest.get(key) or []
            legacy = raw_legacy if isinstance(raw_legacy, (list, tuple)) else []
            items = list(legacy)
        # Провалы, закрытые в окне, — в том же разделе: провал не должен
        # пропасть из дайджеста (согласованность отчётов, P4.3).
        if extra_key:
            raw_extra = digest.get(extra_key) or []
            items += list(raw_extra) if isinstance(raw_extra, (list, tuple)) else []
        lines += ["", f"## {section}"]
        if items:
            lines.extend(_issue_lines(items))
        else:
            lines.append("—")

    outcomes = _recent_outcomes(digest.get("outcomes") or [], date_iso=date_iso)
    lines += ["", "## Итоги дня"]
    if outcomes:
        total = len(outcomes)
        shown = outcomes[:OUTCOMES_LIMIT]
        lines.append(f"Всего закрыто: {total}")
        lines += [
            "| # | статус | что сделано / что упало | закрыто |",
            "|---|---|---|---|",
        ]
        for item in shown:
            summary = item.get("summary") or item.get("title")
            lines.append(
                f"| {_cell(item.get('number'))} | {_cell(item.get('status'))} "
                f"| {_cell(summary)} | {_cell(item.get('closed_at'))} |"
            )
        more = total - len(shown)
        if more > 0:
            lines.append(f"- …и ещё {more}")
    else:
        lines.append("—")

    raw_runs = digest.get("runs") or []
    # Не-dict прогоны отбрасываются до среза: мусор не должен съедать
    # лимит и прятать живые строки.
    runs = (
        [run for run in raw_runs if isinstance(run, dict)][:RUNS_RENDER_LIMIT]
        if isinstance(raw_runs, (list, tuple))
        else []
    )
    lines += ["", "## Последние прогоны"]
    if runs:
        lines += [
            "| проект | id | workflow | status | conclusion | created_at |",
            "|---|---|---|---|---|---|",
        ]
        for run in runs:
            lines.append(
                f"| {_cell(run.get('project'))} | {_cell(run.get('id'))} "
                f"| {_cell(run.get('name'))} | {_cell(run.get('status'))} "
                f"| {_cell(run.get('conclusion'))} | {_cell(run.get('created_at'))} |"
            )
    else:
        lines.append("—")

    lines += [""] + _cost_section(digest.get("cost") or {})
    raw_projects = digest.get("projects") or []
    projects = (
        [item for item in raw_projects if isinstance(item, dict)]
        if isinstance(raw_projects, (list, tuple))
        else []
    )
    lines += ["", "## Живые проекты"]
    if projects:
        lines += [
            "| проект | live | последний прогон | статус |",
            "|---|---|---|---|",
        ]
        for item in projects:
            lines.append(
                f"| {_cell(item.get('alias'))} | {_cell(item.get('live_url'))} "
                f"| {_cell(item.get('last_run'))} | {_cell(item.get('status'))} |"
            )
    else:
        lines.append("—")

    raw_verdicts = digest.get("test_user") or []
    verdicts = (
        [item for item in raw_verdicts if isinstance(item, dict)]
        if isinstance(raw_verdicts, (list, tuple))
        else []
    )
    lines += ["", "## Тестирующий юзер"]
    if verdicts:
        total = len(verdicts)
        shown = verdicts[:TEST_USER_LIMIT]
        lines.append(f"Всего вердиктов: {total}")
        lines += [
            "| проект | вердикт | расхождений | задач | дата |",
            "|---|---|---|---|---|",
        ]
        for item in shown:
            lines.append(
                f"| {_cell(item.get('project'))} | {_cell(item.get('verdict'))} "
                f"| {_cell(item.get('mismatches'))} | {_cell(item.get('tasks'))} "
                f"| {_cell(item.get('date'))} |"
            )
        more = total - len(shown)
        if more > 0:
            lines.append(f"- …и ещё {more}")
    else:
        lines.append("—")

    # A3+: канареечный вопрос недели — последний раздел дайджеста.
    lines += [""] + _canary_section(digest.get("canary") or {})

    return "\n".join(lines) + "\n"


def enumerate_projects(targets_dir: Path) -> list[dict[str, Any]]:
    """Живые проекты из core/targets/*.yml: alias, repo, branch, live_url, founding_issue.

    Источник истины — манифесты; тестирующий юзер получает ровно эти данные.
    Проект без deployment.url в daily не попадает (нечего показывать глазами).
    `branch` — базовая ветка проекта: SPEC.md читается и пишется именно в ней
    (иначе проект на не-`main` ветке получил бы снимок не туда).
    """
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - PyYAML в requirements.txt
        raise GitHubError(f"PyYAML required for targets scan: {exc}") from exc
    projects: list[dict[str, Any]] = []
    for path in sorted(Path(targets_dir).glob("*.yml")):
        try:
            text = _read_regular_nofollow(
                path, max_bytes=MAX_TARGET_MANIFEST_BYTES
            )
        except (OSError, UnicodeDecodeError) as exc:
            raise GitHubError(f"cannot parse {path}: {exc}") from exc
        try:
            manifest = yaml.safe_load(text)
        except (yaml.YAMLError, ValueError, RecursionError) as exc:
            # ValueError — лимит 4300 цифр int / битые конструкторы YAML;
            # RecursionError — глубокая вложенность (как в target_register).
            raise GitHubError(f"cannot parse {path}: {exc}") from exc
        if not isinstance(manifest, dict):
            continue
        if manifest.get("enabled") is False:
            # Архивный проект (sandbox/lab удалены решением владельца) —
            # в прод-цикл не попадает, остаётся как фикстура для тестов.
            continue
        deployment = manifest.get("deployment") or {}
        url = str(deployment.get("url") or "").strip()
        if not url:
            continue
        projects.append(
            {
                "alias": str(manifest.get("alias") or path.stem),
                "repo": str(manifest.get("repo") or ""),
                "branch": str(manifest.get("branch") or "main"),
                "live_url": url,
                "founding_issue": manifest.get("founding_issue"),
            }
        )
    return projects


def integrations_credentials() -> tuple[str, str]:
    """(token, repo) для repository_dispatch в fah-connection (P4.2).

    Токен обязан быть ОТДЕЛЬНЫМ (INTEGRATIONS_GH_TOKEN c actions:write на
    fah-connection): GH_TOKEN в daily выдаётся App-токеном со scope
    только на core-репозиторий, и dispatch во внешний репо отвечал бы 403.
    Правила:
    - INTEGRATIONS_GH_TOKEN задан (даже пустой) — используется как есть;
      workflow всегда передаёт его явно, поэтому пустое значение = осознанный
      «коннектор отключён» (fail-soft skip, БЕЗ fallback на core-токен);
    - INTEGRATIONS_GH_TOKEN не задан (ручные прогоны вне workflow) — fallback
      на GH_TOKEN только при явном INTEGRATIONS_ALLOW_CORE_TOKEN=1: core-scoped
      токен даёт гарантированный 403 на внешнем репо, поэтому молчаливый
      fallback превратил бы каждый прогон в шум.
    INTEGRATIONS_REPO: не задана -> дефолт, пустая (осознанное отключение)
    -> пустая строка (kick_integrations молча пропустит dispatch).
    """
    dedicated = os.environ.get("INTEGRATIONS_GH_TOKEN")
    if dedicated is not None:
        token = dedicated.strip()
    elif os.environ.get("INTEGRATIONS_ALLOW_CORE_TOKEN", "").strip().lower() in (
        "1",
        "true",
        "yes",
    ):
        token = os.environ.get("GH_TOKEN", "").strip()
    else:
        token = ""
    raw_repo = os.environ.get("INTEGRATIONS_REPO")
    repo = INTEGRATIONS_DEFAULT_REPO if raw_repo is None else raw_repo.strip()
    return token, repo


def _normalize_run_id(value: Any) -> str:
    """Канонический run_id (положительное целое) или "".

    Схема шины (fah-connection#7) допускает run_id только как
    положительное целое — JSON number или десятичную строку. Пустое,
    нечисловое, дробное и нулевое значение не шлём вовсе (поле
    отсутствует, а не пустая строка); ведущие нули срезаются.

    Цифры — строго ASCII ``[0-9]``: ``str.isdigit()`` считает цифрами и
    надстрочные/юникод-символы (``"²"``, ``"１２３"``), на которых
    ``int()`` бросает ValueError, ломая fail-soft.

    Длина ограничена ``RUN_ID_MAX_DIGITS`` (как и у id прогонов в cost):
    огромный run_id раздувает payload, а его int→str упирается в лимит
    цифр. Проверка идёт через ``_run_number`` без ``str(int)``, поэтому
    ``10**5000`` не бросает ValueError, а просто не шлётся.
    """
    number = _run_number(value)
    if number is None or number <= 0:
        return ""
    return str(number)


def integration_run_id(environ: Mapping[str, str] | None = None) -> str:
    """``run_id`` продюсера из ``GITHUB_RUN_ID`` (или "" вне Actions)."""
    env = os.environ if environ is None else environ
    return _normalize_run_id(env.get("GITHUB_RUN_ID", ""))


def integration_event_id(event_type: str, url: str = "", run_id: str = "") -> str:
    """Детерминированный id события: sha256 от (run_id, type, url).

    Один и тот же прогон+тип+url всегда даёт тот же id (повторный
    dispatch дедуплицируется шиной по id). События, различающиеся только
    title/detail, считаются одним и тем же событием (id их не различает);
    при пустом run_id это относится и к разным запускам с одним type/url.
    Входные строки только хешируются, поэтому секреты в id не попадают.
    run_id нормализуется ``_normalize_run_id``: id совпадает с payload,
    а огромный int (``10**5000``) не бросает ValueError на int→str.
    """
    canonical = json.dumps(
        {
            "run_id": _normalize_run_id(run_id),
            "type": _safe_text(event_type),
            "url": _safe_text(url),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).hexdigest()


def integration_payload(
    event_type: str,
    title: str,
    detail: str = "",
    url: str = "",
    *,
    run_id: str | None = None,
) -> dict[str, Any]:
    """``client_payload`` harness-event: прежние поля + стабильные id/run_id.

    Поля ровно по схеме fah-connection#7: ``type``/``title``/``detail``/
    ``url`` как раньше, детерминированный ``id`` и ``run_id`` из
    ``GITHUB_RUN_ID`` (только если он валиден). ``run_id=None`` читает
    окружение; явное значение нужно тестам и вызывающим.
    """
    run = integration_run_id() if run_id is None else _normalize_run_id(run_id)
    safe_type = _safe_text(event_type)
    safe_url = _safe_text(url)
    payload: dict[str, Any] = {
        "id": integration_event_id(safe_type, url=safe_url, run_id=run),
        "type": safe_type,
        "title": _safe_text(title),
        "detail": _safe_text(detail),
        "url": safe_url,
    }
    if run:
        payload["run_id"] = run
    return payload


def kick_integrations(event_type: str, title: str, detail: str = "", url: str = "") -> None:
    """P4.2: событие в fah-connection (Telegram и др.), fail-soft.

    repository_dispatch типа `harness-event` с payload
    {id,type,title,detail,url[,run_id]}: id детерминирован по run+type+url,
    run_id берётся из GITHUB_RUN_ID и шлётся только когда это положительное
    целое (пустую строку схема шины не допускает). Токен — отдельный
    INTEGRATIONS_GH_TOKEN (см. integrations_credentials): основной GH_TOKEN
    имеет scope только на core. 403/404 (токен без scope, репо нет), сетевые
    ошибки и пустой INTEGRATIONS_REPO гасятся: ошибка — только в лог,
    дневной цикл не ломается (exit code не меняется).
    """
    token, repo = integrations_credentials()
    if not token or not repo:
        print("[daily] integrations skipped: нет токена или репо (fail-soft)", file=sys.stderr)
        return
    try:
        payload = {
            "event_type": INTEGRATIONS_EVENT_TYPE,
            "client_payload": integration_payload(event_type, title, detail, url),
        }
        GitHub(token=token).dispatch_event(repo, payload)
        print(f"[daily] integrations kicked: {_safe_text(event_type)}")
    except Exception as exc:  # noqa: BLE001
        print(f"[daily] integrations dispatch failed (не влияет на цикл): {exc}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """CLI: собрать дайджест, напечатать, записать файл, прокомментировать issue."""
    parser = argparse.ArgumentParser(
        description="Дневной дайджест автономного цикла harness (A3 groundwork)"
    )
    parser.add_argument("--issue-repo", required=True,
                        help="репозиторий с issue (owner/name)")
    parser.add_argument("--target-repo", required=True,
                        help="target-репозиторий, по которому берутся workflow runs (owner/name)")
    parser.add_argument("--comment-issue", type=int, default=None,
                        help="номер issue, в который опубликовать дайджест комментарием")
    parser.add_argument("--diary-issue", type=int, default=None,
                        help="issue-дневник: откуда берутся сводки тестирующего юзера")
    parser.add_argument("--cost-repo", default="",
                        help="репозиторий с usage-артефактами прогонов "
                             "(в проде work-репо; пусто = секция «н/д»)")
    parser.add_argument("--out", type=Path, default=None,
                        help="файл для записи markdown дайджеста")
    parser.add_argument("--list-projects", action="store_true",
                        help="перечислить живые проекты из core/targets (для daily workflow)")
    parser.add_argument("--targets-dir", type=Path, default=None,
                        help="каталог манифестов (по умолчанию core/targets рядом с модулем)")
    args = parser.parse_args(argv)

    if args.list_projects:
        targets_dir = args.targets_dir or (Path(__file__).resolve().parents[1] / "targets")
        print(json.dumps(enumerate_projects(targets_dir), ensure_ascii=False, indent=2))
        return 0

    gh = GitHub()
    digest = collect_digest(
        gh, args.issue_repo, args.target_repo,
        diary_issue=args.diary_issue, cost_repo=args.cost_repo,
    )
    date_iso = datetime.now(timezone.utc).date().isoformat()
    markdown = render_digest(digest, date_iso=date_iso)

    print(markdown, end="")
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(markdown, encoding="utf-8")
    if args.comment_issue is not None:
        gh.comment(args.issue_repo, args.comment_issue, markdown)
    # P4.2: событие в fah-connection (Telegram и др.), fail-soft.
    kick_integrations(
        "daily_digest",
        f"Дайджест {date_iso}",
        detail=f"проектов: {len(digest.get('projects') or [])}, вердиктов: {len(digest.get('test_user') or [])}",
        url="",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
