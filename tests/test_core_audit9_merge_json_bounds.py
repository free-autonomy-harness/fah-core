"""core audit9: границы JSON/Unicode в publish/merge (huge-int, non-UTF-8).

``json.loads`` на int длиннее 4300 цифр бросает ValueError (не
JSONDecodeError), а ``git show`` в common.git декодирует stdout как UTF-8 и
бросает UnicodeDecodeError на не-UTF-8 blob. Раньше это вылетало из
can_discard_pr_news_snapshot и rebase_pr_branch трейсбеком мимо fail-closed
отказа (merge падал вместо "PR оставлен оператору").
"""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publish.merge import (  # noqa: E402
    _apply_main_owned_news_after_rebase,
    can_discard_pr_news_snapshot,
    rebase_pr_branch,
)
from scripts.common import git  # noqa: E402

_OK_NEWS = b'{"updated_at": "t0", "sources": [], "items": [{"id": 1}]}\n'
_MAIN_NEWS = b'{"updated_at": "t2", "sources": [], "items": [{"id": 1}]}\n'
_HUGE_INT_NEWS = (
    b'{"updated_at": "t1", "sources": [], '
    b'"items": [{"id": ' + b"9" * 5000 + b"}]}\n"
)
_BAD_UTF8_NEWS = (
    b'{"updated_at": "t1", "sources": [], '
    b'"items": [{"id": 1, "title": "\xff\xfe"}]}\n'
)


class NewsSnapshotJsonBoundsTest(unittest.TestCase):
    def test_huge_int_text_is_refused_not_raised(self) -> None:
        huge = '{"n": ' + "9" * 5000 + "}"
        self.assertFalse(can_discard_pr_news_snapshot("{}", "{}", huge))
        self.assertFalse(can_discard_pr_news_snapshot(huge, "{}", "{}"))
        self.assertFalse(can_discard_pr_news_snapshot("{}", huge, "{}"))

    def test_huge_int_bytes_is_refused_not_raised(self) -> None:
        huge = ('{"n": ' + "9" * 5000 + "}").encode()
        self.assertFalse(can_discard_pr_news_snapshot("{}", "{}", huge))

    def test_invalid_utf8_bytes_is_refused_not_raised(self) -> None:
        self.assertFalse(
            can_discard_pr_news_snapshot("{}", "{}", b'{"t": "\xff"}')
        )

    def test_valid_snapshot_still_works(self) -> None:
        self.assertTrue(
            can_discard_pr_news_snapshot(
                _OK_NEWS.decode(), _MAIN_NEWS.decode(), _OK_NEWS.decode()
            )
        )


class RebaseJsonBoundsTest(unittest.TestCase):
    def _build(
        self,
        *,
        base_news: bytes,
        pr_news: bytes,
        main_news: bytes,
        path: str = "data/news.json",
    ):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        origin = root / "origin.git"
        seed = root / "seed"
        subprocess.run(
            ["git", "init", "--quiet", "--bare", str(origin)], check=True
        )
        subprocess.run(
            ["git", "clone", "--quiet", str(origin), str(seed)], check=True,
            capture_output=True,
        )
        git(seed, "config", "user.name", "test")
        git(seed, "config", "user.email", "test@local")
        git(seed, "checkout", "-q", "-b", "main")
        target = seed / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base_news)
        (seed / "app.js").write_text("console.log(1)\n", encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "base")
        git(seed, "push", "-q", "origin", "main")
        branch = "harness/issue-json-bounds"
        git(seed, "checkout", "-q", "-b", branch)
        target.write_bytes(pr_news)
        (seed / "app.js").write_text("console.log(2)\n", encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "pr")
        git(seed, "push", "-q", "origin", branch)
        pr_before = git(seed, "rev-parse", branch).stdout.strip()
        git(seed, "checkout", "-q", "main")
        target.write_bytes(main_news)
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "main")
        git(seed, "push", "-q", "origin", "main")
        main_ref = git(origin, "rev-parse", "main").stdout.strip()
        work = root / "work"
        subprocess.run(
            ["git", "clone", "--quiet", "--depth=1", str(origin), str(work)],
            check=True, capture_output=True,
        )
        git(work, "config", "user.name", "test")
        git(work, "config", "user.email", "test@local")
        return origin, work, branch, pr_before, main_ref

    def _rebase(self, origin, work, branch, pr_before, main_ref):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = rebase_pr_branch(work, branch, "main", "")
        self.assertIsNone(result)
        self.assertEqual(
            git(origin, "rev-parse", branch).stdout.strip(), pr_before
        )
        self.assertEqual(
            git(origin, "rev-parse", "main").stdout.strip(), main_ref
        )
        return stderr.getvalue()

    def test_rebase_huge_int_news_is_refused_not_raised(self) -> None:
        origin, work, branch, pr_before, main_ref = self._build(
            base_news=_OK_NEWS,
            pr_news=_HUGE_INT_NEWS,
            main_news=_MAIN_NEWS,
        )
        self._rebase(origin, work, branch, pr_before, main_ref)

    def test_rebase_invalid_utf8_blob_is_refused_not_raised(self) -> None:
        # git show падает UnicodeDecodeError: снимок невалиден → отказ.
        origin, work, branch, pr_before, main_ref = self._build(
            base_news=_OK_NEWS,
            pr_news=_BAD_UTF8_NEWS,
            main_news=_MAIN_NEWS,
        )
        self._rebase(origin, work, branch, pr_before, main_ref)

    def test_rebase_huge_int_regenerable_json_is_refused_not_raised(
        self,
    ) -> None:
        # Generic regenerable data/feed.json конфликтует и несёт huge-int:
        # json.loads бросает ValueError (не JSONDecodeError) — отказ, не
        # трейсбек; ветка и main не двигаются.
        origin, work, branch, pr_before, main_ref = self._build(
            base_news=b'{"v": 0}\n',
            pr_news=b'{"v": ' + b"9" * 5000 + b"}\n",
            main_news=b'{"v": 2}\n',
            path="data/feed.json",
        )
        self._rebase(origin, work, branch, pr_before, main_ref)

    def test_post_rebase_news_huge_int_is_refused_not_raised(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo = root / "repo"
        subprocess.run(
            ["git", "init", "--quiet", str(repo)], check=True,
            capture_output=True,
        )
        git(repo, "config", "user.name", "test")
        git(repo, "config", "user.email", "test@local")
        target = repo / "data/news.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_OK_NEWS)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "merge-base")
        merge_base = git(repo, "rev-parse", "HEAD").stdout.strip()
        target.write_bytes(_HUGE_INT_NEWS)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "base_head")
        base_head = git(repo, "rev-parse", "HEAD").stdout.strip()
        target.write_bytes(_OK_NEWS)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "pr_head")
        pr_head = git(repo, "rev-parse", "HEAD").stdout.strip()
        target.write_bytes(_MAIN_NEWS)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "head")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = _apply_main_owned_news_after_rebase(
                repo, merge_base, base_head, pr_head
            )
        self.assertFalse(result)
        self.assertIn("invalid json snapshot", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
