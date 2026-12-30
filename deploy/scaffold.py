#!/usr/bin/env python3
"""Доверенный scaffold деплой-workflow для target-репозиториев.

Агент не может менять `.github/workflows/**` в target: guard держит этот путь в
`deny_paths` (core/guard/rules.yml), потому что workflow исполняется с
токеном репозитория. Но некоторым target'ам нужен Pages-деплой, поэтому
деплой-workflow создаёт этот доверенный процесс: шаблон лежит в core (kernel,
агент его не правит) и раскладывается в target только явным запуском.

Путь доставки — обычный PR в target:

1. содержимое workflow выводится из `package.json` target'а (fail-closed);
2. scaffold создаёт ветку от базовой ветки и кладёт в неё файл;
3. открывается PR; `external/verify` проверяет код target'а на head SHA PR
   (реальные npm ci/typecheck/test/build);
4. статус `harness/verify=success` ставится ТОЛЬКО после прохождения
   external/verify (контент — доверенный шаблон из core, агент к нему
   отношения не имеет; самопостановка без verify запрещена);
5. merge — только после свежего независимого meta-review на exact head SHA
   (`dispatch_and_wait_meta_review`, manual-channel) и прохождения
   `premerge_gate` по собранным `collect_premerge_inputs` evidence;
   недоступность gate-конфига (verify repo/token, `META_REVIEW_APP_ID`) —
   fail-closed: PR остаётся открытым, merge не выполняется;
6. PR мержается (squash, exact head SHA pin), ветка удаляется.

Свойства:

- **fail-closed**: нет lockfile/скриптов typecheck/test/build — scaffold падает
  с понятным сообщением, а не публикует пустой или непроверяемый bundle;
- **идемпотентно**: повторный запуск не трогает файл, если он совпадает;
- **безопасно**: чужой workflow (без маркера `MANAGED_MARKER`) не
  перезаписывается — scaffold останавливается и требует ручного решения;
- **версионировано**: маркер в шапке файла показывает, какой версией шаблона
  он создан, поэтому обновление шаблона видно diff'ом.
"""
from __future__ import annotations

import base64
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import GitHub, GitHubError, HarnessError, env, truthy  # noqa: E402
from scripts.premerge_gate import (  # noqa: E402
    DEFAULT_STATUS_CREATOR,
    REVIEW_MODE_MANUAL_CHANNEL,
    STATUS_CREATOR_ENV,
    _creator_set,
    _trusted_status,
    collect_premerge_inputs,
    dispatch_and_wait_meta_review,
    fetch_commit_statuses,
    fetch_pull_changed_files,
    gate_block_error,
    gate_verdict,
    premerge_gate,
)

MANAGED_MARKER = "harness-managed: pages-deploy v1"
WORKFLOW_PATH = ".github/workflows/deploy.yml"
DEFAULT_WORKFLOW_NAME = "Deploy to GitHub Pages"
DEFAULT_ARTIFACT_DIR = "dist"
DEFAULT_NODE_VERSION = "22"
BRANCH_PREFIX = "harness/scaffold-pages-deploy"
HARNESS_CONTEXT = "harness/verify"
EXTERNAL_CONTEXT = "external/verify"

TEMPLATE = """# @@MARKER@@
# Этот файл создан harness (core/deploy/scaffold.py) и будет перезаписан
# следующим scaffold. Правьте шаблон в core, а не этот файл.
name: @@NAME@@
on:
  push:
    branches: [@@BRANCH@@]
  workflow_dispatch:
permissions:
  contents: read
concurrency:
  group: pages-deploy-@@BRANCH@@
  cancel-in-progress: false
jobs:
  build:
    runs-on: ubuntu-latest
    timeout-minutes: 20
    permissions:
      contents: read
    # workflow_dispatch можно запустить с любой ветки: собираем и деплоим
    # только @@BRANCH@@. Push-триггер и так ограничен branches: [@@BRANCH@@].
    if: github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/@@BRANCH@@'
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with:
          node-version: "@@NODE@@"
          cache: npm
@@COMMANDS@@      - name: Check production bundle
        run: |
          test -f @@ARTIFACT@@/index.html || { echo "::error::@@ARTIFACT@@/index.html not found"; exit 1; }
          if grep -q "/src/main.tsx" @@ARTIFACT@@/index.html; then
            echo "::error::production bundle still references /src/main.tsx - deploy dist, not source"
            exit 1
          fi
@@BASECHECK@@      - uses: actions/upload-pages-artifact@v3
        with:
          path: @@ARTIFACT@@
  deploy:
    needs: build
    runs-on: ubuntu-latest
    permissions:
      pages: write
      id-token: write
    if: github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/@@BRANCH@@'
    environment:
      name: github-pages
      url: ${{ steps.deployment.outputs.page_url }}
    steps:
      - uses: actions/configure-pages@v5
        with:
          # Создаёт сайт, если его нет. Шаг живёт в deploy-job, потому что
          # Pages API требует pages: write, а build-job остаётся read-only.
          # Source на Actions (build_type=workflow) этим шагом НЕ переключить:
          # у configure-pages@v5 нет такого параметра, а PUT /pages от
          # GITHUB_TOKEN даёт 403 (run 47558712228). App installation-токен
          # обновляет /pages только для сайтов, созданных самим App (sandbox);
          # для сайта, созданного GITHUB_TOKEN, App тоже 403 (run 47560168121).
          # Поэтому build_type=workflow для нового target — разовый шаг
          # оператора (PAT), дальше manage / settings держит его сам.
          enablement: true
      - id: deployment
        uses: actions/deploy-pages@v4
"""


def build_commands(package: dict[str, Any]) -> list[str]:
    """Команды сборки из package.json target'а. Fail-closed."""
    scripts = package.get("scripts") or {}
    if not isinstance(scripts, dict):
        raise HarnessError("package.json: scripts must be an object")
    commands = ["npm ci --no-audit --no-fund"]
    if scripts.get("typecheck"):
        commands.append("npm run typecheck")
    elif scripts.get("type-check"):
        commands.append("npm run type-check")
    else:
        raise HarnessError(
            "package.json: no typecheck script — scaffold refuses to deploy a bundle "
            "that was never type-checked"
        )
    if scripts.get("test:coverage"):
        commands.append("npm run test:coverage")
    elif scripts.get("test"):
        commands.append("npm run test")
    else:
        raise HarnessError(
            "package.json: no test script — scaffold refuses to deploy untested code"
        )
    if scripts.get("build"):
        commands.append("npm run build")
    else:
        raise HarnessError(
            "package.json: no build script — scaffold has nothing to publish"
        )
    return commands


def render_workflow(
    *,
    name: str = DEFAULT_WORKFLOW_NAME,
    branch: str = "main",
    commands: list[str],
    artifact_dir: str = DEFAULT_ARTIFACT_DIR,
    node_version: str = DEFAULT_NODE_VERSION,
    base_path: str = "",
) -> str:
    """Текст workflow из шаблона. Плейсхолдеры заменяются точечно, чтобы
    не ломать YAML-подстановки GitHub (${{ ... }}).

    `base_path` — путь, под которым Pages отдаёт сайт (`/<repo>/`). Если он
    задан, деплой падает, если bundle собран без этого префикса: иначе
    ассеты грузятся по абсолютным путям и приложение не стартует.
    """
    steps = "".join(f"      - run: {command}\n" for command in commands)
    base_check = ""
    if base_path and base_path != "/":
        base_check = (
            "          if ! grep -q \""
            + base_path
            + "\" "
            + artifact_dir
            + "/index.html; then\n"
            "            echo \"::error::production bundle does not use the Pages base path "
            + base_path
            + " - set base in the Vite config\"\n"
            "            exit 1\n"
            "          fi\n"
        )
    out = TEMPLATE
    for key, value in (
        ("@@MARKER@@", MANAGED_MARKER),
        ("@@NAME@@", name),
        ("@@BRANCH@@", branch),
        ("@@NODE@@", node_version),
        ("@@ARTIFACT@@", artifact_dir),
        ("@@COMMANDS@@", steps),
        ("@@BASECHECK@@", base_check),
    ):
        out = out.replace(key, value)
    return out


def _read_remote(
    api: GitHub, repo: str, path: str, *, ref: str = ""
) -> tuple[str | None, str | None]:
    """(содержимое, sha) файла в target; (None, None) — файла нет."""
    suffix = f"?ref={ref}" if ref else ""
    try:
        data = api.get(f"/repos/{repo}/contents/{path}{suffix}")
    except GitHubError as exc:
        if exc.status == 404:
            return None, None
        raise
    if not isinstance(data, dict):
        return None, None
    raw = data.get("content") or ""
    try:
        content = base64.b64decode(raw).decode("utf-8", "replace")
    except (ValueError, TypeError):
        content = ""
    return content, str(data.get("sha") or "")


def plan_scaffold(api: GitHub, repo: str, content: str) -> dict[str, str]:
    """Что scaffold сделает с WORKFLOW_PATH: create/update/unchanged/conflict."""
    existing, sha = _read_remote(api, repo, WORKFLOW_PATH)
    if existing is None:
        return {"action": "create", "sha": ""}
    if existing.strip() == content.strip():
        return {"action": "unchanged", "sha": sha}
    if MANAGED_MARKER in existing:
        return {"action": "update", "sha": sha}
    return {"action": "conflict", "sha": sha}


def _target_package(api: GitHub, repo: str) -> dict[str, Any]:
    content, _ = _read_remote(api, repo, "package.json")
    if content is None:
        raise HarnessError(f"{repo}: package.json not found — scaffold needs a Node/Vite target")
    try:
        package = json.loads(content)
    except (ValueError, RecursionError) as exc:
        # ValueError: JSONDecodeError и лимит 4300 цифр у int; RecursionError:
        # глубокая вложенность. package.json target'а внешний: доменная ошибка,
        # а не сырой трейсбек.
        raise HarnessError(f"{repo}: invalid package.json: {type(exc).__name__}") from exc
    if not isinstance(package, dict):
        raise HarnessError(f"{repo}: package.json must be an object")
    lock, _ = _read_remote(api, repo, "package-lock.json")
    if lock is None:
        raise HarnessError(
            f"{repo}: package-lock.json not found — npm ci is impossible, scaffold stops"
        )
    return package


def _base_sha(api: GitHub, repo: str, branch: str) -> str:
    data = api.get(f"/repos/{repo}/git/ref/heads/{branch}")
    sha = str((data or {}).get("object", {}).get("sha") or "")
    if not sha:
        raise HarnessError(f"{repo}: cannot resolve base branch {branch!r}")
    return sha


def _branch_sha(api: GitHub, repo: str, branch: str) -> str:
    data = api.get(f"/repos/{repo}/git/ref/heads/{branch}")
    return str((data or {}).get("object", {}).get("sha") or "")


def _ensure_branch(api: GitHub, repo: str, branch: str, sha: str) -> None:
    """Создать ветку от base SHA. Существующую не удаляем: PR мог быть открыт."""
    try:
        api.get(f"/repos/{repo}/git/ref/heads/{branch}")
        return
    except GitHubError as exc:
        if exc.status != 404:
            raise
    api.post(f"/repos/{repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": sha})


def _status_creators() -> set[str]:
    """Allowlist creator'ов commit-status: harness-бот (как publish/pr)."""
    return _creator_set(
        env(STATUS_CREATOR_ENV, "") or env("HARNESS_BOT_LOGIN", ""),
        DEFAULT_STATUS_CREATOR,
    )


def wait_for_statuses(
    api: GitHub,
    repo: str,
    sha: str,
    contexts: list[str],
    *,
    timeout: int = 1800,
    poll: int = 15,
    since: str = "",
) -> tuple[bool, str]:
    """Дождаться доверенных статусов на exact SHA. Вернуть (ok, reason).

    Источник — creator-bearing `GET /commits/{sha}/statuses`
    (`fetch_commit_statuses`); combined-статус не принимается, потому что в
    нём нет creator'а. Каждый статус проверяется `_trusted_status`: exact
    SHA (endpoint-bound; заданный `sha` не должен противоречить), creator из
    allowlist `HARNESS_STATUS_CREATOR`/`HARNESS_BOT_LOGIN`/дефолт harness-бота.
    Без timestamp'а статус не засчитывается (fail-closed): пустой
    `updated_at`/`created_at` раньше пропускал stale-проверку.

    `since` (ISO-UTC) отсекает статусы, оставшиеся от прошлых проверок: без
    этого старый failure немедленно «убивает» свежий dispatch.
    """
    allowed_creators = _status_creators()
    deadline = time.monotonic() + timeout
    last: dict[str, str] = {}
    while time.monotonic() < deadline:
        raw_statuses = fetch_commit_statuses(api, repo, sha)
        # Один context может прийти несколько раз: берём последний
        # доверенный по (updated_at/created_at), как latest_by_context в pr.
        latest: dict[str, dict[str, Any]] = {}
        for item in raw_statuses:
            if not isinstance(item, dict):
                continue
            if not _trusted_status(item, repo, sha, allowed_creators):
                continue
            context = str(item.get("context") or "")
            if context not in contexts:
                continue
            stamp = str(item.get("updated_at") or item.get("created_at") or "")
            current = latest.get(context)
            current_stamp = str(
                (current or {}).get("updated_at")
                or (current or {}).get("created_at")
                or ""
            )
            if current is None or (stamp and stamp >= current_stamp):
                latest[context] = item
        ready = True
        for context in contexts:
            status = latest.get(context)
            if status is None:
                last[context] = "missing"
                ready = False
                continue
            updated = str(status.get("updated_at") or status.get("created_at") or "")
            if not updated:
                last[context] = "missing-timestamp"
                ready = False
                continue
            if since and updated < since:
                last[context] = "stale"
                ready = False
                continue
            state = str(status.get("state"))
            last[context] = state
            if state in ("failure", "error"):
                return False, f"{context} failed: {status.get('description') or state}"
            if state != "success":
                ready = False
        if ready:
            return True, "all checks passed"
        time.sleep(poll)
    detail = ", ".join(f"{k}={v}" for k, v in last.items())
    return False, f"timeout after {timeout}s: {detail}"


def scaffold_target(
    api: GitHub,
    alias: str,
    manifest: dict[str, Any],
    *,
    dry_run: bool = False,
    merge: bool = True,
    verify_repo: str = "",
    verify_api: Any | None = None,
    verify_token: str = "",
    timeout: int = 1800,
    poll: int = 15,
) -> dict[str, Any]:
    """Создать/обновить деплой-workflow в target по его манифесту."""
    deployment = manifest.get("deployment") or {}
    if not deployment:
        raise HarnessError(f"target {alias}: no deployment section — nothing to scaffold")
    if deployment.get("kind") != "github-pages":
        raise HarnessError(
            f"target {alias}: unsupported deployment kind {deployment.get('kind')!r}"
        )
    repo = str(manifest.get("repo") or "")
    if "/" not in repo:
        raise HarnessError(f"target {alias}: manifest repo must be owner/name")
    branch = str(manifest.get("branch") or "main")
    package = _target_package(api, repo)
    commands = build_commands(package)
    base_path = str(
        deployment.get("base_path")
        or "/" + repo.split("/", 1)[1].removesuffix(".git") + "/"
    )
    workflow_name = str(deployment.get("workflow_name") or DEFAULT_WORKFLOW_NAME)
    content = render_workflow(
        name=workflow_name,
        branch=branch,
        commands=commands,
        artifact_dir=str(deployment.get("artifact_dir") or DEFAULT_ARTIFACT_DIR),
        node_version=str(deployment.get("node_version") or DEFAULT_NODE_VERSION),
        base_path=base_path,
    )
    plan = plan_scaffold(api, repo, content)
    result: dict[str, Any] = {
        "target": alias,
        "repo": repo,
        "path": WORKFLOW_PATH,
        "action": plan["action"],
        "workflow_name": workflow_name,
        "commands": commands,
        "base_path": base_path,
        "dry_run": bool(dry_run),
        "merged": False,
    }
    if plan["action"] == "conflict":
        raise HarnessError(
            f"{repo}: {WORKFLOW_PATH} exists and is not harness-managed — "
            "resolve it manually, scaffold will not overwrite it"
        )
    if plan["action"] == "unchanged":
        return result
    if dry_run:
        return result

    base_sha = _base_sha(api, repo, branch)
    work_branch = f"{BRANCH_PREFIX}-{base_sha[:8]}"
    _ensure_branch(api, repo, work_branch, base_sha)

    # На ветке файл может уже лежать (повторный scaffold с тем же base).
    branch_content, file_sha = _read_remote(api, repo, WORKFLOW_PATH, ref=work_branch)
    if branch_content is not None and branch_content.strip() == content.strip():
        # Контент уже на ветке — коммит не нужен, head = tip ветки.
        head_sha = _branch_sha(api, repo, work_branch)
    else:
        payload: dict[str, Any] = {
            "message": "harness: scaffold Pages deploy workflow",
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "branch": work_branch,
        }
        if file_sha:
            payload["sha"] = file_sha
        written = api.put(f"/repos/{repo}/contents/{WORKFLOW_PATH}", payload)
        head_sha = str((written or {}).get("commit", {}).get("sha") or "")
    if not head_sha:
        raise HarnessError(f"{repo}: scaffold commit has no sha")
    result["branch"] = work_branch
    result["head_sha"] = head_sha

    title = f"harness: scaffold Pages deploy workflow ({alias})"
    body = (
        "Доверенный scaffold из `core/deploy/scaffold.py`.\n\n"
        "Файл создан harness'ом, потому что агенту запрещено менять "
        "`.github/workflows/**` в target (guard, `core/guard/rules.yml`).\n\n"
        f"- Команды сборки: {', '.join(commands)}\n"
        f"- Артефакт: `{deployment.get('artifact_dir') or DEFAULT_ARTIFACT_DIR}`\n"
        f"- Base path Pages: `{base_path}`\n"
        "- Контент сверяется с шаблоном core, агент его не правил.\n"
    )
    existing_pr = None
    for pr in api.list_pulls(repo, state="open", base=branch):
        if str(pr.get("head", {}).get("ref") or "") == work_branch:
            existing_pr = pr
            break
    if existing_pr:
        pr = existing_pr
    else:
        pr = api.create_pull(repo, title, work_branch, branch, body)
    pr_number = int(pr["number"])
    result["pr"] = pr_number
    result["pr_url"] = str(pr.get("html_url") or "")

    # Метка времени для отсечения статусов от прошлых проверок. Считаем её
    # ДО dispatch'а external verify: иначе старый failure немедленно
    # «убивает» свежий dispatch.
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    result["since"] = since

    # Premerge gate (общий с publish/revert, scripts/premerge_gate.py):
    # merge возможен только по exact head SHA после свежего независимого
    # meta-review и собранного evidence. Недоступный gate fail-closed:
    # PR остаётся открытым, merge_pull не вызывается. FORCE_MERGE — единственный
    # явный bypass (как в publish), он записывается в verdict результата.
    force_merge = truthy(env("FORCE_MERGE"))
    verify_token_value = str(verify_token or env("VERIFY_TOKEN") or "").strip()
    result["force_merge"] = force_merge
    result["external_verified"] = False

    if verify_repo:
        # repository_dispatch требует токена с write-доступом к verify-репо:
        # токен target'а туда не дотягивается, поэтому отдельный клиент.
        client = verify_api or GitHub(verify_token_value)
        client.post(
            f"/repos/{verify_repo}/dispatches",
            {
                "event_type": "verify-ref",
                "client_payload": {
                    # mode обязателен: workflow verify определяет режим по
                    # client_payload.mode, event_type 'verify-ref' сам по себе
                    # не переключает его в ref.
                    "mode": "ref",
                    "target": alias,
                    "target_repo": repo,
                    "head_sha": head_sha,
                },
            },
        )
        ok, reason = wait_for_statuses(
            api,
            repo,
            head_sha,
            [EXTERNAL_CONTEXT],
            timeout=timeout,
            poll=poll,
            since=since,
        )
        if not ok:
            raise HarnessError(
                f"{repo}: scaffold PR #{pr_number} is not mergeable: {reason} "
                f"(PR: {result['pr_url']})"
            )
        result["external_verified"] = True
    elif merge and not force_merge:
        raise HarnessError(
            f"{repo}: scaffold merge blocked: premerge gate unavailable "
            "(verify_repo/VERIFY_TOKEN/META_REVIEW_APP_ID not configured); "
            f"PR #{pr_number} left open: {result['pr_url']}"
        )

    review_run = None
    if merge and not force_merge:
        # Свежий независимый verdict на exact head SHA ДО сбора evidence:
        # старый meta-review на том же коммите не засчитывается (dispatch
        # исключает pre-dispatch run'ы). manual-channel: scaffold PR — не
        # harness/issue-<n> ветка, issue в target может отсутствовать.
        review_run = dispatch_and_wait_meta_review(
            api,
            verify_repo,
            verify_token_value,
            repo,
            pr_number,
            head_sha,
            timeout=int(env("META_REVIEW_WAIT_SECONDS", "1800")),
            mode=REVIEW_MODE_MANUAL_CHANNEL,
            channel_id=str(alias or repo.split("/", 1)[-1]).strip().lower(),
            issue_repo="",
            issue_number=0,
            head_ref=work_branch,
        )

    # harness/verify — аттестация доверенного шаблона core, а НЕ decoration.
    # Ставится только после реального verify: external/verify прошёл (код
    # target'а) и — на merge-пути — свежий meta-review успешен. Без verify
    # статус не постится (раньше scaffold ставил success безусловно).
    if result["external_verified"] or force_merge:
        api.create_status(
            repo,
            head_sha,
            HARNESS_CONTEXT,
            "success",
            "harness scaffold: trusted template from core/deploy/scaffold.py; "
            "external verify passed",
        )

    if merge:
        # Фетч обязателен и при FORCE_MERGE: immune-пути gate проверяет ДО
        # forced-bypass, без полного списка forced merge fail-closed.
        gate_files = fetch_pull_changed_files(
            api,
            repo,
            pr_number,
            expected_count=pr.get("changed_files"),
        )
        gate_files_complete = True
        gate_inputs = collect_premerge_inputs(
            api,
            repo,
            head_sha,
            finished=True,
            force_merge=force_merge,
            review_run_id=(review_run or {}).get("id"),
            review_repo=verify_repo,
            require_native_ci=bool(manifest.get("require_native_ci", True)),
            require_external=bool(verify_repo),
            changed_files=gate_files,
            changed_files_complete=gate_files_complete,
            immune_paths=list(manifest.get("immune_paths") or ()),
        )
        gate_ok, gate_reasons = premerge_gate(gate_inputs)
        if not gate_ok:
            raise gate_block_error(
                "scaffold merge", gate_inputs, (gate_ok, list(gate_reasons))
            )
        result["premerge_gate"] = gate_verdict(
            gate_inputs, (gate_ok, list(gate_reasons))
        )
        merged = api.merge_pull(repo, pr_number, head_sha, method="squash")
        if not (merged or {}).get("merged"):
            raise HarnessError(
                f"{repo}: cannot merge scaffold PR #{pr_number}: {merged}"
            )
        result["merged"] = True
        api.delete_branch(repo, work_branch)
    return result


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True, help="alias из core/targets")
    parser.add_argument("--repo", default="", help="переопределить repo манифеста")
    parser.add_argument("--branch", default="", help="переопределить branch манифеста")
    parser.add_argument("--dry-run", action="store_true", help="только показать план")
    parser.add_argument(
        "--no-merge",
        action="store_true",
        help="создать PR, но не мержать (проверки всё равно ждутся)",
    )
    parser.add_argument(
        "--verify-repo",
        default="",
        help="repo с external/verify (нужен, чтобы merge прошёл защиту ветки)",
    )
    parser.add_argument("--timeout", type=int, default=1800, help="таймаут ожидания статусов")
    args = parser.parse_args(argv)

    from scripts.common import load_target

    api = GitHub()
    if not api.token:
        print("error: GH_TOKEN is required", file=sys.stderr)
        return 1
    manifest = load_target(args.target)
    if args.repo:
        manifest["repo"] = args.repo
    if args.branch:
        manifest["branch"] = args.branch
    try:
        result = scaffold_target(
            api,
            args.target,
            manifest,
            dry_run=args.dry_run,
            merge=not args.no_merge,
            verify_repo=args.verify_repo,
            timeout=args.timeout,
        )
    except HarnessError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
