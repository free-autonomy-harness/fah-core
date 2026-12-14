#!/usr/bin/env python3
"""Trusted producer статуса `harness/verify` для уже существующего PR.

Запускается только из доверенного checkout `main` (см. workflow
`.github/workflows/verify-pr.yml`: `actions/checkout` с `ref: main`), поэтому
код этого модуля, манифест `targets/core.yml` и `guard/rules.yml` не могут
быть подменены содержимым проверяемого PR. PR проверяется по точному
head SHA (pin из inputs): любой дрейф PR во время проверки — fail-closed.

Порядок (без agent artifact и без merge):

1. PR открывается через API: state=open, не draft, head и base — тот же
   репозиторий, base ref == `main`, head SHA == pin.
2. Клонируется exact head; diff `main...head` стейджится через
   `git reset --soft <merge-base>`, чтобы существующий `guard.check`
   (который читает `--cached` diff) увидел ровно этот diff.
3. `guard.check` с kernel_paths/allow_guard_paths из манифеста main и
   labels issue, затем `verify_in_copy` на head дереве.
4. Только при успехе обоих: повторная валидация PR (head не уехал),
   статус `harness/verify=success` на exact head тем же bot App-token
   клиентом, что и в publish/scaffold.
5. Pending `external/verify` (свежая метка отсекает старые статусы на том
   же SHA), dispatch `verify-ref` в verify-репо и ожидание свежего
   `external/verify=success`.

Merge producer не делает никогда: статус — только вход для доверенного
merger (`manage-settings`), который сам ре-валидирует exact SHA.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.scaffold import wait_for_statuses  # noqa: E402
from guard.check import check as guard_check  # noqa: E402
from guard.check import load_rules  # noqa: E402
from publish.apply import clone_target  # noqa: E402
from publish.pr import CONTEXT, EXTERNAL_CONTEXT, set_status  # noqa: E402
from publish.run import verify_in_copy  # noqa: E402
from scripts.common import GitHub, HarnessError, env, git, issue_labels, load_target  # noqa: E402

TARGET_ALIAS = "core"
BASE_REF = "main"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _norm_sha(value: Any) -> str:
    return str(value or "").strip().lower()


def _repo_full_name(node: Any) -> str:
    if not isinstance(node, dict):
        return ""
    return str(node.get("full_name") or "").strip().lower()


def validate_pr(
    pr: dict[str, Any],
    *,
    expected_repo: str,
    expected_head_sha: str,
) -> dict[str, str]:
    """Fail-closed валидация PR против pin. Вернуть {head_sha, base_sha, head_ref}."""
    pin = _norm_sha(expected_head_sha)
    if not SHA_RE.fullmatch(pin):
        raise HarnessError(f"head_sha pin must be a 40-char hex SHA, got {expected_head_sha!r}")
    expected = expected_repo.strip().lower()
    if "/" not in expected:
        raise HarnessError(f"expected repo must be owner/name, got {expected_repo!r}")
    if not isinstance(pr, dict) or not pr:
        raise HarnessError("pull request payload is empty")
    number = pr.get("number")
    if str(pr.get("state") or "").lower() != "open":
        raise HarnessError(f"PR #{number}: state is {pr.get('state')!r}, expected 'open'")
    if pr.get("draft"):
        raise HarnessError(f"PR #{number}: draft PRs are not verified")

    base = pr.get("base") or {}
    if str(base.get("ref") or "") != BASE_REF:
        raise HarnessError(
            f"PR #{number}: base ref is {base.get('ref')!r}, expected {BASE_REF!r}"
        )
    if _repo_full_name(base.get("repo")) != expected:
        raise HarnessError(
            f"PR #{number}: base repo is {_repo_full_name(base.get('repo'))!r}, "
            f"expected {expected!r}"
        )

    head = pr.get("head") or {}
    if _repo_full_name(head.get("repo")) != expected:
        raise HarnessError(
            f"PR #{number}: head repo is {_repo_full_name(head.get('repo'))!r}, "
            f"expected same-repo {expected!r} (fork PRs are refused)"
        )
    head_sha = _norm_sha(head.get("sha"))
    if head_sha != pin:
        raise HarnessError(
            f"PR #{number}: head sha {head_sha!r} does not match pinned head_sha {pin!r}"
        )
    base_sha = _norm_sha(base.get("sha"))
    if not SHA_RE.fullmatch(base_sha):
        raise HarnessError(f"PR #{number}: base sha is missing or malformed: {base.get('sha')!r}")
    return {
        "head_sha": head_sha,
        "base_sha": base_sha,
        "head_ref": str(head.get("ref") or ""),
    }


def stage_pr_diff(repo_dir: Path, *, base_ref: str = BASE_REF) -> Path:
    """Застейджить diff `<base_ref>...HEAD` для guard.check; вернуть файл патча.

    `guard.check` читает `--cached` diff (index против HEAD), поэтому после
    checkout exact head сдвигаем HEAD на merge-base через `reset --soft`:
    index и рабочее дерево остаются head-деревом, staged diff становится
    ровно `merge-base..head` == `<base_ref>...head`.
    """
    proc = git(repo_dir, "merge-base", f"origin/{base_ref}", "HEAD", check=False)
    merge_base = proc.stdout.strip()
    if proc.returncode != 0 or not SHA_RE.fullmatch(merge_base):
        raise HarnessError(
            f"cannot find merge-base of origin/{base_ref} and HEAD in clone: "
            f"{(proc.stderr or '').strip()[:500]}"
        )
    diff = git(repo_dir, "diff", "--binary", f"origin/{base_ref}...HEAD")
    patch_path = repo_dir.parent / "pr-diff.patch"
    patch_path.write_text(diff.stdout, encoding="utf-8")
    git(repo_dir, "reset", "--soft", merge_base)
    return patch_path


def _restore_head(repo_dir: Path, head_sha: str) -> None:
    git(repo_dir, "reset", "--hard", head_sha)


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def verify_pr(
    api: Any,
    verify_api: Any,
    *,
    pr_number: int,
    head_sha: str,
    target: str = TARGET_ALIAS,
    issue: int | None = None,
    verify_repo: str = "",
    run_url: str = "",
    token: str = "",
    timeout: int = 1800,
    poll: int = 15,
    workdir: Path | None = None,
    manifest: dict[str, Any] | None = None,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Проверить существующий PR по pin и выставить harness/verify + external.

    `api` — клиент на target-репо (bot App token: PR/issues read, statuses
    write); `verify_api` — отдельный клиент с правом dispatch в verify-репо.
    Любое несовпадение или провал проверки — HarnessError, и статус
    `harness/verify` при этом не постится (кроме уже пройденных шагов ниже:
    если guard+verify прошли, но external не дождался, harness статус честно
    отражает внутренний результат, а producer падает и merge блокирует
    отсутствие свежего external/verify).
    """
    if target != TARGET_ALIAS:
        raise HarnessError(
            f"verify-pr producer supports only target {TARGET_ALIAS!r}, got {target!r}"
        )
    if not isinstance(pr_number, int) or pr_number <= 0:
        raise HarnessError(f"pr number must be positive, got {pr_number!r}")
    if issue is not None and (not isinstance(issue, int) or issue <= 0):
        raise HarnessError(f"issue number must be positive, got {issue!r}")
    if timeout <= 0 or poll <= 0:
        raise HarnessError(f"timeout/poll must be positive, got timeout={timeout} poll={poll}")
    if api is None:
        raise HarnessError("target API client is required")
    verify_repo = str(verify_repo or "").strip()
    if not verify_repo or "/" not in verify_repo:
        raise HarnessError("verify repo (owner/name) is required for external verify")
    if verify_api is None:
        raise HarnessError("verify API client is required for external dispatch")

    pin = _norm_sha(head_sha)
    if not SHA_RE.fullmatch(pin):
        raise HarnessError(f"head_sha pin must be a 40-char hex SHA, got {head_sha!r}")

    manifest = manifest if manifest is not None else load_target(target)
    repo = str(manifest.get("repo") or "")
    if "/" not in repo:
        raise HarnessError(f"target {target}: manifest repo must be owner/name")
    if str(manifest.get("branch") or "") != BASE_REF:
        raise HarnessError(
            f"target {target}: manifest branch is {manifest.get('branch')!r}, "
            f"expected {BASE_REF!r}"
        )
    if rules is None:
        rules = load_rules(ROOT / "guard" / "rules.yml")

    info = validate_pr(
        api.get_pull(repo, pr_number) or {},
        expected_repo=repo,
        expected_head_sha=pin,
    )

    labels: set[str] = set()
    if issue is not None:
        labels = set(issue_labels(api.get_issue(repo, issue) or {}))

    clone_token = token or str(getattr(api, "token", "") or "")
    own_workdir = workdir is None
    tmp: tempfile.TemporaryDirectory[str] | None = None
    if own_workdir:
        tmp = tempfile.TemporaryDirectory(prefix="fah-verify-pr-")
        root_dir = Path(tmp.name)
    else:
        root_dir = Path(workdir)  # type: ignore[arg-type]
        root_dir.mkdir(parents=True, exist_ok=True)
    try:
        repo_dir = root_dir / "target"
        clone_target(repo, pin, repo_dir, clone_token, depth=0)
        cloned_head = git(repo_dir, "rev-parse", "HEAD").stdout.strip().lower()
        if cloned_head != pin:
            raise HarnessError(
                f"cloned HEAD {cloned_head!r} does not match pinned head_sha {pin!r}"
            )

        patch_path = stage_pr_diff(repo_dir, base_ref=BASE_REF)
        guard_report = guard_check(
            repo_dir,
            target=target,
            labels=labels,
            rules=rules,
            patch_bytes=patch_path.stat().st_size if patch_path.exists() else 0,
            kernel_paths=list(manifest.get("kernel_paths", [])),
            allow_paths=list(manifest.get("allow_guard_paths", [])),
            use_gitleaks=True,
            patch_path=patch_path,
        )
        if not guard_report.get("ok"):
            violations = "; ".join(str(v) for v in guard_report.get("violations", []))
            raise HarnessError(f"guard failed for PR #{pr_number}: {violations}")

        _restore_head(repo_dir, pin)
        verify_report = verify_in_copy(repo_dir, manifest)
        checks = verify_report.get("checks") or []
        if not checks:
            raise HarnessError("verify produced no checks — refusing to mark success")
        if not verify_report.get("ok"):
            failed = ", ".join(
                str(c.get("name") or "?") for c in checks if not c.get("ok")
            ) or "unknown check"
            raise HarnessError(f"verify failed for PR #{pr_number}: {failed}")

        # PR мог уехать, пока шли проверки: статус ставится только на pin,
        # но если head уже другой — producer обязан упасть, а не «подтвердить»
        # то, что оператор больше не видит как head PR.
        info = validate_pr(
            api.get_pull(repo, pr_number) or {},
            expected_repo=repo,
            expected_head_sha=pin,
        )

        set_status(
            api, repo, pin, "success", "guard + verify passed", run_url or None,
            context=CONTEXT,
        )

        # Свежесть external: pending-статус до dispatch (паттерн publish/run),
        # его серверный created_at отсекает старые статусы на том же SHA.
        before_pending = _utcnow()
        pending = set_status(
            api, repo, pin, "pending", "external verify dispatched",
            run_url or None, context=EXTERNAL_CONTEXT,
        )
        external_since = str(
            (pending or {}).get("created_at") or (pending or {}).get("updated_at") or ""
        ) or before_pending

        verify_api.post(
            f"/repos/{verify_repo}/dispatches",
            {
                "event_type": "verify-ref",
                "client_payload": {
                    "mode": "ref",
                    "target": target,
                    "target_repo": repo,
                    "head_sha": pin,
                },
            },
        )
        ok, reason = wait_for_statuses(
            api, repo, pin, [EXTERNAL_CONTEXT],
            timeout=timeout, poll=poll, since=external_since,
        )
        if not ok:
            raise HarnessError(
                f"external verify for PR #{pr_number} @ {pin[:12]} did not pass: {reason}"
            )

        return {
            "pr": pr_number,
            "target": target,
            "repo": repo,
            "head_sha": pin,
            "base_sha": info["base_sha"],
            "head_ref": info["head_ref"],
            "issue": issue,
            "labels": sorted(labels),
            "guard_files": len(guard_report.get("files", [])),
            "guard_requires_approval": bool(guard_report.get("requires_approval")),
            "guard_approval_paths": list(guard_report.get("approval_paths", [])),
            "verify_checks": [
                {"name": str(c.get("name")), "ok": bool(c.get("ok"))} for c in checks
            ],
            "harness_status": "success",
            "external_status": "success",
            "verify_repo": verify_repo,
        }
    finally:
        if tmp is not None:
            tmp.cleanup()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", type=int, required=True, help="номер существующего PR")
    parser.add_argument("--target", default=TARGET_ALIAS, help="target alias (только core)")
    parser.add_argument("--head-sha", required=True, help="pin: exact head SHA PR (40 hex)")
    parser.add_argument("--issue", type=int, default=None, help="issue для labels (необязательно)")
    parser.add_argument("--timeout", type=int, default=1800, help="таймаут ожидания external/verify")
    parser.add_argument("--poll", type=int, default=15, help="интервал опроса статусов")
    args = parser.parse_args(argv)

    target_token = env("TARGET_TOKEN")
    verify_token = env("VERIFY_TOKEN")
    verify_repo = env("VERIFY_REPO")
    if not target_token:
        print("error: TARGET_TOKEN is required", file=sys.stderr)
        return 1
    if not verify_repo or "/" not in verify_repo:
        print("error: VERIFY_REPO (owner/name) is required", file=sys.stderr)
        return 1
    if not verify_token:
        print("error: VERIFY_TOKEN is required", file=sys.stderr)
        return 1
    try:
        result = verify_pr(
            GitHub(target_token),
            GitHub(verify_token),
            pr_number=args.pr,
            head_sha=args.head_sha,
            target=args.target,
            issue=args.issue,
            verify_repo=verify_repo,
            run_url=env("VERIFY_PR_RUN_URL") or None,
            token=target_token,
            timeout=args.timeout,
            poll=args.poll,
        )
    except HarnessError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
