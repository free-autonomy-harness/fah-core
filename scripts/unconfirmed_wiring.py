#!/usr/bin/env python3
"""U6: wiring самопроверки и применения переходов unconfirmed-issue.

Модуль замыкает U-контур (U1-U5) в исполняемый периодический проход:

1. Находит open issue core-репозитория с лейблом ``unconfirmed`` (имя из
   конфига; лимит за прогон — из конфига).
2. Разбирает маркер ``<!-- unconfirmed:owner/repo#N:<head>:<class> -->``
   строгими хелперами ``scripts.unconfirmed_issue`` (``MARKER_RE``,
   ``ERROR_CLASSES``). Отсутствие/мусор/несколько разных маркеров ->
   noop без единого API-вызова к PR (fail-closed).
3. Строит ``issue_state`` и вызывает чистый ``plan_transition`` из
   ``scripts.unconfirmed_triage``. Guard'ы плана (closed/confirmed/dropped/
   content/нет лейбла) отсекаются ДО самопроверки: noop без сети.
4. Самопроверка ``self_check`` (только для retryable/infra и только при
   ``has_merge_access=True``) даёт ``verification``::

       {"reproduced": bool | None,
        "has_merge_access": bool,
        "evidence": "краткая masked сводка"}

   Правила ``reproduced`` (детерминированно и консервативно; drop возможен
   ТОЛЬКО при полностью здоровом PR на exact head маркера):

   * Состояние PR различается ДО проверки head/mergeable/statuses:
       - PR ``merged`` (``merged=true`` и/или непустой ``merged_at``, при
         ``state=closed``) -> ``reproduced=False``: проблема снята merge'ом,
         merge-инфраструктурная жалоба неактуальна -> ``drop`` (issue
         закрывается not planned с ``harness:unconfirmed-dropped``).
         Redispatch PR в merge-гейт для merged не делается (``plan.redispatch
         = False``); ``verification["pr_merge_state"] = "merged"``;
       - PR ``closed`` БЕЗ merge (``merged=false``, ``merged_at`` пуст) ->
         ``reproduced=None`` (``keep``, без мутаций): здорового открытого PR
         для снятия сигнала нет, но и подтверждать сбой нечем; в evidence
         ``pr_merge_state = "closed_unmerged"``;
       - PR не ``open``, а merge-статус неясен (``merged`` не bool и нет
         ``merged_at``) -> ``reproduced=None`` (``keep``,
         ``pr_merge_state = "closed_unknown"``);
       - ``state=open`` при признаке merge (``merged=true``/``merged_at``) ->
         противоречивый payload, ``reproduced=None`` (``keep``,
         ``pr_merge_state = "inconsistent"``).
   * ``reproduced=True`` (проблема ещё воспроизводится / условие сбоя
     присутствует), если PR ``open`` и:
       - live head PR не совпадает с head из маркера, и живой head
         демонстрируемо нездоров (unmergeable, падающий обязательный
         статус или meta-review завершён не success);
       - ``mergeable is False`` или ``mergeable_state`` в
         ``unconfirmed.verification.failure_mergeable_states`` (unmergeable);
       - последний ДОВЕРЕННЫЙ commit-status обязательного контекста из
         ``unconfirmed.verification.required_statuses`` на exact head в
         ``failure``/``error`` (still failing);
       - последний ДОВЕРЕННЫЙ check-run
         ``unconfirmed.verification.meta_review_check`` на exact head завершён
         не ``success`` (reject/unavailable/failure и т.п. — сбой гейта на
         exact head присутствует).
     Доверие к статусам/check-run'ам — то же, что у merge-гейта
     (``scripts.premerge_gate``): commit-status обязан иметь
     ``creator.login`` из allowlist (env ``HARNESS_STATUS_CREATOR`` /
     ``HARNESS_BOT_LOGIN``, дефолт ``free-autonomy-harness-bot[bot]``) и не
     противоречить SHA; check-run обязан иметь exact ``head_sha`` (без него
     не доверяется), ``details_url`` строго из verify-репозитория (роль
     ``verify`` / env ``VERIFY_REPO``) и positive numeric ``app.id`` из
     allowlist env ``META_REVIEW_APP_ID``. Подложные/недоверенные записи
     игнорируются (как отсутствие доказательства) -> ``reproduced=None``
     (``keep``), drop по ним невозможен.
   * ``reproduced=False`` (PR здоров на exact head), только если ВСЁ сразу:
       - PR ``open``, live head == head маркера;
       - ``mergeable is True`` и ``mergeable_state`` пуст или в
         ``unconfirmed.verification.healthy_mergeable_states``;
       - все required-статусы на exact head последним значением ``success``;
       - check-run meta-review на exact head ``completed/success``.
     Если live head PR не совпадает с head маркера, здоровье пере-оценивается
     на ЖИВОМ head по тем же правилам доверия (allowlist создателей статусов,
     доверенный check-run meta-review на exact live head, healthy/failure
     mergeable states из конфига): полностью здоровый живой head ->
     ``reproduced=False`` (drop-eligible, evidence «head moved ... live head
     healthy»); подтверждённый сбой живого head -> ``reproduced=True``;
     неполная/неизвестная проверка -> ``reproduced=None`` (keep).
   * ``reproduced=None`` (неполная проверка -> ``keep``, без мутаций):
       - API-ошибка любого чтения (fail-closed);
       - PR закрыт без merge или merge-статус/state противоречивы (см. выше);
       - ``mergeable`` не булев (``unknown``/нет поля) или неизвестный
         ``mergeable_state``;
       - обязательный статус/check-run отсутствует или ``pending``;
       - live head отсутствует/неизвестен или его здоровье неполно/неясно.
   * ``verification["pr_merge_state"]`` (``merged`` | ``closed_unmerged`` |
     ``closed_unknown`` | ``inconsistent``) заполняется только для
     не-open/противоречивых payload'ов и в ``unconfirmed_triage``
     детерминированно сильнее ``reproduced``: ``merged`` -> ``drop``
     (без redispatch), остальные -> ``keep`` (confirm невозможен).
   * ``error_class == "owner"`` -> самопроверка PR не выполняется,
     ``decide_triage`` эскалирует (пинг владельца комментарием, лейблы не
     меняются). ``content`` -> noop guard'ом плана.
   * ``has_merge_access`` берётся из конфига/env
     (``unconfirmed.has_merge_access`` / ``HARNESS_UNCONFIRMED_HAS_MERGE_ACCESS``)
     и по умолчанию ``False``: консервативно — без мутаций лейблов/закрытия
     (``decide_triage`` даёт ``escalate``). Включается осознанно.

5. Применяет ``TransitionPlan``:
       - ``confirm``: добавить ``confirmed`` + normal labels, снять
         ``unconfirmed``, аудит-комментарий; issue остаётся open. Redispatch
         НЕ выполняется.
       - ``drop``: СНАЧАЛА сигнал возврата PR в merge-гейт (см. ниже; для
         уже смерженного PR ``plan.redispatch=False`` — dispatch не нужен),
         затем лейблы (``harness:unconfirmed-dropped``, снять ``unconfirmed``
         и ``confirmed``), аудит-комментарий и закрытие как ``not_planned``.
         После мутаций issue best-effort снимается ярлык PR
         (``unconfirmed.labels.pr_unconfirmed`` / ``HARNESS_UNCONFIRMED_PR_LABEL``):
         404 = ярлыка уже нет (ok/noop), иная ошибка -> redacted warning, но
         переход issue уже применён и цикл не прерывается.
         Если redispatch упал — issue не мутируется (fail-closed), следующий
         прогон повторит попытку.
       - ``confirm``: ярлык PR НЕ трогается (``harness:unconfirmed`` остаётся
         на PR, пока идёт штатный цикл issue: PR ждёт). Менять его на
         ``confirmed``/снимать — не задача wiring'а; поведение явное.
       - ``escalate``: лейблы/закрытие/redispatch не трогаются; один
         дедуплицированный комментарий-пинг владельца/мерджера. Перед
         публикацией сканируются комментарии issue (не больше
         ``limits.max_pages`` страниц) на точное нормализованное тело уже
         опубликованного wiring'ом escalate-комментария для того же
         (PR ref, exact head, class из маркера); идентичный найден -> пропуск
         с одной redacted строкой лога, изменились head/class/evidence ->
         комментарий публикуется снова. Ошибка чтения комментариев ->
         fail-safe: комментарий пропущен, лейблы не меняются, ошибка
         redacted в outcome/log.
       - ``keep``: никаких мутаций и комментариев (проверка неполная).
       - ``noop``: ничего.

   Redispatch (не merge!): ``POST /repos/{target}/dispatches`` с
   ``event_type`` из ``unconfirmed.redispatch.event_type`` (по умолчанию
   ``producer-complete`` — событие, которое слушает merge-train
   manage-репозитория) и минимальным payload ``{repo, pr, head_sha}``.
   Для совместимости с валидатором merge-train (``producer_complete_payload``
   требует ключ ``repository``) в payload продублирован ``repository``:
   неизвестные поля валидатор игнорирует. Никакого merge/approve модуль не
   делает — только будит контур, который заново оценивает PR под своими
   гейтами. Target — роль ``manage`` из ``fah.config.yml``
   (``canonical_repo``), а не литерал в коде.

6. Идемпотентность: после confirm/drop лейбл ``unconfirmed`` снят, поэтому
   повторный проход (и даже повторный вызов с тем же состоянием issue) даёт
   noop через ``plan_transition``. Ошибки API при чтении -> keep/noop без
   мутаций (или fatal при чтении списка issue).

Конфиг (``fah.config.yml``, секция ``unconfirmed``) + env-оверрайды
``HARNESS_UNCONFIRMED_*``; секретов в конфиге нет. Логи и evidence проходят
redaction (``redact_secrets`` + ``redact_secret_values`` + ``redact`` со
значениями токенов); значения секретов не печатаются.
"""
from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    GitHub,
    HarnessError,
    RepoConfigError,
    canonical_repo,
    env,
    load_fah_config,
    redact,
    redact_secret_values,
    redact_secrets,
)
from scripts.premerge_gate import (  # noqa: E402
    DEFAULT_STATUS_CREATOR,
    EXTERNAL_CONTEXT,
    HARNESS_CONTEXT,
    META_REVIEW_CHECK_NAME,
    REVIEWER_APP_ENV,
    STATUS_CREATOR_ENV,
    _app_id_set,
    _creator_set,
    _trusted_check_run,
    _trusted_status,
)
from scripts.unconfirmed_issue import (  # noqa: E402
    ERROR_CLASSES,
    MARKER_RE,
    PR_UNCONFIRMED_LABEL,
    resolve_pr_unconfirmed_label,
)
from scripts.unconfirmed_triage import (  # noqa: E402
    CONFIRMED_LABEL,
    DROP_CLOSE_REASON,
    DROPPED_LABEL,
    NORMAL_LABELS,
    OWNER_CLASS,
    PR_MERGE_CLOSED_UNKNOWN,
    PR_MERGE_CLOSED_UNMERGED,
    PR_MERGE_INCONSISTENT,
    PR_MERGE_MERGED,
    UNCONFIRMED_LABEL,
    TransitionPlan,
    plan_transition,
)

__all__ = [
    "CycleReport",
    "Marker",
    "Outcome",
    "UnconfirmedConfig",
    "apply_transition",
    "load_config",
    "main",
    "parse_marker",
    "process_issue",
    "process_open_issues",
    "redispatch_pr",
    "remove_pr_unconfirmed_label",
    "run_cycle",
    "self_check",
]

# --------------------------------------------------------------------- config
# Имена env-оверрайдов (значения по умолчанию — в fah.config.yml; здесь
# только fallback'и для отсутствующей секции, без разбросанных литералов).
ENV_HAS_MERGE_ACCESS = "HARNESS_UNCONFIRMED_HAS_MERGE_ACCESS"
ENV_MAX_ISSUES = "HARNESS_UNCONFIRMED_MAX_ISSUES"
ENV_REQUEST_TIMEOUT = "HARNESS_UNCONFIRMED_REQUEST_TIMEOUT"
ENV_MAX_PAGES = "HARNESS_UNCONFIRMED_MAX_PAGES"
ENV_EVIDENCE_LIMIT = "HARNESS_UNCONFIRMED_EVIDENCE_LIMIT"
ENV_REQUIRED_STATUSES = "HARNESS_UNCONFIRMED_REQUIRED_STATUSES"
ENV_META_REVIEW_CHECK = "HARNESS_UNCONFIRMED_META_REVIEW_CHECK"
ENV_HEALTHY_MERGEABLE_STATES = "HARNESS_UNCONFIRMED_HEALTHY_MERGEABLE_STATES"
ENV_FAILURE_MERGEABLE_STATES = "HARNESS_UNCONFIRMED_FAILURE_MERGEABLE_STATES"
ENV_REDISPATCH_ENABLED = "HARNESS_UNCONFIRMED_REDISPATCH_ENABLED"
ENV_REDISPATCH_TARGET = "HARNESS_UNCONFIRMED_REDISPATCH_TARGET"
ENV_REDISPATCH_EVENT = "HARNESS_UNCONFIRMED_REDISPATCH_EVENT"
ENV_UNCONFIRMED_LABEL = "HARNESS_UNCONFIRMED_LABEL"
ENV_CONFIRMED_LABEL = "HARNESS_UNCONFIRMED_CONFIRMED_LABEL"
ENV_DROPPED_LABEL = "HARNESS_UNCONFIRMED_DROPPED_LABEL"
ENV_NORMAL_LABELS = "HARNESS_UNCONFIRMED_NORMAL_LABELS"
# Алиас на каноническую константу из unconfirmed_issue (единый env-ключ).
ENV_PR_UNCONFIRMED_LABEL = "HARNESS_UNCONFIRMED_PR_LABEL"

DEFAULT_MAX_ISSUES = 20
DEFAULT_REQUEST_TIMEOUT = 30
DEFAULT_MAX_PAGES = 5
DEFAULT_EVIDENCE_LIMIT = 500
DEFAULT_REQUIRED_STATUSES = (HARNESS_CONTEXT, EXTERNAL_CONTEXT)
DEFAULT_META_REVIEW_CHECK = META_REVIEW_CHECK_NAME
DEFAULT_HEALTHY_MERGEABLE_STATES = ("clean", "has_hooks")
DEFAULT_FAILURE_MERGEABLE_STATES = ("dirty", "blocked", "behind", "draft", "unstable")
DEFAULT_REDISPATCH_ENABLED = True
DEFAULT_REDISPATCH_TARGET_ROLE = "manage"
DEFAULT_REDISPATCH_EVENT = "producer-complete"

REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")
_PR_REF_RE = re.compile(
    r"^(?P<owner>[A-Za-z0-9][A-Za-z0-9_.-]*)/"
    r"(?P<repo>[A-Za-z0-9][A-Za-z0-9_.-]*)#(?P<pr>[1-9][0-9]*)$"
)
_HEAD_RE = re.compile(r"^[0-9a-f]{40}$")
_TRUE_WORDS = frozenset({"1", "true", "yes", "on"})
_FALSE_WORDS = frozenset({"0", "false", "no", "off"})
_PER_PAGE = 100


@dataclass(frozen=True)
class UnconfirmedConfig:
    """Декларативная конфигурация U6 (fah.config.yml ``unconfirmed`` + env)."""

    unconfirmed_label: str = UNCONFIRMED_LABEL
    confirmed_label: str = CONFIRMED_LABEL
    dropped_label: str = DROPPED_LABEL
    normal_labels: tuple[str, ...] = tuple(NORMAL_LABELS)
    pr_unconfirmed_label: str = PR_UNCONFIRMED_LABEL
    has_merge_access: bool = False
    max_issues: int = DEFAULT_MAX_ISSUES
    request_timeout: int = DEFAULT_REQUEST_TIMEOUT
    max_pages: int = DEFAULT_MAX_PAGES
    evidence_limit: int = DEFAULT_EVIDENCE_LIMIT
    required_statuses: tuple[str, ...] = DEFAULT_REQUIRED_STATUSES
    meta_review_check: str = DEFAULT_META_REVIEW_CHECK
    healthy_mergeable_states: tuple[str, ...] = DEFAULT_HEALTHY_MERGEABLE_STATES
    failure_mergeable_states: tuple[str, ...] = DEFAULT_FAILURE_MERGEABLE_STATES
    redispatch_enabled: bool = DEFAULT_REDISPATCH_ENABLED
    redispatch_target: str = ""
    redispatch_event: str = DEFAULT_REDISPATCH_EVENT
    # Доверие к доказательствам (как в merge-гейте): allowlist создателей
    # commit-status, allowlist numeric app.id для check-run и verify-репозиторий,
    # из которого обязан прийти meta-review. Пустые allowlist = fail-closed
    # (ни один check-run не доверен -> keep, drop невозможен).
    status_creators: tuple[str, ...] = (DEFAULT_STATUS_CREATOR,)
    reviewer_app_ids: tuple[str, ...] = ()
    review_repo: str = ""


def _log(message: str) -> None:
    print(message, flush=True)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _parse_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or "").strip().lower()
    if text in _TRUE_WORDS:
        return True
    if text in _FALSE_WORDS:
        return False
    return default


def _parse_int(value: Any, default: int, *, minimum: int = 1) -> int:
    if isinstance(value, bool):
        return default
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    if number < minimum:
        return default
    return number


def _env_text(environ: Mapping[str, str], name: str) -> str:
    return str(environ.get(name) or "").strip()


def _text_list(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",")]
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        items = [str(item).strip() for item in value if str(item).strip()]
    else:
        return ()
    out: list[str] = []
    for item in items:
        if item and item not in out:
            out.append(item)
    return tuple(out)


def _list_setting(
    environ: Mapping[str, str],
    env_name: str,
    raw: Any,
    default: tuple[str, ...],
    *,
    allow_empty: bool = False,
) -> tuple[str, ...]:
    env_value = _env_text(environ, env_name)
    if env_value:
        items = _text_list(env_value)
        if items or allow_empty:
            return items
    if isinstance(raw, str):
        items = _text_list(raw)
        if items or allow_empty:
            return items
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        items = _text_list(raw)
        if items or allow_empty:
            return items
    return default


def load_config(
    config: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> UnconfirmedConfig:
    """Собрать ``UnconfirmedConfig`` из fah.config.yml + env-оверрайдов.

    Приоритет: валидный env ``HARNESS_UNCONFIRMED_*`` -> секция ``unconfirmed``
    конфига -> дефолты/константы triage. Мусорные значения env игнорируются
    (действует конфиг/дефолт). Target redispatch: полное ``owner/name`` или
    роль из ``fah.config.yml`` (``manage`` -> canonical_repo), не литерал.
    """
    cfg = load_fah_config() if config is None else config
    if not isinstance(cfg, Mapping):
        cfg = {}
    env_map: Mapping[str, str] = os.environ if environ is None else environ
    section = _mapping(cfg.get("unconfirmed"))
    labels = _mapping(section.get("labels"))
    limits = _mapping(section.get("limits"))
    verification = _mapping(section.get("verification"))
    redispatch = _mapping(section.get("redispatch"))

    unconfirmed_label = (
        _env_text(env_map, ENV_UNCONFIRMED_LABEL)
        or str(labels.get("unconfirmed") or "").strip()
        or UNCONFIRMED_LABEL
    )
    confirmed_label = (
        _env_text(env_map, ENV_CONFIRMED_LABEL)
        or str(labels.get("confirmed") or "").strip()
        or CONFIRMED_LABEL
    )
    dropped_label = (
        _env_text(env_map, ENV_DROPPED_LABEL)
        or str(labels.get("dropped") or "").strip()
        or DROPPED_LABEL
    )
    normal_labels = _list_setting(
        env_map,
        ENV_NORMAL_LABELS,
        labels.get("normal"),
        tuple(NORMAL_LABELS),
        allow_empty=True,
    )
    pr_unconfirmed_label = resolve_pr_unconfirmed_label(cfg, env_map)

    env_access = _env_text(env_map, ENV_HAS_MERGE_ACCESS)
    has_merge_access = _parse_bool(
        env_access if env_access else section.get("has_merge_access"), False
    )

    max_issues = _parse_int(
        _env_text(env_map, ENV_MAX_ISSUES) or limits.get("max_issues"),
        DEFAULT_MAX_ISSUES,
    )
    request_timeout = _parse_int(
        _env_text(env_map, ENV_REQUEST_TIMEOUT) or limits.get("request_timeout"),
        DEFAULT_REQUEST_TIMEOUT,
    )
    max_pages = _parse_int(
        _env_text(env_map, ENV_MAX_PAGES) or limits.get("max_pages"),
        DEFAULT_MAX_PAGES,
    )
    evidence_limit = _parse_int(
        _env_text(env_map, ENV_EVIDENCE_LIMIT) or limits.get("evidence_limit"),
        DEFAULT_EVIDENCE_LIMIT,
        minimum=32,
    )

    required_statuses = _list_setting(
        env_map,
        ENV_REQUIRED_STATUSES,
        verification.get("required_statuses"),
        DEFAULT_REQUIRED_STATUSES,
        allow_empty=True,
    )
    meta_review_check = (
        _env_text(env_map, ENV_META_REVIEW_CHECK)
        or str(verification.get("meta_review_check") or "").strip()
        or DEFAULT_META_REVIEW_CHECK
    )
    healthy_states = tuple(
        state.lower()
        for state in _list_setting(
            env_map,
            ENV_HEALTHY_MERGEABLE_STATES,
            verification.get("healthy_mergeable_states"),
            DEFAULT_HEALTHY_MERGEABLE_STATES,
        )
    )
    failure_states = tuple(
        state.lower()
        for state in _list_setting(
            env_map,
            ENV_FAILURE_MERGEABLE_STATES,
            verification.get("failure_mergeable_states"),
            DEFAULT_FAILURE_MERGEABLE_STATES,
        )
    )

    env_redispatch = _env_text(env_map, ENV_REDISPATCH_ENABLED)
    redispatch_enabled = _parse_bool(
        env_redispatch if env_redispatch else redispatch.get("enabled"),
        DEFAULT_REDISPATCH_ENABLED,
    )
    redispatch_event = (
        _env_text(env_map, ENV_REDISPATCH_EVENT)
        or str(redispatch.get("event_type") or "").strip()
        or DEFAULT_REDISPATCH_EVENT
    )
    raw_target = (
        _env_text(env_map, ENV_REDISPATCH_TARGET)
        or str(redispatch.get("target") or "").strip()
        or DEFAULT_REDISPATCH_TARGET_ROLE
    )
    if "/" in raw_target:
        if not REPO_RE.fullmatch(raw_target):
            raise HarnessError(f"unconfirmed: невалидный redispatch.target {raw_target!r}")
        redispatch_target = raw_target
    else:
        try:
            if isinstance(cfg.get("owner"), str) and isinstance(cfg.get("repos"), Mapping):
                redispatch_target = canonical_repo(raw_target, dict(cfg))
            else:
                redispatch_target = canonical_repo(raw_target)
        except RepoConfigError as exc:
            raise HarnessError(f"unconfirmed: redispatch.target: {exc}") from exc

    # Доверие статусов/check-run'ов: те же env-и и контракт, что у
    # premerge_gate (HARNESS_STATUS_CREATOR/HARNESS_BOT_LOGIN, META_REVIEW_APP_ID,
    # VERIFY_REPO). Отсутствие/мусор -> пустой allowlist (fail-closed).
    raw_creators = _env_text(env_map, STATUS_CREATOR_ENV) or _env_text(
        env_map, "HARNESS_BOT_LOGIN"
    )
    status_creators = tuple(sorted(_creator_set(raw_creators, DEFAULT_STATUS_CREATOR)))
    raw_app_ids = _env_text(env_map, REVIEWER_APP_ENV)
    try:
        reviewer_app_ids = (
            tuple(sorted(_app_id_set(raw_app_ids))) if raw_app_ids else ()
        )
    except HarnessError:
        reviewer_app_ids = ()
    raw_review_repo = _env_text(env_map, "VERIFY_REPO") or str(
        verification.get("review_repo") or ""
    ).strip()
    if not raw_review_repo:
        try:
            if isinstance(cfg.get("owner"), str) and isinstance(cfg.get("repos"), Mapping):
                raw_review_repo = canonical_repo("verify", dict(cfg))
            else:
                raw_review_repo = canonical_repo("verify")
        except RepoConfigError:
            raw_review_repo = ""
    review_repo = raw_review_repo if REPO_RE.fullmatch(raw_review_repo or "") else ""

    return UnconfirmedConfig(
        unconfirmed_label=unconfirmed_label,
        confirmed_label=confirmed_label,
        dropped_label=dropped_label,
        normal_labels=normal_labels,
        pr_unconfirmed_label=pr_unconfirmed_label,
        has_merge_access=has_merge_access,
        max_issues=max_issues,
        request_timeout=request_timeout,
        max_pages=max_pages,
        evidence_limit=evidence_limit,
        required_statuses=required_statuses,
        meta_review_check=meta_review_check,
        healthy_mergeable_states=healthy_states,
        failure_mergeable_states=failure_states,
        redispatch_enabled=redispatch_enabled,
        redispatch_target=redispatch_target,
        redispatch_event=redispatch_event,
        status_creators=status_creators,
        reviewer_app_ids=reviewer_app_ids,
        review_repo=review_repo,
    )


# --------------------------------------------------------------------- marker
@dataclass(frozen=True)
class Marker:
    """Разобранный канонический маркер unconfirmed-issue."""

    repo: str
    pr: int
    head_sha: str
    error_class: str
    raw: str


def parse_marker(body: Any) -> Marker | None:
    """Строго разобрать маркер ``<!-- unconfirmed:ref:head:class -->``.

    Возвращает ``Marker`` только для ровно одного уникального валидного
    маркера: ref ``owner/repo#N``, head 40 lowercase hex, class из
    ``ERROR_CLASSES``. Нет маркера/мусор/противоречивые маркеры -> ``None``
    (вызывающий код делает noop без мутаций).
    """
    if not isinstance(body, str) or not body:
        return None
    inners = MARKER_RE.findall(body)
    unique = sorted(set(inners))
    if len(unique) != 1:
        return None
    inner = unique[0]
    parts = inner.split(":")
    if len(parts) != 3:
        return None
    ref, head, error_class = parts
    match = _PR_REF_RE.fullmatch(ref)
    if not match:
        return None
    if not _HEAD_RE.fullmatch(head):
        return None
    error_class = error_class.strip().lower()
    if error_class not in ERROR_CLASSES:
        return None
    try:
        pr_number = int(match.group("pr"))
    except ValueError:
        # Номер PR из >4300 цифр (внешний маркер issue): мусор → None.
        return None
    # Канонический вид: без лишних пробелов/экранов.
    raw = f"<!-- unconfirmed:{ref}:{head}:{error_class} -->"
    return Marker(
        repo=f"{match.group('owner')}/{match.group('repo')}",
        pr=pr_number,
        head_sha=head,
        error_class=error_class,
        raw=raw,
    )


# ------------------------------------------------------------------- redaction
def _mask_text(
    value: Any,
    limit: int,
    *,
    api: Any = None,
    neutralize: bool = False,
) -> str:
    """Свободный текст -> безопасная короткая строка (без секретов)."""
    if value is None:
        return ""
    text = str(value).replace("\x00", "")
    text = redact_secrets(text)
    text = redact_secret_values(text)
    secrets: list[str] = []
    for candidate in (
        os.environ.get("GH_TOKEN"),
        os.environ.get("GITHUB_TOKEN"),
        getattr(api, "token", None) if api is not None else None,
    ):
        if isinstance(candidate, str) and len(candidate) >= 4:
            secrets.append(candidate)
    if secrets:
        text = redact(text, secrets)
    # Схлопнуть пробелы/переводы строк: evidence идёт одной короткой сводкой.
    text = " ".join(text.split())
    if neutralize:
        text = text.replace("<!--", "&lt;!--").replace("-->", "--&gt;")
    limit = max(1, int(limit))
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def _safe_error(exc: BaseException, cfg: UnconfirmedConfig, api: Any = None) -> str:
    return _mask_text(str(exc) or type(exc).__name__, min(cfg.evidence_limit, 240), api=api)


# ------------------------------------------------------------------ API helpers
def _api_get(api: Any, path: str, timeout: int) -> Any:
    """GET с таймаутом из конфига; фейки без timeout-kwarg поддерживаются."""
    try:
        return api.get(path, timeout=timeout)
    except TypeError as exc:
        if "timeout" in str(exc):
            return api.get(path)
        raise


def _fetch_statuses(api: Any, repo: str, head_sha: str, cfg: UnconfirmedConfig) -> list[dict[str, Any]]:
    """Commit-statuses exact SHA (постранично, до ``limits.max_pages``)."""
    out: list[dict[str, Any]] = []
    if cfg.max_pages <= 0:
        return out
    for page in range(1, cfg.max_pages + 1):
        path = (
            f"/repos/{repo}/commits/{head_sha}/statuses"
            f"?per_page={_PER_PAGE}&page={page}"
        )
        payload = _api_get(api, path, cfg.request_timeout)
        if isinstance(payload, Mapping):
            raw = payload.get("statuses")
            batch = list(raw) if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) else []
        elif isinstance(payload, Sequence) and not isinstance(payload, (str, bytes)):
            batch = list(payload)
        else:
            batch = []
        out.extend(item for item in batch if isinstance(item, dict))
        if len(batch) < _PER_PAGE:
            break
    return out


def _fetch_check_runs(api: Any, repo: str, head_sha: str, cfg: UnconfirmedConfig) -> list[dict[str, Any]]:
    """Check-runs exact SHA (постранично, до ``limits.max_pages``)."""
    out: list[dict[str, Any]] = []
    if cfg.max_pages <= 0:
        return out
    total: int | None = None
    for page in range(1, cfg.max_pages + 1):
        path = (
            f"/repos/{repo}/commits/{head_sha}/check-runs"
            f"?per_page={_PER_PAGE}&page={page}"
        )
        payload = _api_get(api, path, cfg.request_timeout)
        if isinstance(payload, Mapping):
            raw = payload.get("check_runs")
            batch = list(raw) if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) else []
            count = payload.get("total_count")
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                total = count
        elif isinstance(payload, Sequence) and not isinstance(payload, (str, bytes)):
            batch = list(payload)
        else:
            batch = []
        out.extend(item for item in batch if isinstance(item, dict))
        if len(batch) < _PER_PAGE:
            break
        if total is not None and len(out) >= total:
            break
    return out


def _latest_statuses(statuses: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """Последний статус на context (по id/updated_at/created_at)."""
    latest: dict[str, Mapping[str, Any]] = {}
    for status in statuses:
        if not isinstance(status, Mapping):
            continue
        name = str(status.get("context") or status.get("name") or "").strip()
        if not name:
            continue
        current = latest.get(name)
        if current is None or _status_sort_key(status) >= _status_sort_key(current):
            latest[name] = status
    return latest


def _status_sort_key(status: Mapping[str, Any]) -> tuple[int, str, str]:
    raw_id = status.get("id")
    try:
        ident = int(raw_id) if raw_id is not None and not isinstance(raw_id, bool) else -1
    except (TypeError, ValueError):
        ident = -1
    updated = str(status.get("updated_at") or status.get("created_at") or "")
    created = str(status.get("created_at") or "")
    return (ident, updated, created)


def _review_sort_key(run: Mapping[str, Any]) -> tuple[int, str, str]:
    raw_id = run.get("id")
    try:
        ident = int(raw_id) if raw_id is not None and not isinstance(raw_id, bool) else -1
    except (TypeError, ValueError):
        ident = -1
    started = str(run.get("started_at") or run.get("completed_at") or "")
    completed = str(run.get("completed_at") or "")
    return (ident, started, completed)


def _review_excerpt(run: Mapping[str, Any]) -> str:
    output = run.get("output")
    if not isinstance(output, Mapping):
        return ""
    parts = [
        str(output.get("title") or "").strip(),
        str(output.get("summary") or "").strip(),
    ]
    text = " — ".join(part for part in parts if part)
    return " ".join(text.split())[:160]


# ------------------------------------------------------------------ self-check
def _verification(
    cfg: UnconfirmedConfig,
    reproduced: bool | None,
    evidence: str,
    *,
    api: Any = None,
    error: str = "",
    merge_state: str = "",
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "reproduced": reproduced,
        "has_merge_access": bool(cfg.has_merge_access),
        "evidence": _mask_text(
            evidence, cfg.evidence_limit, api=api, neutralize=True
        ),
    }
    if merge_state:
        # Детерминированный факт состояния PR (см. unconfirmed_triage):
        # отличает merged от closed-без-merge; сильнее reproduced.
        data["pr_merge_state"] = merge_state
    if error:
        data["error"] = _mask_text(
            error, min(cfg.evidence_limit, 240), api=api, neutralize=True
        )
    return data


def _pr_merged_flag(pr: Mapping[str, Any]) -> bool | None:
    """Тройственное состояние merge из payload PR: True / False / None.

    GitHub REST отдаёт для смерженного PR ``state=closed``, ``merged=true``
    и непустой ``merged_at``; для закрытого без merge — ``merged=false``,
    ``merged_at=null``. Правила:
    * ``merged is True`` -> True;
    * ``merged is False`` -> False, кроме противоречия с непустым
      ``merged_at`` (тогда None -> keep, fail-closed);
    * ``merged`` не булев (нет поля/строка/число) -> доверяем только
      непустому ``merged_at`` (True), иначе None (неясно -> keep).
    """
    merged = pr.get("merged")
    merged_at = pr.get("merged_at")
    has_merged_at = isinstance(merged_at, str) and bool(merged_at.strip())
    if merged is True:
        return True
    if merged is False:
        return None if has_merged_at else False
    if merged is None and has_merged_at:
        return True
    return None


def _live_head_health(
    api: Any,
    cfg: UnconfirmedConfig,
    marker: Marker,
    live_head: str,
    mergeable: Any,
    mergeable_state: str,
) -> tuple[bool | None, str]:
    """Здоровье ЖИВОГО head PR после сдвига head: ``(reproduced, detail)``.

    Те же правила доверия, что и на exact-head пути: healthy/failure
    mergeable states из конфига, доверенные создатели commit-status,
    доверенный check-run meta-review на exact live head. Полностью здоровый
    live head -> ``False``; подтверждённый сбой -> ``True``; всё неполное,
    pending, отсутствующее или API-ошибка -> ``None`` (keep, fail-closed;
    различие только в тексте evidence).
    """
    if not live_head:
        return None, "live head missing"
    if mergeable is False:
        return (
            True,
            f"unmergeable: mergeable=false mergeable_state={mergeable_state or 'unknown'}",
        )
    if mergeable_state and mergeable_state in cfg.failure_mergeable_states:
        return True, f"unmergeable: mergeable_state={mergeable_state}"
    if mergeable is not True:
        return (
            None,
            f"mergeable unknown: mergeable={mergeable!r} "
            f"mergeable_state={mergeable_state or 'unknown'}",
        )
    if mergeable_state and mergeable_state not in cfg.healthy_mergeable_states:
        return None, f"mergeable_state not healthy: {mergeable_state}"

    try:
        statuses = _fetch_statuses(api, marker.repo, live_head, cfg)
    except Exception as exc:  # noqa: BLE001 — fail-closed: keep
        return None, f"commit statuses read failed: {type(exc).__name__}"
    latest = _latest_statuses(statuses)
    allowed_creators = {item.casefold() for item in cfg.status_creators if item}
    for context in cfg.required_statuses:
        status = latest.get(context)
        if status is None or not _trusted_status(
            status, marker.repo, live_head, allowed_creators
        ):
            return None, f"required status {context} missing or untrusted"
        value = str(status.get("state") or "").strip().lower()
        if value == "success":
            continue
        if value in ("failure", "error"):
            return True, f"required status {context}={value}"
        return None, f"required status {context}={value or 'missing'}"

    try:
        runs = _fetch_check_runs(api, marker.repo, live_head, cfg)
    except Exception as exc:  # noqa: BLE001 — fail-closed: keep
        return None, f"check-runs read failed: {type(exc).__name__}"
    review_runs: list[Mapping[str, Any]] = []
    for run in runs:
        if not isinstance(run, Mapping):
            continue
        if str(run.get("name") or "").strip() != cfg.meta_review_check:
            continue
        # Доверие как на exact-head пути: только exact live head и
        # verify-репозиторий + allowlist app.id.
        run_head = str(run.get("head_sha") or "").strip().lower()
        if not run_head or run_head != live_head:
            continue
        if not cfg.review_repo or not _trusted_check_run(
            run,
            cfg.review_repo,
            live_head,
            set(cfg.reviewer_app_ids),
        ):
            continue
        review_runs.append(run)
    if not review_runs:
        return None, f"{cfg.meta_review_check} check-run missing or untrusted"
    latest_review = max(review_runs, key=_review_sort_key)
    review_status = str(latest_review.get("status") or "").strip().lower()
    review_conclusion = str(latest_review.get("conclusion") or "").strip().lower()
    if review_status != "completed":
        return None, f"{cfg.meta_review_check} status={review_status or 'missing'}"
    if review_conclusion != "success":
        excerpt = _review_excerpt(latest_review)
        suffix = f" ({excerpt})" if excerpt else ""
        return (
            True,
            f"{cfg.meta_review_check} conclusion={review_conclusion or 'unknown'}{suffix}",
        )

    required = ",".join(cfg.required_statuses) or "-"
    return (
        False,
        f"live head healthy: mergeable_state={mergeable_state or 'clean'}, "
        f"statuses[{required}]=success, {cfg.meta_review_check}=success",
    )


def self_check(api: Any, cfg: UnconfirmedConfig, marker: Marker) -> dict[str, Any]:
    """Самопроверка unconfirmed-issue -> verification для ``plan_transition``.

    Правила ``reproduced`` описаны в docstring модуля. Любая API-ошибка
    чтения -> ``reproduced=None`` (``keep``), evidence/error маскируются.
    При ``has_merge_access=False`` (дефолт) и для класса ``owner``/``content``
    PR-чтения не выполняются вовсе.
    """
    ref = f"{marker.repo}#{marker.pr}"
    head12 = marker.head_sha[:12]
    cls = marker.error_class
    if cls == OWNER_CLASS:
        return _verification(
            cfg,
            None,
            f"class=owner: {ref} @ {head12}; self-check PR не требуется, нужен владелец",
            api=api,
        )
    if cls == "content":
        return _verification(
            cfg,
            None,
            f"class=content: {ref} @ {head12}; no-issue путь, самопроверка PR не требуется",
            api=api,
        )
    if not cfg.has_merge_access:
        return {
            "reproduced": None,
            "has_merge_access": False,
            "evidence": _mask_text(
                f"has_merge_access=false: самопроверка {ref} @ {head12} "
                f"(class={cls}) пропущена, мутаций нет",
                cfg.evidence_limit,
                api=api,
                neutralize=True,
            ),
        }

    # 1) Живое состояние PR: GET /repos/{owner}/{repo}/pulls/{num}.
    try:
        pr = _api_get(
            api,
            f"/repos/{marker.repo}/pulls/{marker.pr}",
            cfg.request_timeout,
        )
    except Exception as exc:  # noqa: BLE001 — fail-closed: keep без мутаций
        message = f"PR read failed for {ref}: {type(exc).__name__}"
        return _verification(
            cfg,
            None,
            message,
            api=api,
            error=_safe_error(exc, cfg, api),
        )
    if not isinstance(pr, Mapping):
        return _verification(
            cfg,
            None,
            f"PR payload invalid for {ref}",
            api=api,
            error="invalid PR payload",
        )

    state = str(pr.get("state") or "").strip().lower()
    head_obj = pr.get("head") if isinstance(pr.get("head"), Mapping) else {}
    live_head = str(head_obj.get("sha") or pr.get("head_sha") or "").strip().lower()
    merged_flag = _pr_merged_flag(pr)
    if state != "open":
        if merged_flag is True:
            # PR смержен: инфраструктурная жалоба снята merge'ом -> drop,
            # redispatch не нужен (PR уже в main).
            return _verification(
                cfg,
                False,
                f"PR {ref} state={state or 'missing'} merged, "
                f"marker_head={head12}: проблема снята merge'ом",
                api=api,
                merge_state=PR_MERGE_MERGED,
            )
        if merged_flag is False:
            # Закрыт без merge: здорового открытого PR нет, но подтверждать
            # сбой нечем -> keep без мутаций (confirm запрещён).
            return _verification(
                cfg,
                None,
                f"PR {ref} state={state or 'missing'} closed without merge "
                f"(merged=false), marker_head={head12}: здорового PR нет, "
                f"но и сбой не подтверждён",
                api=api,
                merge_state=PR_MERGE_CLOSED_UNMERGED,
            )
        return _verification(
            cfg,
            None,
            f"PR {ref} state={state or 'missing'} (not open), merge-статус "
            f"неясен (merged={pr.get('merged')!r}), marker_head={head12}",
            api=api,
            merge_state=PR_MERGE_CLOSED_UNKNOWN,
        )
    if merged_flag is True:
        # Противоречие: state=open, но payload помечен merged -> keep.
        return _verification(
            cfg,
            None,
            f"PR {ref} state=open but merged=true (inconsistent payload), "
            f"marker_head={head12}",
            api=api,
            merge_state=PR_MERGE_INCONSISTENT,
        )
    if live_head != marker.head_sha:
        # Head ушёл (штатный rebuild): здоровье пере-оценивается на ЖИВОМ
        # head; подтверждать stale-сигнал только фактом сдвига нельзя.
        moved_mergeable = pr.get("mergeable")
        moved_mergeable_state = str(pr.get("mergeable_state") or "").strip().lower()
        live_reproduced, live_detail = _live_head_health(
            api,
            cfg,
            marker,
            live_head,
            moved_mergeable,
            moved_mergeable_state,
        )
        prefix = (
            f"head moved for {ref}: marker={head12} "
            f"live={(live_head[:12] or 'missing')}"
        )
        if live_reproduced is False:
            evidence = f"{prefix}; {live_detail}"
        elif live_reproduced is True:
            evidence = f"{prefix}; live head failing: {live_detail}"
        else:
            evidence = f"{prefix}; live head health incomplete: {live_detail}"
        return _verification(cfg, live_reproduced, evidence, api=api)

    mergeable = pr.get("mergeable")
    mergeable_state = str(pr.get("mergeable_state") or "").strip().lower()
    if mergeable is False:
        return _verification(
            cfg,
            True,
            f"unmergeable {ref} @ {head12}: mergeable=false "
            f"mergeable_state={mergeable_state or 'unknown'}",
            api=api,
        )
    if mergeable_state and mergeable_state in cfg.failure_mergeable_states:
        return _verification(
            cfg,
            True,
            f"unmergeable {ref} @ {head12}: mergeable_state={mergeable_state}",
            api=api,
        )
    if mergeable is not True:
        return _verification(
            cfg,
            None,
            f"mergeable unknown for {ref} @ {head12}: "
            f"mergeable={mergeable!r} mergeable_state={mergeable_state or 'unknown'}",
            api=api,
        )
    if mergeable_state and mergeable_state not in cfg.healthy_mergeable_states:
        return _verification(
            cfg,
            None,
            f"mergeable_state not healthy for {ref} @ {head12}: {mergeable_state}",
            api=api,
        )

    # 2) Обязательные commit-statuses на exact head.
    try:
        statuses = _fetch_statuses(api, marker.repo, marker.head_sha, cfg)
    except Exception as exc:  # noqa: BLE001 — fail-closed
        return _verification(
            cfg,
            None,
            f"commit statuses read failed for {ref} @ {head12}: {type(exc).__name__}",
            api=api,
            error=_safe_error(exc, cfg, api),
        )
    latest = _latest_statuses(statuses)
    allowed_creators = {item.casefold() for item in cfg.status_creators if item}
    for context in cfg.required_statuses:
        status = latest.get(context)
        if status is None or not _trusted_status(
            status, marker.repo, marker.head_sha, allowed_creators
        ):
            return _verification(
                cfg,
                None,
                f"required status {context} missing or untrusted for {ref} @ {head12}",
                api=api,
            )
        value = str(status.get("state") or "").strip().lower()
        if value == "success":
            continue
        if value in ("failure", "error"):
            return _verification(
                cfg,
                True,
                f"required status {context}={value} for {ref} @ {head12}",
                api=api,
            )
        return _verification(
            cfg,
            None,
            f"required status {context}={value or 'missing'} for {ref} @ {head12}",
            api=api,
        )

    # 3) Вердикт meta-review (check-run) на exact head.
    try:
        runs = _fetch_check_runs(api, marker.repo, marker.head_sha, cfg)
    except Exception as exc:  # noqa: BLE001 — fail-closed
        return _verification(
            cfg,
            None,
            f"check-runs read failed for {ref} @ {head12}: {type(exc).__name__}",
            api=api,
            error=_safe_error(exc, cfg, api),
        )
    review_runs: list[Mapping[str, Any]] = []
    for run in runs:
        if not isinstance(run, Mapping):
            continue
        if str(run.get("name") or "").strip() != cfg.meta_review_check:
            continue
        # Доверие как у merge-гейта: exact head_sha (без него не доверяем),
        # details_url строго из verify-репозитория, numeric app.id из allowlist.
        run_head = str(run.get("head_sha") or "").strip().lower()
        if not run_head or run_head != marker.head_sha:
            continue
        if not cfg.review_repo or not _trusted_check_run(
            run,
            cfg.review_repo,
            marker.head_sha,
            set(cfg.reviewer_app_ids),
        ):
            continue
        review_runs.append(run)
    if not review_runs:
        return _verification(
            cfg,
            None,
            f"{cfg.meta_review_check} check-run missing or untrusted for {ref} @ {head12}",
            api=api,
        )
    latest_review = max(review_runs, key=_review_sort_key)
    review_status = str(latest_review.get("status") or "").strip().lower()
    review_conclusion = str(latest_review.get("conclusion") or "").strip().lower()
    if review_status != "completed":
        return _verification(
            cfg,
            None,
            f"{cfg.meta_review_check} status={review_status or 'missing'} for {ref} @ {head12}",
            api=api,
        )
    if review_conclusion != "success":
        excerpt = _review_excerpt(latest_review)
        detail = f" ({excerpt})" if excerpt else ""
        return _verification(
            cfg,
            True,
            f"{cfg.meta_review_check} conclusion={review_conclusion or 'unknown'} "
            f"for {ref} @ {head12}{detail}",
            api=api,
        )

    required = ",".join(cfg.required_statuses) or "-"
    return _verification(
        cfg,
        False,
        f"PR {ref} @ {head12} healthy: open, head matches, "
        f"mergeable_state={mergeable_state or 'clean'}, "
        f"statuses[{required}]=success, {cfg.meta_review_check}=success",
        api=api,
    )


# --------------------------------------------------------------------- apply
@dataclass
class Outcome:
    issue: int
    action: str = "noop"
    reason: str = ""
    mutated: bool = False
    commented: bool = False
    redispatched: bool = False
    pr_label_removed: bool = False
    pr_label_warning: str = ""
    error: str = ""


@dataclass
class CycleReport:
    scanned: int = 0
    outcomes: list[Outcome] = field(default_factory=list)
    fatal_error: str = ""

    @property
    def exit_code(self) -> int:
        if self.fatal_error:
            return 1
        return 1 if any(outcome.error for outcome in self.outcomes) else 0


def _label_names(raw: Any) -> list[str]:
    names: list[str] = []
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return names
    for item in raw:
        name = item.get("name") if isinstance(item, Mapping) else item
        if isinstance(name, str):
            name = name.strip()
            if name and name not in names:
                names.append(name)
    return names


def _ensure_label(api: Any, repo: str, name: str) -> None:
    ensure = getattr(api, "ensure_label", None)
    if callable(ensure):
        ensure(repo, name)


def _update_labels(
    api: Any,
    core_repo: str,
    number: int,
    current: list[str],
    add: Sequence[str],
    remove: Sequence[str],
) -> bool:
    """Атомарно заменить набор лейблов (PATCH issue) по transition плану."""
    result = [label for label in current if label not in set(remove)]
    for label in add:
        if label not in result:
            result.append(label)
    if result == current:
        return False
    update = getattr(api, "update_issue", None)
    if callable(update):
        update(core_repo, number, labels=result)
        return True
    if add and hasattr(api, "add_labels"):
        api.add_labels(core_repo, number, list(add))
    for label in remove:
        if hasattr(api, "remove_label"):
            api.remove_label(core_repo, number, label)
    return True


def _normalize_comment_body(value: Any) -> str:
    """Каноническая форма тела комментария для структурного exact-match dedup.

    Не fuzzy-match: только удаление NUL, унификация переводов строк и
    хвостовых пробелов. Любое изменение evidence/заголовка/класса меняет
    нормализованное тело и приводит к публикации нового комментария.
    """
    if not isinstance(value, str):
        return ""
    text = value.replace("\x00", "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in text.strip().split("\n"))


def _fetch_issue_comments_bounded(
    api: Any, core_repo: str, number: int, cfg: UnconfirmedConfig
) -> list[Mapping[str, Any]]:
    """Комментарии issue для dedup-скана: не больше ``limits.max_pages`` страниц."""
    if cfg.max_pages <= 0:
        return []
    reader = getattr(api, "issue_comments", None)
    # Приоритет bounded-чтения: issue_comments(max_pages=...) либо GET с
    # per_page/page не больше limits.max_pages; безлимитный обход запрещён.
    getter = getattr(api, "get", None)
    if callable(reader) and not callable(getter):
        try:
            existing = reader(core_repo, number, max_pages=cfg.max_pages) or []
        except TypeError as exc:
            if "max_pages" not in str(exc) and "keyword" not in str(exc):
                raise
            raise HarnessError(
                "unconfirmed-wiring: comments API не поддерживает лимит страниц"
            ) from exc
        if not isinstance(existing, Sequence) or isinstance(existing, (str, bytes)):
            raise HarnessError("unconfirmed-wiring: некорректный ответ comments API")
        return [item for item in existing if isinstance(item, Mapping)]
    if callable(reader) and callable(getter):
        # Реальный GitHub.issue_comments принимает max_pages; фейки без него
        # не должны обходить лимит страниц — уходим на bounded GET.
        try:
            existing = reader(core_repo, number, max_pages=cfg.max_pages)
        except TypeError:
            existing = None
        if existing is not None:
            existing = existing or []
            if not isinstance(existing, Sequence) or isinstance(existing, (str, bytes)):
                raise HarnessError("unconfirmed-wiring: некорректный ответ comments API")
            return [item for item in existing if isinstance(item, Mapping)]
    if not callable(getter):
        raise HarnessError("unconfirmed-wiring: comments API недоступен")
    out: list[Mapping[str, Any]] = []
    for page in range(1, cfg.max_pages + 1):
        path = (
            f"/repos/{core_repo}/issues/{number}/comments"
            f"?per_page={_PER_PAGE}&page={page}"
        )
        payload = _api_get(api, path, cfg.request_timeout)
        if isinstance(payload, Mapping):
            raw = payload.get("comments")
            if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
                raise HarnessError("unconfirmed-wiring: некорректный ответ comments API")
            batch = list(raw)
        elif isinstance(payload, Sequence) and not isinstance(payload, (str, bytes)):
            batch = list(payload)
        else:
            raise HarnessError("unconfirmed-wiring: некорректный ответ comments API")
        out.extend(item for item in batch if isinstance(item, Mapping))
        if len(batch) < _PER_PAGE:
            break
    return out


def _post_escalate_comment_once(
    api: Any,
    core_repo: str,
    number: int,
    body: str,
    cfg: UnconfirmedConfig,
    marker: Marker,
) -> bool:
    """Опубликовать escalate-комментарий, если идентичного ещё нет.

    Сигнатура структурная: точное нормализованное тело, которое детерминированно
    строится из маркера issue (ref, exact head, class) и evidence. Скан ограничен
    ``limits.max_pages`` страницами; ошибка чтения пробрасывается вызывающему
    (fail-safe: комментарий не публикуется).
    """
    wanted = _normalize_comment_body(body)
    if not wanted:
        api.comment(core_repo, number, body)
        return True
    existing = _fetch_issue_comments_bounded(api, core_repo, number, cfg)
    for item in existing:
        if _normalize_comment_body(item.get("body")) == wanted:
            note = _mask_text(
                f"unconfirmed-wiring: issue #{number} escalate: идентичный комментарий уже есть "
                f"({marker.repo}#{marker.pr} @ {marker.head_sha[:12]}, class={marker.error_class})"
                " — пропуск (dedup)",
                min(cfg.evidence_limit, 240),
                api=api,
            )
            _log(note)
            return False
    api.comment(core_repo, number, body)
    return True


def remove_pr_unconfirmed_label(
    api: Any, cfg: UnconfirmedConfig, marker: Marker
) -> tuple[bool, str]:
    """Best-effort снять ярлык PR ``pr_unconfirmed`` (drop).

    Возвращает ``(removed, warning)``. 404 (ярлыка уже нет) -- штатный noop
    (``GitHub.remove_label`` сам глотает 404; фейки могут бросить
    ``GitHubError(404)`` -- тоже ok). Любая другая ошибка НЕ прерывает
    переход: issue-мутации уже выполнены, возвращается redacted warning.
    """
    label = str(cfg.pr_unconfirmed_label or "").strip()
    if not label:
        return False, ""
    remover = getattr(api, "remove_label", None)
    if not callable(remover):
        return False, ""
    try:
        remover(marker.repo, marker.pr, label)
    except HarnessError as exc:
        status = getattr(exc, "status", None)
        if status == 404:
            return True, ""
        safe = _mask_text(
            f"PR label {label!r} не снят с {marker.repo}#{marker.pr} "
            f"(HTTP {status or 'error'}): {str(exc) or type(exc).__name__}",
            min(cfg.evidence_limit, 240),
            api=api,
        )
        return False, safe
    except Exception as exc:  # noqa: BLE001 — best-effort: issue-переход важнее
        safe = _mask_text(
            f"PR label {label!r} не снят с {marker.repo}#{marker.pr}: "
            f"{type(exc).__name__}: {str(exc)}",
            min(cfg.evidence_limit, 240),
            api=api,
        )
        return False, safe
    return True, ""


def redispatch_pr(api: Any, cfg: UnconfirmedConfig, marker: Marker) -> dict[str, Any]:
    """Сигнал возврата PR в merge-гейт (repository_dispatch, НЕ merge).

    Событие и target — из конфига (``unconfirmed.redispatch``). Payload
    минимальный: ``repo``/``pr``/``head_sha`` + дублирующий ``repository``
    для строгого валидатора merge-train (неизвестные ему поля игнорируются;
    решений по payload train не принимает — заново читает API).
    """
    target = str(cfg.redispatch_target or "").strip()
    event_type = str(cfg.redispatch_event or "").strip()
    if not target or not REPO_RE.fullmatch(target):
        raise HarnessError("unconfirmed: redispatch target не настроен")
    if not event_type:
        raise HarnessError("unconfirmed: redispatch event_type не настроен")
    payload = {
        "event_type": event_type,
        "client_payload": {
            "repo": marker.repo,
            "repository": marker.repo,
            "pr": marker.pr,
            "head_sha": marker.head_sha,
        },
    }
    api.post(f"/repos/{target}/dispatches", payload)
    return payload


def apply_transition(
    api: Any,
    core_repo: str,
    issue: Mapping[str, Any],
    plan: TransitionPlan,
    cfg: UnconfirmedConfig,
    marker: Marker,
) -> Outcome:
    """Применить ``TransitionPlan`` к issue (fail-closed на каждом шаге)."""
    number = int(issue["number"])
    if plan.action in ("noop", "keep"):
        return Outcome(number, plan.action, plan.reason)
    if plan.action == "escalate":
        if not plan.comment:
            return Outcome(number, "escalate", plan.reason, mutated=False, commented=False)
        try:
            commented = _post_escalate_comment_once(
                api, core_repo, number, plan.comment, cfg, marker
            )
        except Exception as exc:  # noqa: BLE001 — fail-safe: не спамить при сбое чтения
            safe = _safe_error(exc, cfg, api)
            _log(
                f"unconfirmed-wiring: issue #{number} escalate: чтение комментариев "
                f"не удалось ({safe}) — комментарий пропущен (fail-safe)"
            )
            return Outcome(
                number,
                "escalate",
                plan.reason,
                mutated=False,
                commented=False,
                error=safe,
            )
        return Outcome(
            number, "escalate", plan.reason, mutated=False, commented=commented
        )
    if plan.action not in ("confirm", "drop"):
        return Outcome(number, "noop", "неизвестное действие плана — fail-closed")

    current = _label_names(issue.get("labels"))
    redispatched = False
    if plan.action == "drop" and cfg.redispatch_enabled and plan.redispatch:
        # Redispatch ДО мутаций issue: сбой API не оставляет issue в
        # полупереходном состоянии, следующий прогон повторит попытку.
        # Для уже смерженного PR plan.redispatch=False (см. plan_transition).
        redispatch_pr(api, cfg, marker)
        redispatched = True

    for label in plan.add_labels:
        _ensure_label(api, core_repo, label)
    mutated = _update_labels(
        api,
        core_repo,
        number,
        current,
        plan.add_labels,
        plan.remove_labels,
    )

    if plan.comment:
        api.comment(core_repo, number, plan.comment)

    if plan.close:
        update = getattr(api, "update_issue", None)
        close_reason = plan.close_reason or DROP_CLOSE_REASON
        if callable(update):
            update(core_repo, number, state="closed", state_reason=close_reason)
        else:  # pragma: no cover - фолбэк для минимальных фейков
            api.patch(
                f"/repos/{core_repo}/issues/{number}",
                {"state": "closed", "state_reason": close_reason},
            )
        mutated = True

    # Ярлык PR (план 1.2): только drop снимает его (PR возвращается в
    # merge-гейт). Confirm оставляет ярлык на PR: issue идёт штатным циклом,
    # PR ждёт — это документированное поведение. Снятие best-effort: ошибка
    # не откатывает уже применённый переход issue и не роняет цикл.
    pr_label_removed = False
    pr_label_warning = ""
    if plan.action == "drop":
        pr_label_removed, pr_label_warning = remove_pr_unconfirmed_label(
            api, cfg, marker
        )
        if pr_label_warning:
            _log(
                f"unconfirmed-wiring: issue #{number} drop: PR-label warning: "
                f"{pr_label_warning}"
            )
    return Outcome(
        number,
        plan.action,
        plan.reason,
        mutated=mutated,
        commented=bool(plan.comment),
        redispatched=redispatched,
        pr_label_removed=pr_label_removed,
        pr_label_warning=pr_label_warning,
    )


# --------------------------------------------------------------------- cycle
def process_issue(
    api: Any,
    core_repo: str,
    issue: Mapping[str, Any],
    cfg: UnconfirmedConfig,
) -> Outcome:
    """Обработать одно unconfirmed-issue: marker -> self-check -> transition."""
    try:
        number = int(issue.get("number"))  # type: ignore[arg-type]
        if isinstance(issue.get("number"), bool) or number <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return Outcome(0, "noop", "garbage issue number", error="invalid issue number")
    raw_body = issue.get("body")
    marker = parse_marker(raw_body)
    if marker is None:
        _log(f"unconfirmed-wiring: issue #{number} noop: отсутствует/битый маркер")
        return Outcome(number, "noop", "missing or garbage marker")

    raw_labels = issue.get("labels")
    issue_state = {
        "labels": raw_labels if raw_labels is not None else [],
        "state": str(issue.get("state") or "open").strip().lower(),
        "error_class": marker.error_class,
    }
    # Guard'ы плана (closed/confirmed/dropped/content/нет unconfirmed) не
    # требуют сети: если план уже noop при заведомо неполной проверке, PR не
    # читаем и ничего не мутируем.
    gate = plan_transition(
        issue_state, {"reproduced": None, "has_merge_access": False, "evidence": ""}
    )
    if gate.action == "noop":
        _log(f"unconfirmed-wiring: issue #{number} noop: {gate.reason}")
        return Outcome(number, "noop", gate.reason)

    verification = self_check(api, cfg, marker)
    plan = plan_transition(issue_state, verification)
    error = str(verification.get("error") or "")
    if plan.action in ("noop", "keep"):
        if error:
            _log(f"unconfirmed-wiring: issue #{number} {plan.action}: self-check error ({error})")
        else:
            _log(f"unconfirmed-wiring: issue #{number} {plan.action}: {plan.reason}")
        return Outcome(number, plan.action, plan.reason, error=error)

    try:
        outcome = apply_transition(api, core_repo, issue, plan, cfg, marker)
    except Exception as exc:  # noqa: BLE001 — ошибка одного issue не роняет цикл
        safe = _safe_error(exc, cfg, api)
        _log(f"unconfirmed-wiring: issue #{number} action={plan.action} failed: {safe}")
        return Outcome(number, plan.action, plan.reason, error=safe)
    _log(
        f"unconfirmed-wiring: issue #{number} action={outcome.action} "
        f"mutated={outcome.mutated} commented={outcome.commented} "
        f"redispatched={outcome.redispatched} "
        f"pr_label_removed={outcome.pr_label_removed}"
    )
    return outcome


def process_open_issues(
    api: Any, core_repo: str, cfg: UnconfirmedConfig
) -> list[Outcome]:
    """Найти open unconfirmed issue и обработать каждое (ошибки — per-issue)."""
    issues = api.list_issues(
        core_repo,
        labels=cfg.unconfirmed_label,
        state="open",
        limit=cfg.max_issues,
    )
    if not isinstance(issues, list):
        raise HarnessError("unconfirmed-wiring: list_issues вернул не список")
    outcomes: list[Outcome] = []
    for issue in issues[: cfg.max_issues]:
        if not isinstance(issue, Mapping):
            continue
        if issue.get("pull_request"):
            continue
        outcomes.append(process_issue(api, core_repo, issue, cfg))
    return outcomes


def run_cycle(api: Any, core_repo: str, cfg: UnconfirmedConfig) -> CycleReport:
    """Один периодический прогон самопроверки/переходов (fail-closed)."""
    report = CycleReport()
    try:
        outcomes = process_open_issues(api, core_repo, cfg)
    except Exception as exc:  # noqa: BLE001 — чтение списка issue fail-closed
        report.fatal_error = _safe_error(exc, cfg, api)
        _log(f"unconfirmed-wiring: список unconfirmed issue не прочитан: {report.fatal_error}")
        return report
    report.outcomes = outcomes
    report.scanned = len(outcomes)
    _log(
        f"unconfirmed-wiring: scanned={report.scanned} "
        f"actions={[outcome.action for outcome in outcomes]}"
    )
    return report


def main() -> int:
    try:
        core_repo = env("GITHUB_REPOSITORY", required=True)
        cfg = load_config()
        api = GitHub()
        report = run_cycle(api, core_repo, cfg)
    except HarnessError as exc:
        print(
            f"unconfirmed-wiring: failed ({_mask_text(str(exc), 240)})",
            file=sys.stderr,
        )
        return 1
    return report.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
