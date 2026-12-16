#!/usr/bin/env python3
"""P1.3 + P-H2.1: A/B-отчёт по режимам памяти (baseline/shadow/playbook/retrieved).

Вход — каталог с выгрузками артефактов прогонов: один подкаталог на прогон,
внутри `meta.json` и опционально `memory.json`/`usage.json`/`prompt.txt`.
Факт публикации (merge/revert/итерации) — опциональный `outcomes.json` рядом
с отчётом, заполняется оператором по факту PR.

Quality-поля (#208) вычисляются детерминированно из артефактов, без сети.
Источники фактов по каждому прогону в порядке приоритета (первое известное
значение поля побеждает): запись в `outcomes.json` → per-run `ab_report.json`
→ per-run `dry_run_prs.json` → общий `dry_run_prs.json` каталога артефактов
→ `meta.json`. Если `--outcomes` не задан, `outcomes.json`
ищется в каталоге артефактов. Формы dry_run/ab_report:
run -> запись, список записей с полем `run` или одиночная запись прогона.

- `pr` — номер PR (`pr`/`pr_number`/`pr_url` в источниках);
- `valid_pr` — трёхзначная AND: PR существует, patch непустой, `status=success`,
  review PASS (`review_passed` или `review`/`review_verdict` PASS…). Любой
  компонент False → False; все True → True; иначе None (unknown), а не ложное
  «нет». Явный `valid_pr` из источников — только fallback, когда вычисление
  неизвестно (конвенция fah-shell: passthrough заменён вычислением);
- `verify_passed` — все checks последнего непустого verify-среза True
  (`meta.attempts[].verify`, `verify_checks`, `verify_report`); пустой список
  чеков — unknown, не «пройдено». Явный флаг — только fallback без чеков;
- `merge_sha` — `merge_sha`/`merge_commit_sha`; агрегат `merge_rate` учитывает
  его как merged, даже если `outcomes.merged` неизвестен (`merged_rate`
  сохраняет прежний смысл: только явный `outcomes.merged`);
- `retries`/`retry_reason` — только явные поля источников; из числа attempts
  не выводятся (attempts — попытки маршрутов, не повторы задачи);
- `patch_size` — insertions+deletions из `patch.diff`/`patch` прогона (строки
  +/- без заголовков +++/---); `patch_files` — файлы из diff-заголовков. Без
  файла патча — явный `patch_size`/`patch_files`/`files` источников, иначе None;
- `regression_files` — `patch_files` вне `scope_files`/`allowed_files`
  источников; без scope или без списка файлов — None (unknown), не [];
- `cost_usd` — "unknown", если нет ни одного usable `usage*.json`; 0.0 при
  наличии usage-записи — известное значение (бесплатный маршрут).

Старые поля (wall_time_s, attempts, merged/reverted, merged_rate/revert_rate)
сохраняют прежний смысл; quality-поля и агрегаты — только добавление.

Seed-пин (AB-NEW): строка прогона несёт аддитивное `seed` (первый валидный
из источников/meta, 0 валиден), пара — общий `seed` и `seed_mismatch`
(известные разные seed внутри пары); отсутствие seed — None, не mismatch.

P-H2.1 (парная группировка): опциональный `--pairs FILE` (JSON `run -> pair_id`)
или конвенция имён подкаталогов `pair<N>-<что-то>` → pair=`pair<N>`. Внутри пары
режимы сравниваются напрямую (один и тот же issue). Тело issue берётся из
`meta.json:issue_body` (sha256 полного тела); расхождение хэшей внутри пары —
`body_mismatch: true` у пары; если тел нет ни у одного прогона пары —
`body_unverified: true` (идентичность не проверялась, в markdown «n/a»).
Повторный прогон того же режима не затирает первый: попадает в
`duplicates` и в таблицу с пометкой `(dup)`, а хэши считаются по всем строкам
пары. `baseline_prompt_check` проверяет, что baseline-прогоны **одной пары**
имеют побайтово идентичный `prompt.txt` (у разных задач промпты и обязаны
различаться) и выключенные флаги памяти (`enabled=false, playbook=false`).

Скрипт ничего не решает: он строит таблицу и агрегаты. Вердикт по совокупности
метрик (verified PR rate, revert rate, iterations, wall-time, cost) принимает
и фиксирует в плане оператор — план явно запрещает вывод по одному прогону.

Режим прогона выводится из `memory.json` (его пишет fetch_issue):
- `retrieved` — enabled=true (уроки в промпте);
- `playbook`  — playbook=true, shadow=false, enabled=false (статические правила
  в промпте, снапшот не читается);
- `shadow`    — shadow=true, enabled=false (отчёт пишется, prompt не менялся;
  это также playbook+shadow, где правила намеренно не попали в prompt);
- `baseline`  — все режимы выключены или memory.json отсутствует.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.usage import aggregate, number  # noqa: E402
from scripts.common import SUMMARY_END, SUMMARY_START  # noqa: E402

MODES = ("baseline", "shadow", "playbook", "retrieved")

# Конвенция имён подкаталогов артефактов: `pair<N>-<суффикс>` → пара `pair<N>`.
PAIR_NAME_RE = re.compile(r"^(pair\d+)-")


def derive_mode(memory: dict[str, Any]) -> str:
    enabled = bool(memory.get("enabled"))
    shadow = bool(memory.get("shadow"))
    playbook = bool(memory.get("playbook"))
    if enabled:
        return "retrieved"
    # playbook+shadow не меняет prompt и поэтому остаётся shadow-прогоном,
    # а не отдельным экспериментальным режимом.
    if playbook and not shadow:
        return "playbook"
    if shadow:
        return "shadow"
    return "baseline"


def load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def load_json_any(path: Path) -> Any:
    """JSON любого типа или None; битый файл — отсутствие evidence, не crash."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


# ------------------------------------------------------------------ quality
# Трёхзначная логика: известное значение / None (unknown). Отсутствие данных
# никогда не подменяется ложным True/False/0/"" — иначе агрегаты по качеству
# показывали бы выводы, которых в артефактах нет (#208).

COST_UNKNOWN = "unknown"


def bool_or_none(value: Any) -> bool | None:
    """Явный bool или int 1/0, иначе None."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def int_or_none(value: Any) -> int | None:
    """Целое число (или цифровой JSON-текст/целочисленный float), иначе None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        result = value
    elif isinstance(value, float) and float(value).is_integer():
        result = int(value)
    elif isinstance(value, str):
        try:
            result = int(value.strip())
        except ValueError:
            return None
    else:
        return None
    return result if result >= 0 else None


def seed_or_none(value: Any) -> int | None:
    """Seed пина A/B: целое число (0 валиден), иначе None (unknown/отсутствует).

    bool не seed (True == 1 молча): отбрасывается. Отрицательные значения
    допускаются — plumbing не сужает пины сверх формата int.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and float(value).is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def str_or_none(value: Any) -> str | None:
    """Непустая строка, иначе None."""
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def first_present(sources: list[dict[str, Any]], *keys: str) -> Any:
    """Первое не-None значение по приоритету источников, затем ключей."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source and source[key] is not None:
                return source[key]
    return None


def bool_from_sources(sources: list[dict[str, Any]], *keys: str) -> bool | None:
    """Первый известный bool по источникам; мусорные значения пропускаются."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source:
                value = bool_or_none(source[key])
                if value is not None:
                    return value
    return None


def int_from_sources(sources: list[dict[str, Any]], *keys: str) -> int | None:
    """Первый известный int по источникам; мусорные значения пропускаются."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source:
                value = int_or_none(source[key])
                if value is not None:
                    return value
    return None


def seed_from_sources(sources: list[dict[str, Any]], *keys: str) -> int | None:
    """Первый валидный seed по источникам; мусорные значения пропускаются."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source:
                value = seed_or_none(source[key])
                if value is not None:
                    return value
    return None


def str_from_sources(sources: list[dict[str, Any]], *keys: str) -> str | None:
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source:
                value = str_or_none(source[key])
                if value is not None:
                    return value
    return None


def file_list_or_none(value: Any) -> list[str] | None:
    """Список путей строкой или dict{path|file}; пустой список — известное []."""
    if not isinstance(value, list):
        return None
    out: list[str] = []
    for item in value:
        if isinstance(item, dict):
            item = item.get("path") or item.get("file")
        path = str_or_none(item)
        if path and path not in out:
            out.append(path)
    if value and not out:
        return None  # непустой, но ни одного читаемого пути — unknown, не []
    return out


def list_from_sources(
    sources: list[dict[str, Any]], *keys: str
) -> list[str] | None:
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source:
                result = file_list_or_none(source[key])
                if result is not None:
                    return result
    return None


def parse_patch_text(text: str) -> tuple[int, list[str]]:
    """(patch_size, patch_files) из unified diff.

    patch_size — insertions+deletions (строки +/- без +++/--- заголовков);
    patch_files — пути из `diff --git`/`+++ b/...` в порядке появления.
    """
    size = 0
    files: list[str] = []
    seen: set[str] = set()

    def _add_file(raw: str) -> None:
        path = raw.strip().split("\t")[0].strip()
        if path.startswith("b/"):
            path = path[2:]
        if path and path != "/dev/null" and path not in seen:
            seen.add(path)
            files.append(path)

    for line in str(text or "").splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if parts:
                _add_file(parts[-1])
            continue
        if line.startswith("+++ "):
            _add_file(line[4:])
            continue
        if line.startswith("--- "):
            continue
        if line.startswith("+") or line.startswith("-"):
            size += 1
    return size, files


def patch_stats_from_dir(run_dir: Path) -> tuple[int | None, list[str] | None]:
    """(patch_size, patch_files) из patch.diff/patch прогона; (None, None),
    если файла патча нет. Пустой файл — известное (0, []), как в load_patch."""
    for name in ("patch.diff", "patch"):
        path = Path(run_dir) / name
        if path.is_file():
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None, None
            return parse_patch_text(text)
    return None, None


def _check_ok(check: Any) -> bool:
    """Producer-конвенция verify_pr: ok только явный True (passed — alias)."""
    if not isinstance(check, dict):
        return False
    if "ok" in check:
        return check.get("ok") is True
    if "passed" in check:
        return check.get("passed") is True
    return False


def _checks_from_verify_value(value: Any) -> list[Any] | None:
    if isinstance(value, list) and value:
        return value
    if isinstance(value, dict):
        checks = value.get("checks")
        if isinstance(checks, list) and checks:
            return checks
    return None


def verify_passed_from_sources(sources: list[dict[str, Any]]) -> bool | None:
    """Все checks в последнем непустом verify-срезе — True; пусто — None.

    Ищет verify-срезы (`verify_checks`/`verify_report`/`verify`/`checks`)
    по источникам в порядке приоритета, внутри источника — попытки meta в
    обратном порядке (поздняя попытка замещает раннюю). Явный
    `verify_passed` — fallback только когда чеков нет нигде.
    """
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("verify_checks", "verify_report", "verify", "checks"):
            checks = _checks_from_verify_value(source.get(key))
            if checks:
                return all(_check_ok(check) for check in checks)
        attempts = source.get("attempts")
        if isinstance(attempts, list):
            for attempt in reversed(attempts):
                if not isinstance(attempt, dict):
                    continue
                for key in ("verify_checks", "verify_report", "verify", "checks"):
                    checks = _checks_from_verify_value(attempt.get(key))
                    if checks:
                        return all(_check_ok(check) for check in checks)
    return bool_from_sources(sources, "verify_passed")


_REVIEW_PASS = {"PASS", "PASSED", "APPROVE", "APPROVED", "OK", "SUCCESS"}
_REVIEW_FAIL = {"FAIL", "FAILED", "REJECT", "REJECTED", "PENDING"}


def review_passed_from_sources(sources: list[dict[str, Any]]) -> bool | None:
    """Review PASS по явным полям источников; иные слова — unknown."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        if "review_passed" in source:
            value = bool_or_none(source["review_passed"])
            if value is not None:
                return value
        for key in ("review", "review_verdict", "verdict"):
            if key not in source:
                continue
            word = str_or_none(source[key])
            if word is None:
                continue
            upper = word.upper()
            if upper in _REVIEW_PASS:
                return True
            if upper in _REVIEW_FAIL:
                return False
    return None


_PR_URL_RE = re.compile(r"/pull/(\d+)(?:[/?#].*)?$")


def pr_from_sources(
    sources: list[dict[str, Any]],
) -> tuple[int | None, bool | None]:
    """(номер PR, существует ли PR): (None, None) — неизвестно нигде."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("pr", "pr_number"):
            if key not in source or source[key] is None:
                continue
            value = source[key]
            if isinstance(value, bool):
                return None, value
            if isinstance(value, dict):
                value = value.get("number")
            number = int_or_none(value)
            if number is not None:
                return (number if number > 0 else None), number > 0
            url_text = str_or_none(value)
            if url_text:
                match = _PR_URL_RE.search(url_text)
                if match:
                    return int(match.group(1)), True
        for key in ("pr_url", "pull_url", "url"):
            url_text = str_or_none(source.get(key))
            if url_text:
                match = _PR_URL_RE.search(url_text)
                if match:
                    return int(match.group(1)), True
    return None, None


def _and3(*components: bool | None) -> bool | None:
    """Трёхзначное И: False гасит всё, True требует всех компонентов."""
    result: bool | None = True
    for component in components:
        if component is False:
            return False
        if component is None:
            result = None
    return result


def compute_valid_pr(
    *,
    pr_exists: bool | None,
    patch_size: int | None,
    patch_files: list[str] | None,
    status: Any,
    review_passed: bool | None,
) -> bool | None:
    """valid_pr по определению #208; None — хотя бы один компонент неизвестен
    и ни один не False."""
    if patch_files:
        patch_component: bool | None = True
    elif patch_size is not None:
        patch_component = patch_size > 0
    elif patch_files is not None:
        patch_component = False
    else:
        patch_component = None
    status_component: bool | None
    if status is None:
        status_component = None
    else:
        status_component = str(status).strip().lower() == "success"
    return _and3(pr_exists, patch_component, status_component, review_passed)


def regression_from(patch_files: list[str] | None,
                    scope_files: list[str] | None) -> list[str] | None:
    """Файлы патча вне scope; нужен и scope, и список файлов, иначе None."""
    if patch_files is None or scope_files is None:
        return None
    scope = set(scope_files)
    return sorted({path for path in patch_files if path not in scope})


_ENTRY_KEYS = (
    "pr", "pr_number", "pr_url", "valid_pr", "verify_passed", "merge_sha",
    "merge_commit_sha", "merged", "review", "review_passed", "patch_size",
    "patch_files", "files", "scope_files", "retries", "retry_reason", "seed",
)


def _entry_from_loaded(data: Any, run_name: str) -> dict[str, Any]:
    """Запись прогона из загруженного ab_report/dry_run_prs JSON любой формы."""
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and str(item.get("run") or "") == run_name:
                return item
        if len(data) == 1 and isinstance(data[0], dict):
            return data[0]
        return {}
    if isinstance(data, dict):
        rows = data.get("rows")
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and str(row.get("run") or "") == run_name:
                    return row
            return {}
        candidate = data.get(run_name)
        if isinstance(candidate, dict):
            return candidate
        if str(data.get("run") or run_name) == run_name and any(
            key in data for key in _ENTRY_KEYS
        ):
            return data
    return {}


def load_dry_run_entries(artifact_dir: Path) -> dict[str, dict[str, Any]]:
    """Общий dry_run_prs.json в каталоге артефактов.

    Формы: run -> запись или список записей с полем `run`.
    """
    for candidate in (artifact_dir / "dry_run_prs.json",):
        if not candidate.is_file():
            continue
        data = load_json_any(candidate)
        entries: dict[str, dict[str, Any]] = {}
        if isinstance(data, dict):
            mapping = {str(k): v for k, v in data.items() if isinstance(v, dict)}
            if mapping and len(mapping) == len(data):
                entries = mapping
            elif isinstance(data.get("run"), str) and any(
                key in data for key in _ENTRY_KEYS
            ):
                entries[str(data["run"])] = data
        elif isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and str_or_none(item.get("run")):
                    entries[str(item["run"])] = item
        return entries
    return {}


def strip_run_summary(body: str) -> str:
    """Убрать блок `<!-- harness-summary v1 -->…<!-- /harness-summary -->`.

    Сводку текущего прогона (итерация, план, «Следующий шаг») дописывает в
    тело issue сам харнес — у baseline и retrieved прогонов одной пары она
    разная по построению. Сверять надо постановку задачи, а не состояние
    прогона (живой факт 2026-12-06: пары issues 18/19, 20/21, 22/23 давали
    body_mismatch только из-за этого хвоста).
    """
    text = str(body or "")
    while True:
        start = text.find(SUMMARY_START)
        if start < 0:
            return text
        end = text.find(SUMMARY_END, start)
        if end < 0:
            # Незакрытый блок: считаем телом всё до него (хвост — сводка).
            return text[:start].rstrip()
        text = (text[:start].rstrip() + "\n" + text[end + len(SUMMARY_END):].lstrip("\n")).rstrip() + "\n"


def issue_body_sha256(meta: dict[str, Any]) -> str:
    """sha256 постановки задачи (`issue_body` без run-сводки) из meta.json.

    Поле опционально: если его нет — пустая строка (пара не участвует в
    сверке тел: идентичность не подтверждена, а не «ok»).
    """
    if "issue_body" not in meta:
        return ""
    body = strip_run_summary(str(meta.get("issue_body") or ""))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def pair_from_name(name: str) -> str | None:
    """Fallback-конвенция: имя подкаталога `pair<N>-...` → `pair<N>`."""
    match = PAIR_NAME_RE.match(name)
    return match.group(1) if match else None


def mode_from_name(name: str) -> str | None:
    """Режим из суффикса имени подкаталога (`...-baseline` и т.п.), если есть."""
    for mode in MODES:
        if name.endswith(f"-{mode}"):
            return mode
    return None


def load_pairs(path: Path | None, strict: bool = False) -> dict[str, str]:
    """JSON `run -> pair_id` из `--pairs FILE`; пустой словарь, если файла нет.

    strict=True (CLI): явно переданный, но нечитаемый/некорректный файл —
    ошибка ввода (ValueError), а не молчаливый пустой словарь.
    """
    if not path:
        return {}
    if not path.exists():
        if strict:
            raise ValueError(f"--pairs: файл не найден: {path}")
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        if strict:
            raise ValueError(f"--pairs: не читается JSON ({path}): {exc}") from exc
        return {}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError(
                f"--pairs: ожидается JSON-объект run->pair_id, получено "
                f"{type(raw).__name__}: {path}"
            )
        return {}
    return {str(k): str(v) for k, v in raw.items() if isinstance(v, (str, int))}


def group_pairs(
    rows: list[dict[str, Any]], pairs: dict[str, str]
) -> dict[str, dict[str, Any]]:
    """Сгруппировать строки отчёта по парам: pair_id -> {mode: row}.

    `pairs` — отображение `run -> pair_id` (из `--pairs`); для прогонов без
    записи там действует fallback по имени подкаталога `pair<N>-...`.
    В строку добавляется `pair`; у пары выставляется `body_mismatch: true`,
    если sha256 тел issue внутри пары расходятся; если тел нет ни у одного
    прогона пары — `body_unverified: true` (сверка не проводилась).
    Повторный прогон того же режима не затирает первый: первая строка остаётся
    в `entry[mode]`, повторные — в `entry["duplicates"][mode]` (список), а хэши
    тел считаются по всем строкам пары, включая дубли.
    """
    by_pair: dict[str, dict[str, Any]] = {}
    for row in rows:
        run = str(row.get("run") or "")
        pair_id = pairs.get(run) or pair_from_name(run)
        if not pair_id:
            continue
        row["pair"] = pair_id
        entry = by_pair.setdefault(pair_id, {})
        mode = str(row["mode"])
        if mode in entry:
            entry.setdefault("duplicates", {}).setdefault(mode, []).append(row)
        else:
            entry[mode] = row
    for entry in by_pair.values():
        all_rows = [
            r for r in entry.values() if isinstance(r, dict)
        ] + [
            d
            for dups in (entry.get("duplicates") or {}).values()
            for d in dups
        ]
        hashes = {
            str(r.get("issue_sha256")) for r in all_rows if r.get("issue_sha256")
        }
        entry["body_mismatch"] = len(hashes) > 1
        entry["body_unverified"] = not hashes
        # Seed-пин пары (аддитивно): общий известный seed или mismatch.
        # Отсутствие seed у старых прогонов — не mismatch (unknown).
        seeds = {
            seed for r in all_rows
            if (seed := seed_or_none(r.get("seed"))) is not None
        }
        entry["seed"] = next(iter(seeds)) if len(seeds) == 1 else None
        entry["seed_mismatch"] = len(seeds) > 1
    return by_pair


def baseline_prompt_check(
    artifact_dir: Path, pairs: dict[str, str] | None = None
) -> list[str]:
    """Проверка baseline-прогонов пакета; возвращает список нарушений.

    Baseline-прогон — подкаталог с суффиксом `-baseline` в имени либо (без
    суффикса режима) с `derive_mode(memory) == "baseline"`. Для каждого такого
    прогона:
    - в `memory.json` обязаны быть `enabled=false, playbook=false` (или файла
      нет вообще);
    - `prompt.txt` обязан существовать, и внутри **каждой пары** baseline-
      промпты обязаны совпадать побайтово. Промпты baseline-прогонов РАЗНЫХ
      пар закономерно различаются (номер/тело issue подставляются в шаблон),
      поэтому межпарное сравнение — ложный сигнал и не делается. Пары берутся
      из `pairs` (run -> pair_id) либо по имени `pair<N>-...`; baseline-прогон
      без пары промпт-сверке не подлежит (нет эталона).
    Нарушения — строки с именем прогона.
    """
    violations: list[str] = []
    pairs = pairs or {}
    pair_prompts: dict[str, dict[str, str]] = {}  # pair_id -> {run: digest}
    for run_dir in sorted(p for p in artifact_dir.iterdir() if p.is_dir()):
        if not (run_dir / "meta.json").exists():
            continue  # не прогон — пропускаем, как и summarize_run
        name = run_dir.name
        memory = load_json(run_dir / "memory.json")
        declared = mode_from_name(name)
        if declared is not None:
            is_baseline = declared == "baseline"
        else:
            is_baseline = derive_mode(memory) == "baseline"
        if not is_baseline:
            continue
        if bool(memory.get("enabled")) or bool(memory.get("playbook")):
            violations.append(
                f"{name}: baseline run must have enabled=false, playbook=false "
                f"(memory.json: enabled={memory.get('enabled')!r}, "
                f"playbook={memory.get('playbook')!r})"
            )
        prompt = run_dir / "prompt.txt"
        if not prompt.is_file():
            violations.append(f"{name}: prompt.txt missing in artifact")
            continue
        pair_id = pairs.get(name) or pair_from_name(name)
        if not pair_id:
            continue  # baseline без пары: сверять не с чем
        digest = hashlib.sha256(prompt.read_bytes()).hexdigest()
        pair_prompts.setdefault(pair_id, {})[name] = digest
    for pair_id, runs in sorted(pair_prompts.items()):
        ref_digest = None
        ref_run = None
        for name, digest in sorted(runs.items()):
            if ref_digest is None:
                ref_digest, ref_run = digest, name
            elif digest != ref_digest:
                violations.append(
                    f"{name}: baseline prompt sha256 {digest[:12]}… differs "
                    f"from {ref_run} {ref_digest[:12]}… (пара {pair_id})"
                )
    return violations


def summarize_run(
    run_dir: Path,
    outcomes: dict[str, Any],
    dry_run_entry: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    meta = load_json(run_dir / "meta.json")
    if not meta:
        return None
    memory = load_json(run_dir / "memory.json")
    usage = aggregate(run_dir)
    filtered = memory.get("filtered") or {}
    skipped = filtered.get("skipped") or {}
    attempts = meta.get("attempts")
    if not isinstance(attempts, list):
        attempts = []
    oc = outcomes.get(run_dir.name)
    if not isinstance(oc, dict):
        oc = {}
    # Слои evidence по приоритету (см. заголовок модуля); meta — последний.
    sources: list[dict[str, Any]] = []
    if oc:
        sources.append(oc)
    ab_entry = _entry_from_loaded(
        load_json_any(run_dir / "ab_report.json") if (run_dir / "ab_report.json").is_file() else None,
        run_dir.name,
    )
    if ab_entry:
        sources.append(ab_entry)
    per_run_dry = _entry_from_loaded(
        load_json_any(run_dir / "dry_run_prs.json") if (run_dir / "dry_run_prs.json").is_file() else None,
        run_dir.name,
    )
    if per_run_dry:
        sources.append(per_run_dry)
    if isinstance(dry_run_entry, dict) and dry_run_entry:
        sources.append(dry_run_entry)
    sources.append(meta)

    computed_patch_size, computed_patch_files = patch_stats_from_dir(run_dir)
    patch_size = (
        computed_patch_size
        if computed_patch_size is not None
        else int_from_sources(sources, "patch_size")
    )
    patch_files = (
        computed_patch_files
        if computed_patch_files is not None
        else list_from_sources(sources, "patch_files", "files")
    )
    scope_files = list_from_sources(sources, "scope_files", "allowed_files")
    pr_number, pr_exists = pr_from_sources(sources)
    review_passed = review_passed_from_sources(sources)
    retries = int_from_sources(sources, "retries", "retry_count")
    retry_reason = (
        None if retries == 0
        else str_from_sources(sources, "retry_reason")
    )
    status_value = meta.get("status")
    if status_value is None:
        status_value = first_present(sources, "status")
    valid_pr = compute_valid_pr(
        pr_exists=pr_exists,
        patch_size=patch_size,
        patch_files=patch_files,
        status=status_value,
        review_passed=review_passed,
    )
    if valid_pr is None:
        # Явный valid_pr (конвенция fah-shell) — только fallback, когда
        # вычислить нечего; вычисленное значение всегда побеждает.
        valid_pr = bool_from_sources(sources, "valid_pr")
    row = {
        "run": run_dir.name,
        "pair": None,
        "mode": derive_mode(memory),
        "status": meta.get("status"),
        "route": meta.get("route"),
        "model": meta.get("model"),
        "attempts": len([a for a in attempts if isinstance(a, dict) and a.get("kind") == "route"]),
        "wall_time_s": round(
            sum(number(a.get("duration_s")) for a in attempts if isinstance(a, dict)), 1
        ),
        "api_calls": usage["totals"]["api_calls"],
        "tokens": usage["totals"]["input_tokens"] + usage["totals"]["output_tokens"],
        # Нет ни одной usable usage-записи — стоимость неизвестна, а не 0.
        "cost_usd": (
            usage["totals"]["estimated_cost_usd"] if usage["rows"] else COST_UNKNOWN
        ),
        "lessons_selected": len(memory.get("lesson_ids") or []),
        "lessons_skipped": sum(int(v) for v in skipped.values()),
        "playbook": bool(memory.get("playbook")),
        "playbook_sha256": str(memory.get("playbook_sha256") or ""),
        "issue_sha256": issue_body_sha256(meta),
        "merged": bool_or_none(oc.get("merged")),
        "reverted": bool_or_none(oc.get("reverted")),
        "pr_iterations": oc.get("iterations"),
        "memory_error": memory.get("error"),
        # Seed-пин прогона (аддитивно): первый валидный из источников/meta;
        # старые артефакты без seed — None (unknown), не 0.
        "seed": seed_from_sources(sources, "seed"),
        # Quality-поля #208: вычисленные; отсутствие данных — None (unknown).
        "pr": pr_number,
        "valid_pr": valid_pr,
        "verify_passed": verify_passed_from_sources(sources),
        "merge_sha": str_from_sources(sources, "merge_sha", "merge_commit_sha"),
        "retries": retries,
        "retry_reason": retry_reason,
        "regression_files": regression_from(patch_files, scope_files),
        "patch_size": patch_size,
        "patch_files": patch_files,
    }
    return row


def build_report(
    artifact_dir: Path,
    outcomes_path: Path | None,
    pairs_path: Path | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    outcomes: dict[str, Any] = {}
    if outcomes_path is None:
        # Auto-discovery: только outcomes.json внутри каталога артефактов.
        # Родитель не просматривается: build_report(dir, None) — «исходов нет».
        for candidate in (artifact_dir / "outcomes.json",):
            if candidate.is_file():
                outcomes_path = candidate
                break
    if outcomes_path:
        if not outcomes_path.exists():
            if strict:
                raise ValueError(f"--outcomes: файл не найден: {outcomes_path}")
        else:
            try:
                raw = json.loads(outcomes_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                if strict:
                    raise ValueError(
                        f"--outcomes: не читается JSON ({outcomes_path}): {exc}"
                    ) from exc
                raw = {}
            if isinstance(raw, dict):
                outcomes = raw
            elif strict:
                raise ValueError(
                    f"--outcomes: ожидается JSON-объект run->{{merged,reverted,"
                    f"iterations}}, получено {type(raw).__name__}: {outcomes_path}"
                )
    pairs = load_pairs(pairs_path, strict=strict)
    dry_run_entries = load_dry_run_entries(artifact_dir)
    rows: list[dict[str, Any]] = []
    for run_dir in sorted(p for p in artifact_dir.iterdir() if p.is_dir()):
        row = summarize_run(run_dir, outcomes, dry_run_entries.get(run_dir.name))
        if row:
            rows.append(row)
    by_mode: dict[str, list[dict[str, Any]]] = {mode: [] for mode in MODES}
    for row in rows:
        by_mode.setdefault(row["mode"], []).append(row)

    def merged_rate(items: list[dict[str, Any]]) -> float | None:
        # Прежняя семантика: только явный outcomes.merged.
        known = [i for i in items if isinstance(i.get("merged"), bool)]
        if not known:
            return None
        return sum(1 for i in known if i["merged"]) / len(known)

    def rate_of_known(items: list[dict[str, Any]], field: str) -> float | None:
        # Как merged/revert rates: знаменатель — только известные исходы.
        known = [i[field] for i in items if isinstance(i.get(field), bool)]
        if not known:
            return None
        return sum(1 for value in known if value) / len(known)

    def merge_rate(items: list[dict[str, Any]]) -> float | None:
        # merge_sha — факт merge из артефакта: засчитывается, даже если
        # outcomes.merged неизвестен. Явный merged важнее merge_sha.
        known: list[bool] = []
        for item in items:
            if isinstance(item.get("merged"), bool):
                known.append(item["merged"])
            elif str_or_none(item.get("merge_sha")):
                known.append(True)
        if not known:
            return None
        return sum(1 for value in known if value) / len(known)

    def revert_rate(items: list[dict[str, Any]]) -> float | None:
        # Знаменатель — только прогоны с известным исходом: иначе неполный
        # outcomes.json занижает долю откатов (2 unknown + 1 revert = 33%).
        known = [i for i in items if isinstance(i.get("reverted"), bool)]
        if not known:
            return None
        return sum(1 for i in known if i["reverted"]) / len(known)

    def avg(items: list[dict[str, Any]], field: str) -> float | None:
        values = [number(i.get(field)) for i in items if i.get(field) is not None]
        return round(sum(values) / len(values), 2) if values else None

    summary: dict[str, Any] = {}
    for mode in MODES:
        items = by_mode.get(mode) or []
        known_costs = [
            float(i["cost_usd"]) for i in items
            if isinstance(i.get("cost_usd"), (int, float))
            and not isinstance(i.get("cost_usd"), bool)
        ]
        known_retries = [
            int(i["retries"]) for i in items
            if isinstance(i.get("retries"), int)
            and not isinstance(i.get("retries"), bool)
        ]
        summary[mode] = {
            "runs": len(items),
            "merged_rate": merged_rate(items),
            "revert_rate": revert_rate(items),
            "avg_attempts": avg(items, "attempts"),
            "avg_wall_time_s": avg(items, "wall_time_s"),
            # Сумма только по известным стоимостям; ни одной — None (unknown),
            # а не ложный 0. Полнота суммы видна по cost_known_runs.
            "total_cost_usd": (
                round(sum(known_costs), 4) if known_costs else None
            ),
            "avg_lessons_selected": avg(items, "lessons_selected"),
            "valid_pr_rate": rate_of_known(items, "valid_pr"),
            "verify_pass_rate": rate_of_known(items, "verify_passed"),
            "merge_rate": merge_rate(items),
            "avg_patch_size": avg(items, "patch_size"),
            "retries_total": sum(known_retries) if known_retries else None,
            "retries_known_runs": len(known_retries),
            "cost_known_runs": len(known_costs),
        }
    by_pair = group_pairs(rows, pairs)
    return {
        "rows": rows,
        "by_mode": summary,
        "by_pair": by_pair,
        "baseline_check": baseline_prompt_check(artifact_dir, pairs),
    }


def _fmt_merged(value: Any) -> str:
    if not isinstance(value, bool):
        return "—"
    return "да" if value else "нет"


def _fmt_rate(value: Any) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "—"
    return f"{float(value):.0%}"


def _fmt_quality(value: Any) -> str:
    if isinstance(value, bool):
        return "да" if value else "нет"
    return "unknown"


def render_markdown(report: dict[str, Any]) -> str:
    lines = ["# A/B: память агента (baseline vs shadow vs playbook vs retrieved)", ""]
    lines.append("| режим | прогонов | merged rate | revert rate | avg attempts | avg wall, с | cost, $ | уроков в промпте | valid PR rate | verify rate | merge rate |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for mode, agg in report["by_mode"].items():
        merged = agg["merged_rate"]
        reverted = agg["revert_rate"]
        lessons = agg["avg_lessons_selected"]
        total_cost = agg.get("total_cost_usd")
        lines.append(
            f"| {mode} | {agg['runs']} "
            f"| {'—' if merged is None else f'{merged:.0%}'} "
            f"| {'—' if reverted is None else f'{reverted:.0%}'} "
            f"| {agg['avg_attempts'] if agg['avg_attempts'] is not None else '—'} "
            f"| {agg['avg_wall_time_s'] if agg['avg_wall_time_s'] is not None else '—'} "
            f"| {'unknown' if total_cost is None else total_cost} "
            f"| {'—' if lessons is None else lessons} "
            f"| {_fmt_rate(agg.get('valid_pr_rate'))} "
            f"| {_fmt_rate(agg.get('verify_pass_rate'))} "
            f"| {_fmt_rate(agg.get('merge_rate'))} |"
        )
    lines += [
        "",
        "Вердикт по совокупности метрик принимает оператор (не по одному прогону)",
        "и фиксирует его в HARNESS_RECOVERY_AND_MEMORY_PLAN.md (раздел P1.3).",
    ]

    by_pair = report.get("by_pair") or {}
    if by_pair:
        lines += ["", "## Пары: один issue на набор режимов (P-H2.1)", ""]
        lines.append("| пара | режим | прогон | merged | attempts | wall, с | cost, $ | PR iter | body | valid PR | verify | patch |")
        lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
        for pair_id in sorted(by_pair):
            entry = by_pair[pair_id]
            mismatch = bool(entry.get("body_mismatch"))
            unverified = bool(entry.get("body_unverified"))
            body_cell = "⚠ MISMATCH" if mismatch else ("n/a" if unverified else "ok")
            first = True
            for mode in MODES:
                row = entry.get(mode)
                if not isinstance(row, dict):
                    continue
                pr = row.get("pr_iterations")
                lines.append(
                    f"| {pair_id if first else ''} | {mode} | {row['run']} "
                    f"| {_fmt_merged(row.get('merged'))} "
                    f"| {row.get('attempts')} "
                    f"| {row.get('wall_time_s')} "
                    f"| {row.get('cost_usd')} "
                    f"| {'—' if pr is None else pr} "
                    f"| {body_cell if first else ''} "
                    f"| {_fmt_quality(row.get('valid_pr'))} "
                    f"| {_fmt_quality(row.get('verify_passed'))} "
                    f"| {row.get('patch_size') if row.get('patch_size') is not None else '—'} |"
                )
                first = False
            # Повторные прогоны того же режима — отдельными строками (dup):
            # они не должны исчезать из отчёта и участвуют в сверке тел.
            for mode, dups in sorted((entry.get("duplicates") or {}).items()):
                for dup in dups:
                    pr = dup.get("pr_iterations")
                    lines.append(
                        f"| {pair_id if first else ''} | {mode} (dup) | {dup['run']} "
                        f"| {_fmt_merged(dup.get('merged'))} "
                        f"| {dup.get('attempts')} "
                        f"| {dup.get('wall_time_s')} "
                        f"| {dup.get('cost_usd')} "
                        f"| {'—' if pr is None else pr} "
                        f"| {body_cell if first else ''} "
                        f"| {_fmt_quality(dup.get('valid_pr'))} "
                        f"| {_fmt_quality(dup.get('verify_passed'))} "
                        f"| {dup.get('patch_size') if dup.get('patch_size') is not None else '—'} |"
                    )
                    first = False
            if first:  # пара без распознанных режимов — всё равно видна
                lines.append(
                    f"| {pair_id} | — | нет строк | — | — | — | — | — "
                    f"| {body_cell} | unknown | unknown | — |"
                )

    baseline = report.get("baseline_check")
    if baseline is not None:
        lines += ["", "## Baseline-проверка артефактов (P-H2.1)", ""]
        if baseline:
            lines.append("Нарушения:")
            lines += [f"- {v}" for v in baseline]
        else:
            lines.append(
                "Нарушений нет: baseline-промпты побайтово идентичны внутри "
                "каждой пары, флаги памяти (enabled/playbook) выключены."
            )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", required=True, type=Path,
                         help="каталог: подкаталог на прогон с meta.json/memory.json")
    parser.add_argument("--outcomes", type=Path, default=None,
                         help="JSON: run -> {merged, reverted, iterations, ...}; "
                              "без флага ищется outcomes.json в каталоге артефактов")
    parser.add_argument("--pairs", type=Path, default=None,
                         help="JSON: run -> pair_id (пары A/B); fallback — имя "
                              "подкаталога pair<N>-...")
    parser.add_argument("--report", type=Path, default=None,
                        help="куда записать JSON-отчёт")
    parser.add_argument("--markdown", type=Path, default=None,
                        help="куда записать markdown-таблицу")
    args = parser.parse_args(argv)

    if not args.artifacts.is_dir():
        print(f"error: {args.artifacts} is not a directory", file=sys.stderr)
        return 1
    try:
        report = build_report(args.artifacts, args.outcomes, args.pairs, strict=True)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    markdown = render_markdown(report)
    if args.markdown:
        args.markdown.write_text(markdown, encoding="utf-8")
    print(markdown, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
