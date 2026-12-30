#!/usr/bin/env python3
"""Проверки статического сайта для core: структура HTML и локальные ссылки.

Только стандартная библиотека: профиль `static-site` проверяет сайт ДО PR и
не должен требовать node-зависимостей (`npm ci`).

Логика повторяет `fah-verify/scripts/static_site.py`: слои проверки
независимы (verify не импортирует core и наоборот), поэтому дублируем
небольшой помощник, а не тянем чужой код.
"""
from __future__ import annotations

import argparse
import re
import stat
import sys
from pathlib import Path

HTML_SUFFIXES = (".html", ".htm")
# Внешние ссылки (http:, mailto:, data:, //host) и ссылки на якоря проверить
# локально нельзя — они не указывают на файл репозитория.
_EXTERNAL_RE = re.compile(r"^(?:[a-z][a-z0-9+.\-]*:|//)", re.IGNORECASE)
_REF_RE = re.compile(r"""(?:href|src)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)


def entry_pages(root: Path) -> list[Path]:
    """HTML-страницы в корне репозитория (входные страницы сайта).

    ``root`` нормализуется ``resolve()`` один раз — точка нормализации
    единая: относительный корень (в т.ч. ``../site``) не порождает ложных
    срабатываний ``relative_to`` в ``_local_target`` и результаты не
    зависят от cwd. ``link_problems`` и ``main`` resolve'ят корень
    самостоятельно, повторный вызов здесь для них безвреден
    (идемпотентен).
    """
    try:
        root = root.resolve()
    except (OSError, ValueError, RuntimeError):
        # NUL в имени, symlink-loop и т.п.: корень невалиден — страниц нет.
        return []
    try:
        # is_dir() на 3.14 глотает EACCES и отдаёт False: stat() явный, чтобы
        # ошибку доступа не принять за «не директория» (stat не глотает).
        if not stat.S_ISDIR(root.stat().st_mode):
            return []
        entries = list(root.iterdir())
    except (OSError, ValueError):
        # Корень (или его предок) нечитаем, либо путь невалиден (NUL,
        # непредставимое имя): страниц не видно. Трейсбек
        # PermissionError/ValueError не должен валить весь verify вместо отчёта.
        return []
    pages: list[Path] = []
    for path in entries:
        if path.suffix.lower() not in HTML_SUFFIXES:
            continue
        try:
            # is_file() на 3.14 глотает EACCES и отдаёт False: страница молча
            # выпадала из проверки (fail-open). stat() кидает OSError.
            if stat.S_ISREG(path.stat().st_mode):
                pages.append(path)
        except PermissionError:
            # stat запрещён (нет +x на корне): не отбрасываем молча —
            # _read_page пометит страницу unreadable (fail-closed).
            pages.append(path)
        except OSError:
            # ELOOP/гонка с удалением: не страница (как is_file() и раньше).
            continue
    return sorted(pages)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _read_page(page: Path) -> str | None:
    """Текст страницы; None — файл нечитаем (права, директория, битый mount).

    ``OSError`` (``PermissionError``, ``IsADirectoryError`` и т.п.) не должен
    валить весь verify трейсбеком: вызывающая сторона помечает страницу
    проблемой (fail-closed).
    """
    try:
        return _read(page)
    except OSError:
        return None


def structure_problems(root: Path, *, strict: bool = False) -> list[str]:
    """Проблемы структуры: нет входной страницы / пустая / без <html>/<body>.

    ``strict`` — профиль объявлен явно в манифесте: тогда отсутствие HTML в
    корне ошибка. В авто-режиме репозиторий без HTML — не сайт (проверки не
    добавляются вовсе).
    """
    pages = entry_pages(root)
    if not pages:
        if strict:
            return ["no HTML entry page in repo root (expected index.html)"]
        return []
    problems: list[str] = []
    for page in pages:
        text = _read_page(page)
        if text is None:
            problems.append(f"{page.name}: unreadable file")
            continue
        if not text.strip():
            problems.append(f"{page.name}: empty file")
            continue
        lowered = text.lower()
        if "<html" not in lowered:
            problems.append(f"{page.name}: no <html> tag")
        if "<body" not in lowered:
            problems.append(f"{page.name}: no <body> tag")
    return problems


def _local_target(page: Path, ref: str, root: Path) -> Path | None:
    """Локальный путь, на который указывает ссылка; None — проверять нечего."""
    target = ref.split("#", 1)[0].split("?", 1)[0].strip()
    if not target or target.startswith("#"):
        return None
    if _EXTERNAL_RE.match(target):
        return None
    if target.startswith("/"):
        # Абсолютный путь зависит от base path Pages (/<repo>/) — в репозитории
        # такого файла может не быть, проверять нечего.
        return None
    try:
        candidate = (page.parent / target).resolve()
    except (OSError, ValueError, RuntimeError):
        # NUL/непредставимое имя: resolve падает, exists() ниже вернёт False.
        # RuntimeError — symlink-loop на Python <=3.12 (на 3.13+ это OSError).
        candidate = page.parent / target
    try:
        candidate.relative_to(root)
    except ValueError:
        return Path("/\0outside-repository")
    try:
        is_dir = candidate.is_dir()
    except (OSError, ValueError):
        # stat запрещён/имя слишком длинное, либо в пути NUL
        # (ValueError от stat на Python ≤3.13): не валим verify,
        # exists() ниже пометит ссылку битой (fail-closed).
        is_dir = False
    if is_dir:
        candidate = candidate / "index.html"
    return candidate


def link_problems(root: Path) -> list[str]:
    """Битые локальные ссылки (href/src) на входных страницах."""
    try:
        root = root.resolve()
    except (OSError, ValueError, RuntimeError):
        # RuntimeError — symlink-loop на Python <=3.12 (на 3.13+ это OSError).
        return []
    problems: list[str] = []
    for page in entry_pages(root):
        text = _read_page(page)
        if text is None:
            problems.append(f"{page.name}: unreadable file")
            continue
        for ref in _REF_RE.findall(text):
            target = _local_target(page, ref, root)
            if target is None:
                continue
            if str(target) == "/\0outside-repository":
                problems.append(f"{page.name}: link leaves the repository: {ref}")
                continue
            try:
                exists = target.exists()
            except (OSError, ValueError):
                # Python <=3.13: exists() на пути в chmod-000 директории кидает
                # PermissionError; на пути с NUL — ValueError. Fail-closed:
                # ссылка считается битой, verify не падает.
                exists = False
            if not exists:
                problems.append(f"{page.name}: broken local link {ref}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True, help="корень checkout'а target'а")
    parser.add_argument(
        "--check",
        choices=("structure", "links"),
        default="structure",
        help="какая проверка статического сайта выполняется",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="профиль объявлен явно: отсутствие HTML — ошибка",
    )
    args = parser.parse_args(argv)

    try:
        root = Path(args.workdir).resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"static-site: invalid --workdir {args.workdir!r}: {exc}", file=sys.stderr)
        return 2
    if args.check == "structure":
        problems = structure_problems(root, strict=args.strict)
    else:
        problems = link_problems(root)

    for problem in problems:
        print(f"static-site: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
