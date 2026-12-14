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
from collections.abc import Callable, Iterable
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


def _first(*values: Any) -> Any:
    """Первое непустое значение (None и пустая/whitespace-строка пропускаются).

    False/0 считаются значениями и возвращаются как есть — это известные
    данные, а не отсутствие данных. Типовая валидность здесь не проверяется:
    для quality-полей используйте _first_valid с парсером поля.
    """
    for value in values:
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


def _first_valid(values: Iterable[Any], parser: Callable[[Any], Any | None]) -> Any:
    """Первое значение, которое парсер поля признал валидным (не None).

    Единый приоритет источников quality-полей (meta/outcomes): meta.json
    первым, outcomes.json — только fallback. Пустое/whitespace-значение и
    мусор в первом источнике не маскируют валидное значение из второго:
    кандидат пропускается, если parser вернул None. Валидные 0/False
    парсеры возвращают как 0/False (не None) — они побеждают.
    """
    for value in values:
        parsed = parser(value)
        if parsed is not None:
            return parsed
    return None


def _bool_unknown(value: Any) -> bool | None:
    """Явный bool или int 1/0, иначе None (отсутствие данных ≠ ложно).

    outcomes/meta иногда хранят флаги как 1/0 (не JSON-bool) — такое не
    должно считаться «unknown». Любое другое значение (строка "1", 2, …)
    остаётся неизвестным, никогда не подменяется ложным True/False.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def _int_unknown(value: Any) -> int | None:
    """Целое число, иначе None (отсутствие данных ≠ 0)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _str_unknown(value: Any) -> str | None:
    """Непустая строка, иначе None (отсутствие данных ≠ «»)."""
    if isinstance(value, str):
        v = value.strip()
        return v or None
    return None


_UNKNOWN_COST_VALUES = {"unknown", "unavailable", "none"}


def _cost_marker_unknown(status: Any, source: Any) -> bool:
    """Явная пометка неизвестной цены: cost_status=unknown / cost_source=none."""
    status_norm = str(status or "").strip().lower()
    source_norm = str(source or "").strip().lower()
    return status_norm in _UNKNOWN_COST_VALUES or source_norm in _UNKNOWN_COST_VALUES


def _cost_unknown(run_dir: Path, meta: dict[str, Any], oc: dict[str, Any]) -> bool:
    """True, если артефакт прогона явно помечает цену неизвестной.

    Смотрим usage*.json (cost_status/cost_source пишет провайдер/harness),
    а также meta/outcomes на случай тех же полей там. Маркер побеждает
    числовое estimated_cost (у неизвестной цены оно обычно 0.0-заглушка):
    такой прогон — unknown, а не «потратил 0».
    """
    if _cost_marker_unknown(meta.get("cost_status"), meta.get("cost_source")):
        return True
    if _cost_marker_unknown(oc.get("cost_status"), oc.get("cost_source")):
        return True
    for path in sorted(run_dir.rglob("usage*.json")):
        data = load_json(path)
        if data and _cost_marker_unknown(
            data.get("cost_status"), data.get("cost_source")
        ):
            return True
    return False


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


def summarize_run(run_dir: Path, outcomes: dict[str, Any]) -> dict[str, Any] | None:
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
    # Цена с cost_status=unknown / cost_source=none — unknown (None), не 0.0.
    cost_unknown = _cost_unknown(run_dir, meta, oc)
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
        "cost_usd": None if cost_unknown else usage["totals"]["estimated_cost_usd"],
        "lessons_selected": len(memory.get("lesson_ids") or []),
        "lessons_skipped": sum(int(v) for v in skipped.values()),
        "playbook": bool(memory.get("playbook")),
        "playbook_sha256": str(memory.get("playbook_sha256") or ""),
        "issue_sha256": issue_body_sha256(meta),
        "merged": _bool_unknown(oc.get("merged")),
        "reverted": _bool_unknown(oc.get("reverted")),
        "pr_iterations": oc.get("iterations"),
        "memory_error": memory.get("error"),
        # Детерминированные quality-поля: берутся только из артефактов прогона
        # (meta.json / outcomes.json). Единый приоритет источников для всех
        # полей: meta.json первым, outcomes.json — только fallback, если в
        # meta нет валидного значения (пустое/мусорное значение в meta не
        # маскирует валидное из outcomes — см. _first_valid). Отсутствующие
        # данные — None ("unknown"), никогда не подменяются ложным
        # True/False/0/«» (но валидные 0/False из любого источника — данные).
        "valid_pr": _first_valid(
            (meta.get("valid_pr"), oc.get("valid_pr")), _bool_unknown
        ),
        "verify_passed": _first_valid(
            (meta.get("verify_passed"), oc.get("verify_passed")), _bool_unknown
        ),
        "retry_reason": _first_valid(
            (meta.get("retry_reason"), oc.get("retry_reason")), _str_unknown
        ),
        "patch_size": _first_valid(
            (meta.get("patch_size"), oc.get("patch_size")), _int_unknown
        ),
        "merge_sha": _first_valid(
            (meta.get("merge_sha"), oc.get("merge_sha")), _str_unknown
        ),
    }
    return row


def build_report(
    artifact_dir: Path,
    outcomes_path: Path | None,
    pairs_path: Path | None = None,
    strict: bool = False,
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
    rows: list[dict[str, Any]] = []
    for run_dir in sorted(p for p in artifact_dir.iterdir() if p.is_dir()):
        row = summarize_run(run_dir, outcomes)
        if row:
            rows.append(row)
    by_mode: dict[str, list[dict[str, Any]]] = {mode: [] for mode in MODES}
    for row in rows:
        by_mode.setdefault(row["mode"], []).append(row)

    def merge_rate(items: list[dict[str, Any]]) -> float | None:
        known = [_bool_unknown(i.get("merged")) for i in items]
        known = [v for v in known if v is not None]
        if not known:
            return None
        return sum(1 for v in known if v) / len(known)

    def revert_rate(items: list[dict[str, Any]]) -> float | None:
        # Знаменатель — только прогоны с известным исходом: иначе неполный
        # outcomes.json занижает долю откатов (2 unknown + 1 revert = 33%).
        # int 1/0 считается известным исходом так же, как JSON-bool
        # (_bool_unknown), и не разбавляет долю «unknown»-прогонами.
        known = [_bool_unknown(i.get("reverted")) for i in items]
        known = [v for v in known if v is not None]
        if not known:
            return None
        return sum(1 for v in known if v) / len(known)

    def avg(items: list[dict[str, Any]], field: str) -> float | None:
        values = [number(i.get(field)) for i in items if i.get(field) is not None]
        return round(sum(values) / len(values), 2) if values else None

    def total_cost(items: list[dict[str, Any]]) -> float | None:
        # Неизвестная цена (cost_usd=None) не превращается в 0: если хотя бы у
        # одного прогона цена неизвестна (или прогонов нет) — итог None
        # ("unknown" в markdown); частичная сумма вводила бы в заблуждение.
        if not items or any(i.get("cost_usd") is None for i in items):
            return None
        return round(sum(number(i.get("cost_usd")) for i in items), 4)

    summary: dict[str, Any] = {}
    for mode in MODES:
        items = by_mode.get(mode) or []
        summary[mode] = {
            "runs": len(items),
            "merged_rate": merge_rate(items),
            "revert_rate": revert_rate(items),
            "avg_attempts": avg(items, "attempts"),
            "avg_wall_time_s": avg(items, "wall_time_s"),
            "total_cost_usd": total_cost(items),
            "avg_lessons_selected": avg(items, "lessons_selected"),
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


def _fmt_quality(value: Any) -> str:
    if isinstance(value, bool):
        return "да" if value else "нет"
    return "unknown"


def _fmt_cost_usd(value: Any) -> str:
    """Известная цена как есть; None (unknown) — «unknown», не 0.0/None."""
    return "unknown" if value is None else str(value)


def render_markdown(report: dict[str, Any]) -> str:
    lines = ["# A/B: память агента (baseline vs shadow vs playbook vs retrieved)", ""]
    lines.append("| режим | прогонов | merge rate | revert rate | avg attempts | avg wall, с | cost, $ | уроков в промпте |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for mode, agg in report["by_mode"].items():
        merged = agg["merged_rate"]
        reverted = agg["revert_rate"]
        lessons = agg["avg_lessons_selected"]
        lines.append(
            f"| {mode} | {agg['runs']} "
            f"| {'—' if merged is None else f'{merged:.0%}'} "
            f"| {'—' if reverted is None else f'{reverted:.0%}'} "
            f"| {agg['avg_attempts'] if agg['avg_attempts'] is not None else '—'} "
            f"| {agg['avg_wall_time_s'] if agg['avg_wall_time_s'] is not None else '—'} "
            f"| {_fmt_cost_usd(agg.get('total_cost_usd'))} "
            f"| {'—' if lessons is None else lessons} |"
        )
    lines += [
        "",
        "Вердикт по совокупности метрик принимает оператор (не по одному прогону)",
        "и фиксирует его в HARNESS_RECOVERY_AND_MEMORY_PLAN.md (раздел P1.3).",
    ]

    by_pair = report.get("by_pair") or {}
    if by_pair:
        lines += ["", "## Пары: один issue на набор режимов (P-H2.1)", ""]
        lines.append(
            "| пара | режим | прогон | merged | attempts | wall, с | cost, $ | "
            "PR iter | retry_reason | patch_size | merge_sha | body | valid_pr | verify_passed |"
        )
        lines.append(
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"
        )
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
                    f"| {_fmt_cost_usd(row.get('cost_usd'))} "
                    f"| {'—' if pr is None else pr} "
                    f"| {row.get('retry_reason') or '—'} "
                    f"| {row.get('patch_size') if row.get('patch_size') is not None else '—'} "
                    f"| {(row.get('merge_sha') or '')[:12] or '—'} "
                    f"| {body_cell if first else ''} "
                    f"| {_fmt_quality(row.get('valid_pr'))} "
                    f"| {_fmt_quality(row.get('verify_passed'))} |"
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
                        f"| {_fmt_cost_usd(dup.get('cost_usd'))} "
                        f"| {'—' if pr is None else pr} "
                        f"| {dup.get('retry_reason') or '—'} "
                        f"| {dup.get('patch_size') if dup.get('patch_size') is not None else '—'} "
                        f"| {(dup.get('merge_sha') or '')[:12] or '—'} "
                        f"| {body_cell if first else ''} "
                        f"| {_fmt_quality(dup.get('valid_pr'))} "
                        f"| {_fmt_quality(dup.get('verify_passed'))} |"
                    )
                    first = False
            if first:  # пара без распознанных режимов — всё равно видна
                lines.append(
                    f"| {pair_id} | — | нет строк | — | — | — | — | — | — | — | — | {body_cell} "
                    f"| unknown | unknown |"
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
