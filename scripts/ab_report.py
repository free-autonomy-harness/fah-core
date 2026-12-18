#!/usr/bin/env python3
"""P1.3 + P-H2.1: A/B-отчёт по режимам памяти (baseline/shadow/playbook/retrieved).

Вход — каталог с выгрузками артефактов прогонов: один подкаталог на прогон,
внутри `meta.json` и опционально `memory.json`/`usage.json`/`prompt.txt`.
Факт публикации (merge/revert/итерации) — опциональный `outcomes.json` рядом
с отчётом, заполняется оператором по факту PR. Дополнительные сведения о PR
читаются из `dry_run_prs.json` и сохранённого в каталоге run `ab_report.json`.

Quality-поля (`valid_pr`, `verify_passed`, `merge_sha`, `retries`,
`retry_reason`, `regression_files`, `patch_size`, `cost_usd`) вычисляются только
из записанных доказательств. Отсутствующее доказательство — строка `unknown`,
а не success/failure или ноль. Для scope используются явные `scope_files` /
`allowed_files`; из произвольного текста issue имена файлов не угадываются.
Diffstat принимает число `patch_size`, `diffstat={additions,deletions}` либо
unified diff. Rates в by_mode считаются по известному знаменателю, а счётчики
`*_unknown` показывают исключённые из него прогоны.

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
import fnmatch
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


UNKNOWN = "unknown"


def _first_present(
    sources: list[dict[str, Any]], names: tuple[str, ...]
) -> tuple[bool, Any]:
    """Первое явно записанное поле; ``None`` не теряется, как при ``or``."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        for name in names:
            if name in source:
                return True, source[name]
    return False, None


def _number(value: Any) -> int | float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if result < 0 or result != result or result in (float("inf"), float("-inf")):
        return None
    return int(result) if result.is_integer() else result


def _file_list(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    files: list[str] = []
    for item in value:
        if isinstance(item, dict):
            item = item.get("filename") or item.get("path")
        if not isinstance(item, str) or not item.strip():
            return None
        files.append(item.strip())
    return sorted(set(files))


def _nested_sources(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Поля PR могут лежать как рядом с ``pr``, так и внутри его объекта."""
    result: list[dict[str, Any]] = []
    for source in sources:
        if not isinstance(source, dict):
            continue
        result.append(source)
        for key in ("pr", "pull_request"):
            nested = source.get(key)
            if isinstance(nested, dict):
                result.append(nested)
    return result


def _pr_state(sources: list[dict[str, Any]]) -> bool | str:
    absent = False
    for source in sources:
        # Только однозначно PR-поля: голый ``url`` в meta.json может указывать
        # на issue/прогон, а не на PR, и не может доказывать существование PR.
        for key in ("pr", "pr_number", "number", "pr_url", "html_url"):
            if key not in source:
                continue
            value = source[key]
            if isinstance(value, dict):
                if value:
                    return True
            elif isinstance(value, bool):
                if value:
                    return True
                absent = True
            elif value is None:
                absent = True
            elif isinstance(value, (int, float)):
                if value > 0:
                    return True
                absent = True
            elif isinstance(value, str):
                text = value.strip()
                if text and text.casefold() not in ("none", "null", UNKNOWN):
                    return True
                if text.casefold() in ("none", "null"):
                    absent = True
    return False if absent else UNKNOWN


def _diff_text_size(text: str) -> int | None:
    if not text:
        return 0
    lines = text.splitlines()
    marker = any(
        line.startswith(("diff --git ", "@@", "--- ", "+++ "))
        for line in lines
    )
    if not marker:
        return None
    additions = sum(
        1 for line in lines if line.startswith("+") and not line.startswith("+++")
    )
    deletions = sum(
        1 for line in lines if line.startswith("-") and not line.startswith("---")
    )
    return additions + deletions


def _patch_size_value(value: Any) -> int | float | None:
    numeric = _number(value)
    if numeric is not None:
        return numeric
    if isinstance(value, str):
        return _diff_text_size(value)
    if isinstance(value, list):
        total: int | float = 0
        for item in value:
            size = _patch_size_value(item)
            if size is None:
                return None
            total += size
        return total
    if not isinstance(value, dict):
        return None
    for key in ("total_lines", "total", "lines", "patch_size"):
        if key in value:
            return _patch_size_value(value[key])
    additions_found, additions_raw = _first_present(
        [value], ("additions", "insertions")
    )
    deletions_found, deletions_raw = _first_present([value], ("deletions",))
    if additions_found and deletions_found:
        additions = _number(additions_raw)
        deletions = _number(deletions_raw)
        if additions is not None and deletions is not None:
            return additions + deletions
    return None


def _patch_size(sources: list[dict[str, Any]]) -> int | float | str:
    found, value = _first_present(sources, ("patch_size", "diffstat"))
    if found:
        size = _patch_size_value(value)
        if size is not None:
            return size
    found, value = _first_present(sources, ("patch", "diff"))
    if found and isinstance(value, str):
        size = _diff_text_size(value)
        if size is not None:
            return size
    return UNKNOWN


def _patch_state(sources: list[dict[str, Any]], patch_size: int | float | str) -> bool | str:
    found, value = _first_present(sources, ("patch_nonempty",))
    if found and isinstance(value, bool):
        return value
    if patch_size != UNKNOWN:
        return patch_size > 0
    found, value = _first_present(sources, ("changed_files", "files"))
    if found:
        files = _file_list(value)
        if files is not None:
            return bool(files)
    found, value = _first_present(sources, ("patch", "diff"))
    if found and isinstance(value, str):
        if not value.strip():
            return False
        return True
    return UNKNOWN


def _review_state(sources: list[dict[str, Any]]) -> bool | str:
    evidence = False
    for source in sources:
        found, value = _first_present(
            [source], ("review", "review_verdict", "review_status")
        )
        if not found:
            continue
        evidence = True
        if isinstance(value, dict):
            nested_found, value = _first_present(
                [value], ("verdict", "status", "result", "conclusion", "state")
            )
            if not nested_found:
                return UNKNOWN
        if value is False:
            return False
        if isinstance(value, list):
            if not value:
                return UNKNOWN
            verdicts = value
        else:
            verdicts = [value]
        for verdict in verdicts:
            if not isinstance(verdict, str) or not verdict.strip():
                return UNKNOWN
            text = verdict.strip().upper()
            if text in ("UNKNOWN", "PENDING", "NONE", "NULL", "N/A"):
                # Нет состоявшегося вердикта — это не провал, а отсутствие
                # доказательства: valid_pr не должен становиться false.
                return UNKNOWN
            if text != "PASS":
                return False
    return True if evidence else UNKNOWN


def _verify_part(value: Any) -> tuple[list[Any], bool, bool]:
    """(checks, malformed_or_missing_ok, explicit_error) для verify-фрагмента."""
    if isinstance(value, list):
        return value, False, False
    if not isinstance(value, dict):
        return [], True, value is False
    checks = value.get("checks")
    malformed = not isinstance(checks, list)
    errors = bool(value.get("error") or value.get("errors")) or value.get("ok") is False
    return checks if isinstance(checks, list) else [], malformed, errors


def _verify_state(sources: list[dict[str, Any]]) -> bool | str:
    checks: list[Any] = []
    incomplete = False
    failed = False
    for source in sources:
        fragments: list[Any] = []
        for key in ("verify_checks", "verify"):
            if key in source:
                fragments.append(source[key])
        if "checks" in source:
            # outcomes/dry-run PR могут хранить verify под коротким ``checks``.
            fragments.append({"checks": source["checks"]})
        for attempt in source.get("attempts") or []:
            if isinstance(attempt, dict) and "verify" in attempt:
                fragments.append(attempt["verify"])
        for fragment in fragments:
            part, malformed, errors = _verify_part(fragment)
            checks.extend(part)
            incomplete = incomplete or malformed
            failed = failed or errors
    for check in checks:
        if not isinstance(check, dict):
            incomplete = True
            continue
        if check.get("error") or check.get("errors") or check.get("ok") is False:
            failed = True
        elif check.get("ok") is not True:
            incomplete = True
    if failed:
        return False
    if not checks or incomplete:
        return UNKNOWN
    return True


def _retries(sources: list[dict[str, Any]]) -> int | float | str:
    found, value = _first_present(sources, ("retries",))
    if found:
        retries = _number(value)
        if retries is not None:
            return retries
    return UNKNOWN


def _retry_reason(sources: list[dict[str, Any]]) -> str:
    found, value = _first_present(sources, ("retry_reason",))
    if found and isinstance(value, str) and value.strip():
        return value.strip()
    # Причина берётся только из явного retry_reason, не выдумывается из error.
    for source in sources:
        for attempt in source.get("attempts") or []:
            if not isinstance(attempt, dict):
                continue
            reason = attempt.get("retry_reason")
            if isinstance(reason, str) and reason.strip():
                return reason.strip()
    return UNKNOWN


def _scope_files(source: dict[str, Any]) -> list[str] | None:
    found, value = _first_present([source], ("scope_files", "allowed_files"))
    if not found and isinstance(source.get("task_scope"), dict):
        found, value = _first_present([source["task_scope"]], ("files", "allowed_files"))
    if not found and isinstance(source.get("issue"), dict):
        found, value = _first_present([source["issue"]], ("scope_files", "allowed_files"))
    files = _file_list(value) if found else None
    # Пустой scope чаще означает отсутствие извлечённых правил, а не запрет всех файлов.
    return files if files else None


def _regression_files(sources: list[dict[str, Any]]) -> list[str] | str:
    found, value = _first_present(sources, ("regression_files",))
    if found:
        direct = _file_list(value)
        if direct is not None:
            return direct
    changed: list[str] | None = None
    scope: list[str] | None = None
    for source in sources:
        if changed is None:
            found, value = _first_present([source], ("changed_files", "files"))
            if found:
                changed = _file_list(value)
        if scope is None:
            scope = _scope_files(source)
    if changed is None or scope is None:
        return UNKNOWN

    def allowed(path: str) -> bool:
        for pattern in scope:
            if pattern.endswith("/") and path.startswith(pattern):
                return True
            if fnmatch.fnmatchcase(path, pattern):
                return True
        return False

    return sorted(path for path in changed if not allowed(path))


def extract_quality(
    meta: dict[str, Any],
    outcome: dict[str, Any] | None = None,
    dry_run_pr: dict[str, Any] | None = None,
    report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Детерминированные quality-поля из записанных артефактов одного run.

    Приоритет публикационных фактов: outcomes → dry-run PR → сохранённый
    ab_report → meta. ``unknown`` означает отсутствие доказательства; explicit
    failure в любом обязательном условии valid_pr даёт ``false``.
    """
    sources = _nested_sources(
        [source for source in (outcome, dry_run_pr, report, meta) if isinstance(source, dict)]
    )
    patch_size = _patch_size(sources)
    status_value = meta.get("status")
    if status_value == "success":
        status_ok: bool | str = True
    elif status_value is None:
        status_ok = UNKNOWN
    else:
        status_ok = False
    prerequisites = (
        _pr_state(sources),
        _patch_state(sources, patch_size),
        status_ok,
        _review_state(sources),
    )
    if any(value is False for value in prerequisites):
        valid_pr: bool | str = False
    elif all(value is True for value in prerequisites):
        valid_pr = True
    else:
        valid_pr = UNKNOWN
    merge_found, merge_value = _first_present(sources, ("merge_sha",))
    merge_sha = (
        merge_value.strip()
        if merge_found and isinstance(merge_value, str) and merge_value.strip()
        else UNKNOWN
    )
    return {
        "valid_pr": valid_pr,
        "verify_passed": _verify_state(sources),
        "merge_sha": merge_sha,
        "retries": _retries(sources),
        "retry_reason": _retry_reason(sources),
        "regression_files": _regression_files(sources),
        "patch_size": patch_size,
    }


def dry_run_entry(data: Any, run: str, *, direct: bool = False) -> dict[str, Any]:
    """Найти run в mapping/list dry_run_prs.json без догадок по соседним PR."""
    if direct and isinstance(data, dict):
        if any(key in data for key in ("pr", "number", "pr_number", "pr_url", "html_url")):
            return data
    if isinstance(data, dict):
        if run in data:
            value = data[run]
            if isinstance(value, dict):
                return value
            return {"pr": value}
        for container in ("runs", "prs", "pull_requests"):
            if container in data:
                found = dry_run_entry(data[container], run)
                if found:
                    return found
        return {}
    if isinstance(data, list):
        matches = [
            item for item in data
            if isinstance(item, dict)
            and str(item.get("run") or item.get("run_name") or "") == run
        ]
        return matches[0] if len(matches) == 1 else {}
    return {}


def _embedded_report(run_dir: Path) -> dict[str, Any]:
    data = load_json(run_dir / "ab_report.json")
    rows = data.get("rows")
    if isinstance(rows, list):
        matches = [
            row for row in rows
            if isinstance(row, dict) and row.get("run") == run_dir.name
        ]
        return matches[0] if len(matches) == 1 else {}
    if isinstance(data.get("row"), dict):
        return data["row"]
    return data


def _cost_usd(
    run_dir: Path, usage: dict[str, Any], sources: list[dict[str, Any]]
) -> int | float | str:
    paths = sorted(run_dir.rglob("usage*.json"))
    if paths:
        complete = True
        for path in paths:
            data = load_json(path)
            found, value = _first_present(
                [data], ("estimated_cost", "estimated_cost_usd")
            )
            if not found or _number(value) is None:
                complete = False
        if complete:
            return usage["totals"]["estimated_cost_usd"]
    found, value = _first_present(sources, ("cost_usd",))
    if found:
        cost = _number(value)
        if cost is not None:
            return cost
    return UNKNOWN


def summarize_run(
    run_dir: Path,
    outcomes: dict[str, Any],
    dry_run_prs: Any = None,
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
    local_dry_path = run_dir / "dry_run_prs.json"
    local_dry = load_json(local_dry_path) if local_dry_path.is_file() else {}
    dry = dry_run_entry(dry_run_prs, run_dir.name)
    if not dry and local_dry:
        dry = dry_run_entry(local_dry, run_dir.name, direct=True)
    embedded = _embedded_report(run_dir)
    quality = extract_quality(meta, oc, dry, embedded)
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
        "cost_usd": _cost_usd(run_dir, usage, [oc, dry, embedded, meta]),
        "lessons_selected": len(memory.get("lesson_ids") or []),
        "lessons_skipped": sum(int(v) for v in skipped.values()),
        "playbook": bool(memory.get("playbook")),
        "playbook_sha256": str(memory.get("playbook_sha256") or ""),
        "issue_sha256": issue_body_sha256(meta),
        "merged": oc.get("merged"),
        "reverted": oc.get("reverted"),
        "pr_iterations": oc.get("iterations"),
        "memory_error": memory.get("error"),
    }
    row.update(quality)
    return row


def _load_dry_run_prs(path: Path | None, strict: bool) -> Any:
    if path is None:
        return {}
    if not path.exists():
        if strict:
            raise ValueError(f"--dry-run-prs: файл не найден: {path}")
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        if strict:
            raise ValueError(
                f"--dry-run-prs: не читается JSON ({path}): {exc}"
            ) from exc
        return {}


def build_report(
    artifact_dir: Path,
    outcomes_path: Path | None,
    pairs_path: Path | None = None,
    strict: bool = False,
    dry_run_prs_path: Path | None = None,
) -> dict[str, Any]:
    outcomes: dict[str, Any] = {}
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
    if dry_run_prs_path is None:
        for candidate in (
            artifact_dir / "dry_run_prs.json",
            artifact_dir.parent / "dry_run_prs.json",
        ):
            if candidate.is_file():
                dry_run_prs_path = candidate
                break
    dry_run_prs = _load_dry_run_prs(dry_run_prs_path, strict)
    pairs = load_pairs(pairs_path, strict=strict)
    rows: list[dict[str, Any]] = []
    for run_dir in sorted(p for p in artifact_dir.iterdir() if p.is_dir()):
        row = summarize_run(run_dir, outcomes, dry_run_prs)
        if row:
            rows.append(row)
    by_mode: dict[str, list[dict[str, Any]]] = {mode: [] for mode in MODES}
    for row in rows:
        by_mode.setdefault(row["mode"], []).append(row)

    def legacy_merge_rate(items: list[dict[str, Any]]) -> float | None:
        known = [i for i in items if isinstance(i.get("merged"), bool)]
        if not known:
            return None
        return sum(1 for i in known if i["merged"]) / len(known)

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

    def numeric_values(items: list[dict[str, Any]], field: str) -> list[int | float]:
        return [
            value for item in items
            if isinstance((value := item.get(field)), (int, float))
            and not isinstance(value, bool)
        ]

    def quality_avg(items: list[dict[str, Any]], field: str) -> float | str:
        values = numeric_values(items, field)
        return round(sum(values) / len(values), 2) if values else UNKNOWN

    def bool_stats(items: list[dict[str, Any]], field: str) -> dict[str, Any]:
        known = [item[field] for item in items if isinstance(item.get(field), bool)]
        return {
            f"{field}_count": sum(value is True for value in known),
            f"{field}_rate": round(sum(known) / len(known), 4) if known else UNKNOWN,
            f"{field}_known": len(known),
            f"{field}_unknown": len(items) - len(known),
        }

    summary: dict[str, Any] = {}
    for mode in MODES:
        items = by_mode.get(mode) or []
        merge_values = []
        for item in items:
            if isinstance(item.get("merged"), bool):
                merge_values.append(item["merged"])
            elif item.get("merge_sha") != UNKNOWN:
                merge_values.append(True)
        regressions = [item.get("regression_files") for item in items]
        known_regressions = [value for value in regressions if isinstance(value, list)]
        regression_union = sorted({path for value in known_regressions for path in value})
        retry_reasons = sorted({
            item["retry_reason"] for item in items
            if isinstance(item.get("retry_reason"), str)
            and item["retry_reason"] != UNKNOWN
        })
        costs = numeric_values(items, "cost_usd")
        cost_unknown = len(items) - len(costs)
        known_cost_total = round(sum(costs), 4)
        aggregate: dict[str, Any] = {
            "runs": len(items),
            # Старое поле не меняет смысл; merge_rate дополнительно принимает
            # записанный merge_sha как доказательство реального merge.
            "merged_rate": legacy_merge_rate(items),
            "merge_rate": round(sum(merge_values) / len(merge_values), 4)
            if merge_values else UNKNOWN,
            "merge_known": len(merge_values),
            "merge_unknown": len(items) - len(merge_values),
            "revert_rate": revert_rate(items),
            "avg_attempts": avg(items, "attempts"),
            "avg_wall_time_s": avg(items, "wall_time_s"),
            "total_cost_usd": (
                known_cost_total if costs and not cost_unknown else UNKNOWN
            ),
            "known_cost_usd_total": known_cost_total,
            "cost_usd_known": len(costs),
            "cost_usd_unknown": cost_unknown,
            "avg_lessons_selected": avg(items, "lessons_selected"),
            "avg_retries": quality_avg(items, "retries"),
            "retries_known": len(numeric_values(items, "retries")),
            "retries_unknown": len(items) - len(numeric_values(items, "retries")),
            "retry_reasons": retry_reasons,
            "retry_reason_unknown": sum(
                item.get("retry_reason") == UNKNOWN for item in items
            ),
            "regression_files": regression_union,
            "regression_files_known": len(known_regressions),
            "regression_files_unknown": len(regressions) - len(known_regressions),
            "avg_patch_size": quality_avg(items, "patch_size"),
            "patch_size_known": len(numeric_values(items, "patch_size")),
            "patch_size_unknown": len(items) - len(numeric_values(items, "patch_size")),
        }
        aggregate.update(bool_stats(items, "valid_pr"))
        aggregate.update(bool_stats(items, "verify_passed"))
        summary[mode] = aggregate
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


def _fmt_quality_bool(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return UNKNOWN


def _fmt_quality_rate(aggregate: dict[str, Any], field: str) -> str:
    rate = aggregate.get(f"{field}_rate", UNKNOWN)
    if not isinstance(rate, (int, float)) or isinstance(rate, bool):
        return UNKNOWN
    unknown = aggregate.get(f"{field}_unknown", 0)
    suffix = f" ({unknown} unknown)" if unknown else ""
    return f"{rate:.0%}{suffix}"


def _md_cell(value: Any) -> str:
    if isinstance(value, bool):
        text = _fmt_quality_bool(value)
    elif isinstance(value, list):
        text = ", ".join(str(item) for item in value) if value else "[]"
    else:
        text = str(value if value is not None else UNKNOWN)
    return text.replace("|", "\\|").replace("\n", " ")


def render_markdown(report: dict[str, Any]) -> str:
    lines = ["# A/B: память агента (baseline vs shadow vs playbook vs retrieved)", ""]
    lines.append(
        "| режим | прогонов | merge rate | revert rate | avg attempts | avg wall, с "
        "| cost, $ | уроков в промпте | valid PR | verify | retries avg "
        "| patch size avg | regression files |"
    )
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for mode, agg in report["by_mode"].items():
        reverted = agg["revert_rate"]
        lessons = agg["avg_lessons_selected"]
        regressions = agg.get("regression_files", [])
        regression_text = ", ".join(regressions) if regressions else "[]"
        regression_unknown = agg.get("regression_files_unknown", 0)
        if regression_unknown:
            regression_text += f" ({regression_unknown} runs unknown)"
        lines.append(
            f"| {mode} | {agg['runs']} "
            f"| {_fmt_quality_rate(agg, 'merge')} "
            f"| {'—' if reverted is None else f'{reverted:.0%}'} "
            f"| {agg['avg_attempts'] if agg['avg_attempts'] is not None else '—'} "
            f"| {agg['avg_wall_time_s'] if agg['avg_wall_time_s'] is not None else '—'} "
            f"| {agg['total_cost_usd']} "
            f"| {'—' if lessons is None else lessons} "
            f"| {_fmt_quality_rate(agg, 'valid_pr')} "
            f"| {_fmt_quality_rate(agg, 'verify_passed')} "
            f"| {agg.get('avg_retries', UNKNOWN)} "
            f"| {agg.get('avg_patch_size', UNKNOWN)} "
            f"| {_md_cell(regression_text)} |"
        )
    lines += [
        "",
        "Quality rates используют только известные результаты; unknown не считается ",
        "ни успехом, ни ошибкой. Вердикт по совокупности метрик принимает оператор ",
        "(не по одному прогону) и фиксирует его в HARNESS_RECOVERY_AND_MEMORY_PLAN.md ",
        "(раздел P1.3).",
        "",
        "## Quality по прогонам",
        "",
        "| run | mode | valid_pr | verify_passed | merge_sha | retries | retry_reason "
        "| regression_files | patch_size | cost_usd |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in report.get("rows") or []:
        lines.append(
            f"| {_md_cell(row.get('run'))} | {_md_cell(row.get('mode'))} "
            f"| {_fmt_quality_bool(row.get('valid_pr'))} "
            f"| {_fmt_quality_bool(row.get('verify_passed'))} "
            f"| {_md_cell(row.get('merge_sha', UNKNOWN))} "
            f"| {_md_cell(row.get('retries', UNKNOWN))} "
            f"| {_md_cell(row.get('retry_reason', UNKNOWN))} "
            f"| {_md_cell(row.get('regression_files', UNKNOWN))} "
            f"| {_md_cell(row.get('patch_size', UNKNOWN))} "
            f"| {_md_cell(row.get('cost_usd', UNKNOWN))} |"
        )

    by_pair = report.get("by_pair") or {}
    if by_pair:
        lines += ["", "## Пары: один issue на набор режимов (P-H2.1)", ""]
        lines.append("| пара | режим | прогон | merged | attempts | wall, с | cost, $ | PR iter | body |")
        lines.append("|---|---|---|---|---|---|---|---|---|")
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
                    f"| {body_cell if first else ''} |"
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
                        f"| {body_cell if first else ''} |"
                    )
                    first = False
            if first:  # пара без распознанных режимов — всё равно видна
                lines.append(
                    f"| {pair_id} | — | нет строк | — | — | — | — | — "
                    f"| {body_cell} |"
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
                         help="JSON: run -> {merged, reverted, iterations}")
    parser.add_argument("--dry-run-prs", type=Path, default=None,
                         help="JSON с фактами dry-run PR; по умолчанию ищется "
                              "рядом с каталогом артефактов")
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
        report = build_report(
            args.artifacts,
            args.outcomes,
            args.pairs,
            strict=True,
            dry_run_prs_path=args.dry_run_prs,
        )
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
