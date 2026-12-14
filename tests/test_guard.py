from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from guard.check import check, load_rules

ROOT = Path(__file__).resolve().parents[1]
RULES = load_rules(ROOT / "guard" / "rules.yml")
# Сконструирован конкатенацией, чтобы сам файл теста не содержал
# непрерывного токеноподобного значения.
FAKE_SECRET = "ghp_" + "A1b2C3d4E5" * 4


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        text=True,
        capture_output=True,
        check=True,
    )


class GuardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.name", "test")
        git(self.repo, "config", "user.email", "test@local")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def stage(self) -> tuple[Path, int]:
        git(self.repo, "add", "-A")
        diff = git(self.repo, "diff", "--cached", "--binary").stdout
        patch = Path(self.tmp.name) / "patch.diff"
        patch.write_text(diff, encoding="utf-8")
        return patch, patch.stat().st_size

    def run_guard(
        self,
        *,
        target: str = "sandbox",
        labels: set[str] | None = None,
        allow_paths: list[str] | None = None,
        use_gitleaks: bool = False,
        target_repo: str | None = None,
        immune_paths: list[str] | None | object = ...,
        changed_files_complete: bool | None = True,
    ):
        patch, size = self.stage()
        if target_repo is None:
            target_repo = (
                "free-autonomy-harness/harness-core"
                if target == "core"
                else "free-autonomy-harness/harness-sandbox"
            )
        if immune_paths is ...:
            immune_paths = RULES.get("immune_paths")
        return check(
            self.repo,
            target=target,
            labels=labels or set(),
            rules=RULES,
            patch_bytes=size,
            kernel_paths=["guard/", "verify/", ".github/"],
            immune_paths=immune_paths,
            allow_paths=allow_paths or [],
            use_gitleaks=use_gitleaks,
            patch_path=patch,
            target_repo=target_repo,
            changed_files_complete=changed_files_complete,
        )

    def _install_fake_gitleaks(self) -> tuple[Path, Path, Path]:
        """Подложить фейковый `gitleaks` в PATH: stdin/args -> файлы, exit 1
        только если во входе есть FAKE_SECRET. Работает без настоящего
        бинаря (CI unit-тестов его не ставит)."""
        bindir = Path(self.tmp.name) / "fakebin"
        bindir.mkdir(exist_ok=True)
        stdin_path = Path(self.tmp.name) / "gitleaks-stdin.txt"
        args_path = Path(self.tmp.name) / "gitleaks-args.txt"
        script = bindir / "gitleaks"
        script.write_text(
            "#!/bin/sh\n"
            f'printf "%s " "$@" > "{args_path}"\n'
            f'cat > "{stdin_path}"\n'
            f"if grep -qF '{FAKE_SECRET}' \"{stdin_path}\"; then\n"
            '  echo "leaks found: 1 REDACTED" >&2\n'
            "  exit 1\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        return bindir, stdin_path, args_path

    def _run_with_fake_gitleaks(self, bindir: Path):
        return mock.patch.dict(
            os.environ,
            {"PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"},
        )

    def test_rules_have_no_verify_or_manage_settings_paths(self) -> None:
        # Вторая линия защиты: авторитетные проверки живут в immune-репо,
        # потому что core/tests не входят в kernel_paths.
        exceptions: list[tuple[str, str]] = []
        for key, value in RULES.items():
            if not key.startswith("allow_"):
                continue
            patterns = value if isinstance(value, list) else [value]
            exceptions.extend(
                (key, str(pattern))
                for pattern in patterns
                if str(pattern).strip()
            )

        for key, pattern in exceptions:
            normalized = pattern.lower().replace("_", "-")
            with self.subTest(rule=key, pattern=pattern):
                self.assertNotIn(
                    "verify",
                    normalized,
                    "guard exception must not expose fah-verify paths",
                )
                self.assertNotIn(
                    "manage-settings",
                    normalized,
                    "guard exception must not expose manage-settings paths",
                )

    def test_normal_change_ok(self) -> None:
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        report = self.run_guard()
        self.assertTrue(report["ok"], report["violations"])

    def test_manifest_workflow_path_allowed(self) -> None:
        # fain объявляет ровно один доверенный workflow (news-update.yml).
        wf = self.repo / ".github" / "workflows" / "news-update.yml"
        wf.parent.mkdir(parents=True)
        wf.write_text("name: news\non: {}\n", encoding="utf-8")
        report = self.run_guard(
            target="fain", allow_paths=[".github/workflows/news-update.yml"]
        )
        self.assertTrue(report["ok"], report["violations"])

    def test_other_workflow_still_denied(self) -> None:
        wf = self.repo / ".github" / "workflows" / "evil.yml"
        wf.parent.mkdir(parents=True)
        wf.write_text("name: evil\non: {}\n", encoding="utf-8")
        report = self.run_guard(
            target="fain", allow_paths=[".github/workflows/news-update.yml"]
        )
        self.assertFalse(report["ok"])
        self.assertTrue(any("evil.yml" in v for v in report["violations"]))

    def test_env_file_denied(self) -> None:
        (self.repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
        report = self.run_guard()
        self.assertFalse(report["ok"])
        self.assertTrue(any(".env" in v for v in report["violations"]))

    def test_env_template_allowed(self) -> None:
        (self.repo / ".env.example").write_text(
            "NVIDIA_API_KEY=your-key-here\n", encoding="utf-8"
        )
        report = self.run_guard()
        self.assertTrue(report["ok"], report["violations"])

    def test_env_variant_denied(self) -> None:
        (self.repo / ".env.production").write_text("SECRET=1\n", encoding="utf-8")
        report = self.run_guard()
        self.assertFalse(report["ok"])
        self.assertTrue(any(".env.production" in v for v in report["violations"]))

    def test_secret_in_env_template_still_denied(self) -> None:
        (self.repo / ".env.example").write_text(
            "VITE_NVIDIA_API_KEY=sk-real-secret\n", encoding="utf-8"
        )
        report = self.run_guard()
        self.assertFalse(report["ok"])
        self.assertTrue(any("client-side secret" in v for v in report["violations"]))

    def test_tests_require_label(self) -> None:
        tests = self.repo / "tests"
        tests.mkdir()
        (tests / "test_x.py").write_text("def test_x(): pass\n", encoding="utf-8")
        report = self.run_guard()
        self.assertFalse(report["ok"])
        report = self.run_guard(labels={"allow-tests"})
        self.assertTrue(report["ok"], report["violations"])

    def test_core_kernel_requires_approval(self) -> None:
        path = self.repo / "guard"
        path.mkdir()
        (path / "rules.yml").write_text("deny_paths: []\n", encoding="utf-8")
        report = self.run_guard(target="core")
        self.assertTrue(report["ok"], report["violations"])
        self.assertTrue(report["requires_approval"])
        self.assertIn("guard/rules.yml", report["approval_paths"])

    def test_symlink_denied(self) -> None:
        os.symlink("README.md", self.repo / "link")
        report = self.run_guard()
        self.assertFalse(report["ok"])
        self.assertTrue(any("symlink" in v for v in report["violations"]))

    def test_binary_denied(self) -> None:
        (self.repo / "blob.bin").write_bytes(b"\x00\x01\x02")
        report = self.run_guard()
        self.assertFalse(report["ok"])
        self.assertTrue(any("binary" in v for v in report["violations"]))

    def test_deleted_binary_allowed(self) -> None:
        # Удаление .pyc/бинарных артефактов — легальный cleanup, а не добавление
        # бинарного контента (живой факт: integrations#62).
        blob = self.repo / "cache.pyc"
        blob.write_bytes(b"\x00\x01\x02")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "add binary")
        blob.unlink()
        report = self.run_guard()
        self.assertTrue(report["ok"], report["violations"])

    def test_generated_artifacts_denied(self) -> None:
        node = self.repo / "node_modules" / "left-pad"
        node.mkdir(parents=True)
        (node / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
        dist = self.repo / "dist"
        dist.mkdir()
        (dist / "bundle.js").write_text("console.log(1)\n", encoding="utf-8")
        report = self.run_guard()
        self.assertFalse(report["ok"])
        self.assertTrue(any("node_modules" in v for v in report["violations"]))
        self.assertTrue(any("dist" in v for v in report["violations"]))

    def test_asset_allowed_with_label(self) -> None:
        assets = self.repo / "assets"
        assets.mkdir()
        (assets / "fuji.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"0" * 100)
        report = self.run_guard()
        self.assertFalse(report["ok"])
        report = self.run_guard(labels={"allow-assets"})
        self.assertTrue(report["ok"], report["violations"])

    def test_client_secret_pattern_denied(self) -> None:
        (self.repo / "app.js").write_text(
            "const key = import.meta.env.VITE_NVIDIA_API_KEY;\n", encoding="utf-8"
        )
        report = self.run_guard()
        self.assertFalse(report["ok"])
        self.assertTrue(any("client-side secret" in v for v in report["violations"]))

    def test_server_node_script_may_read_secret_from_env(self) -> None:
        scripts = self.repo / "scripts"
        scripts.mkdir()
        (scripts / "update_news.mjs").write_text(
            "const apiKey = process.env.NVIDIA_API_KEY;\n", encoding="utf-8"
        )
        report = self.run_guard()
        self.assertTrue(report["ok"], report["violations"])

    def test_client_script_may_not_read_secret_from_env(self) -> None:
        js = self.repo / "js"
        js.mkdir()
        (js / "main.js").write_text(
            "const apiKey = process.env.NVIDIA_API_KEY;\n", encoding="utf-8"
        )
        report = self.run_guard()
        self.assertFalse(report["ok"])
        self.assertTrue(any("client-side secret" in v for v in report["violations"]))

    def test_client_source_may_not_expose_vite_secret(self) -> None:
        src = self.repo / "src"
        src.mkdir()
        (src / "App.tsx").write_text(
            "const apiKey = import.meta.env.VITE_NVIDIA_API_KEY;\n", encoding="utf-8"
        )
        report = self.run_guard()
        self.assertFalse(report["ok"])
        self.assertTrue(any("client-side secret" in v for v in report["violations"]))

    def test_rename_of_denied_path_is_detected(self) -> None:
        workflows = self.repo / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text("name: ci\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "workflow")
        target = self.repo / "workflows"
        target.mkdir()
        git(self.repo, "mv", ".github/workflows/ci.yml", "workflows/ci.yml")
        report = self.run_guard()
        self.assertFalse(report["ok"])
        self.assertTrue(any(".github/workflows" in v for v in report["violations"]))

    def test_added_line_starting_with_plus_is_scanned(self) -> None:
        (self.repo / "app.js").write_text('++VITE_API_KEY = "x";\n', encoding="utf-8")
        report = self.run_guard()
        self.assertFalse(report["ok"])
        self.assertTrue(any("client-side secret" in v for v in report["violations"]))

    def test_dependency_requires_label(self) -> None:
        (self.repo / "requirements.txt").write_text("requests\n", encoding="utf-8")
        report = self.run_guard()
        self.assertFalse(report["ok"])
        report = self.run_guard(labels={"allow-deps"})
        self.assertTrue(report["ok"], report["violations"])

    def test_text_rename_is_not_binary(self) -> None:
        git(self.repo, "mv", "README.md", "README2.md")
        report = self.run_guard()
        self.assertTrue(report["ok"], report["violations"])

    def test_symlink_with_glob_chars_is_denied(self) -> None:
        # `x[1]` как pathspec-глоб матчил `x1` (обычный файл): симлинк
        # выглядел безопасным. Режим обязан браться для literal-пути.
        (self.repo / "x1").write_text("regular\n", encoding="utf-8")
        os.symlink("README.md", self.repo / "x[1]")
        report = self.run_guard()
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("symlink" in v and "x[1]" in v for v in report["violations"]),
            report["violations"],
        )

    def test_file_mode_uses_literal_pathspec(self) -> None:
        from guard.check import file_mode

        (self.repo / "x1").write_text("regular\n", encoding="utf-8")
        os.symlink("README.md", self.repo / "x[1]")
        git(self.repo, "add", "-A")
        self.assertEqual(file_mode(self.repo, "x[1]"), "120000")
        self.assertEqual(file_mode(self.repo, "x1"), "100644")

    def test_missing_gitleaks_is_a_violation(self) -> None:
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        with mock.patch("guard.check.shutil.which", return_value=None):
            report = self.run_guard(use_gitleaks=True)
        self.assertFalse(report["ok"])
        self.assertTrue(any("gitleaks" in v for v in report["violations"]))
        # Явный отказ от скана остаётся возможным (--no-gitleaks).
        report = self.run_guard(use_gitleaks=False)
        self.assertTrue(report["ok"], report["violations"])

    def test_unreadable_patch_is_gitleaks_violation(self) -> None:
        bindir, _stdin, _args = self._install_fake_gitleaks()
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        with self._run_with_fake_gitleaks(bindir), mock.patch(
            "guard.check._staged_added_lines", return_value=None
        ):
            report = check(
                self.repo,
                target="sandbox",
                labels=set(),
                rules=RULES,
                patch_bytes=1,
                kernel_paths=[],
                immune_paths=[],
                use_gitleaks=True,
                patch_path=None,
                target_repo="free-autonomy-harness/harness-sandbox",
                changed_files_complete=True,
            )
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("cannot read staged diff or patch" in v for v in report["violations"]),
            report["violations"],
        )

    def test_added_line_starting_with_two_pluses_inside_hunk_is_scanned(self) -> None:
        # Контент `++ VITE_API_KEY...` даёт diff-строку `+++ VITE...`: это не
        # заголовок `+++ b/file`, потому что мы уже внутри hunk.
        (self.repo / "app.js").write_text(
            "++ VITE_API_KEY = 'x';\n", encoding="utf-8"
        )
        report = self.run_guard()
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("client-side secret" in v for v in report["violations"]),
            report["violations"],
        )

    def test_control_chars_in_content_do_not_desync_hunk(self) -> None:
        # splitlines() резал diff-строку по \r/\f/\x85 из контролируемого
        # автором содержимого: hunk закрывался раньше и следующая added line
        # с секретом не сканировалась.
        payload = "aaa\rbbb\fccc\x85+++ b/evil\nVITE_API_KEY = 'y';\n"
        (self.repo / "app.js").write_text(payload, encoding="utf-8")
        report = self.run_guard()
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("client-side secret" in v for v in report["violations"]),
            report["violations"],
        )

    def _commit_file(self, name: str, content: str) -> None:
        (self.repo / name).write_text(content, encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", f"base {name}")

    def test_gitattributes_cannot_hide_text_file_as_binary(self) -> None:
        self._commit_file(".gitattributes", "*.txt binary\n")
        (self.repo / "data.txt").write_text("plain text\n", encoding="utf-8")
        report = self.run_guard()
        self.assertTrue(report["ok"], report["violations"])

    def test_gitattributes_cannot_mark_nul_blob_as_text(self) -> None:
        self._commit_file(".gitattributes", "*.dat text\n")
        (self.repo / "data.dat").write_bytes(b"abc\x00def")
        report = self.run_guard()
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("binary" in v for v in report["violations"]), report["violations"]
        )

    def test_gitattributes_binary_marker_does_not_hide_secret_from_gitleaks(self) -> None:
        # `*.txt binary` прятал текст от обычного diff: gitleaks не видел
        # added lines, а blob-детект бинарности (NUL) файл пропускал.
        self._commit_file(".gitattributes", "*.txt binary\n")
        bindir, stdin_path, _args = self._install_fake_gitleaks()
        (self.repo / "data.txt").write_text(
            f"token = {FAKE_SECRET}\n", encoding="utf-8"
        )
        with self._run_with_fake_gitleaks(bindir):
            report = self.run_guard(use_gitleaks=True)
        self.assertFalse(report["ok"])
        self.assertTrue(any("gitleaks" in v for v in report["violations"]))
        self.assertIn(FAKE_SECRET, stdin_path.read_text(encoding="utf-8"))

    def test_gitattributes_binary_marker_does_not_hide_content_pattern(self) -> None:
        self._commit_file(".gitattributes", "*.js binary\n")
        (self.repo / "app.js").write_text(
            "const key = import.meta.env.VITE_NVIDIA_API_KEY;\n", encoding="utf-8"
        )
        report = self.run_guard()
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("client-side secret" in v for v in report["violations"]),
            report["violations"],
        )

    def test_gitattributes_binary_marker_cannot_bypass_max_lines(self) -> None:
        # git 2.43 игнорирует --text для numstat/stat: `*.txt binary` прятал
        # 25000 строк от max_lines. Считаем строки по patch-выводу --text.
        self._commit_file(".gitattributes", "*.txt binary\n")
        (self.repo / "data.txt").write_text("line\n" * 25000, encoding="utf-8")
        report = self.run_guard()
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("too many changed lines" in v for v in report["violations"]),
            report["violations"],
        )

    def test_gitleaks_stdin_excludes_nul_binary(self) -> None:
        bindir, stdin_path, _args = self._install_fake_gitleaks()
        (self.repo / "text.txt").write_text("plain line\n", encoding="utf-8")
        (self.repo / "blob.bin").write_bytes(b"BINARY\x00DATA")
        with self._run_with_fake_gitleaks(bindir):
            report = self.run_guard(use_gitleaks=True)
        self.assertFalse(report["ok"])  # бинарь блокирует deny_binary
        stdin_text = stdin_path.read_text(encoding="utf-8")
        self.assertIn("plain line", stdin_text)
        self.assertNotIn("BINARY", stdin_text)

    def test_non_ascii_path_numstat_not_binary(self) -> None:
        # Без -z git квотит не-ASCII путь, stats промахивался и файл выглядел
        # бинарным (added/deleted None).
        (self.repo / "тест.txt").write_text("строка\n", encoding="utf-8")
        report = self.run_guard()
        self.assertTrue(report["ok"], report["violations"])

    def test_immune_path_blocks_even_when_kernel(self) -> None:
        verify = self.repo / "verify"
        verify.mkdir()
        (verify / "x.py").write_text("x = 1\n", encoding="utf-8")
        # kernel_paths ниже включает verify/ намеренно: immune сильнее kernel.
        report = self.run_guard(target="core")
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("immune" in v and "verify/x.py" in v for v in report["violations"]),
            report["violations"],
        )
        self.assertNotIn("verify/x.py", report["approval_paths"])

    def test_immune_path_matching_is_casefold(self) -> None:
        verify = self.repo / "Verify"
        verify.mkdir()
        (verify / "x.py").write_text("x = 1\n", encoding="utf-8")
        report = self.run_guard(target="core")
        self.assertFalse(report["ok"])
        self.assertTrue(any("immune" in v for v in report["violations"]))

    def test_rename_into_kernel_requires_approval(self) -> None:
        (self.repo / "guard").mkdir()
        git(self.repo, "mv", "README.md", "guard/README.md")
        report = self.run_guard(target="core")
        self.assertTrue(report["ok"], report["violations"])
        self.assertIn("guard/README.md", report["approval_paths"])

    def test_kernel_gate_uses_repo_identity_not_alias(self) -> None:
        # Alias sandbox, но repo core: kernel-гейт обязан сработать по identity.
        guard = self.repo / "guard"
        guard.mkdir()
        (guard / "x.py").write_text("x = 1\n", encoding="utf-8")
        report = self.run_guard(
            target="sandbox",
            target_repo="free-autonomy-harness/harness-core",
        )
        self.assertTrue(report["ok"], report["violations"])
        self.assertIn("guard/x.py", report["approval_paths"])

    def test_changed_files_complete_default_blocks(self) -> None:
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        for value in (None, False):
            with self.subTest(value=value):
                report = self.run_guard(changed_files_complete=value)
                self.assertFalse(report["ok"])
                self.assertTrue(
                    any(
                        "changed files list is incomplete" in v
                        for v in report["violations"]
                    ),
                    report["violations"],
                )
        report = self.run_guard(changed_files_complete=True)
        self.assertTrue(report["ok"], report["violations"])

    def test_gitleaks_ignores_preexisting_secret_in_unchanged_file(self) -> None:
        # Регрессия producer smoke #238: фейк-секрет в неизменённом файле
        # базы не должен валить guard, если PR его не добавлял.
        (self.repo / "fixtures.txt").write_text(
            f"token = {FAKE_SECRET}\n", encoding="utf-8"
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base fixture")
        bindir, stdin_path, args_path = self._install_fake_gitleaks()
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        with self._run_with_fake_gitleaks(bindir):
            report = self.run_guard(use_gitleaks=True)
        self.assertTrue(report["ok"], report["violations"])
        stdin_text = stdin_path.read_text(encoding="utf-8")
        self.assertNotIn(FAKE_SECRET, stdin_text)
        self.assertIn("hello", stdin_text)
        args = args_path.read_text(encoding="utf-8")
        self.assertIn("--pipe", args)
        self.assertNotIn("--source", args)

    def test_gitleaks_flags_secret_in_added_line(self) -> None:
        bindir, stdin_path, _args_path = self._install_fake_gitleaks()
        (self.repo / "README.md").write_text(
            f"token = {FAKE_SECRET}\n", encoding="utf-8"
        )
        with self._run_with_fake_gitleaks(bindir):
            report = self.run_guard(use_gitleaks=True)
        self.assertFalse(report["ok"])
        self.assertTrue(any("gitleaks" in v for v in report["violations"]))
        self.assertIn(FAKE_SECRET, stdin_path.read_text(encoding="utf-8"))

    def test_gitleaks_added_binary_is_denied_not_text_scanned(self) -> None:
        # У бинаря нет текстовых added lines: в --pipe он не подаётся,
        # а добавление блокируется deny_binary (fail-closed).
        bindir, stdin_path, _args_path = self._install_fake_gitleaks()
        (self.repo / "blob.bin").write_bytes(b"\x00\x01\x02")
        with self._run_with_fake_gitleaks(bindir):
            report = self.run_guard(use_gitleaks=True)
        self.assertFalse(report["ok"])
        self.assertTrue(any("binary" in v for v in report["violations"]))
        self.assertFalse(stdin_path.exists())

    @unittest.skipUnless(shutil.which("gitleaks"), "gitleaks binary is not installed")
    def test_gitleaks_real_binary_scans_only_added_lines(self) -> None:
        (self.repo / "fixtures.txt").write_text(
            f"token = {FAKE_SECRET}\n", encoding="utf-8"
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base fixture")
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        report = self.run_guard(use_gitleaks=True)
        self.assertTrue(report["ok"], report["violations"])

        (self.repo / "README.md").write_text(
            f"hello\ntoken = {FAKE_SECRET}\n", encoding="utf-8"
        )
        report = self.run_guard(use_gitleaks=True)
        self.assertFalse(report["ok"])
        joined = "\n".join(report["violations"])
        self.assertIn("gitleaks", joined)
        # --redact: сырое значение секрета в violations не попадает.
        self.assertNotIn(FAKE_SECRET, joined)


if __name__ == "__main__":
    unittest.main()
