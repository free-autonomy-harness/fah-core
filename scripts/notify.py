#!/usr/bin/env python3
"""Notify/replay: вручную dispatch core/publish для готового artifact.

Обычно используется из work/notify; этот CLI нужен для повторного запуска.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    GIVE_UP_LABEL,
    GitHub,
    HarnessError,
    env,
    live_issue_labels,
    redact_secret_values,
    redact_secrets,
    upsert_progress,
)


def redact_text(text: object) -> str:
    """Замаскировать env-секреты и токен-паттерны (ghp_…) в тексте."""
    return redact_secret_values(redact_secrets(str(text)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=env("GITHUB_REPOSITORY"))
    parser.add_argument("--target", required=True)
    parser.add_argument("--issue", required=True, type=int)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--work-repo", required=True)
    args = parser.parse_args(argv)
    if not args.repo:
        print("error: --repo or GITHUB_REPOSITORY is required", file=sys.stderr)
        return 1

    api = GitHub()
    try:
        live = live_issue_labels(api, args.repo, args.issue)
    except Exception as exc:  # noqa: BLE001 — без live-state publish не запускаем
        print(
            f"cannot verify give-up state for #{args.issue}: {redact_text(exc)}; "
            "publish dispatch skipped",
            file=sys.stderr,
        )
        return 1
    if GIVE_UP_LABEL in live:
        print(f"publish skipped for #{args.issue}: {GIVE_UP_LABEL} is terminal")
        return 0

    # Повторный live-read нужен перед записью progress: give-up мог появиться
    # между первым чтением и этим переходом.
    try:
        live = live_issue_labels(api, args.repo, args.issue)
    except Exception as exc:  # noqa: BLE001 — fail-closed, без progress-mutation
        print(
            f"cannot recheck give-up state for #{args.issue}: {redact_text(exc)}; "
            "publish dispatch skipped",
            file=sys.stderr,
        )
        return 1
    if GIVE_UP_LABEL in live:
        print(f"publish skipped for #{args.issue}: {GIVE_UP_LABEL} is terminal")
        return 0

    upsert_progress(
        api,
        args.repo,
        args.issue,
        preserve_terminal=True,
        verify={"state": "running", "detail": f"notify запускает publish для run `{args.run_id}`"},
        done={"state": "running", "detail": "ожидаем core / publish"},
    )

    # default branch резолвится ДО финального guard'а: между live-проверкой и
    # dispatch_workflow не остаётся ни одной мутации или другого API-чтения.
    try:
        ref = api.default_branch(args.repo)
    except HarnessError as exc:
        print(f"cannot resolve default branch for publish: {redact_text(exc)}", file=sys.stderr)
        return 1

    # Финальный live-guard стоит непосредственно перед dispatch_workflow.
    # После него terminal-защита publish-side всё равно проверяет issue повторно.
    try:
        live = live_issue_labels(api, args.repo, args.issue)
    except Exception as exc:  # noqa: BLE001 — fail-closed, без dispatch
        print(
            f"cannot verify give-up state before publish dispatch for "
            f"#{args.issue}: {redact_text(exc)}; publish dispatch skipped",
            file=sys.stderr,
        )
        return 1
    if GIVE_UP_LABEL in live:
        print(f"publish skipped for #{args.issue}: {GIVE_UP_LABEL} is terminal")
        return 0

    try:
        api.dispatch_workflow(
            args.repo,
            "publish.yml",
            ref,
            {
                "target": args.target,
                "issue": args.issue,
                "run_id": args.run_id,
                "work_repo": args.work_repo,
            },
        )
    except HarnessError as exc:
        # Dispatch мог упасть уже после появления give-up. В таком случае
        # failed-лейбл/progress нельзя записывать поверх terminal-состояния.
        try:
            live = live_issue_labels(api, args.repo, args.issue)
        except Exception as live_exc:  # noqa: BLE001 — fail-closed, без failed-mutation
            print(
                f"cannot verify give-up state after publish dispatch error for "
                f"#{args.issue}: {redact_text(live_exc)}",
                file=sys.stderr,
            )
            return 1
        if GIVE_UP_LABEL in live:
            print(f"publish skipped for #{args.issue}: {GIVE_UP_LABEL} is terminal")
            return 0
        try:
            for label in ("harness:active", "harness:task", "harness:continue"):
                api.remove_label(args.repo, args.issue, label)
            api.add_labels(args.repo, args.issue, ["harness:failed"])
        except HarnessError as label_exc:
            print(f"cannot update issue labels: {redact_text(label_exc)}", file=sys.stderr)
        upsert_progress(
            api,
            args.repo,
            args.issue,
            preserve_terminal=True,
            verify={"state": "failed", "detail": redact_text(exc)[:160]},
            done={"state": "failed", "detail": "publish не удалось dispatch'ировать"},
        )
        print(f"cannot dispatch publish: {redact_text(exc)}", file=sys.stderr)
        return 1
    # Publish dispatch уже отправлен (publish-side сам остановится на
    # give-up), но финальный progress поверх terminal не записываем.
    # Неопределённость live-read пропускает только cosmetic-запись.
    try:
        live = live_issue_labels(api, args.repo, args.issue)
    except Exception as exc:  # noqa: BLE001 — dispatch состоялся, progress косметичен
        print(f"cannot recheck give-up state after publish dispatch for #{args.issue}: {redact_text(exc)}")
        print(f"dispatched publish for {args.target} #{args.issue} run {args.run_id}")
        return 0
    if GIVE_UP_LABEL in live:
        print(f"publish skipped for #{args.issue}: {GIVE_UP_LABEL} is terminal")
        return 0
    upsert_progress(
        api,
        args.repo,
        args.issue,
        preserve_terminal=True,
        verify={"state": "running", "detail": "core / publish dispatch'ирован"},
    )
    print(f"dispatched publish for {args.target} #{args.issue} run {args.run_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
