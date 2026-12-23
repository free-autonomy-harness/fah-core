"""Тесты библиотеки саб-ишью: чистая логика + замоканный HTTP, без сети."""
from __future__ import annotations

import io
import json
import sys
import unittest
import urllib.error
from unittest import mock

from scripts.subissues import (
    GitHub,
    SubissueError,
    ensure_parent_alive,
    parent_is_finished,
    render_task_body,
    sync_parent_closure,
)


def _mock_response(payload: bytes):
    """Ответ urlopen, пригодный для использования в `with`."""
    resp = mock.MagicMock()
    resp.__enter__.return_value = resp
    resp.read.return_value = payload
    return resp


class ParentIsFinishedTest(unittest.TestCase):
    def test_empty_list_is_not_finished(self) -> None:
        # Детей нет — закрывать родителя нельзя.
        self.assertFalse(parent_is_finished([]))

    def test_all_open_is_not_finished(self) -> None:
        children = [{"state": "open"}, {"state": "open"}]
        self.assertFalse(parent_is_finished(children))

    def test_all_closed_is_finished(self) -> None:
        children = [{"state": "closed"}, {"state": "closed"}]
        self.assertTrue(parent_is_finished(children))

    def test_mixed_is_not_finished(self) -> None:
        children = [{"state": "closed"}, {"state": "open"}, {"state": "closed"}]
        self.assertFalse(parent_is_finished(children))


class RenderTaskBodyTest(unittest.TestCase):
    TASK = {
        "what": "Добавить эндпоинт /health",
        "done_when": "curl /health отвечает 200 и {'status': 'ok'}",
        "priority": "high",
    }

    def test_body_contains_required_sections(self) -> None:
        body = render_task_body(self.TASK, parent_repo="o/r", parent_number=12)
        self.assertIn("## Что сделать", body)
        self.assertIn("## Done when", body)
        self.assertIn("Добавить эндпоинт /health", body)
        self.assertIn("curl /health отвечает 200", body)
        # Проверяемый критерий оформлен как чекбокс.
        self.assertIn("- [ ] curl /health", body)

    def test_body_contains_parent_link(self) -> None:
        body = render_task_body(self.TASK, parent_repo="o/r", parent_number=12)
        self.assertIn("o/r#12", body)

    def test_body_contains_priority(self) -> None:
        body = render_task_body(self.TASK, parent_repo="o/r", parent_number=12)
        self.assertIn("Приоритет: high", body)

    def test_priority_defaults_to_normal(self) -> None:
        body = render_task_body({"what": "x", "done_when": "y"}, parent_repo="o/r", parent_number=1)
        self.assertIn("Приоритет: normal", body)

    def test_done_when_is_required(self) -> None:
        with self.assertRaises(SubissueError):
            render_task_body({"what": "x"}, parent_repo="o/r", parent_number=1)

    def test_what_is_required(self) -> None:
        with self.assertRaises(SubissueError):
            render_task_body({"done_when": "y"}, parent_repo="o/r", parent_number=1)

    def test_invalid_parent_repo_is_rejected(self) -> None:
        with self.assertRaises(SubissueError):
            render_task_body(self.TASK, parent_repo="justname", parent_number=1)


class SyncParentClosureTest(unittest.TestCase):
    def _gh(self, children: list[dict], parent_state: str = "open") -> mock.Mock:
        gh = mock.Mock(spec=GitHub)
        gh.list_sub_issues.return_value = children
        gh.get_issue.return_value = {"number": 7, "state": parent_state}
        gh.get_issue_state.side_effect = lambda issue: issue["state"]
        return gh

    def test_all_children_closed_closes_open_parent(self) -> None:
        gh = self._gh([{"state": "closed"}, {"state": "closed"}])
        result = sync_parent_closure(gh, "o/r", 7)
        self.assertEqual(result, {
            "children": 2,
            "closed_children": 2,
            "parent_closed": True,
            "action": "closed",
        })
        gh.close_issue.assert_called_once_with("o/r", 7)

    def test_open_children_keep_parent_open(self) -> None:
        gh = self._gh([{"state": "closed"}, {"state": "open"}])
        result = sync_parent_closure(gh, "o/r", 7)
        self.assertEqual(result, {
            "children": 2,
            "closed_children": 1,
            "parent_closed": False,
            "action": "kept_open",
        })
        gh.close_issue.assert_not_called()
        # Родитель даже не запрашивается, когда дети не закончены.
        gh.get_issue.assert_not_called()

    def test_no_children_is_noop(self) -> None:
        gh = self._gh([])
        result = sync_parent_closure(gh, "o/r", 7)
        self.assertEqual(result, {
            "children": 0,
            "closed_children": 0,
            "parent_closed": False,
            "action": "no_children",
        })
        gh.close_issue.assert_not_called()

    def test_already_closed_parent_is_not_touched(self) -> None:
        # Все дети закрыты, но родитель уже закрыт раньше — close_issue не нужен.
        gh = self._gh([{"state": "closed"}], parent_state="closed")
        result = sync_parent_closure(gh, "o/r", 7)
        self.assertEqual(result["parent_closed"], True)
        self.assertEqual(result["action"], "closed")
        gh.close_issue.assert_not_called()

    def test_closed_parent_gets_done_label(self) -> None:
        """Симметрия с ensure_parent_alive: закрытый родитель снова «done»."""
        gh = self._gh([{"state": "closed"}])
        sync_parent_closure(gh, "o/r", 7)
        gh.add_label.assert_called_once_with("o/r", 7, "harness:done")


class EnsureParentAliveTest(unittest.TestCase):
    """A4 (FSM): родитель живёт, пока есть открытые саб-ишью."""

    def _gh(self, children: list[dict], parent_state: str = "open") -> mock.Mock:
        gh = mock.Mock(spec=GitHub)
        gh.list_sub_issues.return_value = children
        gh.get_issue.return_value = {"number": 7, "state": parent_state}
        gh.get_issue_state.side_effect = lambda issue: issue["state"]
        return gh

    def test_closed_parent_with_open_child_is_reopened(self) -> None:
        gh = self._gh([{"state": "open"}], parent_state="closed")
        result = ensure_parent_alive(gh, "o/r", 7)
        self.assertTrue(result["reopened"])
        self.assertEqual(result["action"], "reopened")
        self.assertEqual(result["open_children"], 1)
        gh.reopen_issue.assert_called_once_with("o/r", 7)
        gh.remove_label.assert_called_once_with("o/r", 7, "harness:done")

    def test_open_parent_is_kept(self) -> None:
        gh = self._gh([{"state": "open"}], parent_state="open")
        result = ensure_parent_alive(gh, "o/r", 7)
        self.assertFalse(result["reopened"])
        self.assertEqual(result["action"], "kept_open")
        gh.reopen_issue.assert_not_called()

    def test_all_children_closed_keeps_parent_closed(self) -> None:
        gh = self._gh([{"state": "closed"}], parent_state="closed")
        result = ensure_parent_alive(gh, "o/r", 7)
        self.assertFalse(result["reopened"])
        self.assertEqual(result["action"], "closed_parent")
        gh.reopen_issue.assert_not_called()

    def test_no_children_is_noop(self) -> None:
        gh = self._gh([], parent_state="closed")
        result = ensure_parent_alive(gh, "o/r", 7)
        self.assertEqual(result["action"], "no_children")
        gh.reopen_issue.assert_not_called()

    def test_missing_done_label_does_not_break_reopen(self) -> None:
        gh = self._gh([{"state": "open"}], parent_state="closed")
        gh.remove_label.side_effect = SubissueError("GitHub API 404")
        result = ensure_parent_alive(gh, "o/r", 7)
        self.assertTrue(result["reopened"])


class GitHubHttpTest(unittest.TestCase):
    """Проверка заголовков/путей через подмену urlopen — реальных запросов нет."""

    def test_request_sends_required_headers(self) -> None:
        gh = GitHub(token="t0k")
        resp = _mock_response(json.dumps({"number": 7, "state": "open"}).encode())
        with mock.patch("urllib.request.urlopen", return_value=resp) as urlopen:
            issue = gh.get_issue("o/r", 7)
        self.assertEqual(issue["number"], 7)
        req = urlopen.call_args.args[0]
        headers = {key.lower(): value for key, value in req.header_items()}
        self.assertEqual(headers["authorization"], "Bearer t0k")
        self.assertEqual(headers["accept"], "application/vnd.github+json")
        self.assertEqual(headers["user-agent"], "free-autonomy-harness")
        self.assertEqual(headers["x-github-api-version"], "2022-11-28")

    def test_no_token_omits_authorization(self) -> None:
        gh = GitHub(token="")
        resp = _mock_response(b'{"state": "open"}')
        with mock.patch("urllib.request.urlopen", return_value=resp) as urlopen:
            gh.get_issue("o/r", 7)
        req = urlopen.call_args.args[0]
        headers = {key.lower(): value for key, value in req.header_items()}
        self.assertNotIn("authorization", headers)

    def test_add_sub_issue_posts_sub_issue_id(self) -> None:
        gh = GitHub(token="t0k")
        resp = _mock_response(b'{"id": 1}')
        with mock.patch("urllib.request.urlopen", return_value=resp) as urlopen:
            gh.add_sub_issue("o/r", 7, 12345)
        req = urlopen.call_args.args[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertTrue(req.full_url.endswith("/repos/o/r/issues/7/sub_issues"))
        self.assertEqual(json.loads(req.data), {"sub_issue_id": 12345})

    def test_remove_label_url_encodes_label(self) -> None:
        # Двоеточие и пробел в имени метки не должны ломать URL или давать 404.
        gh = GitHub(token="t0k")
        resp = _mock_response(b"{}")
        with mock.patch("urllib.request.urlopen", return_value=resp) as urlopen:
            gh.remove_label("o/r", 7, "harness:done extra")
        req = urlopen.call_args.args[0]
        self.assertIn("labels/harness%3Adone%20extra", req.full_url)

    def test_list_sub_issues_returns_list(self) -> None:
        gh = GitHub(token="t0k")
        resp = _mock_response(json.dumps([{"id": 1, "state": "open"}]).encode())
        with mock.patch("urllib.request.urlopen", return_value=resp):
            children = gh.list_sub_issues("o/r", 7)
        self.assertEqual(children, [{"id": 1, "state": "open"}])

    def test_json_limits_become_subissue_error(self) -> None:
        # Ответ API не доверенный: int > 4300 цифр и глубокая вложенность.
        gh = GitHub(token="t0k")
        payloads = [('{"a": ' * 100000 + "1" + "}" * 100000).encode()]
        if sys.get_int_max_str_digits():
            payloads.append(('{"n": ' + "9" * 5000 + "}").encode())
        for raw in payloads:
            with self.subTest(size=len(raw)):
                resp = _mock_response(raw)
                with mock.patch("urllib.request.urlopen", return_value=resp):
                    with self.assertRaisesRegex(SubissueError, "invalid JSON"):
                        gh.get_issue("o/r", 7)

    def test_http_error_becomes_subissue_error(self) -> None:
        gh = GitHub(token="t0k")
        err = urllib.error.HTTPError(
            "https://api.github.com/repos/o/r/issues/7", 404, "Not Found", {}, io.BytesIO(b"{}")
        )
        with mock.patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaisesRegex(SubissueError, r"GitHub API 404"):
                gh.get_issue("o/r", 7)

    def test_get_issue_state_normalizes(self) -> None:
        self.assertEqual(GitHub.get_issue_state({"state": "CLOSED"}), "closed")
        self.assertEqual(GitHub.get_issue_state({"state": "open"}), "open")
        self.assertEqual(GitHub.get_issue_state({}), "")


if __name__ == "__main__":
    unittest.main()
