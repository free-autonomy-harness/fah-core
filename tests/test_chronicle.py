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
import io
import json
import os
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


class ReviewDispatcher:
    """Токен-клиент verify-репо: dispatch публикует свежий meta-review run.

    Эмулирует настоящий контур независимого ревьюера: до dispatch на SHA
    свежего вердикта нет, после — check run `meta-review` на точном head SHA.
    """

    def __init__(self, target: Any) -> None:
        self.target = target
        self.posts: list[tuple[str, Any]] = []

    def post(self, path: str, payload: Any = None, **kwargs: Any) -> Any:
        self.posts.append((path, payload))
        if path.endswith("/dispatches"):
            client_payload = (payload or {}).get("client_payload") or {}
            self.target.fresh_review_sha = str(client_payload.get("head_sha") or "")
        return {}


DAY = "2026-12-07"
OTHER_DAY = "2026-11-30"
COMMIT_SHA = "c" * 40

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
        # Gate evidence: статусы и check runs на head SHA. Свежий meta-review
        # появляется только после dispatch (ReviewDispatcher ниже) — как в
        # жизни: до dispatch независимого вердикта на SHA нет.
        self.statuses: list[dict[str, Any]] = []
        self.checks: list[dict[str, Any]] = []
        self.fresh_review_sha: str = ""
        self.statuses_created: list[tuple[str, str, str]] = []
        self.merged: list[tuple[str, int, str]] = []
        self.merge_messages: list[str] = []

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

    def combined_status(self, repo: str, sha: str) -> dict[str, Any]:
        statuses = []
        for status in self.statuses:
            item = dict(status)
            item.setdefault("sha", sha)
            item.setdefault("creator", {"login": "free-autonomy-harness-bot[bot]"})
            statuses.append(item)
        return {"statuses": statuses}

    def check_runs(self, repo: str, sha: str) -> list[dict[str, Any]]:
        runs = list(self.checks)
        if self.fresh_review_sha and self.fresh_review_sha == sha:
            runs.append(
                {
                    "id": 99,
                    "name": "meta-review",
                    "status": "completed",
                    "conclusion": "success",
                    "head_sha": sha,
                    "details_url": "https://github.com/o/fah-verify/actions/runs/99",
                    "app": {"id": 15368, "slug": "github-actions"},
                }
            )
        return runs

    def create_status(
        self,
        repo: str,
        sha: str,
        context: str,
        state: str,
        description: str = "",
        target_url: str | None = None,
    ) -> dict[str, Any]:
        self.statuses_created.append((sha, context, state))
        self.statuses.append(
            {
                "context": context,
                "state": state,
                "sha": sha,
                "creator": {"login": "free-autonomy-harness-bot[bot]"},
            }
        )
        return {}

    def pull_files(self, repo: str, number: int, *, max_pages: int = 100) -> list[dict[str, Any]]:
        return [{"filename": "2026-12/2026-12-07.md"}]

    def merge_pull(self, repo: str, number: int, sha: str, **kwargs: Any) -> dict[str, Any]:
        self.merged.append((repo, int(number), sha))
        self.merge_messages.append(str(kwargs.get("message") or ""))
        return {"merged": True, "sha": sha}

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
            return {"sha": COMMIT_SHA}
        if path.endswith("/git/refs"):
            return {"ref": (data or {}).get("ref"), "object": {"sha": COMMIT_SHA}}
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
        self.assertEqual(ref_patches[0][1]["sha"], COMMIT_SHA)
        self.assertIs(ref_patches[0][1]["force"], True)

    def test_sync_merge_squashes_own_pr(self) -> None:
        """Автономный режим (2026-12-08): sync --merge мержит свой PR.

        Merge идёт через общий premerge gate: fresh meta-review
        диспетчеризуется на точном head SHA (иначе доверенный путь
        deadlock'ился бы), squash только после gate.
        """
        gh = FakeGitHub()
        dispatcher = ReviewDispatcher(gh)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            with (
                mock.patch.object(chronicle, "GitHub", return_value=gh),
                mock.patch("scripts.premerge_gate.GitHub", return_value=dispatcher),
                mock.patch.dict(
                    os.environ,
                    {
                        "VERIFY_REPO": "o/fah-verify",
                        "VERIFY_TOKEN": "verify-token",
                        "META_REVIEW_APP_ID": "15368",
                        "HARNESS_APP_ID": "15368",
                    },
                ),
            ):
                rc = chronicle.main([
                    "sync", "--out", str(root), "--repo", "o/chronicle", "--merge",
                ])
        self.assertEqual(rc, 0)
        self.assertEqual(gh.merged, [("o/chronicle", 7, COMMIT_SHA)])
        # Обычный merge без FORCE_MERGE: пометки обхода в merge-сообщении нет.
        self.assertEqual(gh.merge_messages, [""])
        # Named-канал harness/verify выставлен на head SHA до gate.
        self.assertTrue(
            any(ctx == "harness/verify" and state == "success" for _, ctx, state in gh.statuses_created)
        )
        # Свежий независимый вердикт запрошен на точном head SHA PR.
        self.assertEqual(gh.fresh_review_sha, COMMIT_SHA)
        self.assertTrue(
            any(path.endswith("/dispatches") for path, _ in dispatcher.posts)
        )

    def test_sync_merge_failure_leaves_pr_open(self) -> None:
        """Merge не прошёл (dirty) — прогон не падает, PR остаётся открытым."""
        class DirtyGitHub(FakeGitHub):
            def merge_pull(self, repo: str, number: int, sha: str, **kwargs: Any) -> Any:
                raise GitHubError(405, "Pull Request is not mergeable")

        gh = DirtyGitHub()
        dispatcher = ReviewDispatcher(gh)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            with (
                mock.patch.object(chronicle, "GitHub", return_value=gh),
                mock.patch("scripts.premerge_gate.GitHub", return_value=dispatcher),
                mock.patch.dict(
                    os.environ,
                    {
                        "VERIFY_REPO": "o/fah-verify",
                        "VERIFY_TOKEN": "verify-token",
                        "META_REVIEW_APP_ID": "15368",
                        "HARNESS_APP_ID": "15368",
                    },
                ),
            ):
                rc = chronicle.main([
                    "sync", "--out", str(root), "--repo", "o/chronicle", "--merge",
                ])
        self.assertEqual(rc, 0)
        self.assertEqual(len(gh.created_pulls), 1)
        self.assertEqual(gh.merged, [])

    def test_sync_merge_without_gate_evidence_is_impossible(self) -> None:
        """Нет VERIFY-конфигурации → fresh meta-review невозможен → merge
        fail-closed заблокирован, прогон падает с rc=1."""
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            with (
                mock.patch.object(chronicle, "GitHub", return_value=gh),
                mock.patch.dict(os.environ, {}, clear=True),
            ):
                rc = chronicle.main([
                    "sync", "--out", str(root), "--repo", "o/chronicle", "--merge",
                ])
        self.assertEqual(rc, 1)
        self.assertEqual(gh.merged, [])

    def test_blocked_gate_prevents_sync_merge(self) -> None:
        gh = FakeGitHub()
        dispatcher = ReviewDispatcher(gh)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            with (
                mock.patch.object(chronicle, "GitHub", return_value=gh),
                mock.patch("scripts.premerge_gate.GitHub", return_value=dispatcher),
                mock.patch.dict(
                    os.environ,
                    {
                        "VERIFY_REPO": "o/fah-verify",
                        "VERIFY_TOKEN": "verify-token",
                        "META_REVIEW_APP_ID": "15368",
                        "HARNESS_APP_ID": "15368",
                    },
                ),
                mock.patch.object(
                    chronicle,
                    "premerge_gate",
                    return_value=(False, ["forced block"]),
                ) as gate,
            ):
                rc = chronicle.main([
                    "sync", "--out", str(root), "--repo", "o/chronicle", "--merge",
                ])
        self.assertEqual(rc, 1)
        gate.assert_called_once()
        self.assertEqual(gh.merged, [])

    def test_sync_merge_without_fresh_review_does_not_deadlock(self) -> None:
        """На SHA нет ни одного meta-review — dispatch создаёт свежий,
        gate проходит, merge выполняется. Регрессия deadlock'а доверенного
        пути: gate требовал вердикт, который никто не запрашивал."""
        gh = FakeGitHub()
        self.assertEqual(gh.checks, [])
        dispatcher = ReviewDispatcher(gh)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            with (
                mock.patch.object(chronicle, "GitHub", return_value=gh),
                mock.patch("scripts.premerge_gate.GitHub", return_value=dispatcher),
                mock.patch.dict(
                    os.environ,
                    {
                        "VERIFY_REPO": "o/fah-verify",
                        "VERIFY_TOKEN": "verify-token",
                        "META_REVIEW_APP_ID": "15368",
                        "HARNESS_APP_ID": "15368",
                    },
                ),
            ):
                rc = chronicle.main([
                    "sync", "--out", str(root), "--repo", "o/chronicle", "--merge",
                ])
        self.assertEqual(rc, 0)
        self.assertTrue(gh.merged)
        self.assertEqual(gh.fresh_review_sha, COMMIT_SHA)

    def test_blocked_sync_merge_outputs_structured_verdict(self) -> None:
        """ok/forced/reasons не теряются при блокировке: вердикт печатается
        в stderr и дублируется в сообщении HarnessError."""
        gh = FakeGitHub()
        dispatcher = ReviewDispatcher(gh)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            with (
                mock.patch.object(chronicle, "GitHub", return_value=gh),
                mock.patch("scripts.premerge_gate.GitHub", return_value=dispatcher),
                mock.patch.dict(
                    os.environ,
                    {
                        "VERIFY_REPO": "o/fah-verify",
                        "VERIFY_TOKEN": "verify-token",
                        "META_REVIEW_APP_ID": "15368",
                        "HARNESS_APP_ID": "15368",
                    },
                ),
                mock.patch.object(
                    chronicle,
                    "premerge_gate",
                    return_value=(False, ["review_success is not true"]),
                ),
                mock.patch("sys.stderr", new_callable=io.StringIO) as err,
            ):
                rc = chronicle.main([
                    "sync", "--out", str(root), "--repo", "o/chronicle", "--merge",
                ])
        self.assertEqual(rc, 1)
        self.assertEqual(gh.merged, [])
        self.assertIn("premerge gate blocked merge of chronicle PR #7", err.getvalue())
        self.assertIn('"ok": false', err.getvalue())
        self.assertIn("premerge_gate=", err.getvalue())

    def test_lowercase_force_merge_is_not_a_bypass(self) -> None:
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            with (
                mock.patch.object(chronicle, "GitHub", return_value=gh),
                mock.patch.dict(os.environ, {"force_merge": "true"}, clear=True),
            ):
                rc = chronicle.main([
                    "sync", "--out", str(root), "--repo", "o/chronicle", "--merge",
                ])
        self.assertEqual(rc, 1)
        self.assertEqual(gh.merged, [])

    def test_force_merge_is_the_only_bypass(self) -> None:
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            with (
                mock.patch.object(chronicle, "GitHub", return_value=gh),
                mock.patch.dict(os.environ, {"FORCE_MERGE": "true"}, clear=True),
            ):
                rc = chronicle.main([
                    "sync", "--out", str(root), "--repo", "o/chronicle", "--merge",
                ])
        self.assertEqual(rc, 0)
        self.assertEqual(gh.merged, [("o/chronicle", 7, COMMIT_SHA)])
        self.assertIn("FORCE_MERGE", gh.merge_messages[0])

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


if __name__ == "__main__":
    unittest.main()
