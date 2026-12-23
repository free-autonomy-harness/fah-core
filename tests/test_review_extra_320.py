"""Extra regression tests proposed by review of PR fah-core#320 (not part of the PR)."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from verify.site_checks import entry_pages, link_problems

not_root = unittest.skipIf(
    hasattr(os, "geteuid") and os.geteuid() == 0, "root обходит биты прав"
)


class ReviewExtraTests(unittest.TestCase):
    @not_root
    def test_read_only_root_entries_do_not_crash(self) -> None:
        # root chmod 444: iterdir() работает, stat детей -> PermissionError на 3.12/3.13.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            (root / "index.html").write_text("<html><body>x</body></html>", encoding="utf-8")
            root.chmod(0o444)
            try:
                entry_pages(root)  # не должно кидать OSError
                problems = link_problems(root)
                # 3.12/3.13 с guard'ом: страница видна -> unreadable (fail-closed);
                # 3.14: is_file()/exists() сами глотают EACCES -> страница не видна.
                self.assertIn(problems, ([], ["index.html: unreadable file"]))
            finally:
                root.chmod(0o755)

    @not_root
    def test_unsearchable_parent_root_does_not_crash(self) -> None:
        # Предок без +x: root.is_dir() -> PermissionError на 3.12/3.13.
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "parent"
            parent.mkdir()
            root = parent / "site"
            root.mkdir()
            (root / "index.html").write_text("<html><body>x</body></html>", encoding="utf-8")
            parent.chmod(0)
            try:
                self.assertEqual(entry_pages(root), [])
                self.assertEqual(link_problems(root), [])
            finally:
                parent.chmod(0o755)

    def test_overlong_href_reported_broken_instead_of_crash(self) -> None:
        # ENAMETOOLONG из candidate.is_dir() на 3.12/3.13.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text(
                f'<html><body><a href="{"x" * 5000}.html">x</a></body></html>',
                encoding="utf-8",
            )
            problems = link_problems(root)
            self.assertEqual(len(problems), 1)
            self.assertIn("index.html: broken local link ", problems[0])

    @not_root
    def test_locked_dir_file_href_reported_broken_instead_of_crash(self) -> None:
        # candidate.is_dir() на пути ВНУТРИ chmod-000 директории -> PermissionError.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            locked = root / "locked"
            locked.mkdir()
            (locked / "index.html").write_text("<html><body>l</body></html>", encoding="utf-8")
            (root / "index.html").write_text(
                '<html><body><a href="locked/index.html">x</a></body></html>',
                encoding="utf-8",
            )
            locked.chmod(0)
            try:
                self.assertEqual(
                    link_problems(root),
                    ["index.html: broken local link locked/index.html"],
                )
            finally:
                locked.chmod(0o755)


if __name__ == "__main__":
    unittest.main()
