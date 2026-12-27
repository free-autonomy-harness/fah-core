#!/usr/bin/env python3
"""Usage: агрегировать usage*.json прогонов в отчёт по маршрутам и стоимости."""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any


# Предел размера одного usage-файла: реальные артефакты — единицы КБ, 4 МиБ
# с большим запасом. Файл больше лимита не читается целиком и пропускается
# (как битый JSON): вклад такого файла unknown, а не ложный ноль, и огромный
# usage*.json не съедает память.
MAX_USAGE_FILE_BYTES = 4 * 1024 * 1024


def _read_capped(path: Path, max_bytes: int) -> bytes:
    """Прочитать файл не больше max_bytes байт (stat + чтение max_bytes+1).

    stat отсекает гигантский файл до open/read; повторная проверка длины
    ловит гонку роста файла после stat. Превышение — ValueError.
    """
    if path.stat().st_size > max_bytes:
        raise ValueError(f"{path}: file too large (max {max_bytes} bytes)")
    with path.open("rb") as fh:
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f"{path}: file too large (max {max_bytes} bytes)")
    return raw


def load_usage(path: Path) -> dict[str, Any]:
    try:
        raw = _read_capped(path, MAX_USAGE_FILE_BYTES)
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        # ValueError покрывает JSONDecodeError/UnicodeDecodeError, лимит
        # 4300 цифр у int и превышение MAX_USAGE_FILE_BYTES; RecursionError —
        # глубокая вложенность.
        return {}
    return data if isinstance(data, dict) else {}


def _safe_float(value: Any) -> float | None:
    """Число для валидного значения, None для отсутствия или мусора.

    None означает «неизвестно», а не «ноль»: явный 0 остаётся 0.0.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            result = float(value)
        except (OverflowError, ValueError, TypeError):
            # OverflowError — int из 309+ цифр не влезает в float.
            return None
    elif isinstance(value, str):
        try:
            result = float(value.strip())
        except (OverflowError, ValueError):
            return None
    else:
        return None
    return result if math.isfinite(result) else None


def _int_field(data: dict[str, Any], *keys: str) -> int:
    """Счётчик из первого валидного поля; мусор и отрицательные → 0.

    Счётчик (api_calls, токены) не бывает < 0, поэтому отрицательное
    значение невалидно, как мусор: оно не побеждает следующее поле и не
    попадает в row/totals (0 = unknown).
    """
    for key in keys:
        parsed = _safe_float(data.get(key))
        if parsed is not None and parsed >= 0:
            return int(parsed)
    return 0


def _cost(data: dict[str, Any]) -> float | None:
    """Стоимость из estimated_cost (приоритет) или estimated_cost_usd.

    Отсутствие обоих полей, мусор и отрицательная цена дают None: стоимость
    не бывает < 0, поэтому -1 не known-цена (как и мусор, она не подменяет
    второе поле). Явный 0 остаётся 0.0 и не подменяется вторым полем.
    """
    for key in ("estimated_cost", "estimated_cost_usd"):
        if key in data:
            parsed = _safe_float(data[key])
            if parsed is not None and parsed >= 0:
                return parsed
    return None


def aggregate(directory: Path) -> dict[str, Any]:
    """Собрать usage*.json каталога в rows и totals.

    ``totals["estimated_cost_usd"]`` — float, пока сумма конечна, и None,
    если сумма конечных цен переполнилась в +inf (цены неотрицательны, так
    что иного переполнения нет): нефинитный итог в отчёт
    не пишется. ``cost_unknown_count`` считает файлы с неизвестной ценой и
    файлы, чей вклад не вошёл в итог из-за переполнения: переполнение
    выбрасывает всю сумму, поэтому в счёт попадают и ранее просуммированные
    файлы (итог тогда — не число, а unknown).
    """
    rows: list[dict[str, Any]] = []
    totals: dict[str, Any] = {
        "api_calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "estimated_cost_usd": 0.0,
        "cost_unknown_count": 0,
    }
    # Сколько known-цен уже вошло в текущую конечную сумму: при
    # переполнении вся сумма выбрасывается, и их вклад тоже становится
    # unknown.
    contributed = 0
    for path in sorted(directory.rglob("usage*.json")):
        data = load_usage(path)
        if not data:
            continue
        cost = _cost(data)
        row = {
            "file": str(path),
            "route": data.get("route") or data.get("model") or path.stem,
            "model": data.get("model"),
            "api_calls": _int_field(data, "api_calls"),
            "input_tokens": _int_field(data, "input_tokens", "prompt_tokens"),
            "output_tokens": _int_field(data, "output_tokens", "completion_tokens"),
            "estimated_cost_usd": cost,
            "cost_missing": cost is None,
        }
        rows.append(row)
        totals["api_calls"] += row["api_calls"]
        totals["input_tokens"] += row["input_tokens"]
        totals["output_tokens"] += row["output_tokens"]
        if cost is None:
            totals["cost_unknown_count"] += 1
            continue
        current = totals["estimated_cost_usd"]
        candidate = None if current is None else current + cost
        if candidate is not None and math.isfinite(candidate):
            totals["estimated_cost_usd"] = candidate
            contributed += 1
        else:
            # Каждая цена конечна, но сумма переполнилась в +inf: итог
            # неизвестен (None), и весь вклад (текущий файл + уже
            # просуммированные) помечается unknown.
            totals["estimated_cost_usd"] = None
            totals["cost_unknown_count"] += 1 + contributed
            contributed = 0
    return {"rows": rows, "totals": totals}


def format_cost(value: float | None) -> str:
    """Колонка стоимости: unknown вместо ложного нуля для None."""
    return f"{value:10.4f}" if value is not None else f"{'unknown':>10}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", default=".", help="каталог с usage*.json")
    parser.add_argument("--json", action="store_true", help="вывести JSON")
    args = parser.parse_args(argv)

    report = aggregate(Path(args.dir))
    rows = report["rows"]
    totals = report["totals"]
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    print(f"{'route':28} {'model':40} {'calls':>6} {'in':>10} {'out':>10} {'usd':>10}")
    for row in rows:
        print(
            f"{str(row['route'])[:28]:28} {str(row['model'])[:40]:40} "
            f"{row['api_calls']:6d} {row['input_tokens']:10d} {row['output_tokens']:10d} "
            f"{format_cost(row['estimated_cost_usd'])}"
        )
    total_cost: float | None = totals["estimated_cost_usd"]
    if rows and totals["cost_unknown_count"] == len(rows):
        total_cost = None
    print(
        f"{'TOTAL':28} {'':40} {totals['api_calls']:6d} "
        f"{totals['input_tokens']:10d} {totals['output_tokens']:10d} "
        f"{format_cost(total_cost)}"
    )
    if totals["cost_unknown_count"]:
        print(
            f"({totals['cost_unknown_count']} artifact(s) with unknown or overflowed cost "
            "are not included in the total)"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
