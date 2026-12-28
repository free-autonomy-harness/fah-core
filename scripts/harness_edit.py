#!/usr/bin/env python3
"""P-H2.2/P-H2.5: доверенный мета-редактор fah-work.

Процесс принимает урок из versioned snapshot ``memory/published.json`` и
unified diff, проверяет жёсткий allow-list компонентов и открывает PR в
``fah-work``. Агент доступа к процессу не имеет; merge этим скриптом
не выполняется — merge живёт в отдельном доверенном merger'е после отдельного
ревью.

Allow-list ровно такой:

- ``work/scripts/prompt.md`` — system prompt + протокол subagent;
- ``work/memory/playbook.md`` — rules/playbook.

Snapshot ``published.json`` и ``EXPERIENCE.md`` меняет только ``fah-shell / memory-publish``;
``model_chain.json``, kernel core и workflows мета-редактору недоступны.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import GitHub, HarnessError  # noqa: E402
from scripts.review_stream_dispatch import (  # noqa: E402
    select_review_stream,
    stream_payload_fields,
)

# P-H2.5: карта адресуемых мета-редактору компонентов. Пути записаны от
# корня workspace; checkout fah-work содержит их без префикса ``work/``.
COMPONENT_FILES = {
    "prompt": "work/scripts/prompt.md",
    "playbook": "work/memory/playbook.md",
}
ALLOWED_FILES = frozenset(COMPONENT_FILES.values())
PR_LABEL = "harness:meta-edit"
MAX_PATCH_BYTES = 1_000_000
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_BRANCH_RE = re.compile(r"[A-Za-z0-9._/-]+")


def _work_relative(component: str) -> str:
    """Канонический путь компонента внутри checkout fah-work."""
    if component not in COMPONENT_FILES:
        allowed = ", ".join(sorted(COMPONENT_FILES))
        raise HarnessError(f"unknown component {component!r}; expected one of: {allowed}")
    canonical = COMPONENT_FILES[component]
    return canonical.removeprefix("work/")


def _canonical_work_path(raw: str) -> str:
    """Привести путь unified diff к канону ``work/...`` и отсечь traversal."""
    path = raw.strip()
    if path.startswith('"') and path.endswith('"'):
        try:
            decoded = json.loads(path)
            path = decoded if isinstance(decoded, str) else path
        except json.JSONDecodeError:
            # Необычный C-style escape Git всё равно не совпадёт с allow-list.
            path = path[1:-1]
    if path.startswith("a/") or path.startswith("b/"):
        path = path[2:]
    if not path or path.startswith("/"):
        raise HarnessError(f"unsafe patch path {raw!r}")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise HarnessError(f"unsafe patch path {raw!r}")
    return path if path.startswith("work/") else f"work/{path}"


def _diff_header_path(line: str) -> str:
    """Путь из строки ``---``/``+++`` (timestamp после tab не является путём)."""
    return line[4:].split("\t", 1)[0].rstrip()


def _extract_patch_pairs(patch: str) -> tuple[int, list[tuple[str, str]]]:
    """Извлечь пары old/new path из текстового unified diff.

    Одновременно считаем ``diff --git`` headers: binary/mode-only diff не имеет
    пары ``---``/``+++`` и обязан быть отвергнут, а не пройти как пустой патч.
    """
    headers = 0
    pairs: list[tuple[str, str]] = []
    pending_old: str | None = None
    in_hunk = False
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            headers += 1
            pending_old = None
            in_hunk = False
            continue
        if line.startswith("@@"):
            in_hunk = True
            pending_old = None
            continue
        if in_hunk:
            continue
        if line.startswith("--- "):
            pending_old = _diff_header_path(line)
        elif line.startswith("+++ "):
            if pending_old is None:
                raise HarnessError("malformed unified diff: +++ without ---")
            pairs.append((pending_old, _diff_header_path(line)))
            pending_old = None
    return headers, pairs


def validate_patch_text(patch: str, component: str) -> str:
    """Проверить diff и вернуть канонический путь изменённого компонента.

    Fail-closed: пустой, бинарный, mode-only, create/delete/rename diff и любой
    diff не из ровно одного allow-list файла отвергаются. Никаких файлов до
    этой проверки не меняется.
    """
    expected = COMPONENT_FILES.get(component)
    if expected is None:
        allowed = ", ".join(sorted(COMPONENT_FILES))
        raise HarnessError(f"unknown component {component!r}; expected one of: {allowed}")
    if not patch.strip():
        raise HarnessError("patch is empty")
    if "\x00" in patch:
        raise HarnessError("patch contains NUL byte")
    if "GIT binary patch" in patch or "Binary files " in patch:
        raise HarnessError("binary patches are not allowed")

    headers, pairs = _extract_patch_pairs(patch)
    if not pairs:
        raise HarnessError("patch has no textual file section")
    if headers and headers != len(pairs):
        raise HarnessError("patch contains a binary or metadata-only file section")
    if len(pairs) != 1:
        raise HarnessError(
            f"meta-edit must change exactly one file; patch changes {len(pairs)}"
        )

    old_raw, new_raw = pairs[0]
    if old_raw == "/dev/null" or new_raw == "/dev/null":
        raise HarnessError("component files may be edited, not created or deleted")
    old_path = _canonical_work_path(old_raw)
    new_path = _canonical_work_path(new_raw)
    if old_path != new_path:
        raise HarnessError("renames and copies are not allowed in meta-edit")
    if new_path not in ALLOWED_FILES:
        raise HarnessError(
            f"path {new_path!r} is outside the meta-edit allow-list "
            f"({', '.join(sorted(ALLOWED_FILES))})"
        )
    if new_path != expected:
        raise HarnessError(
            f"component {component!r} expects {expected!r}, patch changes {new_path!r}"
        )
    return new_path


def _redaction_values(redact: str | Iterable[str] | None) -> list[str]:
    """Секреты для вычищения из stderr: строки/итерируемое, длинные первыми.

    Длинные значения первыми: полный URL с токеном заменяется целиком, а не
    оставляет ``https://x-access-token:***@github.com/...``.
    """
    if redact is None:
        return []
    if isinstance(redact, str):
        raw_values = [redact]
    else:
        raw_values = [str(item) for item in redact if item]
    values = [value for value in raw_values if value]
    # Дедупликация с сохранением порядка; длинное значение — раньше короткого.
    unique = list(dict.fromkeys(values))
    unique.sort(key=len, reverse=True)
    return unique


def _run_git(
    args: list[str],
    *,
    cwd: Path,
    input_text: str | None = None,
    redact: str | Iterable[str] | None = None,
) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            input=input_text,
            text=True,
            capture_output=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise HarnessError("git executable is required") from exc
    if result.returncode != 0:
        message = (result.stderr or result.stdout or "unknown git error").strip()
        for secret in _redaction_values(redact):
            message = message.replace(secret, "***")
        raise HarnessError(f"git {args[0]} failed: {message}")
    return result.stdout


def _assert_clean_checkout(work_checkout: Path) -> None:
    if not work_checkout.is_dir():
        raise HarnessError(f"work checkout does not exist: {work_checkout}")
    status = _run_git(
        ["status", "--porcelain", "--untracked-files=no"], cwd=work_checkout
    )
    if status.strip():
        raise HarnessError("work checkout has tracked changes; refusing meta-edit")


def _apply_and_verify(
    *,
    work_checkout: Path,
    patch: str,
    component: str,
) -> str:
    """Проверить patch на индексе и оставить в индексе ровно один файл."""
    expected_canonical = validate_patch_text(patch, component)
    expected_work_path = _work_relative(component)
    _assert_clean_checkout(work_checkout)

    # Файл обязан уже существовать и быть обычным tracked blob: create/delete,
    # symlink и mode-only изменения мета-редактору не нужны.
    _run_git(
        ["ls-files", "--error-unmatch", "--", expected_work_path],
        cwd=work_checkout,
    )
    tree = _run_git(["ls-tree", "HEAD", "--", expected_work_path], cwd=work_checkout)
    if not re.match(r"^100(?:644|755)\s+blob\s+", tree):
        raise HarnessError(f"component {component!r} is not a regular tracked file")

    apply_args = ["apply", "--index", "--whitespace=error-all", "-"]
    _run_git(
        ["apply", "--check", "--index", "--whitespace=error-all", "-"],
        cwd=work_checkout,
        input_text=patch,
    )
    applied = False
    try:
        _run_git(apply_args, cwd=work_checkout, input_text=patch)
        applied = True

        # Авторитетная проверка после применения: Git сам сообщает реально
        # изменённые paths. Это ловит нестандартные/malicious diff headers,
        # которые предварительный разбор мог не увидеть.
        names_raw = _run_git(
            ["diff", "--cached", "--name-only", "-z"], cwd=work_checkout
        )
        names = [item for item in names_raw.split("\x00") if item]
        if names != [expected_work_path]:
            raise HarnessError(
                "meta-edit must change exactly one allowed file; "
                f"applied diff changes {names!r}"
            )

        numstat = [
            item
            for item in _run_git(
                ["diff", "--cached", "--numstat", "-z"], cwd=work_checkout
            ).split("\x00")
            if item
        ]
        if len(numstat) != 1:
            raise HarnessError("applied diff does not contain exactly one file record")
        parts = numstat[0].split("\t", 2)
        if len(parts) != 3 or parts[2] != expected_work_path:
            raise HarnessError("applied diff contains an unexpected file record")
        try:
            additions = int(parts[0])
            deletions = int(parts[1])
        except ValueError as exc:
            raise HarnessError("binary diffs are not allowed") from exc
        if additions + deletions <= 0:
            raise HarnessError("meta-edit diff must contain a textual change")

        summary = _run_git(["diff", "--cached", "--summary"], cwd=work_checkout)
        if summary.strip():
            raise HarnessError(f"unsupported diff operation: {summary.strip()}")
        _run_git(["diff", "--cached", "--check"], cwd=work_checkout)
        return expected_canonical
    except Exception:
        if applied:
            try:
                _run_git(["reset", "--hard", "HEAD"], cwd=work_checkout)
            except HarnessError:
                pass
        raise


def load_lesson(work_checkout: Path, lesson_id: str) -> dict[str, str]:
    """Найти урок-источник в versioned published snapshot fah-work."""
    snapshot_path = work_checkout / "memory" / "published.json"
    if not snapshot_path.exists():
        raise HarnessError(f"published snapshot not found: {snapshot_path}")
    try:
        payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HarnessError(f"cannot read published snapshot: {exc}") from exc
    lessons = payload.get("lessons") if isinstance(payload, dict) else None
    if not isinstance(lessons, list):
        raise HarnessError("published snapshot must contain a lessons list")
    matches = [
        item
        for item in lessons
        if isinstance(item, dict) and str(item.get("id") or "") == lesson_id
    ]
    if not matches:
        raise HarnessError(f"lesson {lesson_id!r} not found in published snapshot")
    if len(matches) != 1:
        raise HarnessError(f"lesson {lesson_id!r} is duplicated in published snapshot")
    source_run = str(matches[0].get("source_run") or "").strip()
    if not source_run:
        raise HarnessError(f"lesson {lesson_id!r} has no source_run")
    return {"id": lesson_id, "source_run": source_run}


def build_pr_body(
    *, lesson_id: str, source_run: str, component: str, canonical_file: str
) -> str:
    """Body PR со ссылкой на урок-источник (id + source_run)."""
    return "\n".join(
        [
            "## Мета-редактор харнеса (P-H2.2)",
            "",
            f"- Lesson id: `{lesson_id}`",
            f"- source_run: `{source_run}`",
            f"- Component: `{component}` (`{canonical_file}`)",
            "",
            "Guard: diff меняет ровно один файл из allow-list мета-редактора.",
            "Компонент создаёт PR только и не выполняет merge; merge — отдельный",
            "доверенный merger после независимого ревью урока-источника.",
            "",
        ]
    )


def build_pr_payload(
    *,
    lesson_id: str,
    source_run: str,
    component: str,
    branch: str,
    base: str,
) -> dict[str, Any]:
    canonical = COMPONENT_FILES[component]
    return {
        "title": f"harness: meta-edit {component} from lesson {lesson_id}",
        "head": branch,
        "base": base,
        "body": build_pr_body(
            lesson_id=lesson_id,
            source_run=source_run,
            component=component,
            canonical_file=canonical,
        ),
        "labels": [PR_LABEL],
        # Явный инвариант для ревьюера/merger'а: этот компонент не merge'ит PR.
        "merge": False,
    }


def _new_branch(lesson_id: str, component: str) -> str:
    safe_lesson = re.sub(r"[^A-Za-z0-9._-]+", "-", lesson_id).strip("-.") or "lesson"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    suffix = uuid.uuid4().hex[:8]
    return f"harness/meta-edit/{stamp}-{safe_lesson}-{component}-{suffix}"


def _validate_repo(repo: str) -> None:
    if not _REPO_RE.fullmatch(repo):
        raise HarnessError(f"invalid work repository {repo!r}; expected owner/repo")


def _validate_ref(name: str, value: str) -> str:
    if not value or not _BRANCH_RE.fullmatch(value) or ".." in value:
        raise HarnessError(f"invalid git ref {name}={value!r}")
    return value


def dispatch_meta_review(
    *,
    verify_repo: str,
    verify_token: str,
    work_repo: str,
    pr_number: int,
    head_sha: str = "",
) -> str:
    """P-H2.7b: запустить независимого ревьюера в fah-verify.

    Событие ``pull_request`` в чужом репозитории не срабатывает, поэтому
    ревьюер запускается явным ``repository_dispatch`` с координатами PR.
    Возвращает короткий статус для отчёта; сбой dispatch'а не отменяет уже
    созданный PR (его можно переотправить вручную через
    ``verify / meta-review``), но фиксируется как ``failed: …``.
    """
    _validate_repo(verify_repo)
    payload = {
        "event_type": "meta-review",
        "client_payload": {
            "repo": work_repo,
            "pr": int(pr_number),
            "head_sha": str(head_sha or ""),
        },
    }
    try:
        gh = GitHub(verify_token)
        # Выбор потока ревью (схема владельца 2026-12-17): свободный поток
        # с наименьшим номером по live active meta-review runs. Сбой API —
        # dispatch без stream-полей (ревьюер выберет поток сам).
        stream, assumed_active, fallback_streams = select_review_stream(
            gh, verify_repo
        )
        payload["client_payload"].update(
            stream_payload_fields(stream, assumed_active, fallback_streams)
        )
        gh.post(f"/repos/{verify_repo}/dispatches", payload)
        return "dispatched"
    except HarnessError as exc:
        return f"failed: {exc}"


def run_edit(
    *,
    work_repo: str,
    work_checkout: Path,
    patch: str,
    component: str,
    lesson_id: str,
    branch: str | None = None,
    base: str = "main",
    gh: GitHub,
    token: str,
    remote_url: str | None = None,
    verify_repo: str = "",
    verify_token: str = "",
) -> dict[str, Any]:
    """Проверить правку, применить к fah-work, открыть PR (без merge)."""
    _validate_repo(work_repo)
    base = _validate_ref("base", base)
    if len(patch.encode("utf-8")) > MAX_PATCH_BYTES:
        raise HarnessError(f"patch exceeds {MAX_PATCH_BYTES} bytes")

    # Сначала дешёвый guard по allow-list: даже испорченный snapshot/урок не
    # должен менять диагностику запрещённого пути.
    validate_patch_text(patch, component)
    lesson = load_lesson(work_checkout, lesson_id)
    canonical_file = _apply_and_verify(
        work_checkout=work_checkout,
        patch=patch,
        component=component,
    )
    branch = _validate_ref("branch", branch or _new_branch(lesson_id, component))

    try:
        _run_git(["checkout", "-b", branch], cwd=work_checkout)
        _run_git(
            [
                "-c",
                "user.name=free-autonomy-harness-bot[bot]",
                "-c",
                "user.email=free-autonomy-harness-bot[bot]@users.noreply.github.com",
                "-c",
                "commit.gpgSign=false",
                "commit",
                "-m",
                f"harness: meta-edit {component} from lesson {lesson_id}",
                "--no-verify",
                "--",
                _work_relative(component),
            ],
            cwd=work_checkout,
        )
    except Exception:
        try:
            _run_git(["reset", "--hard", "HEAD"], cwd=work_checkout)
        except HarnessError:
            pass
        raise

    push_url = remote_url
    if not push_url:
        if not token:
            raise HarnessError("GH_TOKEN is required to push the meta-edit branch")
        push_url = (
            "https://x-access-token:"
            + quote(token, safe="")
            + f"@github.com/{work_repo}.git"
        )
    # Git может показать URL пуша в stderr как есть, а может — с
    # percent-encoded токеном (quote(token, safe="")), поэтому вычищаем оба
    # варианта и полный URL с токеном, а не только raw token.
    _run_git(
        ["push", push_url, f"HEAD:refs/heads/{branch}"],
        cwd=work_checkout,
        redact=(token, quote(token, safe=""), push_url),
    )

    payload = build_pr_payload(
        lesson_id=lesson["id"],
        source_run=lesson["source_run"],
        component=component,
        branch=branch,
        base=base,
    )
    gh.ensure_label(work_repo, PR_LABEL, color="fbca04", description="harness meta-edit")
    pull = gh.create_pull(
        work_repo,
        payload["title"],
        payload["head"],
        payload["base"],
        payload["body"],
    )
    gh.add_labels(work_repo, int(pull["number"]), payload["labels"])

    # P-H2.7b: без этого dispatch'а независимый ревьюер не узнает о PR из
    # другого репозитория, а merger (P-H2.7c) fail-closed не сольёт его.
    review_dispatch = "not configured"
    if verify_repo:
        review_dispatch = dispatch_meta_review(
            verify_repo=verify_repo,
            verify_token=verify_token or token,
            work_repo=work_repo,
            pr_number=int(pull["number"]),
            head_sha=str((pull.get("head") or {}).get("sha") or ""),
        )

    return {
        "mode": "harness-edit",
        "work_repo": work_repo,
        "lesson_id": lesson["id"],
        "source_run": lesson["source_run"],
        "component": component,
        "file": canonical_file,
        "branch": branch,
        "base": base,
        "labels": payload["labels"],
        "pr_number": int(pull["number"]),
        "pr_url": str(pull.get("html_url") or ""),
        "review_dispatch": review_dispatch,
        "merged": False,
    }


def _resolve_patch_file(path: Path, work_checkout: Path) -> Path:
    candidates: list[Path] = []
    if path.is_absolute():
        candidates.append(path)
    else:
        candidates.extend(
            [
                Path.cwd() / path,
                ROOT / path,
                work_checkout / path,
            ]
        )
    resolved: Path | None = None
    for candidate in candidates:
        if candidate.is_file():
            resolved = candidate.resolve()
            break
    if resolved is None:
        raise HarnessError(f"patch file not found: {path}")
    allowed_roots = [ROOT.resolve(), work_checkout.resolve()]
    if not any(resolved.is_relative_to(root) for root in allowed_roots):
        raise HarnessError("patch file must be inside the core or fah-work checkout")
    return resolved


def _read_patch(
    *,
    patch_file: Path | None,
    inline_diff: str | None,
    work_checkout: Path,
) -> str:
    if (patch_file is None) == (inline_diff is None):
        raise HarnessError("provide exactly one of --patch-file or --inline-diff")
    if inline_diff is not None:
        patch = inline_diff
    else:
        assert patch_file is not None
        path = _resolve_patch_file(patch_file, work_checkout)
        try:
            patch = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise HarnessError(f"cannot read patch file: {exc}") from exc
    if len(patch.encode("utf-8")) > MAX_PATCH_BYTES:
        raise HarnessError(f"patch exceeds {MAX_PATCH_BYTES} bytes")
    return patch


def _write_report(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-repo", required=True, help="owner/fah-work")
    parser.add_argument("--work-checkout", required=True, type=Path)
    parser.add_argument("--lesson-id", required=True)
    parser.add_argument("--component", required=True, choices=sorted(COMPONENT_FILES))
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--patch-file", type=Path)
    source.add_argument("--inline-diff")
    parser.add_argument("--branch")
    parser.add_argument("--base", default="main")
    parser.add_argument("--verify-repo", default="", help="owner/fah-verify")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)

    patch = _read_patch(
        patch_file=args.patch_file,
        inline_diff=args.inline_diff,
        work_checkout=args.work_checkout,
    )
    token = os.environ.get("GH_TOKEN", "").strip()
    if not token:
        raise HarnessError("GH_TOKEN is required")
    report = run_edit(
        work_repo=args.work_repo,
        work_checkout=args.work_checkout,
        patch=patch,
        component=args.component,
        lesson_id=args.lesson_id,
        branch=args.branch,
        base=args.base,
        gh=GitHub(token),
        token=token,
        verify_repo=args.verify_repo.strip(),
        verify_token=os.environ.get("VERIFY_TOKEN", "").strip(),
    )
    if args.report:
        _write_report(args.report, report)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except HarnessError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)
