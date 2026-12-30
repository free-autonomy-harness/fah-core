#!/usr/bin/env python3
"""P1.4: последовательный A/B-батч памяти (baseline vs retrieved) через Actions.

Запускает пары `fah-core` issues против `work / agent` строго
последовательно: baseline agent → publish dry-run → retrieved agent →
publish dry-run. GitHub Actions сам ничего не ждёт и не сравнивает — этот
скрипт держит весь цикл: dispatch, ожидание run, publish, сбор метрик,
запись `ab_batch_report.json`.

Переменные окружения (сохраняются и восстанавливаются в finally, даже при
ошибке — старые значения не затираются безвозвратно):

- ``HARNESS_DRY_RUN`` в issue-репозитории (fah-core): ``true`` по умолчанию
  (publish создаёт PR без merge); ``--no-dry-run`` выставляет ``false``;
- ``HERMES_DISABLED_ROUTES`` в work-репозитории (fah-work): все маршруты
  из цепочки, кроме ``--model-route`` (pin одной модели на пару);
- seed-пин пары: ``--seed`` батча или поле ``seed`` пары в манифесте
  (default None — без пина, прежнее поведение). Пишется одинаково в запись
  пары и в run-записи обеих ног отчёта; разные известные seed ног в
  ``ab_compare`` делают пару несравнимой.

App-токен живёт 1 час и не обязан дожить до конца батча (max_pairs=2,
run 48832128829: токен умер посреди активной фазы, restore упал с 401).
Если workflow передал ``APP_ID`` + ``APP_PRIVATE_KEY``, скрипт сам
перевыпускает installation-токен: JWT (RS256 через openssl, без новых
python-зависимостей) → POST /app/installations/{id}/access_tokens в тех же
трёх репозиториях, что и шаг ``actions/create-github-app-token``. Обновление
проактивное (границы пар + перед restore, если токену больше 45 минут) и
реактивное (401 → свежий токен → ровно один повтор запроса; 401 не
скрывается — при неудаче ошибка отдаётся как есть). Ожидание слота остаётся
отдельным шагом без App-токена и TTL не расходует.

Идемпотентность: отчёт (``--report``) перечитывается перед стартом; пары со
статусом ``done`` пропускаются целиком, режимы (baseline/retrieved) со статусом
``success`` внутри недоделанной пары не перезапускаются. Перезапуск не
дублирует прогоны. У пары хранится ``features_fingerprint`` набора arm-фич:
если конфигурация фич изменилась, пара с прежними прогонами не выдаётся за
новый эксперимент (статус ``feature_mismatch``).

Arm-фичи: ``arm_profiles`` манифеста + опциональное ``arm_features`` у пары
(mapping baseline/retrieved; значение — список фич или имя профиля). Реестр
закрытый (``ARM_FEATURES``): memory_shadow, meta_evo_playbook, memory_lessons,
memory_full, en_prompt, complexity_grading; memory-фичи взаимоисключающие.
Без ``arm_features`` дефолт прежний: baseline=[], retrieved=[memory_lessons]
(dispatch inputs байт-в-байт как раньше). Набор фич превращается в inputs
agent.yml (memory_mode + en_prompt_ru_response/complexity_grading) и пишется
в отчёт (``features``/``arm_inputs``). memory_shadow не меняет prompt — только
предупреждение.

Остановка батча (fail-fast): любой failed agent-run останавливает батч;
429/перегруз/квота провайдера распознаются по meta.json артефакта и дают
статус ``provider_error``. Ни одна неудавшаяся пара не считается выполненной.

Новые пары: секция ``new_pairs`` манифеста + ``--create-issues``. Для каждой
пары скрипт ищет open+closed issue с маркером ``<!-- ab-pair:pairN -->``:
существующие переиспользуются (closed переоткрываются, метки приводятся к
backlog/dry-run/target), недостающие создаются через GitHub API. ``harness:task``
не ставится — обычная очередь A/B-issue не видит. Номера пишутся в
``report["new_pairs"]``, повторный запуск дублей не создаёт.
"""
from __future__ import annotations

import argparse
import base64
import errno
import functools
import hashlib
import json
import math
import os
import re
import stat
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    DEFAULT_API,
    GitHub,
    GitHubError,
    HarnessError,
    MAX_JSON_BYTES,
    canonical_repo,
    issue_labels,
    load_target,
    redact_obj,
    redact_secret_values,
    redact_secrets,
)
from scripts.slot_lease import (  # noqa: E402
    SlotBusyError,
    acquire_slot_lease,
    lease_is_live,
    lease_is_owned,
    lease_ttl_seconds,
    new_holder,
    read_slot_lease,
    release_slot_lease,
)
from scripts.ab_quality import (  # noqa: E402
    compute_valid_pr,
    COST_UNKNOWN,
    file_list_or_none,
    int_or_none,
    patch_stats_from_dir,
    regression_from,
    review_passed_from_sources,
    seed_or_none,
    str_or_none,
    verify_passed_from_sources,
)
from scripts.usage import aggregate  # noqa: E402

DRY_RUN_VAR = "HARNESS_DRY_RUN"
PIN_VAR = "HERMES_DISABLED_ROUTES"
MODES = ("baseline", "retrieved")

# Пределы чтения файлов, которые приходят из окружения/артефактов прогона:
# реальные манифест/отчёт/usage/meta/memory — единицы-десятки КБ. 4 МиБ
# выровнено с scripts.common.MAX_JSON_BYTES (read_json) и
# publish/prepare.MAX_META_BYTES / scripts/usage.MAX_USAGE_FILE_BYTES.
MAX_AB_JSON_BYTES = MAX_JSON_BYTES
# Подпись openssl (RS256, PKCS#1 v1.5) для RSA-2048 — 256 байт; 64 КиБ с
# большим запасом на любой RSA-ключ GitHub App. Сигнатура хэшируется целиком
# или чтение падает fail-closed, префикс никогда не возвращается.
MAX_SIGNATURE_BYTES = 64 * 1024
# O_NOFOLLOW закрывает гонку подмены файла симлинком после lstat-проверки.
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _read_bounded_bytes(path: Path, max_bytes: int) -> bytes:
    """Прочитать обычный файл без следования симлинку и не больше max_bytes.

    Файлы манифеста/отчёта/артефакта могут прийти из checkout/PR: симлинк
    или не обычный файл (каталог/FIFO/устройство) отклоняются до open/read
    (lstat + O_NOFOLLOW + fstat(S_ISREG), как в
    chronicle._read_regular_nofollow / publish/prepare._read_regular_nofollow).
    Превышение размера — OSError(errno.EFBIG) до чтения целиком; повторное
    чтение max_bytes+1 ловит гонку роста после fstat.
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
    return raw


def _read_bounded_text(path: Path, max_bytes: int = MAX_AB_JSON_BYTES) -> str:
    """UTF-8 текст через _read_bounded_bytes (ошибки — OSError/UnicodeDecodeError)."""
    return _read_bounded_bytes(path, max_bytes).decode("utf-8")

# Реестр arm-фич: закрытый словарь «имя фичи -> что она включает в agent.yml».
# memory_mode остаётся единственным memory-input: memory-фичи взаимоисключающие,
# не-memory фичи добавляют свои inputs рядом. Фича без реального input'а в
# agent.yml сюда не попадает (fail-closed: неизвестное имя = HarnessError).
ARM_FEATURES: dict[str, dict[str, Any]] = {
    "memory_shadow": {"memory_mode": "shadow", "agent_inputs": {}},
    "meta_evo_playbook": {"memory_mode": "playbook", "agent_inputs": {}},
    "memory_lessons": {"memory_mode": "retrieved", "agent_inputs": {}},
    "memory_full": {"memory_mode": "full", "agent_inputs": {}},
    "en_prompt": {"memory_mode": None, "agent_inputs": {"en_prompt_ru_response": "on"}},
    "complexity_grading": {"memory_mode": None, "agent_inputs": {"complexity_grading": "on"}},
}
MEMORY_FEATURES = frozenset(
    name for name, spec in ARM_FEATURES.items() if spec.get("memory_mode")
)
# Дефолт без arm_features сохраняет текущее поведение батча: baseline без
# memory-секций, retrieved = memory_lessons (memory_mode=retrieved).
DEFAULT_ARM_FEATURES: dict[str, tuple[str, ...]] = {
    "baseline": (),
    "retrieved": ("memory_lessons",),
}
#: Input'ы agent.yml, которыми управляют arm-фичи (для записи arm_inputs).
ARM_INPUT_KEYS = ("memory_mode", "en_prompt_ru_response", "complexity_grading")
#: Пустой набор фич = голый harness (prompt без memory-секций).
BARE_MEMORY_MODE = "baseline"

# Метки A/B-issue: backlog — парковка, dry-run — обычный dispatch НЕ должен
# подхватить задачу. harness:task здесь запрещён: A/B гоняется только батчем.
AB_LABELS = ("harness:backlog", "harness:dry-run")
QUEUE_LABELS = ("harness:task", "harness:continue")
PAIR_MARKER_TEMPLATE = "<!-- ab-pair:{pair} -->"
PAIR_MARKER_RE = re.compile(r"<!--\s*ab-pair:([A-Za-z0-9_.-]+)\s*-->")
# Opt-in на FreeLLMAPI: строка `llm: freellmapi` в теле issue (тот же формат
# понимает core/dispatch). A/B передаёт llm явно во входе agent.yml; маркер
# в теле нужен для обычной очереди и для новых issue, созданных батчем.
LLM_MARKER = "llm: freellmapi"
LLM_MARKER_RE = re.compile(r"^\s*`?llm:\s*freellmapi`?\s*$", re.IGNORECASE | re.MULTILINE)
LLM_CHOICES = ("", "freellmapi")


def normalize_llm(value: object) -> str:
    llm = str(value or "").strip().lower()
    if llm not in LLM_CHOICES:
        raise HarnessError(f"llm должен быть одним из {LLM_CHOICES}, получено: {value!r}")
    return llm


def pair_llm(pair: dict[str, Any], default: str = "") -> str:
    """llm пары: поле llm у пары важнее --llm батча."""
    return normalize_llm(pair.get("llm") or default)


def normalize_seed(value: object) -> int | None:
    """Seed пина: int (0 валиден) или None; мусор — ошибка конфигурации."""
    if value is None or value == "":
        return None
    result = seed_or_none(value)
    if result is None:
        raise HarnessError(f"seed должен быть целым числом, получено: {value!r}")
    return result


def pair_seed(pair: dict[str, Any], default: object = None) -> int | None:
    """seed пары: поле seed у пары важнее --seed/seed батча (default None)."""
    raw = pair.get("seed")
    if raw is None:
        raw = default
    return normalize_seed(raw)


def usage_file_has_cost(path: object) -> bool:
    """В usage-JSON есть явная неотрицательная числовая цена (aggregate молча делает 0.0)."""
    name = str_or_none(path)
    if name is None:
        return False
    try:
        data = json.loads(_read_bounded_text(Path(name)))
    except (OSError, ValueError, RecursionError):
        return False
    if not isinstance(data, dict):
        return False
    for key in ("estimated_cost", "estimated_cost_usd"):
        value = data.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            # OverflowError — огромный int из JSON (309+ цифр): это мусор.
            continue
        if not math.isfinite(number):
            # NaN/Infinity из json.loads: aggregate такую цену тоже не берёт
            # (row cost = None), поэтому known-ценой она не считается.
            continue
        if number < 0:
            # Отрицательная цена не стоимость: aggregate тоже даёт None.
            continue
        return True
    return False


def usage_cost_usd(report: dict[str, Any]) -> float | str:
    """Known-стоимость usage-отчёта или COST_UNKNOWN.

    ``usage.aggregate`` подставляет 0.0, когда цены в usage-файле нет, поэтому
    одних rows/totals недостаточно: total known только если цена есть в каждом
    usage-файле (иначе это нижняя граница, а не стоимость). Явный 0.0 остаётся
    known-ценой. Нефинитный или отрицательный totals (переполнение суммы,
    старый отчёт с inf/NaN, цена < 0) тоже COST_UNKNOWN: это не стоимость.
    """
    rows = report.get("rows") or []
    if not rows:
        return COST_UNKNOWN
    if not all(
        isinstance(row, dict) and usage_file_has_cost(row.get("file"))
        for row in rows
    ):
        return COST_UNKNOWN
    totals = report.get("totals") or {}
    total = totals.get("estimated_cost_usd")
    if total is None or isinstance(total, bool):
        return COST_UNKNOWN
    try:
        value = float(total)
    except (TypeError, ValueError, OverflowError):
        return COST_UNKNOWN
    if not math.isfinite(value) or value < 0:
        # Переполнение суммы конечных цен (или старый отчёт с inf/NaN):
        # не пропускаем нефинитную стоимость наружу. Отрицательный итог —
        # не стоимость: cost_usd никогда не -1.
        return COST_UNKNOWN
    return round(value, 6)


def ensure_llm_marker(body: str, llm: str) -> str:
    if not llm:
        return body
    if LLM_MARKER_RE.search(body or ""):
        return body
    return body.rstrip() + "\n\n" + LLM_MARKER + "\n"


def default_arm_features(mode: str) -> list[str]:
    """Дефолтный набор фич arm'а: baseline=[] / retrieved=[memory_lessons]."""
    return list(DEFAULT_ARM_FEATURES.get(mode, ()))


def normalize_arm_features(
    value: object,
    profiles: dict[str, Any] | None = None,
    *,
    where: str = "arm_features",
) -> list[str]:
    """Нормализовать arm-фичи: список имён или имя профиля → список фич.

    - ``None`` → ``[]`` (вызывающий сам решает про дефолт arm'а);
    - имя профиля (строка или элемент списка) раскрывается из ``profiles``;
      имена фич зарезервированы и важнее одноимённого профиля;
    - закрытый словарь ``ARM_FEATURES``: неизвестное имя → HarnessError
      со списком допустимых имён;
    - memory-фичи взаимоисключающие (не более одной), дубликаты схлопываются.
    """
    if value is None:
        return []
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)):
        raise HarnessError(
            f"{where}: ожидается список фич или имя профиля, получено {value!r}"
        )
    features: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise HarnessError(f"{where}: имя фичи должно быть строкой, получено {item!r}")
        name = item.strip()
        if not name:
            continue
        if name in ARM_FEATURES:
            names = [name]
        elif profiles and name in profiles:
            # Профиль раскрывается без вложенных профилей: значение профиля —
            # список фич, а не другое имя профиля (циклов быть не может).
            names = list(profiles[name])
        else:
            allowed = ", ".join(sorted(set(ARM_FEATURES) | set(profiles or {})))
            raise HarnessError(
                f"{where}: неизвестная arm-фича/профиль {name!r}; допустимые: {allowed}"
            )
        for feature in names:
            if feature not in ARM_FEATURES:
                raise HarnessError(
                    f"{where}: неизвестная arm-фича {feature!r}; допустимые: "
                    + ", ".join(sorted(ARM_FEATURES))
                )
            if feature not in features:
                features.append(feature)
    memory = [name for name in features if name in MEMORY_FEATURES]
    if len(memory) > 1:
        raise HarnessError(
            f"{where}: memory-фичи взаимоисключающие (не более одной): {', '.join(memory)}"
        )
    return features


def normalize_pair_features(
    value: object,
    profiles: dict[str, Any] | None = None,
    *,
    where: str = "arm_features",
) -> dict[str, list[str]]:
    """``arm_features`` пары: mapping baseline/retrieved → нормализованные списки.

    Возвращает только явно заданные arm'ы: отсутствующий arm получает дефолт
    (baseline=[] / retrieved=[memory_lessons]) в ``pair_features``.
    """
    if not isinstance(value, dict):
        raise HarnessError(
            f"{where}: ожидается mapping baseline/retrieved, получено {value!r}"
        )
    unknown = [str(key) for key in value if str(key) not in MODES]
    if unknown:
        raise HarnessError(
            f"{where}: неизвестные arm'ы {', '.join(sorted(unknown))}; допустимые: {', '.join(MODES)}"
        )
    out: dict[str, list[str]] = {}
    for mode in MODES:
        if mode in value:
            out[mode] = normalize_arm_features(value[mode], profiles, where=f"{where}.{mode}")
    return out


def pair_features(
    pair: dict[str, Any],
    mode: str,
    profiles: dict[str, Any] | None = None,
) -> list[str]:
    """Фичи arm'а пары: явный ``arm_features`` важнее дефолта режима."""
    if mode not in MODES:
        raise HarnessError(f"неизвестный arm {mode!r}; допустимые: {', '.join(MODES)}")
    raw = pair.get("arm_features")
    if raw is None:
        return default_arm_features(mode)
    normalized = normalize_pair_features(
        raw, profiles, where=f"пара {pair.get('pair') or '?'}: arm_features"
    )
    if mode in normalized:
        return normalized[mode]
    return default_arm_features(mode)


def arm_agent_inputs(features: list[str] | tuple[str, ...]) -> dict[str, str]:
    """Inputs agent.yml для набора фич: memory_mode + прочие флаги.

    Пустой набор = голый harness: ``memory_mode=baseline``. Ровно один
    memory_mode (memory-фичи уже проверены на взаимоисключение).
    """
    inputs: dict[str, str] = {}
    memory_mode: str | None = None
    for feature in features:
        spec = ARM_FEATURES.get(feature)
        if spec is None:
            raise HarnessError(f"неизвестная arm-фича {feature!r}")
        wanted = spec.get("memory_mode")
        if wanted:
            if memory_mode is not None and memory_mode != wanted:
                raise HarnessError(
                    f"memory-фичи взаимоисключающие: {memory_mode} и {wanted}"
                )
            memory_mode = str(wanted)
        inputs.update(spec.get("agent_inputs") or {})
    inputs["memory_mode"] = memory_mode or BARE_MEMORY_MODE
    return inputs


def features_fingerprint(features: dict[str, list[str]] | None) -> str:
    """sha256 канонического вида features обоих arm'ов (идемпотентность).

    Сменившийся набор фич при уже ``done`` паре не должен молча переиспользовать
    старые прогоны: fingerprint хранится в записи пары и сверяется. Набор
    канонизируется (сортировка) — перестановка тех же фич не mismatch.
    """
    canonical = {
        mode: sorted(str(f) for f in ((features or {}).get(mode) or []))
        for mode in MODES
    }
    blob = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


#: Fingerprint дефолтного набора (baseline=[] / retrieved=[memory_lessons]):
#: legacy-запись без features/fingerprint считалась идущей именно на нём.
DEFAULT_FEATURES_FINGERPRINT = features_fingerprint(
    {mode: default_arm_features(mode) for mode in MODES}
)


def arm_features_warnings(features: dict[str, list[str]]) -> list[str]:
    """Предупреждения по набору фич пары (memory_shadow — только диагностика)."""
    warnings: list[str] = []
    for mode in MODES:
        if "memory_shadow" in (features.get(mode) or []):
            warnings.append(
                f"{mode}: memory_shadow не меняет prompt (только memory.json) — "
                "arm диагностический, контраста с baseline нет"
            )
    return warnings

# Fallback-копия NVIDIA-маршрутов work/scripts/model_chain.json. Канон
# (NEMOTRON_ALL_NVIDIA, владелец 2026-12-22): все NVIDIA-модели харнеса →
# единственный маршрут nemotron-super-vl-nvidia. Используется только если
# живой список не прочитался из work-репо; pin не должен молча сузиться.
DEFAULT_CHAIN = (
    "nemotron-super-vl-nvidia",
)

AGENT_WORKFLOW = "agent.yml"
PUBLISH_WORKFLOW = "publish.yml"
PREFLIGHT_WORKFLOW = "check-models.yml"
ARTIFACT_NAME = "harness-output"

PROVIDER_ERROR_RE = re.compile(
    r"(429|rate[ _-]?limit|too many requests|overloaded|quota|capacity)",
    re.IGNORECASE,
)

# App-токен GitHub живёт 1 час. Ожидание слота дольше этого рискует протухнуть
# прямо во время активной фазы батча, поэтому предупреждаем заранее.
SLOT_WAIT_WARN_SECONDS = 45 * 60

TOKEN_EXPIRED_MSG = (
    "GitHub token expired (TTL 1h) — перемотка слот-ожидания в отдельный шаг "
    "(ab-batch.yml: ожидание идёт без App-токена, активная фаза получает свежий токен)"
)

# Автопродление App-токена: workflow передаёт секреты App в env батча, скрипт
# перевыпускает installation-токен сам (свежий токен на каждую пару/restore).
APP_ID_ENV = "APP_ID"
APP_PRIVATE_KEY_ENV = "APP_PRIVATE_KEY"
JWT_TTL_SECONDS = 600  # максимум GitHub для App-JWT — 10 минут
DEFAULT_TOKEN_STALE_AFTER = 45 * 60  # проактивный refresh задолго до TTL 1ч


def is_auth_error(exc: BaseException) -> bool:
    return isinstance(exc, GitHubError) and exc.status == 401


def _redact_err(text: object) -> str:
    """Текст исключения для отчёта/логов/step summary: без секретов.

    GitHubError.__str__ несёт сырое тело API-ответа (до 800 байт), а отчёт
    ab_batch_report.json уезжает в артефакт и step summary (всё публично).
    Маскируются и env-секреты (redact_secrets), и паттерны токенов, которых
    нет в окружении (redact_secret_values). Статус/факт ошибки не меняются.
    """
    return redact_secret_values(redact_secrets(str(text)))


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def mask_github_secret(secret: str) -> None:
    """Маскировать секрет в логах GitHub Actions, если запущено в GHA."""
    if (
        secret
        and "\n" not in secret
        and "\r" not in secret
        and os.environ.get("GITHUB_ACTIONS") == "true"
    ):
        print(f"::add-mask::{secret}", flush=True)


class AppTokenSource:
    """Перевыпуск installation-токена GitHub App из окружения батча.

    JWT (RS256; подпись через openssl — без новых python-зависимостей) →
    GET /app/installations → POST /app/installations/{id}/access_tokens с тем
    же ограничением репозиториев, что у шага ``actions/create-github-app-token``
    в ab-batch.yml (core + work + target). Секрет нигде не логируется.
    """

    def __init__(
        self,
        app_id: str,
        private_key: str,
        repositories: list[str],
        *,
        api: str = DEFAULT_API,
        signer: Any = None,
    ) -> None:
        self.app_id = str(app_id).strip()
        self.private_key = private_key
        self.repositories: list[str] = []
        seen: set[str] = set()
        for repo in repositories or []:
            name = str(repo).strip()
            if name and "/" in name and name not in seen:
                self.repositories.append(name)
                seen.add(name)
        if not self.app_id or not self.private_key or not self.repositories:
            raise HarnessError(
                "AppTokenSource: нужны app_id, private_key (PEM) и список репозиториев owner/name"
            )
        self.api = api.rstrip("/")
        self._signer = signer or self._sign_rs256
        self._installation_id: int | None = None

    # ------------------------------------------------------------------ JWT
    def _jwt(self) -> str:
        now = int(time.time())
        header = {"alg": "RS256", "typ": "JWT"}
        payload = {"iat": now - 60, "exp": now + JWT_TTL_SECONDS, "iss": self.app_id}
        signing_input = (
            _b64url(json.dumps(header).encode("utf-8"))
            + "."
            + _b64url(json.dumps(payload).encode("utf-8"))
        )
        return signing_input + "." + _b64url(self._signer(signing_input.encode("utf-8")))

    def _sign_rs256(self, data: bytes) -> bytes:
        """RS256 подпись: openssl dgst -sha256 -sign (PKCS#1 v1.5 == RS256)."""
        with tempfile.TemporaryDirectory(prefix="ab-batch-jwt-") as tmp:
            key_path = Path(tmp) / "key.pem"
            data_path = Path(tmp) / "signing_input.bin"
            sig_path = Path(tmp) / "signature.bin"
            key_path.write_text(
                self.private_key if self.private_key.endswith("\n") else self.private_key + "\n",
                encoding="utf-8",
            )
            key_path.chmod(0o600)
            data_path.write_bytes(data)
            proc = subprocess.run(
                ["openssl", "dgst", "-sha256", "-sign", str(key_path),
                 "-out", str(sig_path), str(data_path)],
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0 or not sig_path.exists():
                raise HarnessError(
                    "AppTokenSource: openssl не смог подписать JWT (нужен openssl в PATH): "
                    + _redact_err((proc.stderr or "").strip())[:300]
                )
            # Сигнатура хэшируется/кодируется целиком: _read_bounded_bytes
            # читает весь файл или падает OSError до возврата (никаких префиксов).
            try:
                return _read_bounded_bytes(sig_path, MAX_SIGNATURE_BYTES)
            except OSError as exc:
                raise HarnessError(
                    "AppTokenSource: openssl не смог подписать JWT (sig read: "
                    + _redact_err(exc)[:300] + ")"
                ) from exc

    # ------------------------------------------------------------- installation
    def _ensure_installation_id(self, api: GitHub) -> int:
        if self._installation_id:
            return self._installation_id
        owner = self.repositories[0].split("/", 1)[0].lower()
        data = api.get("/app/installations?per_page=100")
        for item in data if isinstance(data, list) else []:
            account = item.get("account") or {}
            if str(account.get("login") or "").lower() == owner:
                self._installation_id = int(item["id"])
                return self._installation_id
        raise HarnessError(f"AppTokenSource: установка App не найдена для owner {owner!r}")

    def mint(self) -> str:
        """Свежий installation-токен, ограниченный репозиториями батча."""
        api = GitHub(self._jwt(), api=self.api)
        installation_id = self._ensure_installation_id(api)
        data = api.post(
            f"/app/installations/{installation_id}/access_tokens",
            data={"repositories": [name.split("/", 1)[1] for name in self.repositories]},
        ) or {}
        token = str(data.get("token") or "").strip()
        if not token:
            raise HarnessError(
                f"AppTokenSource: GitHub не вернул token для installation {installation_id}"
            )
        mask_github_secret(token)
        return token


class RefreshingGitHub:
    """Делегат GitHub с автообновлением App-токена (TTL 1ч против батча).

    - реактивно: 401 → свежий токен → РОВНО один повтор запроса. 401 не имеет
      серверного эффекта (запрос отвергнут до обработки), поэтому повтор
      безопасен и ничего не «скрывает»: если свежий токен тоже 401 — ошибка
      отдаётся вызывающему коду как есть;
    - проактивно: ``refresh_if_stale()`` на границах пар и перед restore —
      чтобы длинная пара вообще не началась на протухающем токене.
    """

    def __init__(
        self,
        inner: GitHub,
        source: AppTokenSource,
        *,
        stale_after: float = DEFAULT_TOKEN_STALE_AFTER,
        clock: Any = time.monotonic,
    ) -> None:
        self._inner = inner
        self._source = source
        self._stale_after = max(0.0, float(stale_after))
        self._clock = clock
        self._minted_at = self._clock()
        self._refreshing = False
        self._wrappers: dict[str, Any] = {}
        self.refreshes: list[dict[str, Any]] = []

    def refresh(self, reason: str) -> bool:
        """Выпустить и подставить свежий токен. False — не удалось (уже залогировано)."""
        if self._refreshing:
            return False
        self._refreshing = True
        try:
            token = self._source.mint()
        except Exception as exc:  # noqa: BLE001 — refresh не должен ронять путь вызова
            log(f"WARN: не удалось выпустить свежий App-токен ({reason}): {_redact_err(exc)}")
            return False
        finally:
            self._refreshing = False
        old = getattr(self._inner, "token", "")
        self._inner.token = token
        self._minted_at = self._clock()
        self.refreshes.append({"at": utcnow(), "reason": reason})
        log(f"App-токен обновлён ({reason})" + ("" if not old or old == token else "; токен сменился"))
        return True

    def refresh_if_stale(self) -> bool:
        """Проактивный refresh, если токену больше stale_after (по умолчанию 45 мин)."""
        if self._clock() - self._minted_at < self._stale_after:
            return False
        return self.refresh(f"токен старше {int(self._stale_after / 60)} мин")

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr
        wrapper = self._wrappers.get(name)
        if wrapper is None:
            @functools.wraps(attr)
            def call(*args: Any, **kwargs: Any) -> Any:
                try:
                    return attr(*args, **kwargs)
                except GitHubError as exc:
                    if exc.status != 401:
                        raise
                    if not self.refresh(f"401 на {name}"):
                        raise  # исходная 401 — не скрываем
                    log(f"{name}: повтор со свежим App-токеном")
                    return getattr(self._inner, name)(*args, **kwargs)
            self._wrappers[name] = call
            wrapper = call
        return wrapper


def token_source_from_env(config: dict[str, Any]) -> AppTokenSource | None:
    """AppTokenSource из APP_ID/APP_PRIVATE_KEY; None — автопродление недоступно.

    Локальный запуск без секретов ведёт себя как раньше: никакого refresh,
    401 умирает с прежним сообщением про TTL.
    """
    app_id = os.environ.get(APP_ID_ENV, "").strip()
    private_key = os.environ.get(APP_PRIVATE_KEY_ENV, "").strip()
    if not app_id or not private_key:
        return None
    repos: list[str] = []
    for key in ("issue_repo", "work_repo", "target_repo"):
        repo = str(config.get(key) or "").strip()
        if repo and repo not in repos:
            repos.append(repo)
    return AppTokenSource(app_id, private_key, repos)


def slot_wait_warning(wait_seconds: int) -> str | None:
    """Предупреждение, если ожидание слота близко к TTL токена (1 час)."""
    if wait_seconds > SLOT_WAIT_WARN_SECONDS:
        return (
            f"slot_wait_seconds={wait_seconds} превышает 45 минут: при ожидании внутри батча "
            f"App-токен (TTL 1h) успевает протухнуть до активной фазы. "
            f"В workflow ожидание вынесено в отдельный шаг без App-токена (ab-batch.yml); "
            f"при локальном запуске уменьшите --slot-wait-seconds или обновите токен."
        )
    return None


def busy_active_issues(api: GitHub, issue_repo: str) -> list[int]:
    """Номера занятых issue: harness:active и живой slot lease.

    Lease учитывается до появления ``harness:active``: иначе ожидание слота
    в workflow пропустило бы агент, который уже выиграл гонку и вот-вот
    поставит метку.
    """
    issues = api.list_issues(issue_repo, labels="harness:active", state="all", limit=50)
    busy = {
        int(issue["number"])
        for issue in issues
        if isinstance(issue, dict) and issue.get("number") is not None
    }
    lease = read_slot_lease(api, issue_repo)
    if lease is not None and lease_is_live(
        lease, max_ttl_seconds=lease_ttl_seconds(api, issue_repo)
    ):
        busy.add(lease.issue)
    return sorted(busy)


def wait_for_free_slot(
    api: GitHub,
    issue_repo: str,
    wait_seconds: int,
    poll_interval: int,
) -> list[int]:
    """Подождать освобождения слота; вернуть список занятых issue (пусто = свободен)."""
    busy = busy_active_issues(api, issue_repo)
    if not busy:
        return []
    if wait_seconds <= 0:
        return busy
    deadline = time.monotonic() + wait_seconds
    log(
        "слот занят harness:active "
        + ", ".join(f"#{number}" for number in busy)
        + f"; жду до {wait_seconds}s"
    )
    while busy and time.monotonic() < deadline:
        time.sleep(max(0, min(int(poll_interval), int(deadline - time.monotonic()))))
        busy = busy_active_issues(api, issue_repo)
    return busy


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(message: str) -> None:
    print(f"[ab-batch] {message}", flush=True)


# ---------------------------------------------------------------- pairs
PAIR_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")


def validate_pair_name(raw: Any, where: str = "pair") -> str:
    """Проверить имя пары: [A-Za-z0-9_.-]+, без '.'/'..' и разделителей пути."""
    if isinstance(raw, bool) or raw is None:
        raise HarnessError(f"{where}: некорректное имя пары {raw!r}")
    name = str(raw).strip()
    if not PAIR_NAME_RE.fullmatch(name) or name in {".", ".."}:
        raise HarnessError(f"{where}: некорректное имя пары {raw!r}")
    return name


def parse_pairs_spec(spec: str) -> list[dict[str, Any]]:
    """`pair11=46:47,pair12=70:71` → [{pair, baseline, retrieved}, ...]."""
    pairs: list[dict[str, Any]] = []
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)=(\d+):(\d+)", chunk)
        if not match or match.group(1) in {".", ".."}:
            raise HarnessError(f"некорректная пара {chunk!r}: ожидается pairN=BASELINE:RETRIEVED, напр. pair11=46:47")
        name, baseline, retrieved = match.groups()
        pairs.append({"pair": name, "baseline": int(baseline), "retrieved": int(retrieved)})
    if not pairs:
        raise HarnessError("пустой список пар")
    return pairs


def pair_marker(name: str) -> str:
    return PAIR_MARKER_TEMPLATE.format(pair=name)


def has_pair_marker(name: str, body: str) -> bool:
    """Точный маркер пары в теле (пробелы внутри комментария допускаются)."""
    return any(match.group(1) == name for match in PAIR_MARKER_RE.finditer(body or ""))


def ensure_pair_marker(body: str, name: str) -> str:
    """Гарантировать ровно один маркер пары в конце тела."""
    if has_pair_marker(name, body):
        return body
    return body.rstrip() + "\n\n" + pair_marker(name) + "\n"


def parse_new_pairs(
    data: dict[str, Any],
    path: Path | str = "<manifest>",
    profiles: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Разобрать `new_pairs` из манифеста.

    Элемент: pair, title, body (маркер добавляется автоматически), target,
    опционально llm и arm_features (как у обычной пары: профиль/список фич).
    Опционально baseline/retrieved — тогда пара считается уже созданной и
    идёт в общий список без обращения к GitHub.
    """
    raw = data.get("new_pairs")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise HarnessError(f"манифест {path}: new_pairs должен быть списком")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise HarnessError(f"манифест {path}: элемент new_pairs должен быть mapping, есть {item!r}")
        pair = validate_pair_name(item.get("pair"), f"манифест {path}: new_pairs")
        if pair in seen:
            raise HarnessError(f"манифест {path}: пара {pair} повторяется в new_pairs")
        seen.add(pair)
        title = str(item.get("title") or "").strip()
        body = str(item.get("body") or "")
        if not title or not body.strip():
            raise HarnessError(f"манифест {path}: у пары {pair} нужны title и body")
        target = item.get("target")
        target = str(target).strip() if target else None
        if target is not None and not re.fullmatch(r"[a-z0-9_-]+", target):
            raise HarnessError(f"манифест {path}: некорректный target {target!r} у пары {pair}")
        entry: dict[str, Any] = {
            "pair": pair,
            "title": title,
            "body": body,
            "target": target,
        }
        llm = normalize_llm(item.get("llm"))
        if llm:
            entry["llm"] = llm
        if item.get("seed") is not None:
            entry["seed"] = normalize_seed(item["seed"])
        if item.get("arm_features") is not None:
            # Валидируем сразу: битый профиль не должен всплыть посреди батча.
            entry["arm_features"] = normalize_pair_features(
                item["arm_features"], profiles, where=f"манифест {path}: new_pairs {pair}"
            )
        if item.get("baseline") is not None or item.get("retrieved") is not None:
            try:
                entry["baseline"] = int(item["baseline"])
                entry["retrieved"] = int(item["retrieved"])
            except (KeyError, TypeError, ValueError) as exc:
                raise HarnessError(
                    f"манифест {path}: у пары {pair} baseline и retrieved задаются вместе"
                ) from exc
        out.append(entry)
    return out


def load_pairs_file(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Прочитать манифест (YAML или JSON) → (pairs, defaults)."""
    try:
        text = _read_bounded_text(path)
    except (OSError, UnicodeDecodeError) as exc:
        raise HarnessError(f"манифест {path}: не читается ({safe_text(exc, 200)})") from exc
    data: Any
    if path.suffix == ".json" or text.lstrip().startswith(("{", "[")):
        data = json.loads(text)
    else:
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover
            raise HarnessError("для YAML-манифеста нужен pyyaml (pip install -r requirements.txt)") from exc
        data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise HarnessError(f"манифест {path}: ожидается mapping верхнего уровня")
    raw_profiles = data.get("arm_profiles") or {}
    if not isinstance(raw_profiles, dict):
        raise HarnessError(f"манифест {path}: arm_profiles должен быть mapping имя->список фич")
    profiles: dict[str, list[str]] = {}
    for name, value in raw_profiles.items():
        profile_name = str(name).strip()
        if not profile_name or not re.fullmatch(r"[A-Za-z0-9_.-]+", profile_name):
            raise HarnessError(f"манифест {path}: некорректное имя arm-профиля {name!r}")
        if not isinstance(value, list):
            raise HarnessError(
                f"манифест {path}: профиль {profile_name!r} должен быть списком фич, есть {value!r}"
            )
        if profile_name in ARM_FEATURES:
            # Имена фич зарезервированы: одноимённый профиль сделал бы ссылку
            # неоднозначной (normalize выбирает фичу, профиль стал бы мёртвым).
            raise HarnessError(
                f"манифест {path}: имя профиля {profile_name!r} совпадает с arm-фичей; "
                "переименуйте профиль"
            )
        # Профили не вкладываются друг в друга: значение профиля = список фич.
        profiles[profile_name] = normalize_arm_features(
            value, None, where=f"манифест {path}: arm_profiles.{profile_name}"
        )
    new_pairs = parse_new_pairs(data, path, profiles)
    raw_pairs = data.get("pairs")
    if raw_pairs is None:
        pairs: list[dict[str, Any]] = []
    elif isinstance(raw_pairs, str):
        pairs = parse_pairs_spec(raw_pairs)
    elif isinstance(raw_pairs, list):
        pairs = []
        for item in raw_pairs:
            if not isinstance(item, dict):
                raise HarnessError(f"манифест {path}: элемент pairs должен быть mapping, есть {item!r}")
            if "pair" not in item:
                raise HarnessError(f"манифест {path}: пара должна иметь pair/baseline/retrieved: {item!r}")
            pair_name = validate_pair_name(item["pair"], f"манифест {path}: pairs")
            try:
                pair = {
                    "pair": pair_name,
                    "baseline": int(item["baseline"]),
                    "retrieved": int(item["retrieved"]),
                }
                llm = normalize_llm(item.get("llm"))
                if llm:
                    pair["llm"] = llm
                if item.get("seed") is not None:
                    pair["seed"] = normalize_seed(item["seed"])
                if item.get("arm_features") is not None:
                    pair["arm_features"] = normalize_pair_features(
                        item["arm_features"], profiles,
                        where=f"манифест {path}: пара {pair['pair']}",
                    )
                pairs.append(pair)
            except (KeyError, TypeError, ValueError) as exc:
                raise HarnessError(f"манифест {path}: пара должна иметь pair/baseline/retrieved: {item!r}") from exc
    else:
        raise HarnessError(f"манифест {path}: нет ключа pairs (строка или список)")
    if not pairs and not new_pairs:
        raise HarnessError(f"манифест {path}: пустой список pairs (и нет new_pairs)")
    names = [str(p["pair"]) for p in pairs]
    duplicate = next((p["pair"] for p in new_pairs if p["pair"] in names), None)
    if duplicate:
        raise HarnessError(f"манифест {path}: пара {duplicate} есть и в pairs, и в new_pairs")
    defaults = {k: v for k, v in data.items() if k != "pairs"}
    defaults["arm_profiles"] = profiles
    defaults["new_pairs"] = new_pairs
    return pairs, defaults


def disabled_routes(chain: list[str] | tuple[str, ...], pinned: str) -> str:
    """HERMES_DISABLED_ROUTES для pin: все маршруты кроме pinned."""
    if pinned not in chain:
        raise HarnessError(
            f"model-route {pinned!r} нет в цепочке ({', '.join(chain)}); pin невозможен"
        )
    return ",".join(route for route in chain if route != pinned) or "none"


# ---------------------------------------------------------------- report
REPORT_TEXT_MAX = 500


def safe_text(value: object, limit: int = REPORT_TEXT_MAX) -> str:
    """Безопасный текст значения из JSON: не падает и не раздувается.

    ``str()`` может бросить ValueError (int из 4300+ цифр) или RecursionError
    (глубокая вложенность) — оба случая дают короткую заглушку. Результат
    всегда усечён до ``limit``.
    """
    try:
        text = value if isinstance(value, str) else str(value)
    except (ValueError, RecursionError) as exc:
        return f"<{type(value).__name__}: {type(exc).__name__}>"[:limit]
    return _redact_err(text)[:limit]


def _redact_file_list(files: list[str] | None) -> list[str] | None:
    """Список путей из внешнего meta.json — без секретов, порядок/None как есть."""
    if files is None:
        return None
    return [_redact_err(path) for path in files]


def _empty_report(warning: str | None = None) -> dict[str, Any]:
    """Пустой отчёт; warning сохранится при следующем write_report."""
    report: dict[str, Any] = {"version": 1, "pairs": []}
    if warning:
        report["warnings"] = [warning]
    return report


def load_report(path: Path) -> dict[str, Any]:
    """Отчёт прошлого прогона; нечитаемый отчёт пропускается, не роняя батч."""
    if not path.exists():
        return {"version": 1, "pairs": []}
    try:
        data = json.loads(_read_bounded_text(path))
    except (OSError, ValueError, RecursionError) as exc:
        # ValueError покрывает JSONDecodeError/UnicodeDecodeError и лимит
        # 4300 цифр у int; RecursionError — глубокая вложенность; OSError —
        # в т.ч. превышение MAX_AB_JSON_BYTES и симлинк (fail-closed).
        return _empty_report(
            f"отчёт {path}: не читается ({type(exc).__name__}: {safe_text(exc, 200)})"
        )
    if not isinstance(data, dict) or not isinstance(data.get("pairs"), list):
        return _empty_report(f"отчёт {path}: нет объекта с парами")
    version = data.get("version")
    if isinstance(version, bool) or not isinstance(version, int):
        # bool не число (как в соседних гардах): True не версия 1.
        data["version"] = 1
    return data


def write_report(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    # Отчёт уезжает в артефакт и step summary (всё публично): последний
    # барьер перед записью — рекурсивная редакция всех строк.
    tmp.write_text(
        json.dumps(redact_obj(report), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)


def pair_entry(report: dict[str, Any], name: str) -> dict[str, Any] | None:
    for entry in report.get("pairs") or []:
        if entry.get("pair") == name:
            return entry
    return None


# ---------------------------------------------------------------- runner
class Batch:
    def __init__(
        self,
        api: GitHub,
        config: dict[str, Any],
        token_source: AppTokenSource | None = None,
    ) -> None:
        self.token_source = token_source
        # С token_source все вызовы API идут через RefreshingGitHub: 401 →
        # свежий App-токен → один повтор; на границах пар — проактивный refresh.
        stale_after = config.get("token_stale_after")
        self.api = api if token_source is None else RefreshingGitHub(
            api, token_source,
            stale_after=DEFAULT_TOKEN_STALE_AFTER if stale_after is None else stale_after,
        )
        self.cfg = config
        self.profiles: dict[str, Any] = dict(config.get("arm_profiles") or {})
        self.report_path = Path(config["report"])
        self.report = load_report(self.report_path)
        self.report.update({
            "version": 1,
            "target": config["target"],
            "model_route": config["model_route"],
            "dry_run": bool(config["dry_run"]),
            "create_issues": bool(config.get("create_issues")),
            "llm": config.get("llm") or None,
            # Seed-пин батча (аддитивно): None — без пина (старое поведение;
            # per-pair seed в манифесте важнее и пишется в записи пары/ног).
            "seed": normalize_seed(config.get("seed")),
        })
        self._saved_vars: list[tuple[str, str, str | None]] = []
        self._default_branch_cache: dict[str, str] = {}
        self._target_repo_cache: dict[str, str] = {}
        self.status = "completed"

    # ---- переменные окружения (save/restore) --------------------------
    def _set_var(self, repo: str, name: str, value: str) -> None:
        old = self.api.get_variable(repo, name)
        self._saved_vars.append((repo, name, old))
        self.api.set_variable(repo, name, value)
        log(f"{repo}: {name}={value!r} (было {old!r})")

    def save_and_set_variables(self) -> None:
        dry_value = "true" if self.cfg["dry_run"] else "false"
        pin_value = disabled_routes(self.cfg["chain"], self.cfg["model_route"])
        # Сначала читаем оба старых значения, потом пишем — чтобы не оставить
        # половину применённым при ошибке чтения.
        self._set_var(self.cfg["issue_repo"], DRY_RUN_VAR, dry_value)
        self._set_var(self.cfg["work_repo"], PIN_VAR, pin_value)

    def _restore_one(self, api: GitHub, repo: str, name: str, old: str | None) -> None:
        if old is None:
            api.delete_variable(repo, name)
            log(f"{repo}: {name} удалена (не было до батча)")
        else:
            api.set_variable(repo, name, old)
            log(f"{repo}: {name} восстановлена в {old!r}")

    def restore_variables(self) -> None:
        if self.token_source is not None:
            # Restore обязан пройти даже после часовой активной фазы: обновим
            # токен заранее, если он близок к протуханию. Реактивный refresh по
            # 401 в RefreshingGitHub остаётся страховкой.
            self.api.refresh_if_stale()
        for repo, name, old in reversed(self._saved_vars):
            try:
                self._restore_one(self.api, repo, name, old)
            except GitHubError as exc:
                if not is_auth_error(exc):
                    log(f"WARN: не удалось восстановить {name} в {repo}: {_redact_err(exc)}")
                    self.report.setdefault("warnings", []).append(_redact_err(f"restore {repo}/{name}: {exc}"))
                    continue
                # Токен протух: пробуем свежий из env (шаг может дать новый через GitHub()).
                log(f"WARN: {TOKEN_EXPIRED_MSG} (restore {name} в {repo} через первичного клиента: {_redact_err(exc)})")
                try:
                    fresh = GitHub()  # перечитывает GH_TOKEN/GITHUB_TOKEN из окружения
                    fresh_token = getattr(fresh, "token", None)
                    token_changed = bool(fresh_token) and fresh_token != getattr(self.api, "token", None)
                    self._restore_one(fresh, repo, name, old)
                    log(f"{repo}: {name} восстановлена через свежий токен из env{'' if token_changed else ' (тот же токен)'}")
                except Exception as retry_exc:  # noqa: BLE001 — restore не должен маскировать исходную ошибку
                    msg = _redact_err(f"{TOKEN_EXPIRED_MSG}; restore {repo}/{name} не удался даже свежим клиентом: {retry_exc}")
                    log(f"WARN: {msg}")
                    self.report.setdefault("warnings", []).append(msg)
            except HarnessError as exc:
                log(f"WARN: не удалось восстановить {name} в {repo}: {_redact_err(exc)}")
                self.report.setdefault("warnings", []).append(_redact_err(f"restore {repo}/{name}: {exc}"))
        self._saved_vars.clear()

    # ---- workflow runs ------------------------------------------------
    def _list_runs(self, repo: str, workflow: str) -> list[dict[str, Any]]:
        data = self.api.get(
            f"/repos/{repo}/actions/workflows/{quote(workflow, safe='')}/runs"
            "?event=workflow_dispatch&per_page=20"
        ) or {}
        runs = data.get("workflow_runs") if isinstance(data, dict) else []
        return [r for r in runs or [] if isinstance(r, dict)]

    def dispatch_and_wait(
        self,
        repo: str,
        workflow: str,
        inputs: dict[str, Any],
        *,
        timeout: int,
        label: str,
    ) -> dict[str, Any]:
        known = {int(r["id"]) for r in self._list_runs(repo, workflow) if r.get("id")}
        self.api.dispatch_workflow(repo, workflow, self._default_branch(repo), inputs)
        deadline = time.monotonic() + timeout
        run_id = None
        while time.monotonic() < deadline:
            for run in self._list_runs(repo, workflow):
                rid = run.get("id")
                if rid and int(rid) not in known:
                    created = str(run.get("created_at") or "")
                    # created_at не сравниваем строго: id не было в known — наш.
                    run_id = int(rid)
                    break
            if run_id is not None:
                break
            time.sleep(self.cfg["poll_interval"])
        if run_id is None:
            raise HarnessError(f"{label}: run не появился в {repo}/{workflow} за {timeout}s после dispatch")
        log(f"{label}: run {run_id}")
        while time.monotonic() < deadline:
            run = self.api.get_workflow_run(repo, run_id)
            if str(run.get("status")) == "completed":
                run["id"] = int(run.get("id") or run_id)
                return run
            time.sleep(self.cfg["poll_interval"])
        raise HarnessError(f"{label}: run {run_id} не завершился за {timeout}s")

    def _default_branch(self, repo: str) -> str:
        if repo not in self._default_branch_cache:
            self._default_branch_cache[repo] = self.api.default_branch(repo)
        return self._default_branch_cache[repo]

    # ---- preflight -----------------------------------------------------
    def busy_active_issues(self) -> list[int]:
        """Активные issue основной очереди, с которыми нельзя делить один ключ.

        A/B запускает агентов напрямую, минуя dispatch-слоты. Поэтому перед
        батчем проверяем очередь сами: иначе A/B и обычная задача начали бы
        душить один NVIDIA key одновременно (1 ключ = 1 слот).
        """
        return busy_active_issues(self.api, self.cfg["issue_repo"])

    def wait_for_free_slot(self) -> list[int]:
        """Подождать свободный ключ, если ожидание явно разрешено.

        Дефолт 0 сохраняет fail-fast `slot_busy`. При --slot-wait-seconds > 0
        батч не конкурирует за ключ, а ждёт освобождения основной очереди.
        """
        wait_seconds = int(self.cfg.get("slot_wait_seconds") or 0)
        warning = slot_wait_warning(wait_seconds)
        if warning:
            log(f"WARN: {warning}")
            self.report.setdefault("warnings", []).append(warning)
        return wait_for_free_slot(self.api, self.cfg["issue_repo"], wait_seconds, self.cfg["poll_interval"])

    def preflight(self) -> bool:
        log(f"preflight: {self.cfg['model_route']} через work/check-models")
        try:
            run = self.dispatch_and_wait(
                self.cfg["work_repo"],
                PREFLIGHT_WORKFLOW,
                {"mode": "preflight", "route": self.cfg["model_route"]},
                timeout=self.cfg["preflight_timeout"],
                label="preflight",
            )
        except HarnessError as exc:
            if is_auth_error(exc):
                log(f"preflight: {TOKEN_EXPIRED_MSG} ({_redact_err(exc)})")
            else:
                log(f"preflight не завершился: {_redact_err(exc)}")
            return False
        conclusion = str(run.get("conclusion") or "")
        if conclusion != "success":
            log(f"preflight FAILED (conclusion={conclusion}) — батч не стартует")
            return False
        log("preflight OK")
        return True

    @staticmethod
    def _ensure_probe_dir_contained(probe_dir: Path, base_dir: str | Path) -> None:
        """Fail-closed: probe_dir должен оставаться строго внутри probe_artifacts_dir."""
        resolved_base = Path(base_dir).resolve()
        resolved_probe = probe_dir.resolve()
        if resolved_probe == resolved_base or not resolved_probe.is_relative_to(resolved_base):
            raise HarnessError(
                f"небезопасный probe_dir {probe_dir!r}: выходит за пределы {resolved_base!r}"
            )

    # ---- метрики из артефакта ------------------------------------------
    def collect_metrics(
        self, run_id: int, probe_dir: Path | None = None
    ) -> dict[str, Any]:
        """Метрики run'а из скачанного артефакта.

        ``probe_dir`` (опционально) сохраняет артефакт на диске вместо
        временного каталога: каталог нужен probe-гейту
        (``fah-shell/scripts/probe_budget.py``), который считает пробы по
        ``meta.json``/``memory.json``/``usage*.json`` всех прогонов пакета.
        Без ``probe_dir`` поведение прежнее: временный каталог, ничего не
        остаётся.
        """
        if probe_dir is None:
            with tempfile.TemporaryDirectory(prefix=f"ab-run-{run_id}-") as tmp:
                return self._collect_metrics(Path(tmp) / "harness-output", run_id)
        if self.cfg.get("probe_artifacts_dir"):
            self._ensure_probe_dir_contained(probe_dir, self.cfg["probe_artifacts_dir"])
        if probe_dir.is_symlink():
            raise HarnessError(f"небезопасный probe_dir (symlink): {probe_dir!r}")
        # Перезапуск пары/режима не должен смешивать старый артефакт с новым.
        if probe_dir.exists():
            shutil.rmtree(probe_dir)
        probe_dir.mkdir(parents=True)
        return self._collect_metrics(probe_dir, run_id)

    def _collect_metrics(self, dest: Path, run_id: int) -> dict[str, Any]:
        # Quality (#208) считается из того же артефакта, что и в ab_report:
        # patch.diff → patch_size/patch_files, verify-чеки attempts →
        # verify_passed, явные retries/retry_reason/merge_sha/review из meta.
        # Отсутствующие данные — None (unknown), кроме cost_usd: "unknown".
        metrics: dict[str, Any] = {
            "attempts": None,
            "wall_s": None,
            "cost_usd": COST_UNKNOWN,
            "lessons": None,
            "meta_status": None,
            "provider_error": False,
            "error": None,
            "patch_size": None,
            "patch_files": None,
            "verify_passed": None,
            "review_passed": None,
            "merge_sha": None,
            "retries": None,
            "retry_reason": None,
            "regression_files": None,
            "seed": None,
        }
        try:
            self.api.download_artifact_named(self.cfg["work_repo"], run_id, ARTIFACT_NAME, dest)
        except Exception as exc:  # noqa: BLE001 — артефакта может не быть
            if is_auth_error(exc):
                metrics["error"] = _redact_err(f"{TOKEN_EXPIRED_MSG} (artifact: {exc})")
            else:
                metrics["error"] = _redact_err(f"artifact: {exc}")
            return metrics
        meta_path = dest / "meta.json"
        meta: dict[str, Any] = {}
        if meta_path.exists():
            try:
                loaded_meta = json.loads(_read_bounded_text(meta_path))
            except (ValueError, RecursionError):
                # ValueError покрывает JSONDecodeError/UnicodeDecodeError и
                # лимит 4300 цифр у int; RecursionError — глубокая вложенность.
                metrics["error"] = "artifact: meta.json не парсится"
            except OSError as exc:
                # OSError — в т.ч. превышение MAX_AB_JSON_BYTES и симлинк.
                # Каталог вместо файла или нет прав на чтение: артефакт битый,
                # но сбор метрик не падает.
                metrics["error"] = _redact_err(f"artifact: meta.json: {exc.strerror or exc}")
            else:
                if isinstance(loaded_meta, dict):
                    meta = loaded_meta
                else:
                    # Top-level не объект (null/число/строка/массив) — fail-closed:
                    # не используем и фиксируем ошибку артефакта.
                    metrics["error"] = "artifact: meta.json не объект"
        if meta:
            raw_attempts = meta.get("attempts")
            attempts: list[dict[str, Any]] = []
            if isinstance(raw_attempts, list):
                attempts = [
                    a for a in raw_attempts
                    if isinstance(a, dict) and a.get("kind") != "preflight"
                ]
                metrics["attempts"] = len(attempts)
            elif raw_attempts is None:
                metrics["attempts"] = 0
            # Иначе (мусор: строка/число/объект) attempts остаётся None (unknown).
            route_time = 0.0
            for attempt in attempts:
                raw_duration = attempt.get("duration_s")
                if isinstance(raw_duration, bool):
                    # bool — не время: True/False не должны давать 1.0/0.0 s.
                    continue
                try:
                    duration = float(raw_duration or 0)
                except (TypeError, ValueError, OverflowError):
                    # OverflowError — int из 309+ цифр не влезает в float.
                    continue
                if not math.isfinite(duration) or duration < 0:
                    # NaN/Infinity из json.loads или отрицательное время:
                    # мусор, в wall_s его не пишем.
                    continue
                route_time += duration
            if not math.isfinite(route_time):
                # Сумма конечных значений переполнилась в inf.
                route_time = 0.0
            metrics["wall_s"] = round(route_time, 1) if route_time else None
            metrics["meta_status"] = meta.get("status")
            try:
                blob = json.dumps(meta, ensure_ascii=False)
            except RecursionError:
                # meta распарсилась, но слишком глубока для ре-сериализации.
                blob = ""
            if PROVIDER_ERROR_RE.search(blob):
                metrics["provider_error"] = True
            if meta.get("error"):
                # Глубокое/огромное значение не должно ронять сбор метрик.
                metrics["error"] = safe_text(meta["error"])
        memory_path = dest / "memory.json"
        if memory_path.exists():
            memory: Any = None
            memory_loaded = False
            try:
                memory = json.loads(_read_bounded_text(memory_path))
                memory_loaded = True
            except (ValueError, RecursionError):
                # Битый memory.json не должен ронять сбор метрик.
                pass
            except OSError as exc:
                # Каталог вместо файла, нет прав на чтение, превышение
                # MAX_AB_JSON_BYTES или симлинк: как у meta.json, фиксируем
                # явную ошибку артефакта, а не глушим её.
                metrics["error"] = _redact_err(f"artifact: memory.json: {exc.strerror or exc}")
            if isinstance(memory, dict):
                lesson_ids = memory.get("lesson_ids")
                if isinstance(lesson_ids, list):
                    metrics["lessons"] = len(lesson_ids)
                elif lesson_ids is None:
                    metrics["lessons"] = 0
                # Иначе (мусор) lessons остаётся None (unknown).
            elif memory_loaded and metrics["error"] is None:
                metrics["error"] = "artifact: memory.json не объект"
        usage_report = aggregate(dest)
        metrics["cost_usd"] = usage_cost_usd(usage_report)
        patch_size, patch_files = patch_stats_from_dir(dest)
        if patch_size is None and meta:
            patch_size = int_or_none(meta.get("patch_size"))
        if patch_files is None and meta:
            patch_files = file_list_or_none(meta.get("patch_files"))
            if patch_files is None:
                patch_files = file_list_or_none(meta.get("files"))
        metrics["patch_size"] = patch_size
        metrics["patch_files"] = _redact_file_list(patch_files)
        if meta:
            metrics["verify_passed"] = verify_passed_from_sources([meta])
            metrics["review_passed"] = review_passed_from_sources([meta])
            merge_sha = (
                str_or_none(meta.get("merge_sha"))
                or str_or_none(meta.get("merge_commit_sha"))
            )
            metrics["merge_sha"] = None if merge_sha is None else _redact_err(merge_sha)
            retries = int_or_none(meta.get("retries"))
            if retries is None:
                retries = int_or_none(meta.get("retry_count"))
            metrics["retries"] = retries
            retry_reason = None if retries == 0 else str_or_none(meta.get("retry_reason"))
            metrics["retry_reason"] = (
                None if retry_reason is None else _redact_err(retry_reason)
            )
            scope_files = file_list_or_none(meta.get("scope_files"))
            if scope_files is None:
                scope_files = file_list_or_none(meta.get("allowed_files"))
            # regression считается по сырым путям, наружу — уже отредактированные.
            metrics["regression_files"] = _redact_file_list(
                regression_from(patch_files, scope_files)
            )
            metrics["seed"] = seed_or_none(meta.get("seed"))
        return metrics

    # ---- один прогон agent + publish -----------------------------------
    def find_pr(self, target_repo: str, branch: str, issue: int | None = None) -> int | None:
        """Найти PR ноги A/B.

        Publish многошаговой задачи переносит накопленный патч в ветку
        ``harness/issue-N-continue``. Поэтому ветка ``issue-N-<run_id>`` — не
        единственная допустимая: если continue-ветка уже существует, PR
        создаётся/обновляется именно с неё. Сначала ищем открытый PR, затем
        закрытый; среди кандидатов приоритет у точной run-id ветки.
        """
        candidates = [branch]
        if issue is not None:
            candidates.extend([
                f"harness/issue-{issue}-continue",
                f"harness/issue-{issue}",
            ])
        candidates = list(dict.fromkeys(candidates))
        for state in ("open", "all"):
            pulls = self.api.list_pulls(
                target_repo, state=state, base=self._default_branch(target_repo)
            )
            for candidate in candidates:
                for pr in pulls:
                    head = str((pr.get("head") or {}).get("ref") or "")
                    if head == candidate or head.endswith(f":{candidate}"):
                        return int(pr["number"])
        return None

    def pair_target(self, pair: dict[str, Any]) -> tuple[str, str]:
        """(alias, repo) target'а пары: у новой пары может быть свой target."""
        target = str(pair.get("target") or self.cfg["target"])
        if target == self.cfg["target"]:
            return target, self.cfg["target_repo"]
        if target not in self._target_repo_cache:
            self._target_repo_cache[target] = load_target(target)["repo"]
        return target, self._target_repo_cache[target]

    def run_mode(self, pair: dict[str, Any], mode: str, issue: int, base_sha: str, entry: dict[str, Any]) -> dict[str, Any]:
        target, target_repo = self.pair_target(pair)
        llm = pair_llm(pair, self.cfg.get("llm") or "")
        if "seed" in entry:
            # Пин уже согласован на уровне пары (run): готовые ноги и их seed
            # не перетираются новым --seed. None здесь — осознанно без пина.
            seed = seed_or_none(entry["seed"])
        else:
            seed = pair_seed(pair, self.cfg.get("seed"))
            if seed is not None:
                entry["seed"] = seed
        features = pair_features(pair, mode, self.profiles)
        arm_inputs = arm_agent_inputs(features)
        result = entry.get(mode) or {}
        if result.get("status") == "success" and result.get("run_id"):
            log(f"{pair['pair']}/{mode}: уже успешно (issue #{issue}, run {result['run_id']}) — пропуск")
            return result
        log(
            f"{pair['pair']}/{mode}: issue #{issue}, base {base_sha[:12]}"
            + (f", llm={llm}" if llm else "")
            + (f", seed={seed}" if seed is not None else "")
            + f", features={features or ['bare']}"
        )
        agent_inputs = {
            "target": target,
            "issue": issue,
            "base_sha": base_sha,
            "issue_repo": self.cfg["issue_repo"],
            "target_repo": target_repo,
        }
        agent_inputs.update(arm_inputs)
        agent_inputs["key_slot"] = ""
        if llm:
            agent_inputs["llm"] = llm
        # Слот: retrieved-агент должен быть виден обычной очереди dispatch
        # (1 ключ = 1 слот). Без harness:active dispatch запускал бы
        # консольные/файн-задачи параллельно с A/B-агентом (инцидент #47/#68).
        # Lease закрывает окно между проверкой свободного слота и add_labels:
        # живой чужой lease — slot_busy, а не второй active.
        holder = new_holder(f"ab-batch:{pair['pair']}:{mode}", issue)
        try:
            lease = acquire_slot_lease(self.api, self.cfg["issue_repo"], issue, holder)
        except SlotBusyError:
            raise
        except (GitHubError, HarnessError) as exc:
            # Without a confirmed lease the slot is unknown — fail closed as
            # slot_busy rather than starting a second active run.
            raise SlotBusyError(f"slot lease недоступен: {_redact_err(exc)}", issue=issue) from exc
        if not lease_is_owned(self.api, self.cfg["issue_repo"], lease):
            try:
                release_slot_lease(
                    self.api, self.cfg["issue_repo"], issue, holder=holder
                )
            except Exception as exc:  # noqa: BLE001 — чужой lease не трогаем
                log(f"WARN: не удалось освободить проигранный slot lease: {_redact_err(exc)}")
            raise SlotBusyError(
                f"slot lease перехвачен другим holder для issue #{issue}",
                issue=issue,
            )
        try:
            self.api.add_labels(self.cfg["issue_repo"], issue, ["harness:active"])
            run = self.dispatch_and_wait(
                self.cfg["work_repo"],
                AGENT_WORKFLOW,
                agent_inputs,
                timeout=self.cfg["run_timeout"],
                label=f"{pair['pair']}/{mode} agent",
            )
        finally:
            # Agent-фаза закончилась (success/fail) или не стартовала — слот
            # для обычной очереди свободен; lease снимаем в любом случае.
            try:
                self.api.remove_label(
                    self.cfg["issue_repo"], issue, "harness:active"
                )
            except Exception as exc:  # noqa: BLE001 — не маскируем исход агента
                log(f"WARN: не удалось снять harness:active #{issue}: {_redact_err(exc)}")
            try:
                release_slot_lease(
                    self.api, self.cfg["issue_repo"], issue, holder=holder
                )
            except Exception as exc:  # noqa: BLE001 — TTL освободит lease позже
                log(f"WARN: не удалось освободить slot lease #{issue}: {_redact_err(exc)}")
        run_id = int(run["id"])
        conclusion = str(run.get("conclusion") or "")
        created = str(run.get("created_at") or "")
        updated = str(run.get("updated_at") or "")
        # Probe-гейт (fah-shell/scripts/probe_budget.py) считает пробы по
        # артефактам; без --probe-artifacts-dir артефакт остаётся временным.
        probe_dir = None
        if self.cfg.get("probe_artifacts_dir"):
            pair_name = validate_pair_name(pair.get("pair"), "probe_dir")
            probe_dir = Path(self.cfg["probe_artifacts_dir"]) / f"{pair_name}-{mode}"
            self._ensure_probe_dir_contained(probe_dir, self.cfg["probe_artifacts_dir"])
        if probe_dir is not None:
            metrics = self.collect_metrics(run_id, probe_dir=probe_dir)
        else:
            metrics = self.collect_metrics(run_id)
        if metrics.get("wall_s") is None and created and updated:
            try:
                t0 = datetime.fromisoformat(created.replace("Z", "+00:00"))
                t1 = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                metrics["wall_s"] = round((t1 - t0).total_seconds(), 1)
            except ValueError:
                pass
        # PR-ного на этой фазе ещё нет: pr_exists=None (unknown) — valid_pr
        # может стать False по patch/status/..., но не ложным True. После
        # find_pr ниже компонент PR становится известным в обе стороны.
        result = {
            "issue": issue,
            "run_id": run_id,
            "memory_mode": arm_inputs.get("memory_mode"),
            "features": features,
            "arm_inputs": {k: arm_inputs[k] for k in ARM_INPUT_KEYS if k in arm_inputs},
            "conclusion": conclusion,
            "attempts": metrics.get("attempts"),
            "wall_s": metrics.get("wall_s"),
            "cost_usd": (
                COST_UNKNOWN if metrics.get("cost_usd") is None
                else metrics.get("cost_usd")
            ),
            "lessons": metrics.get("lessons"),
            "patch_size": metrics.get("patch_size"),
            "patch_files": metrics.get("patch_files"),
            "verify_passed": metrics.get("verify_passed"),
            "valid_pr": compute_valid_pr(
                pr_exists=None,
                patch_size=metrics.get("patch_size"),
                patch_files=metrics.get("patch_files"),
                status=metrics.get("meta_status"),
                review_passed=metrics.get("review_passed"),
            ),
            "merge_sha": metrics.get("merge_sha"),
            "retries": metrics.get("retries"),
            "retry_reason": metrics.get("retry_reason"),
            "regression_files": metrics.get("regression_files"),
            "review_passed": metrics.get("review_passed"),
            # Пин пары важнее seed из meta артефакта; без пина — фактический
            # seed прогона из meta (None у старых артефактов).
            "seed": seed if seed is not None else metrics.get("seed"),
        }
        if metrics.get("error"):
            result["artifact_error"] = metrics["error"]
        if conclusion != "success":
            result["status"] = "provider_error" if metrics.get("provider_error") else "failed"
            result["error"] = metrics.get("error") or f"agent run conclusion={conclusion}"
            entry[mode] = result
            return result
        # publish dry-run
        publish_run = self.dispatch_and_wait(
            self.cfg["issue_repo"],
            PUBLISH_WORKFLOW,
            {
                "target": target,
                "issue": issue,
                "run_id": str(run_id),
                "work_repo": self.cfg["work_repo"],
                "force_merge": "false",
            },
            timeout=self.cfg["publish_timeout"],
            label=f"{pair['pair']}/{mode} publish",
        )
        publish_conclusion = str(publish_run.get("conclusion") or "")
        result["publish_run_id"] = int(publish_run["id"])
        result["publish_conclusion"] = publish_conclusion
        if publish_conclusion != "success":
            result["status"] = "failed"
            result["error"] = f"publish run conclusion={publish_conclusion}"
            entry[mode] = result
            return result
        pr = self.find_pr(
            target_repo,
            f"harness/issue-{issue}-{run_id}",
            issue=issue,
        )
        result["pr"] = pr
        # find_pr перебрал open+all: None здесь — известное «PR нет» (False),
        # а не unknown. Статус ноги от valid_pr не зависит (прежняя семантика).
        result["valid_pr"] = compute_valid_pr(
            pr_exists=pr is not None,
            patch_size=metrics.get("patch_size"),
            patch_files=metrics.get("patch_files"),
            status=metrics.get("meta_status"),
            review_passed=metrics.get("review_passed"),
        )
        result["status"] = "success"
        result["error"] = None
        entry[mode] = result
        return result

    # ---- создание issue для новых пар -----------------------------------
    def ab_issue_labels(self, target: str) -> list[str]:
        """Метки A/B-issue. harness:task сюда не попадает никогда."""
        return [*AB_LABELS, f"target:{target}"]

    def find_pair_issues(self, name: str) -> list[dict[str, Any]]:
        """Все open+closed issue с маркером пары, по возрастанию номера."""
        issues = self.api.list_issues(self.cfg["issue_repo"], state="all", limit=1000) or []
        found: list[dict[str, Any]] = []
        for issue in issues:
            if issue.get("number") is None:
                continue
            if has_pair_marker(name, str(issue.get("body") or "")):
                found.append(issue)
        return sorted(found, key=lambda item: int(item["number"]))

    def prepare_existing_issue(self, issue: dict[str, Any], target: str) -> list[str]:
        """Переоткрыть archived issue и привести метки к A/B-виду.

        Возвращает список выполненных действий (для отчёта/логов).
        """
        repo = self.cfg["issue_repo"]
        number = int(issue["number"])
        labels = set(issue_labels(issue))
        actions: list[str] = []
        if str(issue.get("state") or "").strip().lower() == "closed":
            self.api.update_issue(repo, number, state="open")
            actions.append("reopened")
        # Чужой target: метка сделала бы target_alias неоднозначным.
        foreign = [
            label for label in labels
            if label.startswith("target:") and label != f"target:{target}"
        ]
        for label in foreign:
            self.api.remove_label(repo, number, label)
            labels.discard(label)
        if foreign:
            actions.append("retargeted")
        wanted = self.ab_issue_labels(target)
        missing = [label for label in wanted if label not in labels]
        if missing:
            self.api.add_labels(repo, number, missing)
            actions.append("labeled")
        # Обычная очередь не должна подхватить A/B-issue даже при переиспользовании.
        stale = [label for label in QUEUE_LABELS if label in labels]
        for label in stale:
            self.api.remove_label(repo, number, label)
        if stale:
            actions.append("unqueued")
        return actions

    def create_pair_issue(self, spec: dict[str, Any], target: str) -> int:
        repo = self.cfg["issue_repo"]
        llm = pair_llm(spec, self.cfg.get("llm") or "")
        labels = self.ab_issue_labels(target)
        for label in labels:
            self.api.ensure_label(repo, label)
        body = ensure_pair_marker(str(spec["body"]), str(spec["pair"]))
        body = ensure_llm_marker(body, llm)
        issue = self.api.create_issue(
            repo,
            str(spec["title"]),
            body,
            labels,
        )
        number = int(issue["number"])
        log(f"new-pair {spec['pair']}: создан #{number} (labels {', '.join(labels)})")
        return number

    def ensure_pair(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Найти/создать два issue пары. Идемпотентно по маркеру."""
        name = str(spec["pair"])
        target = str(spec.get("target") or self.cfg["target"])
        existing = self.find_pair_issues(name)
        numbers = [int(issue["number"]) for issue in existing]
        reused = list(numbers[:2])
        prepared: list[str] = []
        for issue in existing[:2]:
            prepared.extend(self.prepare_existing_issue(issue, target))
        created: list[int] = []
        while len(numbers) < 2:
            created.append(self.create_pair_issue(spec, target))
            numbers.append(created[-1])
        baseline, retrieved = numbers[0], numbers[1]
        if len(numbers) > 2:
            log(f"WARN: у {name} маркер найден у {len(numbers)} issue; берём #{baseline}/#{retrieved}")
        action = "reused" if reused else "created"
        if created and reused:
            action = "reused+created"
        log(f"new-pair {name}: baseline #{baseline}, retrieved #{retrieved} ({action})")
        stored = (self.report.get("new_pairs") or {}).get(name) or {}
        seed = pair_seed(spec, self.cfg.get("seed"))
        if seed is None and stored.get("seed") is not None:
            seed = normalize_seed(stored["seed"])
        pair = {"pair": name, "baseline": baseline, "retrieved": retrieved, "target": target}
        if spec.get("arm_features") is not None:
            pair["arm_features"] = spec["arm_features"]
        elif isinstance(stored.get("features"), dict) and stored["features"]:
            # Резюме: сохранённый набор фич не перетираем дефолтом шаблона.
            pair["arm_features"] = {
                mode: list(stored["features"].get(mode) or [])
                for mode in MODES if mode in stored["features"]
            }
        features = {mode: pair_features(pair, mode, self.profiles) for mode in MODES}
        self.report.setdefault("new_pairs", {})[name] = {
            "pair": name,
            "target": target,
            "baseline": baseline,
            "retrieved": retrieved,
            "action": action,
            "reused": reused,
            "created": created,
            "prepared": sorted(set(prepared)),
            "llm": pair_llm(spec, self.cfg.get("llm") or "") or None,
            "seed": seed,
            "features": features,
        }
        if seed is not None:
            pair["seed"] = seed
        return pair

    def _known_new_pair(self, spec: dict[str, Any], mapping: dict[str, Any]) -> dict[str, Any] | None:
        """Пара из локального маппинга отчёта (номера уже известны)."""
        info = mapping.get(str(spec["pair"]))
        if not info or not info.get("baseline") or not info.get("retrieved"):
            return None
        pair = {
            "pair": str(spec["pair"]),
            "baseline": int(info["baseline"]),
            "retrieved": int(info["retrieved"]),
            "target": info.get("target") or spec.get("target"),
        }
        seed = pair_seed(spec, self.cfg.get("seed"))
        if seed is None and info.get("seed") is not None:
            seed = normalize_seed(info["seed"])
        if seed is not None:
            pair["seed"] = seed
        # Шаблон манифеста важнее сохранённого отчёта: если arm_features в
        # манифесте поменяли, fingerprint в run() поймает расхождение с
        # прошлыми прогонами. Иначе старый набор молча переиспользовался бы.
        if spec.get("arm_features") is not None:
            pair["arm_features"] = spec["arm_features"]
        else:
            stored = info.get("features")
            if isinstance(stored, dict) and stored:
                pair["arm_features"] = {
                    mode: list(stored.get(mode) or []) for mode in MODES if mode in stored
                }
        return pair

    def resolve_new_pairs(self) -> None:
        """Развернуть new_pairs манифеста в обычные пары (или пропустить).

        При ``--create-issues`` создаёт недостающие issue для пар из
        ``new_pairs`` (в порядке манифеста). Если задан ``max_new_pairs``
        (флаг ``--max-new-pairs N`` или поле ``max_new_pairs`` манифеста),
        создаётся не более N новых пар — остальные пропускаются. Это полезно
        для добора до чекпоинта: ``--max-new-pairs 6`` создаст максимум 6 пар,
        а без лимита создаст весь манифест (старое поведение, сохраняется по
        умолчанию). Пары, уже есть в списке или done в отчёте, не считаются в
        лимит и пропускаются.
        """
        pending = self.cfg.get("new_pairs") or []
        if not pending:
            return
        mapping = self.report.get("new_pairs") or {}
        known = {str(pair["pair"]) for pair in self.cfg["pairs"]}
        max_new = self.cfg.get("max_new_pairs")
        created_new = 0
        if not self.cfg.get("create_issues"):
            # Без флага ничего не создаём, но локальный маппинг отчёта уже
            # знает номера — батч может продолжить новую пару.
            restored = 0
            for spec in pending:
                pair = self._known_new_pair(spec, mapping)
                if spec["pair"] in known or pair is None:
                    continue
                self.cfg["pairs"].append(pair)
                known.add(spec["pair"])
                restored += 1
            if restored:
                log(f"new_pairs: {restored} пара(ы) восстановлены из отчёта (--create-issues не нужен)")
                self._flush()
            else:
                log(f"new_pairs: {len(pending)} шаблон(ов) ждут --create-issues — пропуск")
            return
        for spec in pending:
            if max_new is not None and created_new >= max_new:
                log(f"new_pairs: --max-new-pairs {max_new} достигнут — остальные пары пропускаются")
                break
            if spec["pair"] in known:
                log(f"new_pairs: {spec['pair']} уже в списке пар — пропуск")
                continue
            entry = pair_entry(self.report, str(spec["pair"]))
            pair = self._known_new_pair(spec, mapping)
            if entry and entry.get("status") == "done" and pair is not None:
                # Пара уже done; не трогаем её issue (могли быть заархивированы).
                self.cfg["pairs"].append(pair)
                known.add(spec["pair"])
                log(f"new_pairs: {spec['pair']} уже done — номера из отчёта")
                continue
            pair = self.ensure_pair(spec)
            created_new += 1
            self.cfg["pairs"].append(pair)
            known.add(spec["pair"])
            self._flush()

    # ---- главный цикл ---------------------------------------------------
    def _entry_has_runs(self, entry: dict[str, Any]) -> bool:
        """Были ли у пары реальные прогоны (для legacy-записей без features)."""
        if entry.get("status") == "done":
            return True
        for mode in MODES:
            record = entry.get(mode)
            if isinstance(record, dict) and (record.get("run_id") or record.get("status")):
                return True
        return False

    def _features_mismatch(
        self,
        entry: dict[str, Any],
        pair_feats: dict[str, list[str]],
        fingerprint: str,
    ) -> str | None:
        """Расхождение сохранённого набора фич с текущим (None = совпадает/legacy)."""
        stored_fp = entry.get("features_fingerprint")
        if stored_fp:
            if stored_fp == fingerprint:
                return None
            return f"fingerprint {str(stored_fp)[:12]}… != {fingerprint[:12]}…"
        stored = entry.get("features")
        if isinstance(stored, dict) and stored:
            normalized = {mode: list(stored.get(mode) or []) for mode in MODES}
            if normalized != pair_feats:
                return f"features {normalized} != {pair_feats}"
            return None
        # Legacy-запись без features/fingerprint: прошлые прогоны шли на
        # дефолтном наборе. Другой набор нельзя выдать за них; свежая запись
        # без прогонов просто получит features дальше.
        if fingerprint != DEFAULT_FEATURES_FINGERPRINT and self._entry_has_runs(entry):
            return "legacy-запись без features: прошлые прогоны на дефолтном наборе"
        return None

    def run(self) -> dict[str, Any]:
        self.report["started_at"] = utcnow()
        self.report.setdefault("pairs", [])
        processed = 0
        stopped_by_limit = False
        failed_pair = False
        try:
            # --create-issues --max-pairs 0 только создаёт issue: агентов не
            # запускает, слот ключа не нужен — пропускаем busy_active_issues /
            # wait_for_free_slot (статус не slot_busy). Прогон пар
            # (max_pairs > 0) — прежняя логика слота.
            create_issues_only = bool(self.cfg.get("create_issues")) and self.cfg["max_pairs"] == 0
            if not create_issues_only:
                busy = self.wait_for_free_slot()
                if busy:
                    self.status = "slot_busy"
                    self.report["busy_issues"] = busy
                    self.report["error"] = (
                        "основная очередь занята harness:active "
                        + ", ".join(f"#{number}" for number in busy)
                        + "; батч не стартует, переменные не изменены"
                    )
                    log(self.report["error"])
            if self.status != "slot_busy" and not self.cfg.get("skip_preflight"):
                if not self.preflight():
                    self.status = "preflight_failed"
            if self.status not in {"preflight_failed", "slot_busy"}:
                self.resolve_new_pairs()
                self.save_and_set_variables()
                for pair in self.cfg["pairs"]:
                    if self.token_source is not None:
                        # Свежий App-токен на каждую пару: TTL 1ч не должен
                        # истечь посреди активной фазы следующей пары.
                        self.api.refresh_if_stale()
                    if self.cfg["max_pairs"] is not None and processed >= self.cfg["max_pairs"]:
                        log(f"--max-pairs {self.cfg['max_pairs']} достигнут — стоп")
                        stopped_by_limit = True
                        break
                    entry = pair_entry(self.report, pair["pair"])
                    resolved_seed = pair_seed(pair, self.cfg.get("seed"))
                    if entry is None:
                        entry = {
                            "pair": pair["pair"],
                            "baseline": None,
                            "retrieved": None,
                            "status": "pending",
                            "seed": resolved_seed,
                        }
                        self.report["pairs"].append(entry)
                    pair_feats = {
                        mode: pair_features(pair, mode, self.profiles) for mode in MODES
                    }
                    fingerprint = features_fingerprint(pair_feats)
                    mismatch = self._features_mismatch(entry, pair_feats, fingerprint)
                    if mismatch:
                        # done/начатая пара с другим набором фич: старые прогоны
                        # нельзя выдавать за новый эксперимент.
                        entry["status"] = "feature_mismatch"
                        entry["error"] = (
                            f"arm_features изменились с прошлого прогона ({mismatch}); "
                            "нужен новый отчёт или пара с другим именем"
                        )
                        self.status = "feature_mismatch"
                        failed_pair = True
                        self._flush()
                        log(f"{pair['pair']}: feature_mismatch — {entry['error']}")
                        break
                    if entry.get("status") == "done":
                        log(f"{pair['pair']}: уже done в отчёте — пропуск")
                        continue
                    if entry.get("seed") != resolved_seed:
                        # Смена пина на resume: успешные ноги уже шли со старым
                        # seed и не перезапускаются, поэтому пара не должна
                        # приписать себе новый. Без готовых ног пин обновляется.
                        finished = [
                            mode for mode in MODES
                            if (entry.get(mode) or {}).get("status") == "success"
                        ]
                        if finished:
                            warning = (
                                f"{pair['pair']}: seed {resolved_seed} не применён — "
                                f"готовые ноги ({', '.join(finished)}) шли с seed "
                                f"{entry.get('seed')}"
                            )
                            log(f"WARN: {warning}")
                            self.report.setdefault("warnings", []).append(warning)
                            resolved_seed = entry.get("seed")
                        entry["seed"] = resolved_seed
                    processed += 1
                    entry["features"] = pair_feats
                    entry["features_fingerprint"] = fingerprint
                    entry["arm_inputs"] = {
                        mode: arm_agent_inputs(pair_feats[mode]) for mode in MODES
                    }
                    for warning in arm_features_warnings(pair_feats):
                        log(f"WARN: {pair['pair']}: {warning}")
                        self.report.setdefault("warnings", []).append(
                            f"{pair['pair']}: {warning}"
                        )
                    # base_sha — текущий main target'а на старте пары (общий для обоих режимов)
                    target_repo = self.pair_target(pair)[1]
                    base_sha = entry.get("base_sha") or self.api.branch_sha(
                        target_repo, self._default_branch(target_repo)
                    )
                    entry["base_sha"] = base_sha
                    self._flush()
                    failed = None
                    for mode in MODES:
                        result = self.run_mode(pair, mode, int(pair[mode]), base_sha, entry)
                        entry[mode] = result
                        if result.get("status") != "success":
                            failed = result
                            break
                        self._flush()
                    if failed:
                        entry["status"] = "provider_error" if failed.get("status") == "provider_error" else "failed"
                        entry["error"] = failed.get("error")
                        self.status = entry["status"]
                        failed_pair = True
                        self._flush()
                        log(f"{pair['pair']}: {entry['status']} — батч остановлен (пара не засчитана)")
                        break
                    entry["status"] = "done"
                    entry["error"] = None
                    self._flush()
                    log(f"{pair['pair']}: done")
                if not failed_pair:
                    if stopped_by_limit:
                        self.status = "partial"
                    elif all(e.get("status") == "done" for e in self.report["pairs"]):
                        self.status = "completed"
                    else:
                        self.status = "partial"
        except SlotBusyError as exc:
            self.status = "slot_busy"
            self.report["busy_issues"] = (
                [exc.issue] if exc.issue is not None else []
            )
            self.report["error"] = _redact_err(f"{exc}; батч не запущен, переменные восстановлены")
            log(self.report["error"])
        except GitHubError as exc:
            self.status = "failed"
            if is_auth_error(exc):
                self.report["error"] = _redact_err(f"{TOKEN_EXPIRED_MSG} ({exc})")
                log(f"ошибка: {self.report['error']}")
            else:
                self.report["error"] = _redact_err(exc)
                log(f"ошибка: {self.report['error']}")
        except HarnessError as exc:
            self.status = "failed"
            self.report["error"] = _redact_err(str(exc))
            log(f"ошибка: {self.report['error']}")
        except Exception as exc:  # noqa: BLE001 — restore в finally обязан выполниться
            self.status = "failed"
            self.report["error"] = _redact_err(f"unexpected: {exc}")
            log(f"непредвиденная ошибка: {self.report['error']}")
        finally:
            try:
                self.restore_variables()
            except Exception as exc:  # noqa: BLE001 — restore не должен маскировать исходную ошибку
                log(f"WARN: restore variables: {_redact_err(exc)}")
                self.report.setdefault("warnings", []).append(_redact_err(f"restore: {exc}"))
            refreshes = getattr(self.api, "refreshes", None)
            if refreshes:
                self.report["token_refreshes"] = refreshes
            self.report["status"] = self.status
            self.report["finished_at"] = utcnow()
            self._flush()
        return self.report

    def _flush(self) -> None:
        self.report["status"] = self.status
        write_report(self.report_path, self.report)

def _resolve_repo_role(value: Any) -> str:
    """Манифест A-39: значение — роль карты (core/work/…) или готовый
    owner/name (обратная совместимость со старыми манифестами)."""
    text = str(value or "").strip()
    if "/" not in text and text:
        try:
            return canonical_repo(text)
        except Exception:
            return text
    return text


def build_config(args: argparse.Namespace) -> dict[str, Any]:
    manifest: dict[str, Any] = {}
    if args.pairs_file:
        pairs, manifest = load_pairs_file(Path(args.pairs_file))
    elif args.pairs:
        pairs = parse_pairs_spec(args.pairs)
    else:
        default_manifest = Path(__file__).with_name("ab_batch.yml")
        if default_manifest.exists():
            pairs, manifest = load_pairs_file(default_manifest)
        else:
            raise HarnessError("нужны --pairs или --pairs-file (scripts/ab_batch.yml не найден)")

    # new_pairs с явными номерами — уже созданные пары; остальные ждут
    # --create-issues и разрешаются через GitHub API в начале батча.
    pending_new: list[dict[str, Any]] = []
    for spec in manifest.get("new_pairs") or []:
        if spec.get("baseline") is not None and spec.get("retrieved") is not None:
            promoted = {
                "pair": spec["pair"],
                "baseline": int(spec["baseline"]),
                "retrieved": int(spec["retrieved"]),
                "target": spec.get("target"),
            }
            if spec.get("llm"):
                promoted["llm"] = spec["llm"]
            if spec.get("seed") is not None:
                promoted["seed"] = normalize_seed(spec["seed"])
            if spec.get("arm_features") is not None:
                promoted["arm_features"] = spec["arm_features"]
            pairs.append(promoted)
        else:
            pending_new.append(spec)
    names = [str(pair["pair"]) for pair in pairs]
    duplicate = next((name for name in set(names) if names.count(name) > 1), None)
    if duplicate:
        raise HarnessError(f"пара {duplicate} повторяется в манифесте")

    target = args.target or manifest.get("target") or "fain"
    model_route = args.model_route or manifest.get("model_route")
    if not model_route:
        raise HarnessError("нужен --model-route (или model_route в манифесте)")
    issue_repo = (
        args.issue_repo
        or _resolve_repo_role(manifest.get("issue_repo"))
        or os.environ.get("HARNESS_CORE_REPO", "").strip()
        or os.environ.get("GITHUB_REPOSITORY", "").strip()
    )
    if not issue_repo:
        raise HarnessError("issue repo не задан: --issue-repo, model в манифесте или env HARNESS_CORE_REPO/GITHUB_REPOSITORY")
    owner = issue_repo.split("/", 1)[0]
    work_repo = args.work_repo or _resolve_repo_role(manifest.get("work_repo")) or os.environ.get("WORK_REPO", "").strip() or f"{owner}/fah-work"
    target_manifest = load_target(target)
    target_repo = target_manifest["repo"]

    llm = normalize_llm(getattr(args, "llm", ""))
    # CLI --seed важнее манифеста; 0 валиден (проверка is not None, не truthy).
    cli_seed = getattr(args, "seed", None)
    seed = normalize_seed(cli_seed if cli_seed is not None else manifest.get("seed"))
    chain: list[str] = list(DEFAULT_CHAIN)
    if args.routes:
        chain = [r.strip() for r in args.routes.split(",") if r.strip()]
    elif manifest.get("routes"):
        chain = [str(r) for r in manifest["routes"]]

    return {
        "pairs": pairs,
        "new_pairs": pending_new,
        "arm_profiles": manifest.get("arm_profiles") or {},
        "create_issues": bool(args.create_issues),
        "target": target,
        "target_repo": target_repo,
        "issue_repo": issue_repo,
        "work_repo": work_repo,
        "model_route": model_route,
        "chain": chain,
        "dry_run": bool(args.dry_run),
        "max_pairs": args.max_pairs,
        "max_new_pairs": args.max_new_pairs if args.max_new_pairs is not None else manifest.get("max_new_pairs"),
        "report": args.report,
        "probe_artifacts_dir": (
            str(args.probe_artifacts_dir) if getattr(args, "probe_artifacts_dir", None) else None
        ),
        "poll_interval": args.poll_interval,
        "slot_wait_seconds": getattr(args, "slot_wait_seconds", 0),
        "run_timeout": args.run_timeout,
        "publish_timeout": args.publish_timeout,
        "preflight_timeout": args.preflight_timeout,
        "skip_preflight": bool(args.skip_preflight),
        "llm": llm,
        "seed": seed,
    }


def wait_only(args: argparse.Namespace) -> int:
    """Отдельный шаг ожидания слота без App-токена (workflow ab-batch.yml).

    Использует GH_TOKEN из env. Для `HARNESS_SLOT_LEASE` (repository variable)
    встроенный GITHUB_TOKEN не подходит: Actions variables API возвращает 403.
    Поэтому при наличии APP_ID/APP_PRIVATE_KEY ожидание идёт через свежий App
    installation token (с авто-refresh), а не через GITHUB_TOKEN. Код выхода:
    0 — слот свободен, 3 — слот всё ещё занят, 2 — ошибка конфигурации.
    """
    issue_repo = (
        args.issue_repo
        or os.environ.get("HARNESS_CORE_REPO", "").strip()
        or os.environ.get("GITHUB_REPOSITORY", "").strip()
    )
    if not issue_repo:
        print("ошибка: issue repo не задан: --issue-repo или env HARNESS_CORE_REPO/GITHUB_REPOSITORY", file=sys.stderr)
        return 2
    wait_seconds = max(0, int(args.slot_wait_seconds or 0))
    warning = slot_wait_warning(wait_seconds)
    if warning:
        log(f"WARN: {warning}")
    api = GitHub()
    app_id = os.environ.get(APP_ID_ENV, "").strip()
    private_key = os.environ.get(APP_PRIVATE_KEY_ENV, "").strip()
    if app_id and private_key:
        source = AppTokenSource(app_id, private_key, [issue_repo])
        refreshing = RefreshingGitHub(api, source)
        if not refreshing.refresh("wait-for-slot App token"):
            print("ошибка: не удалось выпустить App-токен для ожидания слота", file=sys.stderr)
            return 2
        api = refreshing
    try:
        busy = wait_for_free_slot(api, issue_repo, wait_seconds, args.poll_interval)
    except GitHubError as exc:
        if is_auth_error(exc):
            print(f"ошибка: {TOKEN_EXPIRED_MSG} ({_redact_err(exc)})", file=sys.stderr)
        else:
            print(f"ошибка: {_redact_err(exc)}", file=sys.stderr)
        return 2
    if busy:
        log(f"слот всё ещё занят после ожидания: {', '.join(f'#{n}' for n in busy)}")
        print(json.dumps({"status": "slot_busy", "busy_issues": busy}, ensure_ascii=False))
        return 3
    log("слот свободен")
    print(json.dumps({"status": "slot_free"}, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wait-only", action="store_true",
                        help="только дождаться свободного слота и выйти (0=свободен, 3=занят); App-токен не нужен")
    parser.add_argument("--pairs", help="пары: 'pair11=46:47,pair12=70:71'")
    parser.add_argument("--pairs-file", help="YAML/JSON манифест (см. scripts/ab_batch.yml)")
    parser.add_argument("--create-issues", action="store_true",
                        help="создать недостающие issue для new_pairs (поиск по <!-- ab-pair:pairN -->, без дублей)")
    parser.add_argument("--target", default=None, help="alias target'а (по умолчанию fain)")
    parser.add_argument("--model-route", default=None, help="маршрут модели для pin, напр. nemotron-super-vl-nvidia")
    parser.add_argument("--issue-repo", default=None, help="owner/fah-core (env HARNESS_CORE_REPO/GITHUB_REPOSITORY)")
    parser.add_argument("--work-repo", default=None, help="owner/fah-work (по умолчанию <owner>/fah-work)")
    parser.add_argument("--routes", default=None, help="цепочка маршрутов через запятую (по умолчанию встроенная копия model_chain.json)")
    parser.add_argument("--dry-run", dest="dry_run", action=argparse.BooleanOptionalAction, default=True,
                        help="HARNESS_DRY_RUN=true на время батча (по умолчанию включён; --no-dry-run выключает)")
    parser.add_argument("--max-pairs", type=int, default=None, help="максимум пар за один запуск")
    parser.add_argument("--max-new-pairs", type=int, default=None,
                        help="максимум новых пар, создаваемых из new_pairs манифеста при --create-issues "
                             "(без флага — весь манифест; для добора до чекпоинта --max-new-pairs 6)")
    parser.add_argument("--report", default="ab_batch_report.json", help="путь к отчёту (по умолчанию ./ab_batch_report.json)")
    parser.add_argument("--probe-artifacts-dir", type=Path, default=None,
                        help="сохранять скачанные артефакты прогонов в этот каталог "
                             "(<pair>-<mode>/ на прогон) для probe-гейта; без флага артефакты временные")
    parser.add_argument("--poll-interval", type=int, default=30)
    parser.add_argument("--slot-wait-seconds", type=int, default=0,
                        help="сколько ждать свободный слот при harness:active (0 = сразу slot_busy)")
    parser.add_argument("--run-timeout", type=int, default=7200, help="таймаут одного agent run, сек")
    parser.add_argument("--publish-timeout", type=int, default=1800)
    parser.add_argument("--preflight-timeout", type=int, default=900)
    parser.add_argument("--skip-preflight", action="store_true", help="не гонять work/check-models перед батчем")
    parser.add_argument("--llm", choices=["", "freellmapi"], default="",
                        help="LLM-роут для всех пар батча (freellmapi = локальный OpenAI-compatible роутер через HERMES_BASE_URL); пару можно переопределить полем llm в манифесте")
    parser.add_argument("--seed", type=int, default=None,
                        help="seed-пин для обеих ног каждой пары (по умолчанию None — без пина; для A/B-NEW нужен 42); пару можно переопределить полем seed в манифесте")
    args = parser.parse_args(argv)

    if args.wait_only:
        return wait_only(args)

    try:
        config = build_config(args)
    except HarnessError as exc:
        print(f"ошибка: {_redact_err(exc)}", file=sys.stderr)
        return 2

    api = GitHub()
    token_source = token_source_from_env(config)
    if token_source is not None:
        log(
            "auto-refresh App-токена включён (APP_ID + APP_PRIVATE_KEY): свежий "
            f"installation-токен на каждую пару/restore, scope: {', '.join(token_source.repositories)}"
        )
    batch = Batch(api, config, token_source=token_source)
    report = batch.run()
    print(json.dumps({"status": report.get("status"), "report": str(batch.report_path)}, ensure_ascii=False))
    return 0 if report.get("status") in {"completed", "partial"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
