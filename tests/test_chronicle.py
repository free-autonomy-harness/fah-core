"""P4.6 «Хроника v2»: факты по репозиториям (внутри — дни), без фонового шума.

Тесты без сети: фейковый gh-клиент (как в существующих тестах core) отдаёт
фикстуры и запоминает вызовы GitHub API.

Покрыто:
- группировка фактов по репозиториям (target-репо + fah-core);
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
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import chronicle  # noqa: E402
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

    def test_title_prefix_marker_is_not_a_project(self) -> None:
        """`[smoke]` — маркер live-smoke, а не alias: фантомной секции быть не должно.

        Issue #303 жил в fah-core без лейбла `target:*`; префикс заголовка
        создавал в хронике отдельный «проект» smoke (день 2026-12-16).
        """
        gh = FakeGitHub(
            issues=[make_issue(42, "[smoke] FreeLLMAPI runner live smoke for fah-work#28",
                               ["harness:failed"], closed_at="2026-12-07T12:00:00Z",
                               state="closed")],
        )
        facts = facts_for_day(gh)
        self.assertNotIn("smoke", [group["alias"] for group in facts["repos"]])
        # провал остаётся в секции харнеса (core), а не теряется
        self.assertEqual([item["number"] for item in repo_of(facts, "core")["failures"]], [42])

    def test_unknown_title_prefix_is_not_a_project(self) -> None:
        """Неизвестный префикс заголовка не создаёт фантомную секцию.

        Проект по префиксу определяется по ``known`` (target-манифесты +
        ``core``): служебный маркер без target-репо попадает в ``core``.
        """
        gh = FakeGitHub(
            issues=[make_issue(43, "[not-a-target] Служебный маркер", ["harness:failed"],
                               closed_at="2026-12-07T13:00:00Z", state="closed")],
        )
        facts = facts_for_day(gh)
        self.assertNotIn("not-a-target", [group["alias"] for group in facts["repos"]])
        self.assertEqual([item["number"] for item in repo_of(facts, "core")["failures"]], [43])


class MergeLifecycleTest(unittest.TestCase):
    """P4.6: в жизненном цикле задачи есть merge, а не только PR."""

    def _facts(self, events: list[dict[str, Any]], day: str = DAY) -> dict[str, Any]:
        gh = FakeGitHub(
            issues=[make_issue(30, "Лента", ["target:fain", "harness:task"],
                               created_at="2026-12-07T08:00:00Z")],
            events={30: events},
        )
        return facts_for_day(gh, day)

    def _kinds(self, facts: dict[str, Any]) -> list[str]:
        return [event["kind"] for event in repo_of(facts, "fain")["tasks"][0]["events"]]

    def test_merged_event_is_kept(self) -> None:
        facts = self._facts([make_event("merged", "2026-12-07T12:00:00Z")])
        self.assertIn("merge", self._kinds(facts))
        self.assertEqual(repo_of(facts, "fain")["tasks"][0]["status"], "смержена")

    def test_cross_referenced_merged_pr_adds_merge(self) -> None:
        pull = {
            "html_url": "https://github.com/o/fain/pull/4",
            "title": "Лента новостей",
            "pull_request": {
                "url": "https://api.github.com/pulls/4",
                "merged_at": "2026-12-07T12:30:00Z",
            },
        }
        facts = self._facts([
            make_event("cross-referenced", "2026-12-07T08:30:00Z", pull=pull),
        ])
        kinds = self._kinds(facts)
        self.assertIn("PR", kinds)
        self.assertIn("merge", kinds)

    def test_merge_of_another_day_is_not_added(self) -> None:
        pull = {
            "html_url": "https://github.com/o/fain/pull/4",
            "title": "Лента новостей",
            "pull_request": {
                "url": "https://api.github.com/pulls/4",
                "merged_at": "2026-12-08T12:30:00Z",
            },
        }
        facts = self._facts([
            make_event("cross-referenced", "2026-12-07T08:30:00Z", pull=pull),
        ])
        kinds = self._kinds(facts)
        self.assertIn("PR", kinds)
        self.assertNotIn("merge", kinds)

    def test_cross_referenced_yesterday_merges_today(self) -> None:
        """PR сослан вчера, смержен сегодня: merge не теряется (день merge)."""
        pull = {
            "html_url": "https://github.com/o/fain/pull/4",
            "title": "Лента новостей",
            "pull_request": {
                "url": "https://api.github.com/pulls/4",
                "merged_at": "2026-12-07T12:30:00Z",
            },
        }
        events = [make_event("cross-referenced", "2026-12-05T08:30:00Z", pull=pull)]
        # День PR-ссылки: PR виден, merge-факта ещё нет.
        yesterday = self._facts(events, day="2026-12-05")
        y_kinds = self._kinds(yesterday)
        self.assertIn("PR", y_kinds)
        self.assertNotIn("merge", y_kinds)
        # День merge: событие cross-reference старое, но merge попадает сюда.
        today = self._facts(events, day=DAY)
        t_kinds = self._kinds(today)
        self.assertIn("merge", t_kinds)
        self.assertNotIn("PR", t_kinds)
        self.assertEqual(repo_of(today, "fain")["tasks"][0]["status"], "смержена")

    def test_merge_is_not_duplicated(self) -> None:
        """Cross-reference merged_at и merged-событие дают одну merge-строку."""
        merged_at = "2026-12-07T12:30:00Z"
        pull = {
            "html_url": "https://github.com/o/fain/pull/4",
            "title": "Лента новостей",
            "pull_request": {
                "url": "https://api.github.com/pulls/4",
                "merged_at": merged_at,
            },
        }
        facts = self._facts([
            make_event("cross-referenced", "2026-12-05T08:30:00Z", pull=pull),
            make_event("cross-referenced", "2026-12-07T09:00:00Z", pull=pull),
            make_event("merged", merged_at),
        ])
        kinds = self._kinds(facts)
        self.assertEqual(kinds.count("merge"), 1)
        self.assertEqual(kinds.count("PR"), 1)

    def test_merge_is_in_markdown_trail(self) -> None:
        facts = self._facts([make_event("merged", "2026-12-07T12:00:00Z")])
        self.assertIn("merge", chronicle.render_day_markdown(facts))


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

    def test_api_error_token_is_redacted_in_stderr(self) -> None:
        """Failure #5: токен в тексте HarnessError не течёт в stderr."""
        token = "ghp_" + "b" * 30

        class Failing(FakeGitHub):
            def get(self, path: str, **kwargs: Any) -> Any:
                if "/issues?" in path and "labels=target%3Asandbox" in path:
                    raise HarnessError(f"boom 500 Authorization: {token}")
                return super().get(path, **kwargs)

        gh = Failing(issues=[make_issue(24, "Задача", ["target:sandbox"])])
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            issues = chronicle.list_issues_by_label(gh, "o/core", "target:sandbox", DAY)
        self.assertEqual(issues, [])
        text = stderr.getvalue()
        self.assertIn("chronicle:", text)
        self.assertIn("***", text)
        self.assertNotIn(token, text)
        self.assertNotIn("ghp_", text)


DRIFT_TARGETS = TARGETS + [{
    "alias": "oauth-worker-tool",
    "repo": "o/oauth-worker-tool",
    "live_url": "",
    "founding_issue": 0,
}, {
    "alias": "integrations",
    "repo": "o/fah-connection",
    "live_url": "",
    "founding_issue": 0,
}]


class AliasDriftTest(unittest.TestCase):
    """G8: старый alias и новый — один проект, не две секции (oauth-worker, connection)."""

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
        known = {"oauth-worker-tool", "sandbox", "integrations"}
        self.assertEqual(
            chronicle.canonical_alias("oauth-worker", known), "oauth-worker-tool"
        )
        # `connection` — legacy-лейбл по имени репо `fah-connection`; alias листа = integrations.
        self.assertEqual(
            chronicle.canonical_alias("connection", known), "integrations"
        )
        self.assertEqual(
            chronicle.canonical_alias("connection", {"sandbox"}), "connection"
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

    def test_legacy_connection_label_lands_in_integrations(self) -> None:
        facts = self._facts([
            make_issue(53, "[integrations] Модульная шина", ["target:connection", "harness:failed"],
                       closed_at="2026-12-07T11:00:00Z", state="closed"),
        ])
        aliases = [group["alias"] for group in facts["repos"]]
        self.assertNotIn("connection", aliases)
        group = repo_of(facts, "integrations")
        self.assertEqual([item["number"] for item in group["failures"]], [53])
        self.assertEqual(group["repo"], "o/fah-connection")

    def test_legacy_connection_paths_without_label_land_in_integrations(self) -> None:
        """Регрессия chronicle-маппинга: legacy `connection` без target-лейбла.

        `common.target_alias` канонизирует только лейбл `target:connection`,
        поэтому здесь проверяются собственные пути хроники: префикс
        заголовка `[connection]` и поле «Проект» вердикта test-user. Без
        `TARGET_ALIAS_DRIFT` из common оба создают фантомную секцию
        `connection` с пустым repo.
        """
        verdict = VERDICT_BODY.replace("- Проект: sandbox", "- Проект: connection")
        facts = self._facts(
            [make_issue(54, "[connection] Модульная шина", ["harness:failed"],
                        closed_at="2026-12-07T11:00:00Z", state="closed")],
            comments={15: [{
                "body": verdict,
                "created_at": "2026-12-07T09:00:00Z",
                "html_url": "https://github.com/o/core/issues/15#c1",
            }]},
        )
        aliases = [group["alias"] for group in facts["repos"]]
        self.assertNotIn("connection", aliases)
        group = repo_of(facts, "integrations")
        self.assertEqual([item["number"] for item in group["failures"]], [54])
        self.assertEqual(
            [item["project"] for item in group["verdicts"]], ["connection"]
        )
        self.assertEqual(group["repo"], "o/fah-connection")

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

    def test_legacy_v1_day_file_allows_content_after_json_fence(self) -> None:
        """Опубликованный v1 не обязан заканчиваться machine-блоком."""
        legacy = {
            "date": "2026-12-01",
            "tasks": [{"number": 5, "title": "Старая задача", "url": "u"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-12-01.md"
            path.write_text(
                "# Хроника 2026-12-01\n\n"
                + chronicle.LEGACY_DAY_MARKER
                + "\n\n```json\n"
                + json.dumps(legacy, ensure_ascii=False)
                + "\n```\n\nСохранённый ручной postscript.\n",
                encoding="utf-8",
            )
            day, facts, _raw = chronicle.parse_day_file(path)
        self.assertEqual(day, "2026-12-01")
        self.assertIsNotNone(facts)
        self.assertEqual(facts["tasks"][0]["number"], 5)

    def test_legacy_v1_day_file_with_crlf_is_still_readable(self) -> None:
        """CRLF/отступ маркера не ломают чтение старого дня."""
        legacy = {
            "date": "2026-12-01",
            "tasks": [{"number": 7, "title": "CRLF задача", "url": "u"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-12-01.md"
            text = (
                "# Хроника 2026-12-01\r\n\r\n"
                + "  " + chronicle.LEGACY_DAY_MARKER + "  \r\n\r\n```json\r\n"
                + json.dumps(legacy, ensure_ascii=False)
                + "\r\n```\r\n"
            )
            path.write_bytes(text.encode("utf-8"))
            day, facts, _raw = chronicle.parse_day_file(path)
        self.assertEqual(day, "2026-12-01")
        self.assertIsNotNone(facts)
        self.assertEqual(facts["tasks"][0]["number"], 7)

    def test_v2_marker_text_inside_v1_payload_does_not_break_parse(self) -> None:
        """Маркер v2 внутри JSON-строки не разрезает машинный блок v1-дня."""
        legacy = {
            "date": "2026-12-01",
            "tasks": [{
                "number": 5,
                "title": "текст <!-- chronicle-day v2 --> внутри",
            }],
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

    def test_code_fence_inside_json_payload_roundtrips(self) -> None:
        """``` внутри строки «Сделано» не обрезает машинный JSON-блок."""
        facts = {
            "version": 2,
            "date": "2026-12-07",
            "issue_repo": "o/core",
            "diary_issue": 15,
            "repos": [{
                "alias": "sandbox",
                "repo": "o/sandbox",
                "live_url": "",
                "founding_issue": 0,
                "tasks": [{
                    "number": 24,
                    "title": "Задача",
                    "url": "u",
                    "status": "закрыта",
                    "summary": "PR",
                    "done": ["лог:", "```", "line", "```"],
                }],
                "failures": [],
                "verdicts": [],
            }],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-12-07.md"
            path.write_text(
                "# Хроника\n\n"
                + chronicle.DAY_MARKER
                + "\n\n```json\n"
                + json.dumps(facts, ensure_ascii=False, indent=2)
                + "\n```\n",
                encoding="utf-8",
            )
            day, parsed, _raw = chronicle.parse_day_file(path)
        self.assertEqual(day, "2026-12-07")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["repos"][0]["tasks"][0]["number"], 24)

    def test_multiple_markers_picks_last_valid_block(self) -> None:
        """T57: при нескольких маркерах в файле дня берётся последний валидный блок."""
        old_facts = {"version": 1, "date": "2026-12-07", "tasks": [{"number": 1}]}
        new_facts = {"version": 2, "date": "2026-12-07", "repos": [{"alias": "sandbox", "tasks": [{"number": 2}]}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-12-07.md"
            path.write_text(
                "# Хроника\n\n"
                + chronicle.LEGACY_DAY_MARKER
                + "\n\n```json\n"
                + json.dumps(old_facts)
                + "\n```\n\n"
                + chronicle.DAY_MARKER
                + "\n\n```json\n"
                + json.dumps(new_facts)
                + "\n```\n",
                encoding="utf-8",
            )
            day, parsed, _raw = chronicle.parse_day_file(path)
        self.assertEqual(day, "2026-12-07")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["version"], 2)
        self.assertEqual(parsed["repos"][0]["tasks"][0]["number"], 2)

    def test_quoted_or_trailing_marker_does_not_override_actual_block(self) -> None:
        """T57: маркер в цитате/теле или хвостовом тексте без json не ломает разбор."""
        facts = {"version": 2, "date": "2026-12-07", "repos": [{"alias": "core", "tasks": [{"number": 9}]}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-12-07.md"
            path.write_text(
                "# Хроника\n\n"
                "Старый блок:\n"
                f"> {chronicle.LEGACY_DAY_MARKER}\n\n"
                f"{chronicle.LEGACY_DAY_MARKER}\n\n"
                f"{chronicle.DAY_MARKER}\n\n```json\n"
                + json.dumps(facts)
                + "\n```\n\n"
                + f"Примечание:\n{chronicle.LEGACY_DAY_MARKER}\n",
                encoding="utf-8",
            )
            day, parsed, _raw = chronicle.parse_day_file(path)
        self.assertEqual(day, "2026-12-07")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["repos"][0]["tasks"][0]["number"], 9)

    def test_old_v2_day_without_new_fields_still_renders(self) -> None:
        """Старый v2-JSON (без merge-полей и details) читается новым сайтом."""
        old = {
            "version": 2,
            "date": "2026-12-05",
            "issue_repo": "o/core",
            "diary_issue": 15,
            "repos": [{
                "alias": "sandbox",
                "repo": "o/sandbox",
                "live_url": "",
                "founding_issue": 13,
                "tasks": [{
                    "number": 1,
                    "title": "Старый формат",
                    "url": "https://github.com/o/core/issues/1",
                    "status": "закрыта",
                    "summary": "PR 1",
                }],
            }],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "2026-12" / "2026-12-05.md"
            path.parent.mkdir(parents=True)
            path.write_text(
                "# Хроника 2026-12-05\n\n"
                + chronicle.DAY_MARKER
                + "\n\n```json\n"
                + json.dumps(old, ensure_ascii=False)
                + "\n```\n",
                encoding="utf-8",
            )
            text = chronicle.build_site(root).read_text(encoding="utf-8")
        self.assertIn("Старый формат", text)
        self.assertIn("выполнено: 1", text)
        self.assertIn("в работе: 0", text)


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

    def test_verdict_fields_are_redacted(self) -> None:
        """Секрет в полях вердикта не попадает ни в файл дня, ни на сайт."""
        token = "ghp_" + "d" * 30
        body = VERDICT_BODY.replace(
            "- Живой URL: https://example.test/",
            f"- Живой URL: https://example.test/?token={token}",
        )
        gh = FakeGitHub(comments={15: [{
            "body": body, "created_at": "2026-12-07T09:00:00Z",
            "html_url": "https://github.com/o/core/issues/15#c1",
        }]})
        facts = facts_for_day(gh)
        blob = json.dumps(facts, ensure_ascii=False)
        self.assertNotIn(token, blob)
        self.assertIn("***", blob)
        text = chronicle.render_day_markdown(facts)
        self.assertNotIn(token, text)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, facts)
            site = chronicle.build_site(root).read_text(encoding="utf-8")
        self.assertNotIn(token, site)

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


class SiteTaskDetailTest(unittest.TestCase):
    """P4.6: на сайте у задачи виден финальный блок и merge SHA."""

    def _site(self, gh: FakeGitHub) -> str:
        facts = facts_for_day(gh)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, facts)
            return chronicle.build_site(root).read_text(encoding="utf-8")

    def test_closed_task_shows_final_block(self) -> None:
        gh = FakeGitHub(
            issues=[make_issue(24, "Починить favicon", ["target:sandbox", "harness:done"],
                               closed_at="2026-12-07T10:00:00Z", state="closed")],
            comments={24: [{"body": MERGE_BODY, "created_at": "2026-12-07T10:01:00Z"}]},
        )
        text = self._site(gh)
        self.assertIn("<details>", text)
        self.assertIn("Сделано/Проверено/Осталось", text)
        self.assertIn("Verify: build=ok", text)
        self.assertIn("cd0725a0556", text)
        self.assertIn("https://github.com/o/sandbox/pull/23", text)

    def test_day_counts_done_and_active(self) -> None:
        gh = FakeGitHub(issues=[
            make_issue(24, "Починить favicon", ["target:sandbox", "harness:done"],
                       closed_at="2026-12-07T10:00:00Z", state="closed"),
            make_issue(30, "Лента", ["target:sandbox", "harness:task"],
                       created_at="2026-12-07T08:00:00Z"),
        ])
        text = self._site(gh)
        self.assertIn("выполнено: 1", text)
        self.assertIn("в работе: 1", text)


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

    def test_sync_force_updates_branch_after_squash_merge(self) -> None:
        """Живой баг (второй прогон 2026-12-08): после squash-merge PR #1
        ветка harness/chronicle указывала на старый коммит, и PATCH ref без
        force отдавал 422 "Update is not a fast forward". Теперь обновление
        существующей ветки всегда форсированное."""
        class StaleBranchGitHub(FakeGitHub):
            def post(self, path: str, data: Any = None, **kwargs: Any) -> Any:
                if path.endswith("/git/refs"):
                    raise GitHubError(422, "Update is not a fast forward")
                return super().post(path, data, **kwargs)

        gh = StaleBranchGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            result = chronicle.sync_tree(
                gh, repo="o/chronicle", root=root, base="main", branch="harness/chronicle"
            )
        self.assertEqual(result["pr_number"], 7)
        ref_patches = [
            (path, data) for path, data in gh.patches
            if path.endswith("/git/refs/heads/harness/chronicle")
        ]
        self.assertEqual(len(ref_patches), 1)
        self.assertEqual(ref_patches[0][1]["sha"], "new-commit-sha")
        self.assertIs(ref_patches[0][1]["force"], True)

    def test_sync_merge_squashes_own_pr_after_gate(self) -> None:
        """sync --merge: meta-review + gate pass → pinned squash mergePull.

        Merge возможен только по exact head SHA sync-коммита после свежего
        meta-review и собранного evidence (mock'и на уровне модуля
        chronicle — как publish-тесты)."""
        class MergeGitHub(FakeGitHub):
            def __init__(self, **kwargs: Any) -> None:
                super().__init__(**kwargs)
                self.merges: list[tuple[int, str]] = []

            def merge_pull(self, repo: str, number: int, sha: str, **kwargs: Any) -> Any:
                self.merges.append((number, sha))
                return {"merged": True, "sha": sha}

        gh = MergeGitHub()
        env = {
            "VERIFY_REPO": "o/fah-verify",
            "VERIFY_TOKEN": "verify-token",
            "META_REVIEW_APP_ID": "12345",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            with mock.patch.object(chronicle, "GitHub", return_value=gh), \
                mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(
                    chronicle, "dispatch_and_wait_meta_review",
                    return_value={"id": 99},
                ) as review, \
                mock.patch.object(
                    chronicle, "collect_premerge_inputs",
                    return_value={"head_sha": "new-commit-sha", "force_merge": False},
                ) as collect, \
                mock.patch.object(
                    chronicle, "premerge_gate", return_value=(True, [])
                ):
                rc = chronicle.main([
                    "sync", "--out", str(root), "--repo", "o/chronicle", "--merge",
                ])
        self.assertEqual(rc, 0)
        # pinned по exact head SHA коммита этого sync'а
        self.assertEqual(gh.merges, [(7, "new-commit-sha")])
        self.assertEqual(review.call_args.args[5], "new-commit-sha")
        self.assertEqual(collect.call_args.args[2], "new-commit-sha")

    def test_sync_merge_without_gate_config_fails_closed(self) -> None:
        """Без VERIFY_REPO/VERIFY_TOKEN meta-review не диспатчится и merge
        не выполняется: PR остаётся открытым, прогон не падает."""
        class MergeGitHub(FakeGitHub):
            def __init__(self, **kwargs: Any) -> None:
                super().__init__(**kwargs)
                self.merges: list[tuple[int, str]] = []

            def merge_pull(self, repo: str, number: int, sha: str, **kwargs: Any) -> Any:
                self.merges.append((number, sha))
                return {"merged": True, "sha": sha}

        gh = MergeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            with mock.patch.object(chronicle, "GitHub", return_value=gh), \
                mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(
                    chronicle, "dispatch_and_wait_meta_review"
                ) as review:
                rc = chronicle.main([
                    "sync", "--out", str(root), "--repo", "o/chronicle", "--merge",
                ])
        self.assertEqual(rc, 0)
        review.assert_not_called()
        self.assertEqual(gh.merges, [])
        self.assertEqual(len(gh.created_pulls), 1)

    def test_sync_merge_gate_block_leaves_pr_open(self) -> None:
        """Gate заблокировал merge (например, нет harness/verify) — merge_pull
        не вызывается, PR остаётся открытым, прогон завершается с rc=0."""
        class MergeGitHub(FakeGitHub):
            def __init__(self, **kwargs: Any) -> None:
                super().__init__(**kwargs)
                self.merges: list[tuple[int, str]] = []

            def merge_pull(self, repo: str, number: int, sha: str, **kwargs: Any) -> Any:
                self.merges.append((number, sha))
                return {"merged": True, "sha": sha}

        gh = MergeGitHub()
        env = {
            "VERIFY_REPO": "o/fah-verify",
            "VERIFY_TOKEN": "verify-token",
            "META_REVIEW_APP_ID": "12345",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            with mock.patch.object(chronicle, "GitHub", return_value=gh), \
                mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(
                    chronicle, "dispatch_and_wait_meta_review",
                    return_value={"id": 99},
                ), \
                mock.patch.object(
                    chronicle, "collect_premerge_inputs",
                    return_value={"head_sha": "new-commit-sha", "force_merge": False},
                ), \
                mock.patch.object(
                    chronicle, "premerge_gate",
                    return_value=(False, ["required channel harness/verify is missing"]),
                ):
                rc = chronicle.main([
                    "sync", "--out", str(root), "--repo", "o/chronicle", "--merge",
                ])
        self.assertEqual(rc, 0)
        self.assertEqual(gh.merges, [])
        self.assertEqual(len(gh.created_pulls), 1)

    def test_sync_merge_failure_leaves_pr_open(self) -> None:
        """Merge не прошёл (dirty) — прогон не падает, PR остаётся открытым."""
        class DirtyGitHub(FakeGitHub):
            def merge_pull(self, repo: str, number: int, sha: str, **kwargs: Any) -> Any:
                raise GitHubError(405, "Pull Request is not mergeable")

        gh = DirtyGitHub()
        env = {
            "VERIFY_REPO": "o/fah-verify",
            "VERIFY_TOKEN": "verify-token",
            "META_REVIEW_APP_ID": "12345",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            with mock.patch.object(chronicle, "GitHub", return_value=gh), \
                mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(
                    chronicle, "dispatch_and_wait_meta_review",
                    return_value={"id": 99},
                ), \
                mock.patch.object(
                    chronicle, "collect_premerge_inputs",
                    return_value={"head_sha": "new-commit-sha", "force_merge": False},
                ), \
                mock.patch.object(
                    chronicle, "premerge_gate", return_value=(True, [])
                ):
                rc = chronicle.main([
                    "sync", "--out", str(root), "--repo", "o/chronicle", "--merge",
                ])
        self.assertEqual(rc, 0)
        self.assertEqual(len(gh.created_pulls), 1)

    def test_sync_merge_blocked_message_is_redacted(self) -> None:
        """F3 P3: HarnessError от gate может нести тело GitHub API —
        ``merge_blocked`` печатается json.dumps-ом в stdout прогона, поэтому
        редактится ``redact_text``-ом, как весь остальной вывод хроники."""
        import secrets as secret_ops
        import string

        token = "ghp_" + "".join(
            secret_ops.choice(string.ascii_uppercase + string.digits)
            for _ in range(30)
        )
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            buffer = io.StringIO()
            stderr = io.StringIO()
            with mock.patch.object(chronicle, "GitHub", return_value=gh), \
                mock.patch.object(
                    chronicle, "merge_chronicle_pr",
                    side_effect=HarnessError(
                        f"chronicle merge blocked: GitHub API said {token}"
                    ),
                ), \
                contextlib.redirect_stdout(buffer), \
                contextlib.redirect_stderr(stderr):
                rc = chronicle.main([
                    "sync", "--out", str(root), "--repo", "o/chronicle", "--merge",
                ])
        self.assertEqual(rc, 0)
        payload = json.loads(buffer.getvalue())
        self.assertFalse(payload.get("merged"))
        blocked = str(payload.get("merge_blocked") or "")
        self.assertIn("***", blocked)
        self.assertNotIn(token, blocked)
        self.assertNotIn(token, buffer.getvalue())
        # F3 P3 (2026-12-27): сырой секрет не печатается и в stderr.
        err = stderr.getvalue()
        self.assertIn("chronicle merge PR", err)
        self.assertIn("***", err)
        self.assertNotIn(token, err)
        self.assertNotIn("ghp_", err)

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
        # нормальный owner/name и alias с default_owner — байт-в-байт
        self.assertEqual(
            chronicle.resolve_repo("Owner/My.Repo-1", default_owner="org"),
            "Owner/My.Repo-1",
        )
        self.assertEqual(
            chronicle.resolve_repo("  other/fah-chronicle  ", default_owner="org"),
            "other/fah-chronicle",
        )
        with self.assertRaises(HarnessError):
            chronicle.resolve_repo("")
        with self.assertRaises(HarnessError):
            chronicle.resolve_repo("", default_owner="org")
        with self.assertRaises(HarnessError):
            chronicle.resolve_repo("..")

    def test_resolve_repo_rejects_traversal_and_injection(self) -> None:
        bad_specs = [
            "../..",
            "..",
            "owner/..",
            "owner/.",
            "./owner",
            "a/b?x=1",
            "a/b#frag",
            "a/b/c",
            "a/b/",
            "/a/b",
            "a//b",
            "owner/name with space",
            "owner /name",
            "owner/ name",
            "own er/name",
            "owner%2fname",
            "owner/name%2fextra",
            "owner%2fname/extra",
            "owner/na..me",
            "owner/name\nnext",
            "https://evil.test/a/b",
        ]
        for bad in bad_specs:
            for default_owner in ("", "org"):
                with self.subTest(bad=bad, default_owner=default_owner):
                    with self.assertRaisesRegex(HarnessError, "invalid repository"):
                        chronicle.resolve_repo(bad, default_owner=default_owner)
        # alias с default_owner тоже валидируется: traversal в имени отклонён
        for bad_alias in ("..", ".", "../x", "a b", "a?x=1", "a#frag", "%2e%2e"):
            with self.subTest(bad_alias=bad_alias):
                with self.assertRaisesRegex(HarnessError, "invalid repository"):
                    chronicle.resolve_repo(bad_alias, default_owner="org")
        # сырой spec не утекает в API: sync_tree падает до первого запроса
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            with self.assertRaises(HarnessError):
                chronicle.sync_tree(gh, repo="../..", root=root)
        self.assertEqual(gh.posts, [])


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

    def test_invalid_date_error_token_is_redacted_in_stderr(self) -> None:
        """Failure #5: main() печатает HarnessError в stderr через redact_text."""
        token = "ghp_" + "e" * 30
        gh = self._gh()
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(chronicle, "GitHub", return_value=gh), \
                    mock.patch.object(
                        chronicle, "validate_day",
                        side_effect=HarnessError(f"invalid date: token {token}"),
                    ), \
                    contextlib.redirect_stderr(stderr):
                code = chronicle.main([
                    "day", "--issue-repo", "o/core", "--date", "07.12.2026",
                    "--out", str(Path(tmp) / "chronicle"),
                ])
        self.assertEqual(code, 1)
        text = stderr.getvalue()
        self.assertIn("error:", text)
        self.assertIn("***", text)
        self.assertNotIn(token, text)
        self.assertNotIn("ghp_", text)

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

    def test_audit_error_redacts_runtime_token(self) -> None:
        """Утечка :821: RuntimeError из audit_autonomy.audit с ghp_-токеном.

        Токен наезжает на границу усечения [:200] (префикс до него короче
        200 символов): при redact ПОСЛЕ [:200] в результат попал бы сырой
        префикс секрета, а без redact — весь секрет.
        """
        secret = "ghp_" + "a" * 36
        exc = RuntimeError("audit failed: " + "x" * 170 + " " + secret)
        with mock.patch("scripts.audit_autonomy.audit", side_effect=exc):
            facts = facts_for_day(self.gh)
        audit = facts["audit"]
        self.assertEqual(audit["status"], "error")
        self.assertFalse(audit["passed"])
        self.assertNotIn(secret, audit["error"])
        self.assertNotIn("ghp_", audit["error"])
        self.assertIn("***", audit["error"])
        self.assertLessEqual(len(audit["error"]), 200)
        # Тот же error уходит в md файла дня и в json-блок фактов.
        md = chronicle.render_day_markdown(facts)
        self.assertNotIn(secret, md)
        self.assertNotIn("ghp_", md)
        self.assertIn("***", md)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day_file = chronicle.write_day(root, facts)
            day_text = day_file.read_text(encoding="utf-8")
        self.assertNotIn(secret, day_text)
        self.assertNotIn("ghp_", day_text)
        self.assertIn("***", day_text)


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

    def test_v1_legacy_project_alias_is_canonicalized(self) -> None:
        """T57: v1-вердикты с legacy alias'ом попадают в canonical-секцию."""
        facts = {
            "version": 1,
            "date": "2026-12-01",
            "issue_repo": "o/core",
            "tasks": [],
            "failures": [],
            "verdicts": [
                {"verdict": "done ✅", "project": "oauth-worker", "at": "2026-12-01T09:00:00Z"},
                {"verdict": "done ✅", "project": "connection", "at": "2026-12-01T10:00:00Z"},
            ],
        }
        entry = {"date": "2026-12-01", "facts": facts, "raw": ""}
        repos = chronicle.day_repos(entry)
        aliases = [group["alias"] for group in repos]
        self.assertEqual(aliases, ["integrations", "oauth-worker-tool"])
        html_out = chronicle.render_site([entry])
        self.assertIn('id="r-integrations"', html_out)
        self.assertIn('id="r-oauth-worker-tool"', html_out)
        self.assertNotIn('id="r-connection"', html_out)
        self.assertNotIn('id="r-oauth-worker"', html_out)

    def test_task_done_conditions(self) -> None:
        """T57: _task_done возвращает True при is_done или status закрыта/смержена."""
        self.assertTrue(chronicle._task_done({"is_done": True, "status": "в работе"}))
        self.assertTrue(chronicle._task_done({"is_done": False, "status": "закрыта"}))
        self.assertTrue(chronicle._task_done({"status": "смержена"}))
        self.assertFalse(chronicle._task_done({"is_done": False, "status": "PR"}))
        self.assertFalse(chronicle._task_done({}))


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


class SymlinkSafetyTest(unittest.TestCase):
    """P2 №13: collect_tree_files/collect_days не читают symlink'и вне дерева."""

    def _secret(self, tmp: Path) -> Path:
        secret = tmp / "secret.txt"
        secret.write_text("OUTSIDE-CONTENT", encoding="utf-8")
        return secret

    def _tree(self, tmp: Path) -> Path:
        root = tmp / "tree"
        (root / "2026-12").mkdir(parents=True)
        return root

    def test_collect_tree_files_skips_symlinked_file(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            root = self._tree(tmp)
            secret = self._secret(tmp)
            (root / "2026-12" / "2026-12-27.md").symlink_to(secret)
            files = chronicle.collect_tree_files(root, redact=False)
            self.assertNotIn("2026-12/2026-12-27.md", files)
            self.assertNotIn("OUTSIDE-CONTENT", json.dumps(files))
            self.assertEqual(files, {})

    def test_collect_tree_files_skips_symlinked_dir(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            root = self._tree(tmp)
            outside = tmp / "outside"
            outside.mkdir()
            (outside / "2026-12-27.md").write_text("OUTSIDE-CONTENT", encoding="utf-8")
            (root / "2026-12").rmdir()
            (root / "2026-12").symlink_to(outside, target_is_directory=True)
            files = chronicle.collect_tree_files(root, redact=False)
            self.assertEqual(files, {})
            self.assertEqual(chronicle.collect_days(root), [])

    def test_collect_days_skips_symlinked_day_file(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            root = self._tree(tmp)
            secret = self._secret(tmp)
            (root / "2026-12" / "2026-12-27.md").symlink_to(secret)
            self.assertEqual(chronicle.collect_days(root), [])

    def test_collect_reads_normal_files(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            root = self._tree(tmp)
            (root / "2026-12" / "2026-12-27.md").write_text(
                "<!-- chronicle:v2 -->\n\n```json\n"
                '{"version": 2, "date": "2026-12-27", "repos": []}\n'
                "```\n",
                encoding="utf-8",
            )
            files = chronicle.collect_tree_files(root, redact=False)
            self.assertIn("2026-12/2026-12-27.md", files)
            self.assertIn("2026-12-27", files["2026-12/2026-12-27.md"])
            days = chronicle.collect_days(root)
            self.assertEqual(len(days), 1)
            self.assertEqual(days[0]["date"], "2026-12-27")
            self.assertEqual(days[0]["path"], "2026-12/2026-12-27.md")

    def test_parse_day_file_rejects_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            root = self._tree(tmp)
            secret = self._secret(tmp)
            link = root / "2026-12" / "2026-12-27.md"
            link.symlink_to(secret)
            with self.assertRaises(HarnessError):
                chronicle.parse_day_file(link)

    def test_tree_read_symlink_toctou_is_rejected_by_o_nofollow(self) -> None:
        # Мутант O_NOFOLLOW->0 выживал: при обойдённом lstat-чеке open пошёл
        # бы по симлинку и прочитал внешний файл. Только O_NOFOLLOW даёт ELOOP.
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            root = self._tree(tmp)
            secret = self._secret(tmp)
            link = root / "2026-12" / "2026-12-27.md"
            link.symlink_to(secret)
            with mock.patch.object(
                chronicle.os, "lstat", return_value=os.stat(secret)
            ):
                self.assertIsNone(chronicle._read_regular_nofollow(link))
            self.assertEqual(secret.read_text(encoding="utf-8"), "OUTSIDE-CONTENT")


class BoundedReadsTest(unittest.TestCase):
    """Файлы дерева хроники — недоверенный вход: лимит размера и глубина JSON."""

    def _day_md(self, json_payload: str) -> str:
        return (
            "# Хроника 2026-12-27\n\n"
            + chronicle.DAY_MARKER
            + "\n\n```json\n"
            + json_payload
            + "\n```\n"
        )

    def _tree(self, tmp: Path) -> Path:
        root = tmp / "tree"
        (root / "2026-12").mkdir(parents=True)
        return root

    def test_oversized_tree_file_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            root = self._tree(tmp)
            big = root / "2026-12" / "2026-12-27.md"
            with big.open("wb") as fh:
                fh.truncate(chronicle.MAX_TREE_FILE_BYTES + 1)
            with self.assertRaises(HarnessError):
                chronicle.collect_tree_files(root, redact=False)
            with self.assertRaises(HarnessError):
                chronicle.collect_days(root)
            with self.assertRaises(HarnessError):
                chronicle.parse_day_file(big)

    def test_file_at_limit_is_read(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            root = self._tree(tmp)
            path = root / "2026-12" / "2026-12-27.md"
            base = self._day_md('{"version": 2, "date": "2026-12-27", "repos": []}')
            pad = chronicle.MAX_TREE_FILE_BYTES - len(base.encode("utf-8"))
            path.write_bytes(base.encode("utf-8") + b"\n" * pad)
            self.assertEqual(path.stat().st_size, chronicle.MAX_TREE_FILE_BYTES)
            day, facts, raw = chronicle.parse_day_file(path)
            self.assertEqual(day, "2026-12-27")
            self.assertEqual(facts["version"], 2)
            self.assertEqual(raw, base + "\n" * pad)
            self.assertIn("2026-12/2026-12-27.md", chronicle.collect_tree_files(root))

    def test_deep_json_block_is_rejected_without_traceback(self) -> None:
        # 150 уровней: raw_decode ещё проходит, depth-guard отвергает блок.
        deep = "[" * 150 + "1" + "]" * 150
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            path = tmp / "2026-12-27.md"
            path.write_text(
                self._day_md('{"version": 2, "x": ' + deep + "}"),
                encoding="utf-8",
            )
            day, facts, _raw = chronicle.parse_day_file(path)
        self.assertEqual(day, "2026-12-27")
        self.assertIsNone(facts)

    def test_huge_nesting_bomb_is_rejected_without_recursion_error(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            root = self._tree(tmp)
            path = root / "2026-12" / "2026-12-27.md"
            path.write_text(
                self._day_md('{"version": 2, "x": ' + "[" * 50000),
                encoding="utf-8",
            )
            day, facts, _raw = chronicle.parse_day_file(path)
            self.assertIsNone(facts)
            self.assertEqual(chronicle.collect_days(root)[0]["facts"], None)

    def test_json_at_depth_limit_is_accepted(self) -> None:
        # Cap включительный: dict + (MAX_DAY_JSON_DEPTH - 1) вложенных списков.
        depth = chronicle.MAX_DAY_JSON_DEPTH - 1
        nested = "[" * depth + "1" + "]" * depth
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            path = tmp / "2026-12-27.md"
            path.write_text(
                self._day_md('{"version": 2, "x": ' + nested + "}"),
                encoding="utf-8",
            )
            _day, facts, _raw = chronicle.parse_day_file(path)
        self.assertIsNotNone(facts)
        self.assertEqual(facts["version"], 2)


class MarkdownXssEscapeTest(unittest.TestCase):
    """P2: сырой HTML из GitHub-данных не попадает в markdown дня как HTML."""

    def _gh(self, title: str) -> FakeGitHub:
        return FakeGitHub(
            issues=[make_issue(24, title, ["target:sandbox", "harness:done"],
                               closed_at="2026-12-07T10:00:00Z", state="closed")],
            comments={24: [{"body": MERGE_BODY, "created_at": "2026-12-07T10:01:00Z"}]},
        )

    @staticmethod
    def _prose(md: str) -> str:
        """Только markdown-часть дня, без машинного JSON-блока в конце."""
        return md.split(chronicle.DAY_MARKER, 1)[0]

    def test_task_title_html_is_escaped_in_day_markdown(self) -> None:
        title = '<img src=x onerror=alert(1)> Починить favicon'
        facts = facts_for_day(self._gh(title))
        prose = self._prose(chronicle.render_day_markdown(facts))
        self.assertNotIn("<img", prose)
        self.assertNotIn("onerror=alert(1)>", prose)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt; Починить favicon", prose)

    def test_normal_title_is_byte_identical_in_markdown(self) -> None:
        facts = facts_for_day(self._gh("Починить favicon"))
        prose = self._prose(chronicle.render_day_markdown(facts))
        self.assertIn("#### #24 Починить favicon", prose)

    def test_failure_error_html_is_escaped(self) -> None:
        gh = FakeGitHub(
            issues=[make_issue(26, "Упавшая задача", ["target:lab", "harness:failed"],
                               closed_at="2026-12-07T11:00:00Z", state="closed")],
            comments={26: [{
                "body": "## Harness: ошибка\n\n```\n<script>alert(1)</script> & boom\n```\n",
                "created_at": "2026-12-07T11:01:00Z",
            }]},
        )
        facts = facts_for_day(gh)
        prose = self._prose(chronicle.render_day_markdown(facts))
        self.assertNotIn("<script>", prose)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &amp; boom", prose)

    def test_verdict_pipe_and_html_do_not_break_table(self) -> None:
        body = VERDICT_BODY.replace(
            "- Вердикт: done ✅",
            "- Вердикт: <b>done</b> | evil",
        )
        gh = FakeGitHub(comments={
            15: [{"body": body, "created_at": "2026-12-07T09:00:00Z",
                  "html_url": "https://github.com/o/core/issues/15#c1"}],
        })
        facts = facts_for_day(gh)
        prose = self._prose(chronicle.render_day_markdown(facts))
        self.assertNotIn("<b>done</b>", prose)
        self.assertIn("&lt;b&gt;done&lt;/b&gt; &#124; evil", prose)
        row = [line for line in prose.splitlines() if "&lt;b&gt;done" in line][0]
        # 4 колонки таблицы: 5 разделителей '|' (включая крайние)
        self.assertEqual(row.count("|"), 5)

    def test_markdown_link_url_is_sanitized(self) -> None:
        url = "https://github.com/o/core/issues/13"
        gh = FakeGitHub(comments={
            15: [{"body": VERDICT_BODY, "created_at": "2026-12-07T09:00:00Z",
                  "html_url": "https://github.com/o/core/issues/15#c1"}],
        })
        facts = facts_for_day(gh)
        prose = self._prose(chronicle.render_day_markdown(facts))
        self.assertIn(f"[#13]({url})", prose)
        self.assertEqual(chronicle._md_url(url), url)
        evil = "https://example.test/a)b<c>"
        self.assertEqual(
            chronicle._md_url(evil),
            "https://example.test/a%29b%3Cc%3E",
        )

    def test_cap_count_html_is_escaped_in_audit_section(self) -> None:
        facts = facts_for_day(self._gh("Починить favicon"))
        facts["audit"] = {
            "status": "ok",
            "passed": False,
            "cap_violations": [{
                "date": DAY,
                "project": "sandbox",
                "count": "<img src=x onerror=alert(1)>",
            }],
            "kernel_pushes": [],
        }
        prose = self._prose(chronicle.render_day_markdown(facts))
        self.assertNotIn("<img", prose)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;/день", prose)
        # нормальный int count — байт-в-байт как раньше
        facts["audit"]["cap_violations"][0]["count"] = 2
        prose_ok = self._prose(chronicle.render_day_markdown(facts))
        self.assertIn("sandbox: 2/день", prose_ok)
        self.assertNotIn("&amp;", prose_ok)

    def test_task_and_failure_number_html_is_escaped(self) -> None:
        facts = facts_for_day(self._gh("Починить favicon"))
        evil_task = "<img src=x onerror=alert(2)>"
        evil_fail = "<img src=x onerror=alert(3)>"
        facts["repos"][0]["tasks"][0]["number"] = evil_task
        facts["repos"][0]["failures"].append({
            "number": evil_fail,
            "title": "Упавшая задача",
            "url": "",
            "error": "boom",
        })
        prose = self._prose(chronicle.render_day_markdown(facts))
        self.assertNotIn("<img", prose)
        self.assertIn("#### #&lt;img src=x onerror=alert(2)&gt; Починить favicon", prose)
        self.assertIn("#### #&lt;img src=x onerror=alert(3)&gt; Упавшая задача", prose)
        # нормальные int number — байт-в-байт (#### #24 ...)
        facts["repos"][0]["tasks"][0]["number"] = 24
        facts["repos"][0]["failures"][-1]["number"] = 26
        prose_ok = self._prose(chronicle.render_day_markdown(facts))
        self.assertIn("#### #24 Починить favicon", prose_ok)
        self.assertIn("#### #26 Упавшая задача", prose_ok)

    def test_json_facts_block_is_unchanged_and_roundtrips(self) -> None:
        title = '<img src=x onerror=alert(1)>'
        facts = facts_for_day(self._gh(title))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = chronicle.write_day(root, facts)
            day, parsed, raw = chronicle.parse_day_file(path)
        self.assertEqual(day, DAY)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["repos"][0]["tasks"][0]["title"], title)
        # markdown-часть экранирована, машинный JSON — нет
        self.assertEqual(raw.count(title), 1)
        # Закрывающий fence — длиннее любого backtick-run внутри payload:
        # хвост JSON не может «вытечь» в markdown/HTML страницы дня.
        self.assertEqual(len(re.findall(r"^`{3,}json$", raw, re.M)), 1)


class AuditFactsFailClosedTest(unittest.TestCase):
    """P2: ошибка аудита не маскируется под PASS ни в md, ни на сайте."""

    def _facts(self, audit: dict[str, Any]) -> dict[str, Any]:
        return {
            "version": 2,
            "date": DAY,
            "issue_repo": "o/core",
            "diary_issue": 15,
            "repos": [{
                "alias": "sandbox",
                "repo": "o/sandbox",
                "live_url": "",
                "founding_issue": 13,
                "tasks": [],
                "failures": [],
                "verdicts": [],
            }],
            "audit": audit,
        }

    def test_legacy_error_facts_with_passed_true_render_error_badge(self) -> None:
        facts = self._facts({
            "status": "error",
            "error": "boom <tag>",
            "passed": True,
            "cap_violations": [],
            "kernel_pushes": [],
        })
        md = chronicle.render_day_markdown(facts)
        self.assertIn("Итог за 7 дней: **ОШИБКА**", md)
        self.assertNotIn("**PASS**", md)
        self.assertIn("ошибка аудита: boom &lt;tag&gt;", md)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chronicle.write_day(root, facts)
            site = chronicle.build_site(root).read_text(encoding="utf-8")
        self.assertIn("аудит: ОШИБКА", site)

    def test_error_field_without_status_is_error(self) -> None:
        facts = self._facts({"error": "boom", "passed": True})
        md = chronicle.render_day_markdown(facts)
        self.assertIn("Итог за 7 дней: **ОШИБКА**", md)
        self.assertNotIn("**PASS**", md)

    def test_error_field_with_status_ok_without_flag_still_error(self) -> None:
        facts = self._facts({"status": "ok", "error": "partial", "passed": True})
        self.assertIn("ОШИБКА", chronicle._audit_badge(facts["audit"]))

    def test_normal_passed_audit_renders_pass(self) -> None:
        facts = self._facts({"status": "ok", "passed": True,
                             "cap_violations": [], "kernel_pushes": []})
        md = chronicle.render_day_markdown(facts)
        self.assertIn("Итог за 7 дней: **PASS**", md)

    def test_normal_failed_audit_renders_fail(self) -> None:
        facts = self._facts({"status": "ok", "passed": False,
                             "cap_violations": [], "kernel_pushes": []})
        md = chronicle.render_day_markdown(facts)
        self.assertIn("Итог за 7 дней: **FAIL**", md)

    def test_audit_facts_propagates_report_error_fail_closed(self) -> None:
        gh = FakeGitHub(issues=[])
        report = {
            "status": "error",
            "error": "boom ghp_" + "a" * 30,
            "passed": True,
            "cap_violations": [],
            "kernel_pushes": [],
        }
        with mock.patch("scripts.audit_autonomy.audit", return_value=report):
            facts = chronicle.audit_facts(
                gh, day=DAY, issue_repo="o/core", diary_issue=15
            )
        self.assertEqual(facts["status"], "error")
        self.assertFalse(facts["passed"])
        self.assertIn("boom", facts["error"])
        self.assertNotIn("ghp_", facts["error"])
        self.assertLessEqual(len(facts["error"]), 200)
        self.assertIn("ОШИБКА", chronicle._audit_badge(facts))

    def test_audit_facts_normal_report_unchanged(self) -> None:
        gh = FakeGitHub(issues=[])
        report = {
            "status": "ok",
            "error": "",
            "passed": True,
            "cap_violations": [],
            "kernel_pushes": [],
        }
        with mock.patch("scripts.audit_autonomy.audit", return_value=report):
            facts = chronicle.audit_facts(
                gh, day=DAY, issue_repo="o/core", diary_issue=15
            )
        self.assertEqual(facts, {
            "status": "ok",
            "cap_violations": [],
            "kernel_pushes": [],
            "passed": True,
        })


class ParseFenceLengthTest(unittest.TestCase):
    """Вывод дня с ``` в payload парсится: fence длиннее любого backtick-run."""

    def test_backtick_payload_roundtrips(self) -> None:
        facts = {
            "version": 2,
            "date": DAY,
            "issue_repo": "o/core",
            "diary_issue": 15,
            "repos": [{
                "alias": "sandbox",
                "repo": "o/sandbox",
                "live_url": "",
                "founding_issue": 0,
                "tasks": [{"number": 1, "title": "Задача", "url": "u",
                           "status": "закрыта", "summary": "PR",
                           "done": ["a ``` b", "```json"]}],
                "failures": [],
                "verdicts": [],
            }],
        }
        md = chronicle.render_day_markdown(facts)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / f"{DAY}.md"
            path.write_text(md, encoding="utf-8")
            day, parsed, raw = chronicle.parse_day_file(path)
        self.assertEqual(day, DAY)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["repos"][0]["tasks"][0]["done"],
                         ["a ``` b", "```json"])
        self.assertIn("````json", raw)
        self.assertIn("````\n", raw)


if __name__ == "__main__":
    unittest.main()
