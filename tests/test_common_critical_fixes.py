"""Регрессии критических фиксов scripts/common.py (ревью 2026-12-14).

Каждый тест соответствует одному пункту ревью: пагинация check-runs и
sub-issues, round-trip ``` в state/progress JSON, watermark-сортировка,
redirect мутаций, GraphQL labels/фолбэк, валидация target-манифеста,
редакция токенов и приватных ключей, upsert read-modify-write, ensure_label
422, safe='/' в branch_sha, безопасная распаковка артефакта, атомарный
write_json и разные мелочи (MAX_ITERATIONS, OverflowError, timeout, bool).
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
import urllib.request
import zipfile
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from scripts import common
from scripts.common import (
    PROGRESS_MARKER,
    STATE_MARKER,
    CrossHostRedirectHandler,
    GitHub,
    GitHubError,
    HarnessError,
    extract_marked_json,
    load_target,
    normalize_state,
    redact_secret_values,
    render_progress,
    run,
    state_comment,
    state_extra,
    upsert_progress,
    upsert_state,
    write_json,
)

BOT = "free-autonomy-harness-bot[bot]"


def marked(marker: str, payload: dict) -> str:
    return f"text\n\n{marker}\n```json\n{json.dumps(payload)}\n```\n"


def gh_error(status: int) -> GitHubError:
    return GitHubError(status, "boom", "https://api.github.com/x")


class CheckRunsPaginationTest(unittest.TestCase):
    def test_reads_all_pages_until_short_page(self) -> None:
        api = GitHub(token="t")
        page1 = [{"id": i, "conclusion": "success"} for i in range(100)]
        page2 = [{"id": 100, "conclusion": "failure"}]
        calls: list[str] = []

        def fake_get(path: str):
            calls.append(path)
            page = int(path.rsplit("page=", 1)[1])
            return {"total_count": 101, "check_runs": page1 if page == 1 else page2}

        with mock.patch.object(api, "get", side_effect=fake_get):
            runs = api.check_runs("o/r", "sha")
        self.assertEqual(len(runs), 101)
        self.assertEqual(runs[-1]["conclusion"], "failure")
        self.assertEqual(len(calls), 2)
        self.assertIn("per_page=100", calls[0])

    def test_stops_on_short_first_page(self) -> None:
        api = GitHub(token="t")
        with mock.patch.object(
            api, "get", return_value={"total_count": 1, "check_runs": [{"id": 1}]}
        ) as get:
            self.assertEqual(api.check_runs("o/r", "sha"), [{"id": 1}])
        self.assertEqual(get.call_count, 1)

    def test_404_is_empty(self) -> None:
        api = GitHub(token="t")
        with mock.patch.object(api, "get", side_effect=gh_error(404)):
            self.assertEqual(api.check_runs("o/r", "sha"), [])


class FencedJsonRoundTripTest(unittest.TestCase):
    def test_state_round_trip_with_fence_in_summary(self) -> None:
        state = {
            "iteration": 3,
            "summary": "код:\n```python\nprint(1)\n```\nготово",
            "plan": ["```"],
        }
        parsed = extract_marked_json(state_comment(state), STATE_MARKER)
        self.assertEqual(parsed["summary"], state["summary"])
        self.assertEqual(parsed["plan"], ["```"])

    def test_progress_round_trip_with_fence_in_detail(self) -> None:
        progress = {"agent": {"state": "done", "detail": "```\nA/B: ```json```\n```"}}
        parsed = extract_marked_json(render_progress(progress), PROGRESS_MARKER)
        self.assertEqual(parsed["agent"]["detail"], progress["agent"]["detail"])

    def test_legacy_unescaped_block_is_parsed_structurally(self) -> None:
        # Старый комментарий: ``` внутри JSON-строки не экранирован.
        body = STATE_MARKER + "\n```json\n" + json.dumps({"summary": "```"}) + "\n```\n"
        self.assertEqual(extract_marked_json(body, STATE_MARKER)["summary"], "```")

    def test_state_extra_survives_escaped_json(self) -> None:
        body = state_comment({"summary": "```"}) + "\n\n## Стоимость ```x```\n"
        self.assertIn("## Стоимость ```x```", state_extra(body))

    def test_state_extra_structural_end_for_legacy_unescaped_block(self) -> None:
        body = STATE_MARKER + "\n```json\n" + json.dumps({"summary": "```"}) + (
            "\n```\n\n## Стоимость прогона\n"
        )
        self.assertEqual(state_extra(body), "## Стоимость прогона")

    def test_malformed_json_returns_none(self) -> None:
        body = STATE_MARKER + "\n```json\n{not json}\n```\n"
        self.assertIsNone(extract_marked_json(body, STATE_MARKER))


class ListSubIssuesPaginationTest(unittest.TestCase):
    def test_reads_all_pages(self) -> None:
        api = GitHub(token="t")
        page1 = [{"number": i} for i in range(100)]
        page2 = [{"number": 100}]
        calls: list[str] = []

        def fake_get(path: str):
            calls.append(path)
            page = int(path.rsplit("page=", 1)[1])
            return page1 if page == 1 else page2

        with mock.patch.object(api, "get", side_effect=fake_get):
            children = api.list_sub_issues("o/r", 5)
        self.assertEqual(len(children), 101)
        self.assertEqual(len(calls), 2)
        self.assertIn("per_page=100", calls[0])

    def test_single_short_page(self) -> None:
        api = GitHub(token="t")
        with mock.patch.object(api, "get", return_value=[{"number": 1}]) as get:
            self.assertEqual(api.list_sub_issues("o/r", 5), [{"number": 1}])
        self.assertEqual(get.call_count, 1)


class RepoCommentsWatermarkSortTest(unittest.TestCase):
    def test_stop_at_id_requires_created_desc(self) -> None:
        api = GitHub(token="t")
        with mock.patch.object(api, "get") as get:
            with self.assertRaises(HarnessError):
                api.repo_issue_comments("o/r", sort="updated", stop_at_id=10)
            with self.assertRaises(HarnessError):
                api.repo_issue_comments("o/r", direction="asc", stop_at_id=10)
        get.assert_not_called()

    def test_without_watermark_custom_sort_allowed(self) -> None:
        api = GitHub(token="t")
        with mock.patch.object(api, "get", return_value=[]):
            api.repo_issue_comments("o/r", sort="updated", direction="asc")


class MutationRedirectTest(unittest.TestCase):
    def _request(self, method: str, data: bytes | None = None) -> urllib.request.Request:
        return urllib.request.Request(
            "https://api.github.com/repos/o/old/issues/1",
            data=data,
            headers={"Authorization": "Bearer t0k", "Content-Type": "application/json"},
            method=method,
        )

    def test_post_301_keeps_method_and_body_same_host(self) -> None:
        handler = CrossHostRedirectHandler()
        req = self._request("POST", b'{"a": 1}')
        new = handler.redirect_request(
            req, None, 301, "Moved", {}, "https://api.github.com/repos/o/new/issues/1"
        )
        self.assertIsNotNone(new)
        self.assertEqual(new.get_method(), "POST")
        self.assertEqual(new.data, b'{"a": 1}')
        self.assertEqual(new.headers.get("Authorization"), "Bearer t0k")

    def test_post_301_cross_host_drops_authorization(self) -> None:
        handler = CrossHostRedirectHandler()
        req = self._request("POST", b'{"a": 1}')
        new = handler.redirect_request(
            req, None, 301, "Moved", {}, "https://elsewhere.example/repos/o/new/issues/1"
        )
        self.assertIsNotNone(new)
        self.assertEqual(new.get_method(), "POST")
        self.assertEqual(new.data, b'{"a": 1}')
        self.assertNotIn("Authorization", new.headers)
        self.assertNotIn("authorization", new.headers)

    def test_put_307_keeps_method_and_body(self) -> None:
        handler = CrossHostRedirectHandler()
        req = self._request("PUT", b'{"merge": true}')
        new = handler.redirect_request(
            req, None, 307, "Temporary", {}, "https://api.github.com/repos/o/new/pulls/1/merge"
        )
        self.assertIsNotNone(new)
        self.assertEqual(new.get_method(), "PUT")
        self.assertEqual(new.data, b'{"merge": true}')


class ListIssuesGraphQLTest(unittest.TestCase):
    def test_labels_passed_to_graphql_as_list(self) -> None:
        api = GitHub(token="t")
        captured: dict = {}

        def fake_graphql(query, variables=None):  # noqa: ANN001, ANN202
            captured.update(variables or {})
            return {"repository": {"issues": {"nodes": []}}}

        with mock.patch.object(api, "get", return_value=[]), mock.patch.object(
            api, "graphql", side_effect=fake_graphql
        ):
            api.list_issues("o/r", labels="a,b")
        self.assertEqual(captured["labels"], ["a", "b"])

    def test_no_graphql_fallback_when_rest_is_full(self) -> None:
        api = GitHub(token="t")
        full_page = [{"number": i, "created_at": f"2026-01-01T00:00:{i:02d}Z"} for i in range(100)]
        with mock.patch.object(api, "get", return_value=full_page), mock.patch.object(
            api, "graphql"
        ) as graphql:
            issues = api.list_issues("o/r", limit=100)
        self.assertEqual(len(issues), 100)
        graphql.assert_not_called()


class LoadTargetValidationTest(unittest.TestCase):
    def _bridge(self, data: dict):
        raw = json.dumps(data)
        return lambda name: raw

    def test_verify_null_is_harness_error(self) -> None:
        with self.assertRaises(HarnessError):
            load_target("tst", bridge=self._bridge({"repo": "o/r", "branch": "main", "verify": None}))

    def test_kernel_paths_wrong_type_is_harness_error(self) -> None:
        with self.assertRaises(HarnessError):
            load_target(
                "tst",
                bridge=self._bridge({"repo": "o/r", "branch": "main", "kernel_paths": "scripts/"}),
            )
        with self.assertRaises(HarnessError):
            load_target(
                "tst",
                bridge=self._bridge({"repo": "o/r", "branch": "main", "kernel_paths": [""]}),
            )

    def test_profiles_null_is_harness_error(self) -> None:
        with self.assertRaises(HarnessError):
            load_target("tst", bridge=self._bridge({"repo": "o/r", "branch": "main", "profiles": None}))

    def test_alias_mismatch_is_harness_error(self) -> None:
        with self.assertRaises(HarnessError):
            load_target(
                "tst", bridge=self._bridge({"alias": "other", "repo": "o/r", "branch": "main"})
            )

    def test_repo_and_branch_must_be_strings(self) -> None:
        with self.assertRaises(HarnessError):
            load_target("tst", bridge=self._bridge({"repo": 123, "branch": "main"}))
        with self.assertRaises(HarnessError):
            load_target("tst", bridge=self._bridge({"repo": "o/r", "branch": ["main"]}))

    def test_profile_and_mode_are_canonical(self) -> None:
        data = load_target(
            "tst",
            bridge=self._bridge(
                {"repo": "o/r", "branch": "main", "profile": "node-vite", "mode": "node-vite"}
            ),
        )
        self.assertEqual(data["profile"], "node-app")
        self.assertEqual(data["mode"], "app")

    def test_unknown_key_warns(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            load_target(
                "tst",
                bridge=self._bridge({"repo": "o/r", "branch": "main", "require_native_c": True}),
            )
        self.assertIn("unknown manifest keys", stderr.getvalue())
        self.assertIn("require_native_c", stderr.getvalue())


class RedactionTest(unittest.TestCase):
    def test_github_token_prefixes_redacted(self) -> None:
        for prefix in ("ghs_", "gho_", "ghu_", "ghr_", "ghp_"):
            token = prefix + "a" * 30
            self.assertEqual(redact_secret_values(f"x {token} y"), "x *** y", prefix)

    def test_full_private_key_block_redacted(self) -> None:
        text = (
            "before\n-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n"
            "-----END RSA PRIVATE KEY-----\nafter"
        )
        redacted = redact_secret_values(text)
        self.assertNotIn("MIIEowIBAAKCAQEA", redacted)
        self.assertNotIn("BEGIN RSA PRIVATE KEY", redacted)
        self.assertIn("before", redacted)
        self.assertIn("after", redacted)

    def test_run_check_redacts_output_tails(self) -> None:
        token = "ghs_" + "b" * 30
        with self.assertRaises(HarnessError) as ctx:
            run(
                [
                    sys.executable,
                    "-c",
                    f"import sys; print({token!r}); print({token!r}, file=sys.stderr); sys.exit(3)",
                ],
                check=True,
            )
        message = str(ctx.exception)
        self.assertNotIn(token, message)
        self.assertIn("***", message)


class UpsertStateMergeTest(unittest.TestCase):
    def test_merge_with_fresh_comment_before_patch(self) -> None:
        api = mock.Mock()
        stale = {
            "id": 9,
            "user": {"login": BOT},
            "body": marked(STATE_MARKER, {"iteration": 1, "cost": "old"}),
        }
        fresh = {
            "id": 9,
            "user": {"login": BOT},
            "body": marked(STATE_MARKER, {"iteration": 1, "cost": "new", "notify": "tail"}),
        }
        api.issue_comments.side_effect = [[stale], [fresh]]
        action = upsert_state(api, "o/r", 5, {"iteration": 2}, bot_login=BOT)
        self.assertEqual(action, "updated")
        body = api.update_comment.call_args.args[2]
        parsed = extract_marked_json(body, STATE_MARKER)
        self.assertEqual(parsed["iteration"], 2)
        # Поля, дописанные другим writer'ом между GET и PATCH, не потеряны.
        self.assertEqual(parsed["cost"], "new")
        self.assertEqual(parsed["notify"], "tail")

    def test_inconsistent_fresh_read_does_not_duplicate_comment(self) -> None:
        api = mock.Mock()
        comment = {"id": 9, "user": {"login": BOT}, "body": marked(STATE_MARKER, {"a": 1})}
        # Второе чтение ничего не увидело (eventual consistency): правим первый
        # найденный комментарий, а не создаём дубль.
        api.issue_comments.side_effect = [[comment], []]
        action = upsert_state(api, "o/r", 5, {"a": 2}, bot_login=BOT)
        self.assertEqual(action, "updated")
        api.update_comment.assert_called_once()
        self.assertEqual(api.update_comment.call_args.args[1], 9)
        api.comment.assert_not_called()

    def test_post_fallback_only_on_404_410(self) -> None:
        api = mock.Mock()
        comment = {"id": 9, "user": {"login": BOT}, "body": marked(STATE_MARKER, {"a": 1})}
        api.issue_comments.return_value = [comment]
        api.update_comment.side_effect = gh_error(403)
        with self.assertRaises(GitHubError):
            upsert_state(api, "o/r", 5, {"a": 2}, bot_login=BOT)
        api.comment.assert_not_called()

        api = mock.Mock()
        api.issue_comments.return_value = [comment]
        api.update_comment.side_effect = gh_error(410)
        action = upsert_state(api, "o/r", 5, {"a": 2}, bot_login=BOT)
        self.assertEqual(action, "created")
        api.comment.assert_called_once()

    def test_conflict_retries_then_succeeds(self) -> None:
        api = mock.Mock()
        comment = {"id": 9, "user": {"login": BOT}, "body": marked(STATE_MARKER, {"a": 1})}
        api.issue_comments.return_value = [comment]
        api.update_comment.side_effect = [gh_error(409), {"id": 9}]
        action = upsert_state(api, "o/r", 5, {"a": 2}, bot_login=BOT)
        self.assertEqual(action, "updated")
        self.assertEqual(api.update_comment.call_count, 2)

    def test_progress_merge_keeps_fresh_stage(self) -> None:
        api = mock.Mock()
        stale = {
            "id": 3,
            "user": {"login": BOT},
            "body": marked(PROGRESS_MARKER, {"queued": {"state": "done"}}),
        }
        fresh = {
            "id": 3,
            "user": {"login": BOT},
            "body": marked(PROGRESS_MARKER, {"queued": {"state": "done"}, "verify": {"state": "done"}}),
        }
        api.issue_comments.side_effect = [[stale], [fresh]]
        with mock.patch.dict(os.environ, {"HARNESS_BOT_LOGIN": BOT}, clear=False):
            upsert_progress(api, "o/r", 5, agent={"state": "running"})
        body = api.update_comment.call_args.args[2]
        parsed = extract_marked_json(body, PROGRESS_MARKER)
        self.assertEqual(parsed["agent"]["state"], "running")
        self.assertEqual(parsed["verify"]["state"], "done")


class EnsureLabel422Test(unittest.TestCase):
    def test_422_then_missing_label_raises(self) -> None:
        api = GitHub(token="t")
        with mock.patch.object(api, "get", side_effect=[gh_error(404), gh_error(404)]), \
             mock.patch.object(api, "post", side_effect=gh_error(422)):
            with self.assertRaises(HarnessError):
                api.ensure_label("o/r", "harness:task")

    def test_422_then_label_exists_is_ok(self) -> None:
        api = GitHub(token="t")
        with mock.patch.object(api, "get", side_effect=[gh_error(404), {"name": "x"}]), \
             mock.patch.object(api, "post", side_effect=gh_error(422)):
            api.ensure_label("o/r", "harness:task")
        self.assertIn(("o/r", "harness:task"), api._labels_checked)


class BranchShaSlashTest(unittest.TestCase):
    def test_ref_endpoint_keeps_slash(self) -> None:
        api = GitHub(token="t")
        with mock.patch.object(api, "get", return_value={"object": {"sha": "abc"}}) as get:
            self.assertEqual(api.branch_sha("o/r", "feature/x"), "abc")
        self.assertEqual(get.call_args.args[0], "/repos/o/r/git/ref/heads/feature/x")

    def test_fallback_endpoint_keeps_slash(self) -> None:
        api = GitHub(token="t")
        with mock.patch.object(
            api, "get", side_effect=[gh_error(404), {"commit": {"sha": "def"}}]
        ) as get:
            self.assertEqual(api.branch_sha("o/r", "harness/task"), "def")
        self.assertEqual(get.call_args.args[0], "/repos/o/r/branches/harness/task")


class DownloadArtifactNamedTest(unittest.TestCase):
    def _api(self, entries: dict[str, str]):
        api = GitHub(token="t")

        def fake_download(repo, artifact_id, dest):  # noqa: ANN001, ANN202
            with zipfile.ZipFile(dest, "w") as zf:
                for name, data in entries.items():
                    zf.writestr(name, data)
            return dest

        return api, fake_download

    def test_extracts_and_removes_zip(self) -> None:
        api, fake_download = self._api({"out/report.json": '{"ok": true}', "readme.md": "hi"})
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "dest"
            with mock.patch.object(api, "find_artifact", return_value={"id": 1}), \
                 mock.patch.object(api, "download_artifact", side_effect=fake_download):
                result = api.download_artifact_named("o/r", 7, "artifact", dest)
            self.assertEqual(result, dest)
            self.assertEqual(
                (dest / "out" / "report.json").read_text(encoding="utf-8"), '{"ok": true}'
            )
            self.assertEqual((dest / "readme.md").read_text(encoding="utf-8"), "hi")
            leftover = list(Path(tempfile.gettempdir()).glob("harness-artifact-*.zip"))
            self.assertEqual(leftover, [])

    def test_zip_slip_is_rejected(self) -> None:
        api, fake_download = self._api({"../evil.txt": "pwn"})
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "dest"
            with mock.patch.object(api, "find_artifact", return_value={"id": 1}), \
                 mock.patch.object(api, "download_artifact", side_effect=fake_download):
                with self.assertRaises(HarnessError):
                    api.download_artifact_named("o/r", 7, "artifact", dest)
            self.assertFalse((Path(tmp) / "evil.txt").exists())


class MiscFixesTest(unittest.TestCase):
    def test_write_json_is_atomic_and_leaves_no_temp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "data.json"
            write_json(path, {"a": 1})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"a": 1})
            self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_max_iterations_is_lazy_and_tolerates_invalid_env(self) -> None:
        with mock.patch.dict(os.environ, {"HARNESS_MAX_CONTINUES_PER_ISSUE": "abc"}):
            self.assertEqual(common.max_iterations(), 30)
            self.assertEqual(getattr(common, "MAX_ITERATIONS"), 30)
        with mock.patch.dict(os.environ, {"HARNESS_MAX_CONTINUES_PER_ISSUE": "7"}):
            self.assertEqual(getattr(common, "MAX_ITERATIONS"), 7)

    def test_normalize_state_overflows_are_tolerated(self) -> None:
        state, _ = normalize_state({"iteration": float("inf")})
        self.assertNotIn("iteration", state)
        state, _ = normalize_state({"iteration": float("nan")})
        self.assertNotIn("iteration", state)

    def test_run_timeout_is_harness_error(self) -> None:
        with self.assertRaises(HarnessError) as ctx:
            run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.3)
        self.assertIn("timed out", str(ctx.exception))

    def test_dispatch_workflow_bool_inputs_are_lowercase(self) -> None:
        api = GitHub(token="t")
        with mock.patch.object(api, "post") as post:
            api.dispatch_workflow(
                "o/r", "wf.yml", "main", {"flag": True, "off": False, "n": 3}
            )
        payload = post.call_args.args[1]
        self.assertEqual(payload["inputs"], {"flag": "true", "off": "false", "n": "3"})


if __name__ == "__main__":
    unittest.main()
