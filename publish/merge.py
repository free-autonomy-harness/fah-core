#!/usr/bin/env python3
"""publish/merge: squash merge, обновление base и post-merge verify."""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publish.apply import clone_target  # noqa: E402
from publish.pr import (  # noqa: E402
    HeadSyncError,
    MergeConflictError,
    assert_pr_head,
    ensure_up_to_date_branch,
    git_ls_remote,
    resolve_authoritative_head,
)
from scripts.common import GitHub, GitHubError, HarnessError, git  # noqa: E402
from verify.run import verify  # noqa: E402

# JSON-файлы, которые генерируются автоматикой target'а и которые можно
# пересобрать из main + дельты PR вместо ручного разрешения конфликта
# (data/news.json, data/tg_state.json и подобные).
REGENERABLE_JSON_PREFIXES: tuple[str, ...] = ("data/",)
# Глубина истории для локального rebase: shallow clone publish не содержит
# merge-base, а тянуть всю историю target'а незачем.
REBASE_FETCH_DEPTH = 200
# Сколько раз пробуем merge, обновляя base между попытками.
MERGE_ATTEMPTS = 3

_MISSING = object()


def ensure_base_updated(
    api: GitHub,
    repo: str,
    pr: dict[str, Any],
    *,
    head: str,
    branch: str | None = None,
    base: str | None = None,
    repo_dir: Path | None = None,
    token: str = "",
    force: bool = False,
    timeout: int = 120,
    poll: int = 5,
) -> tuple[str, dict[str, Any]]:
    """Обновить ветку PR из base; при конфликте попробовать локальный rebase.

    Сначала штатный GitHub update-branch (merge-upstream). Если GitHub
    отвечает 422 «конфликт», а под рукой есть clone target'а, переписываем
    только ветку PR: rebase на актуальный base + регенерация конфликтных
    генерируемых JSON. Base-ветка (main) не переписывается никогда.
    """
    number = int(pr["number"])
    # With a publish checkout every push/rebase/update result is verified
    # against direct remote git before checks can be redispatched.
    ls_remote = git_ls_remote if repo_dir else None
    try:
        return ensure_up_to_date_branch(
            api,
            repo,
            pr,
            head=head,
            timeout=timeout,
            poll=poll,
            force=force,
            branch=branch or "",
            ls_remote=ls_remote,
        )
    except MergeConflictError as exc:
        if not (repo_dir and branch and base):
            raise
        new_head = rebase_pr_branch(Path(repo_dir), branch, base, token)
        if not new_head:
            raise MergeConflictError(
                f"{exc} Локальный rebase на {base} тоже не разрешил конфликт; "
                "PR оставлен открытым для оператора.",
                head=head,
            ) from exc
        fresh = api.get_pull(repo, number) or pr
        if ls_remote is not None and branch:
            new_head, fresh, _ = resolve_authoritative_head(
                api,
                repo,
                fresh,
                pushed_sha=new_head,
                branch=branch,
                timeout=timeout,
                poll=poll,
                ls_remote=ls_remote,
            )
        print(f"[merge] PR #{number} locally rebased onto {base}: {new_head[:12]}",
              file=sys.stderr)
        return new_head, fresh


def is_regenerable_json(
    path: str, prefixes: tuple[str, ...] = REGENERABLE_JSON_PREFIXES
) -> bool:
    normalized = str(path).replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.endswith(".json") and any(
        normalized.startswith(prefix) for prefix in prefixes
    )


def _json_identity_key(items: list[Any]) -> str | None:
    for key in ("id", "key", "slug", "name"):
        if not (items and all(isinstance(item, dict) and key in item for item in items)):
            continue
        try:
            # identity должна быть hashable: list/dict в id уронили бы
            # _merge_json_lists в TypeError вместо конфликта.
            {item[key] for item in items}
        except TypeError:
            continue
        return key
    return None


def _merge_json_lists(
    base: list[Any], main: list[Any], pr: list[Any], key: str
) -> tuple[list[Any], list[str]]:
    try:
        base_by = {item.get(key): item for item in base if isinstance(item, dict)}
        main_by = {item.get(key): item for item in main if isinstance(item, dict)}
        pr_by = {item.get(key): item for item in pr if isinstance(item, dict)}
    except TypeError:
        # Нехешируемая identity (list/dict) — это конфликт, а не падение:
        # вызывающий код обязан оставить PR оператору.
        return pr, [f"unhashable identity {key!r} in list"]
    order: list[Any] = []
    for item in main + pr:
        if isinstance(item, dict) and item.get(key) not in order:
            order.append(item.get(key))
    merged: list[Any] = []
    conflicts: list[str] = []
    for identity in order:
        value, errors = merge_json_three_way(
            base_by.get(identity, _MISSING),
            main_by.get(identity, _MISSING),
            pr_by.get(identity, _MISSING),
        )
        conflicts.extend(errors)
        if value is not _MISSING:
            merged.append(value)
    return merged, conflicts


def merge_json_three_way(
    base: Any, main: Any, pr: Any
) -> tuple[Any, list[str]]:
    """Трёхсторонний merge JSON: main + дельта PR относительно base.

    Возвращает (значение, конфликты). Пустой список конфликтов означает,
    что файл можно безопасно перегенерировать. При конфликте возвращается
    версия PR (для диагностики), но вызывающий код обязан её не применять.
    """
    if main == pr:
        return main, []
    if main == base:
        return pr, []
    if pr == base:
        return main, []
    if isinstance(base, dict) and isinstance(main, dict) and isinstance(pr, dict):
        merged: dict[str, Any] = {}
        conflicts: list[str] = []
        for key in sorted(set(base) | set(main) | set(pr)):
            value, errors = merge_json_three_way(
                base.get(key, _MISSING),
                main.get(key, _MISSING),
                pr.get(key, _MISSING),
            )
            conflicts.extend(f"{key}: {error}" for error in errors)
            if value is not _MISSING:
                merged[key] = value
        return merged, conflicts
    if isinstance(base, list) and isinstance(main, list) and isinstance(pr, list):
        key = _json_identity_key(base + main + pr)
        if key:
            return _merge_json_lists(base, main, pr, key)
        return pr, ["list changed on both sides"]
    return pr, ["both sides changed the same value"]


def _show_blob(repo_dir: Path, rev: str, path: str) -> str | None:
    proc = git(repo_dir, "show", f"{rev}:{path}", check=False)
    return proc.stdout if proc.returncode == 0 else None


def _rev(repo_dir: Path, ref: str) -> str:
    proc = git(repo_dir, "rev-parse", ref, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def resolve_generated_conflicts(
    repo_dir: Path,
    merge_base: str,
    base_head: str,
    pr_head: str,
    prefixes: tuple[str, ...] = REGENERABLE_JSON_PREFIXES,
) -> bool:
    """Разрешить конфликты rebase только для генерируемых JSON.

    Для каждого conflicted-файла берём три версии (merge-base, актуальный
    base, PR) и собираем main + дельту PR. Любой неразрешимый файл или
    оставшийся конфликт → False (rebase будет отменён).
    """
    proc = git(repo_dir, "diff", "--name-only", "--diff-filter=U", check=False)
    conflicted = [line for line in proc.stdout.splitlines() if line.strip()]
    if not conflicted:
        return False
    for path in conflicted:
        if not is_regenerable_json(path, prefixes):
            return False
        base_text = _show_blob(repo_dir, merge_base, path)
        main_text = _show_blob(repo_dir, base_head, path)
        pr_text = _show_blob(repo_dir, pr_head, path)
        if main_text is None:
            return False
        try:
            base_value = json.loads(base_text) if base_text is not None else _MISSING
            main_value = json.loads(main_text)
            pr_value = json.loads(pr_text) if pr_text is not None else _MISSING
        except (json.JSONDecodeError, TypeError):
            return False
        merged, conflicts = merge_json_three_way(base_value, main_value, pr_value)
        if conflicts or merged is _MISSING:
            return False
        target = repo_dir / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        git(repo_dir, "add", "--", path, check=False)
    remaining = git(
        repo_dir, "diff", "--name-only", "--diff-filter=U", check=False
    ).stdout.strip()
    return not remaining


def rebase_pr_branch(
    repo_dir: Path,
    branch: str,
    base: str,
    token: str = "",
    *,
    regenerable_prefixes: tuple[str, ...] = REGENERABLE_JSON_PREFIXES,
    depth: int = REBASE_FETCH_DEPTH,
    timeout: int = 300,
) -> str | None:
    """Переписать только ветку PR: rebase на актуальный base.

    Возвращает новый head SHA после push или None, если конфликт не удалось
    разрешить. Ветка base (main/master/…) не пушится и не переписывается;
    force-with-lease ограничен harness-веткой PR.
    """
    repo_dir = Path(repo_dir)
    if not branch.startswith("harness/") or branch == base:
        return None
    fetch = git(
        repo_dir, "fetch", "--no-tags", f"--depth={depth}", "origin",
        f"+refs/heads/{base}:refs/remotes/origin/{base}",
        f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
        token=token or None, check=False, timeout=timeout,
    )
    if fetch.returncode != 0:
        print(f"[merge] cannot fetch {base}/{branch} for rebase: {fetch.stderr[-600:]}",
              file=sys.stderr)
        return None
    base_head = _rev(repo_dir, f"refs/remotes/origin/{base}")
    pr_head = _rev(repo_dir, f"refs/remotes/origin/{branch}")
    if not base_head or not pr_head:
        return None
    merge_base_proc = git(repo_dir, "merge-base", base_head, pr_head, check=False)
    merge_base = (
        merge_base_proc.stdout.strip() if merge_base_proc.returncode == 0 else ""
    )
    if not merge_base:
        # Shallow-клон не дотянулся до общего предка: один раз углубляем.
        git(repo_dir, "fetch", "--deepen", str(depth), "origin",
            token=token or None, check=False, timeout=timeout)
        proc = git(repo_dir, "merge-base", base_head, pr_head, check=False)
        merge_base = proc.stdout.strip() if proc.returncode == 0 else ""
    if not merge_base:
        return None
    if merge_base == base_head:
        return pr_head  # PR уже стоит на актуальном base
    original = _rev(repo_dir, "HEAD")
    temp_branch = "_publish_merge_rebase"
    git(repo_dir, "checkout", "-B", temp_branch, pr_head, check=False)
    try:
        rebase = git(
            repo_dir, "-c", "core.editor=true", "rebase", base_head,
            check=False, timeout=timeout,
        )
        # Продолжаем rebase, пока конфликтуют только генерируемые JSON.
        # Пустые после разрешения коммиты (main уже содержал ту же новость)
        # пропускаем: иначе rebase навсегда встанет на «nothing to commit».
        for _ in range(10):
            if rebase.returncode == 0:
                break
            unmerged = git(
                repo_dir, "diff", "--name-only", "--diff-filter=U", check=False
            ).stdout.strip()
            if unmerged:
                if not resolve_generated_conflicts(
                    repo_dir, merge_base, base_head, pr_head, regenerable_prefixes
                ):
                    return None
                rebase = git(
                    repo_dir, "-c", "core.editor=true", "rebase", "--continue",
                    check=False, timeout=timeout,
                )
                continue
            output = (rebase.stdout + rebase.stderr).lower()
            if "nothing to commit" in output or "now empty" in output:
                rebase = git(
                    repo_dir, "-c", "core.editor=true", "rebase", "--skip",
                    check=False, timeout=timeout,
                )
                continue
            return None
        if rebase.returncode != 0:
            return None
        new_head = _rev(repo_dir, "HEAD")
        if not new_head:
            return None
        push = git(
            repo_dir, "push", "origin", f"HEAD:refs/heads/{branch}",
            f"--force-with-lease=refs/heads/{branch}:{pr_head}",
            token=token or None, check=False, timeout=timeout,
        )
        if push.returncode != 0:
            print(f"[merge] cannot push rebased {branch}: {push.stderr[-600:]}",
                  file=sys.stderr)
            return None
        return new_head
    finally:
        git(repo_dir, "rebase", "--abort", check=False)
        if original:
            git(repo_dir, "checkout", "--detach", original, check=False)


def _merged_pull(api: GitHub, repo: str, number: int) -> dict[str, Any] | None:
    """PR уже смержен (в т.ч. параллельным прогоном)? Вернуть merge-результат.

    GitHub отвечает 405/409 и на уже смерженный PR, а update-branch для него
    может вернуть 422-конфликт. Без этой проверки publish записал бы
    harness:failed на успешно смерженную задачу.
    """
    try:
        current = api.get_pull(repo, number) or {}
    except HarnessError as exc:
        # Перечитать PR не удалось (транзиентная ошибка API): не превращаем
        # это в harness:failed — пусть решает retry-цикл merge.
        print(f"[merge] cannot re-read PR #{number}: {exc}", file=sys.stderr)
        return None
    merge_sha = str(current.get("merge_commit_sha") or "")
    state = str(current.get("state") or "").lower()
    if merge_sha and (current.get("merged") or state == "closed"):
        return {
            "merged": True,
            "sha": merge_sha,
            "already_merged": True,
            "head": str((current.get("head") or {}).get("sha") or ""),
            "message": "Pull Request already merged",
        }
    return None
# merge API отказывает по-разному: 405 = политика/чеки, 409 = head уехал или
# конфликт. Вызывающий (publish) по status решает, делать ли retry-цикл.
MERGE_RETRY_STATUSES = frozenset({405, 409})
# Остальные 4xx не ретраятся: повтор не изменит ответ.
MERGE_FATAL_STATUSES = frozenset({400, 401, 403, 404, 422})


class MergeError(MergeConflictError):
    """merge отклонён; ``status``/``reason`` нужны для retry-решения.

    Наследуется от MergeConflictError: вызывающий код (publish), который
    ловит конфликт merge, обязан одинаково видеть оба класса.
    """

    def __init__(
        self, message: str, *, status: int | None = None, reason: str = "", head: str = ""
    ) -> None:
        self.status = status
        self.reason = reason
        super().__init__(message, head=head)


def merge_rejection_reason(status: int, body: str) -> str:
    """Человеческая причина отказа merge API (405 и 409 различаются)."""
    text = (body or "").lower()
    if status == 409:
        if "head branch was modified" in text or "head branch is out of date" in text:
            return "head branch was modified; re-check the new head"
        if "merge conflict" in text:
            return "merge conflict with base"
        return "conflict: head branch changed or does not merge"
    if status == 405:
        if "not mergeable" in text:
            return "pull request is not mergeable (conflicts or incomplete checks)"
        if "required status check" in text or "status check" in text:
            return "required status checks are not satisfied"
        if "review" in text:
            return "required review is missing"
        if "protected branch" in text or "policy" in text:
            return "protected branch policy blocks merge"
        return "merge is not allowed"
    return "merge rejected"


def merge_pr(
    api: GitHub,
    repo: str,
    number: int,
    sha: str,
    *,
    title: str | None = None,
    message: str | None = None,
    retries: int = MERGE_ATTEMPTS,
    branch: str | None = None,
    base: str | None = None,
    repo_dir: Path | None = None,
    token: str = "",
    wait_checks: Callable[[str], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Squash merge с обновлением base между попытками.

    Инвариант: checks и merge всегда относятся к одному HEAD. Если
    update-branch или локальный rebase сдвинул head уже после
    ``wait_for_checks``, перед merge заново вызывается ``wait_checks(new_head)``
    (callback также переопубликовывает статусы на новый SHA). Без callback'а
    merge изменившегося head запрещён.

    Merge 405/409 (base ушёл вперёд / конфликт / PR уже смержен) → обновляем
    base и повторяем. На 405/409 PR перечитывается: если он уже merged/closed
    с merge_commit_sha, возвращается успех, а не MergeConflictError. PR при
    конфликте не закрывается.
    """
    last_error: Exception | None = None
    head = sha
    pr: dict[str, Any] = {"number": number, "head": {"sha": sha}}
    for attempt in range(1, retries + 1):
        before = head
        try:
            head, pr = ensure_base_updated(
                api, repo, pr,
                head=head, branch=branch, base=base, repo_dir=repo_dir,
                token=token, force=attempt > 1,
            )
        except MergeConflictError:
            merged = _merged_pull(api, repo, number)
            if merged:
                return merged
            raise
        if head != before:
            # Head сдвинулся после первичных checks: merge разрешён только
            # после повторной проверки нового HEAD.
            if wait_checks is None:
                raise HarnessError(
                    f"PR #{number}: head changed {before[:12]} → {head[:12]} "
                    "after base update, but no checks callback is wired; "
                    "refusing to merge an unverified head."
                )
            ok, reason = wait_checks(head)
            if not ok:
                raise HarnessError(
                    f"PR #{number}: checks failed on updated head "
                    f"{head[:12]}: {reason}"
                )
        try:
            if branch:
                # The merge API expected_head_sha is necessary but not
                # sufficient: re-read the PR immediately before the write so a
                # late concurrent advance cannot reuse earlier review evidence.
                try:
                    assert_pr_head(api, repo, number, head, branch=branch)
                except HeadSyncError as exc:
                    # A PR closed under us is usually a concurrent run that
                    # already merged it.  That is a success, not a transient
                    # head-sync pause: ask for the merge result before
                    # propagating pr_closed to the caller.
                    if exc.classification != "pr_closed":
                        raise
                    merged = _merged_pull(api, repo, number)
                    if merged:
                        return merged
                    raise
            result = api.merge_pull(
                repo, number, head, method="squash", title=title, message=message
            )
            if result.get("merged"):
                return {**result, "head": head}
            detail = str(result.get("message") or result)
            last_error = MergeError(f"merge not completed: {detail}", head=head)
        except GitHubError as exc:
            reason = merge_rejection_reason(exc.status, exc.body)
            if exc.status in MERGE_RETRY_STATUSES:
                # 405/409: base ушёл вперёд, конфликт или PR уже смержен.
                # Повторяем цикл с update-branch/перечитыванием PR.
                merged = _merged_pull(api, repo, number)
                if merged:
                    return merged
                last_error = MergeError(
                    f"merge rejected (HTTP {exc.status}): {reason}",
                    status=exc.status, reason=reason, head=head,
                )
            elif exc.status in MERGE_FATAL_STATUSES:
                # Остальные 4xx не ретраятся: повтор не изменит ответ.
                raise MergeError(
                    f"merge failed (HTTP {exc.status}): {reason}",
                    status=exc.status, reason=reason, head=head,
                ) from exc
            else:
                last_error = exc
        if attempt < retries:
            time.sleep(min(5 * attempt, 15))
    raise MergeError(
        f"PR #{number}: merge не удался после {retries} попыток: {last_error}. "
        "PR оставлен открытым для оператора.",
        status=getattr(last_error, "status", None),
        reason=getattr(last_error, "reason", ""),
        head=head,
    )


def wait_for_ref(
    api: GitHub,
    repo: str,
    ref: str,
    sha: str,
    *,
    timeout: int = 120,
    poll: int = 5,
) -> bool:
    """Дождаться, пока ветка действительно укажет на замерженный коммит."""
    deadline = time.monotonic() + timeout
    quoted = urllib.parse.quote(ref, safe="")
    while time.monotonic() < deadline:
        try:
            data = api.get(f"/repos/{repo}/git/ref/heads/{quoted}") or {}
            if str(data.get("object", {}).get("sha") or "") == sha:
                return True
        except GitHubError:
            pass
        time.sleep(poll)
    return False


def verify_ref(
    repo: str,
    ref: str,
    manifest: dict[str, Any],
    token: str,
) -> dict[str, Any]:
    workdir = Path(tempfile.mkdtemp(prefix="fah-verify-"))
    target = workdir / "target"
    try:
        clone_target(repo, ref, target, token)
        return verify(target, manifest)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def post_merge_verify(
    repo: str,
    branch: str,
    manifest: dict[str, Any],
    token: str,
) -> dict[str, Any]:
    return verify_ref(repo, branch, manifest, token)
