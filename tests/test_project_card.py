"""P4.7: карточка проекта в umbrella-ишью — одно сообщение, update-in-place.

Проверяем то, что обещает план HARNESS_RECOVERY_AND_MEMORY_PLAN:
- ссылка на хронику проекта = канонический URL + анкор ``#r-<alias>``
  (контракт хроники S4) и ссылка на консоль;
- последний вердикт тест-юзера и открытые задачи проекта с состоянием;
- обновление идемпотентно (повтор с теми же фактами ничего не пишет);
- fail-closed: ошибка чтения/записи не приводит к дублю сообщения.
"""
from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import yaml

from scripts import project_report
from scripts.project_report import (
    CHRONICLE_URL,
    LEGACY_CARD_MARKER,
    PROJECT_CARD_MARKER,
    chronicle_project_url,
    collect_project_card,
    render_project_card,
    update_project_cards,
    upsert_project_card,
)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "daily.yml"


class FakeGH:
    """Минимум GitHub-поверхности, который использует карточка."""

    def __init__(
        self,
        *,
        comments: list[dict[str, Any]] | None = None,
        children: list[dict[str, Any]] | None = None,
        target_issues: list[dict[str, Any]] | None = None,
        spec: bool = True,
        accessible: bool = True,
        fail_on: set[str] | None = None,
    ) -> None:
        self.comments = list(comments or [])
        self.children = list(children or [])
        self.target_issues = list(target_issues or [])
        self.spec = spec
        self.accessible = accessible
        self.fail_on = set(fail_on or ())
        self.posted: list[tuple[str, int, str]] = []
        self.updated: list[tuple[int, str]] = []
        self.deleted: list[int] = []
        self.file_calls: list[tuple[str, str, str | None]] = []

    def _fail(self, name: str) -> None:
        if name in self.fail_on:
            raise project_report.GitHubError(f"boom: {name}")

    def issue_comments(self, repo: str, number: int) -> list[dict[str, Any]]:
        self._fail("comments")
        return list(self.comments)

    def comment(self, repo: str, number: int, body: str) -> dict[str, Any]:
        self._fail("comment")
        self.posted.append((repo, number, body))
        return {"id": 1000 + len(self.posted)}

    def update_comment(self, repo: str, comment_id: int, body: str) -> dict[str, Any]:
        self._fail("update")
        self.updated.append((int(comment_id), body))
        for comment in self.comments:
            if int(comment.get("id") or 0) == int(comment_id):
                comment["body"] = body
        return {}

    def delete_comment(self, repo: str, comment_id: int) -> None:
        self._fail("delete")
        self.deleted.append(int(comment_id))
        self.comments = [
            c for c in self.comments if int(c.get("id") or 0) != int(comment_id)
        ]

    def list_sub_issues(self, repo: str, number: int) -> list[dict[str, Any]]:
        self._fail("sub_issues")
        return list(self.children)

    def list_target_issues(self, repo: str, alias: str) -> list[dict[str, Any]]:
        self._fail("target_issues")
        return list(self.target_issues)

    def file_exists(self, repo: str, path: str, ref: str | None = None) -> bool:
        self._fail("file_exists")
        self.file_calls.append((repo, path, ref))
        return self.spec

    def repo_accessible(self, repo: str) -> bool:
        self._fail("repo_accessible")
        return self.accessible


def project(
    alias: str = "fain",
    founding: int = 25,
    url: str = "https://fain.test",
    branch: str = "main",
) -> dict[str, Any]:
    return {
        "alias": alias,
        "repo": f"o/{alias}",
        "branch": branch,
        "founding_issue": founding,
        "url": url,
    }


def child(number: int, state: str = "open", labels: list[str] | None = None) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"task {number}",
        "state": state,
        "html_url": f"https://github.com/o/core/issues/{number}",
        "labels": [{"name": name} for name in (labels or [])],
    }


def card_comment(comment_id: int, body: str) -> dict[str, Any]:
    return {"id": comment_id, "body": body}


class ChronicleLinkTest(unittest.TestCase):
    def test_canonical_url_and_repo_anchor(self) -> None:
        # Контракт S4: сайт хроники + #r-<alias> (секция репозитория).
        self.assertEqual(
            chronicle_project_url("fain"),
            "https://free-autonomy-harness.github.io/fah-chronicle/#r-fain",
        )
        self.assertTrue(chronicle_project_url("fain").startswith(CHRONICLE_URL))

    def test_alias_is_kept_verbatim(self) -> None:
        self.assertTrue(chronicle_project_url("oauth-worker").endswith("#r-oauth-worker"))

    def test_custom_base_is_normalized(self) -> None:
        self.assertEqual(
            chronicle_project_url("lab", "https://example.test/chronicle"),
            "https://example.test/chronicle/#r-lab",
        )


class CollectProjectCardTest(unittest.TestCase):
    def test_open_tasks_with_state_and_closed_count(self) -> None:
        gh = FakeGH(
            children=[child(57, labels=["harness:task"]), child(56, state="closed")],
            # #57 уже привязана к карточке, #58 ещё нет: показываем обе, без дубля.
            target_issues=[child(57), child(58, labels=["harness:backlog"])],
        )
        card = collect_project_card(gh, "o/core", project())
        self.assertEqual([t["number"] for t in card["open_tasks"]], [57, 58])
        self.assertEqual(card["open_tasks"][0]["label"], "harness:task")
        self.assertFalse(card["open_tasks"][1]["linked"])
        self.assertEqual(card["children"], 2)
        self.assertEqual(card["closed_children"], 1)

    def test_verdict_and_spec_status(self) -> None:
        gh = FakeGH(
            comments=[{
                "id": 1,
                "user": {"login": "free-autonomy-harness-bot[bot]"},
                "body": (
                    "## ✅ Тестовый пользователь: результат соответствует ишью\n"
                    "- Проверено на живом URL: https://fain.test"
                ),
            }],
            spec=True,
        )
        card = collect_project_card(gh, "o/core", project())
        self.assertTrue(card["verdict"]["ok"])
        self.assertEqual(card["verdict"]["mark"], "✅")
        self.assertTrue(card["spec_present"])
        text = render_project_card(card)
        self.assertIn("Надзор: от SPEC.md", text)
        self.assertIn("✅ результат соответствует ишью", text)

    def test_legacy_verdict_line_is_readable_by_target_register(self) -> None:
        # target_register._test_user_summary ищет в общей карточке строку
        # `Последний вердикт:` для umbrella: рендер обязан её сохранять.
        from scripts import target_register

        gh = FakeGH(
            comments=[{
                "id": 1,
                "user": {"login": "free-autonomy-harness-bot[bot]"},
                "body": (
                    "## ✅ Тестовый пользователь: результат соответствует ишью\n"
                    "- Проверено на живом URL: https://fain.test"
                ),
            }],
            spec=True,
        )
        text = render_project_card(collect_project_card(gh, "o/core", project()))
        self.assertIn(LEGACY_CARD_MARKER, text)
        api = mock.MagicMock()
        api.issue_comments.return_value = [{"id": 1, "body": text}]
        summary = target_register._test_user_summary(api, "o/core", 25)
        self.assertTrue(summary.startswith("Последний вердикт:"), summary)
        self.assertIn("✅", summary)

    def test_without_spec_supervision_is_from_issue(self) -> None:
        # Репо доступно, SPEC.md нет: это настоящий факт, а не догадка.
        card = collect_project_card(FakeGH(spec=False, accessible=True), "o/core", project())
        self.assertFalse(card["spec_present"])
        self.assertIn("Надзор: от исходного ишью", render_project_card(card))

    def test_inaccessible_spec_is_unknown_not_a_false_fact(self) -> None:
        # core-token в daily видит только harness-core: 404 на target не
        # доказывает отсутствие SPEC.md. Честный статус — «неизвестно».
        card = collect_project_card(
            FakeGH(spec=False, accessible=False), "o/core", project()
        )
        self.assertIsNone(card["spec_present"])
        text = render_project_card(card)
        self.assertIn("Надзор: неизвестно (нет доступа к target)", text)
        self.assertNotIn("от исходного ишью", text)

    def test_spec_is_checked_on_the_manifest_branch(self) -> None:
        gh = FakeGH()
        collect_project_card(gh, "o/core", project(branch="dev"))
        self.assertEqual(gh.file_calls, [("o/fain", "SPEC.md", "dev")])

    def test_spec_defaults_to_main_when_manifest_has_no_branch(self) -> None:
        gh = FakeGH()
        manifest = project()
        manifest.pop("branch")
        collect_project_card(gh, "o/core", manifest)
        self.assertEqual(gh.file_calls, [("o/fain", "SPEC.md", "main")])

    def test_no_verdict_is_stated_honestly(self) -> None:
        text = render_project_card(collect_project_card(FakeGH(), "o/core", project()))
        self.assertIn("вердиктов тест-юзера ещё нет", text)

    def test_fail_closed_when_subissues_unreadable(self) -> None:
        with self.assertRaises(project_report.GitHubError):
            collect_project_card(FakeGH(fail_on={"sub_issues"}), "o/core", project())

    def test_fail_closed_when_verdict_comments_unreadable(self) -> None:
        # strict=True для карточки: «нет вердиктов» нельзя писать при сбое API.
        with self.assertRaises(project_report.GitHubError):
            collect_project_card(FakeGH(fail_on={"comments"}), "o/core", project())

    def test_fail_closed_when_spec_unreadable(self) -> None:
        with self.assertRaises(project_report.GitHubError):
            collect_project_card(FakeGH(fail_on={"file_exists"}), "o/core", project())

    def test_fail_closed_when_repo_access_check_errors(self) -> None:
        # Не 403/404 (например, 500/сеть) — не «неизвестно», а ошибка шага:
        # карточка не должна публиковать догадку при сбое API.
        with self.assertRaises(project_report.GitHubError):
            collect_project_card(
                FakeGH(spec=False, fail_on={"repo_accessible"}), "o/core", project()
            )

    def test_forbidden_contents_with_unreadable_repo_is_unknown(self) -> None:
        class Forbidden(FakeGH):
            def file_exists(self, repo: str, path: str, ref: str | None = None) -> bool:
                raise project_report.GitHubError("HTTP 403", 403)

        card = collect_project_card(Forbidden(accessible=False), "o/core", project())
        self.assertIsNone(card["spec_present"])

    def test_project_without_umbrella_is_an_error_for_collect(self) -> None:
        with self.assertRaises(ValueError):
            collect_project_card(FakeGH(), "o/core", project(founding=0))


class RenderProjectCardTest(unittest.TestCase):
    def test_links_and_counts(self) -> None:
        gh = FakeGH(children=[child(57, labels=["harness:task"])])
        card = collect_project_card(
            gh, "o/core", project(), console_url="https://console.test"
        )
        text = render_project_card(card)
        self.assertTrue(text.startswith(PROJECT_CARD_MARKER + "\n"))
        self.assertIn(
            "https://free-autonomy-harness.github.io/fah-chronicle/#r-fain", text
        )
        self.assertIn("Консоль: https://console.test", text)
        self.assertIn("### Открытые задачи (1)", text)
        self.assertIn("[#57](https://github.com/o/core/issues/57) task 57 · `harness:task`", text)
        self.assertIn("Саб-ишью: 1 (закрыто 0)", text)

    def test_deterministic_body(self) -> None:
        card = collect_project_card(FakeGH(), "o/core", project())
        self.assertEqual(render_project_card(card), render_project_card(card))

    def test_body_keeps_the_shared_test_user_marker(self) -> None:
        # Один комментарий на проект: work/test-user ищет свой маркер и
        # обновляет ту же карточку, а не создаёт вторую.
        text = render_project_card(collect_project_card(FakeGH(), "o/core", project()))
        self.assertIn(LEGACY_CARD_MARKER, text)

    def test_tasks_over_limit_are_declared(self) -> None:
        gh = FakeGH(children=[child(n) for n in range(1, 26)])
        text = render_project_card(collect_project_card(gh, "o/core", project()))
        self.assertIn("### Открытые задачи (25)", text)
        self.assertIn("…и ещё 5", text)


class UpsertProjectCardTest(unittest.TestCase):
    def _card(self, gh: FakeGH) -> dict[str, Any]:
        return collect_project_card(gh, "o/core", project())

    def test_creates_when_missing(self) -> None:
        gh = FakeGH()
        self.assertEqual(upsert_project_card(gh, "o/core", self._card(gh)), "created")
        self.assertEqual(len(gh.posted), 1)
        self.assertEqual(gh.posted[0][:2], ("o/core", 25))
        self.assertTrue(gh.posted[0][2].startswith(PROJECT_CARD_MARKER))

    def test_updates_single_card_in_place(self) -> None:
        gh = FakeGH(comments=[card_comment(7, PROJECT_CARD_MARKER + "\nстарое")])
        self.assertEqual(upsert_project_card(gh, "o/core", self._card(gh)), "updated")
        self.assertEqual([cid for cid, _ in gh.updated], [7])
        self.assertEqual(gh.posted, [])

    def test_same_facts_are_a_noop(self) -> None:
        card = collect_project_card(FakeGH(), "o/core", project())
        gh = FakeGH(comments=[card_comment(7, render_project_card(card))])
        self.assertEqual(upsert_project_card(gh, "o/core", card), "unchanged")
        self.assertEqual(gh.updated, [])
        self.assertEqual(gh.posted, [])

    def test_legacy_test_user_card_is_adopted(self) -> None:
        # Карточка прежнего формата (work/test-user) не дублируется: её
        # обновляем на месте, новый комментарий не создаём.
        gh = FakeGH(comments=[card_comment(
            5, LEGACY_CARD_MARKER + "\n## Карточка проекта\n\n- старый формат"
        )])
        self.assertEqual(upsert_project_card(gh, "o/core", self._card(gh)), "updated")
        self.assertEqual([cid for cid, _ in gh.updated], [5])
        self.assertEqual(gh.posted, [])

    def test_old_duplicates_are_deleted_after_update(self) -> None:
        gh = FakeGH(comments=[
            card_comment(1, PROJECT_CARD_MARKER + "\nстарое 1"),
            card_comment(2, PROJECT_CARD_MARKER + "\nстарое 2"),
            # Цитата маркера в человеческом тексте: не карточка, не трогаем.
            card_comment(3, "Смотрите: " + PROJECT_CARD_MARKER),
        ])
        upsert_project_card(gh, "o/core", self._card(gh))
        self.assertEqual([cid for cid, _ in gh.updated], [2])
        self.assertEqual(gh.deleted, [1])

    def test_fail_closed_when_comments_unreadable(self) -> None:
        gh = FakeGH(fail_on={"comments"})
        with self.assertRaises(project_report.GitHubError):
            upsert_project_card(gh, "o/core", self._card(gh))
        self.assertEqual(gh.posted, [])

    def test_fail_closed_when_update_fails(self) -> None:
        # Ошибка PATCH не должна превращаться в новый комментарий-дубль.
        gh = FakeGH(
            comments=[card_comment(7, PROJECT_CARD_MARKER + "\nстарое")],
            fail_on={"update"},
        )
        with self.assertRaises(project_report.GitHubError):
            upsert_project_card(gh, "o/core", self._card(gh))
        self.assertEqual(gh.posted, [])


class UpdateProjectCardsTest(unittest.TestCase):
    def test_console_url_comes_from_console_manifest(self) -> None:
        gh = FakeGH()
        projects = [
            project("console", founding=48, url="https://console.test"),
            project("fain", founding=25),
        ]
        results = update_project_cards(gh, "o/core", projects)
        self.assertEqual([r["action"] for r in results], ["created", "created"])
        self.assertIn("Консоль: https://console.test", gh.posted[1][2])

    def test_one_broken_project_does_not_stop_others(self) -> None:
        class Broken(FakeGH):
            def list_sub_issues(self, repo, number):
                if number == 25:
                    raise project_report.GitHubError("boom")
                return super().list_sub_issues(repo, number)

        gh = Broken()
        results = update_project_cards(
            gh, "o/core", [project("fain", founding=25), project("lab", founding=16)]
        )
        self.assertEqual(results[0]["action"], "error")
        self.assertIn("boom", results[0]["error"])
        self.assertEqual(results[1]["action"], "created")
        self.assertEqual([number for _, number, _ in gh.posted], [16])

    def test_project_without_umbrella_is_skipped(self) -> None:
        gh = FakeGH()
        results = update_project_cards(gh, "o/core", [project("fah-docs", founding=0)])
        self.assertEqual(results, [{"alias": "fah-docs", "action": "skipped_no_parent"}])
        self.assertEqual(gh.posted, [])

    def test_main_card_mode_exit_code(self) -> None:
        # main() строит настоящий GitHub-клиент; проверяем только разбор флагов
        # через инъекцию: ошибка одного проекта = ненулевой код.
        original = project_report.GitHub

        class Stub(FakeGH):
            pass

        project_report.GitHub = lambda *a, **kw: Stub(fail_on={"sub_issues"})  # type: ignore[assignment]
        try:
            with mock.patch.object(
                project_report, "load_projects", return_value=[project()]
            ):
                code = project_report.main(["--issue-repo", "o/core", "--targets", "targets", "--card"])
        finally:
            project_report.GitHub = original  # type: ignore[assignment]
        self.assertEqual(code, 1)


class DailyWorkflowWiringTest(unittest.TestCase):
    """Карточка подключена к daily после проектного отчёта."""

    def setUp(self) -> None:
        data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        self.steps = data["jobs"]["daily"]["steps"]
        self.names = [step.get("name") for step in self.steps]

    def test_card_step_runs_project_report_with_card_flag(self) -> None:
        report_at = self.names.index("Project report -> дневник (P2.9, только при изменении)")
        card_at = self.names.index("Project cards -> umbrella issues (P4.7, update-in-place)")
        self.assertGreater(card_at, report_at)
        step = self.steps[card_at]
        self.assertIn("python scripts/project_report.py", step["run"])
        self.assertIn('--issue-repo "$GITHUB_REPOSITORY"', step["run"])
        self.assertIn("--targets targets", step["run"])
        self.assertIn("--card", step["run"])
        self.assertIn("GH_TOKEN", step["env"])
        # Сбой карточки не должен отменять остальные шаги daily.
        self.assertTrue(step.get("continue-on-error"))


if __name__ == "__main__":
    unittest.main()
