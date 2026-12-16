#!/usr/bin/env python3
"""Агрегатор A/B-результатов памяти: retrieved против baseline.

Вход — один или несколько путей к ``ab_batch_report.json`` (файл или
директория; директории обходятся рекурсивно, берутся ``*ab_batch_report*.json``).
Для каждой пары и режима побеждает **последняя** запись по ``finished_at``
отчёта: повторные отчёты не суммируются, а попадают в ``duplicates``.

Качественное сравнение идёт только по «сравнимым» парам — обе руки дошли до
``status=success``. Пары с ``provider_error`` / ``slot_busy`` видны в счётчиках,
но из качества исключены; неполные пары (одна рука не отработала) не
засчитываются. Вердикт выдаётся только при ``--min-pairs`` (по умолчанию 50)
сравнимых парах; иначе ``insufficient_data``.

Победитель: больше успешных PR; при равенстве — меньше медианный ``wall_s``
(ниже лучше), затем меньше суммарный ``cost_usd``; иначе ``tie``.

Quality-агрегаты (#208) считаются по тем же сравнимым парам и только по
известным исходам ног (`valid_pr`/`verify_passed` bool, `merge_sha`,
`patch_size`, `retries`): unknown (None/строка "unknown") не считается ни
успехом, ни провалом и не попадает в знаменатель. Вердикт это не меняет —
сравнение по качеству доступно по долям/delta, прежний критерий сохранён
для совместимости.

Seed-пин: пара с разными известными seed ног (нога → запись пары → отчёт)
не сравнима; отсутствие seed у старых артефактов пина не блокирует.

Ничего не запускает и не меняет: только читает отчёты и печатает JSON/Markdown.
Перед выводом все строки проходят redaction секретов и query-параметров
``api_key``/``token`` — в отчёт не попадают ни токены, ни ссылки с ними.
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import redact_obj  # noqa: E402
from scripts.ab_report import seed_or_none  # noqa: E402

MODES = ("baseline", "retrieved")
REPORT_GLOB = "*ab_batch_report*.json"
DEFAULT_MIN_PAIRS = 50

# Токены в query-строке: ?api_key=...&token=... -> ***. Значение не захватываем
# в вывод, поэтому даже случайный секрет не переживёт redaction.
QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:api[_-]?key|access[_-]?token|auth[_-]?token|token|secret)=)[^&\s\"'`<>]+"
)
BEARER_RE = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]+")


def redact_text(text: str) -> str:
    """Убрать секреты из строки: env/known-паттерны + query api_key/token."""
    out = redact_obj(str(text))
    out = QUERY_SECRET_RE.sub(r"\1***", out)
    out = BEARER_RE.sub(r"\1***", out)
    return out


def redact_payload(obj: Any) -> Any:
    """Рекурсивный redaction произвольной JSON-структуры."""
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, list):
        return [redact_payload(item) for item in obj]
    if isinstance(obj, dict):
        return {redact_text(str(key)): redact_payload(value) for key, value in obj.items()}
    return obj


# ---------------------------------------------------------------- discovery
def discover_reports(paths: list[str]) -> list[Path]:
    """Файлы отчётов из входных путей (директории — рекурсивно), без дублей."""
    found: list[Path] = []
    seen: set[Path] = set()
    for raw in paths:
        path = Path(raw)
        candidates: list[Path] = []
        if path.is_dir():
            candidates = sorted(path.rglob(REPORT_GLOB))
        elif path.is_file():
            candidates = [path]
        else:
            raise FileNotFoundError(f"путь не найден: {path}")
        for candidate in candidates:
            resolved = candidate.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            found.append(candidate)
    return found


def load_report(path: Path) -> dict[str, Any] | None:
    """Прочитать отчёт; None — если это не JSON-объект с массивом pairs."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("pairs"), list):
        return None
    return data


def timestamp_key(value: Any) -> float:
    """ISO-метка -> epoch; невалидная/пустая — самый старый вариант."""
    if not value:
        return float("-inf")
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return float("-inf")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def report_stamp(report: dict[str, Any]) -> str:
    value = report.get("finished_at") or report.get("started_at") or ""
    return str(value)


# ---------------------------------------------------------------- collection
def collect_latest(reports: list[tuple[Path, dict[str, Any]]]) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Последняя запись на (pair, mode) по finished_at; дубликаты — в список.

    Возвращает (latest, duplicates). latest[pair][mode] = {"entry": <result>,
    "report": path, "finished_at": ..., "status": ...}. Дубликаты pair+mode
    не суммируются: старая запись только фиксируется в отчёте.
    """
    latest: dict[str, dict[str, Any]] = {}
    candidates: dict[tuple[str, str], list[dict[str, Any]]] = {}
    seq = 0
    for path, report in reports:
        stamp = report_stamp(report)
        key = timestamp_key(stamp)
        for entry in report.get("pairs") or []:
            if not isinstance(entry, dict):
                continue
            pair = str(entry.get("pair") or "").strip()
            if not pair:
                continue
            state = latest.setdefault(pair, {"pair": pair, "modes": {}})
            for mode in MODES:
                result = entry.get(mode)
                seq += 1
                candidates.setdefault((pair, mode), []).append(
                    {
                        "result": result if isinstance(result, dict) else None,
                        "report": str(path),
                        "report_status": report.get("status"),
                        "finished_at": stamp,
                        "key": key,
                        "seq": seq,
                        "entry_status": entry.get("status"),
                        # Seed-пин: запись пары и верхний уровень отчёта —
                        # fallback, если у ноги нет собственного seed.
                        "entry_seed": entry.get("seed"),
                        "report_seed": report.get("seed"),
                    }
                )

    # Последняя запись на каждую руку: отчёты не суммируются, побеждает
    # самый свежий finished_at (при равенстве — встретившийся позже).
    for (pair, mode), items in candidates.items():
        latest[pair]["modes"][mode] = max(items, key=lambda item: (item["key"], item["seq"]))

    duplicates: list[dict[str, Any]] = []
    for (pair, mode), items in sorted(candidates.items()):
        if len(items) < 2:
            continue
        ordered = sorted(items, key=lambda item: (item["key"], item["seq"]))
        kept = ordered[-1]
        dropped = ordered[:-1]
        duplicates.append(
            {
                "pair": pair,
                "mode": mode,
                "kept_report": kept["report"],
                "kept_finished_at": kept["finished_at"],
                "dropped_reports": [item["report"] for item in dropped],
                "dropped": len(dropped),
            }
        )
    return latest, duplicates


# ---------------------------------------------------------------- metrics
def num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_status(result: dict[str, Any] | None, entry_status: Any, report_status: Any) -> str:
    if result:
        status = str(result.get("status") or "").strip().lower()
        if status:
            return status
    state = str(entry_status or "").strip().lower()
    if result and state == "done":
        return "success"
    if state == "slot_busy" or str(report_status or "").strip().lower() == "slot_busy":
        return "slot_busy"
    return ""


def leg_seed(item: Any, state: dict[str, Any] | None = None) -> int | None:
    """Seed ноги: запись ноги → запись пары → верхний уровень отчёта/state.

    Первый валидный int (0 валиден); отсутствие/мусор — None (unknown).
    """
    candidates: list[Any] = []
    if isinstance(item, dict):
        result = item.get("result")
        if isinstance(result, dict):
            candidates.append(result.get("seed"))
        candidates.extend([item.get("entry_seed"), item.get("seed"), item.get("report_seed")])
    if isinstance(state, dict):
        candidates.append(state.get("seed"))
    for value in candidates:
        seed = seed_or_none(value)
        if seed is not None:
            return seed
    return None


def seed_mismatch(state: dict[str, Any]) -> bool:
    """True только при разных ИЗВЕСТНЫХ seed ног baseline и retrieved.

    Отсутствие seed (старые артефакты, unknown) — не mismatch: пара остаётся
    сравнимой по прежним пинам. Известные разные seed — не comparable, как
    разные model/base_sha.
    """
    modes = state.get("modes") or {}
    seeds = [leg_seed(modes.get(mode), state) for mode in MODES]
    known = [seed for seed in seeds if seed is not None]
    return len(known) == 2 and known[0] != known[1]


def _legs_success(state: dict[str, Any]) -> bool:
    modes = state.get("modes") or {}
    for mode in MODES:
        item = modes.get(mode)
        if not item or not item.get("result"):
            return False
        if str(item["result"].get("status") or "").lower() != "success":
            return False
    return True


def is_comparable(state: dict[str, Any]) -> bool:
    return _legs_success(state) and not seed_mismatch(state)


def mode_stats(states: list[dict[str, Any]], mode: str, comparable: list[dict[str, Any]]) -> dict[str, Any]:
    """Счётчики режима + метрики качества по сравнимым парам."""
    counts = {
        "pairs_total": len(states),
        "pairs_done": 0,
        "pairs_failed": 0,
        "pairs_provider_error": 0,
        "pairs_slot_busy": 0,
        "pairs_pending": 0,
    }
    for state in states:
        item = (state.get("modes") or {}).get(mode)
        result = item.get("result") if item else None
        entry_status = item.get("entry_status") if item else None
        report_status = item.get("report_status") if item else None
        status = normalize_status(result, entry_status, report_status)
        if status == "success":
            counts["pairs_done"] += 1
        elif status == "failed":
            counts["pairs_failed"] += 1
        elif status == "provider_error":
            counts["pairs_provider_error"] += 1
        elif status == "slot_busy":
            counts["pairs_slot_busy"] += 1
        else:
            counts["pairs_pending"] += 1

    results: list[dict[str, Any]] = []
    for state in comparable:
        result = (state["modes"].get(mode) or {}).get("result") or {}
        results.append(result)

    def values(field: str) -> list[float]:
        out: list[float] = []
        for result in results:
            value = num(result.get(field))
            if value is not None:
                out.append(value)
        return out

    wall = values("wall_s")
    attempts = values("attempts")
    cost = values("cost_usd")
    lessons = values("lessons")
    patch_sizes = values("patch_size")
    retries = values("retries")

    def bool_known(field: str) -> list[bool]:
        return [r[field] for r in results if isinstance(r.get(field), bool)]

    def known_rate(field: str) -> float | None:
        known = bool_known(field)
        return round(sum(1 for value in known if value) / len(known), 4) if known else None

    def effective_merged(result: dict[str, Any]) -> bool | None:
        if isinstance(result.get("merged"), bool):
            return result["merged"]
        merge_sha = result.get("merge_sha") or result.get("merge_commit_sha")
        if isinstance(merge_sha, str) and merge_sha.strip():
            return True
        return None

    merge_known = [v for v in (effective_merged(r) for r in results) if v is not None]
    regression_lists = [
        r["regression_files"] for r in results
        if isinstance(r.get("regression_files"), list)
    ]
    stats: dict[str, Any] = dict(counts)
    stats["comparable_pairs"] = len(comparable)
    stats["success_pr"] = sum(1 for result in results if result.get("pr") is not None)
    stats["success_pr_rate"] = round(stats["success_pr"] / len(results), 4) if results else None
    stats["attempts_sum"] = int(sum(attempts)) if attempts else 0
    stats["attempts_avg"] = round(sum(attempts) / len(attempts), 2) if attempts else None
    stats["wall_s_avg"] = round(sum(wall) / len(wall), 1) if wall else None
    stats["wall_s_median"] = round(statistics.median(wall), 1) if wall else None
    stats["wall_s_count"] = len(wall)
    stats["cost_usd_sum"] = round(sum(cost), 6) if cost else None
    stats["cost_usd_avg"] = round(sum(cost) / len(cost), 6) if cost else None
    stats["cost_usd_count"] = len(cost)
    stats["lessons_sum"] = int(sum(lessons)) if lessons else 0
    stats["lessons_avg"] = round(sum(lessons) / len(lessons), 2) if lessons else None
    stats["lessons_count"] = len(lessons)
    # Quality (#208): доли только по известным исходам; "unknown"-строки и
    # None в знаменатель не попадают (num()/bool-проверки их отсекают).
    valid_known = bool_known("valid_pr")
    verify_known = bool_known("verify_passed")
    stats["valid_pr_count"] = sum(1 for value in valid_known if value)
    stats["valid_pr_known"] = len(valid_known)
    stats["valid_pr_rate"] = known_rate("valid_pr")
    stats["verify_passed_count"] = sum(1 for value in verify_known if value)
    stats["verify_passed_known"] = len(verify_known)
    stats["verify_pass_rate"] = known_rate("verify_passed")
    stats["merge_count"] = sum(1 for value in merge_known if value)
    stats["merge_known"] = len(merge_known)
    stats["merge_rate"] = (
        round(stats["merge_count"] / len(merge_known), 4) if merge_known else None
    )
    stats["patch_size_avg"] = (
        round(sum(patch_sizes) / len(patch_sizes), 2) if patch_sizes else None
    )
    stats["patch_size_count"] = len(patch_sizes)
    stats["retries_sum"] = int(sum(retries)) if retries else None
    stats["retries_known"] = len(retries)
    stats["regression_files_total"] = (
        sum(len(items) for items in regression_lists) if regression_lists else None
    )
    stats["regression_files_known"] = len(regression_lists)
    return stats


def delta_value(retrieved: Any, baseline: Any) -> Any:
    if retrieved is None or baseline is None:
        return None
    if isinstance(retrieved, int) and isinstance(baseline, int):
        return retrieved - baseline
    return round(float(retrieved) - float(baseline), 6)


def choose_winner(baseline: dict[str, Any], retrieved: dict[str, Any], comparable: int, min_pairs: int) -> tuple[str, str]:
    if comparable < min_pairs:
        return "insufficient_data", f"сравнимых пар {comparable} < {min_pairs}"
    pr_delta = int(retrieved["success_pr"]) - int(baseline["success_pr"])
    if pr_delta:
        side = "retrieved" if pr_delta > 0 else "baseline"
        return side, f"success PR: {baseline['success_pr']} → {retrieved['success_pr']}"
    b_wall, r_wall = baseline.get("wall_s_median"), retrieved.get("wall_s_median")
    if b_wall is not None and r_wall is not None and b_wall != r_wall:
        side = "retrieved" if r_wall < b_wall else "baseline"
        return side, f"success PR равны, медиана wall_s: {b_wall} vs {r_wall}"
    b_cost, r_cost = baseline.get("cost_usd_sum"), retrieved.get("cost_usd_sum")
    if b_cost is not None and r_cost is not None and b_cost != r_cost:
        side = "retrieved" if r_cost < b_cost else "baseline"
        return side, f"success PR и wall_s равны, cost_usd: {b_cost} vs {r_cost}"
    return "tie", "success PR, wall_s и cost_usd не различаются"


# ---------------------------------------------------------------- compare
def compare(paths: list[str], min_pairs: int = DEFAULT_MIN_PAIRS) -> dict[str, Any]:
    files = discover_reports(paths)
    reports: list[tuple[Path, dict[str, Any]]] = []
    skipped: list[dict[str, str]] = []
    for path in files:
        report = load_report(path)
        if report is None:
            skipped.append({"path": str(path), "reason": "not_an_ab_batch_report"})
            continue
        reports.append((path, report))
    if not reports:
        raise FileNotFoundError("не найдено ни одного ab_batch_report.json")

    latest, duplicates = collect_latest(reports)
    states = [latest[name] for name in sorted(latest)]
    comparable = [state for state in states if is_comparable(state)]
    # Аддитивно: сколько успешных пар исключено только seed-пином.
    seed_mismatch_pairs = sum(
        1 for state in states if _legs_success(state) and seed_mismatch(state)
    )

    baseline = mode_stats(states, "baseline", comparable)
    retrieved = mode_stats(states, "retrieved", comparable)
    winner, winner_reason = choose_winner(baseline, retrieved, len(comparable), min_pairs)

    delta = {
        "success_pr": delta_value(retrieved["success_pr"], baseline["success_pr"]),
        "success_pr_rate": delta_value(retrieved["success_pr_rate"], baseline["success_pr_rate"]),
        "attempts_avg": delta_value(retrieved["attempts_avg"], baseline["attempts_avg"]),
        "wall_s_avg": delta_value(retrieved["wall_s_avg"], baseline["wall_s_avg"]),
        "wall_s_median": delta_value(retrieved["wall_s_median"], baseline["wall_s_median"]),
        "cost_usd_sum": delta_value(retrieved["cost_usd_sum"], baseline["cost_usd_sum"]),
        "lessons_sum": delta_value(retrieved["lessons_sum"], baseline["lessons_sum"]),
        "valid_pr_rate": delta_value(retrieved.get("valid_pr_rate"), baseline.get("valid_pr_rate")),
        "verify_pass_rate": delta_value(retrieved.get("verify_pass_rate"), baseline.get("verify_pass_rate")),
        "merge_rate": delta_value(retrieved.get("merge_rate"), baseline.get("merge_rate")),
        "patch_size_avg": delta_value(retrieved.get("patch_size_avg"), baseline.get("patch_size_avg")),
        "retries_sum": delta_value(retrieved.get("retries_sum"), baseline.get("retries_sum")),
        "regression_files_total": delta_value(
            retrieved.get("regression_files_total"), baseline.get("regression_files_total")
        ),
    }

    report_rows = []
    for path, report in reports:
        report_rows.append(
            {
                "path": str(path),
                "status": report.get("status"),
                "started_at": report.get("started_at"),
                "finished_at": report.get("finished_at"),
                "pairs": len(report.get("pairs") or []),
                "error": report.get("error"),
                "seed": seed_or_none(report.get("seed")),
            }
        )

    result = {
        "min_pairs": min_pairs,
        "pairs_total": len(states),
        "pairs_done": len(comparable),
        "comparable_pairs": len(comparable),
        "seed_mismatch_pairs": seed_mismatch_pairs,
        "winner": winner,
        "winner_reason": winner_reason,
        "baseline": baseline,
        "retrieved": retrieved,
        "delta": delta,
        "duplicates": duplicates,
        "reports": report_rows,
        "skipped_files": skipped,
    }
    return redact_payload(result)


# ---------------------------------------------------------------- output
def format_md(result: dict[str, Any]) -> str:
    baseline = result["baseline"]
    retrieved = result["retrieved"]
    delta = result["delta"]

    def cell(value: Any, signed: bool = False) -> str:
        if value is None:
            return "n/a"
        if isinstance(value, float):
            text = f"{value:.6f}".rstrip("0").rstrip(".")
        else:
            text = str(value)
        if signed and isinstance(value, (int, float)) and value > 0:
            return f"+{text}"
        return text

    lines = [
        "# A/B памяти: retrieved vs baseline",
        "",
        f"Пар: {result['pairs_total']}, сравнимо: {result['comparable_pairs']} "
        f"(порог {result['min_pairs']}); победитель: **{result['winner']}** — {result['winner_reason']}",
        "",
        "| метрика | baseline | retrieved | delta |",
        "|---|---:|---:|---:|",
        f"| done | {baseline['pairs_done']} | {retrieved['pairs_done']} | {delta_value(retrieved['pairs_done'], baseline['pairs_done'])} |",
        f"| сравнимо пар | {result['comparable_pairs']} | {result['comparable_pairs']} | 0 |",
        f"| success PR | {baseline['success_pr']} | {retrieved['success_pr']} | {cell(delta['success_pr'], True)} |",
        f"| attempts avg | {cell(baseline['attempts_avg'])} | {cell(retrieved['attempts_avg'])} | {cell(delta['attempts_avg'], True)} |",
        f"| wall_s avg | {cell(baseline['wall_s_avg'])} | {cell(retrieved['wall_s_avg'])} | {cell(delta['wall_s_avg'], True)} |",
        f"| wall_s median | {cell(baseline['wall_s_median'])} | {cell(retrieved['wall_s_median'])} | {cell(delta['wall_s_median'], True)} |",
        f"| cost_usd sum | {cell(baseline['cost_usd_sum'])} | {cell(retrieved['cost_usd_sum'])} | {cell(delta['cost_usd_sum'], True)} |",
        f"| lessons sum | {baseline['lessons_sum']} | {retrieved['lessons_sum']} | {cell(delta['lessons_sum'], True)} |",
        f"| valid PR rate | {cell(baseline.get('valid_pr_rate'))} | {cell(retrieved.get('valid_pr_rate'))} | {cell(delta.get('valid_pr_rate'), True)} |",
        f"| verify pass rate | {cell(baseline.get('verify_pass_rate'))} | {cell(retrieved.get('verify_pass_rate'))} | {cell(delta.get('verify_pass_rate'), True)} |",
        f"| merge rate | {cell(baseline.get('merge_rate'))} | {cell(retrieved.get('merge_rate'))} | {cell(delta.get('merge_rate'), True)} |",
        f"| patch size avg | {cell(baseline.get('patch_size_avg'))} | {cell(retrieved.get('patch_size_avg'))} | {cell(delta.get('patch_size_avg'), True)} |",
        f"| retries sum | {cell(baseline.get('retries_sum'))} | {cell(retrieved.get('retries_sum'))} | {cell(delta.get('retries_sum'), True)} |",
        f"| regression files total | {cell(baseline.get('regression_files_total'))} | {cell(retrieved.get('regression_files_total'))} | {cell(delta.get('regression_files_total'), True)} |",
        "",
        "Счётчики (provider_error/slot_busy исключены из качества):",
        "",
        "| статус | baseline | retrieved |",
        "|---|---:|---:|",
    ]
    for key, label in (
        ("pairs_failed", "failed"),
        ("pairs_provider_error", "provider_error"),
        ("pairs_slot_busy", "slot_busy"),
        ("pairs_pending", "pending"),
    ):
        lines.append(f"| {label} | {baseline[key]} | {retrieved[key]} |")
    if result.get("duplicates"):
        lines += ["", f"Дубликатов pair+mode (взята последняя запись): {len(result['duplicates'])}."]
    if result.get("skipped_files"):
        lines += ["", f"Пропущено файлов: {len(result['skipped_files'])}."]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", default=["."],
                        help="файлы ab_batch_report.json и/или директории (по умолчанию .)")
    parser.add_argument("--format", choices=("json", "md"), default="json")
    parser.add_argument("--min-pairs", type=int, default=DEFAULT_MIN_PAIRS,
                        help=f"порог сравнимых пар для вердикта (по умолчанию {DEFAULT_MIN_PAIRS})")
    parser.add_argument("--out", default=None, help="записать результат в файл (по умолчанию stdout)")
    args = parser.parse_args(argv)

    try:
        result = compare(args.paths, min_pairs=args.min_pairs)
    except FileNotFoundError as exc:
        print(f"ошибка: {exc}", file=sys.stderr)
        return 2

    if args.format == "md":
        text = format_md(result)
    else:
        text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(json.dumps({"written": args.out, "winner": result["winner"]}, ensure_ascii=False))
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
