"""core audit7: закрытый БЕЗ merge PR != already_merged + JSON bounds."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from publish.merge import merge_pr
from scripts import state as state_script
from scripts.common import (
    DEFAULT_BOT_LOGIN,
    PROGRESS_MARKER,
    STATE_MARKER,
    HarnessError,
    extract_marked_json,
    load_target,
    parse_state_comment,
)

BOT = DEFAULT_BOT_LOGIN
# Глубина, на которой json.loads гарантированно уходит в RecursionError
# (на Python 3.14 порог ~100k: 20000 парсится без ошибки, и тест был бы
# вакуумным — extract_marked_json возвращал None из-за isinstance, а
# load_state падал в HarnessError("state must be a JSON object")).
DEEP_NESTING = "[" * 100000 + "]" * 100000


class ClosedUnmergedPrIsNotSuccessTest(unittest.TestCase):
    """GitHub заполняет merge_commit_sha и у закрытого без merge PR.

    Живой факт: cli/cli#15474 — state=closed, merged=false,
    merge_commit_sha=b878c18... (sha тестового merge-коммита). Старый
    _merged_pull считал такой PR успешно замерженным и publish шёл дальше
    (wait_for_ref ждал sha, которого никогда не будет на main).
    """

    def _api(self, **overrides):
        pr = {
            "number": 7,
            "state": "closed",
            "merged": False,
            "mergeable_state": "clean",
            "merge_commit_sha": "m" * 40,
            "head": {"sha": "a" * 40, "ref": "harness/issue-1"},
            "base": {"ref": "main"},
        }
        pr.update(overrides)
        api = mock.Mock()
        api.get_pull.return_value = pr
        return api

    def test_closed_unmerged_pr_is_not_reported_as_merged(self) -> None:
        from publish.pr import HeadSyncError

        api = self._api()
        with mock.patch("publish.merge.time.sleep"), \
             mock.patch("publish.pr.time.sleep"):
            with self.assertRaises(HeadSyncError) as ctx:
                merge_pr(api, "o/target", 7, "a" * 40, branch="harness/issue-1")
        self.assertEqual(ctx.exception.classification, "pr_closed")
        api.merge_pull.assert_not_called()

    def test_merge_405_on_closed_unmerged_does_not_claim_merged(self) -> None:
        from publish.merge import MergeError
        from scripts.common import GitHubError

        api = self._api()
        api.merge_pull.side_effect = GitHubError(
            405, "Pull Request is not mergeable", "url"
        )
        with mock.patch("publish.merge.time.sleep"), \
             mock.patch("publish.pr.time.sleep"):
            with self.assertRaises(MergeError) as ctx:
                merge_pr(api, "o/target", 7, "a" * 40, retries=1)
        self.assertFalse(getattr(ctx.exception, "status", None) == "merged")

    def test_closed_and_merged_true_still_returns_success(self) -> None:
        api = self._api(merged=True)
        with mock.patch("publish.merge.time.sleep"), \
             mock.patch("publish.pr.time.sleep"):
            result = merge_pr(api, "o/target", 7, "a" * 40, branch="harness/issue-1")
        self.assertTrue(result.get("merged"))
        self.assertTrue(result.get("already_merged"))
        self.assertEqual(result.get("sha"), "m" * 40)


class MarkedJsonBoundsTest(unittest.TestCase):
    def _body(self, marker: str, payload: str) -> str:
        return f"x\n\n{marker}\n```json\n{payload}\n```\n"

    def test_extract_marked_json_huge_int_returns_none(self) -> None:
        body = self._body(STATE_MARKER, '{"iteration": ' + "9" * 5000 + "}")
        self.assertIsNone(extract_marked_json(body, STATE_MARKER))
        self.assertIsNone(parse_state_comment(body))

    def test_extract_marked_json_deep_nesting_returns_none(self) -> None:
        # Сам парсер обязан падать RecursionError на этой глубине, иначе тест
        # вакуумный (None вернулся бы из-за isinstance(data, dict)).
        with self.assertRaises(RecursionError):
            json.loads(DEEP_NESTING)
        body = self._body(PROGRESS_MARKER, DEEP_NESTING)
        self.assertIsNone(extract_marked_json(body, PROGRESS_MARKER))

    def test_extract_marked_json_valid_still_parses(self) -> None:
        body = self._body(STATE_MARKER, json.dumps({"iteration": 2}))
        self.assertEqual(extract_marked_json(body, STATE_MARKER), {"iteration": 2})

    def test_load_target_bridge_huge_int_is_harness_error(self) -> None:
        bridge = lambda name: '{"alias": ' + "9" * 5000 + "}"  # noqa: E731
        with self.assertRaises(HarnessError):
            load_target("nosuch-audit7-target", bridge=bridge)

    def test_load_target_bridge_deep_nesting_is_harness_error(self) -> None:
        with self.assertRaises(RecursionError):
            json.loads(DEEP_NESTING)
        bridge = lambda name: DEEP_NESTING  # noqa: E731
        with self.assertRaises(HarnessError) as ctx:
            load_target("nosuch-audit7-target", bridge=bridge)
        self.assertNotIsInstance(ctx.exception, RecursionError)

    def test_github_invalid_json_huge_int_is_harness_error(self) -> None:
        from scripts.common import GitHub

        gh = GitHub(token="t0k")
        gh.api = "https://api.github.com"

        class Resp:
            status = 200
            headers = {}

            def read(self):
                return b'{"v": ' + b"9" * 5000 + b"}"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with mock.patch("scripts.common._HTTP_OPENER.open", return_value=Resp()):
            with self.assertRaises(HarnessError):
                gh.get("/x")

    def test_github_invalid_json_deep_nesting_is_harness_error(self) -> None:
        from scripts.common import GitHub

        with self.assertRaises(RecursionError):
            json.loads(DEEP_NESTING)
        gh = GitHub(token="t0k")
        gh.api = "https://api.github.com"

        class Resp:
            status = 200
            headers = {}

            def read(self):
                return DEEP_NESTING.encode()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with mock.patch("scripts.common._HTTP_OPENER.open", return_value=Resp()):
            with self.assertRaises(HarnessError):
                gh.get("/x")


class StateLoadJsonBoundsTest(unittest.TestCase):
    def test_huge_int_is_harness_error(self) -> None:
        with self.assertRaises(HarnessError):
            state_script.load_state('{"iteration": ' + "9" * 5000 + "}")

    def test_deep_nesting_is_harness_error(self) -> None:
        # Без RecursionError json.loads отдал бы list и load_state упал бы в
        # HarnessError("state must be a JSON object") — мимо нужной ветки.
        with self.assertRaises(RecursionError):
            json.loads(DEEP_NESTING)
        with self.assertRaises(HarnessError) as ctx:
            state_script.load_state(DEEP_NESTING)
        self.assertIn("not valid JSON", str(ctx.exception))

    def test_infinite_iteration_is_harness_error(self) -> None:
        # 1e999 парсится json.loads в float('inf'): int(inf) -> OverflowError
        # раньше вылетал трейсбеком мимо HarnessError.
        with self.assertRaises(HarnessError):
            state_script.load_state('{"iteration": 1e999}')


if __name__ == "__main__":
    unittest.main()
