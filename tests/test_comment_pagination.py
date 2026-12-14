"""Безопасная пагинация repo-комментариев для rescue-скана.

Контракт (инцидент «>300 комментариев между прогонами»):
- с watermark сканируем страницы сверху вниз, пока не дойдём до страницы,
  содержащей id <= watermark; её дочитываем и стоп;
- предохранитель (20 страниц) не даёт бесконечно листать: если watermark не
  достигнут, `CommentPage.truncated=True` и dispatch НЕ двигает watermark
  мимо непрочитанного разрыва;
- без watermark поведение прежнее: max_pages=3, не больше 300 комментариев.
"""
from __future__ import annotations

import io
import sys
import unittest
import urllib.parse
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import CommentPage, GitHub  # noqa: E402
from scripts import dispatch  # noqa: E402

WATERMARK_VAR = "HARNESS_COMMENT_WATERMARK"


def comment(comment_id: int, number: int | None = None, body: str = "plain") -> dict:
    return {
        "id": comment_id,
        "issue_url": f"https://api.github.com/repos/o/r/issues/{number or comment_id}",
        "body": body,
        "created_at": "2026-12-11T12:00:00Z",
        "author_association": "OWNER",
        "user": {"login": "alice", "type": "User"},
    }


def paged_github(comments: list[dict], per_page: int = 100) -> tuple[GitHub, list[str]]:
    """GitHub-клиент с подменённым get: отдаёт комментарии как реальный API."""
    ordered = sorted(comments, key=lambda item: int(item["id"]), reverse=True)
    calls: list[str] = []

    def fake_get(path: str):
        calls.append(path)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
        page = int(query.get("page", ["1"])[0])
        start = (page - 1) * per_page
        return ordered[start : start + per_page]

    api = GitHub(token="x")
    api.get = fake_get  # type: ignore[method-assign]
    return api, calls


class RepoIssueCommentsPaginationTest(unittest.TestCase):
    def test_stops_after_page_containing_watermark(self) -> None:
        """>300 комментариев, watermark в середине: лишние страницы не читаем."""
        comments = [comment(comment_id) for comment_id in range(501, 901)]
        api, calls = paged_github(comments)

        page = api.repo_issue_comments("o/r", stop_at_id=700)

        self.assertIsInstance(page, CommentPage)
        self.assertFalse(page.truncated)
        # 900..801, 800..701, 700..601 — третья страница содержит watermark.
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(page), 300)
        self.assertEqual(min(item["id"] for item in page), 601)
        self.assertEqual(page.oldest_id, 601)

    def test_full_last_page_below_watermark_still_stops(self) -> None:
        """Страница целиком старше watermark: дочитали её и остановились."""
        comments = [comment(comment_id) for comment_id in range(1, 251)]
        api, calls = paged_github(comments)

        page = api.repo_issue_comments("o/r", stop_at_id=60)

        self.assertFalse(page.truncated)
        # 250..151, 150..51 -> вторая содержит 60, третью не читаем.
        self.assertEqual(len(calls), 2)
        self.assertEqual(page.oldest_id, 51)

    def test_safety_cap_reports_truncation_and_warns(self) -> None:
        """Watermark не достигнут за 20 страниц — truncated + warning."""
        comments = [comment(comment_id) for comment_id in range(1, 3001)]
        api, calls = paged_github(comments)

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            page = api.repo_issue_comments("o/r", stop_at_id=1)

        self.assertEqual(len(calls), 20)
        self.assertEqual(len(page), 2000)
        self.assertTrue(page.truncated)
        self.assertIn("safety cap", stderr.getvalue())
        self.assertIn("watermark", stderr.getvalue())

    def test_no_watermark_three_page_cap_reports_truncation(self) -> None:
        """Bootstrap без watermark: cap 3 страницы; полная последняя = truncated."""
        comments = [comment(comment_id) for comment_id in range(1, 501)]
        api, calls = paged_github(comments)

        page = api.repo_issue_comments("o/r")

        self.assertEqual(len(calls), 3)
        self.assertEqual(len(page), 300)
        # За cap'ом могли остаться свежие команды: rescue не должен считать
        # окно прочитанным целиком (иначе потеряет их без следа).
        self.assertTrue(page.truncated)

    def test_no_watermark_short_history_stops_early(self) -> None:
        comments = [comment(comment_id) for comment_id in range(1, 41)]
        api, calls = paged_github(comments)

        page = api.repo_issue_comments("o/r")

        self.assertEqual(len(calls), 1)
        self.assertEqual(len(page), 40)


class RescueWithPaginationTest(unittest.TestCase):
    """dispatch.rescue_comment_commands поверх реальной пагинации клиента."""

    def _api(self, comments: list[dict], watermark: str) -> tuple[mock.Mock, list[str]]:
        client, calls = paged_github(comments)
        api = mock.Mock()
        api.get_variable.return_value = watermark
        api.issue_comments.return_value = []
        api.repo_issue_comments = client.repo_issue_comments
        api.get_issue.side_effect = lambda repo, number: {
            "number": number,
            "labels": [{"name": "target:core"}],
        }
        return api, calls

    def test_commands_across_more_than_300_comments_all_applied(self) -> None:
        comments = [comment(comment_id) for comment_id in range(501, 901)]
        # Команды по обе стороны watermark: старая (650) игнорируется,
        # свежие (720, 850) применяются.
        comments[650 - 501]["body"] = "/harness retry"
        comments[720 - 501]["body"] = "/harness retry"
        comments[850 - 501]["body"] = "/harness publish"
        api, calls = self._api(comments, "700")

        applied = dispatch.rescue_comment_commands(api, "o/r")

        self.assertEqual(applied, 2)
        targets = {call.args[1] for call in api.get_issue.call_args_list}
        self.assertEqual(targets, {720, 850})
        # Watermark уходит на самый свежий прочитанный комментарий.
        api.set_variable.assert_called_once_with("o/r", WATERMARK_VAR, "900")
        self.assertEqual(len(calls), 3)

    def test_cap_does_not_advance_watermark_past_unread_gap(self) -> None:
        comments = [comment(comment_id) for comment_id in range(1, 3001)]
        comments[1500 - 1]["body"] = "/harness retry"
        api, calls = self._api(comments, "1000")

        applied = dispatch.rescue_comment_commands(api, "o/r")

        # Усечённый скан не применяем: ниже разрыва есть непрочитанные команды,
        # а повторный прогон не должен переигрывать уже применённое.
        self.assertEqual(applied, 0)
        # watermark не двигается: разрыв 1000..1000 ниже cap не прочитан.
        api.set_variable.assert_not_called()
        self.assertEqual(len(calls), 20)

    def test_bootstrap_scan_still_uses_three_pages(self) -> None:
        comments = [comment(comment_id) for comment_id in range(1, 501)]
        api, calls = self._api(comments, "")

        dispatch.rescue_comment_commands(api, "o/r")

        self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
