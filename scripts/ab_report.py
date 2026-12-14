#!/usr/bin/env python3
"""P1.3 + P-H2.1: A/B-отчёт по режимам памяти (baseline/shadow/playbook/retrieved).

Вход — каталог с выгрузками артефактов прогонов: один подкаталог на прогон,
внутри `meta.json` и опционально `memory.json`/`usage.json`/`prompt.txt`.
Факт публикации (merge/revert/итерации) — опциональный `outcomes.json` рядом
с отчётом, заполняется оператором по факту PR.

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
- `full`      — enabled=true и playbook=true (обе memory-секции в промпте);
- `shadow`    — shadow=true, enabled=false (отчёт пишется, prompt не менялся;
  это также playbook+shadow, где правила намеренно не попали в prompt);
- `baseline`  — все режимы выключены или memory.json отсутствует.

Фичи arm'а (features) берутся по приоритету: `--arms` (явный JSON
`run -> [features]`) → `features.json` прогона → запись `ab_batch_report.json`
(`--batch-report`) → вывод из memory.json (`derive_mode`). Агрегат
`by_features` группирует прогоны по набору фич и считает tri-state rate
(valid PR, verify): неизвестное значение не считается провалом и не занижает
долю. Quality-поля (PR, patch size, review, regression) дополнительно читаются
из sidecar-файлов прогона, если они есть (`publish-report.json`, `pr.json`,
`meta-review.json`, `judge.json`), и из батч-отчёта; отсутствие данных = None.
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

MODES = ("baseline", "shadow", "playbook", "retrieved", "full")

#: Фичи arm'а по режиму памяти (features.json отсутствует → fallback).
MODE_FEATURES: dict[str, list[str]] = {
    "baseline": [],
    "shadow": ["memory_shadow"],
    "playbook": ["meta_evo_playbook"],
    "retrieved": ["memory_lessons"],
    "full": ["memory_full"],
}
#: Флаги, которые features.json добавляет к memory-режиму.
FLAG_FEATURES = (
    ("en_prompt", "en_prompt_ru_response"),
    ("complexity_grading", "complexity_grading"),
)
QUALITY_FIELDS = (
    "valid_pr",
    "verify_passed",
    "patch_size",
    "review_verdict",
    "regression",
    "pr",
    "pr_head_sha",
)

# Конвенция имён подкаталогов артефактов: `pair<N>-<суффикс>` → пара `pair<N>`.
PAIR_NAME_RE = re.compile(r"^(pair\d+)-")


def derive_mode(memory: dict[str, Any]) -> str:
    enabled = bool(memory.get("enabled"))
    shadow = bool(memory.get("shadow"))
    playbook = bool(memory.get("playbook"))
    if shadow and not enabled:
        # Shadow означает «prompt не менять»: playbook+shadow остаётся shadow.
        return "shadow"
    if enabled and playbook:
        # Обе memory-секции в prompt: отдельный экспериментальный режим full.
        return "full"
    if enabled:
        return "retrieved"
    if playbook:
        return "playbook"
    return "baseline"


def _flag_on(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() not in {"", "0", "false", "off", "no", "none"}


def features_from_memory(memory: dict[str, Any]) -> list[str]:
    """Фичи arm'а из memory.json (fallback, когда features.json нет)."""
    return list(MODE_FEATURES.get(derive_mode(memory), []))


def features_from_flags(data: dict[str, Any]) -> list[str]:
    """Фичи arm'а из features.json: memory-режим + флаги Agent-шага."""
    if not isinstance(data, dict) or not data:
        return []
    features: list[str] = []
    mode = str(data.get("memory_mode") or "").strip().lower()
    memory = data.get("memory") if isinstance(data.get("memory"), dict) else {}
    if mode:
        flags = {
            "enabled": mode in {"retrieved", "full"},
            "playbook": mode in {"playbook", "full"},
            "shadow": mode == "shadow",
        }
        features.extend(features_from_memory(flags))
    elif memory:
        features.extend(features_from_memory(memory))
    else:
        features.extend(features_from_memory(data))
    for feature, key in FLAG_FEATURES:
        if _flag_on(data.get(key)):
            features.append(feature)
    return list(dict.fromkeys(features))


def feature_key(features: list[str] | tuple[str, ...] | None) -> str:
    """Ключ группы by_features: отсортированные фичи или bare."""
    return "+".join(sorted(str(f) for f in (features or []))) or "bare"


def features_of(
    memory: dict[str, Any],
    features_data: dict[str, Any] | None = None,
    batch_info: dict[str, Any] | None = None,
    arms_features: list[str] | None = None,
) -> tuple[list[str], str]:
    """Фичи arm'а и источник: --arms → features.json → batch report → memory.

    Последняя ступень выводит memory-режим из memory.json (derive_mode):
    без features.json и батч-отчёта старые прогоны группируются как раньше,
    поэтому by_mode не меняется.
    """
    if arms_features is not None:
        return list(arms_features), "arms"
    if features_data:
        return features_from_flags(features_data), "features.json"
    if batch_info is not None:
        return list(batch_info.get("features") or []), "batch-report"
    return features_from_memory(memory), "memory"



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


def load_batch_index(path: Path | None, strict: bool = False) -> dict[str, Any]:
    """Индекс ab_batch_report.json: features/quality по issue и run_id.

    Артефакты прогонов не всегда знают run_id (meta.json содержит issue), а
    батч-отчёт содержит и issue, и run_id — индексируем по обоим ключам.
    """
    empty: dict[str, Any] = {"by_issue": {}, "by_run": {}, "pairs": {}}
    if not path:
        return empty
    if not path.exists():
        if strict:
            raise ValueError(f"--batch-report: файл не найден: {path}")
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        if strict:
            raise ValueError(f"--batch-report: не читается JSON ({path}): {exc}") from exc
        return empty
    if not isinstance(data, dict) or not isinstance(data.get("pairs"), list):
        if strict:
            raise ValueError(
                f"--batch-report: ожидается JSON ab_batch_report.json с pairs[], "
                f"получено {type(data).__name__}: {path}"
            )
        return empty
    index: dict[str, Any] = {"by_issue": {}, "by_run": {}, "pairs": {}}
    for entry in data["pairs"]:
        if not isinstance(entry, dict):
            continue
        pair_name = entry.get("pair")
        if pair_name:
            index["pairs"][str(pair_name)] = entry
        raw_features = entry.get("features")
        features = raw_features if isinstance(raw_features, dict) else {}
        for mode in ("baseline", "retrieved"):
            record = entry.get(mode)
            if not isinstance(record, dict):
                continue
            info = {
                "pair": pair_name,
                "mode": mode,
                "features": list(features.get(mode) or record.get("features") or []),
                "quality": {field: record.get(field) for field in QUALITY_FIELDS},
                "arm_inputs": record.get("arm_inputs"),
                "wall_s": record.get("wall_s"),
                "cost_usd": record.get("cost_usd"),
            }
            issue = record.get("issue")
            if issue is not None:
                index["by_issue"][str(issue)] = info
            run_id = record.get("run_id")
            if run_id is not None:
                index["by_run"][str(run_id)] = info
    return index


def load_arms(path: Path | None, strict: bool = False) -> dict[str, list[str]]:
    """JSON ``run -> [features]`` из --arms (альтернатива --batch-report)."""
    if not path:
        return {}
    if not path.exists():
        if strict:
            raise ValueError(f"--arms: файл не найден: {path}")
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        if strict:
            raise ValueError(f"--arms: не читается JSON ({path}): {exc}") from exc
        return {}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError(
                f"--arms: ожидается JSON-объект run -> [features], получено "
                f"{type(raw).__name__}: {path}"
            )
        return {}
    out: dict[str, list[str]] = {}
    for run, value in raw.items():
        if isinstance(value, str):
            out[str(run)] = [value] if value else []
        elif isinstance(value, list):
            out[str(run)] = [str(item) for item in value if str(item).strip()]
        elif strict:
            raise ValueError(f"--arms: у {run!r} ожидается список фич, получено {value!r}")
    return out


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


REVIEW_PASS = {"pass", "passed", "success", "ok", "approve", "approved", "lgtm"}
REVIEW_FAIL = {"fail", "failed", "failure", "error", "reject", "rejected", "request_changes"}
VERIFY_OK = {"ok", "pass", "passed", "success", "true"}
VERIFY_FAIL = {"fail", "failed", "error", "failure", "false"}


def review_state(value: Any) -> str:
    if isinstance(value, bool):
        return "pass" if value else "fail"
    if isinstance(value, dict):
        value = value.get("result") or value.get("verdict") or value.get("passed")
    text = str(value or "").strip().lower()
    if text in REVIEW_PASS:
        return "pass"
    if text in REVIEW_FAIL:
        return "fail"
    return "missing"


def tri_verify(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in VERIFY_OK:
        return True
    if text in VERIFY_FAIL:
        return False
    return None


def combine_tristate(values: list[bool | None]) -> bool | None:
    """Свести tri-state: явный False важнее; True только если все известные True.

    None (нет данных/pending) не считается провалом и не тянет результат вниз.
    """
    known = [value for value in values if value is not None]
    if any(value is False for value in known):
        return False
    if known and len(known) == len(values) and all(value is True for value in known):
        return True
    return None


def _opt_number(value: Any) -> float | None:
    """Число или None: bool числом не считается, строки не угадываются.

    Отсутствие значения даёт None, а не 0/False: неизвестное не должно
    выглядеть как измеренный ноль (контракт sidecar-полей).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _opt_int(value: Any) -> int | None:
    """Целое число или None; bool и дробные значения отбрасываются."""
    number = _opt_number(value)
    if number is None or not number.is_integer():
        return None
    return int(number)


def _opt_str(value: Any) -> str | None:
    """Непустая строка или None; bool/числа не превращаются в строку."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _first_key(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if data.get(key) is not None:
            return data[key]
    return None



def patch_size_from_meta(run_dir: Path, meta: dict[str, Any]) -> dict[str, Any] | None:
    """Fallback patch_size без PR API: meta.files + статистика patch.diff."""
    files = meta.get("files")
    size: dict[str, Any] = {
        "files": len(files) if isinstance(files, list) else None,
        "additions": None,
        "deletions": None,
        "lines": None,
    }
    patch = run_dir / "patch.diff"
    if patch.is_file():
        additions = deletions = 0
        diff_files = 0
        try:
            text = patch.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        for line in text.splitlines():
            if line.startswith("diff --git "):
                diff_files += 1
            elif line.startswith("+") and not line.startswith("+++"):
                additions += 1
            elif line.startswith("-") and not line.startswith("---"):
                deletions += 1
        if diff_files or additions or deletions:
            size["files"] = diff_files or size["files"]
            size["additions"] = additions
            size["deletions"] = deletions
            size["lines"] = additions + deletions
    if all(size.get(key) is None for key in ("files", "additions", "deletions")):
        return None
    return size


def regression_flag(row: dict[str, Any]) -> bool | None:
    reg = row.get("regression")
    if isinstance(reg, dict) and isinstance(reg.get("has_regression"), bool):
        return reg["has_regression"]
    return None


#: Sidecar-файлы прогона (роль → имена по порядку; читается первый найденный).
#: Их может положить рядом с meta.json сборщик A/B-артефактов; отсутствие любого
#: из них штатно: quality-поле остаётся None (неизвестно), а не «провал».
SIDECAR_FILES = (
    ("publish-report", ("publish-report.json", "publish_report.json")),
    ("pr", ("pr.json", "pull-request.json")),
    ("meta-review", ("meta-review.json", "meta_review.json")),
    ("judge", ("judge.json", "judged.json")),
)
#: Роли sidecar'ов в фиксированном порядке и обратный индекс «имя файла → роль».
SIDECAR_ROLES = tuple(role for role, _ in SIDECAR_FILES)
SIDECAR_FILE_ROLES = {name: role for role, names in SIDECAR_FILES for name in names}


def _tri_conclusion(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in {"success", "succeeded", "passed", "pass", "ok", "completed", "true"}:
        return True
    if text in {
        "failure", "failed", "fail", "error", "cancelled", "timed_out",
        "timed-out", "action_required", "startup_failure", "false",
    }:
        return False
    return None


def _checks_tristate(checks: Any) -> bool | None:
    """Сводка check-runs: dict name→conclusion или список {name, conclusion}."""
    values: list[bool | None] = []
    if isinstance(checks, dict):
        values = [_tri_conclusion(value) for value in checks.values()]
    elif isinstance(checks, list):
        for item in checks:
            if isinstance(item, dict):
                values.append(_tri_conclusion(_first_key(item, "conclusion", "state", "status", "result")))
            else:
                values.append(_tri_conclusion(item))
    return combine_tristate(values) if values else None


def _norm_verdict(value: Any) -> str | None:
    """pass/fail/None из bool, строки или dict с verdict/result/passed/...

    pending/queued/неизвестные слова дают None: отсутствие вердикта не равно
    провалу (tri-state контракт).
    """
    if isinstance(value, bool):
        return "pass" if value else "fail"
    if isinstance(value, dict):
        for key in (
            "verdict", "result", "conclusion", "review", "passed", "pass",
            "status", "state",
        ):
            if key in value:
                return _norm_verdict(value[key])
        return None
    text = _opt_str(value)
    if text is None:
        return None
    text = text.lower()
    if text in REVIEW_PASS:
        return "pass"
    if text in REVIEW_FAIL:
        return "fail"
    return None


def _norm_merged(data: dict[str, Any]) -> bool | None:
    """merged: только явный bool, state=merged или непустой merged_at.

    Строки/числа в ``merged`` не угадываются (bool ≠ число), отсутствие поля
    даёт None, а не False.
    """
    if not isinstance(data, dict):
        return None
    value = data.get("merged")
    if isinstance(value, bool):
        return value
    state = _opt_str(data.get("state"))
    if state and state.lower() == "merged":
        return True
    if _opt_str(data.get("merged_at")):
        return True
    return None


def load_sidecar(run_dir: Path, role: str) -> dict[str, Any] | None:
    """Первый найденный sidecar роли: ``{"file": имя, "data": JSON}`` или None."""
    for candidate, names in SIDECAR_FILES:
        if candidate != role:
            continue
        for name in names:
            path = run_dir / name
            if not path.is_file():
                continue
            data = load_json(path)
            if data:
                return {"file": path.name, "data": data}
            return None  # файл есть, но пустой/битый: второй не подменяет его
    return None


def load_sidecars(run_dir: Path) -> dict[str, dict[str, Any]]:
    """Все найденные sidecar'ы прогона: роль -> ``{"file", "data"}``."""
    found: dict[str, dict[str, Any]] = {}
    for role in SIDECAR_ROLES:
        item = load_sidecar(run_dir, role)
        if item is not None:
            found[role] = item
    return found


def sidecar_coverage(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Coverage sidecar'ов по строкам отчёта (роль из quality_source).

    ``with_sidecars`` — строки, где прочитан хотя бы один sidecar; по ролям —
    сколько строк имеют каждый файл. Строки без sidecar'ов не считаются
    «провалом», просто не входят в покрытие.
    """
    coverage: dict[str, Any] = {
        "runs": len(items),
        "with_sidecars": 0,
        **{role: 0 for role in SIDECAR_ROLES},
    }
    for item in items:
        names = {
            part.strip()
            for part in str(item.get("quality_source") or "").split(",")
        }
        roles = {SIDECAR_FILE_ROLES[name] for name in names if name in SIDECAR_FILE_ROLES}
        if roles:
            coverage["with_sidecars"] += 1
        for role in roles:
            coverage[role] += 1
    return coverage


def sidecar_quality(run_dir: Path) -> dict[str, Any]:
    """Quality-поля из sidecar-файлов прогона, если они есть.

    Контракт ``SIDECAR_FILES`` (первый найденный файл роли):
    - ``publish-report.json``: ``pr``/``number``, ``conclusion``/``status``/
      ``result``, ``merged``/``state``/``merged_at``, ``checks`` (dict/список);
    - ``pr.json``: ``number``, ``state``, ``merged``/``merged_at``,
      ``head.sha``/``head_sha``, ``changed_files``/``additions``/``deletions``;
    - ``meta-review.json``: ``verdict``/``result``/``conclusion``/``review``;
    - ``judge.json``: ``verdict``/``result``/``passed``/``pass``/``score``.

    Все значения опциональны и нормализуются через ``_opt_*``/``_norm_*``:
    bool не считается числом, отсутствие поля или pending-статус дают None
    (не False/0), merged известен только как явный bool/state=merged/merged_at.
    Возвращает поля записи батч-отчёта (pr, pr_head_sha, pr_state, merged,
    valid_pr, verify_passed, patch_size, review_verdict), judge_score и
    quality_sources (имена прочитанных файлов).
    """
    files = load_sidecars(run_dir)
    if not files:
        return {}
    sources = [item["file"] for item in files.values()]
    publish = (files.get("publish-report") or {}).get("data") or {}
    pr_data = (files.get("pr") or {}).get("data") or {}
    review = (files.get("meta-review") or {}).get("data") or {}
    judge = (files.get("judge") or {}).get("data") or {}

    quality: dict[str, Any] = {}
    pr_number = _opt_int(_first_key(pr_data, "number", "pr", "pull_number", "pull"))
    if pr_number is None:
        pr_number = _opt_int(_first_key(publish, "pr", "pull", "pr_number", "number"))
    if pr_number is not None and pr_number > 0:
        quality["pr"] = pr_number

    head = pr_data.get("head")
    head_sha = _opt_str(
        (head.get("sha") if isinstance(head, dict) else None)
        or pr_data.get("head_sha")
        or publish.get("head_sha")
    )
    if head_sha:
        quality["pr_head_sha"] = head_sha

    # merged: приоритет pr.json → publish-report.json (outcomes выше — в строке).
    merged = _norm_merged(pr_data)
    if merged is None:
        merged = _norm_merged(publish)
    if merged is not None:
        quality["merged"] = merged
    state = _opt_str(pr_data.get("state")) or _opt_str(publish.get("state"))
    if merged is True:
        state = "merged"
    if state:
        quality["pr_state"] = state.lower()

    files_n = _opt_int(_first_key(pr_data, "changed_files", "files"))
    additions = _opt_int(pr_data.get("additions"))
    deletions = _opt_int(pr_data.get("deletions"))
    if files_n is None:
        files_n = _opt_int(_first_key(publish, "changed_files", "files"))
    if additions is None:
        additions = _opt_int(publish.get("additions"))
    if deletions is None:
        deletions = _opt_int(publish.get("deletions"))
    if any(value is not None for value in (files_n, additions, deletions)):
        quality["patch_size"] = {
            "files": files_n,
            "additions": additions,
            "deletions": deletions,
            "lines": (
                additions + deletions
                if additions is not None and deletions is not None
                else None
            ),
        }

    verify_values: list[bool | None] = []
    publish_tri = _tri_conclusion(_first_key(publish, "conclusion", "status", "result"))
    if publish_tri is not None:
        verify_values.append(publish_tri)
    if publish.get("checks") is not None:
        verify_values.append(_checks_tristate(publish.get("checks")))
    if pr_data.get("checks") is not None:
        verify_values.append(_checks_tristate(pr_data.get("checks")))
    verify_passed = combine_tristate(verify_values) if verify_values else None
    if verify_passed is not None:
        quality["verify_passed"] = verify_passed

    review_values = [
        _norm_verdict(_first_key(review, "verdict", "result", "conclusion", "review", "approved")),
        _norm_verdict(_first_key(judge, "verdict", "result", "passed", "pass")),
    ]
    if any(value == "fail" for value in review_values):
        quality["review_verdict"] = "fail"
    elif any(value == "pass" for value in review_values):
        quality["review_verdict"] = "pass"

    # valid_pr: явный провал публикации → False; PR открыт/смержен → True
    # только при известном непустом патче, иначе None (неизвестно).
    if verify_passed is False:
        quality["valid_pr"] = False
    elif pr_number is not None and quality.get("pr_state") in {"open", "merged"}:
        patch = quality.get("patch_size") or {}
        if patch.get("files") is not None:
            quality["valid_pr"] = int(patch["files"]) > 0
        elif patch.get("lines") is not None:
            quality["valid_pr"] = int(patch["lines"]) > 0
    score = _first_key(judge, "score", "grade")
    if _opt_number(score) is not None:
        quality["judge_score"] = float(score)
    quality["quality_sources"] = sources
    return quality



def summarize_run(
    run_dir: Path,
    outcomes: dict[str, Any],
    batch: dict[str, Any] | None = None,
    arms: dict[str, list[str]] | None = None,
) -> dict[str, Any] | None:
    meta = load_json(run_dir / "meta.json")
    if not meta:
        return None
    memory = load_json(run_dir / "memory.json")
    features_data = load_json(run_dir / "features.json")
    usage = aggregate(run_dir)
    filtered = memory.get("filtered") or {}
    skipped = filtered.get("skipped") or {}
    attempts = meta.get("attempts")
    if not isinstance(attempts, list):
        attempts = []
    oc = outcomes.get(run_dir.name)
    if not isinstance(oc, dict):
        oc = {}

    # features: явный --arms → features.json → ab_batch_report.json → memory.
    info = None
    if batch:
        run_id = meta.get("run_id")
        if run_id is None and isinstance(meta.get("run"), dict):
            run_id = meta["run"].get("id")
        if run_id is not None:
            info = batch["by_run"].get(str(run_id))
        if info is None and meta.get("issue") is not None:
            info = batch["by_issue"].get(str(meta["issue"]))
    arms_features = (
        arms.get(run_dir.name) if arms and run_dir.name in arms else None
    )
    features, features_source = features_of(memory, features_data, info, arms_features)

    review_values = [
        review_state(a.get("review")) for a in attempts
        if isinstance(a, dict) and "review" in a
    ]
    if any(value == "fail" for value in review_values):
        agent_review = "fail"
    elif any(value == "pass" for value in review_values):
        agent_review = "pass"
    else:
        agent_review = "missing"
    verify_values = [
        tri_verify(a.get("verify")) for a in attempts
        if isinstance(a, dict) and "verify" in a
    ]
    verify_agent = combine_tristate(verify_values) if verify_values else None

    quality: dict[str, Any] = {field: None for field in QUALITY_FIELDS}
    if info is not None:
        quality.update({k: v for k, v in (info.get("quality") or {}).items()})
    sidecar = sidecar_quality(run_dir)
    for key, value in sidecar.items():
        if key in {"quality_sources", "judge_score"}:
            continue
        if value is not None and quality.get(key) is None:
            quality[key] = value
    fallback_patch = patch_size_from_meta(run_dir, meta)
    if quality.get("patch_size") is None and fallback_patch is not None:
        quality["patch_size"] = fallback_patch
    if quality.get("review_verdict") is None:
        quality["review_verdict"] = "fail" if agent_review == "fail" else "missing"
    if quality.get("verify_passed") is None and verify_agent is False:
        quality["verify_passed"] = False
    quality_sources = list(sidecar.get("quality_sources") or [])
    if info is not None:
        quality_sources.insert(0, "batch-report")
    if not quality_sources:
        quality_sources = ["artifact"]

    # merged: outcomes.json → pr.json → publish-report.json. Не-bool значение
    # (строка/число) считается неизвестным и не перебивает следующий источник.
    merged = oc.get("merged")
    if not isinstance(merged, bool):
        merged = sidecar.get("merged")

    patch = quality.get("patch_size") if isinstance(quality.get("patch_size"), dict) else {}
    row = {
        "run": run_dir.name,
        "pair": None,
        "mode": derive_mode(memory),
        "features": features,
        "feature_key": feature_key(features),
        "features_source": features_source,
        "status": meta.get("status"),
        "route": meta.get("route"),
        "model": meta.get("model"),
        "issue": meta.get("issue"),
        "attempts": len([a for a in attempts if isinstance(a, dict) and a.get("kind") == "route"]),
        "wall_time_s": round(
            sum(number(a.get("duration_s")) for a in attempts if isinstance(a, dict)), 1
        ),
        "api_calls": usage["totals"]["api_calls"],
        "tokens": usage["totals"]["input_tokens"] + usage["totals"]["output_tokens"],
        "cost_usd": usage["totals"]["estimated_cost_usd"],
        "lessons_selected": len(memory.get("lesson_ids") or []),
        "lessons_skipped": sum(int(v) for v in skipped.values()),
        "playbook": bool(memory.get("playbook")),
        "playbook_sha256": str(memory.get("playbook_sha256") or ""),
        "issue_sha256": issue_body_sha256(meta),
        "merged": merged,
        "reverted": oc.get("reverted"),
        "pr_iterations": oc.get("iterations"),
        "memory_error": memory.get("error"),
        "pr": quality.get("pr"),
        "pr_head_sha": quality.get("pr_head_sha"),
        "pr_state": quality.get("pr_state"),
        "valid_pr": quality.get("valid_pr"),
        "verify_passed": quality.get("verify_passed"),
        "verify_agent": verify_agent,
        "review_agent": agent_review,
        "patch_size": quality.get("patch_size"),
        "patch_files": patch.get("files"),
        "patch_lines": patch.get("lines"),
        "review_verdict": quality.get("review_verdict"),
        "regression": quality.get("regression"),
        "judge_score": sidecar.get("judge_score"),
        "quality_source": ",".join(quality_sources),
    }
    return row


def build_report(
    artifact_dir: Path,
    outcomes_path: Path | None,
    pairs_path: Path | None = None,
    strict: bool = False,
    batch_report_path: Path | None = None,
    arms_path: Path | None = None,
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
    pairs = load_pairs(pairs_path, strict=strict)
    batch = load_batch_index(batch_report_path, strict=strict)
    arms = load_arms(arms_path, strict=strict)
    rows: list[dict[str, Any]] = []
    for run_dir in sorted(p for p in artifact_dir.iterdir() if p.is_dir()):
        row = summarize_run(run_dir, outcomes, batch, arms)
        if row:
            rows.append(row)
    by_mode: dict[str, list[dict[str, Any]]] = {mode: [] for mode in MODES}
    for row in rows:
        by_mode.setdefault(row["mode"], []).append(row)

    def merge_rate(items: list[dict[str, Any]]) -> float | None:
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

    def rate_summary(items: list[dict[str, Any]], field: str) -> dict[str, Any]:
        """Tri-state rate: знаменатель — только известные True/False."""
        known = [i[field] for i in items if isinstance(i.get(field), bool)]
        if not known:
            return {"known": 0, "passed": 0, "rate": None}
        passed = sum(1 for value in known if value)
        return {
            "known": len(known),
            "passed": passed,
            "rate": round(passed / len(known), 4),
        }

    def avg_field(items: list[dict[str, Any]], field: str) -> float | None:
        values = [
            float(i[field]) for i in items
            if isinstance(i.get(field), (int, float)) and not isinstance(i.get(field), bool)
        ]
        return round(sum(values) / len(values), 2) if values else None

    def regressions_of(items: list[dict[str, Any]]) -> tuple[int, int]:
        values = [regression_flag(i) for i in items]
        known = [value for value in values if value is not None]
        return sum(1 for value in known if value), len(known)

    def approve_rate(items: list[dict[str, Any]]) -> float | None:
        """Доля approve среди известных вердиктов review (pass/fail)."""
        known = [
            item.get("review_verdict") for item in items
            if item.get("review_verdict") in {"pass", "fail"}
        ]
        if not known:
            return None
        return round(sum(1 for value in known if value == "pass") / len(known), 4)

    summary: dict[str, Any] = {}
    for mode in MODES:
        items = by_mode.get(mode) or []
        summary[mode] = {
            "runs": len(items),
            "merged_rate": merge_rate(items),
            "revert_rate": revert_rate(items),
            "avg_attempts": avg(items, "attempts"),
            "avg_wall_time_s": avg(items, "wall_time_s"),
            "total_cost_usd": round(sum(number(i.get("cost_usd")) for i in items), 4),
            "avg_lessons_selected": avg(items, "lessons_selected"),
            "approve_rate": approve_rate(items),
            "avg_judge_score": avg_field(items, "judge_score"),
            "sidecars": sidecar_coverage(items),
        }

    by_features: dict[str, Any] = {}
    for row in rows:
        by_features.setdefault(row["feature_key"], []).append(row)
    features_summary: dict[str, Any] = {}
    for key, items in sorted(by_features.items()):
        review = {"pass": 0, "fail": 0, "missing": 0}
        for item in items:
            verdict = item.get("review_verdict")
            review[verdict if verdict in review else "missing"] += 1
        regressions, regression_known = regressions_of(items)
        features_summary[key] = {
            "features": list(items[0]["features"]),
            "runs": len(items),
            "little_data": len(items) < 3,
            "valid_pr": rate_summary(items, "valid_pr"),
            "verify_passed": rate_summary(items, "verify_passed"),
            "merged_rate": merge_rate(items),
            "revert_rate": revert_rate(items),
            "avg_patch_files": avg_field(items, "patch_files"),
            "avg_patch_lines": avg_field(items, "patch_lines"),
            "review": review,
            "regressions": regressions,
            "regression_known": regression_known,
            "avg_attempts": avg(items, "attempts"),
            "avg_wall_time_s": avg(items, "wall_time_s"),
            "total_cost_usd": round(sum(number(i.get("cost_usd")) for i in items), 4),
            "avg_lessons_selected": avg(items, "lessons_selected"),
        }

    by_pair = group_pairs(rows, pairs)
    return {
        "rows": rows,
        "by_mode": summary,
        "by_features": features_summary,
        "by_pair": by_pair,
        "baseline_check": baseline_prompt_check(artifact_dir, pairs),
    }


def _fmt_merged(value: Any) -> str:
    if not isinstance(value, bool):
        return "—"
    return "да" if value else "нет"


def _fmt_rate(value: dict[str, Any] | None) -> str:
    if not isinstance(value, dict) or not value.get("known"):
        return "—"
    rate = value.get("rate")
    if rate is None:
        return "—"
    return f"{rate:.0%} ({value.get('passed')}/{value.get('known')})"


def _fmt_any(value: Any) -> str:
    return "—" if value is None else str(value)


def render_markdown(report: dict[str, Any]) -> str:
    lines = ["# A/B: память агента (baseline vs shadow vs playbook vs retrieved vs full)", ""]
    features_agg = report.get("by_features") or {}
    if features_agg:
        lines += ["## По фичам arm'а: качество кода", ""]
        lines.append("| features | runs | valid PR | verify | avg patch files/lines | review pass/fail/missing | regressions | merge/revert |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for key, agg in features_agg.items():
            marker = " ⚠ мало данных" if agg.get("little_data") else ""
            review = agg.get("review") or {}
            merged, reverted = agg.get("merged_rate"), agg.get("revert_rate")
            lines.append(
                f"| {key}{marker} | {agg['runs']} "
                f"| {_fmt_rate(agg.get('valid_pr'))} "
                f"| {_fmt_rate(agg.get('verify_passed'))} "
                f"| {_fmt_any(agg.get('avg_patch_files'))} / {_fmt_any(agg.get('avg_patch_lines'))} "
                f"| {review.get('pass', 0)}/{review.get('fail', 0)}/{review.get('missing', 0)} "
                f"| {agg.get('regressions', 0)}/{agg.get('regression_known', 0)} "
                f"| {'—' if merged is None else f'{merged:.0%}'}/{'—' if reverted is None else f'{reverted:.0%}'} |"
            )
        lines += [
            "",
            "Rate считается только по известным значениям (tri-state: неизвестное "
            "не считается провалом). При runs < 3 — «мало данных», выводов не делать.",
        ]
    lines += ["", "## По режимам памяти", ""]
    # Новые quality-колонки добавляются только при данных и одинаково во всех
    # строках таблицы (header/separator/каждый режим).
    mode_quality = any(
        agg.get("approve_rate") is not None or agg.get("avg_judge_score") is not None
        for agg in report["by_mode"].values()
    )
    mode_header = [
        "режим", "прогонов", "merge rate", "revert rate", "avg attempts",
        "avg wall, с", "cost, $", "уроков в промпте",
    ]
    if mode_quality:
        mode_header += ["approve rate", "avg judge"]
    lines.append("| " + " | ".join(mode_header) + " |")
    lines.append("|" + "|".join("---" for _ in mode_header) + "|")
    for mode, agg in report["by_mode"].items():
        merged = agg["merged_rate"]
        reverted = agg["revert_rate"]
        lessons = agg["avg_lessons_selected"]
        cells = [
            mode,
            str(agg["runs"]),
            "—" if merged is None else f"{merged:.0%}",
            "—" if reverted is None else f"{reverted:.0%}",
            "—" if agg["avg_attempts"] is None else str(agg["avg_attempts"]),
            "—" if agg["avg_wall_time_s"] is None else str(agg["avg_wall_time_s"]),
            str(agg["total_cost_usd"]),
            "—" if lessons is None else str(lessons),
        ]
        if mode_quality:
            approve = agg.get("approve_rate")
            cells.append("—" if approve is None else f"{approve:.0%}")
            cells.append(_fmt_any(agg.get("avg_judge_score")))
        lines.append("| " + " | ".join(cells) + " |")
    lines += [
        "",
        "Вердикт по совокупности метрик принимает оператор (не по одному прогону)",
        "и фиксирует его в HARNESS_RECOVERY_AND_MEMORY_PLAN.md (раздел P1.3).",
    ]

    by_pair = report.get("by_pair") or {}
    if by_pair:
        def pair_rows_of(entry: dict[str, Any]) -> list[dict[str, Any]]:
            found = [
                entry[mode] for mode in MODES if isinstance(entry.get(mode), dict)
            ]
            for dups in (entry.get("duplicates") or {}).values():
                found.extend(d for d in dups if isinstance(d, dict))
            return found

        all_pair_rows = [
            row for entry in by_pair.values() for row in pair_rows_of(entry)
        ]
        # Новые колонки — только при данных; набор колонок общий для header,
        # обычных, dup- и «пустой» строк, чтобы число колонок не расходилось.
        optional: list[str] = []
        if any(row.get("pr") is not None for row in all_pair_rows):
            optional.append("PR")
        if any(
            row.get("patch_files") is not None or row.get("patch_lines") is not None
            for row in all_pair_rows
        ):
            optional.append("patch files/lines")
        if any(row.get("review_verdict") in {"pass", "fail"} for row in all_pair_rows):
            optional.append("review")
        if any(row.get("judge_score") is not None for row in all_pair_rows):
            optional.append("judge")

        def quality_cells(row: dict[str, Any]) -> list[str]:
            cells: list[str] = []
            if "PR" in optional:
                cells.append(_fmt_any(row.get("pr")))
            if "patch files/lines" in optional:
                files, diff_lines = row.get("patch_files"), row.get("patch_lines")
                cells.append(
                    "—" if files is None and diff_lines is None
                    else f"{_fmt_any(files)}/{_fmt_any(diff_lines)}"
                )
            if "review" in optional:
                cells.append(_fmt_any(row.get("review_verdict")))
            if "judge" in optional:
                cells.append(_fmt_any(row.get("judge_score")))
            return cells

        def pair_line(pair_id: str, mode: str, row: dict[str, Any], body: str) -> str:
            pr_iter = row.get("pr_iterations")
            cells = [
                pair_id,
                mode,
                str(row.get("run")),
                _fmt_merged(row.get("merged")),
                str(row.get("attempts")),
                str(row.get("wall_time_s")),
                str(row.get("cost_usd")),
                "—" if pr_iter is None else str(pr_iter),
                body,
            ] + quality_cells(row)
            return "| " + " | ".join(cells) + " |"

        lines += ["", "## Пары: один issue на набор режимов (P-H2.1)", ""]
        pair_header = [
            "пара", "режим", "прогон", "merged", "attempts", "wall, с",
            "cost, $", "PR iter", "body",
        ] + optional
        lines.append("| " + " | ".join(pair_header) + " |")
        lines.append("|" + "|".join("---" for _ in pair_header) + "|")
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
                lines.append(pair_line(
                    pair_id if first else "", mode, row, body_cell if first else ""
                ))
                first = False
            # Повторные прогоны того же режима — отдельными строками (dup):
            # они не должны исчезать из отчёта и участвуют в сверке тел.
            for mode, dups in sorted((entry.get("duplicates") or {}).items()):
                for dup in dups:
                    lines.append(pair_line(
                        pair_id if first else "", f"{mode} (dup)", dup,
                        body_cell if first else "",
                    ))
                    first = False
            if first:  # пара без распознанных режимов — всё равно видна
                cells = [
                    pair_id, "—", "нет строк", "—", "—", "—", "—", "—", body_cell,
                ] + ["—"] * len(optional)
                lines.append("| " + " | ".join(cells) + " |")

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
    features_agg = report.get("by_features") or {}
    if features_agg:
        lines += ["", "## Диагностика (не решающие метрики: wall-time и cost)", ""]
        lines.append("| features | avg wall, с | cost, $ | avg attempts | avg уроков |")
        lines.append("|---|---|---|---|---|")
        for key, agg in features_agg.items():
            lines.append(
                f"| {key} | {_fmt_any(agg.get('avg_wall_time_s'))} "
                f"| {agg.get('total_cost_usd')} "
                f"| {_fmt_any(agg.get('avg_attempts'))} "
                f"| {_fmt_any(agg.get('avg_lessons_selected'))} |"
            )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", required=True, type=Path,
                         help="каталог: подкаталог на прогон с meta.json/memory.json")
    parser.add_argument("--outcomes", type=Path, default=None,
                         help="JSON: run -> {merged, reverted, iterations}")
    parser.add_argument("--pairs", type=Path, default=None,
                         help="JSON: run -> pair_id (пары A/B); fallback — имя "
                              "подкаталога pair<N>-...")
    parser.add_argument("--batch-report", type=Path, default=None,
                         help="ab_batch_report.json: features и quality-поля по issue/run_id")
    parser.add_argument("--arms", type=Path, default=None,
                         help="JSON: run -> [features] (альтернатива --batch-report)")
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
            batch_report_path=args.batch_report,
            arms_path=args.arms,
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
