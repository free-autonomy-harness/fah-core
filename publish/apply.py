#!/usr/bin/env python3
"""publish/apply: чистый clone target на base SHA, применение патча, commit, push."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import HarnessError, env, git, git_env, read_json, run  # noqa: E402


def clone_target(repo: str, base_sha: str, dest: Path, token: str, *, depth: int = 1) -> Path:
    """Создать чистый clone target и перейти на base SHA."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    server = env("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    url = f"{server}/{repo}.git"
    run(["git", "clone", "--no-checkout", url, str(dest)], env=git_env(token), check=True, timeout=300)
    fetch = ["fetch"]
    if depth > 0:
        fetch.append(f"--depth={depth}")
    fetch.extend(["origin", base_sha])
    git(dest, *fetch, token=token, timeout=300)
    # FETCH_HEAD работает и для SHA, и для имени ветки.
    git(dest, "checkout", "--detach", "FETCH_HEAD", token=token, timeout=120)
    git(dest, "config", "user.name", "free-autonomy-harness-bot[bot]")
    git(dest, "config", "user.email", "361107743+free-autonomy-harness-bot[bot]@users.noreply.github.com")
    return dest


def apply_patch(repo_dir: Path, patch_path: Path, *, exclude: str = "") -> None:
    if not patch_path.exists() or patch_path.stat().st_size == 0:
        raise HarnessError("patch is missing or empty")
    args = ["apply", "--index", "--binary", "--whitespace=nowarn"]
    if exclude:
        args.append(f"--exclude={exclude}")
    proc = git(repo_dir, *args, str(patch_path), check=False)
    if proc.returncode != 0:
        raise HarnessError(f"patch does not apply: {proc.stderr[-4000:]}")


def has_staged_changes(repo_dir: Path) -> bool:
    return bool(git(repo_dir, "diff", "--cached", "--name-only").stdout.strip())


def take_state(repo_dir: Path) -> dict[str, Any] | None:
    """Взять harness-state.json из патча и убрать его из коммита/target.

    Симлинк отвергается fail-closed до чтения: патч агента мог подменить
    harness-state.json симлинком на файл вне target (например, секрет на
    раннере), и read_json прочитал бы его содержимое.
    """
    path = repo_dir / "harness-state.json"
    if path.is_symlink():
        raise HarnessError(
            "harness-state.json is a symlink; refusing to follow it"
        )
    if not path.exists():
        return None
    try:
        state = read_json(path)
    except (OSError, ValueError, RecursionError) as exc:
        # OSError: файл исчез/не читается между exists() и read;
        # ValueError: битый JSON или int > 4300 цифр; RecursionError: глубокая
        # вложенность. harness-state.json пишет агент: это доменная ошибка.
        raise HarnessError(f"invalid harness-state.json: {exc}") from exc
    if not isinstance(state, dict):
        raise HarnessError("harness-state.json must be an object")
    git(repo_dir, "rm", "-f", "--cached", "harness-state.json")
    path.unlink(missing_ok=True)
    return state


def commit_all(repo_dir: Path, message: str) -> str:
    git(repo_dir, "add", "-A")
    status = git(repo_dir, "status", "--porcelain")
    if not status.stdout.strip():
        raise HarnessError("nothing to commit after applying patch")
    git(repo_dir, "commit", "-m", message)
    return git(repo_dir, "rev-parse", "HEAD").stdout.strip()


def checkout_ref(repo_dir: Path, ref: str, token: str) -> str:
    """Подтянуть ref (SHA или ветку) в существующий clone и встать на него.

    Нужен финальной state_only-итерации: клон стоит на base_sha, а накопленный
    код живёт в PR head — финальный verify обязан гоняться именно на нём,
    а не вхолостую на пустой базе.
    """
    git(repo_dir, "fetch", "origin", ref, token=token, timeout=300)
    git(repo_dir, "checkout", "--detach", "FETCH_HEAD", token=token, timeout=120)
    return head_sha(repo_dir)


def head_sha(repo_dir: Path) -> str:
    return git(repo_dir, "rev-parse", "HEAD").stdout.strip()


# Ветки, которые нельзя переписывать автоматически ни при каких условиях.
PROTECTED_BRANCHES = frozenset({"main", "master", "trunk", "develop", "release"})


def force_allowed(branch: str) -> bool:
    """Переписывать историю можно только у рабочих веток харнеса.

    `harness/issue-<n>-continue` пересоздаётся при каждом publish, поэтому
    resume обязан уметь её обновить. Основные ветки (main/master/…) — нет,
    включая `harness/main` и прочие `harness/<protected>`: случайный force
    туда потерял бы чужие merge.

    Сравнение сегментов пути — case-insensitive: `MAIN`, `Main`, `Release`
    и т. п. тоже защищены.
    """
    name = branch.strip()
    if not name:
        return False
    # Ни один сегмент пути не может быть защищённым именем: закрывает
    # и `main`, и `harness/main` (а также `harness/x/release`).
    # Регистр не важен: `MAIN`, `Release`, `Harness/MAIN` — тоже защищены.
    if any(segment.lower() in PROTECTED_BRANCHES for segment in name.split("/")):
        return False
    return name.startswith("harness/")


def remote_branch_sha(repo_dir: Path, branch: str, token: str) -> str:
    """SHA удалённой ветки; пустая строка — ветки нет.

    Существование ref проверяется через `git ls-remote`: вывод
    машиночитаемый (SHA + ref) и не зависит от локализации git, в отличие
    от парсинга stderr. Ошибка (сеть/auth/битый origin) — НЕ «ветки нет»:
    бросаем HarnessError, чтобы resume не затирал удалённую работу из-за
    сбоя сети. Пустая строка возвращается только при явном missing ref.

    Возвращается SHA из фактического fetch (FETCH_HEAD), а не из
    ls-remote: между этими командами ветка могла уйти вперёд, и
    reconcile_with_remote обязан работать с объектом, который реально есть
    локально. Fetch идёт с check=True: если ref исчез между ls-remote и
    fetch, это явная ошибка, а не тихое «ветки нет».
    """
    proc = git(
        repo_dir,
        "ls-remote", "origin", f"refs/heads/{branch}",
        token=token, check=False, timeout=300,
    )
    if proc.returncode != 0:
        raise HarnessError(
            f"cannot ls-remote {branch!r} from origin: {(proc.stderr or '')[-4000:]}"
        )
    if not (proc.stdout or "").strip():
        return ""
    git(
        repo_dir,
        "fetch", "--no-tags", "origin", f"refs/heads/{branch}",
        token=token, check=True, timeout=300,
    )
    return git(repo_dir, "rev-parse", "FETCH_HEAD").stdout.strip()


def _is_ancestor(repo_dir: Path, ancestor: str, descendant: str) -> bool:
    proc = git(
        repo_dir, "merge-base", "--is-ancestor", ancestor, descendant, check=False
    )
    return proc.returncode == 0


def reconcile_with_remote(repo_dir: Path, branch: str, token: str) -> str:
    """Совместить локальный HEAD с удалённой веткой без потери чужой работы.

    Живой сценарий (#175): повторный publish `harness/issue-<n>-continue`
    стартует с base SHA, который был снят до прошлой попытки, а удалённая
    continue-ветка уже содержит коммит этой попытки. Обычный push падает
    `non-fast-forward`; прежний `--force` заменял удалённую ветку целиком.

    Правила (ничего не выбрасываем):
    1. удалённой ветки нет — делать нечего;
    2. удалённая уже в локальной истории — push пройдёт сам;
    3. локальный коммит уже в удалённой ветке — переходим на неё;
    4. деревья совпадают (тот же патч, другой timestamp) — берём удалённую;
    5. истории разошлись — rebase локального коммита на удалённую. Конфликт
       не разрешаем вслепую: abort и явная ошибка, чтобы не потерять работу.

    Возвращает фактический HEAD после совмещения.
    """
    remote = remote_branch_sha(repo_dir, branch, token)
    if not remote:
        return head_sha(repo_dir)
    local = head_sha(repo_dir)
    if remote == local or _is_ancestor(repo_dir, remote, local):
        return local
    if _is_ancestor(repo_dir, local, remote):
        # Наш коммит уже в удалённой ветке: она новее, продолжаем с неё.
        git(repo_dir, "reset", "--hard", remote, timeout=120)
        return remote
    if git(repo_dir, "diff", "--quiet", remote, local, check=False).returncode == 0:
        # Повторный publish того же патча: содержимое идентично, история —
        # нет. Оставляем удалённый коммит (его, возможно, уже проверили).
        git(repo_dir, "reset", "--hard", remote, timeout=120)
        return remote
    proc = git(repo_dir, "rebase", remote, check=False, timeout=300)
    if proc.returncode != 0:
        git(repo_dir, "rebase", "--abort", check=False, timeout=120)
        raise HarnessError(
            f"cannot resume {branch}: rebase onto remote failed "
            f"(conflict, ничего не потеряно, локальный clone удаляется):\n"
            f"{proc.stderr[-4000:]}"
        )
    return head_sha(repo_dir)


def push_branch(repo_dir: Path, branch: str, token: str, *, force: bool = False) -> str:
    """Опубликовать HEAD в ветку, безопасно продолжая существующую continue-ветку.

    `force=True` никогда не означает `git push --force`: force-push не
    выполняется ни при каких условиях. `force` управляет только начальной
    проверкой — при force=True ветка обязана быть harness/* (не
    main/master/…). На retry-цикл force не влияет: для harness/* при
    non-fast-forward идёт fetch + reconcile (см. ``reconcile_with_remote``)
    и повторный обычный push, в том числе при force=False; суммарно до 3
    попыток push. Возвращает фактический HEAD (после resume он может стать
    удалённым коммитом).
    """
    if force and not force_allowed(branch):
        raise HarnessError(
            f"refusing to force-push {branch!r}: безопасное переписывание "
            "разрешено только для веток harness/* (не для main/master)"
        )
    ref = f"HEAD:refs/heads/{branch}"
    last_error = ""
    for _attempt in range(3):
        proc = git(repo_dir, "push", "origin", ref, token=token, check=False, timeout=300)
        if proc.returncode == 0:
            return head_sha(repo_dir)
        last_error = proc.stderr[-4000:]
        if not force_allowed(branch) or _attempt == 2:
            break
        # Ветка ушла вперёд (повтор publish/прошлая попытка): совмещаем
        # истории и повторяем обычный push — без потери удалённых коммитов.
        reconcile_with_remote(repo_dir, branch, token)
    raise HarnessError(f"git push failed: {last_error}")


def changed_files(repo_dir: Path, base_sha: str) -> list[str]:
    proc = git(repo_dir, "diff", "--name-only", base_sha, "HEAD")
    return [line for line in proc.stdout.splitlines() if line]
