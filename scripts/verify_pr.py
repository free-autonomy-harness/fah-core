#!/usr/bin/env python3
"""Trusted producer статуса `harness/verify` для уже существующего PR.

Трёхфазная модель разделения доверия (workflow `.github/workflows/verify-pr.yml`
запускается только с ветки `main`, код и манифест — из доверенного checkout):

1. prepare (токен со statuses:write только на harness-core): валидация PR
   по pin (open, не draft, same-repo, base — main/default, head == pin из
   40 lowercase hex, доверенный author_association если поле есть в payload),
   `pending` на `harness/verify` и plan JSON без секретов.
2. check (только read-only `GH_TOKEN` окружения workflow, App-токенов в env
   шага нет): clone exact head, merge-base diff, `guard.check` с trusted
   main rules/labels/kernel_paths из plan и манифеста, `verify_in_copy`
   на head. На выходе — result JSON {schema, repo, pr, head_sha, base_sha,
   guard, verify, ok} без логов, stdout/stderr проверок и секретов.
3. report (status- и verify-токены; `always()`, если prepare успешен):
   перепроверка PR (head не уехал), финальный `harness/verify`
   success/failure коротко, provenance self-check свежего статуса
   (creator latest `harness/verify` — только
   `free-autonomy-harness-bot[bot]`), при успехе — `pending external/verify`
   ДО dispatch `verify-ref` во внешний verify-репо. Ненулевой exit при
   любом не-success.

Никакого merge/labels/comments/force/artifact-шагов: producer только ставит
статусы и диспатчит внешнюю проверку, merge остаётся за независимым
reviewer + trusted merger по тому же exact SHA.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from guard.check import check as guard_check  # noqa: E402
from guard.check import load_rules  # noqa: E402
from publish.apply import clone_target  # noqa: E402
from publish.pr import CONTEXT, EXTERNAL_CONTEXT, set_status  # noqa: E402
from publish.run import verify_in_copy  # noqa: E402
from scripts.common import (  # noqa: E402
    GitHub,
    HarnessError,
    env,
    git,
    load_target,
    read_json,
    redact_secrets,
    write_json,
)

TARGET_ALIAS = "core"
BASE_REF = "main"
# Pin — строго 40 lowercase hex: верхний регистр/пробелы не нормализуем,
# а отказываем fail-closed, чтобы pin из inputs был однозначен.
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
PLAN_SCHEMA = "core.verify-pr.plan/v1"
RESULT_SCHEMA = "core.verify-pr.result/v1"
# Provenance: свежий harness/verify обязан быть создан именно нашим ботом.
STATUS_CREATOR_ALLOWLIST = frozenset({"free-autonomy-harness-bot[bot]"})
# Тот же список, что ALLOWED_TASK_AUTHORS/TRUSTED_BOT_AUTHORS в dispatch:
# участники org и явные боты харнеса. Применяется к PR только если поле
# author_association присутствует в payload («если применимо») — REST API
# GitHub его всегда отдаёт, записи без поля возможны лишь у поддельных
# клиентов в тестах.
TRUSTED_AUTHOR_ASSOCIATIONS = frozenset(
    {"OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR"}
)
TRUSTED_BOT_AUTHORS = frozenset(
    {"free-autonomy-harness-bot[bot]", "free-autonomy-harness-settings[bot]"}
)


def _pin(value: Any) -> str:
    pin = str(value or "")
    if not SHA_RE.fullmatch(pin):
        raise HarnessError(
            f"head_sha pin must be a 40-char lowercase hex SHA, got {value!r}"
        )
    return pin


def _norm_sha(value: Any) -> str:
    return str(value or "").strip().lower()


def _repo_full_name(node: Any) -> str:
    if not isinstance(node, dict):
        return ""
    return str(node.get("full_name") or "").strip().lower()


def _pr_author_login(pr: dict[str, Any]) -> str:
    for key in ("user", "author"):
        node = pr.get(key)
        if isinstance(node, dict) and node.get("login"):
            return str(node["login"]).strip().lower()
        if isinstance(node, str) and node.strip():
            return node.strip().lower()
    return ""


def _check_author_trusted(pr: dict[str, Any]) -> str:
    """Доверенный автор, если association применима (поле есть в payload)."""
    raw = pr.get("author_association")
    if raw is None or not str(raw).strip():
        return ""
    association = str(raw).strip().upper()
    if association in TRUSTED_AUTHOR_ASSOCIATIONS:
        return association
    if _pr_author_login(pr) in TRUSTED_BOT_AUTHORS:
        return association
    number = pr.get("number")
    raise HarnessError(
        f"PR #{number}: author association {association!r} is not trusted"
    )


def _pr_labels(pr: dict[str, Any]) -> list[str]:
    labels: set[str] = set()
    for item in pr.get("labels") or []:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
        else:
            name = str(item or "").strip()
        if name:
            labels.add(name)
    return sorted(labels)


def validate_pr(
    pr: dict[str, Any],
    *,
    expected_repo: str,
    expected_head_sha: str,
    default_branch: str = BASE_REF,
) -> dict[str, str]:
    """Fail-closed валидация PR против pin.

    Вернуть {head_sha, base_sha, head_ref, base_ref, author_association}.
    """
    pin = _pin(expected_head_sha)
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
    allowed_bases = {BASE_REF, str(default_branch or "").strip()}
    allowed_bases.discard("")
    if str(base.get("ref") or "") not in allowed_bases:
        raise HarnessError(
            f"PR #{number}: base ref is {base.get('ref')!r}, "
            f"expected one of {sorted(allowed_bases)!r}"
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
        "base_ref": str(base.get("ref") or ""),
        "author_association": _check_author_trusted(pr),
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


def _manifest_for(
    target: str,
    manifest: dict[str, Any] | None,
    *,
    expected_repo: str = "",
) -> dict[str, Any]:
    if target != TARGET_ALIAS:
        raise HarnessError(
            f"verify-pr producer supports only target {TARGET_ALIAS!r}, got {target!r}"
        )
    data = dict(manifest) if manifest is not None else load_target(target)
    repo = str(data.get("repo") or "")
    if "/" not in repo:
        raise HarnessError(f"target {target}: manifest repo must be owner/name")
    if expected_repo and repo.strip().lower() != expected_repo.strip().lower():
        raise HarnessError(
            f"target {target}: manifest repo is {repo!r}, "
            f"expected plan repo {expected_repo!r}"
        )
    return data


def _default_branch(api: Any, repo: str, fallback: str) -> str:
    """Default branch репозитория по API; без метода/поля — fallback (main)."""
    get_repo = getattr(api, "get_repo", None)
    if callable(get_repo):
        data = get_repo(repo) or {}
        value = str(data.get("default_branch") or "").strip() if isinstance(data, dict) else ""
        if value:
            return value
        return fallback
    getter = getattr(api, "default_branch", None)
    if callable(getter):
        value = str(getter(repo) or "").strip()
        if value:
            return value
    return fallback


def _validate_plan(plan: Any) -> dict[str, Any]:
    if not isinstance(plan, dict) or not plan:
        raise HarnessError("verify-pr plan is missing or malformed")
    if plan.get("schema") != PLAN_SCHEMA:
        raise HarnessError(f"verify-pr plan schema is {plan.get('schema')!r}, expected {PLAN_SCHEMA!r}")
    target = str(plan.get("target") or "")
    if target != TARGET_ALIAS:
        raise HarnessError(f"verify-pr plan target is {target!r}, expected {TARGET_ALIAS!r}")
    repo = str(plan.get("repo") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise HarnessError(f"verify-pr plan repo must be owner/name, got {plan.get('repo')!r}")
    pr_number = plan.get("pr")
    if not isinstance(pr_number, int) or isinstance(pr_number, bool) or pr_number <= 0:
        raise HarnessError(f"verify-pr plan pr must be a positive int, got {pr_number!r}")
    head_sha = _pin(plan.get("head_sha"))
    base_sha = _norm_sha(plan.get("base_sha"))
    if not SHA_RE.fullmatch(base_sha):
        raise HarnessError(f"verify-pr plan base_sha is malformed: {plan.get('base_sha')!r}")
    base_ref = str(plan.get("base_ref") or "").strip()
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", base_ref)
        or ".." in base_ref
        or base_ref.endswith("/")
    ):
        raise HarnessError(f"verify-pr plan base_ref is malformed: {plan.get('base_ref')!r}")
    raw_labels = plan.get("labels") or []
    if not isinstance(raw_labels, list) or any(not isinstance(x, str) for x in raw_labels):
        raise HarnessError("verify-pr plan labels must be a list of strings")
    return {
        "schema": PLAN_SCHEMA,
        "target": target,
        "repo": repo,
        "pr": pr_number,
        "head_sha": head_sha,
        "base_sha": base_sha,
        "base_ref": base_ref,
        "head_ref": str(plan.get("head_ref") or ""),
        "labels": sorted({x.strip() for x in raw_labels if x.strip()}),
    }


# --------------------------------------------------------------------- prepare


def prepare_phase(
    api: Any,
    *,
    pr_number: int,
    head_sha: str,
    target: str = TARGET_ALIAS,
    manifest: dict[str, Any] | None = None,
    run_url: str = "",
) -> dict[str, Any]:
    """Фаза 1 (status-токен): валидация PR по pin + pending harness/verify.

    Никакой код из PR здесь не исполняется: только чтение PR через API,
    манифест/rules берутся из trusted main. Возвращает plan без секретов.
    """
    if not isinstance(pr_number, int) or isinstance(pr_number, bool) or pr_number <= 0:
        raise HarnessError(f"pr number must be positive, got {pr_number!r}")
    if api is None:
        raise HarnessError("target API client is required")
    pin = _pin(head_sha)
    data = _manifest_for(target, manifest)
    repo = str(data.get("repo") or "")
    default_branch = _default_branch(api, repo, str(data.get("branch") or BASE_REF))
    branch = str(data.get("branch") or "")
    if branch not in {BASE_REF, default_branch}:
        raise HarnessError(
            f"target {target}: manifest branch is {branch!r}, "
            f"expected {BASE_REF!r} or default branch {default_branch!r}"
        )

    pr = api.get_pull(repo, pr_number) or {}
    info = validate_pr(
        pr, expected_repo=repo, expected_head_sha=pin, default_branch=default_branch
    )
    labels = _pr_labels(pr)

    set_status(
        api, repo, pin, "pending", "verify-pr pending", run_url or None, context=CONTEXT
    )
    return {
        "schema": PLAN_SCHEMA,
        "target": target,
        "repo": repo,
        "pr": pr_number,
        "head_sha": pin,
        "base_sha": info["base_sha"],
        "base_ref": info["base_ref"],
        "head_ref": info["head_ref"],
        "labels": labels,
    }


# ----------------------------------------------------------------------- check


def _empty_guard() -> dict[str, Any]:
    return {"ok": False, "requires_approval": False, "approval_paths": [], "files": []}


def _empty_verify() -> dict[str, Any]:
    return {"ok": False, "checks": []}


def _sanitize_guard(report: Any) -> dict[str, Any]:
    """Только поля, нужные report: без violations-текста, логов и секретов."""
    if not isinstance(report, dict):
        return _empty_guard()
    return {
        "ok": bool(report.get("ok")),
        "requires_approval": bool(report.get("requires_approval")),
        "approval_paths": [str(x) for x in (report.get("approval_paths") or [])],
        "files": [str(x) for x in (report.get("files") or [])],
    }


def _sanitize_verify(report: Any) -> dict[str, Any]:
    """Только name/ok по чекам: command/stdout/stderr в result не попадают."""
    if not isinstance(report, dict):
        return _empty_verify()
    checks: list[dict[str, Any]] = []
    for item in report.get("checks") or []:
        if not isinstance(item, dict):
            continue
        checks.append({"name": str(item.get("name") or "?"), "ok": bool(item.get("ok"))})
    ok = bool(report.get("ok")) and bool(checks) and all(c["ok"] for c in checks)
    return {"ok": ok, "checks": checks}


def _result(
    plan: dict[str, Any], guard: dict[str, Any], verify: dict[str, Any]
) -> dict[str, Any]:
    return {
        "schema": RESULT_SCHEMA,
        "repo": plan["repo"],
        "pr": plan["pr"],
        "head_sha": plan["head_sha"],
        "base_sha": plan["base_sha"],
        "guard": guard,
        "verify": verify,
        "ok": bool(guard.get("ok")) and bool(verify.get("ok")),
    }


def check_phase(
    plan: Any,
    *,
    token: str = "",
    workdir: Path | None = None,
    manifest: dict[str, Any] | None = None,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Фаза 2 (без write-токенов): guard+verify exact head по plan.

    `token` — только read-only токен окружения workflow (GH_TOKEN) для
    clone; вызывающий не должен передавать сюда App-токены. Любые падения
    guard/verify/clone превращаются в result с ok=False (fail-closed):
    решение success/failure постит уже фаза report по status-токену.
    """
    clean = _validate_plan(plan)
    data = _manifest_for(clean["target"], manifest, expected_repo=clean["repo"])
    if rules is None:
        rules = load_rules(ROOT / "guard" / "rules.yml")

    pin = clean["head_sha"]
    guard = _empty_guard()
    verify = _empty_verify()
    tmp: tempfile.TemporaryDirectory[str] | None = None
    if workdir is None:
        tmp = tempfile.TemporaryDirectory(prefix="fah-verify-pr-")
        root_dir = Path(tmp.name)
    else:
        root_dir = Path(workdir)
        root_dir.mkdir(parents=True, exist_ok=True)
    try:
        repo_dir = root_dir / "target"
        clone_target(clean["repo"], pin, repo_dir, token, depth=0)
        cloned_head = git(repo_dir, "rev-parse", "HEAD").stdout.strip().lower()
        if cloned_head != pin:
            return _result(clean, guard, verify)

        patch_path = stage_pr_diff(repo_dir, base_ref=clean["base_ref"])
        guard_report = guard_check(
            repo_dir,
            target=clean["target"],
            labels=set(clean["labels"]),
            rules=rules,
            patch_bytes=patch_path.stat().st_size if patch_path.exists() else 0,
            kernel_paths=list(data.get("kernel_paths", [])),
            allow_paths=list(data.get("allow_guard_paths", [])),
            use_gitleaks=True,
            patch_path=patch_path,
        )
        guard = _sanitize_guard(guard_report)
        if not guard["ok"]:
            # Диагностика — только в stderr шага, не в result JSON.
            violations = "; ".join(str(v) for v in (guard_report.get("violations") or []))
            if violations:
                print(
                    f"[verify-pr] guard failed: {redact_secrets(violations)[:500]}",
                    file=sys.stderr,
                )
            return _result(clean, guard, verify)

        _restore_head(repo_dir, pin)
        verify = _sanitize_verify(verify_in_copy(repo_dir, data))
        return _result(clean, guard, verify)
    except Exception as exc:  # noqa: BLE001 — фаза обязана вернуть fail-closed result
        print(f"[verify-pr] check failed: {redact_secrets(str(exc))[:500]}", file=sys.stderr)
        return _result(clean, guard, verify)
    finally:
        if tmp is not None:
            tmp.cleanup()


# ---------------------------------------------------------------------- report


def _validate_result(result: Any, plan: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(result, dict) or not result:
        raise HarnessError("verify-pr result is missing or malformed")
    if result.get("schema") != RESULT_SCHEMA:
        raise HarnessError(
            f"verify-pr result schema is {result.get('schema')!r}, expected {RESULT_SCHEMA!r}"
        )
    for field in ("repo", "pr", "head_sha", "base_sha"):
        if result.get(field) != plan[field]:
            raise HarnessError(
                f"verify-pr result {field} is {result.get(field)!r}, "
                f"expected plan value {plan[field]!r}"
            )
    if not isinstance(result.get("guard"), dict) or not isinstance(result.get("verify"), dict):
        raise HarnessError("verify-pr result guard/verify must be objects")
    if not isinstance(result.get("ok"), bool):
        raise HarnessError("verify-pr result ok must be a boolean")
    return result


def _result_ok(result: dict[str, Any]) -> bool:
    guard = result.get("guard") or {}
    verify = result.get("verify") or {}
    checks = verify.get("checks") or []
    return bool(
        result.get("ok") is True
        and guard.get("ok") is True
        and verify.get("ok") is True
        and isinstance(checks, list)
        and checks
        and all(isinstance(c, dict) and c.get("ok") is True for c in checks)
    )


def _latest_status(api: Any, repo: str, sha: str, context: str) -> dict[str, Any] | None:
    data = api.combined_status(repo, sha) or {}
    candidates = [
        item
        for item in (data.get("statuses") or [])
        if isinstance(item, dict) and str(item.get("context") or "") == context
    ]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda item: (
            str(item.get("updated_at") or item.get("created_at") or ""),
            str(item.get("created_at") or ""),
        ),
    )


def _creator_login(status: Any) -> str:
    if not isinstance(status, dict):
        return ""
    for key in ("creator", "user", "author"):
        node = status.get(key)
        if isinstance(node, dict) and node.get("login"):
            return str(node["login"]).strip().lower()
        if isinstance(node, str) and node.strip():
            return node.strip().lower()
    return str(status.get("creator_login") or "").strip().lower()


def _post_failure_best_effort(
    api: Any, repo: str, pin: str, description: str, run_url: str
) -> None:
    try:
        set_status(api, repo, pin, "failure", description, run_url or None, context=CONTEXT)
    except HarnessError:
        pass


def report_phase(
    api: Any,
    verify_api: Any = None,
    *,
    plan: Any,
    result: Any,
    verify_repo: str = "",
    run_url: str = "",
) -> dict[str, Any]:
    """Фаза 3 (status+verify токены): финальный статус и external dispatch.

    Перепроверяет PR по pin, постит финальный harness/verify коротко,
    при result ok проверяет provenance свежего статуса, затем pending
    external/verify ДО dispatch verify-ref. Любой не-success — HarnessError
    (CLI → ненулевой exit); external при этом не диспатчится.
    """
    clean = _validate_plan(plan)
    if api is None:
        raise HarnessError("target API client is required")
    repo = clean["repo"]
    pin = clean["head_sha"]
    pr_number = clean["pr"]

    try:
        default_branch = _default_branch(api, repo, clean["base_ref"])
        validate_pr(
            api.get_pull(repo, pr_number) or {},
            expected_repo=repo,
            expected_head_sha=pin,
            default_branch=default_branch,
        )
    except HarnessError as exc:
        _post_failure_best_effort(api, repo, pin, "PR validation failed", run_url)
        raise HarnessError(f"PR #{pr_number}: revalidation failed: {exc}") from exc

    try:
        checked = _validate_result(result, clean)
    except HarnessError as exc:
        _post_failure_best_effort(api, repo, pin, "check result invalid", run_url)
        raise HarnessError(f"verify-pr result invalid for PR #{pr_number}: {exc}") from exc

    if not _result_ok(checked):
        _post_failure_best_effort(api, repo, pin, "guard + verify failed", run_url)
        raise HarnessError(
            f"guard/verify did not pass for PR #{pr_number} @ {pin[:12]}"
        )

    set_status(
        api, repo, pin, "success", "guard + verify passed", run_url or None,
        context=CONTEXT,
    )

    # Provenance self-check: latest harness/verify должен быть от нашего
    # бота. Чужой creator означает, что success перезаписал кто-то другой
    # уже после нашего POST, — тогда corrective failure и отказ от dispatch.
    latest = _latest_status(api, repo, pin, CONTEXT)
    creator = _creator_login(latest)
    if creator not in STATUS_CREATOR_ALLOWLIST:
        _post_failure_best_effort(api, repo, pin, "provenance check failed", run_url)
        raise HarnessError(
            f"harness/verify provenance check failed for PR #{pr_number} @ {pin[:12]}: "
            f"creator {creator!r} is not allowlisted"
        )

    verify_repo = str(verify_repo or "").strip()
    if not verify_repo or "/" not in verify_repo:
        raise HarnessError("verify repo (owner/name) is required for external verify")
    if verify_api is None:
        raise HarnessError("verify API client is required for external dispatch")

    # Pending ДО dispatch: свежая метка отсекает старые external-статусы
    # на том же SHA у читателей (паттерн publish/run).
    set_status(
        api, repo, pin, "pending", "external verify dispatched",
        run_url or None, context=EXTERNAL_CONTEXT,
    )
    verify_api.post(
        f"/repos/{verify_repo}/dispatches",
        {
            "event_type": "verify-ref",
            "client_payload": {
                "mode": "ref",
                "target": clean["target"],
                "target_repo": repo,
                "head_sha": pin,
            },
        },
    )
    return {
        "pr": pr_number,
        "repo": repo,
        "head_sha": pin,
        "base_sha": clean["base_sha"],
        "harness_status": "success",
        "external_status": "pending",
        "external_dispatched": True,
        "verify_repo": verify_repo,
    }


# ------------------------------------------------------------------------- CLI


def _cmd_prepare(args: argparse.Namespace) -> int:
    target_token = env("TARGET_TOKEN")
    if not target_token:
        print("error: TARGET_TOKEN is required", file=sys.stderr)
        return 1
    try:
        plan = prepare_phase(
            GitHub(target_token),
            pr_number=args.pr,
            head_sha=args.head_sha,
            run_url=env("VERIFY_PR_RUN_URL"),
        )
        write_json(args.plan, plan)
    except (HarnessError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(plan, indent=2, ensure_ascii=False))
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    try:
        plan = read_json(args.plan)
    except (OSError, ValueError) as exc:
        print(f"error: cannot read plan: {exc}", file=sys.stderr)
        return 1
    token = env("GH_TOKEN") or env("GITHUB_TOKEN")
    try:
        result = check_phase(plan, token=token)
    except Exception as exc:  # noqa: BLE001 — result-файл нужен в любом случае
        print(f"error: {exc}", file=sys.stderr)
        try:
            clean = _validate_plan(plan)
        except HarnessError:
            return 1
        result = _result(clean, _empty_guard(), _empty_verify())
    try:
        write_json(args.result, result)
    except OSError as exc:
        print(f"error: cannot write result: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result.get("ok") else 1


def _cmd_report(args: argparse.Namespace) -> int:
    target_token = env("TARGET_TOKEN")
    if not target_token:
        print("error: TARGET_TOKEN is required", file=sys.stderr)
        return 1
    try:
        plan = read_json(args.plan)
    except (OSError, ValueError) as exc:
        print(f"error: cannot read plan: {exc}", file=sys.stderr)
        return 1
    try:
        result = read_json(args.result)
    except (OSError, ValueError):
        result = None
    verify_token = env("VERIFY_TOKEN")
    try:
        summary = report_phase(
            GitHub(target_token),
            GitHub(verify_token) if verify_token else None,
            plan=plan,
            result=result,
            verify_repo=env("VERIFY_REPO"),
            run_url=env("VERIFY_PR_RUN_URL"),
        )
    except HarnessError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="phase", required=True)

    p_prepare = sub.add_parser("prepare", help="фаза 1: валидация PR + pending")
    p_prepare.add_argument("--pr", type=int, required=True, help="номер существующего PR")
    p_prepare.add_argument("--head-sha", required=True, help="pin: exact head SHA PR (40 lowercase hex)")
    p_prepare.add_argument("--plan", required=True, help="куда записать plan JSON")
    p_prepare.set_defaults(func=_cmd_prepare)

    p_check = sub.add_parser("check", help="фаза 2: guard+verify без write-токенов")
    p_check.add_argument("--plan", required=True, help="plan JSON фазы prepare")
    p_check.add_argument("--result", required=True, help="куда записать result JSON")
    p_check.set_defaults(func=_cmd_check)

    p_report = sub.add_parser("report", help="фаза 3: финальный статус + external dispatch")
    p_report.add_argument("--plan", required=True, help="plan JSON фазы prepare")
    p_report.add_argument("--result", required=True, help="result JSON фазы check")
    p_report.set_defaults(func=_cmd_report)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
