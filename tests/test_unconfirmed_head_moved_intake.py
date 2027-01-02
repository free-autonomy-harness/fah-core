"""Тесты исправлений по разбору live-инцидента unconfirmed-issue:

1. Self-check при сдвинутом head (scripts/unconfirmed_wiring.py): здоровье
   пере-оценивается на ЖИВОМ head по тем же правилам доверия, что и на
   exact-head пути:
     * живой head полностью здоров -> reproduced=False (drop-eligible,
       evidence «head moved ... live head healthy», pr_merge_state отсутствует);
     * живой head демонстрируемо падает (mergeable=false / failure state /
       required status failure|error / meta-review completed non-success) ->
       reproduced=True с указанием сбоя живого head;
     * неполно/pending/API-ошибка/недоверенные данные -> reproduced=None (keep);
     * equal-head путь байт-в-байт прежний (healthy -> False, failing -> True).
2. Intake guard (scripts/dispatch.py, scripts/intake_untriaged.py): issue с
   лейблом unconfirmed без confirmed не запускает агента до вердикта ревьюера:
     * intake не выдаёт harness:task/backlog;
     * dispatch defer'ит без мутаций лейблов/комментариев, infra-target
       маршрутизируется как раньше;
     * после confirm (confirmed+harness:task, unconfirmed снят) обычный
       labeled-путь снова диспатчит агента;
     * обычные задачи не затронуты.
"""
from __future__ import annotations

import io
import os
import sys
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import dispatch, unconfirmed_wiring as uw  # noqa: E402
from scripts import unconfirmed_triage as ut  # noqa: E402
from scripts.common import GitHubError  # noqa: E402
from scripts.intake_untriaged import intake_untriaged_issues  # noqa: E402
from scripts.unconfirmed_issue import build_marker  # noqa: E402

CORE = "free-autonomy-harness/fah-core"
PR_REPO = "free-autonomy-harness/fah-core"
MANAGE = "free-autonomy-harness/fah-manage-settings"
HEAD = "a" * 40
OTHER_HEAD = "b" * 40
BOT_CREATOR = "free-autonomy-harness-bot[bot]"
REVIEWER_APP_ID = "5919944"
VERIFY_REPO = "free-autonomy-harness/fah-verify"


# --------------------------------------------------------------------------
# Wiring self-check: head moved -> переоценка живого head
# --------------------------------------------------------------------------
class WiringFakeAPI:
    """Фейк GitHub-клиента для self_check (как в test_unconfirmed_wiring)."""

    def __init__(
        self,
        *,
        pulls: dict[str, dict | Exception] | None = None,
        statuses: dict[str, list | Exception] | None = None,
        check_runs: dict[str, list | Exception] | None = None,
    ) -> None:
        self.pulls = pulls or {}
        self.statuses = statuses or {}
        self.check_runs = check_runs or {}
        self.get_paths: list[str] = []
        self.token = "fake-token-value-123"

    def get(self, path: str, **kwargs):
        self.get_paths.append(path)
        if "/pulls/" in path:
            key = path.split("/pulls/", 1)[1]
            value = self.pulls.get(key)
            if isinstance(value, Exception):
                raise value
            if value is None:
                raise GitHubError(404, "Not Found", path)
            return value
        if "/statuses" in path:
            sha = path.split("/commits/", 1)[1].split("/statuses", 1)[0]
            value = self.statuses.get(sha, [])
            if isinstance(value, Exception):
                raise value
            return value
        if "/check-runs" in path:
            sha = path.split("/commits/", 1)[1].split("/check-runs", 1)[0]
            value = self.check_runs.get(sha, [])
            if isinstance(value, Exception):
                raise value
            return {"total_count": len(value), "check_runs": list(value)}
        raise AssertionError(f"unexpected GET {path}")


def healthy_pull(sha: str = HEAD, **extra) -> dict:
    data = {
        "number": 42,
        "state": "open",
        "merged": False,
        "merged_at": None,
        "mergeable": True,
        "mergeable_state": "clean",
        "head": {"sha": sha, "ref": "feat/x"},
    }
    data.update(extra)
    return data


def bot_status(ident: int, context: str, state: str) -> dict:
    return {
        "id": ident,
        "context": context,
        "state": state,
        "creator": {"login": BOT_CREATOR},
    }


def ok_statuses() -> list[dict]:
    return [
        bot_status(2, "external/verify", "success"),
        bot_status(1, "harness/verify", "success"),
    ]


def ok_review(sha: str = HEAD, **extra) -> list[dict]:
    run = {
        "id": 100,
        "name": "meta-review",
        "head_sha": sha,
        "status": "completed",
        "conclusion": "success",
        "app": {"id": int(REVIEWER_APP_ID), "slug": "free-autonomy-harness-bot"},
        "details_url": f"https://github.com/{VERIFY_REPO}/actions/runs/123456",
        "output": {"title": "meta-review: approve", "summary": "Verdict: approve"},
    }
    run.update(extra)
    return [run]


def wiring_config(**overrides) -> uw.UnconfirmedConfig:
    base = {
        "has_merge_access": True,
        "redispatch_target": MANAGE,
        "redispatch_event": "producer-complete",
        "max_issues": 20,
        "evidence_limit": 500,
        "status_creators": (BOT_CREATOR,),
        "reviewer_app_ids": (REVIEWER_APP_ID,),
        "review_repo": VERIFY_REPO,
    }
    base.update(overrides)
    return uw.UnconfirmedConfig(**base)


def marker(error_class: str = "infra") -> uw.Marker:
    return uw.parse_marker(build_marker(f"{PR_REPO}#42", HEAD, error_class))


class SelfCheckHeadMovedTest(unittest.TestCase):
    def check(self, api: WiringFakeAPI, cfg: uw.UnconfirmedConfig | None = None):
        return uw.self_check(api, cfg or wiring_config(), marker())

    def test_head_moved_live_head_healthy_is_not_reproduced(self) -> None:
        api = WiringFakeAPI(
            pulls={"42": healthy_pull(sha=OTHER_HEAD)},
            statuses={OTHER_HEAD: ok_statuses()},
            check_runs={OTHER_HEAD: ok_review(OTHER_HEAD)},
        )
        verify = self.check(api)
        self.assertIs(verify["reproduced"], False)
        self.assertIs(verify["has_merge_access"], True)
        self.assertIn("head moved", verify["evidence"])
        self.assertIn("live head healthy", verify["evidence"])
        self.assertIn(OTHER_HEAD[:12], verify["evidence"])
        # Для открытого PR pr_merge_state отсутствует (merged-семантика не
        # добавляется).
        self.assertNotIn("pr_merge_state", verify)
        # Статусы и check-runs читаются именно по живому head.
        joined = " ".join(api.get_paths)
        self.assertIn(f"/commits/{OTHER_HEAD}/statuses", joined)
        self.assertIn(f"/commits/{OTHER_HEAD}/check-runs", joined)
        self.assertNotIn(f"/commits/{HEAD}/statuses", joined)
        self.assertNotIn(f"/commits/{HEAD}/check-runs", joined)

    def test_head_moved_live_mergeable_false_is_reproduced(self) -> None:
        pr = healthy_pull(sha=OTHER_HEAD, mergeable=False, mergeable_state="dirty")
        api = WiringFakeAPI(pulls={"42": pr})
        verify = self.check(api)
        self.assertIs(verify["reproduced"], True)
        self.assertIn("head moved", verify["evidence"])
        self.assertIn("live head failing", verify["evidence"])
        self.assertIn("unmergeable", verify["evidence"])
        # Fail по mergeable не требует чтения статусов.
        self.assertFalse(any("/statuses" in path for path in api.get_paths))

    def test_head_moved_live_failure_mergeable_state_is_reproduced(self) -> None:
        pr = healthy_pull(
            sha=OTHER_HEAD, mergeable=True, mergeable_state="unstable"
        )
        api = WiringFakeAPI(pulls={"42": pr})
        verify = self.check(api)
        self.assertIs(verify["reproduced"], True)
        self.assertIn("live head failing", verify["evidence"])
        self.assertIn("mergeable_state=unstable", verify["evidence"])

    def test_head_moved_live_status_failure_is_reproduced(self) -> None:
        statuses = [
            bot_status(2, "external/verify", "failure"),
            bot_status(1, "harness/verify", "success"),
        ]
        api = WiringFakeAPI(
            pulls={"42": healthy_pull(sha=OTHER_HEAD)},
            statuses={OTHER_HEAD: statuses},
            check_runs={OTHER_HEAD: ok_review(OTHER_HEAD)},
        )
        verify = self.check(api)
        self.assertIs(verify["reproduced"], True)
        self.assertIn("head moved", verify["evidence"])
        self.assertIn("live head failing", verify["evidence"])
        self.assertIn("external/verify=failure", verify["evidence"])

    def test_head_moved_live_meta_review_reject_is_reproduced(self) -> None:
        review = ok_review(
            OTHER_HEAD,
            conclusion="failure",
            output={"title": "meta-review: reject", "summary": "Verdict: reject"},
        )
        api = WiringFakeAPI(
            pulls={"42": healthy_pull(sha=OTHER_HEAD)},
            statuses={OTHER_HEAD: ok_statuses()},
            check_runs={OTHER_HEAD: review},
        )
        verify = self.check(api)
        self.assertIs(verify["reproduced"], True)
        self.assertIn("head moved", verify["evidence"])
        self.assertIn("live head failing", verify["evidence"])
        self.assertIn("meta-review conclusion=failure", verify["evidence"])

    def test_head_moved_live_pending_status_is_keep(self) -> None:
        statuses = [
            bot_status(2, "external/verify", "pending"),
            bot_status(1, "harness/verify", "success"),
        ]
        api = WiringFakeAPI(
            pulls={"42": healthy_pull(sha=OTHER_HEAD)},
            statuses={OTHER_HEAD: statuses},
            check_runs={OTHER_HEAD: ok_review(OTHER_HEAD)},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertIn("head moved", verify["evidence"])
        self.assertIn("incomplete", verify["evidence"])

    def test_head_moved_live_missing_status_is_keep(self) -> None:
        api = WiringFakeAPI(
            pulls={"42": healthy_pull(sha=OTHER_HEAD)},
            statuses={OTHER_HEAD: [bot_status(1, "harness/verify", "success")]},
            check_runs={OTHER_HEAD: ok_review(OTHER_HEAD)},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertIn("missing", verify["evidence"])

    def test_head_moved_live_missing_meta_review_is_keep(self) -> None:
        api = WiringFakeAPI(
            pulls={"42": healthy_pull(sha=OTHER_HEAD)},
            statuses={OTHER_HEAD: ok_statuses()},
            check_runs={OTHER_HEAD: []},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertIn("meta-review", verify["evidence"])

    def test_head_moved_live_pending_meta_review_is_keep(self) -> None:
        review = ok_review(OTHER_HEAD, status="in_progress", conclusion=None)
        api = WiringFakeAPI(
            pulls={"42": healthy_pull(sha=OTHER_HEAD)},
            statuses={OTHER_HEAD: ok_statuses()},
            check_runs={OTHER_HEAD: review},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])

    def test_head_moved_live_unknown_mergeable_is_keep(self) -> None:
        pr = healthy_pull(sha=OTHER_HEAD, mergeable=None, mergeable_state="unknown")
        api = WiringFakeAPI(pulls={"42": pr})
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertIn("incomplete", verify["evidence"])

    def test_head_moved_live_untrusted_status_is_keep(self) -> None:
        statuses = [
            {
                "id": 2,
                "context": "external/verify",
                "state": "success",
                "creator": {"login": "attacker"},
            },
            bot_status(1, "harness/verify", "success"),
        ]
        api = WiringFakeAPI(
            pulls={"42": healthy_pull(sha=OTHER_HEAD)},
            statuses={OTHER_HEAD: statuses},
            check_runs={OTHER_HEAD: ok_review(OTHER_HEAD)},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertIn("untrusted", verify["evidence"])

    def test_head_moved_live_untrusted_meta_review_is_keep(self) -> None:
        # meta-review на старом (marker) head не должен засчитываться живому.
        api = WiringFakeAPI(
            pulls={"42": healthy_pull(sha=OTHER_HEAD)},
            statuses={OTHER_HEAD: ok_statuses()},
            check_runs={OTHER_HEAD: ok_review(HEAD)},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertIn("untrusted", verify["evidence"])

    def test_head_moved_forged_live_reject_is_keep_not_confirm(self) -> None:
        review = ok_review(OTHER_HEAD, conclusion="failure")
        review[0].pop("app")
        api = WiringFakeAPI(
            pulls={"42": healthy_pull(sha=OTHER_HEAD)},
            statuses={OTHER_HEAD: ok_statuses()},
            check_runs={OTHER_HEAD: review},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])

    def test_head_moved_live_statuses_api_error_is_keep(self) -> None:
        api = WiringFakeAPI(
            pulls={"42": healthy_pull(sha=OTHER_HEAD)},
            statuses={OTHER_HEAD: GitHubError(500, "boom", "url")},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertIn("incomplete", verify["evidence"])

    def test_head_moved_live_check_runs_api_error_is_keep(self) -> None:
        api = WiringFakeAPI(
            pulls={"42": healthy_pull(sha=OTHER_HEAD)},
            statuses={OTHER_HEAD: ok_statuses()},
            check_runs={OTHER_HEAD: GitHubError(503, "down", "url")},
        )
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertIn("incomplete", verify["evidence"])

    def test_head_moved_missing_live_head_is_keep(self) -> None:
        pr = healthy_pull(sha=OTHER_HEAD)
        pr["head"] = {}
        api = WiringFakeAPI(pulls={"42": pr})
        verify = self.check(api)
        self.assertIsNone(verify["reproduced"])
        self.assertIn("head moved", verify["evidence"])

    def test_equal_head_healthy_is_not_reproduced(self) -> None:
        api = WiringFakeAPI(
            pulls={"42": healthy_pull(sha=HEAD)},
            statuses={HEAD: ok_statuses()},
            check_runs={HEAD: ok_review(HEAD)},
        )
        verify = self.check(api)
        self.assertIs(verify["reproduced"], False)
        self.assertEqual(
            verify["evidence"],
            f"PR {PR_REPO}#42 @ {HEAD[:12]} healthy: open, head matches, "
            "mergeable_state=clean, statuses[harness/verify,external/verify]=success, "
            "meta-review=success",
        )
        self.assertIn(f"/commits/{HEAD}/statuses", " ".join(api.get_paths))

    def test_equal_head_failing_is_reproduced(self) -> None:
        statuses = [
            bot_status(2, "external/verify", "failure"),
            bot_status(1, "harness/verify", "success"),
        ]
        api = WiringFakeAPI(
            pulls={"42": healthy_pull(sha=HEAD)},
            statuses={HEAD: statuses},
            check_runs={HEAD: ok_review(HEAD)},
        )
        verify = self.check(api)
        self.assertIs(verify["reproduced"], True)
        self.assertIn("external/verify=failure", verify["evidence"])
        self.assertNotIn("head moved", verify["evidence"])

    def test_equal_head_failing_live_does_not_leak_live_wording(self) -> None:
        api = WiringFakeAPI(
            pulls={"42": healthy_pull(sha=HEAD, mergeable=False, mergeable_state="dirty")},
        )
        verify = self.check(api)
        self.assertIs(verify["reproduced"], True)
        self.assertEqual(
            verify["evidence"],
            f"unmergeable {PR_REPO}#42 @ {HEAD[:12]}: mergeable=false "
            "mergeable_state=dirty",
        )


# --------------------------------------------------------------------------
# Intake guard: unconfirmed без confirmed не запускает агента
# --------------------------------------------------------------------------
def make_dispatch_issue(
    number: int,
    labels: list[str],
    *,
    title: str = "",
    body: str = "",
    association: str = "OWNER",
) -> dict:
    return {
        "number": number,
        "id": 5000 + number,
        "title": title or f"задача {number}",
        "body": body,
        "state": "open",
        "created_at": f"2026-12-{number:02d}T09:00:00Z",
        "updated_at": "2026-12-09T09:00:00Z",
        "author_association": association,
        "user": {"login": "alice"},
        "labels": [{"name": name} for name in labels],
    }


class DispatchFakeAPI:
    """Двойник GitHub-клиента для dispatch.main() (как в infra-target тестах)."""

    def __init__(self, issues: list[dict]) -> None:
        self.issues: dict[int, dict] = {}
        for item in issues:
            normalized = dict(item)
            normalized["labels"] = [
                str(label.get("name") if isinstance(label, dict) else label)
                for label in item.get("labels", [])
            ]
            self.issues[int(item["number"])] = normalized
        self.variables: dict[str, str] = {}
        self.comments: dict[int, list[dict]] = {}
        self.calls: list[tuple] = []
        self.dispatch_calls: list[tuple] = []
        self._next_comment_id = 1000

    def _payload(self, number: int) -> dict:
        issue = self.issues[number]
        return {
            "number": number,
            "id": issue["id"],
            "title": issue["title"],
            "body": issue["body"],
            "state": issue.get("state", "open"),
            "created_at": issue["created_at"],
            "updated_at": issue["updated_at"],
            "author_association": issue["author_association"],
            "user": issue["user"],
            "labels": [{"name": name} for name in issue["labels"]],
        }

    def labels_of(self, number: int) -> list[str]:
        return list(self.issues[int(number)]["labels"])

    def set_labels(self, number: int, labels: list[str]) -> None:
        self.issues[int(number)]["labels"] = list(labels)

    def ensure_label(self, repo, name, color="", description="") -> None:
        self.calls.append(("ensure_label", repo, name))

    def get_variable(self, repo, name):
        self.calls.append(("get_variable", repo, name))
        return self.variables.get(name)

    def set_variable(self, repo, name, value) -> None:
        self.calls.append(("set_variable", repo, name))
        self.variables[name] = value

    def delete_variable(self, repo, name) -> None:
        self.calls.append(("delete_variable", repo, name))
        self.variables.pop(name, None)

    def list_issues(self, repo, *, labels=None, state="open", **kwargs):
        self.calls.append(("list_issues", repo, labels, state))
        wanted: list[str] = []
        if labels:
            if isinstance(labels, str):
                wanted = [x.strip() for x in labels.split(",") if x.strip()]
            else:
                wanted = [str(x) for x in labels]
        wanted_states = {
            "open": {"open"},
            "closed": {"closed"},
            "all": {"open", "closed"},
        }.get(state, {"open"})
        result = []
        for number in sorted(self.issues):
            issue = self.issues[number]
            if issue.get("state", "open") not in wanted_states:
                continue
            have = set(issue["labels"])
            if all(label in have for label in wanted):
                result.append(self._payload(number))
        return result

    def get_issue(self, repo, number):
        self.calls.append(("get_issue", repo, number))
        return self._payload(int(number))

    def issue_comments(self, repo, number):
        self.calls.append(("issue_comments", repo, number))
        return list(self.comments.get(int(number), []))

    def repo_issue_comments(self, repo, *, stop_at_id=None, **kwargs):
        self.calls.append(("repo_issue_comments", repo))
        return []

    def comment(self, repo, number, body):
        self.calls.append(("comment", repo, int(number)))
        self._next_comment_id += 1
        item = {
            "id": self._next_comment_id,
            "user": {"login": BOT_CREATOR},
            "body": str(body),
        }
        self.comments.setdefault(int(number), []).append(item)
        return item

    def update_comment(self, repo, comment_id, body):
        self.calls.append(("update_comment", repo, int(comment_id)))
        return {}

    def delete_comment(self, repo, comment_id):
        self.calls.append(("delete_comment", repo, int(comment_id)))

    def add_labels(self, repo, number, names):
        names = [str(name) for name in names]
        self.calls.append(("add_labels", repo, int(number), tuple(names)))
        issue = self.issues[int(number)]
        for name in names:
            if name not in issue["labels"]:
                issue["labels"].append(name)
        return [{"name": name} for name in names]

    def remove_label(self, repo, number, name):
        self.calls.append(("remove_label", repo, int(number), str(name)))
        issue = self.issues[int(number)]
        issue["labels"] = [x for x in issue["labels"] if x != str(name)]

    def default_branch(self, repo):
        self.calls.append(("default_branch", repo))
        return "main"

    def branch_sha(self, repo, branch):
        self.calls.append(("branch_sha", repo, branch))
        if branch == "main":
            return "a" * 40
        raise GitHubError(404, "Not Found", f"/repos/{repo}/git/ref/{branch}")

    def get_repo(self, repo):
        self.calls.append(("get_repo", repo))
        return {"default_branch": "main"}

    def list_sub_issues(self, repo, number):
        self.calls.append(("list_sub_issues", repo, int(number)))
        return []

    def add_sub_issue(self, repo, parent_number, child_issue_id):
        self.calls.append(("add_sub_issue", repo, int(parent_number), child_issue_id))
        return {}

    def update_issue(self, repo, number, **fields):
        self.calls.append(("update_issue", repo, int(number)))
        if "body" in fields:
            self.issues[int(number)]["body"] = str(fields["body"])
        return self._payload(int(number))

    def reopen_issue(self, repo, number):
        self.calls.append(("reopen_issue", repo, int(number)))
        return {}

    def list_pulls(self, repo, state="open"):
        self.calls.append(("list_pulls", repo, state))
        return []

    def dispatch_workflow(self, repo, workflow, ref, inputs):
        self.calls.append(("dispatch_workflow", repo, workflow))
        self.dispatch_calls.append((repo, workflow, ref, dict(inputs)))
        return {}


def run_dispatch(api: DispatchFakeAPI) -> tuple[int, str]:
    out = io.StringIO()
    with ExitStack() as stack:
        stack.enter_context(
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": CORE}, clear=True)
        )
        stack.enter_context(mock.patch.object(dispatch, "GitHub", return_value=api))
        stack.enter_context(mock.patch.object(dispatch, "upsert_progress"))
        stack.enter_context(
            mock.patch.object(dispatch, "upsert_state", return_value="created")
        )
        stack.enter_context(mock.patch("scripts.slot_lease.time.sleep", return_value=None))
        stack.enter_context(redirect_stdout(out))
        code = dispatch.main()
    return code, out.getvalue()


class UnconfirmedIntakeGuardTest(unittest.TestCase):
    def test_opened_unconfirmed_issue_gets_no_queue_and_no_dispatch(self) -> None:
        # Открытое unconfirmed-issue с target (как после merge-failure):
        # intake не выдаёт harness:task, агент не стартует.
        api = DispatchFakeAPI(
            [make_dispatch_issue(542, ["unconfirmed", "target:fain"])]
        )
        code, log_text = run_dispatch(api)
        self.assertEqual(code, 0)
        self.assertEqual(api.dispatch_calls, [])
        labels = api.labels_of(542)
        self.assertNotIn("harness:task", labels)
        self.assertNotIn("harness:backlog", labels)
        self.assertNotIn("harness:active", labels)
        self.assertEqual(api.comments.get(542, []), [])
        self.assertIn("unconfirmed без confirmed", log_text)

    def test_unconfirmed_with_queue_label_defers_without_mutations(self) -> None:
        # Гонка/intake до фикса: unconfirmed + harness:task уже висят.
        api = DispatchFakeAPI(
            [make_dispatch_issue(542, ["unconfirmed", "harness:task", "target:fain"])]
        )
        code, log_text = run_dispatch(api)
        self.assertEqual(code, 0)
        self.assertEqual(api.dispatch_calls, [])
        labels = api.labels_of(542)
        # Лейблы не мутируются: ждём вердикт ревьюера.
        self.assertIn("unconfirmed", labels)
        self.assertIn("harness:task", labels)
        self.assertNotIn("harness:active", labels)
        self.assertNotIn("harness:failed", labels)
        self.assertNotIn("harness:blocked", labels)
        self.assertEqual(api.comments.get(542, []), [])
        self.assertIn("unconfirmed без confirmed", log_text)
        self.assertIn("defer", log_text)

    def test_confirmed_labeled_issue_dispatches_normally(self) -> None:
        # После confirm ревьюер ставит confirmed+harness:task, снимая
        # unconfirmed; labeled-триггер перезапускает dispatch — агент идёт.
        api = DispatchFakeAPI(
            [make_dispatch_issue(542, ["confirmed", "harness:task", "target:fain"])]
        )
        code, _log = run_dispatch(api)
        self.assertEqual(code, 0)
        self.assertEqual(len(api.dispatch_calls), 1)
        repo, workflow, _ref, inputs = api.dispatch_calls[0]
        self.assertEqual(workflow, "agent.yml")
        self.assertEqual(inputs["target"], "fain")
        self.assertEqual(inputs["issue"], 542)
        labels = api.labels_of(542)
        self.assertIn("harness:active", labels)
        self.assertNotIn("harness:task", labels)

    def test_confirm_transition_unblocks_dispatch(self) -> None:
        # Полный сценарий: unconfirmed+harness:task defer'ится; confirm
        # (та же логика лейблов, что у ревьюера) -> confirmed+harness:task;
        # повторный прогон (labeled harness:task) диспатчит агента.
        api = DispatchFakeAPI(
            [make_dispatch_issue(542, ["unconfirmed", "harness:task", "target:fain"])]
        )
        code, _log = run_dispatch(api)
        self.assertEqual(code, 0)
        self.assertEqual(api.dispatch_calls, [])

        plan = ut.plan_transition(
            {
                "labels": api.labels_of(542),
                "state": "open",
                "error_class": "infra",
            },
            {"reproduced": True, "has_merge_access": True, "evidence": "failing"},
        )
        self.assertEqual(plan.action, "confirm")
        self.assertEqual(plan.remove_labels, ("unconfirmed",))
        # harness:task уже есть — label_transition не дублирует его; после
        # чистого unconfirmed-сценария добавится и harness:task.
        self.assertIn("confirmed", plan.add_labels)
        current = api.labels_of(542)
        new_labels = [x for x in current if x not in plan.remove_labels]
        for label in plan.add_labels:
            if label not in new_labels:
                new_labels.append(label)
        api.set_labels(542, new_labels)
        self.assertNotIn("unconfirmed", new_labels)
        self.assertIn("confirmed", new_labels)
        self.assertIn("harness:task", new_labels)

        code, _log = run_dispatch(api)
        self.assertEqual(code, 0)
        self.assertEqual(len(api.dispatch_calls), 1)
        self.assertEqual(api.dispatch_calls[0][3]["issue"], 542)

    def test_normal_opened_issue_still_dispatches(self) -> None:
        api = DispatchFakeAPI([make_dispatch_issue(7, ["target:fain"])])
        code, _log = run_dispatch(api)
        self.assertEqual(code, 0)
        self.assertEqual(len(api.dispatch_calls), 1)
        self.assertEqual(api.dispatch_calls[0][3]["target"], "fain")
        self.assertEqual(api.dispatch_calls[0][3]["issue"], 7)
        self.assertIn("harness:active", api.labels_of(7))
        self.assertNotIn("harness:task", api.labels_of(7))

    def test_infra_target_unconfirmed_routes_blocked_not_agent(self) -> None:
        # Infra-target guard не ломает существующий blocked-маршрут.
        api = DispatchFakeAPI(
            [
                make_dispatch_issue(
                    542,
                    ["unconfirmed", "harness:task", "target:fah-manage-settings"],
                )
            ]
        )
        code, _log = run_dispatch(api)
        self.assertEqual(code, 0)
        self.assertEqual(api.dispatch_calls, [])
        labels = api.labels_of(542)
        self.assertIn("harness:blocked", labels)
        self.assertNotIn("harness:task", labels)
        self.assertNotIn("harness:active", labels)
        markers = [
            c
            for c in api.comments.get(542, [])
            if dispatch.INFRA_ROUTE_MARKER in str(c.get("body") or "")
        ]
        self.assertEqual(len(markers), 1)

    def test_unconfirmed_verdict_pending_predicate(self) -> None:
        self.assertTrue(dispatch.unconfirmed_verdict_pending(["unconfirmed"]))
        self.assertTrue(
            dispatch.unconfirmed_verdict_pending(["unconfirmed", "harness:task"])
        )
        self.assertFalse(
            dispatch.unconfirmed_verdict_pending(["unconfirmed", "confirmed"])
        )
        self.assertFalse(dispatch.unconfirmed_verdict_pending(["confirmed"]))
        self.assertFalse(dispatch.unconfirmed_verdict_pending([]))

    def test_intake_untriaged_skips_unconfirmed_issue(self) -> None:
        fake = mock.Mock()
        fake.list_issues.return_value = [
            {
                "number": 542,
                "labels": [{"name": "unconfirmed"}],
                "author_association": "OWNER",
                "user": {"login": "owner"},
            },
            {
                "number": 543,
                "labels": [],
                "author_association": "OWNER",
                "user": {"login": "owner"},
            },
        ]
        result = intake_untriaged_issues(fake, CORE)
        self.assertEqual(result, [543])
        fake.add_labels.assert_called_once_with(CORE, 543, ["harness:task"])


if __name__ == "__main__":
    unittest.main()
