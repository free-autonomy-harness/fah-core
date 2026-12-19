"""push_branch resume-flow: повторный publish continue-ветки не теряет работу.

Живой инцидент #175: `publish/apply.py:push_branch` падал
`git push rejected non-fast-forward` на `harness/issue-175-continue`, потому
что удалённая ветка уже содержала коммит прошлой попытки (base SHA снят
раньше). Фикстуры гоняют настоящий git: bare-origin + два клона, как в
publish (клон на base SHA -> commit -> push).
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publish import apply as publish_apply  # noqa: E402
from publish.apply import (  # noqa: E402
    force_allowed,
    head_sha,
    push_branch,
    reconcile_with_remote,
    remote_branch_sha,
)
from publish.pr import resolve_authoritative_head  # noqa: E402
from scripts.common import HarnessError  # noqa: E402

BRANCH = "harness/issue-175-continue"


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        text=True,
        capture_output=True,
        check=check,
    )


def clone(origin: Path, dest: Path) -> Path:
    subprocess.run(
        ["git", "clone", "-q", str(origin), str(dest)],
        text=True,
        capture_output=True,
        check=True,
    )
    git(dest, "config", "user.name", "test")
    git(dest, "config", "user.email", "test@local")
    return dest


class PushBranchResumeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.origin = self.root / "origin.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", str(self.origin)],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(self.origin), "symbolic-ref", "HEAD", "refs/heads/main"],
            check=True,
            capture_output=True,
        )
        seed = self.root / "seed"
        seed.mkdir()
        git(seed, "init", "-q")
        git(seed, "config", "user.name", "test")
        git(seed, "config", "user.email", "test@local")
        (seed / "README.md").write_text("base\n", encoding="utf-8")
        (seed / "keep.txt").write_text("keep\n", encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "base")
        git(seed, "push", "-q", str(self.origin), "HEAD:refs/heads/main")
        self.base_sha = git(seed, "rev-parse", "HEAD").stdout.strip()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def commit(self, repo: Path, files: dict[str, str], message: str) -> str:
        for name, content in files.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", message)
        return git(repo, "rev-parse", "HEAD").stdout.strip()

    def remote_sha(self, branch: str = BRANCH) -> str:
        proc = git(
            self.origin, "rev-parse", "--verify", f"refs/heads/{branch}", check=False
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""

    def remote_file(self, branch: str, name: str) -> str:
        return git(self.origin, "show", f"refs/heads/{branch}:{name}").stdout

    def remote_log(self, branch: str = BRANCH) -> list[str]:
        out = git(self.origin, "log", "--format=%s", f"refs/heads/{branch}").stdout
        return [line for line in out.splitlines() if line]

    def test_force_allowed_only_for_harness_branches(self) -> None:
        self.assertTrue(force_allowed(BRANCH))
        self.assertTrue(force_allowed("harness/revert-abc"))
        for name in (
            "main", "master", "develop", "trunk", "release", "", "features/x",
            "harness/main", "harness/master", "harness/trunk",
            "harness/develop", "harness/release", "harness/x/main",
        ):
            self.assertFalse(force_allowed(name), name)

    def test_force_allowed_case_insensitive(self) -> None:
        """Сравнение сегментов пути — case-insensitive: MAIN/Release/MAIN тоже защищены."""
        self.assertFalse(force_allowed("MAIN"))
        self.assertFalse(force_allowed("Main"))
        self.assertFalse(force_allowed("Release"))
        self.assertFalse(force_allowed("RELEASE"))
        self.assertFalse(force_allowed("harness/MAIN"))
        self.assertFalse(force_allowed("harness/Main"))
        self.assertFalse(force_allowed("HARNESS/main"))
        self.assertFalse(force_allowed("Harness/Issue-175-Continue"))
        # harness/* с не-защищённым именем в любом регистре — разрешено.
        self.assertTrue(force_allowed("harness/issue-175-continue"))
        self.assertTrue(force_allowed("harness/ISSUE-175-CONTINUE"))

    def test_plain_push_returns_head_sha(self) -> None:
        work = clone(self.origin, self.root / "a")
        sha = self.commit(work, {"README.md": "v1\n"}, "harness: first")
        returned = push_branch(work, BRANCH, "")
        self.assertEqual(returned, sha)
        self.assertEqual(self.remote_sha(), sha)

    def test_reuse_push_return_and_pr_head_share_one_authoritative_sha(self) -> None:
        work = clone(self.origin, self.root / "resume-exact")
        pushed = self.commit(work, {"README.md": "resume\n"}, "harness: resume")
        returned = push_branch(work, BRANCH, "", force=True)
        self.assertEqual(returned, pushed)
        api = mock.Mock()
        api.get_pull.return_value = {
            "number": 175,
            "state": "open",
            "head": {"sha": returned, "ref": BRANCH},
        }

        def remote_tip(_api, _repo, _branch):
            proc = subprocess.run(
                ["git", "ls-remote", str(self.origin), f"refs/heads/{BRANCH}"],
                text=True,
                capture_output=True,
                check=True,
            )
            return proc.stdout.split()[0]

        head, fresh, classification = resolve_authoritative_head(
            api,
            "o/target",
            {"number": 175},
            pushed_sha=returned,
            branch=BRANCH,
            timeout=1,
            poll=0,
            ls_remote=remote_tip,
        )
        self.assertEqual(head, returned)
        self.assertEqual(fresh["head"]["sha"], returned)
        self.assertEqual(classification, "exact")
        self.assertEqual(head, self.remote_sha())

    def test_republish_same_tree_adopts_remote_commit(self) -> None:
        """Повтор publish того же патча: деревья равны, push не падает."""
        first = clone(self.origin, self.root / "first")
        remote_commit = self.commit(first, {"README.md": "v1\n"}, "harness: attempt 1")
        push_branch(first, BRANCH, "")

        # Новая попытка стартует с base SHA, снятого ДО первого push.
        retry = clone(self.origin, self.root / "retry")
        self.assertEqual(head_sha(retry), self.base_sha)
        local_commit = self.commit(
            retry, {"README.md": "v1\n"}, "harness: attempt 1 (retry)"
        )
        self.assertNotEqual(local_commit, remote_commit)

        returned = push_branch(retry, BRANCH, "")  # без force: resume сам
        self.assertEqual(returned, remote_commit)
        self.assertEqual(self.remote_sha(), remote_commit)
        self.assertEqual(self.remote_log(), ["harness: attempt 1", "base"])
        self.assertEqual(self.remote_file(BRANCH, "README.md"), "v1\n")

    def test_diverged_histories_rebase_preserves_remote_work(self) -> None:
        """Удалённая ветка ушла вперёд другим файлом — сохраняем оба коммита."""
        first = clone(self.origin, self.root / "first")
        remote_commit = self.commit(first, {"a.txt": "remote\n"}, "harness: step 1")
        push_branch(first, BRANCH, "")

        retry = clone(self.origin, self.root / "retry")
        local_commit = self.commit(retry, {"b.txt": "local\n"}, "harness: step 2")
        returned = push_branch(retry, BRANCH, "")

        self.assertNotEqual(returned, local_commit)
        self.assertEqual(self.remote_sha(), returned)
        self.assertEqual(
            git(self.origin, "rev-parse", f"{returned}^").stdout.strip(), remote_commit
        )
        self.assertEqual(self.remote_file(BRANCH, "a.txt"), "remote\n")
        self.assertEqual(self.remote_file(BRANCH, "b.txt"), "local\n")
        self.assertEqual(self.remote_log(), ["harness: step 2", "harness: step 1", "base"])

    def test_conflict_is_reported_without_touching_remote(self) -> None:
        first = clone(self.origin, self.root / "first")
        remote_commit = self.commit(first, {"README.md": "remote\n"}, "harness: step 1")
        push_branch(first, BRANCH, "")

        retry = clone(self.origin, self.root / "retry")
        self.commit(retry, {"README.md": "local\n"}, "harness: step 2")
        with self.assertRaises(HarnessError) as ctx:
            push_branch(retry, BRANCH, "")
        self.assertIn("cannot resume", str(ctx.exception))
        self.assertEqual(self.remote_sha(), remote_commit)
        self.assertEqual(self.remote_file(BRANCH, "README.md"), "remote\n")
        # rebase не оставлен в незавершённом состоянии.
        self.assertFalse((retry / ".git" / "rebase-merge").exists())
        self.assertFalse((retry / ".git" / "rebase-apply").exists())

    def test_force_refused_for_protected_branch(self) -> None:
        work = clone(self.origin, self.root / "a")
        self.commit(work, {"README.md": "v1\n"}, "harness: change")
        with self.assertRaises(HarnessError) as ctx:
            push_branch(work, "main", "", force=True)
        self.assertIn("refusing to force-push", str(ctx.exception))
        self.assertEqual(self.remote_sha("main"), self.base_sha)

    def test_force_on_continue_branch_keeps_foreign_commit(self) -> None:
        """Раньше force=True затирал удалённую ветку; теперь работа сохраняется."""
        first = clone(self.origin, self.root / "first")
        remote_commit = self.commit(first, {"a.txt": "remote\n"}, "harness: step 1")
        push_branch(first, BRANCH, "")

        retry = clone(self.origin, self.root / "retry")
        self.commit(retry, {"b.txt": "local\n"}, "harness: step 2")
        returned = push_branch(retry, BRANCH, "", force=True)
        self.assertIn(remote_commit, git(
            retry, "rev-list", returned
        ).stdout.split())
        self.assertEqual(self.remote_file(BRANCH, "a.txt"), "remote\n")
        self.assertEqual(self.remote_file(BRANCH, "b.txt"), "local\n")
        self.assertIn(remote_commit, self.remote_log_commits())


    def test_remote_branch_sha_missing_ref_returns_empty(self) -> None:
        work = clone(self.origin, self.root / "a")
        self.assertEqual(remote_branch_sha(work, "harness/no-such-branch", ""), "")

    def test_remote_branch_sha_ls_remote_error_raises(self) -> None:
        """Сбой ls-remote (битый origin) — НЕ «ветки нет»: явная ошибка."""
        work = clone(self.origin, self.root / "a")
        git(work, "remote", "set-url", "origin", str(self.root / "no-such-repo.git"))
        with self.assertRaises(HarnessError):
            remote_branch_sha(work, BRANCH, "")

    def test_remote_branch_sha_fetch_error_raises(self) -> None:
        """ls-remote видит ref, fetch падает (check=True) — явная ошибка.

        Битая ссылка в bare-origin: ls-remote её рекламирует, а fetch не
        может получить объект. Ошибка обязана дойти до вызывающего, а не
        превратиться в пустую строку «ветки нет».
        """
        # Сначала рабочий clone: некоторые git (CI) не клонируют origin с
        # битой ссылкой, а для теста важен только сбой fetch.
        work = clone(self.origin, self.root / "a")
        broken = self.origin / "refs" / "heads" / BRANCH
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("1" * 40 + "\n", encoding="utf-8")
        with self.assertRaises(HarnessError):
            remote_branch_sha(work, BRANCH, "")

    def test_remote_branch_sha_returns_fetched_sha_not_ls_remote(self) -> None:
        """Гонка: ls-remote отдал устаревший SHA — возвращаем SHA из fetch."""
        first = clone(self.origin, self.root / "first")
        remote_commit = self.commit(first, {"README.md": "v1\n"}, "harness: step 1")
        push_branch(first, BRANCH, "")

        work = clone(self.origin, self.root / "a")
        stale = "0" * 40
        real_git = publish_apply.git

        def stale_ls_remote(repo_dir, *args, **kwargs):
            if args and args[0] == "ls-remote":
                return subprocess.CompletedProcess(
                    args, 0, f"{stale}\trefs/heads/{BRANCH}\n", ""
                )
            return real_git(repo_dir, *args, **kwargs)

        with mock.patch.object(publish_apply, "git", side_effect=stale_ls_remote):
            returned = remote_branch_sha(work, BRANCH, "")
        self.assertEqual(returned, remote_commit)
        self.assertNotEqual(returned, stale)

    def test_push_retries_up_to_three_attempts(self) -> None:
        """push падает twice, reconcile чинит историю — успех с 3-й попытки."""
        work = clone(self.origin, self.root / "a")
        sha = self.commit(work, {"README.md": "v1\n"}, "harness: change")
        real_git = publish_apply.git
        pushes = {"count": 0}

        def flaky_git(repo_dir, *args, **kwargs):
            if args and args[0] == "push":
                pushes["count"] += 1
                if pushes["count"] < 3:
                    return subprocess.CompletedProcess(
                        args, 1, "", "remote: non-fast-forward"
                    )
            return real_git(repo_dir, *args, **kwargs)

        with mock.patch.object(publish_apply, "git", side_effect=flaky_git), \
                mock.patch.object(
                    publish_apply, "reconcile_with_remote", return_value=sha
                ) as reconcile:
            returned = push_branch(work, BRANCH, "")
        self.assertEqual(returned, sha)
        self.assertEqual(pushes["count"], 3)
        self.assertEqual(reconcile.call_count, 2)

    def test_push_gives_up_after_three_attempts(self) -> None:
        work = clone(self.origin, self.root / "a")
        self.commit(work, {"README.md": "v1\n"}, "harness: change")
        pushes = {"count": 0}

        def failing_git(repo_dir, *args, **kwargs):
            if args and args[0] == "push":
                pushes["count"] += 1
                return subprocess.CompletedProcess(
                    args, 1, "", "remote: non-fast-forward"
                )
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch.object(publish_apply, "git", side_effect=failing_git), \
                mock.patch.object(
                    publish_apply, "reconcile_with_remote", return_value="sha"
                ) as reconcile:
            with self.assertRaises(HarnessError) as ctx:
                push_branch(work, BRANCH, "")
        self.assertIn("git push failed", str(ctx.exception))
        self.assertEqual(pushes["count"], 3)
        self.assertEqual(reconcile.call_count, 2)

    def remote_log_commits(self, branch: str = BRANCH) -> list[str]:
        out = git(self.origin, "rev-list", f"refs/heads/{branch}").stdout
        return [line for line in out.splitlines() if line]

    def test_reconcile_without_remote_branch_is_noop(self) -> None:
        work = clone(self.origin, self.root / "a")
        sha = self.commit(work, {"README.md": "v1\n"}, "harness: change")
        self.assertEqual(reconcile_with_remote(work, BRANCH, ""), sha)
        self.assertEqual(self.remote_sha(), "")
