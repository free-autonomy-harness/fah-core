"""Тесты гигиены дневника: scripts/diary_archive.py (minimizeComment).

Правила (владелец, 2026-12-07): за один день — все дайджесты кроме последнего;
дайджесты и dev/project-отчёты старше keep-days; вердикты тест-юзера и
state/progress-комментарии не трогаются никогда; ошибка GraphQL на одном
комментарии не ломает проход (fail-soft).
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import daily, diary_archive, project_report  # noqa: E402
from scripts.common import PROGRESS_MARKER, STATE_MARKER  # noqa: E402
from scripts.diary_archive import (  # noqa: E402
    MINIMIZE_CLASSIFIER,
    classify_comment,
    plan_minimizations,
    render_summary,
    run_archive,
)

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def comment(node_id: str, body: str, created_at: str) -> dict:
    """Fixture-комментарий дневника в форме, близкой к ответу GitHub API."""
    return {
        "node_id": node_id,
        "body": body,
        "created_at": created_at,
        "html_url": f"https://github.com/o/core/issues/15#issuecomment-{node_id}",
    }


def digest_body(day: str) -> str:
    return f"# Дневной дайджест {day}\n\n## Очередь\n—\n"


DEV_REPORT = "<!-- harness-dev-report v1 -->\nОтчёт разработки за день.\n"
PROJECT_REPORT = "<!-- harness-project-report v1 -->\n# Проектный отчёт\n"
VERDICT = (
    "<!-- test-user:verdict -->\n- Проект: sandbox\n- Вердикт: done ✅\n"
)
STATE_COMMENT = "<!-- harness-state v1 -->\niterations: 3\n"
PROGRESS_COMMENT = "<!-- harness-progress v1 -->\nэтап: publish\n"


class FakeGH:
    """Фейковый клиент: список комментариев + запись минимизаций.

    ``fail_node_ids`` — node_id, на которых GraphQL падает (проверка fail-soft).
    """

    def __init__(self, comments: list[dict], fail_node_ids: tuple[str, ...] = ()) -> None:
        self.comments = comments
        self.fail_node_ids = set(fail_node_ids)
        self.minimized: list[tuple[str, str]] = []

    def issue_comments(self, repo: str, number: int) -> list[dict]:
        return list(self.comments)

    def minimize_comment(self, node_id: str, classifier: str = MINIMIZE_CLASSIFIER) -> dict:
        if node_id in self.fail_node_ids:
            raise diary_archive.GitHubError(f"GraphQL error for {node_id}")
        self.minimized.append((node_id, classifier))
        return {"isMinimized": True, "minimizedReason": classifier}


def fixture_comments() -> list[dict]:
    """Дневник: дубли дайджестов, старые и свежие отчёты, защищённые записи."""
    return [
        comment("c4", digest_body("2026-12-04"), "2026-12-04T06:00:00Z"),
        comment("c5", digest_body("2026-12-04"), "2026-12-04T08:00:00Z"),
        comment("c3", digest_body("2026-12-06"), "2026-12-06T06:00:00Z"),
        comment("c1", digest_body("2026-12-07"), "2026-12-07T06:00:00Z"),
        comment("c2", digest_body("2026-12-07"), "2026-12-07T07:00:00Z"),
        comment("c6", DEV_REPORT, "2026-12-06T09:00:00Z"),
        comment("c7", DEV_REPORT, "2026-12-04T09:00:00Z"),
        comment("c8", PROJECT_REPORT, "2026-12-04T10:00:00Z"),
        comment("c9", PROJECT_REPORT, "2026-12-07T10:00:00Z"),
        comment("c10", VERDICT, "2026-11-20T10:00:00Z"),
        comment("c11", STATE_COMMENT, "2026-11-20T11:00:00Z"),
        comment("c12", PROGRESS_COMMENT, "2026-11-20T12:00:00Z"),
        comment("c13", "Обычный комментарий без маркеров", "2026-11-20T13:00:00Z"),
    ]


class ClassifyCommentTest(unittest.TestCase):
    def test_digest_detected_by_daily_title(self) -> None:
        self.assertEqual(classify_comment(digest_body("2026-12-04")), ("daily", "2026-12-04"))

    def test_dev_and_project_reports(self) -> None:
        self.assertEqual(classify_comment(DEV_REPORT), ("dev", ""))
        self.assertEqual(classify_comment(PROJECT_REPORT), ("project", ""))

    def test_protected_markers_win_over_anything(self) -> None:
        # Вердикт/state/progress не опознаются как архивируемые, даже если
        # внутри затесался заголовок дайджеста или чужой маркер.
        mixed = f"{VERDICT}\n{digest_body('2026-12-01')}"
        self.assertIsNone(classify_comment(mixed))
        mixed_dev = f"{STATE_COMMENT}\n{DEV_REPORT}"
        self.assertIsNone(classify_comment(mixed_dev))
        self.assertIsNone(classify_comment(PROGRESS_COMMENT))

    def test_unknown_comment_is_not_classified(self) -> None:
        self.assertIsNone(classify_comment("просто текст"))
        self.assertIsNone(classify_comment("## Harness: готово"))


class PlanMinimizationsTest(unittest.TestCase):
    """Правила планирования (keep_days=2: cutoff = 2026-12-05)."""

    def setUp(self) -> None:
        self.plan = plan_minimizations(fixture_comments(), now=NOW)

    def test_digest_duplicates_of_one_day_except_last(self) -> None:
        by_node = {item["node_id"]: item for item in self.plan}
        # 2026-12-07: два дайджеста — минимизируется первый, последний нет.
        self.assertEqual(by_node["c1"]["reason"], "same-day")
        self.assertNotIn("c2", by_node)
        # 2026-12-04: оба дайджеста под правилами — дубль и «старый день».
        self.assertEqual(by_node["c4"]["reason"], "same-day")
        self.assertEqual(by_node["c5"]["reason"], "old")
        # 2026-12-06 (вчера, в пределах keep_days): последний дайджест дня жив.
        self.assertNotIn("c3", by_node)

    def test_old_reports_minimized_recent_kept(self) -> None:
        by_node = {item["node_id"]: item for item in self.plan}
        # Старые (2026-12-04 < cutoff 2026-12-05) dev/project-отчёты — в план.
        self.assertEqual(by_node["c7"]["reason"], "old")
        self.assertEqual(by_node["c8"]["reason"], "old")
        # Свежие (вчера/сегодня) — нет.
        self.assertNotIn("c6", by_node)
        self.assertNotIn("c9", by_node)

    def test_verdicts_state_progress_never_planned(self) -> None:
        nodes = {item["node_id"] for item in self.plan}
        self.assertEqual(nodes & {"c10", "c11", "c12", "c13"}, set())

    def test_each_comment_planned_once(self) -> None:
        nodes = [item["node_id"] for item in self.plan]
        self.assertEqual(len(nodes), len(set(nodes)))

    def test_keep_days_zero_minimizes_yesterday_too(self) -> None:
        plan = plan_minimizations(fixture_comments(), now=NOW, keep_days=0)
        nodes = {item["node_id"]: item["reason"] for item in plan}
        # cutoff = сегодня: последний дайджест вчера и dev-отчёт вчера сворачиваются.
        self.assertEqual(nodes.get("c3"), "old")
        self.assertEqual(nodes.get("c6"), "old")
        # Сегодняшний последний дайджест жив даже при keep_days=0.
        self.assertNotIn("c2", nodes)

    def test_comment_without_node_id_skipped(self) -> None:
        broken = comment("", digest_body("2026-12-03"), "2026-12-03T06:00:00Z")
        plan = plan_minimizations([broken, *fixture_comments()], now=NOW)
        nodes = [item["node_id"] for item in plan]
        self.assertNotIn("", nodes)
        # План без «битого» комментария совпадает с обычным.
        self.assertEqual(set(nodes), {"c4", "c5", "c1", "c7", "c8"})

    def test_negative_keep_days_rejected(self) -> None:
        with self.assertRaises(ValueError):
            plan_minimizations([], now=NOW, keep_days=-1)


class RunArchiveTest(unittest.TestCase):
    def test_minimizes_according_to_plan(self) -> None:
        gh = FakeGH(fixture_comments())
        result = run_archive(gh, "o/core", 15, now=NOW)
        self.assertEqual(
            [node for node, _ in gh.minimized], [item["node_id"] for item in result["plan"]]
        )
        self.assertEqual(result["errors"], [])
        self.assertTrue(gh.minimized)
        for _, classifier in gh.minimized:
            self.assertEqual(classifier, MINIMIZE_CLASSIFIER)

    def test_verdicts_and_state_not_sent_to_graphql(self) -> None:
        gh = FakeGH(fixture_comments())
        run_archive(gh, "o/core", 15, now=NOW)
        minimized = {node for node, _ in gh.minimized}
        self.assertEqual(minimized & {"c10", "c11", "c12", "c13"}, set())

    def test_graphql_error_is_fail_soft(self) -> None:
        """Ошибка на одном комментарии не ломает проход: остальные свёрнуты."""
        gh = FakeGH(fixture_comments(), fail_node_ids=("c5", "c1"))
        result = run_archive(gh, "o/core", 15, now=NOW)
        minimized = {node for node, _ in gh.minimized}
        # Упавшие пропущены, но план выполнен на остальных.
        self.assertEqual(minimized & {"c5", "c1"}, set())
        self.assertIn("c4", minimized)
        self.assertIn("c7", minimized)
        self.assertIn("c8", minimized)
        self.assertEqual(len(result["errors"]), 2)
        self.assertTrue(all("error" in item for item in result["errors"]))

    def test_dry_run_touches_nothing(self) -> None:
        gh = FakeGH(fixture_comments())
        result = run_archive(gh, "o/core", 15, now=NOW, dry_run=True)
        self.assertEqual(gh.minimized, [])
        self.assertTrue(all(item.get("dry_run") for item in result["minimized"]))
        self.assertEqual(len(result["minimized"]), len(result["plan"]))


class RenderSummaryTest(unittest.TestCase):
    def test_summary_lists_minimized_and_counts(self) -> None:
        result = run_archive(FakeGH(fixture_comments()), "o/core", 15, now=NOW)
        text = render_summary(result)
        self.assertIn("## Гигиена дневника o/core#15", text)
        self.assertIn(f"Минимизировано {len(result['plan'])} из {len(result['plan'])}", text)
        self.assertIn("дайджест", text)
        self.assertIn("дубль дня", text)
        self.assertIn("старше keep-days", text)
        self.assertIn("#issuecomment-c4", text)

    def test_summary_shows_errors(self) -> None:
        result = run_archive(
            FakeGH(fixture_comments(), fail_node_ids=("c5",)), "o/core", 15, now=NOW
        )
        text = render_summary(result)
        self.assertIn("ОШИБКА", text)
        self.assertIn("GraphQL error for c5", text)

    def test_summary_for_clean_diary(self) -> None:
        text = render_summary({
            "repo": "o/core", "issue": 15, "keep_days": 2,
            "classifier": MINIMIZE_CLASSIFIER, "dry_run": False,
            "total_comments": 5, "plan": [], "minimized": [], "errors": [],
        })
        self.assertIn("ничего не нашлось", text)


class MarkersMatchSourcesTest(unittest.TestCase):
    """Маркеры архиватора согласованы с исходниками — иначе мисклассификация."""

    def test_markers_match_sources(self) -> None:
        self.assertEqual(diary_archive.TEST_USER_MARKER, daily.TEST_USER_MARKER)
        self.assertEqual(
            diary_archive.PROJECT_REPORT_MARKER, project_report.PROJECT_REPORT_MARKER
        )
        self.assertEqual(diary_archive.STATE_MARKER, STATE_MARKER)
        self.assertEqual(diary_archive.PROGRESS_MARKER, PROGRESS_MARKER)


class HttpSafetyTest(unittest.TestCase):
    def test_cross_host_redirect_drops_authorization(self) -> None:
        seen: list[tuple[str, str | None]] = []

        class Second(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                seen.append(("second", self.headers.get("Authorization")))
                body = json.dumps([{"node_id": "n1", "body": "x"}]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):  # noqa: D401
                return

        second = ThreadingHTTPServer(("127.0.0.1", 0), Second)

        class First(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                seen.append(("first", self.headers.get("Authorization")))
                self.send_response(302)
                self.send_header(
                    "Location",
                    f"http://127.0.0.1:{second.server_address[1]}/comments",
                )
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):  # noqa: D401
                return

        first = ThreadingHTTPServer(("127.0.0.1", 0), First)
        for srv in (first, second):
            threading.Thread(
                target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
            ).start()
        self.addCleanup(first.server_close)
        self.addCleanup(second.server_close)
        self.addCleanup(first.shutdown)
        self.addCleanup(second.shutdown)

        gh = diary_archive.GitHub(
            token="tok-secret", api=f"http://127.0.0.1:{first.server_address[1]}"
        )
        payload = gh._request("GET", "/comments")
        self.assertEqual(payload, [{"node_id": "n1", "body": "x"}])
        self.assertEqual(
            seen,
            [("first", "Bearer tok-secret"), ("second", None)],
        )

    def test_oversized_response_is_rejected(self) -> None:
        class FakeResponse:
            def __init__(self, raw: bytes) -> None:
                self.raw = raw
                self.requested: list[int] = []

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, amount: int = -1) -> bytes:
                self.requested.append(amount)
                return self.raw[:amount]

        raw = b'{"x": "' + b"a" * (diary_archive.MAX_RESPONSE_BYTES + 1) + b'"}'
        response = FakeResponse(raw)
        with mock.patch.object(
            diary_archive._HTTP_OPENER, "open", return_value=response
        ):
            with self.assertRaises(diary_archive.GitHubError) as caught:
                diary_archive.GitHub(token="tok")._request("GET", "/comments")
        self.assertIn("exceeds", str(caught.exception))
        self.assertEqual(response.requested, [diary_archive.MAX_RESPONSE_BYTES + 1])

    def test_http_error_body_is_read_with_cap(self) -> None:
        class FakeHTTPError(urllib.error.HTTPError):
            def __init__(self, code: int, body: bytes) -> None:
                super().__init__("https://api.github.com/x", code, "err", {}, None)
                self._body = body
                self.requested: list[int] = []

            def read(self, amount: int = -1) -> bytes:
                self.requested.append(amount)
                return self._body[:amount]

        huge = b"e" * (diary_archive.MAX_RESPONSE_BYTES + 100)
        exc = FakeHTTPError(500, huge)
        with mock.patch.object(
            diary_archive._HTTP_OPENER, "open", side_effect=exc
        ):
            with self.assertRaises(diary_archive.GitHubError) as caught:
                diary_archive.GitHub(token="tok")._request("GET", "/comments")
        self.assertEqual(exc.requested, [diary_archive.MAX_RESPONSE_BYTES + 1])
        self.assertIn("GitHub API 500", str(caught.exception))
        self.assertLess(len(str(caught.exception)), 1000)

    def test_response_at_limit_is_accepted(self) -> None:
        class FakeResponse:
            def __init__(self, raw: bytes) -> None:
                self.raw = raw

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, amount: int = -1) -> bytes:
                return self.raw[:amount]

        prefix = b'{"x": "'
        suffix = b'"}'
        fill = b"a" * (diary_archive.MAX_RESPONSE_BYTES - len(prefix) - len(suffix))
        raw = prefix + fill + suffix
        self.assertEqual(len(raw), diary_archive.MAX_RESPONSE_BYTES)
        with mock.patch.object(
            diary_archive._HTTP_OPENER, "open", return_value=FakeResponse(raw)
        ):
            payload = diary_archive.GitHub(token="tok")._request("GET", "/comments")
        self.assertEqual(payload["x"], fill.decode("ascii"))


class CliTest(unittest.TestCase):
    def test_dry_run_writes_summary_to_out_and_step_summary(self) -> None:
        gh = FakeGH(fixture_comments())
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "summary.md"
            step = Path(tmp) / "step.md"
            with mock.patch.object(diary_archive, "GitHub", return_value=gh), \
                    mock.patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": str(step)}):
                code = diary_archive.main([
                    "--issue-repo", "o/core",
                    "--issue", "15",
                    "--keep-days", "2",
                    "--dry-run",
                    "--out", str(out),
                ])
            self.assertEqual(code, 0)
            self.assertEqual(gh.minimized, [])  # dry-run ничего не сворачивает
            text = out.read_text(encoding="utf-8")
            self.assertIn("## Гигиена дневника o/core#15", text)
            self.assertEqual(step.read_text(encoding="utf-8"), text)

    def test_real_run_minimizes_and_appends_step_summary(self) -> None:
        gh = FakeGH(fixture_comments())
        with tempfile.TemporaryDirectory() as tmp:
            step = Path(tmp) / "step.md"
            step.write_text("previous\n", encoding="utf-8")
            with mock.patch.object(diary_archive, "GitHub", return_value=gh), \
                    mock.patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": str(step)}):
                code = diary_archive.main([
                    "--issue-repo", "o/core",
                    "--issue", "15",
                ])
            self.assertEqual(code, 0)
            self.assertTrue(gh.minimized)
            appended = step.read_text(encoding="utf-8")
            self.assertTrue(appended.startswith("previous\n"))
            self.assertIn("## Гигиена дневника o/core#15", appended)

    def test_negative_keep_days_exit_code(self) -> None:
        code = diary_archive.main(
            ["--issue-repo", "o/core", "--issue", "15", "--keep-days", "-1"]
        )
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
