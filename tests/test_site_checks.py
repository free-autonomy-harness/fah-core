"""Unit-тесты для verify/site_checks.py (T98)."""
from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from verify.site_checks import (
    _local_target,
    entry_pages,
    link_problems,
    main,
    structure_problems,
)


class EntryPagesTests(unittest.TestCase):
    def test_missing_directory_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist"
            self.assertEqual(entry_pages(missing), [])

    def test_empty_directory_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(entry_pages(Path(tmp)), [])

    def test_filters_html_htm_and_sorts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "z.htm").write_text("<html><body>z</body></html>", encoding="utf-8")
            (root / "index.html").write_text("<html><body>i</body></html>", encoding="utf-8")
            (root / "ABOUT.HTML").write_text("<html><body>a</body></html>", encoding="utf-8")
            (root / "style.css").write_text("body{}", encoding="utf-8")
            (root / "sub.html").mkdir()  # directory, not a file
            sub = root / "nested"
            sub.mkdir()
            (sub / "inner.html").write_text("<html><body>n</body></html>", encoding="utf-8")

            names = [p.name for p in entry_pages(root)]
            self.assertEqual(names, ["ABOUT.HTML", "index.html", "z.htm"])


@unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root обходит биты прав")
class UnreadableRootTests(unittest.TestCase):
    def test_unreadable_root_has_no_entry_pages(self) -> None:
        # Регрессия: chmod 000 на корне давал PermissionError из iterdir().
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            (root / "index.html").write_text("<html><body>x</body></html>", encoding="utf-8")
            root.chmod(0)
            try:
                self.assertEqual(entry_pages(root), [])
                self.assertEqual(link_problems(root), [])
                self.assertEqual(
                    structure_problems(root, strict=True),
                    ["no HTML entry page in repo root (expected index.html)"],
                )
            finally:
                root.chmod(0o755)


@unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root обходит биты прав")
class RootWithoutSearchBitTests(unittest.TestCase):
    def test_page_in_root_without_search_bit_reported_unreadable(self) -> None:
        # Регрессия фаззинга 3.14: is_file() глотает EACCES (корень r без +x
        # читается, но entry не статуется) и отдаёт False -> страница молча
        # выпадала из проверки, link_problems возвращал [] (fail-open).
        # stat-based guard отдаёт её в _read_page -> unreadable file.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            (root / "index.html").write_text(
                '<html><body><a href="missing.html">x</a></body></html>',
                encoding="utf-8",
            )
            root.chmod(0o444)
            try:
                self.assertEqual(
                    link_problems(root),
                    ["index.html: unreadable file"],
                )
                self.assertEqual(
                    structure_problems(root, strict=True),
                    ["index.html: unreadable file"],
                )
            finally:
                root.chmod(0o755)


@unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root обходит биты прав")
class UnreadablePageTests(unittest.TestCase):
    def test_unreadable_page_reported_without_crash(self) -> None:
        # Регрессия фаззинга: chmod 000 на странице (корень читаем) давал
        # неотловленный PermissionError из _read в link_problems/structure_problems.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            locked = root / "index.html"
            locked.write_text(
                '<html><body><a href="missing.html">x</a></body></html>',
                encoding="utf-8",
            )
            (root / "about.html").write_text(
                '<html><body><a href="missing.html">x</a></body></html>',
                encoding="utf-8",
            )
            locked.chmod(0)
            try:
                self.assertEqual(
                    link_problems(root),
                    [
                        "about.html: broken local link missing.html",
                        "index.html: unreadable file",
                    ],
                )
                self.assertEqual(
                    structure_problems(root, strict=True),
                    ["index.html: unreadable file"],
                )
            finally:
                locked.chmod(0o644)


@unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root обходит биты прав")
class UnreadableDirectoryTargetTests(unittest.TestCase):
    def test_unreadable_directory_target_reported_broken(self) -> None:
        # Python <=3.13: exists() на пути внутри chmod-000 директории кидает
        # PermissionError (3.14 глотает). Fail-closed: ссылка считается битой.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            locked = root / "lockeddir"
            locked.mkdir()
            (locked / "index.html").write_text(
                "<html><body>locked</body></html>", encoding="utf-8"
            )
            (root / "index.html").write_text(
                '<html><body><a href="lockeddir">x</a></body></html>',
                encoding="utf-8",
            )
            locked.chmod(0)
            try:
                self.assertEqual(
                    link_problems(root),
                    ["index.html: broken local link lockeddir"],
                )
            finally:
                locked.chmod(0o755)


class VersionDependentResolveTests(unittest.TestCase):
    """Регрессии фаззинга: pathlib по-разному ведёт себя на 3.12/3.13/3.14."""

    @staticmethod
    def _patch_resolve(failing_name: str):
        real_resolve = Path.resolve

        def fake_resolve(self: Path, *args, **kwargs):
            if self.name == failing_name:
                raise RuntimeError(f"Symlink loop from {str(self)!r}")
            return real_resolve(self, *args, **kwargs)

        return mock.patch.object(Path, "resolve", fake_resolve)

    def test_symlink_loop_href_runtime_error_reported_broken(self) -> None:
        # Python <=3.12: resolve() на symlink-loop кидает RuntimeError
        # (3.13+ — OSError ELOOP). Патч воспроизводит 3.12 на любой версии.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text(
                '<html><body><a href="loop.html">loop</a></body></html>',
                encoding="utf-8",
            )
            os.symlink("loop.html", root / "loop.html")
            with self._patch_resolve("loop.html"):
                self.assertEqual(
                    link_problems(root),
                    ["index.html: broken local link loop.html"],
                )

    def test_symlink_loop_root_runtime_error_returns_empty(self) -> None:
        # Тот же RuntimeError из guard'а корня: проверять нечего -> [].
        with tempfile.TemporaryDirectory() as tmp:
            loop_root = Path(tmp) / "looproot"
            os.symlink("looproot", loop_root)
            with self._patch_resolve("looproot"):
                self.assertEqual(link_problems(loop_root), [])


class StructureProblemsTests(unittest.TestCase):
    def test_no_entry_pages_strict_vs_non_strict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(structure_problems(root, strict=False), [])
            self.assertEqual(
                structure_problems(root, strict=True),
                ["no HTML entry page in repo root (expected index.html)"],
            )

    def test_empty_file_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text("   \n\t ", encoding="utf-8")
            self.assertEqual(structure_problems(root), ["index.html: empty file"])

    def test_missing_html_and_body_tags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "no_html.html").write_text("<body>hello</body>", encoding="utf-8")
            (root / "no_body.html").write_text("<html><head></head></html>", encoding="utf-8")
            (root / "neither.html").write_text("<div>plain</div>", encoding="utf-8")

            problems = structure_problems(root)
            self.assertEqual(
                problems,
                [
                    "neither.html: no <html> tag",
                    "neither.html: no <body> tag",
                    "no_body.html: no <body> tag",
                    "no_html.html: no <html> tag",
                ],
            )

    def test_valid_html_case_insensitive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text(
                '<!DOCTYPE html><HTML lang="en"><BODY>ok</BODY></HTML>',
                encoding="utf-8",
            )
            self.assertEqual(structure_problems(root, strict=True), [])


class NulRootTests(unittest.TestCase):
    def test_nul_in_root_is_fail_closed_without_crash(self) -> None:
        # Регрессия фаззинга: root.stat() на пути с NUL кидал неотловленный
        # ValueError из entry_pages/structure_problems. Fail-closed: страниц
        # не видно -> strict-отчёт как для нечитаемого корня.
        root = Path("a\0b")
        self.assertEqual(entry_pages(root), [])
        self.assertEqual(structure_problems(root), [])
        self.assertEqual(
            structure_problems(root, strict=True),
            ["no HTML entry page in repo root (expected index.html)"],
        )


class LinkProblemsTests(unittest.TestCase):
    def test_valid_relative_links_and_ignored_schemes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "about.html").write_text("<html><body>about</body></html>", encoding="utf-8")
            assets = root / "assets"
            assets.mkdir()
            (assets / "app.js").write_text("console.log(1);", encoding="utf-8")
            (root / "index.html").write_text(
                """<html><body>
                <a href="about.html?v=1#top">about</a>
                <script src="assets/app.js#hash"></script>
                <a href="https://example.com">ext</a>
                <a href="http://example.com">http</a>
                <a href="mailto:user@example.com">mail</a>
                <a href="//cdn.example.com/lib.js">proto-rel</a>
                <a href="#section">anchor</a>
                <a href="/repo-base/page.html">abs</a>
                </body></html>""",
                encoding="utf-8",
            )
            self.assertEqual(link_problems(root), [])

    def test_broken_local_link_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text(
                '<html><body><a href="missing.html">x</a><img src="img/pic.png"></body></html>',
                encoding="utf-8",
            )
            self.assertEqual(
                link_problems(root),
                [
                    "index.html: broken local link missing.html",
                    "index.html: broken local link img/pic.png",
                ],
            )

    def test_traversal_outside_repository_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "site"
            root.mkdir()
            (Path(tmp) / "secret.txt").write_text("secret", encoding="utf-8")
            (root / "index.html").write_text(
                '<html><body><a href="../secret.txt">leak</a></body></html>',
                encoding="utf-8",
            )
            self.assertEqual(
                link_problems(root),
                ["index.html: link leaves the repository: ../secret.txt"],
            )

    def test_directory_link_resolves_to_index_html(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docs = root / "docs"
            docs.mkdir()
            (docs / "index.html").write_text("<html><body>docs</body></html>", encoding="utf-8")
            empty_dir = root / "empty"
            empty_dir.mkdir()
            (root / "index.html").write_text(
                '<html><body><a href="docs">ok</a><a href="empty/">broken</a></body></html>',
                encoding="utf-8",
            )
            self.assertEqual(
                link_problems(root),
                ["index.html: broken local link empty/"],
            )

    def test_relative_root_dot_does_not_false_positive_outside_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "about.html").write_text("<html><body>about</body></html>", encoding="utf-8")
            (root / "index.html").write_text(
                '<html><body><a href="about.html">about</a><a href="../out">out</a></body></html>',
                encoding="utf-8",
            )
            prev_cwd = Path.cwd()
            os.chdir(root)
            try:
                self.assertEqual(
                    link_problems(Path(".")),
                    ["index.html: link leaves the repository: ../out"],
                )
            finally:
                os.chdir(prev_cwd)

    def test_relative_parent_root_returns_no_problems(self) -> None:
        # Нита ревью: root вида Path('../site') (родительский относительный путь)
        # не должен давать ложное "link leaves the repository" или исключение.
        with tempfile.TemporaryDirectory() as tmp:
            site = Path(tmp) / "site"
            site.mkdir()
            (site / "about.html").write_text("<html><body>about</body></html>", encoding="utf-8")
            (site / "index.html").write_text(
                '<html><body><a href="about.html">about</a></body></html>',
                encoding="utf-8",
            )
            work = Path(tmp) / "work"
            work.mkdir()
            prev_cwd = Path.cwd()
            os.chdir(work)
            try:
                self.assertEqual(link_problems(Path("../site")), [])
            finally:
                os.chdir(prev_cwd)

    def test_relative_parent_root_still_reports_traversal(self) -> None:
        # С относительным parent-root traversal наружу по-прежнему репортится.
        with tempfile.TemporaryDirectory() as tmp:
            site = Path(tmp) / "site"
            site.mkdir()
            (Path(tmp) / "secret.txt").write_text("secret", encoding="utf-8")
            (site / "index.html").write_text(
                '<html><body><a href="../secret.txt">leak</a></body></html>',
                encoding="utf-8",
            )
            work = Path(tmp) / "work"
            work.mkdir()
            prev_cwd = Path.cwd()
            os.chdir(work)
            try:
                self.assertEqual(
                    link_problems(Path("../site")),
                    ["index.html: link leaves the repository: ../secret.txt"],
                )
            finally:
                os.chdir(prev_cwd)

    def test_local_target_direct_call_with_relative_root_is_guarded(self) -> None:
        # root нормализует link_problems; прямой вызов с relative root не падает,
        # а упирается в guard relative_to -> sentinel.
        self.assertEqual(
            _local_target(Path("index.html"), "about.html", Path(".")),
            Path("/\0outside-repository"),
        )

    def test_nul_in_root_returns_empty_instead_of_raising(self) -> None:
        # Регрессия: root.resolve() на пути с NUL падал ValueError'ом.
        self.assertEqual(link_problems(Path("a\0b")), [])

    def test_nul_in_href_reported_broken_without_crash(self) -> None:
        # Регрессия: candidate.resolve() на href с NUL прерывал весь прогон.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text(
                '<html><body><a href="a\0b.html">x</a></body></html>',
                encoding="utf-8",
            )
            self.assertEqual(
                link_problems(root),
                ["index.html: broken local link a\x00b.html"],
            )

    def test_local_target_is_dir_value_error_fail_closed(self) -> None:
        # Path.is_dir на пути с NUL (Python ≤3.13) кидает ValueError:
        # _local_target не падает и не прикидывает директорию файлом —
        # exists() ниже пометит ссылку битой (fail-closed).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            page = root / "index.html"
            page.write_text("<html><body>x</body></html>", encoding="utf-8")
            (root / "adir").mkdir()
            with mock.patch.object(
                Path, "is_dir", side_effect=ValueError("embedded null")
            ):
                target = _local_target(page, "adir", root)
            self.assertEqual(target, root / "adir")

    def test_link_exists_value_error_reported_broken_without_crash(self) -> None:
        # Path.exists на пути с NUL (Python ≤3.13) кидает ValueError:
        # fail-closed — ссылка репортится битой, verify не падает трейсбеком.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text(
                '<html><body><a href="missing.html">x</a></body></html>',
                encoding="utf-8",
            )
            with mock.patch.object(
                Path, "exists", side_effect=ValueError("embedded null")
            ):
                self.assertEqual(
                    link_problems(root),
                    ["index.html: broken local link missing.html"],
                )


class RootNormalizationTests(unittest.TestCase):
    def test_relative_root_normalized_without_false_positives(self) -> None:
        # Точечная нормализация root: ../site ведёт себя как абсолютный корень
        # — страницы абсолютные, нет ложного "link leaves the repository".
        with tempfile.TemporaryDirectory() as tmp:
            site = Path(tmp) / "site"
            site.mkdir()
            (site / "index.html").write_text(
                '<html><body><a href="about.html">about</a></body></html>',
                encoding="utf-8",
            )
            (site / "about.html").write_text(
                "<html><body>about</body></html>", encoding="utf-8"
            )
            work = Path(tmp) / "work"
            work.mkdir()
            prev_cwd = Path.cwd()
            os.chdir(work)
            try:
                relative = entry_pages(Path("../site"))
                absolute = entry_pages(Path(tmp) / "site")
                self.assertEqual(
                    sorted(p.name for p in relative),
                    sorted(p.name for p in absolute),
                )
                self.assertTrue(all(p.is_absolute() for p in relative))
                self.assertEqual(structure_problems(Path("../site")), [])
                self.assertEqual(link_problems(Path("../site")), [])
            finally:
                os.chdir(prev_cwd)


class MainCliTests(unittest.TestCase):
    def test_cli_structure_and_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Empty dir with --strict -> fails
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc = main(["--workdir", str(root), "--check", "structure", "--strict"])
            self.assertEqual(rc, 1)
            self.assertIn("static-site: no HTML entry page", stderr.getvalue())

            # Valid structure + broken link
            (root / "index.html").write_text(
                '<html><body><a href="nope.html">nope</a></body></html>',
                encoding="utf-8",
            )
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc_struct = main(["--workdir", str(root), "--check", "structure", "--strict"])
            self.assertEqual(rc_struct, 0)
            self.assertEqual(stderr.getvalue(), "")

            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc_links = main(["--workdir", str(root), "--check", "links"])
            self.assertEqual(rc_links, 1)
            self.assertIn("static-site: index.html: broken local link nope.html", stderr.getvalue())

            # Fix link -> links check passes
            (root / "nope.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc_links_ok = main(["--workdir", str(root), "--check", "links"])
            self.assertEqual(rc_links_ok, 0)
            self.assertEqual(stderr.getvalue(), "")

    def test_cli_nul_workdir_reports_error_instead_of_traceback(self) -> None:
        # Регрессия: Path(args.workdir).resolve() на NUL кидал ValueError.
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = main(["--workdir", "a\0b", "--check", "links"])
        self.assertEqual(rc, 2)
        self.assertIn("static-site: invalid --workdir", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
