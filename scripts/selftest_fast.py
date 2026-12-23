#!/usr/bin/env python3
"""Быстрый детерминированный selftest для post-merge проверки main.

Зачем: kernel-merge сливает PR, и код сразу становится live; полный
`core / selftest` идёт раз в сутки и занимает минуты, поэтому сломанный main
успевает тихо прожить до следующего прогона. Этот набор укладывается в
считанные секунды и отвечает на вопрос «main хотя бы жив»:

1. compile     — синтаксис ``publish/``, ``scripts/``, ``guard/``, ``verify/``;
2. import-smoke — ключевые модули импортируются в чистом процессе;
3. config      — ``scripts/check_config.py`` (манифесты target'ов, workflow);
4. guard-smoke — патч в temp-репо проходит ``guard/check.py`` (без gitleaks).

Никаких сетевых вызовов, случайных данных и внешних сервисов: результат
детерминирован, флаки не должны ревертить хороший merge.

Exit codes: 0 = всё зелёное, 1 = проверка провалилась, 2 = timeout.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_DEADLINE_SECONDS = 300.0
COMPILE_DIRS = ("publish", "scripts", "guard", "verify")
IMPORT_SMOKE = (
    "import publish.run, publish.merge, publish.pr, publish.revert, "
    "scripts.common, scripts.dispatch, guard.check, verify.run, scripts.health"
)
CHECK_NAMES = ("compile", "import-smoke", "config", "guard-smoke")


@dataclass
class CheckResult:
    """Результат одной проверки."""

    name: str
    ok: bool
    seconds: float
    detail: str = ""
    timed_out: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "seconds": round(self.seconds, 3),
            "detail": self.detail,
            "timed_out": self.timed_out,
        }


def _tail(text: str, limit: int = 2000) -> str:
    text = (text or "").strip()
    return text[-limit:]


def run_check(
    name: str,
    cmd: Sequence[str],
    *,
    cwd: Path,
    timeout: float,
    runner: Callable[..., Any] = subprocess.run,
) -> CheckResult:
    """Запустить одну команду с таймаутом; любая ошибка = провал проверки."""
    started = time.monotonic()
    try:
        proc = runner(
            list(cmd),
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=max(0.1, timeout),
        )
    except subprocess.TimeoutExpired:
        return CheckResult(
            name, False, time.monotonic() - started,
            f"timeout после {timeout:.0f}с",
            timed_out=True,
        )
    except OSError as exc:
        return CheckResult(
            name, False, time.monotonic() - started, f"не запустился: {exc}"
        )
    output = _tail(f"{proc.stdout or ''}\n{proc.stderr or ''}")
    return CheckResult(
        name, proc.returncode == 0, time.monotonic() - started, output
    )


def prepare_guard_smoke(root: Path, workdir: Path) -> list[str]:
    """Собрать аргументы guard dry-run: temp-репо + patch одного README."""
    repo = workdir / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        [
            "git", "-C", str(repo), "-c", "user.name=test",
            "-c", "user.email=test@local", "commit", "-q",
            "--allow-empty", "-m", "init",
        ],
        check=True,
    )
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    diff = subprocess.run(
        ["git", "-C", str(repo), "diff", "--cached", "--binary"],
        check=True, capture_output=True,
    )
    patch = workdir / "patch.diff"
    patch.write_bytes(diff.stdout)
    return [
        "--repo", str(repo),
        "--patch", str(patch),
        "--target", "sandbox",
        "--no-gitleaks",
    ]


def run_fast_selftest(
    root: Path = ROOT,
    *,
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
    runner: Callable[..., Any] = subprocess.run,
    only: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Прогнать быстрый набор; вернуть отчёт с ok/timed_out/exit_code."""
    root = Path(root)
    selected = set(only) if only is not None else set(CHECK_NAMES)
    started = time.monotonic()
    deadline = started + max(0.0, deadline_seconds)
    checks: list[CheckResult] = []

    def remaining() -> float:
        return deadline - time.monotonic()

    def add(result: CheckResult) -> None:
        checks.append(result)

    def budget_check(name: str, cmd: Sequence[str]) -> None:
        left = remaining()
        if left <= 0:
            add(CheckResult(name, False, 0.0, "deadline исчерпан", timed_out=True))
            return
        add(run_check(name, cmd, cwd=root, timeout=left, runner=runner))

    if "compile" in selected:
        dirs = [name for name in COMPILE_DIRS if (root / name).is_dir()]
        if not dirs:
            add(CheckResult("compile", False, 0.0, "нет ни одного каталога для compile"))
        else:
            budget_check("compile", [sys.executable, "-m", "compileall", "-q", *dirs])

    if "import-smoke" in selected:
        budget_check("import-smoke", [sys.executable, "-c", IMPORT_SMOKE])

    if "config" in selected:
        budget_check("config", [sys.executable, "scripts/check_config.py"])

    if "guard-smoke" in selected:
        with tempfile.TemporaryDirectory(prefix="selftest-fast-") as tmp:
            try:
                args = prepare_guard_smoke(root, Path(tmp))
            except Exception as exc:  # noqa: BLE001 — setup-сбой = провал проверки
                add(CheckResult("guard-smoke", False, 0.0, f"setup: {exc}"))
            else:
                budget_check("guard-smoke", [sys.executable, "guard/check.py", *args])

    ok = all(result.ok for result in checks) and bool(checks)
    timed_out = any(result.timed_out for result in checks)
    exit_code = 0 if ok else (2 if timed_out else 1)
    return {
        "ok": ok,
        "timed_out": timed_out,
        "exit_code": exit_code,
        "seconds": round(time.monotonic() - started, 3),
        "checks": [result.as_dict() for result in checks],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(ROOT), help="checkout для проверки")
    parser.add_argument(
        "--deadline-seconds", type=float, default=DEFAULT_DEADLINE_SECONDS,
        help=f"общий дедлайн всех проверок (default {int(DEFAULT_DEADLINE_SECONDS)})",
    )
    parser.add_argument("--json", default="", help="куда записать JSON-отчёт")
    parser.add_argument("--quiet", action="store_true", help="не печатать отчёт")
    args = parser.parse_args(argv)

    report = run_fast_selftest(
        Path(args.root), deadline_seconds=args.deadline_seconds
    )
    if args.json:
        Path(args.json).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    if not args.quiet:
        print(json.dumps(report, ensure_ascii=False))
    for check in report["checks"]:
        state = "ok" if check["ok"] else "FAIL"
        print(
            f"selftest-fast: {check['name']}: {state} "
            f"({check['seconds']}s)",
            file=sys.stderr,
        )
    return int(report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
