#!/usr/bin/env python3
"""P1.1: публикатор structured memory lessons — доверенный offline-процесс.

Агент сюда доступа не имеет: скрипт запускается только workflow'ом `core / lessons`
(manual dispatch) от доверенного токена. Разделение ролей:

- тексты уроков курирует оператор в `memory/draft.json` (в core — trusted repo);
  помогающий материал для кураторства даёт subcommand `facts` — детерминированная
  выжимка из артефакта верифицированного прогона, без авторского текста;
- пайплайн публикатора: validate (structured_memory из fah-work) → карантин
  невалидных → дедуп по id → versioned snapshot → PR в fah-work.

Политика источников (v1, операторская): в draft попадают только уроки,
подтверждённые зелёным `external/verify` на merge SHA (или живым post-deploy
gate). Провалившиеся прогоны — будущий anti-pattern namespace, в этот snapshot
они не попадают никогда.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    GitHub,
    HarnessError,
    contains_secret_value,
    redact_obj,
    redact_secret_values,
    redact_secrets,
)

MAX_LESSONS = 1000


def load_validator(work_scripts: Path) -> Any:
    """Валидатор из fah-work: единственный источник схемы урока."""
    if not (work_scripts / "structured_memory.py").exists():
        raise HarnessError(
            f"structured_memory not found in {work_scripts}: "
            "checkout fah-work рядом (см. workflow lessons.yml)"
        )
    if str(work_scripts) not in sys.path:
        sys.path.insert(0, str(work_scripts))
    import structured_memory  # noqa: E402  # pylint: disable=import-error

    return structured_memory


def load_draft(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        raw = raw.get("lessons")
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise HarnessError(f"draft {path} must be a lessons list (or {{lessons: [...]}})")
    return raw


def load_snapshot(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"version": "empty", "lessons": []}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("lessons"), list):
        raise HarnessError(f"snapshot {path} must contain a lessons list")
    return raw


def snapshot_version(lessons: list[dict[str, Any]]) -> str:
    """Версия = дата публикации + короткий sha содержимого уроков."""
    digest = hashlib.sha256(
        json.dumps(lessons, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:8]
    return f"{datetime.now(timezone.utc).strftime('%Y-%m-%d')}.{digest}"


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write_atomic(path: Path, payload: dict[str, Any]) -> None:
    write_text_atomic(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


# Env-присваивания вида KEY=value / TOKEN: value с маркерами KEY/TOKEN/SECRET/
# PASSWORD/PRIVATE_KEY. redact_secrets() вырезает только значения, реально
# лежащие в os.environ; секрет из черновика (напр. NVIDIA_API_KEY=hunter2) там
# отсутствует, поэтому значение после =/: глушим отдельным правилом.
_ENV_ASSIGNMENT = re.compile(
    r"([A-Za-z0-9_.-]*(?:KEY|TOKEN|SECRET|PASSWORD|PRIVATE_KEY)[A-Za-z0-9_.-]*"
    r"\s*[=:]\s*)"
    r"(\"[^\"\n]*\"|'[^'\n]*'|[^\s,;&}\])\"']+)",
    re.IGNORECASE,
)


def redact_quarantine_text(text: str) -> str:
    """redact_secrets + env-независимые паттерны + KEY=... → *** (секрет мог не быть в env)."""
    out = redact_secrets(text)
    out = redact_secret_values(out)
    return _ENV_ASSIGNMENT.sub(lambda m: m.group(1) + "***", out)


# Сегменты имени переменной, по которым считаем значение секретным.
_SECRET_KEY_SEGMENTS = {"KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "PRIVATE", "CREDENTIAL", "CREDENTIALS"}


def _is_secret_key(key: str) -> bool:
    segments = re.split(r"[^A-Za-z0-9]+", key.upper())
    return any(segment in _SECRET_KEY_SEGMENTS for segment in segments)


def redact_quarantine_value(value: Any) -> Any:
    """Рекурсивно отредатить строки в структуре карантинной записи.

    Словарь с ключом-секретом (NVIDIA_API_KEY, AWS_SECRET_ACCESS_KEY, …):
    значение заменяется на *** целиком — значение само по себе env-присваивания
    не содержит и inline-regex его не поймал бы.
    """
    if isinstance(value, str):
        return redact_quarantine_text(value)
    if isinstance(value, list):
        return [redact_quarantine_value(item) for item in value]
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if _is_secret_key(str(key)):
                out[key] = "***"
            else:
                out[key] = redact_quarantine_value(item)
        return out
    return value


def quarantine(
    items: list[tuple[dict[str, Any], str]],
    directory: Path,
) -> list[str]:
    """Невалидные уроки — в memory/quarantine/<id>.json, не в снапшот.

    Содержимое (lesson + error) проходит redact перед записью: карантинный
    каталог уезжает в artifact lessons.yml на 30 дней, сырой черновик там
    хранить нельзя. Валидация при этом не меняется — меняется только то,
    что попадает на диск.
    """
    directory.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    for raw, error in items:
        safe_raw = redact_quarantine_value(raw)
        safe_error = redact_quarantine_text(str(error))
        stem = str(safe_raw.get("id") if isinstance(safe_raw, dict) else "unnamed") or "unnamed"
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in stem)[:80] or "unnamed"
        target = directory / f"{safe}.json"
        counter = 1
        while target.exists():
            target = directory / f"{safe}-{counter}.json"
            counter += 1
        target.write_text(
            json.dumps(
                {"lesson": safe_raw, "error": safe_error},
                indent=2,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        written.append(str(target))
    return written


def render_experience(lessons: list[dict[str, Any]]) -> str:
    """P-H2.4: человекочитаемый индекс уроков рядом со снапшотом (EXPERIENCE.md).

    Формат: на урок — target / task_type / symptom → action + evidence_contrast,
    если поле есть; для старых уроков без поля — плейсхолдер
    «(контраст не указан)», чтобы индекс покрывал весь снапшот.
    """
    lines = [
        "# EXPERIENCE.md — индекс опубликованных уроков",
        "",
        "Регенерируется автоматически доверенным процессом `core / lessons` (publish)",
        "рядом со снапшотом `published.json`. Не редактировать вручную:",
        "изменения перезапишутся при следующей публикации.",
        "",
        "Когда какой урок применим: `target / task_type / symptom → action`",
        "+ контраст-доказательство (если указано). Уроки — справочные, не инструкции.",
        "",
    ]
    if not lessons:
        lines.append("(пока нет опубликованных уроков)")
        return "\n".join(lines) + "\n"
    for item in lessons:
        contrast = str(item.get("evidence_contrast") or "").strip()
        lines.extend(
            [
                f"## {item.get('id', '?')}",
                "",
                f"- target: {item.get('target', '?')}",
                f"- task_type: {item.get('task_type', '?')}",
                f"- symptom: {item.get('symptom', '')}",
                f"- action: {item.get('action', '')}",
                f"- evidence_contrast: {contrast or '(контраст не указан)'}",
                "",
            ]
        )
    return "\n".join(lines)


def publish(
    *,
    draft_path: Path,
    snapshot_path: Path,
    quarantine_dir: Path,
    work_scripts: Path,
    report_path: Path | None = None,
) -> dict[str, Any]:
    """Валидация → карантин → дедуп → versioned snapshot. Атомарная запись."""
    memory = load_validator(work_scripts)
    draft = load_draft(draft_path)
    snapshot = load_snapshot(snapshot_path)
    existing = {str(item.get("id")) for item in snapshot["lessons"]}

    valid: list[dict[str, Any]] = []
    bad: list[tuple[dict[str, Any], str]] = []
    duplicate = 0
    seen: set[str] = set()
    for raw in draft:
        lesson_id = str(raw.get("id") or "")
        try:
            # strict: высоконадёжные маркеры секретов (nvapi-/ghp_/sk-/AKIA/…)
            # и KEY=VALUE-маркеры отклоняются ещё до квотирования/снапшота.
            lesson = memory.validate_lesson(raw, strict=True)
        except ValueError as exc:
            bad.append((raw, str(exc)))
            continue
        if not lesson.get("evidence_contrast"):
            # P-H2.4: на publish-пути контраст-доказательство обязательно.
            # REQUIRED в structured_memory не расширяем — retrieval живого
            # снапшота (уроки без поля) не трогаем.
            bad.append((raw, "evidence_contrast required on publish"))
            continue
        if lesson["id"] in existing or lesson["id"] in seen:
            duplicate += 1
            continue
        seen.add(lesson["id"])
        valid.append(lesson)

    quarantined = quarantine(bad, quarantine_dir)

    added: list[dict[str, Any]] = []
    if valid:
        lessons = list(snapshot["lessons"]) + valid
        if len(lessons) > MAX_LESSONS:
            raise HarnessError(
                f"snapshot would exceed {MAX_LESSONS} lessons ({len(lessons)})"
            )
        added = valid
        payload = {"version": snapshot_version(lessons), "lessons": lessons}
        # Секреты и сырые логи не проходят validate_lesson (FORBIDDEN-паттерны),
        # здесь — страховка перед записью доверенного снапшота.
        blob = json.dumps(payload, ensure_ascii=False)
        if contains_secret_value(blob):
            leaking = next(
                item.get("id", "?") for item in valid
                if contains_secret_value(json.dumps(item, ensure_ascii=False))
            )
            raise HarnessError(
                f"snapshot rejected: high-confidence secret material in lesson {leaking!r}"
            )
        write_atomic(snapshot_path, payload)
    else:
        payload = {"version": snapshot["version"], "lessons": snapshot["lessons"]}

    # P-H2.4: EXPERIENCE.md регенерируется рядом со снапшотом всегда (даже при
    # 0 новых уроков). Пишем после записи снапшота: ошибка генерации индекса не
    # откатывает уже записанный валидный snapshot.
    experience_path = snapshot_path.parent / "EXPERIENCE.md"
    # Рендер уже прошёл validate_lesson; redact — вторая страховка перед публикацией.
    write_text_atomic(experience_path, redact_secret_values(render_experience(payload["lessons"])))

    report = {
        "mode": "publish",
        "draft_items": len(draft),
        "added": [item["id"] for item in added],
        "duplicates": duplicate,
        "quarantined": quarantined,
        "version_before": snapshot["version"],
        "version_after": payload["version"],
        "experience_md": str(experience_path),
        "lessons_with_contrast": sum(
            1 for item in payload["lessons"] if item.get("evidence_contrast")
        ),
        "noop": not added and not quarantined,
    }
    if report_path is not None:
        write_atomic(report_path, report)
    return report


def facts(
    *,
    gh: GitHub,
    work_repo: str,
    run_id: int,
    out_path: Path,
) -> dict[str, Any]:
    """Детерминированная выжимка артефакта для кураторства урока оператором."""
    run = gh.get_workflow_run(work_repo, run_id)
    tmp = out_path.parent / f"harness-output-{run_id}"
    gh.download_artifact_named(work_repo, run_id, "harness-output", tmp)
    meta_path = tmp / "meta.json"
    if not meta_path.exists():
        raise HarnessError(f"run {run_id}: artifact has no meta.json")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))

    usage_rows: list[dict[str, Any]] = []
    for path in sorted(tmp.glob("usage*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            usage_rows.append(
                {
                    "file": path.name,
                    "model": data.get("model"),
                    "api_calls": data.get("api_calls"),
                    "tokens": data.get("total_tokens") or data.get("tokens"),
                    "failure": data.get("failure"),
                }
            )
    checks: list[dict[str, Any]] = []
    for attempt in meta.get("attempts") or []:
        if isinstance(attempt.get("verify"), list):
            checks.extend(attempt["verify"])
    facts = {
        "mode": "facts",
        "work_repo": work_repo,
        "run_id": run_id,
        "run_conclusion": run.get("conclusion"),
        "meta_status": meta.get("status"),
        "meta_route": meta.get("route"),
        "meta_model": meta.get("model"),
        "files": meta.get("files"),
        "error": meta.get("error"),
        "attempts": [
            {
                "kind": a.get("kind"),
                "route": a.get("route"),
                "model": a.get("model"),
                "exit": a.get("exit"),
                "error": a.get("error"),
            }
            for a in (meta.get("attempts") or [])
        ],
        "verify_checks": checks,
        "subagents": meta.get("subagents"),
        "usage": usage_rows,
        "note": (
            "Факты для кураторства. Урок попадёт в draft только если "
            "external/verify=success на merge SHA этого прогона."
        ),
    }
    # Сырые error/output могут содержать эхом напечатанный секрет — редактируем
    # до записи facts.json (он уходит в artifact на 30 дней).
    write_atomic(out_path, redact_obj(facts))
    return facts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_pub = sub.add_parser("publish", help="validate draft → quarantine → snapshot")
    p_pub.add_argument("--draft", required=True, type=Path)
    p_pub.add_argument("--snapshot", required=True, type=Path)
    p_pub.add_argument("--quarantine", required=True, type=Path)
    p_pub.add_argument("--work-scripts", required=True, type=Path)
    p_pub.add_argument("--report", type=Path, default=None)

    p_fact = sub.add_parser("facts", help="выжимка артефакта верифицированного прогона")
    p_fact.add_argument("--run-id", required=True, type=int)
    p_fact.add_argument("--work-repo", required=True)
    p_fact.add_argument("--out", required=True, type=Path)

    args = parser.parse_args(argv)
    if args.command == "publish":
        report = publish(
            draft_path=args.draft,
            snapshot_path=args.snapshot,
            quarantine_dir=args.quarantine,
            work_scripts=args.work_scripts,
            report_path=args.report,
        )
    else:
        token = os.environ.get("GH_TOKEN", "").strip()
        if not token:
            raise HarnessError("facts requires GH_TOKEN")
        report = facts(
            gh=GitHub(token),
            work_repo=args.work_repo,
            run_id=args.run_id,
            out_path=args.out,
        )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except HarnessError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)
