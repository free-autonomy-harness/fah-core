"""Авто-регистрация target'а и umbrella-ишью (решение владельца 2026-12-14).

Поток: новый репозиторий в организации → ``ensure_target`` заводит
``targets/<alias>.yml`` (режим/профиль по содержимому) → ``ensure_umbrella_issue``
создаёт (или идемпотентно обновляет) umbrella с лейблами
``harness:project`` + ``target:<alias>`` + ``allow-deps``.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import dispatch, target_register  # noqa: E402
from scripts.common import PROJECT_LABEL, GitHubError, HarnessError  # noqa: E402

WORKFLOW = ROOT / ".github" / "workflows" / "target-register.yml"
CORE_REPO = "o/core"
TARGET_REPO = "o/harness-notes"


def contents(*names: str) -> list[dict]:
    return [{"name": name, "type": "file"} for name in names]


def task(number: int, title: str = "Рабочая задача") -> dict:
    return {
        "number": number,
        "title": title,
        "labels": [{"name": f"target:notes"}],
    }


def umbrella(number: int, body: str, *, labels: list[str] | None = None) -> dict:
    names = labels or [PROJECT_LABEL, "target:notes", "allow-deps"]
    return {
        "number": number,
        "title": "[notes] Umbrella проекта o/harness-notes",
        "body": body,
        "labels": [{"name": name} for name in names],
        "created_at": "2026-12-14T00:00:00Z",
    }


class EnsureTargetTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def _ensure(self, *, names=(), error: Exception | None = None, gh=None):
        gh = gh or mock.MagicMock()
        if error is not None:
            gh.get.side_effect = error
        else:
            gh.get.return_value = contents(*names)
        return target_register.ensure_target(
            TARGET_REPO, "notes", gh=gh, targets_dir=self.dir
        )

    def test_new_node_target_writes_manifest_with_profile(self) -> None:
        status, manifest = self._ensure(names=("package.json", "index.html"))
        self.assertEqual(status, "created")
        self.assertEqual(manifest["mode"], "app")
        self.assertEqual(manifest["profile"], "node-app")
        text = (self.dir / "notes.yml").read_text(encoding="utf-8")
        self.assertIn('repo: "o/harness-notes"', text)
        self.assertIn('profile: "node-app"', text)
        self.assertIn("require_external_verify: true", text)
        self.assertIn("require_native_ci: false", text)
        self.assertNotIn("founding_issue", text)

    def test_python_target_detected_by_marker(self) -> None:
        _, manifest = self._ensure(names=("pyproject.toml", "scripts"))
        self.assertEqual(manifest["mode"], "python")
        self.assertNotIn("profile", manifest)

    def test_static_site_detected_by_index_html(self) -> None:
        _, manifest = self._ensure(names=("index.html", "css", "js"))
        self.assertEqual(manifest["mode"], "site")
        self.assertEqual(manifest["profile"], "static-site")

    def test_repeat_call_returns_real_manifest(self) -> None:
        # TR-5: exists отдаёт реальный манифест из файла, а не синтетический дефолт.
        self._ensure(names=("package.json",))
        status, manifest = self._ensure(names=("package.json",))
        self.assertEqual(status, "exists")
        self.assertEqual(manifest["profile"], "node-app")
        self.assertEqual(manifest["repo"], TARGET_REPO)
        self.assertIn(
            'profile: "node-app"',
            (self.dir / "notes.yml").read_text(encoding="utf-8"),
        )

    def test_repeat_call_with_native_ci_true_needs_no_api(self) -> None:
        (self.dir / "notes.yml").write_text(
            f'repo: "{TARGET_REPO}"\nbranch: "main"\nrequire_native_ci: true\n',
            encoding="utf-8",
        )
        gh = mock.MagicMock()
        gh.get.side_effect = AssertionError("require_native_ci уже true: API не нужен")
        status, manifest = target_register.ensure_target(
            TARGET_REPO, "notes", gh=gh, targets_dir=self.dir
        )
        self.assertEqual(status, "exists")
        self.assertTrue(manifest["require_native_ci"])

    def test_ci_appears_updates_require_native_ci(self) -> None:
        # TR-2: не «залипаем» на require_native_ci: false, когда CI появился.
        self._ensure(names=("package.json",))
        gh = mock.MagicMock()
        gh.get.side_effect = [
            contents(".github", "package.json"),
            contents("ci.yml"),
        ]
        status, manifest = target_register.ensure_target(
            TARGET_REPO, "notes", gh=gh, targets_dir=self.dir
        )
        self.assertEqual(status, "updated")
        self.assertTrue(manifest["require_native_ci"])
        self.assertIn(
            "require_native_ci: true",
            (self.dir / "notes.yml").read_text(encoding="utf-8"),
        )

    def test_ci_detected_on_first_registration(self) -> None:
        gh = mock.MagicMock()
        gh.get.side_effect = [
            contents(".github", "package.json"),
            contents("ci.yml"),
        ]
        _, manifest = target_register.ensure_target(
            TARGET_REPO, "notes", gh=gh, targets_dir=self.dir
        )
        self.assertTrue(manifest["require_native_ci"])

    def test_detection_api_error_fails_registration(self) -> None:
        # TR-1: ошибка API не маскируется молчаливым app-манифестом.
        with self.assertRaises(HarnessError) as ctx:
            self._ensure(error=GitHubError(500, "boom"))
        self.assertIn("требует проверки оператором", str(ctx.exception))
        self.assertFalse((self.dir / "notes.yml").exists())

    def test_repo_404_fails_registration(self) -> None:
        # TR-1: 404 get_repo ≠ пустой репозиторий.
        gh = mock.MagicMock()
        gh.get_repo.side_effect = GitHubError(404, "Not Found", "u")
        with self.assertRaisesRegex(HarnessError, "not found"):
            target_register.ensure_target(
                TARGET_REPO, "notes", gh=gh, targets_dir=self.dir
            )
        self.assertFalse((self.dir / "notes.yml").exists())

    def test_manifest_repo_mismatch_fails(self) -> None:
        # TR-5: манифест alias'а обязан указывать на запрошенный repo.
        (self.dir / "notes.yml").write_text(
            'repo: "o/other"\nbranch: "main"\n', encoding="utf-8"
        )
        with self.assertRaisesRegex(HarnessError, "repo"):
            target_register.ensure_target(
                TARGET_REPO, "notes", gh=mock.MagicMock(), targets_dir=self.dir
            )

    def test_manifest_branch_mismatch_fails(self) -> None:
        (self.dir / "notes.yml").write_text(
            f'repo: "{TARGET_REPO}"\nbranch: "trunk"\n', encoding="utf-8"
        )
        with self.assertRaisesRegex(HarnessError, "branch"):
            target_register.ensure_target(
                TARGET_REPO, "notes", gh=mock.MagicMock(), targets_dir=self.dir
            )

    def test_invalid_alias_rejected(self) -> None:
        with self.assertRaises(HarnessError):
            target_register.ensure_target(
                TARGET_REPO, "Bad Alias", targets_dir=self.dir
            )


class EnsureUmbrellaTest(unittest.TestCase):
    def setUp(self) -> None:
        self.api = mock.MagicMock()
        self.api.issue_comments.return_value = []

    def _wire(self, umbrellas: list[dict], tasks: list[dict] | None = None) -> None:
        def list_issues(repo, *, labels=None, state="open", **kwargs):
            joined = ",".join(labels or []) if not isinstance(labels, str) else labels
            if PROJECT_LABEL in joined:
                return list(umbrellas)
            return list(tasks or [])

        self.api.list_issues.side_effect = list_issues

    def _ensure(self, **kwargs):
        return target_register.ensure_umbrella_issue(
            self.api, CORE_REPO, "notes", TARGET_REPO, **kwargs
        )

    def test_new_target_creates_umbrella_with_project_links(self) -> None:
        self._wire([], [task(11, "Первая задача")])
        status = self._ensure()
        self.assertEqual(status, "created")
        args, kwargs = self.api.create_issue.call_args
        self.assertEqual(args[0], CORE_REPO)
        self.assertIn("notes", args[1])
        body = args[2]
        self.assertIn(f"https://github.com/{TARGET_REPO}", body)
        self.assertIn("#r-notes", body)
        self.assertIn("harness-console", body)
        self.assertIn("test-user", body)
        self.assertIn("#11 Первая задача", body)
        self.assertEqual(
            kwargs["labels"], [PROJECT_LABEL, "target:notes", "allow-deps"]
        )
        # target:* получает единый цвет из common.label_color, не EDEDED.
        self.api.ensure_label.assert_any_call(CORE_REPO, "target:notes", "BFD4F2")

    def test_repeat_call_does_not_duplicate(self) -> None:
        body = target_register.umbrella_body(
            "notes", TARGET_REPO, tasks=[task(11)]
        )
        self._wire([umbrella(5, body)], [task(11)])
        status = self._ensure()
        self.assertEqual(status, "exists")
        self.api.create_issue.assert_not_called()
        self.api.update_issue.assert_not_called()

    def test_existing_umbrella_body_updated_idempotently(self) -> None:
        self._wire(
            [umbrella(5, f"{target_register.UMBRELLA_MARKER}\n## старое тело")],
            [task(12, "Новая задача")],
        )
        status = self._ensure()
        self.assertEqual(status, "updated")
        self.api.create_issue.assert_not_called()
        number, fields = (
            self.api.update_issue.call_args.args[1],
            self.api.update_issue.call_args.kwargs,
        )
        self.assertEqual(number, 5)
        self.assertIn("#12 Новая задача", fields["body"])
        self.assertIn(target_register.UMBRELLA_MARKER, fields["body"])

    def test_manually_curated_umbrella_is_kept(self) -> None:
        """fain #25: без нашего маркера тело владельца не перезаписываем."""
        self._wire([umbrella(25, "## Учредительное ишью fain")], [])
        status = self._ensure()
        self.assertEqual(status, "kept")
        self.api.create_issue.assert_not_called()
        self.api.update_issue.assert_not_called()

    def test_test_user_card_summary_in_body(self) -> None:
        self.api.issue_comments.return_value = [
            {
                "body": (
                    f"{target_register.TEST_USER_CARD_MARKER}\n"
                    "## Карточка проекта\n\n"
                    "- Последний вердикт: **continue** (обновлено вчера)\n"
                )
            }
        ]
        self._wire(
            [umbrella(5, f"{target_register.UMBRELLA_MARKER}\n## старое тело")], []
        )
        self._ensure()
        body = self.api.update_issue.call_args.kwargs["body"]
        self.assertIn("Последний вердикт: **continue**", body)

    def test_api_error_does_not_raise(self) -> None:
        self.api.list_issues.side_effect = GitHubError(500, "boom")
        self.assertEqual(self._ensure(), "error")

    def test_strict_mode_reraises_for_explicit_callers(self) -> None:
        self.api.list_issues.side_effect = GitHubError(500, "boom")
        with self.assertRaises(GitHubError):
            self._ensure(strict=True)


class DispatchIntegrationTest(unittest.TestCase):
    def _api(self) -> mock.MagicMock:
        api = mock.MagicMock()
        api.default_branch.return_value = "main"
        return api

    def test_register_target_creates_umbrella(self) -> None:
        api = self._api()
        with mock.patch.object(target_register, "ensure_umbrella_issue") as ensure:
            manifest = dispatch.register_target(
                api, CORE_REPO, "notes", TARGET_REPO, 7
            )
        ensure.assert_called_once_with(api, CORE_REPO, "notes", TARGET_REPO)
        self.assertEqual(manifest["repo"], TARGET_REPO)

    def test_register_target_survives_umbrella_api_error(self) -> None:
        api = self._api()
        api.list_issues.side_effect = GitHubError(500, "boom")
        manifest = dispatch.register_target(api, CORE_REPO, "notes", TARGET_REPO, 7)
        self.assertEqual(manifest["alias"], "notes")
        api.set_variable.assert_called_once()


class TargetRegisterWorkflowAutoTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_workflow_uses_shared_registration_module(self) -> None:
        self.assertIn("scripts/target_register.py ensure-target", self.text)
        self.assertIn("scripts/target_register.py ensure-umbrella", self.text)
        self.assertIn('--core-repo "$GITHUB_REPOSITORY"', self.text)

    def test_umbrella_step_runs_after_manifest_pr(self) -> None:
        self.assertLess(
            self.text.index("Open or refresh pull request"),
            self.text.index("Ensure umbrella issue"),
        )


if __name__ == "__main__":
    unittest.main()
