from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from guard.check import load_rules
from scripts import common
from scripts.common import TARGETS_DIR, load_target, matches_any, target_alias

ROOT = Path(__file__).resolve().parents[1]

# Immune-репо: авторитетные проверки и merge-права живут здесь.
IMMUNE_REPOS = {
    "free-autonomy-harness/fah-verify": "fah-verify",
    "free-autonomy-harness/fah-manage-settings": "fah-manage-settings",
}
IMMUNE_ALIASES = {alias: repo for repo, alias in IMMUNE_REPOS.items()}

# Кейсы guard'а: (stem манифеста, repo, ожидается ли нарушение).
IMMUNE_GUARD_CASES = [
    # Позитив: штатная регистрация гейт-репо под своим именем (#402/#404).
    ("fah-verify", "free-autonomy-harness/fah-verify", False),
    ("fah-manage-settings", "free-autonomy-harness/fah-manage-settings", False),
    # Негатив: immune-репо под чужим stem.
    ("evil", "free-autonomy-harness/fah-verify", True),
    # Негатив: хвостовой слэш не обходит нормализацию.
    ("evil-slash", "free-autonomy-harness/fah-verify/", True),
    # Негатив: immune-alias ведёт в чужой репозиторий.
    ("fah-verify", "free-autonomy-harness/harness-sandbox", True),
    # Негатив: перекрёстное указание между гейт-репо.
    ("fah-verify", "free-autonomy-harness/fah-manage-settings", True),
]


def normalize_repo(repo: object) -> str:
    """owner/name без пробелов и хвостовых слэшей, в нижнем регистре."""
    return str(repo).strip().rstrip("/").lower()


def immune_target_violation(repo: object, stem: str) -> str | None:
    """Правило: immune-репо и его alias указывают только друг на друга."""
    normalized = normalize_repo(repo)
    expected = IMMUNE_REPOS.get(normalized)
    if expected is not None and stem != expected:
        return f"{stem}.yml points the agent at immune repository {normalized}"
    alias_repo = IMMUNE_ALIASES.get(stem)
    if alias_repo is not None and normalized != alias_repo:
        return f"target {stem!r} must point at {alias_repo!r}, not {normalized!r}"
    return None


def immune_target_violations(targets_dir: Path) -> list[str]:
    """Нарушения правила immune-репо в каталоге target-манифестов.

    Вторая линия защиты: авторитетные проверки живут в immune-репо,
    потому что core/tests не входят в kernel_paths; kernel-гейт покрывает
    targets/ и другие kernel-пути.

    Решение владельца B (2026-12-22): review-fix должен уметь чинить PR
    в гейт-репо, поэтому манифесты для них разрешены (fah-core#402/#404) --
    ровно под именем самого репозитория, без общего allow-all.
    Токен-иммунитет держит fah-work repo_scope.py: DEFAULT_IMMUNE_LIST
    сохранён; узкое исключение для review-fix/pr-fix -- fah-work#103
    (PENDING, ещё open), до его merge иммунитет действует целиком.
    """
    violations: list[str] = []
    for path in sorted(targets_dir.glob("*.yml")):
        problem = immune_target_violation(load_target(path.stem)["repo"], path.stem)
        if problem:
            violations.append(problem)
    return violations


class TargetsTest(unittest.TestCase):
    def test_targets_are_valid(self) -> None:
        for path in TARGETS_DIR.glob("*.yml"):
            manifest = load_target(path.stem)
            self.assertIn("/", manifest["repo"])
            self.assertTrue(manifest["branch"])
            for check in manifest["verify"]:
                self.assertTrue(check["name"])
                self.assertTrue(check["run"])

    def test_immune_repo_targets_only_under_their_own_alias(self) -> None:
        self.assertEqual(immune_target_violations(TARGETS_DIR), [])

    def test_immune_repo_guard_cases(self) -> None:
        for stem, repo, expect_violation in IMMUNE_GUARD_CASES:
            with self.subTest(stem=stem, repo=repo):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    (root / f"{stem}.yml").write_text(
                        f'repo: "{repo}"\nbranch: main\n', encoding="utf-8"
                    )
                    with mock.patch.object(common, "TARGETS_DIR", root):
                        violations = immune_target_violations(root)
                self.assertEqual(bool(violations), expect_violation, violations)

    def test_sandbox_manifest(self) -> None:
        manifest = load_target("sandbox")
        self.assertEqual(manifest["repo"], "free-autonomy-harness/harness-sandbox")
        self.assertFalse(manifest["require_native_ci"])
        self.assertTrue(manifest["require_external_verify"])
        self.assertEqual(manifest["profile"], "node-app")
        self.assertEqual(manifest["profiles"], [])
        self.assertEqual(manifest["deployment"]["kind"], "github-pages")
        self.assertIn("Deploy to GitHub Pages", manifest["deployment"]["workflow_names"])
        # Песочница одобряет deps/ассеты без ручного лейбла.
        self.assertIn("allow-deps", manifest["auto_labels"])
        self.assertIn("allow-assets", manifest["auto_labels"])
        self.assertNotIn("auto_labels", load_target("core"))

    def test_static_site_target_declares_profile(self) -> None:
        # Статический сайт (fain) проверяется без npm ci: профиль static-site.
        manifest = load_target("fain")
        self.assertEqual(manifest["profile"], "static-site")
        self.assertEqual(manifest["profiles"], [])
        # Единственное разрешение guard'а: часовой воркер ленты (core#54).
        self.assertEqual(
            manifest["allow_guard_paths"],
            [".github/workflows/news-update.yml"],
        )
        self.assertEqual(load_target("lab")["profile"], "node-app")

    def test_influencer_manifest(self) -> None:
        # Leaf-модуль Telegram FAH-инфлюенсера: отдельный пользовательский
        # репозиторий free-autonomy-harness/influencer-fah; манифест fail-closed.
        manifest = load_target("influencer")
        self.assertEqual(manifest["alias"], "influencer")
        self.assertEqual(manifest["repo"], "free-autonomy-harness/influencer-fah")
        self.assertEqual(manifest["branch"], "main")
        self.assertEqual(manifest["auto_labels"], ["allow-tests"])
        self.assertFalse(manifest["require_native_ci"])
        self.assertFalse(manifest["require_external_verify"])
        # Не node-app/static-site: профиль и Pages-деплой не задаются.
        self.assertEqual(manifest["profile"], "")
        self.assertEqual(manifest["profiles"], [])
        self.assertNotIn("deployment", manifest)
        verify_names = [check["name"] for check in manifest["verify"]]
        self.assertEqual(
            verify_names,
            [
                "readme-exists",
                "connector-tests",
                "no-generated-artifacts",
                "no-client-secrets",
                "no-hardcoded-secrets",
            ],
        )
        for check in manifest["verify"]:
            self.assertGreaterEqual(check["timeout_seconds"], 60)
            self.assertTrue(check["run"].strip())
        # Коннектор-тесты — fail-closed: без tests/ команда падает.
        connector = next(c for c in manifest["verify"] if c["name"] == "connector-tests")
        self.assertIn("unittest discover -s tests", connector["run"])
        # Лейбл target:influencer зарегистрирован в bootstrap_labels.
        from scripts import bootstrap_labels

        self.assertIn("target:influencer", bootstrap_labels.LABELS)
        self.assertIn("influencer", bootstrap_labels.LABELS["target:influencer"])

    def test_oauth_worker_tool_manifest(self) -> None:
        # Cloudflare Worker, не Vite node-app: без mode/profile проверки
        # задаются явно листом (node --check / wrangler.toml / npm test),
        # иначе node_app_checks потребует vite/lockfile/build fail-closed.
        manifest = load_target("oauth-worker-tool")
        self.assertEqual(manifest["alias"], "oauth-worker-tool")
        self.assertEqual(manifest["repo"], "free-autonomy-harness/dev-oauth")
        self.assertEqual(manifest["branch"], "main")
        self.assertEqual(manifest["mode"], "")
        self.assertEqual(manifest["profile"], "")
        self.assertEqual(manifest["profiles"], [])
        self.assertNotIn("deployment", manifest)
        self.assertTrue(manifest["require_native_ci"])
        self.assertTrue(manifest["require_external_verify"])
        # Зависимостей/lockfile у воркера нет (npm test = node --test):
        # allow-deps не нужен, как у fah-docs/fah-shell — только allow-tests.
        self.assertEqual(manifest["auto_labels"], ["allow-tests"])
        self.assertNotIn("allow-deps", manifest["auto_labels"])
        # require_native_ci задан явно в файле (load_target дефолтит его),
        # а mode: app в манифесте больше нет.
        raw = (ROOT / "targets" / "oauth-worker-tool.yml").read_text(encoding="utf-8")
        self.assertIn("require_native_ci: true", raw)
        self.assertNotIn("mode:", raw)
        verify = {check["name"]: check for check in manifest["verify"]}
        self.assertEqual(list(verify), ["worker-syntax", "wrangler-config", "unit-tests"])
        self.assertEqual(verify["worker-syntax"]["run"], "node --check worker.js")
        self.assertEqual(verify["wrangler-config"]["run"], "test -s wrangler.toml")
        self.assertEqual(verify["unit-tests"]["run"], "npm test")
        for check in manifest["verify"]:
            self.assertGreaterEqual(check["timeout_seconds"], 60)
            self.assertTrue(check["run"].strip())

    def test_fah_proxy_manifest(self) -> None:
        # fah-proxy: Cloudflare Worker (TypeScript) для org variables/secrets,
        # PROXY_V1 leaf. Не Vite node-app: mode/profile не задаются, иначе
        # node_app_checks потребует vite/coverage/build fail-closed; набор
        # проверок повторяет CI репо (npm ci / typecheck / vitest).
        manifest = load_target("fah-proxy")
        self.assertEqual(manifest["alias"], "fah-proxy")
        # Guard #406: stem манифеста = имя репозитория.
        self.assertEqual(manifest["alias"], manifest["repo"].rsplit("/", 1)[1])
        self.assertEqual(manifest["repo"], "free-autonomy-harness/fah-proxy")
        self.assertEqual(manifest["branch"], "main")
        self.assertEqual(manifest["mode"], "")
        self.assertEqual(manifest["profile"], "")
        self.assertEqual(manifest["profiles"], [])
        self.assertNotIn("deployment", manifest)
        self.assertTrue(manifest["require_native_ci"])
        self.assertTrue(manifest["require_external_verify"])
        # Без правок зависимостей: allow-deps не выдаём, только allow-tests.
        self.assertEqual(manifest["auto_labels"], ["allow-tests"])
        self.assertNotIn("allow-deps", manifest["auto_labels"])
        verify = {check["name"]: check for check in manifest["verify"]}
        self.assertEqual(
            list(verify), ["install-deps", "typecheck", "unit-tests"]
        )
        self.assertEqual(verify["install-deps"]["run"], "npm ci")
        self.assertEqual(verify["typecheck"]["run"], "npm run typecheck")
        self.assertEqual(verify["unit-tests"]["run"], "npm test")
        for check in manifest["verify"]:
            self.assertGreaterEqual(check["timeout_seconds"], 60)
            self.assertTrue(check["run"].strip())

    def test_leaf_python_manifests(self) -> None:
        """Docs/shell — python targets, а не автодетект node-app по умолчанию."""
        expected_commands = {
            "fah-docs": {"unit-tests", "docs-check"},
            "fah-shell": {"unit-tests", "shell-syntax", "harness2-path-smoke"},
        }
        for alias, names in expected_commands.items():
            with self.subTest(alias=alias):
                manifest = load_target(alias)
                self.assertEqual(manifest["mode"], "python")
                self.assertTrue(manifest["require_native_ci"])
                self.assertTrue(manifest["require_external_verify"])
                self.assertEqual({c["name"] for c in manifest["verify"]}, names)
                self.assertNotIn("deployment", manifest)

    def test_core_kernel_paths(self) -> None:
        manifest = load_target("core")
        self.assertIn("guard/", manifest["kernel_paths"])
        self.assertIn(".github/", manifest["kernel_paths"])
        self.assertTrue(manifest["require_native_ci"])

    def test_work_manifest(self) -> None:
        # fah-work: python-воркер AI-цепочки. Манифест живёт
        # в core: консоль читает target-манифесты из fah-core.
        manifest = load_target("work")
        self.assertEqual(manifest["alias"], "work")
        self.assertEqual(manifest["repo"], "free-autonomy-harness/fah-work")
        self.assertEqual(manifest["branch"], "main")
        self.assertEqual(manifest["mode"], "python")
        self.assertTrue(manifest["require_native_ci"])
        self.assertTrue(manifest["require_external_verify"])
        # Профиль не объявлен: набор проверок задаёт mode python + verify.
        self.assertEqual(manifest["profile"], "")
        self.assertEqual(manifest["profiles"], [])
        verify_names = [check["name"] for check in manifest["verify"]]
        self.assertEqual(verify_names, ["unit-tests"])
        unit = manifest["verify"][0]
        self.assertIn("pip install -r requirements.txt", unit["run"])
        self.assertIn("bash tests/test_runner.sh", unit["run"])
        self.assertGreaterEqual(unit["timeout_seconds"], 60)

    def test_allow_guard_paths_rejects_globs_and_outside_workflows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for bad in (".github/workflows/*.yml", "../outside.yml", "scripts/x.py"):
                with self.subTest(entry=bad):
                    (root / "t.yml").write_text(
                        "repo: o/r\nbranch: main\n"
                        f"allow_guard_paths:\n  - '{bad}'\n",
                        encoding="utf-8",
                    )
                    with mock.patch.object(common, "TARGETS_DIR", root):
                        with self.assertRaises(common.HarnessError):
                            load_target("t")

    def test_matches_any(self) -> None:
        self.assertTrue(matches_any(".env.local", [".env*"]))
        self.assertTrue(matches_any("tests/test_x.py", ["tests/**"]))
        self.assertTrue(matches_any("deep/tests/test_x.py", ["test_*.py"]))
        self.assertFalse(matches_any("README.md", ["tests/**"]))

    def test_guard_rules(self) -> None:
        rules = load_rules(ROOT / "guard" / "rules.yml")
        self.assertIn(".env", rules["deny_paths"])
        self.assertIn(".env.example", rules["allow_deny_paths"])
        self.assertIn("tests/**", rules["protected_tests"])
        self.assertEqual(rules["limits"]["max_files"], 300)

    def test_target_alias_from_labels(self) -> None:
        # Target detected from label
        self.assertEqual(target_alias(["target:sandbox", "harness:task"]), "sandbox")
        self.assertEqual(target_alias(["harness:task", "target:core"]), "core")
        # No target label
        self.assertIsNone(target_alias(["harness:task"]))
        self.assertIsNone(target_alias([]))
        # Unknown target (still returns the alias, validation happens later)
        self.assertEqual(target_alias(["target:unknown"]), "unknown")

    def test_target_alias_from_title_prefix(self) -> None:
        # This is tested indirectly via dispatch.py logic, but target_alias only checks labels
        # Title prefix handling is in dispatch.py
        pass


if __name__ == "__main__":
    unittest.main()
