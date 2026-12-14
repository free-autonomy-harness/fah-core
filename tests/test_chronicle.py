"""P4.6 «Хроника v2»: факты по репозиториям (внутри — дни), без фонового шума.

Тесты без сети: фейковый gh-клиент (как в существующих тестах core) отдаёт
фикстуры и запоминает вызовы GitHub API.

Покрыто:
- группировка фактов по репозиториям (target-репо + harness-core);
- отсутствие фонового шума (прогоны Actions, «дневной дайджест», health);
- идемпотентность дня (повторный запуск обновляет файл, а не дублирует);
- структура дерева по месяцам (``YYYY-MM/YYYY-MM-DD.md``);
- redact секретов в контенте (env-значения и высоконадёжные паттерны);
- рендер сайта (index.html: репозитории → дни, поиск, без внешних зависимостей);
- кликабельный вердикт тест-юзера (ссылка на issue, где он опубликован;
  иначе — на родительское ишью проекта, без выдуманных URL);
- CLI-контракты (day/site/sync, коды возврата, dry-run);
- sync: blob→tree→commit→ref→PR, без merge, и отказ публиковать секреты.
"""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import chronicle, common  # noqa: E402
from scripts.common import GitHubError, HarnessError  # noqa: E402


DAY = "2026-12-07"
OTHER_DAY = "2026-11-30"

# Манифесты target'ов для тестов: без чтения core/targets/*.yml.
TARGETS = [
    {
        "alias": "sandbox",
        "repo": "o/sandbox",
        "live_url": "https://example.test/sandbox/",
        "founding_issue": 13,
    },
    {
        "alias": "lab",
        "repo": "o/lab",
        "live_url": "https://example.test/lab/",
        "founding_issue": 16,
    },
]


def make_issue(
    number: int,
    title: str,
    labels: list[str],
    *,
    closed_at: str = "",
    created_at: str = "",
    state: str = "open",
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "state": state,
        "labels": [{"name": name} for name in labels],
        "html_url": f"https://github.com/o/core/issues/{number}",
        "created_at": created_at or "2026-12-06T09:00:00Z",
        "closed_at": closed_at,
    }


def make_event(
    event: str,
    at: str,
    *,
    label: str = "",
    pull: dict[str, Any] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {"event": event, "created_at": at}
    if label:
        item["label"] = {"name": label}
    if pull is not None:
        item["source"] = {"issue": pull}
    return item


MERGE_BODY = """## Harness: готово

### Сделано

- Задача: Починить favicon
- PR: https://github.com/o/sandbox/pull/23 (`cd0725a0556`)
- Маршрут: `minimax`
- Файлы: index.html

### Проверено

- Verify: build=ok
- Внешняя проверка: пройдена

### Осталось

- —

<!-- harness-progress v1 -->
"""

FAILURE_BODY = """## Harness: ошибка

```
RuntimeError: agent timeout
```

details
"""

VERDICT_BODY = """<!-- test-user:verdict -->

- Проект: sandbox
- Вердикт: done ✅
- Дата: 2026-12-07
- Расхождений: 0
- Новых задач: 0
- Живой URL: https://example.test/
- Ишью: https://github.com/o/core/issues/13
"""

DIGEST_BODY = """# Дневной дайджест 2026-12-07

- очередь: 1
"""

HEALTH_BODY = """## Harness: health

- пульс: ок
"""


class FakeGitHub:
    """Фейковый GitHub: REST-выдача по фикстурам, вызовы записываются."""

    def __init__(
        self,
        issues: list[dict[str, Any]] | None = None,
        comments: dict[int, list[dict[str, Any]]] | None = None,
        events: dict[int, list[dict[str, Any]]] | None = None,
        pulls: list[dict[str, Any]] | None = None,
        tree: list[dict[str, Any]] | None = None,
        event_pages: dict[int, list[list[dict[str, Any]]]] | None = None,
    ) -> None:
        self.issues = issues or []
        self.comments = comments or {}
        self.events = events or {}
        self.event_pages = event_pages or {}
        self.pulls = pulls or []
        self.tree = tree or []
        self.posts: list[tuple[str, Any]] = []
        self.patches: list[tuple[str, Any]] = []
        self.created_pulls: list[dict[str, Any]] = []
        self.updated_pulls: list[tuple[int, dict[str, Any]]] = []
        self.merged_pulls: list[tuple[str, int, str, str]] = []
        self.requested_paths: list[str] = []

    # ------------------------------------------------------------------ read
    def get(self, path: str, **kwargs: Any) -> Any:
        self.requested_paths.append(path)
        if "/issues?" in path:
            wanted = ""
            for part in path.split("?", 1)[1].split("&"):
                if part.startswith("labels="):
                    wanted = part.split("=", 1)[1].replace("%3A", ":")
            return [
                issue for issue in self.issues
                if not wanted or wanted in {label["name"] for label in issue.get("labels", [])}
            ]
        if "/issues/" in path and "/events" in path:
            number = int(path.split("/issues/", 1)[1].split("/", 1)[0])
            if number in self.event_pages:
                page = 1
                query = path.split("?", 1)[1] if "?" in path else ""
                for part in query.split("&"):
                    if part.startswith("page="):
                        try:
                            page = int(part.split("=", 1)[1])
                        except ValueError:
                            page = 1
                pages = self.event_pages[number]
                return list(pages[page - 1]) if 0 < page <= len(pages) else []
            return list(self.events.get(number, []))
        if "/git/trees/" in path:
            return {"tree": self.tree, "truncated": False}
        if "/git/commits/" in path:
            return {"sha": "commit-sha", "tree": {"sha": "tree-sha"}}
        if path.endswith("/repos/o/core") or path.endswith("/repos/o/chronicle"):
            return {"default_branch": "main"}
        return {}

    def issue_comments(self, repo: str, number: int, **kwargs: Any) -> list[dict[str, Any]]:
        return list(self.comments.get(int(number), []))

    def default_branch(self, repo: str) -> str:
        return "main"

    def branch_sha(self, repo: str, branch: str) -> str:
        return "base-sha"

    def list_pulls(self, repo: str, **kwargs: Any) -> list[dict[str, Any]]:
        return list(self.pulls)

    # ----------------------------------------------------------------- write
    def post(self, path: str, data: Any = None, **kwargs: Any) -> Any:
        self.posts.append((path, data))
        if path.endswith("/git/blobs"):
            return {"sha": "blob-sha"}
        if path.endswith("/git/trees"):
            return {"sha": "new-tree-sha"}
        if path.endswith("/git/commits"):
            return {"sha": "new-commit-sha"}
        if path.endswith("/git/refs"):
            return {"ref": (data or {}).get("ref"), "object": {"sha": "new-commit-sha"}}
        return {}

    def patch(self, path: str, data: Any = None, **kwargs: Any) -> Any:
        self.patches.append((path, data))
        return {}

    def create_pull(self, repo: str, title: str, head: str, base: str, body: str) -> dict[str, Any]:
        pull = {
            "number": 7,
            "title": title,
            "head": head,
            "base": base,
            "body": body,
            "html_url": f"https://github.com/{repo}/pull/7",
        }
        self.created_pulls.append(pull)
        return pull

    def update_pull(self, repo: str, number: int, **fields: Any) -> dict[str, Any]:
        self.updated_pulls.append((int(number), fields))
        return {"number": int(number), **fields}

    def merge_pull(
        self, repo: str, number: int, sha: str, *, method: str = "squash", **kwargs: Any
    ) -> dict[str, Any]:
        self.merged_pulls.append((repo, int(number), str(sha), method))
        return {"merged": True}


def facts_for_day(gh: FakeGitHub, day: str = DAY) -> dict[str, Any]:
    return chronicle.collect_day_facts(
        gh, issue_repo="o/core", diary_issue=15, day=day, targets=TARGETS
    )


def repo_of(facts: dict[str, Any], alias: str) -> dict[str, Any]:
    for group in facts.get("repos") or []:
        if group.get("alias") == alias:
            return group
    raise AssertionError(f"repo {alias!r} not in facts: {[g.get('alias') for g in facts.get('repos') or []]}")


class ParseMergeSummaryTest(unittest.TestCase):
    def test_splits_done_verified_remaining(self) -> None:
        parsed = chronicle.parse_merge_summary(MERGE_BODY)
        self.assertIn("Задача: Починить favicon", parsed["done"])
        self.assertIn("Verify: build=ok", parsed["verified"])
        self.assertEqual(parsed["remaining"], ["—"])
        self.assertEqual(parsed["pr_url"], "https://github.com/o/sandbox/pull/23")
        self.assertEqual(parsed["merge_sha"], "cd0725a0556")

    def test_missing_sections_do_not_raise(self) -> None:
        parsed = chronicle.parse_merge_summary("просто текст")
        self.assertEqual(parsed["done"], [])
        self.assertEqual(parsed["verified"], [])
        self.assertEqual(parsed["remaining"], [])
        self.assertEqual(parsed["pr_url"], "")

    def test_failure_error_extracted(self) -> None:
        self.assertEqual(
            chronicle.parse_failure_error(FAILURE_BODY), "RuntimeError: agent timeout"
        )
        self.assertEqual(chronicle.parse_failure_error("ничего"), "")


class GroupingByRepoTest(unittest.TestCase):
    """Факты дня разложены по репозиториям (P4.6)."""

    def setUp(self) -> None:
        self.gh = FakeGitHub(
            issues=[
                make_issue(24, "Починить favicon", ["target:sandbox", "harness:done"],
                           closed_at="2026-12-07T10:00:00Z", state="closed"),
                make_issue(30, "Сверстать ленту", ["target:fain", "harness:task"],
                           created_at="2026-12-07T08:00:00Z"),
                make_issue(31, "Задача lab", ["target:lab", "harness:done"],
                           closed_at="2026-12-07T09:00:00Z", state="closed"),
            ],
            comments={
                24: [{"body": MERGE_BODY, "created_at": "2026-12-07T10:01:00Z",
                      "html_url": "https://github.com/o/core/issues/24#c1"}],
                15: [{"body": VERDICT_BODY, "created_at": "2026-12-07T09:00:00Z",
                      "html_url": "https://github.com/o/core/issues/15#c1",
                      "user": {"login": "bot"}}],
            },
            events={
                30: [
                    make_event("labeled", "2026-12-07T08:05:00Z", label="harness:active"),
                    make_event("cross-referenced", "2026-12-07T08:30:00Z", pull={
                        "html_url": "https://github.com/o/fain/pull/4",
                        "title": "Лента новостей",
                        "pull_request": {"url": "https://api.github.com/pulls/4"},
                    }),
                ],
            },
        )
        self.facts = facts_for_day(self.gh)

    def test_facts_grouped_by_repository(self) -> None:
        aliases = [group["alias"] for group in self.facts["repos"]]
        self.assertIn("sandbox", aliases)
        self.assertIn("lab", aliases)
        self.assertIn("fain", aliases)
        self.assertEqual(self.facts["version"], 2)

    def test_task_lands_in_its_repo_section(self) -> None:
        sandbox = repo_of(self.facts, "sandbox")
        self.assertEqual([task["number"] for task in sandbox["tasks"]], [24])
        self.assertEqual(repo_of(self.facts, "lab")["tasks"][0]["number"], 31)
        self.assertEqual(repo_of(self.facts, "fain")["tasks"][0]["number"], 30)

    def test_task_lifecycle_events_are_kept(self) -> None:
        fain = repo_of(self.facts, "fain")
        kinds = [event["kind"] for event in fain["tasks"][0]["events"]]
        self.assertIn("создана", kinds)
        self.assertIn("взята в работу", kinds)
        self.assertIn("PR", kinds)

    def test_closed_task_carries_final_block(self) -> None:
        task = repo_of(self.facts, "sandbox")["tasks"][0]
        self.assertEqual(task["merge_sha"], "cd0725a0556")
        self.assertIn("Задача: Починить favicon", task["done"])
        self.assertIn("Verify: build=ok", task["verified"])
        self.assertIn("PR", task["summary"])

    def test_verdict_lands_in_project_section(self) -> None:
        verdicts = repo_of(self.facts, "sandbox")["verdicts"]
        self.assertEqual(len(verdicts), 1)
        self.assertEqual(verdicts[0]["verdict"], "done ✅")
        self.assertEqual(verdicts[0]["project"], "sandbox")

    def test_failure_lands_in_repo_section(self) -> None:
        gh = FakeGitHub(
            issues=[make_issue(26, "Упавшая задача", ["target:lab", "harness:failed"],
                               closed_at="2026-12-07T11:00:00Z", state="closed")],
            comments={26: [{"body": FAILURE_BODY, "created_at": "2026-12-07T11:01:00Z"}]},
        )
        facts = facts_for_day(gh)
        failures = repo_of(facts, "lab")["failures"]
        self.assertEqual([item["number"] for item in failures], [26])
        self.assertEqual(failures[0]["error"], "RuntimeError: agent timeout")

    def test_other_day_has_no_facts(self) -> None:
        facts = facts_for_day(self.gh, OTHER_DAY)
        for group in facts["repos"]:
            self.assertEqual(group["tasks"], [])
            self.assertEqual(group["failures"], [])

    def test_title_prefix_fallback_groups_by_project(self) -> None:
        """Issue без лейбла `target:<alias>` группируется по префиксу `[alias]`.

        Так же, как в `scripts/dispatch.py`: старые issue, созданные до
        появления лейбла, не должны теряться в секции `core`.
        """
        gh = FakeGitHub(
            issues=[make_issue(41, "[sandbox] Починить favicon", ["harness:done"],
                               closed_at="2026-12-07T10:00:00Z", state="closed")],
        )
        facts = facts_for_day(gh)
        self.assertEqual([task["number"] for task in repo_of(facts, "sandbox")["tasks"]], [41])
        # пустая секция `core` в файл дня не попадает
        self.assertNotIn("core", [group["alias"] for group in facts["repos"]])


class SafeEventsPaginationTest(unittest.TestCase):
    """G6: события issue читаются постранично, а не только первой страницей."""

    def _page(self, count: int) -> list[dict[str, Any]]:
        return [
            make_event("labeled", "2026-12-07T00:00:00Z", label=f"noise-{index}")
            for index in range(count)
        ]

    def test_second_page_is_read(self) -> None:
        pull = {
            "html_url": "https://github.com/o/sandbox/pull/9",
            "title": "PR",
            "pull_request": {"url": "https://api.github.com/pulls/9"},
        }
        gh = FakeGitHub(event_pages={24: [
            self._page(100),
            [make_event("cross-referenced", "2026-12-07T10:00:00Z", pull=pull)],
        ]})
        events = chronicle._safe_events(gh, "o/core", 24)
        self.assertEqual(len(events), 101)
        self.assertEqual(events[-1]["event"], "cross-referenced")
        paths = [path for path in gh.requested_paths if "/events" in path]
        self.assertTrue(any("page=1" in path for path in paths))
        self.assertTrue(any("page=2" in path for path in paths))

    def test_short_page_stops_pagination(self) -> None:
        gh = FakeGitHub(event_pages={24: [self._page(3), self._page(100)]})
        events = chronicle._safe_events(gh, "o/core", 24)
        self.assertEqual(len(events), 3)
        self.assertEqual(len([p for p in gh.requested_paths if "/events" in p]), 1)

    def test_max_pages_caps_requests(self) -> None:
        page = self._page(100)
        gh = FakeGitHub(event_pages={24: [page, page, page, page]})
        events = chronicle._safe_events(gh, "o/core", 24, max_pages=3)
        self.assertEqual(len(events), 300)
        self.assertEqual(len([p for p in gh.requested_paths if "/events" in p]), 3)

    def test_api_error_keeps_collected_pages(self) -> None:
        class FailSecondPage(FakeGitHub):
            def get(self, path: str, **kwargs: Any) -> Any:
                if "/events" in path and "page=2" in path:
                    raise HarnessError("events boom")
                return super().get(path, **kwargs)

        gh = FailSecondPage(event_pages={24: [self._page(100), self._page(1)]})
        events = chronicle._safe_events(gh, "o/core", 24)
        self.assertEqual(len(events), 100)


class ListIssuesByLabelErrorTest(unittest.TestCase):
    """G7: ошибка API списка issue логируется в stderr, а не глотается."""

    def test_api_error_is_logged(self) -> None:
        class Failing(FakeGitHub):
            def get(self, path: str, **kwargs: Any) -> Any:
                if "/issues?" in path and "labels=target%3Asandbox" in path:
                    raise HarnessError("boom 500")
                return super().get(path, **kwargs)

        gh = Failing(issues=[make_issue(24, "Задача", ["target:sandbox"])])
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            issues = chronicle.list_issues_by_label(gh, "o/core", "target:sandbox", DAY)
        self.assertEqual(issues, [])
        text = stderr.getvalue()
        self.assertIn("chronicle:", text)
        self.assertIn("target:sandbox", text)
        self.assertIn("boom 500", text)


DRIFT_TARGETS = TARGETS + [{
    "alias": "oauth-worker-tool",
    "repo": "o/oauth-worker-tool",
    "live_url": "",
    "founding_issue": 0,
}]


class AliasDriftTest(unittest.TestCase):
    """G8: `oauth-worker` и `oauth-worker-tool` — один проект, не две секции."""

    def _facts(
        self,
        issues: list[dict[str, Any]],
        comments: dict[int, list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        gh = FakeGitHub(issues=issues, comments=comments or {})
        return chronicle.collect_day_facts(
            gh, issue_repo="o/core", diary_issue=15, day=DAY, targets=DRIFT_TARGETS,
        )

    def test_canonical_alias_map(self) -> None:
        known = {"oauth-worker-tool", "sandbox"}
        self.assertEqual(
            chronicle.canonical_alias("oauth-worker", known), "oauth-worker-tool"
        )
        self.assertEqual(
            chronicle.canonical_alias("oauth-worker-tool", known), "oauth-worker-tool"
        )
        # Канона нет в манифестах — старый alias не теряется.
        self.assertEqual(
            chronicle.canonical_alias("oauth-worker", {"sandbox"}), "oauth-worker"
        )
        self.assertEqual(chronicle.canonical_alias("", known), "")

    def test_legacy_label_and_new_label_land_in_one_section(self) -> None:
        facts = self._facts([
            # Только старый лейбл (до переименования репо) и никаких
            # служебных меток: issue всё равно должен найтись.
            make_issue(50, "Старое имя", ["target:oauth-worker"],
                       closed_at="2026-12-07T10:00:00Z", state="closed"),
            make_issue(51, "Новое имя", ["target:oauth-worker-tool", "harness:task"],
                       created_at="2026-12-07T08:00:00Z"),
        ])
        aliases = [group["alias"] for group in facts["repos"]]
        self.assertNotIn("oauth-worker", aliases)
        group = repo_of(facts, "oauth-worker-tool")
        self.assertEqual(sorted(task["number"] for task in group["tasks"]), [50, 51])
        self.assertEqual(group["repo"], "o/oauth-worker-tool")

    def test_legacy_title_prefix_is_canonicalized(self) -> None:
        facts = self._facts([
            make_issue(52, "[oauth-worker] Задача", ["harness:done"],
                       closed_at="2026-12-07T10:00:00Z", state="closed"),
        ])
        self.assertEqual(
            [task["number"] for task in repo_of(facts, "oauth-worker-tool")["tasks"]],
            [52],
        )

    def test_verdict_project_is_canonicalized(self) -> None:
        body = VERDICT_BODY.replace("- Проект: sandbox", "- Проект: oauth-worker")
        facts = self._facts([], comments={15: [{
            "body": body,
            "created_at": "2026-12-07T09:00:00Z",
            "html_url": "https://github.com/o/core/issues/15#c1",
        }]})
        self.assertNotIn("oauth-worker", [group["alias"] for group in facts["repos"]])
        verdicts = repo_of(facts, "oauth-worker-tool")["verdicts"]
        self.assertEqual(len(verdicts), 1)
        self.assertEqual(verdicts[0]["project"], "oauth-worker")


class NoiseTest(unittest.TestCase):
    """Фонового шума в хронике нет (P4.6)."""

    def setUp(self) -> None:
        self.gh = FakeGitHub(
            issues=[make_issue(24, "Починить favicon", ["target:sandbox", "harness:done"],
                               closed_at="2026-12-07T10:00:00Z", state="closed")],
            comments={
                24: [{"body": MERGE_BODY, "created_at": "2026-12-07T10:01:00Z"}],
                15: [
                    {"body": DIGEST_BODY, "created_at": "2026-12-07T07:00:00Z",
                     "html_url": "https://github.com/o/core/issues/15#c1"},
                    {"body": HEALTH_BODY, "created_at": "2026-12-07T07:30:00Z",
                     "html_url": "https://github.com/o/core/issues/15#c2"},
                ],
            },
        )
        self.facts = facts_for_day(self.gh)

    def test_no_actions_runs_are_collected(self) -> None:
        self.assertNotIn("runs", self.facts)
        self.assertFalse([p for p in self.gh.requested_paths if "/actions/runs" in p])

    def test_no_diary_noise_in_facts(self) -> None:
        self.assertNotIn("diary", self.facts)
        blob = json.dumps(self.facts, ensure_ascii=False)
        self.assertNotIn("Дневной дайджест", blob)
        self.assertNotIn("Harness: health", blob)

    def test_no_noise_sections_in_markdown(self) -> None:
        text = chronicle.render_day_markdown(self.facts)
        self.assertNotIn("## Прогоны", text)
        self.assertNotIn("## Дневник", text)
        self.assertNotIn("дайджест", text.lower())
        self.assertNotIn("health", text.lower())

    def test_no_noise_on_site(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, self.facts)
            text = chronicle.build_site(root).read_text(encoding="utf-8")
        self.assertNotIn("Прогоны", text)
        self.assertNotIn("дайджест", text.lower())
        self.assertNotIn("прогонов", text.lower())


class DayFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self.gh = FakeGitHub(
            issues=[make_issue(24, "Починить favicon", ["target:sandbox", "harness:done"],
                               closed_at="2026-12-07T10:00:00Z", state="closed")],
            comments={24: [{"body": MERGE_BODY, "created_at": "2026-12-07T10:01:00Z"}]},
        )
        self.facts = facts_for_day(self.gh)

    def test_tree_layout_is_month_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = chronicle.write_day(root, self.facts)
            self.assertEqual(path.relative_to(root).as_posix(), "2026-12/2026-12-07.md")
            self.assertTrue(path.is_file())

    def test_idempotent_second_run_updates_same_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = chronicle.write_day(root, self.facts)
            text_first = first.read_text(encoding="utf-8")
            second = chronicle.write_day(root, self.facts)
            text_second = second.read_text(encoding="utf-8")
            self.assertEqual(first, second)
            self.assertEqual(text_first, text_second)
            # ни одного дубля заголовка/секции
            self.assertEqual(text_second.count("#### #24"), 1)
            self.assertEqual(text_second.count("### Задачи"), 1)
            self.assertEqual(len(list(root.rglob("*.md"))), 1)

    def test_idempotent_when_facts_grow(self) -> None:
        """Новый комментарий обновляет файл — старый текст не дублируется."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, self.facts)
            self.gh.comments[15] = [{
                "body": VERDICT_BODY, "created_at": "2026-12-07T09:00:00Z",
                "html_url": "u",
            }]
            facts = facts_for_day(self.gh)
            path = chronicle.write_day(root, facts)
            text = path.read_text(encoding="utf-8")
            self.assertEqual(text.count("### Вердикты тестирующего юзера"), 1)
            self.assertIn("done", text)
            self.assertEqual(len(list(root.rglob("*.md"))), 1)

    def test_markdown_has_human_sections(self) -> None:
        text = chronicle.render_day_markdown(self.facts)
        self.assertIn("# Хроника 2026-12-07", text)
        self.assertIn("## sandbox (`o/sandbox`)", text)
        self.assertIn("**Сделано**", text)
        self.assertIn("**Проверено**", text)
        self.assertIn("**Осталось**", text)
        self.assertIn("### Вердикты тестирующего юзера", text)
        self.assertIn("живой сайт: https://example.test/sandbox/", text)

    def test_parse_day_file_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = chronicle.write_day(root, self.facts)
            day, facts, raw = chronicle.parse_day_file(path)
            self.assertEqual(day, DAY)
            self.assertIsNotNone(facts)
            self.assertEqual(facts["version"], 2)
            self.assertEqual(repo_of(facts, "sandbox")["tasks"][0]["number"], 24)
            self.assertIn(chronicle.DAY_MARKER, raw)

    def test_legacy_v1_day_file_is_still_readable(self) -> None:
        """Старые опубликованные дни (маркер v1) не теряются."""
        legacy = {
            "date": "2026-12-01",
            "issue_repo": "o/core",
            "diary_issue": 15,
            "tasks": [{"number": 5, "title": "Старая задача", "url": "u", "summary": "PR"}],
            "failures": [],
            "verdicts": [],
            "runs": [{"id": 1}],
            "diary": [{"kind": "дайджест", "excerpt": "очередь"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-12-01.md"
            path.write_text(
                "# Хроника 2026-12-01\n\n"
                + chronicle.LEGACY_DAY_MARKER
                + "\n\n```json\n"
                + json.dumps(legacy, ensure_ascii=False)
                + "\n```\n",
                encoding="utf-8",
            )
            day, facts, _raw = chronicle.parse_day_file(path)
        self.assertEqual(day, "2026-12-01")
        self.assertIsNotNone(facts)
        self.assertEqual(facts["tasks"][0]["number"], 5)


class RedactTest(unittest.TestCase):
    def test_env_secret_is_redacted_in_day_file(self) -> None:
        secret = "super-secret-token-value"
        gh = FakeGitHub(
            issues=[make_issue(24, "Задача с токеном " + secret,
                               ["target:sandbox", "harness:done"],
                               closed_at="2026-12-07T10:00:00Z", state="closed")],
            comments={24: [{"body": "### Сделано\n\n- " + secret,
                            "created_at": "2026-12-07T10:01:00Z"}]},
        )
        with mock.patch.dict(os.environ, {"CHRONICLE_TEST_TOKEN": secret}):
            facts = facts_for_day(gh)
            text = chronicle.render_day_markdown(facts)
        self.assertNotIn(secret, text)
        self.assertIn("***", text)

    def test_high_confidence_pattern_is_redacted(self) -> None:
        token = "ghp_" + "a" * 30
        gh = FakeGitHub(
            issues=[make_issue(24, "Задача", ["target:sandbox", "harness:done"],
                               closed_at="2026-12-07T10:00:00Z", state="closed")],
            comments={24: [{"body": "### Сделано\n\n- " + token,
                            "created_at": "2026-12-07T10:01:00Z"}]},
        )
        facts = facts_for_day(gh)
        text = chronicle.render_day_markdown(facts)
        self.assertNotIn(token, text)
        self.assertIn("***", text)

    def test_site_does_not_leak_secret(self) -> None:
        secret = "nvapi-" + "b" * 40
        gh = FakeGitHub(
            issues=[make_issue(24, "Задача " + secret, ["target:sandbox", "harness:done"],
                               closed_at="2026-12-07T10:00:00Z", state="closed")],
        )
        facts = facts_for_day(gh)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, facts)
            index = chronicle.build_site(root)
            text = index.read_text(encoding="utf-8")
        self.assertNotIn(secret, text)


class SiteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.gh = FakeGitHub(
            issues=[
                make_issue(24, "Починить favicon", ["target:sandbox", "harness:done"],
                           closed_at="2026-12-07T10:00:00Z", state="closed"),
                make_issue(31, "Задача lab", ["target:lab", "harness:done"],
                           closed_at="2026-12-07T09:00:00Z", state="closed"),
            ],
            comments={24: [{"body": MERGE_BODY, "created_at": "2026-12-07T10:01:00Z"}]},
        )

    def test_site_header_contains_github_organization_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, facts_for_day(self.gh))
            index = chronicle.build_site(root)
            text = index.read_text(encoding="utf-8")
        header = text.split("<header>", 1)[1].split("</header>", 1)[0]
        self.assertIn(
            '<a class="github-link" href="https://github.com/free-autonomy-harness">GitHub</a>',
            header,
        )
        self.assertLess(header.index('class="github-link"'), header.index('id="q"'))

    def test_site_groups_by_repo_then_days(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, facts_for_day(self.gh, DAY))
            chronicle.write_day(root, facts_for_day(self.gh, OTHER_DAY))
            index = chronicle.build_site(root)
            text = index.read_text(encoding="utf-8")
        # секции репозиториев
        self.assertIn('id="r-sandbox"', text)
        self.assertIn('id="r-lab"', text)
        # дни внутри секции репозитория
        self.assertIn('id="d-sandbox-2026-12-07"', text)
        self.assertIn('id="d-lab-2026-12-07"', text)
        # навигация: репозиторий → дни
        self.assertIn('href="#r-sandbox"', text)
        self.assertIn('href="#d-sandbox-2026-12-07"', text)
        self.assertIn("Починить favicon", text)

    def test_site_is_self_contained(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, facts_for_day(self.gh))
            index = chronicle.build_site(root)
            text = index.read_text(encoding="utf-8")
        # без внешних зависимостей: нет ссылок на CDN/шрифты/скрипты
        self.assertNotIn("http://", text)
        self.assertNotIn("https://cdn", text)
        self.assertNotIn("<script src", text)
        self.assertIn("<style>", text)
        # поиск по тексту — встроенный JS
        self.assertIn('id="q"', text)
        self.assertIn("data-search", text)

    def test_site_ignores_non_day_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "README.md").write_text("# readme\n", encoding="utf-8")
            chronicle.write_day(root, facts_for_day(self.gh))
            index = chronicle.build_site(root)
            text = index.read_text(encoding="utf-8")
        self.assertNotIn("readme", text.lower())

    def test_site_file_is_written_next_to_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, facts_for_day(self.gh))
            index = chronicle.build_site(root)
            self.assertEqual(index, root / "index.html")
            self.assertTrue(index.is_file())


class SyncTest(unittest.TestCase):
    def _tree(self, root: Path) -> None:
        chronicle.write_day(root, {
            "version": 2, "date": DAY, "issue_repo": "o/core", "diary_issue": 15,
            "repos": [{
                "alias": "sandbox", "repo": "o/sandbox", "live_url": "", "founding_issue": 0,
                "tasks": [], "failures": [], "verdicts": [],
            }],
        })

    def test_sync_creates_branch_commit_and_pr(self) -> None:
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            result = chronicle.sync_tree(
                gh, repo="o/chronicle", root=root, base="main", branch="harness/chronicle"
            )
        paths = [path for path, _ in gh.posts]
        self.assertIn("/repos/o/chronicle/git/blobs", paths)
        self.assertIn("/repos/o/chronicle/git/trees", paths)
        self.assertIn("/repos/o/chronicle/git/commits", paths)
        self.assertIn("/repos/o/chronicle/git/refs", paths)
        self.assertEqual(len(gh.created_pulls), 1)
        pull = gh.created_pulls[0]
        self.assertEqual(pull["head"], "harness/chronicle")
        self.assertEqual(pull["base"], "main")
        self.assertIn("Хроника harness", pull["body"])
        self.assertEqual(result["pr_number"], 7)
        # merge не выполняется
        self.assertNotIn("merge", " ".join(paths))

    def test_stale_branch_without_open_pr_gets_unique_branch(self) -> None:
        """P2-8: осиротевшую общую ветку не форсим — уникальная ветка на прогон.

        Живой баг (второй прогон 2026-12-08): после squash-merge PR #1 ветка
        harness/chronicle указывала на старый коммит, и PATCH ref без force
        отдавал 422. Теперь force допустим только для ветки нашего
        открытого PR; без PR создаётся уникальная ветка.
        """
        class StaleBranchGitHub(FakeGitHub):
            def post(self, path: str, data: Any = None, **kwargs: Any) -> Any:
                if path.endswith("/git/refs") and (data or {}).get("ref") == "refs/heads/harness/chronicle":
                    raise GitHubError(422, "Update is not a fast forward")
                return super().post(path, data, **kwargs)

        gh = StaleBranchGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            result = chronicle.sync_tree(
                gh, repo="o/chronicle", root=root, base="main", branch="harness/chronicle"
            )
        self.assertEqual(gh.patches, [])
        self.assertEqual(result["branch"], "harness/chronicle-new-commit-s")
        self.assertEqual(gh.created_pulls[0]["head"], result["branch"])
        self.assertEqual(result["pr_number"], 7)

    def test_open_pr_branch_is_force_updated(self) -> None:
        """Свою ветку открытого PR обновляем force: PR тот же, контент новый."""
        class StaleBranchGitHub(FakeGitHub):
            def post(self, path: str, data: Any = None, **kwargs: Any) -> Any:
                if path.endswith("/git/refs") and (data or {}).get("ref") == "refs/heads/harness/chronicle":
                    raise GitHubError(422, "Update is not a fast forward")
                return super().post(path, data, **kwargs)

        gh = StaleBranchGitHub(pulls=[{"number": 9, "html_url": "https://x/9"}])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            result = chronicle.sync_tree(
                gh, repo="o/chronicle", root=root, base="main", branch="harness/chronicle"
            )
        self.assertEqual(len(gh.patches), 1)
        path, payload = gh.patches[0]
        self.assertTrue(path.endswith("/git/refs/heads/harness/chronicle"))
        self.assertEqual(payload, {"sha": "new-commit-sha", "force": True})
        self.assertEqual(result["pr_number"], 9)
        self.assertEqual(gh.created_pulls, [])

    def test_sync_merge_uses_exact_commit_sha(self) -> None:
        """P2-8: merge только по exact sha коммита, который мы опубликовали."""
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            with mock.patch.object(chronicle, "GitHub", return_value=gh):
                rc = chronicle.main([
                    "sync", "--out", str(root), "--repo", "o/chronicle", "--merge",
                ])
        self.assertEqual(rc, 0)
        self.assertEqual(
            gh.merged_pulls,
            [("o/chronicle", 7, "new-commit-sha", "squash")],
        )

    def test_sync_merge_failure_returns_nonzero(self) -> None:
        """P2-8: неудачный merge — non-zero (PR остаётся открытым)."""
        class DirtyGitHub(FakeGitHub):
            def merge_pull(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
                raise GitHubError(405, "Pull Request is not mergeable")

        gh = DirtyGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            with mock.patch.object(chronicle, "GitHub", return_value=gh):
                rc = chronicle.main([
                    "sync", "--out", str(root), "--repo", "o/chronicle", "--merge",
                ])
        self.assertEqual(rc, 1)
        self.assertEqual(len(gh.created_pulls), 1)

    def test_sync_does_not_publish_unmanaged_files(self) -> None:
        """В репозиторий-хронику идут только месячные md и index.html."""
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            (root / "README.md").write_text("# владелец\n", encoding="utf-8")
            (root / ".github").mkdir()
            (root / ".github" / "pages.yml").write_text("on: push\n", encoding="utf-8")
            result = chronicle.sync_tree(
                gh, repo="o/chronicle", root=root, branch="harness/chronicle"
            )
        self.assertEqual(result["files"], ["2026-12/2026-12-07.md"])
        blob_paths = [
            data.get("content")
            for path, data in gh.posts
            if path.endswith("/git/blobs")
        ]
        self.assertEqual(len(blob_paths), 1)

    def test_sync_keeps_remote_days_missing_locally(self) -> None:
        """Ежедневный прогон не стирает историю: sync аддитивен."""
        gh = FakeGitHub(tree=[
            {"path": "2026-11/2026-11-30.md", "type": "blob", "sha": "old-sha"},
            {"path": "README.md", "type": "blob", "sha": "readme-sha"},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            result = chronicle.sync_tree(gh, repo="o/chronicle", root=root)
        self.assertEqual(result["removed"], [])
        tree_payload = next(
            data for path, data in gh.posts if path.endswith("/git/trees")
        )
        deleted = [
            entry["path"] for entry in tree_payload["tree"]
            if entry.get("sha") is None
        ]
        self.assertEqual(deleted, [])

    def test_sync_prune_removes_remote_days(self) -> None:
        """Удаление — только явным --prune."""
        gh = FakeGitHub(tree=[
            {"path": "2026-11/2026-11-30.md", "type": "blob", "sha": "old-sha"},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            result = chronicle.sync_tree(gh, repo="o/chronicle", root=root, prune=True)
        self.assertEqual(result["removed"], ["2026-11/2026-11-30.md"])
        tree_payload = next(
            data for path, data in gh.posts if path.endswith("/git/trees")
        )
        deleted = [
            entry["path"] for entry in tree_payload["tree"]
            if entry.get("sha") is None
        ]
        self.assertEqual(deleted, ["2026-11/2026-11-30.md"])

    def test_sync_refuses_secret_content(self) -> None:
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "2026-12").mkdir(parents=True)
            (root / "2026-12" / "2026-12-07.md").write_text(
                "токен ghp_" + "c" * 30 + "\n", encoding="utf-8"
            )
            with self.assertRaises(HarnessError):
                chronicle.sync_tree(gh, repo="o/chronicle", root=root)
        self.assertEqual(gh.posts, [])

    def test_sync_pr_body_lists_published_files(self) -> None:
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            chronicle.sync_tree(gh, repo="o/chronicle", root=root)
        body = gh.created_pulls[0]["body"]
        self.assertIn("2026-12/2026-12-07.md", body)
        self.assertIn("Файлов опубликовано: 1", body)

    def test_sync_empty_tree_fails_closed(self) -> None:
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(HarnessError):
                chronicle.sync_tree(gh, repo="o/chronicle", root=Path(tmp))

    def test_sync_reuses_open_pull(self) -> None:
        gh = FakeGitHub(pulls=[{"number": 9, "html_url": "https://x/9"}])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            result = chronicle.sync_tree(
                gh, repo="o/chronicle", root=root, branch="harness/chronicle"
            )
        self.assertEqual(gh.created_pulls, [])
        self.assertEqual(result["pr_number"], 9)
        self.assertFalse(result["pr_created"])

    def test_dry_run_does_not_call_write_api(self) -> None:
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            result = chronicle.sync_tree(
                gh, repo="o/chronicle", root=root, dry_run=True
            )
        self.assertEqual(gh.posts, [])
        self.assertTrue(result["dry_run"])
        self.assertIn("2026-12/2026-12-07.md", result["files"])

    def test_resolve_repo_uses_default_owner(self) -> None:
        self.assertEqual(
            chronicle.resolve_repo("fah-chronicle", default_owner="org"),
            "org/fah-chronicle",
        )
        self.assertEqual(
            chronicle.resolve_repo("other/fah-chronicle", default_owner="org"),
            "other/fah-chronicle",
        )
        with self.assertRaises(HarnessError):
            chronicle.resolve_repo("")


class CliTest(unittest.TestCase):
    def _gh(self) -> FakeGitHub:
        return FakeGitHub(
            issues=[make_issue(24, "Починить favicon", ["target:sandbox", "harness:done"],
                               closed_at="2026-12-07T10:00:00Z", state="closed")],
            comments={24: [{"body": MERGE_BODY, "created_at": "2026-12-07T10:01:00Z"}]},
        )

    def test_day_cli_writes_file(self) -> None:
        gh = self._gh()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "chronicle"
            with mock.patch.object(chronicle, "GitHub", return_value=gh), \
                    mock.patch.object(chronicle, "load_target_manifests", return_value=TARGETS):
                code = chronicle.main([
                    "day", "--issue-repo", "o/core", "--diary-issue", "15",
                    "--date", DAY, "--out", str(out),
                ])
            self.assertEqual(code, 0)
            self.assertTrue((out / "2026-12" / "2026-12-07.md").is_file())

    def test_day_cli_json_output(self) -> None:
        gh = self._gh()
        import contextlib
        import io

        buffer = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(chronicle, "GitHub", return_value=gh), \
                    mock.patch.object(chronicle, "load_target_manifests", return_value=TARGETS), \
                    contextlib.redirect_stdout(buffer):
                code = chronicle.main([
                    "day", "--issue-repo", "o/core", "--date", DAY,
                    "--out", str(Path(tmp) / "chronicle"), "--json",
                ])
        self.assertEqual(code, 0)
        payload = json.loads(buffer.getvalue().split("\nchronicle day written")[0])
        self.assertEqual(payload["date"], DAY)
        self.assertEqual(payload["version"], 2)

    def test_site_cli_writes_index(self) -> None:
        gh = self._gh()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "chronicle"
            with mock.patch.object(chronicle, "GitHub", return_value=gh), \
                    mock.patch.object(chronicle, "load_target_manifests", return_value=TARGETS):
                chronicle.main([
                    "day", "--issue-repo", "o/core", "--date", DAY, "--out", str(out),
                ])
                code = chronicle.main(["site", "--out", str(out)])
            self.assertEqual(code, 0)
            self.assertTrue((out / "index.html").is_file())

    def test_sync_cli_dry_run(self) -> None:
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "chronicle"
            (out / "2026-12").mkdir(parents=True)
            (out / "2026-12" / "2026-12-07.md").write_text("# day\n", encoding="utf-8")
            with mock.patch.object(chronicle, "GitHub", return_value=gh):
                code = chronicle.main([
                    "sync", "--out", str(out), "--repo", "o/chronicle", "--dry-run",
                ])
        self.assertEqual(code, 0)
        self.assertEqual(gh.posts, [])

    def test_invalid_date_is_error(self) -> None:
        gh = self._gh()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(chronicle, "GitHub", return_value=gh):
                code = chronicle.main([
                    "day", "--issue-repo", "o/core", "--date", "07.12.2026",
                    "--out", str(Path(tmp) / "chronicle"),
                ])
        self.assertEqual(code, 1)

    def test_missing_subcommand_is_usage_error(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            chronicle.main([])
        self.assertEqual(ctx.exception.code, 2)

    def test_chronicle_repo_from_env(self) -> None:
        with mock.patch.dict(os.environ, {"HARNESS_CHRONICLE_REPO": "org/other"}):
            parser = chronicle.build_parser()
            args = parser.parse_args(["sync"])
        self.assertEqual(args.repo, "org/other")

    def test_sync_prune_is_opt_in(self) -> None:
        parser = chronicle.build_parser()
        self.assertFalse(parser.parse_args(["sync"]).prune)
        self.assertTrue(parser.parse_args(["sync", "--prune"]).prune)

    def test_sync_cli_publishes_managed_files_only(self) -> None:
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "chronicle"
            (out / "2026-12").mkdir(parents=True)
            (out / "2026-12" / "2026-12-07.md").write_text("# day\n", encoding="utf-8")
            (out / "README.md").write_text("# не наше\n", encoding="utf-8")
            with mock.patch.object(chronicle, "GitHub", return_value=gh):
                code = chronicle.main([
                    "sync", "--out", str(out), "--repo", "o/chronicle",
                ])
        self.assertEqual(code, 0)
        self.assertEqual(len(gh.created_pulls), 1)
        self.assertIn("2026-12/2026-12-07.md", gh.created_pulls[0]["body"])
        self.assertNotIn("README.md", gh.created_pulls[0]["body"])


LAB_VERDICT_NO_ISSUE = """<!-- test-user:verdict -->

- Проект: lab
- Вердикт: continue ⚠️
- Дата: 2026-12-07
- Расхождений: 2
- Живой URL: https://example.test/lab/
"""

# «Ишью» есть, но это не ссылка на GitHub-issue — надёжно определить номер
# нельзя по самому полю, нужен откат к родительскому ишью проекта.
BAD_ISSUE_VERDICT = """<!-- test-user:verdict -->

- Проект: lab
- Вердикт: done ✅
- Дата: 2026-12-07
- Расхождений: 0
- Ишью: не ссылка
"""

GHOST_VERDICT = """<!-- test-user:verdict -->

- Проект: ghost
- Вердикт: continue ⚠️
- Дата: 2026-12-07
- Расхождений: 1
"""


class VerdictIssueLinkTest(unittest.TestCase):
    """Вердикт тест-юзера кликабелен: ведёт на issue, где он опубликован."""

    def _facts(self, body: str, comment_day: str = DAY) -> dict[str, Any]:
        gh = FakeGitHub(comments={
            15: [{"body": body, "created_at": f"{comment_day}T09:00:00Z",
                  "html_url": "https://github.com/o/core/issues/15#c1"}],
        })
        return facts_for_day(gh)

    def test_issue_url_taken_from_diary_note(self) -> None:
        facts = self._facts(VERDICT_BODY)
        verdict = repo_of(facts, "sandbox")["verdicts"][0]
        self.assertEqual(verdict["issue_url"], "https://github.com/o/core/issues/13")

    def test_missing_issue_field_falls_back_to_parent_issue(self) -> None:
        facts = self._facts(LAB_VERDICT_NO_ISSUE)
        verdict = repo_of(facts, "lab")["verdicts"][0]
        # у lab founding_issue = 16 (TARGETS), живёт в issue_repo
        self.assertEqual(verdict["issue_url"], "https://github.com/o/core/issues/16")

    def test_unparseable_issue_field_falls_back_to_parent_issue(self) -> None:
        facts = self._facts(BAD_ISSUE_VERDICT)
        verdict = repo_of(facts, "lab")["verdicts"][0]
        self.assertEqual(verdict["issue_url"], "https://github.com/o/core/issues/16")

    def test_no_issue_anywhere_means_no_invented_url(self) -> None:
        facts = self._facts(GHOST_VERDICT)
        verdict = repo_of(facts, "ghost")["verdicts"][0]
        self.assertEqual(verdict["issue_url"], "")

    def test_markdown_verdict_links_to_issue(self) -> None:
        md = chronicle.render_day_markdown(self._facts(VERDICT_BODY))
        self.assertIn("[#13](https://github.com/o/core/issues/13)", md)

    def test_markdown_verdict_without_url_has_no_link(self) -> None:
        md = chronicle.render_day_markdown(self._facts(GHOST_VERDICT))
        table = md.split("### Вердикты", 1)[1].split("## Аудит", 1)[0]
        self.assertNotIn("http", table)
        self.assertIn("| — |", table)

    def test_html_verdict_is_clickable_link(self) -> None:
        facts = self._facts(VERDICT_BODY)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, facts)
            text = chronicle.build_site(root).read_text(encoding="utf-8")
        self.assertIn(
            '<a href="https://github.com/o/core/issues/13">done ✅</a>', text,
        )

    def test_html_verdict_fallback_links_to_parent_issue(self) -> None:
        facts = self._facts(LAB_VERDICT_NO_ISSUE)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, facts)
            text = chronicle.build_site(root).read_text(encoding="utf-8")
        self.assertIn(
            '<a href="https://github.com/o/core/issues/16">continue ⚠️</a>', text,
        )

    def test_html_verdict_without_url_stays_plain_text(self) -> None:
        facts = self._facts(GHOST_VERDICT)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, facts)
            text = chronicle.build_site(root).read_text(encoding="utf-8")
        self.assertIn("<li>continue ⚠️", text)
        self.assertNotIn('<a href="https://github.com/o/core/issues/0">', text)


class TargetManifestTest(unittest.TestCase):
    def test_manifests_are_read_from_core_targets(self) -> None:
        manifests = chronicle.load_target_manifests()
        aliases = {item["alias"] for item in manifests}
        self.assertIn("sandbox", aliases)
        self.assertIn("core", aliases)
        sandbox = next(item for item in manifests if item["alias"] == "sandbox")
        self.assertEqual(sandbox["repo"], "free-autonomy-harness/harness-sandbox")
        self.assertEqual(sandbox["founding_issue"], 13)
        self.assertIn("harness-sandbox", sandbox["live_url"])

    def test_missing_pyyaml_raises_loud(self) -> None:
        """S1: нет PyYAML → HarnessError, а не молчаливый пустой список."""
        with mock.patch.object(
            chronicle,
            "load_target",
            side_effect=HarnessError("PyYAML is required (pip install -r requirements.txt)"),
        ):
            with self.assertRaises(HarnessError):
                chronicle.load_target_manifests()

    def test_broken_manifest_skipped(self) -> None:
        """S1: битый отдельный манифест пропускается, остальные читаются."""
        def fake_load(alias: str) -> dict[str, Any]:
            if alias == "sandbox":
                raise HarnessError(f"target {alias}: missing repo")
            return {"alias": alias, "repo": f"o/{alias}"}

        with mock.patch.object(chronicle, "load_target", side_effect=fake_load):
            manifests = chronicle.load_target_manifests()
        aliases = {item["alias"] for item in manifests}
        self.assertNotIn("sandbox", aliases)
        self.assertIn("core", aliases)

    def test_day_facts_carry_manifest_metadata(self) -> None:
        """S1(b): факты дня содержат repo/live_url/founding_issue из манифеста."""
        gh = FakeGitHub(
            issues=[make_issue(24, "Починить favicon", ["target:sandbox", "harness:done"],
                               closed_at="2026-12-07T10:00:00Z", state="closed")],
            comments={24: [{"body": MERGE_BODY, "created_at": "2026-12-07T10:01:00Z"}]},
        )
        facts = facts_for_day(gh)
        sandbox = repo_of(facts, "sandbox")
        manifest = next(item for item in TARGETS if item["alias"] == "sandbox")
        self.assertEqual(sandbox["repo"], manifest["repo"])
        self.assertEqual(sandbox["live_url"], manifest["live_url"])
        self.assertEqual(sandbox["founding_issue"], manifest["founding_issue"])


class AuditFactsTest(unittest.TestCase):
    """S2: аудит получает реальный diary issue; ошибка аудита ≠ PASS."""

    def setUp(self) -> None:
        self.gh = FakeGitHub(
            issues=[make_issue(24, "Починить favicon", ["target:sandbox", "harness:done"],
                               closed_at="2026-12-07T10:00:00Z", state="closed")],
        )

    def test_audit_receives_real_diary_issue(self) -> None:
        captured: dict[str, Any] = {}

        def fake_audit(gh: Any, **kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return {"cap_violations": [], "kernel_pushes": [], "passed": True}

        with mock.patch("scripts.audit_autonomy.audit", side_effect=fake_audit):
            facts = facts_for_day(self.gh)
        self.assertEqual(captured.get("diary_issue"), 15)
        self.assertEqual(facts["audit"]["status"], "ok")
        self.assertTrue(facts["audit"]["passed"])

    def test_audit_error_is_not_pass(self) -> None:
        with mock.patch(
            "scripts.audit_autonomy.audit", side_effect=RuntimeError("boom")
        ):
            facts = facts_for_day(self.gh)
        audit = facts["audit"]
        self.assertFalse(audit["passed"])
        self.assertEqual(audit["status"], "error")
        self.assertIn("boom", audit["error"])
        text = chronicle.render_day_markdown(facts)
        self.assertIn("ОШИБКА", text)
        self.assertNotIn("**PASS**", text)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, facts)
            card = chronicle.build_site(root).read_text(encoding="utf-8")
        self.assertIn("ОШИБКА", card)


class DayReposV1Test(unittest.TestCase):
    """S3: v1-дни — задачи/провалы в core, вердикты по verdict['project']."""

    V1_FACTS = {
        "version": 1,
        "date": "2026-12-01",
        "issue_repo": "o/core",
        "diary_issue": 15,
        "tasks": [{"number": 5, "title": "Старая задача", "url": "u", "summary": "PR"}],
        "failures": [{"number": 6, "title": "Старый провал", "url": "u", "error": "boom"}],
        "verdicts": [
            {"verdict": "done ✅", "project": "sandbox", "at": "2026-12-01T09:00:00Z"},
            {"verdict": "fail ❌", "project": "lab", "at": "2026-12-01T10:00:00Z"},
            {"verdict": "done ✅", "project": "", "at": "2026-12-01T11:00:00Z"},
        ],
    }

    def test_v1_verdicts_split_by_project(self) -> None:
        entry = {"date": "2026-12-01", "facts": self.V1_FACTS, "raw": ""}
        repos = chronicle.day_repos(entry)
        aliases = [group["alias"] for group in repos]
        self.assertEqual(aliases, sorted(aliases))
        by_alias = {group["alias"]: group for group in repos}
        # задачи и провалы остались в core; туда же — вердикт без проекта
        self.assertEqual([t["number"] for t in by_alias["core"]["tasks"]], [5])
        self.assertEqual([f["number"] for f in by_alias["core"]["failures"]], [6])
        self.assertEqual([v["project"] for v in by_alias["core"]["verdicts"]], [""])
        # вердикты разложены по проектам; пустые группы отсутствуют
        self.assertEqual([v["project"] for v in by_alias["sandbox"]["verdicts"]], ["sandbox"])
        self.assertEqual(by_alias["sandbox"]["tasks"], [])
        self.assertEqual([v["project"] for v in by_alias["lab"]["verdicts"]], ["lab"])
        for group in repos:
            self.assertTrue(group["tasks"] or group["failures"] or group["verdicts"])

    def test_v1_empty_groups_are_dropped(self) -> None:
        facts = dict(self.V1_FACTS)
        facts["tasks"] = []
        facts["failures"] = []
        facts["verdicts"] = [
            {"verdict": "done ✅", "project": "sandbox", "at": "2026-12-01T09:00:00Z"},
        ]
        repos = chronicle.day_repos({"date": "2026-12-01", "facts": facts, "raw": ""})
        self.assertEqual([group["alias"] for group in repos], ["sandbox"])

    def test_v1_no_content_returns_empty(self) -> None:
        facts = {"version": 1, "date": "2026-12-01", "issue_repo": "o/core"}
        self.assertEqual(chronicle.day_repos({"date": "2026-12-01", "facts": facts}), [])


class SiteAuditOnceTest(unittest.TestCase):
    """S3: аудит на сайте показывается один раз в день, не на каждый репозиторий."""

    def test_site_renders_audit_once_per_day(self) -> None:
        gh = FakeGitHub(
            issues=[
                make_issue(24, "Починить favicon", ["target:sandbox", "harness:done"],
                           closed_at="2026-12-07T10:00:00Z", state="closed"),
                make_issue(31, "Задача lab", ["target:lab", "harness:done"],
                           closed_at="2026-12-07T09:00:00Z", state="closed"),
            ],
            comments={24: [{"body": MERGE_BODY, "created_at": "2026-12-07T10:01:00Z"}]},
        )
        with mock.patch(
            "scripts.audit_autonomy.audit",
            return_value={"cap_violations": [], "kernel_pushes": [], "passed": True},
        ):
            facts = facts_for_day(gh)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, facts)
            text = chronicle.build_site(root).read_text(encoding="utf-8")
        self.assertEqual(text.count("аудит:"), 1)


def minimal_facts(
    day: str = DAY, *, task_number: int = 1, title: str = "Задача"
) -> dict[str, Any]:
    """Минимальные валидные факты дня (одна задача в sandbox)."""
    return {
        "version": 2,
        "date": day,
        "issue_repo": "o/core",
        "diary_issue": 15,
        "repos": [{
            "alias": "sandbox",
            "repo": "o/sandbox",
            "live_url": "",
            "founding_issue": 0,
            "tasks": [{
                "number": task_number,
                "title": title,
                "url": f"https://github.com/o/core/issues/{task_number}",
                "created_at": f"{day}T08:00:00Z",
                "closed_at": "",
                "status": "в работе",
                "events": [],
                "done": [],
                "verified": [],
                "remaining": [],
                "pr_url": "",
                "merge_sha": "",
                "summary": "",
            }],
            "failures": [],
            "verdicts": [],
        }],
        "errors": [],
        "audit": {
            "status": "ok", "cap_violations": [], "kernel_pushes": [], "passed": True,
        },
    }


class SafeFetchErrorTest(unittest.TestCase):
    """P1-1: сбой API помечается флагом, а не выглядит как пустой список."""

    def test_comments_error_flag(self) -> None:
        class Failing(FakeGitHub):
            def issue_comments(self, repo: str, number: int, **kwargs: Any) -> list[dict[str, Any]]:
                raise HarnessError("comments boom")

        result = chronicle._safe_comments(Failing(), "o/core", 24)
        self.assertEqual(result, [])
        self.assertTrue(result.error)

    def test_comments_ok_without_flag(self) -> None:
        gh = FakeGitHub(comments={24: [{"body": "x"}]})
        result = chronicle._safe_comments(gh, "o/core", 24)
        self.assertEqual(len(result), 1)
        self.assertFalse(result.error)

    def test_events_error_flag(self) -> None:
        class Failing(FakeGitHub):
            def get(self, path: str, **kwargs: Any) -> Any:
                if "/events" in path:
                    raise HarnessError("events boom")
                return super().get(path, **kwargs)

        result = chronicle._safe_events(Failing(), "o/core", 24)
        self.assertEqual(result, [])
        self.assertTrue(result.error)

    def test_events_error_after_first_page_keeps_events(self) -> None:
        class FailSecondPage(FakeGitHub):
            def get(self, path: str, **kwargs: Any) -> Any:
                if "/events" in path and "page=2" in path:
                    raise HarnessError("events boom")
                return super().get(path, **kwargs)

        page = [
            make_event("labeled", "2026-12-07T00:00:00Z", label=f"noise-{index}")
            for index in range(100)
        ]
        gh = FailSecondPage(event_pages={24: [page, []]})
        result = chronicle._safe_events(gh, "o/core", 24)
        self.assertEqual(len(result), 100)
        self.assertTrue(result.error)

    def test_list_issues_error_fills_errors(self) -> None:
        class Failing(FakeGitHub):
            def get(self, path: str, **kwargs: Any) -> Any:
                if "/issues?" in path:
                    raise HarnessError("boom 500")
                return super().get(path, **kwargs)

        errors: list[str] = []
        with contextlib.redirect_stderr(io.StringIO()):
            issues = chronicle.list_issues_by_label(
                Failing(), "o/core", "target:sandbox", DAY, errors=errors
            )
        self.assertEqual(issues, [])
        self.assertEqual(len(errors), 1)
        self.assertIn("target:sandbox", errors[0])

    def test_collect_day_records_errors(self) -> None:
        class Failing(FakeGitHub):
            def issue_comments(self, repo: str, number: int, **kwargs: Any) -> list[dict[str, Any]]:
                raise HarnessError("comments boom")

        gh = Failing(issues=[make_issue(24, "Задача", ["target:sandbox"])])
        facts = facts_for_day(gh)
        self.assertIn("comments #24 not read", facts["errors"])

    def test_clean_day_has_no_errors(self) -> None:
        gh = FakeGitHub(issues=[make_issue(24, "Задача", ["target:sandbox"])])
        self.assertEqual(facts_for_day(gh)["errors"], [])


class DayErrorNoOverwriteTest(unittest.TestCase):
    """P1-1: сбой API не перезаписывает день частичными фактами."""

    def _failing_gh(self) -> FakeGitHub:
        class Failing(FakeGitHub):
            def issue_comments(self, repo: str, number: int, **kwargs: Any) -> list[dict[str, Any]]:
                raise HarnessError("comments boom")

        # issue без событий дня: новых фактов нет
        return Failing(issues=[make_issue(24, "Задача", ["target:sandbox"])])

    def _run(self, gh: FakeGitHub, out: Path) -> int:
        with mock.patch.object(chronicle, "GitHub", return_value=gh), \
                mock.patch.object(chronicle, "load_target_manifests", return_value=TARGETS), \
                mock.patch(
                    "scripts.audit_autonomy.audit",
                    return_value={"cap_violations": [], "kernel_pushes": [], "passed": True},
                ), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            return chronicle.main([
                "day", "--issue-repo", "o/core", "--date", DAY, "--out", str(out),
            ])

    def test_no_facts_and_error_does_not_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "chronicle"
            self.assertEqual(self._run(self._failing_gh(), out), 1)
            self.assertFalse((out / "2026-12" / f"{DAY}.md").exists())

    def test_error_unions_with_existing_day(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "chronicle"
            chronicle.write_day(out, minimal_facts(task_number=99, title="Старый факт"))
            self.assertEqual(self._run(self._failing_gh(), out), 0)
            _day, facts, _raw = chronicle.parse_day_file(out / "2026-12" / f"{DAY}.md")
            self.assertIsNotNone(facts)
            numbers = [task["number"] for task in repo_of(facts, "sandbox")["tasks"]]
            self.assertIn(99, numbers)

    def test_error_with_some_facts_writes_partial(self) -> None:
        class Failing(FakeGitHub):
            def issue_comments(self, repo: str, number: int, **kwargs: Any) -> list[dict[str, Any]]:
                raise HarnessError("comments boom")

        gh = Failing(issues=[make_issue(
            24, "Закрытая сегодня", ["target:sandbox", "harness:done"],
            closed_at=f"{DAY}T10:00:00Z", state="closed",
        )])
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "chronicle"
            self.assertEqual(self._run(gh, out), 0)
            _day, facts, _raw = chronicle.parse_day_file(out / "2026-12" / f"{DAY}.md")
            self.assertEqual(
                [task["number"] for task in repo_of(facts, "sandbox")["tasks"]], [24]
            )


class DayTailLookbackTest(unittest.TestCase):
    """P1-2: первый прогон нового дня пересобирает хвост вчерашнего."""

    def _run(self, gh: FakeGitHub, out: Path, *extra: str) -> int:
        with mock.patch.object(chronicle, "GitHub", return_value=gh), \
                mock.patch.object(chronicle, "load_target_manifests", return_value=TARGETS), \
                mock.patch(
                    "scripts.audit_autonomy.audit",
                    return_value={"cap_violations": [], "kernel_pushes": [], "passed": True},
                ), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            return chronicle.main([
                "day", "--issue-repo", "o/core", "--out", str(out), *extra,
            ])

    def _yesterday(self) -> str:
        return (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()

    def _gh(self, closed_at: str) -> FakeGitHub:
        return FakeGitHub(issues=[make_issue(
            24, "Хвост дня", ["target:sandbox", "harness:done"],
            closed_at=closed_at, state="closed",
        )])

    def test_first_run_rebuilds_yesterday_tail(self) -> None:
        yesterday = self._yesterday()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "chronicle"
            self.assertEqual(self._run(self._gh(f"{yesterday}T23:50:00Z"), out), 0)
            path = out / yesterday[:7] / f"{yesterday}.md"
            self.assertTrue(path.is_file())
            _day, facts, _raw = chronicle.parse_day_file(path)
            self.assertEqual(
                [task["number"] for task in repo_of(facts, "sandbox")["tasks"]], [24]
            )

    def test_existing_today_file_skips_lookback(self) -> None:
        yesterday = self._yesterday()
        today = datetime.now(timezone.utc).date().isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "chronicle"
            chronicle.write_day(out, minimal_facts(day=today))
            self.assertEqual(self._run(self._gh(f"{yesterday}T23:50:00Z"), out), 0)
            self.assertFalse((out / yesterday[:7] / f"{yesterday}.md").exists())

    def test_explicit_date_skips_lookback(self) -> None:
        day = self._yesterday()
        day_before = (datetime.fromisoformat(day).date() - timedelta(days=1)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "chronicle"
            self.assertEqual(self._run(self._gh(f"{day}T10:00:00Z"), out, "--date", day), 0)
            self.assertFalse((out / day_before[:7] / f"{day_before}.md").exists())

    def test_lookback_unions_existing_yesterday(self) -> None:
        yesterday = self._yesterday()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "chronicle"
            chronicle.write_day(out, minimal_facts(day=yesterday, task_number=99))
            self.assertEqual(self._run(self._gh(f"{yesterday}T23:50:00Z"), out), 0)
            _day, facts, _raw = chronicle.parse_day_file(
                out / yesterday[:7] / f"{yesterday}.md"
            )
            numbers = [task["number"] for task in repo_of(facts, "sandbox")["tasks"]]
            self.assertIn(24, numbers)
            self.assertIn(99, numbers)


class MergeFactsTest(unittest.TestCase):
    """P1-1/P1-2: union не теряет уже собранные факты."""

    def test_union_merges_task_events_and_verdicts(self) -> None:
        old = minimal_facts()
        old["repos"][0]["tasks"][0]["events"] = [
            {"kind": "PR", "at": f"{DAY}T09:00:00Z", "url": "u1"},
        ]
        old["repos"][0]["verdicts"] = [
            {"at": f"{DAY}T08:00:00Z", "verdict": "done", "project": "sandbox"},
        ]
        new = minimal_facts()
        new["repos"][0]["tasks"][0]["events"] = [
            {"kind": "закрыта", "at": f"{DAY}T10:00:00Z", "url": ""},
        ]
        merged = chronicle.merge_facts(old, new)
        group = repo_of(merged, "sandbox")
        self.assertEqual(
            [event["kind"] for event in group["tasks"][0]["events"]],
            ["PR", "закрыта"],
        )
        self.assertEqual([item["verdict"] for item in group["verdicts"]], ["done"])

    def test_audit_error_does_not_replace_ok_audit(self) -> None:
        old = minimal_facts()
        new = minimal_facts()
        new["audit"] = {"status": "error", "error": "boom", "passed": False}
        merged = chronicle.merge_facts(old, new)
        self.assertEqual(merged["audit"]["status"], "ok")
        self.assertTrue(merged["audit"]["passed"])

    def test_other_day_is_not_merged(self) -> None:
        merged = chronicle.merge_facts(
            minimal_facts(day=OTHER_DAY), minimal_facts(day=DAY)
        )
        self.assertEqual(merged["date"], DAY)
        self.assertEqual(
            [task["number"] for task in repo_of(merged, "sandbox")["tasks"]], [1]
        )


class AuditDeterminismTest(unittest.TestCase):
    """P2-4: аудит дня считается от конца UTC-дня, а не от «сейчас»."""

    def test_audit_now_is_end_of_day_and_stable(self) -> None:
        captured: list[datetime] = []

        def fake_audit(gh: Any, **kwargs: Any) -> dict[str, Any]:
            captured.append(kwargs["now"])
            return {"cap_violations": [], "kernel_pushes": [], "passed": True}

        with mock.patch("scripts.audit_autonomy.audit", side_effect=fake_audit):
            first = chronicle.audit_facts(
                FakeGitHub(), day=DAY, issue_repo="o/core", diary_issue=15
            )
            second = chronicle.audit_facts(
                FakeGitHub(), day=DAY, issue_repo="o/core", diary_issue=15
            )
        self.assertEqual(captured[0], captured[1])
        self.assertEqual(
            captured[0], datetime(2026, 12, 7, 23, 59, 59, tzinfo=timezone.utc)
        )
        self.assertEqual(first, second)


class AuditErrorNotPassTest(unittest.TestCase):
    """P2-5: ошибка аудита → passed False / ERROR, никогда не PASS."""

    def test_report_with_error_is_not_pass(self) -> None:
        with mock.patch(
            "scripts.audit_autonomy.audit",
            return_value={"status": "error", "error": "boom", "passed": True},
        ):
            facts = facts_for_day(FakeGitHub())
        self.assertFalse(facts["audit"]["passed"])
        self.assertEqual(facts["audit"]["status"], "error")
        self.assertEqual(chronicle._audit_badge(facts["audit"]), "ОШИБКА")

    def test_non_dict_report_is_error(self) -> None:
        with mock.patch("scripts.audit_autonomy.audit", return_value=[]):
            facts = facts_for_day(FakeGitHub())
        self.assertFalse(facts["audit"]["passed"])
        self.assertEqual(facts["audit"]["status"], "error")

    def test_badge_never_defaults_to_pass(self) -> None:
        self.assertEqual(chronicle._audit_badge({"status": "ok"}), "FAIL")
        self.assertEqual(chronicle._audit_badge({"status": "ok", "passed": True}), "PASS")
        self.assertEqual(
            chronicle._audit_badge({"status": "error", "passed": True}), "ОШИБКА"
        )


class SecretSlotsRedactTest(unittest.TestCase):
    """P2-6: слоты `*_API_KEY_1..N` и env-значения в contains_secret_value."""

    SECRET = "slot-secret-value-123"

    def test_slot_env_is_redacted(self) -> None:
        with mock.patch.dict(os.environ, {"NVIDIA_API_KEY_1": self.SECRET}):
            text = chronicle.redact_text(f"key={self.SECRET}")
        self.assertNotIn(self.SECRET, text)
        self.assertIn("***", text)

    def test_slot_env_is_secret_value(self) -> None:
        with mock.patch.dict(os.environ, {"NVIDIA_API_KEY_1": self.SECRET}):
            self.assertTrue(common.contains_secret_value(f"x {self.SECRET} y"))

    def test_non_secret_names_are_ignored(self) -> None:
        with mock.patch.dict(
            os.environ, {"MONKEY": self.SECRET, "HARNESS_KEY_SLOTS": self.SECRET}
        ):
            self.assertNotIn(self.SECRET, common.secret_env_values())
            self.assertFalse(common.contains_secret_value(self.SECRET))

    def test_slot_value_redacted_in_day_file(self) -> None:
        gh = FakeGitHub(issues=[make_issue(
            24, f"Задача {self.SECRET}", ["target:sandbox", "harness:done"],
            closed_at=f"{DAY}T10:00:00Z", state="closed",
        )])
        with mock.patch.dict(os.environ, {"NVIDIA_API_KEY_1": self.SECRET}):
            facts = facts_for_day(gh)
            with tempfile.TemporaryDirectory() as tmp:
                path = chronicle.write_day(Path(tmp), facts)
                text = path.read_text(encoding="utf-8")
        self.assertNotIn(self.SECRET, text)

    def test_sync_refuses_slot_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "2026-12").mkdir()
            (root / "2026-12" / f"{DAY}.md").write_text(
                f"key {self.SECRET}\n", encoding="utf-8"
            )
            with mock.patch.dict(os.environ, {"NVIDIA_API_KEY_1": self.SECRET}):
                with self.assertRaises(HarnessError):
                    chronicle.sync_tree(FakeGitHub(), repo="o/chronicle", root=root)


class DayFileParseRobustnessTest(unittest.TestCase):
    """P2-7: жадно до последнего ```; маркер только отдельной строкой."""

    def test_fence_inside_json_string_is_parsed(self) -> None:
        facts = minimal_facts()
        facts["repos"][0]["tasks"][0]["done"] = ["код ```json внутри ``` и ```"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / f"{DAY}.md"
            path.write_text(chronicle.render_day_markdown(facts), encoding="utf-8")
            _day, parsed, _raw = chronicle.parse_day_file(path)
        self.assertIsNotNone(parsed)
        self.assertEqual(
            parsed["repos"][0]["tasks"][0]["done"], ["код ```json внутри ``` и ```"]
        )

    def test_inline_marker_does_not_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / f"{DAY}.md"
            path.write_text(
                f"# день\n\nтекст {chronicle.DAY_MARKER} в строке\n\n```json\n"
                + json.dumps(minimal_facts())
                + "\n```\n",
                encoding="utf-8",
            )
            _day, parsed, _raw = chronicle.parse_day_file(path)
        self.assertIsNone(parsed)


class BuildSiteSanityTest(unittest.TestCase):
    """P2-10: пустой/битый сайт не публикуется."""

    def test_empty_tree_fails_without_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(HarnessError):
                chronicle.build_site(root)
            self.assertFalse((root / "index.html").exists())

    def test_unparseable_day_fails_without_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "2026-12").mkdir()
            (root / "2026-12" / f"{DAY}.md").write_text("# без фактов\n", encoding="utf-8")
            with self.assertRaises(HarnessError):
                chronicle.build_site(root)
            self.assertFalse((root / "index.html").exists())

    def test_valid_day_writes_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, minimal_facts())
            index = chronicle.build_site(root)
            self.assertTrue(index.is_file())


class VerdictRedactTest(unittest.TestCase):
    """P2-11: вердикты/факты редактируются до записи файла и сайта."""

    def test_verdict_fields_redacted_in_day_file(self) -> None:
        secret = "verdict-secret-123456"
        body = VERDICT_BODY.replace("- Проект: sandbox", f"- Проект: sandbox{secret}")
        gh = FakeGitHub(comments={15: [{
            "body": body,
            "created_at": f"{DAY}T09:00:00Z",
            "html_url": "https://github.com/o/core/issues/15#c1",
        }]})
        with mock.patch.dict(os.environ, {"CHRONICLE_TEST_TOKEN": secret}):
            facts = facts_for_day(gh)
            with tempfile.TemporaryDirectory() as tmp:
                path = chronicle.write_day(Path(tmp), facts)
                text = path.read_text(encoding="utf-8")
        self.assertNotIn(secret, text)
        self.assertIn("***", text)

    def test_site_redacts_legacy_facts(self) -> None:
        secret = "legacy-secret-123456"
        legacy = {
            "version": 1, "date": "2026-12-01", "issue_repo": "o/core",
            "tasks": [], "failures": [],
            "verdicts": [{"verdict": f"done {secret}", "project": "sandbox"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "2026-12").mkdir()
            (root / "2026-12" / "2026-12-01.md").write_text(
                "# Хроника\n\n" + chronicle.LEGACY_DAY_MARKER + "\n\n```json\n"
                + json.dumps(legacy, ensure_ascii=False) + "\n```\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"CHRONICLE_TEST_TOKEN": secret}):
                text = chronicle.build_site(root).read_text(encoding="utf-8")
        self.assertNotIn(secret, text)
        self.assertIn("***", text)


class AnchorTest(unittest.TestCase):
    """P3-12: якорь один раз slugify, без двойного экранирования."""

    def test_anchor_slugifies(self) -> None:
        self.assertEqual(chronicle._anchor("d", "lab&x", DAY), "d-lab-x-2026-12-07")

    def test_nav_and_card_share_anchor(self) -> None:
        facts = minimal_facts()
        facts["repos"][0]["alias"] = "a&b"
        text = chronicle.render_site([{"date": DAY, "facts": facts, "raw": ""}])
        self.assertIn('id="d-a-b-2026-12-07"', text)
        self.assertIn('href="#d-a-b-2026-12-07"', text)
        self.assertIn('id="r-a-b"', text)
        self.assertIn('href="#r-a-b"', text)
        self.assertNotIn("&amp;amp;", text)


class ProjectNormalizationTest(unittest.TestCase):
    """P3-13: «Проект» вердикта нормализуется к известным alias."""

    def _facts(self, project: str, targets: list[dict[str, Any]] = TARGETS) -> dict[str, Any]:
        body = VERDICT_BODY.replace("- Проект: sandbox", f"- Проект: {project}")
        gh = FakeGitHub(comments={15: [{
            "body": body,
            "created_at": f"{DAY}T09:00:00Z",
            "html_url": "u",
        }]})
        return chronicle.collect_day_facts(
            gh, issue_repo="o/core", diary_issue=15, day=DAY, targets=targets
        )

    def test_case_insensitive_match(self) -> None:
        facts = self._facts("Sandbox")
        self.assertEqual(
            repo_of(facts, "sandbox")["verdicts"][0]["project"], "Sandbox"
        )

    def test_drift_alias(self) -> None:
        facts = self._facts("oauth-worker", targets=DRIFT_TARGETS)
        self.assertIn("oauth-worker-tool", [group["alias"] for group in facts["repos"]])

    def test_unknown_project_kept(self) -> None:
        facts = self._facts("ghost")
        self.assertIn("ghost", [group["alias"] for group in facts["repos"]])


class TaskStatusStateTest(unittest.TestCase):
    """P3-15: state issue учитывается в статусе задачи."""

    def test_closed_state_without_events(self) -> None:
        issue = make_issue(1, "t", [], closed_at=f"{DAY}T10:00:00Z", state="closed")
        self.assertEqual(chronicle._task_status([], issue), "закрыта")

    def test_open_state_without_events(self) -> None:
        issue = make_issue(1, "t", [], state="open")
        self.assertEqual(chronicle._task_status([], issue), "в работе")

    def test_failed_label_wins_over_closed_state(self) -> None:
        issue = make_issue(1, "t", ["harness:failed"], state="closed")
        self.assertEqual(chronicle._task_status([], issue), "провал")


class SyncUnchangedTest(unittest.TestCase):
    """P3-16: unchanged не создаёт пустой commit/PR."""

    def test_unchanged_tree_makes_no_writes(self) -> None:
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, minimal_facts())
            content = (root / "2026-12" / f"{DAY}.md").read_text(encoding="utf-8")
            gh.tree = [{
                "path": f"2026-12/{DAY}.md",
                "type": "blob",
                "sha": chronicle._git_blob_sha(content),
            }]
            result = chronicle.sync_tree(gh, repo="o/chronicle", root=root)
        self.assertTrue(result["unchanged"])
        self.assertEqual(gh.created_pulls, [])
        self.assertEqual(
            [
                path for path, _ in gh.posts
                if path.endswith(("/git/blobs", "/git/trees", "/git/commits", "/git/refs"))
            ],
            [],
        )

    def test_only_changed_files_are_published(self) -> None:
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, minimal_facts())
            old_content = (root / "2026-12" / f"{DAY}.md").read_text(encoding="utf-8")
            (root / "2026-11").mkdir()
            (root / "2026-11" / "2026-11-30.md").write_text("# old day\n", encoding="utf-8")
            gh.tree = [{
                "path": f"2026-12/{DAY}.md",
                "type": "blob",
                "sha": chronicle._git_blob_sha(old_content),
            }]
            result = chronicle.sync_tree(gh, repo="o/chronicle", root=root)
        self.assertFalse(result["unchanged"])
        blob_posts = [data for path, data in gh.posts if path.endswith("/git/blobs")]
        self.assertEqual(len(blob_posts), 1)


class RemoteTreeErrorsTest(unittest.TestCase):
    """P3-17: ошибка/truncated удалённого дерева не превращаются в «пусто»."""

    def _root(self, tmp: str) -> Path:
        root = Path(tmp)
        chronicle.write_day(root, minimal_facts())
        return root

    def test_truncated_tree_raises(self) -> None:
        class Truncated(FakeGitHub):
            def get(self, path: str, **kwargs: Any) -> Any:
                if "/git/trees/" in path:
                    return {"tree": [], "truncated": True}
                return super().get(path, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(HarnessError):
                chronicle.sync_tree(Truncated(), repo="o/chronicle", root=self._root(tmp))

    def test_tree_api_error_propagates(self) -> None:
        class Failing(FakeGitHub):
            def get(self, path: str, **kwargs: Any) -> Any:
                if "/git/trees/" in path:
                    raise HarnessError("tree boom")
                return super().get(path, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(HarnessError):
                chronicle.sync_tree(Failing(), repo="o/chronicle", root=self._root(tmp))


class SyncRedactTest(unittest.TestCase):
    """P3-18: title/body/commit message редактируются."""

    def test_title_body_message_redacted(self) -> None:
        secret = "sync-secret-123456"
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, minimal_facts())
            with mock.patch.dict(os.environ, {"CHRONICLE_TEST_TOKEN": secret}):
                chronicle.sync_tree(
                    gh, repo="o/chronicle", root=root,
                    title=f"title {secret}", body=f"body {secret}",
                )
        pull = gh.created_pulls[0]
        self.assertNotIn(secret, pull["title"])
        self.assertNotIn(secret, pull["body"])
        commit_payload = next(
            data for path, data in gh.posts if path.endswith("/git/commits")
        )
        self.assertNotIn(secret, commit_payload["message"])


class DayFileIdentityTest(unittest.TestCase):
    """P3-19: json-факты должны совпадать с датой файла; будущее не показываем."""

    def _write_day(self, root: Path, stem: str, facts: dict[str, Any]) -> Path:
        path = root / stem[:7] / f"{stem}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(chronicle.render_day_markdown(facts), encoding="utf-8")
        return path

    def test_mismatched_facts_date_is_discarded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_day(Path(tmp), DAY, minimal_facts(day=OTHER_DAY))
            _day, parsed, _raw = chronicle.parse_day_file(path)
        self.assertIsNone(parsed)

    def test_future_day_is_discarded(self) -> None:
        future = (datetime.now(timezone.utc).date() + timedelta(days=30)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_day(Path(tmp), future, minimal_facts(day=future))
            _day, parsed, _raw = chronicle.parse_day_file(path)
        self.assertIsNone(parsed)


class AtomicWriteTest(unittest.TestCase):
    """P3-20: запись дня атомарна, при сбое старый файл цел."""

    def test_failed_replace_keeps_old_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = chronicle.write_day(root, minimal_facts())
            before = path.read_text(encoding="utf-8")
            with mock.patch(
                "scripts.chronicle.os.replace", side_effect=OSError("disk full")
            ):
                with self.assertRaises(OSError):
                    chronicle.write_day(root, minimal_facts(title="Новая задача"))
            self.assertEqual(path.read_text(encoding="utf-8"), before)
            self.assertEqual(list(root.rglob("*.tmp")), [])

    def test_success_leaves_no_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, minimal_facts())
            self.assertEqual(list(root.rglob("*.tmp")), [])
            self.assertEqual(len(list(root.rglob("*.md"))), 1)


class CandidatePriorityTest(unittest.TestCase):
    """P3-21: при обрезке кандидатов приоритет у issue с событиями дня."""

    def test_day_relevant_issue_kept_over_newer_noise(self) -> None:
        relevant = make_issue(
            1, "Релевантная", ["target:sandbox"],
            closed_at=f"{DAY}T10:00:00Z", state="closed",
        )
        relevant["updated_at"] = f"{DAY}T10:00:00Z"
        noise = make_issue(
            2, "Шум", ["harness:task"], created_at="2026-01-01T00:00:00Z",
        )
        noise["updated_at"] = "2026-12-08T10:00:00Z"
        gh = FakeGitHub(issues=[noise, relevant])
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            facts = chronicle.collect_day_facts(
                gh, issue_repo="o/core", diary_issue=0, day=DAY,
                targets=TARGETS, issue_limit=1,
            )
        self.assertEqual(
            [task["number"] for task in repo_of(facts, "sandbox")["tasks"]], [1]
        )
        self.assertIn("candidate issues", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
