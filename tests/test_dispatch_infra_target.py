"""Infra/trusted targets (agent_dispatch: false) в dispatch: детерминированный
маршрут в PR/gate вместо падения агентского прогона.

Живая ситуация (fah-core issue #394): target `fah-manage-settings` есть в
targets/*.yml, но агентский dispatch в work/agent для infra-репо запрещён
(immune-list в fah-work: fah-verify, fah-manage-settings; fah-proxy — тот же
класс). Раньше issue уходила в work/agent и умирала на шаге токенов, теперь
манифест объявляет `agent_dispatch: false`, а dispatch:

- не вызывает work/agent;
- ставит `harness:blocked` (idempotent) и снимает queue-лейблы;
- пишет ОДИН redacted комментарий-причину (маркер infra-target-route);
- завершается успешно (не harness:failed);
- повторный прогон на том же состоянии — no-op.

Границы: обычные target'ы (fain) диспатчатся как раньше; неизвестный target
(нет файла и нет variable-моста) идёт прежним путём fail_issue; мост
HARNESS_TARGET_<ALIAS> резолвится; мусор в agent_dispatch — fail-closed
через существующий путь ошибки.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import common, dispatch  # noqa: E402
from scripts.common import GitHubError  # noqa: E402

BOT = "free-autonomy-harness-bot[bot]"
CORE = "o/r"


def make_issue(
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


class FakeAPI:
    """Состоятельный двойник GitHub-клиента для dispatch.main().

    Хранит живые лейблы/комментарии/переменные: get_issue/list_issues видят
    мутации add_labels/remove_label/comment, поэтому идемпотентность
    проверяется на настоящем повторном прогоне, а не на мок-заглушках.
    """

    def __init__(
        self,
        issues: list[dict],
        *,
        variables: dict[str, str] | None = None,
        comments: dict[int, list[dict]] | None = None,
    ) -> None:
        self.issues = {}
        for item in issues:
            normalized = dict(item)
            normalized["labels"] = [
                str(label.get("name") if isinstance(label, dict) else label)
                for label in item.get("labels", [])
            ]
            self.issues[int(item["number"])] = normalized
        self.variables = dict(variables or {})
        self.comments: dict[int, list[dict]] = {
            int(k): list(v) for k, v in (comments or {}).items()
        }
        self.calls: list[tuple] = []
        self.dispatch_calls: list[tuple] = []
        self._next_comment_id = 1000

    # ------------------------------------------------------------- helpers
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

    def marker_comments(self, number: int) -> list[dict]:
        return [
            c
            for c in self.comments.get(int(number), [])
            if dispatch.INFRA_ROUTE_MARKER in str(c.get("body") or "")
        ]

    # ----------------------------------------------------------- GitHub API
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
            "user": {"login": BOT},
            "body": str(body),
        }
        self.comments.setdefault(int(number), []).append(item)
        return item

    def update_comment(self, repo, comment_id, body):
        self.calls.append(("update_comment", repo, int(comment_id)))
        for items in self.comments.values():
            for item in items:
                if int(item.get("id") or 0) == int(comment_id):
                    item["body"] = str(body)
                    return item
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
        issue["labels"] = [x for x in issue["labels"] if x != name]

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


def run_main(api: FakeAPI, *, env: dict[str, str] | None = None) -> int:
    env_all = {"GITHUB_REPOSITORY": CORE}
    env_all.update(env or {})
    with ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ, env_all, clear=True))
        stack.enter_context(mock.patch.object(dispatch, "GitHub", return_value=api))
        stack.enter_context(mock.patch.object(dispatch, "upsert_progress"))
        stack.enter_context(
            mock.patch.object(dispatch, "upsert_state", return_value="created")
        )
        stack.enter_context(mock.patch("scripts.slot_lease.time.sleep", return_value=None))
        return dispatch.main()


class InfraTargetRoutingTest(unittest.TestCase):
    """Infra-target issues: без агента, harness:blocked, один комментарий."""

    INFRA = ("fah-manage-settings", "fah-verify", "fah-proxy")

    def test_infra_targets_route_without_agent_dispatch(self) -> None:
        for alias in self.INFRA:
            with self.subTest(alias=alias):
                api = FakeAPI(
                    [make_issue(394, ["harness:task", f"target:{alias}"])]
                )
                code = run_main(api)
                self.assertEqual(code, 0)
                self.assertEqual(api.dispatch_calls, [])
                labels = api.labels_of(394)
                self.assertIn("harness:blocked", labels)
                self.assertNotIn("harness:task", labels)
                self.assertNotIn("harness:failed", labels)
                self.assertNotIn("harness:active", labels)
                markers = api.marker_comments(394)
                self.assertEqual(len(markers), 1)
                body = markers[0]["body"]
                self.assertIn(alias, body)
                self.assertIn("PR/gate", body)
                self.assertIn("harness:blocked", body)
                self.assertNotIn("Неизвестный target", body)

    def test_rerun_is_noop_and_does_not_duplicate_comment(self) -> None:
        api = FakeAPI([make_issue(394, ["harness:task", "target:fah-manage-settings"])])
        self.assertEqual(run_main(api), 0)
        self.assertEqual(len(api.marker_comments(394)), 1)
        labels_after_first = api.labels_of(394)
        calls_after_first = len(api.calls)
        comments_after_first = list(api.comments.get(394, []))

        self.assertEqual(run_main(api), 0)
        self.assertEqual(api.dispatch_calls, [])
        self.assertEqual(api.labels_of(394), labels_after_first)
        self.assertEqual(api.comments.get(394, []), comments_after_first)
        second_calls = api.calls[calls_after_first:]
        self.assertFalse(
            [c for c in second_calls if c[0] in ("add_labels", "remove_label", "comment")],
            second_calls,
        )

    def test_route_infra_target_idempotent_on_same_state(self) -> None:
        manifest = common.load_target("fah-manage-settings")
        api = FakeAPI([make_issue(394, ["harness:task", "target:fah-manage-settings"])])
        dispatch.route_infra_target(api, CORE, 394, "fah-manage-settings", manifest)
        self.assertEqual(api.labels_of(394), ["target:fah-manage-settings", "harness:blocked"])
        self.assertEqual(len(api.marker_comments(394)), 1)
        calls_before = len(api.calls)

        # Тот же state (blocked + маркер): только чтения, ни одной мутации/дубля.
        dispatch.route_infra_target(api, CORE, 394, "fah-manage-settings", manifest)
        mutating = [
            call
            for call in api.calls[calls_before:]
            if call[0] in ("add_labels", "remove_label", "comment", "update_comment")
        ]
        self.assertEqual(mutating, [])
        self.assertEqual(len(api.marker_comments(394)), 1)

    def test_marker_prevents_duplicate_even_if_blocked_removed(self) -> None:
        manifest = common.load_target("fah-manage-settings")
        api = FakeAPI([make_issue(394, ["harness:task", "target:fah-manage-settings"])])
        dispatch.route_infra_target(api, CORE, 394, "fah-manage-settings", manifest)
        # Оператор снял blocked и вернул task: маршрут повторяется, но
        # комментарий-причина не дублируется (структурный маркер).
        api.issues[394]["labels"] = ["harness:task", "target:fah-manage-settings"]
        dispatch.route_infra_target(api, CORE, 394, "fah-manage-settings", manifest)
        self.assertIn("harness:blocked", api.labels_of(394))
        self.assertNotIn("harness:task", api.labels_of(394))
        self.assertEqual(len(api.marker_comments(394)), 1)

    def test_live_labels_unavailable_defers_without_mutations(self) -> None:
        manifest = common.load_target("fah-manage-settings")
        api = FakeAPI([make_issue(394, ["harness:task", "target:fah-manage-settings"])])

        def broken(repo, number):
            raise GitHubError(502, "bad gateway", "url")

        api.get_issue = broken  # type: ignore[method-assign]
        dispatch.route_infra_target(api, CORE, 394, "fah-manage-settings", manifest)
        self.assertEqual(api.labels_of(394), ["harness:task", "target:fah-manage-settings"])
        self.assertEqual(api.marker_comments(394), [])
        self.assertFalse(
            [c for c in api.calls if c[0] in ("add_labels", "remove_label", "comment")]
        )
        self.assertEqual(api.dispatch_calls, [])

    def test_closed_issue_is_not_mutated(self) -> None:
        # Гонка #541: снимок очереди open, а live-ишью уже closed (unconfirmed
        # drop). Infra-маршрут не должен вешать лейблы/комментарий на закрытое.
        manifest = common.load_target("fah-manage-settings")
        issue = make_issue(541, ["harness:task", "target:fah-manage-settings"])
        issue["state"] = "closed"
        api = FakeAPI([issue])
        dispatch.route_infra_target(api, CORE, 541, "fah-manage-settings", manifest)
        self.assertEqual(api.labels_of(541), ["harness:task", "target:fah-manage-settings"])
        self.assertEqual(api.marker_comments(541), [])
        self.assertFalse(
            [c for c in api.calls if c[0] in ("add_labels", "remove_label", "comment")]
        )
        self.assertEqual(api.dispatch_calls, [])

    def test_comment_is_redacted(self) -> None:
        fake_secret = "ghp_" + "A" * 36
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": fake_secret}, clear=False):
            api = FakeAPI([make_issue(394, ["harness:task", "target:fah-manage-settings"])])
            self.assertEqual(run_main(api), 0)
        body = api.marker_comments(394)[0]["body"]
        self.assertNotIn(fake_secret, body)
        self.assertNotIn("A" * 36, body)


class NonInfraTargetsUnchangedTest(unittest.TestCase):
    """Границы фикса: обычный target идёт в агент, неизвестный — в failed."""

    def test_agent_target_fain_dispatches_as_before(self) -> None:
        api = FakeAPI([make_issue(7, ["harness:task", "target:fain"])])
        self.assertEqual(run_main(api), 0)
        self.assertEqual(len(api.dispatch_calls), 1)
        repo, workflow, _ref, inputs = api.dispatch_calls[0]
        self.assertEqual(workflow, "agent.yml")
        self.assertEqual(inputs["target"], "fain")
        self.assertEqual(inputs["issue"], 7)
        self.assertEqual(inputs["target_repo"], "free-autonomy-harness/fain")
        labels = api.labels_of(7)
        self.assertNotIn("harness:blocked", labels)
        self.assertNotIn("harness:failed", labels)
        self.assertIn("harness:active", labels)
        self.assertEqual(api.marker_comments(7), [])

    def test_unknown_target_keeps_existing_failure_path(self) -> None:
        api = FakeAPI([make_issue(9, ["harness:task", "target:no-such-target-xyz"])])
        self.assertEqual(run_main(api), 0)
        self.assertEqual(api.dispatch_calls, [])
        labels = api.labels_of(9)
        self.assertIn("harness:failed", labels)
        self.assertNotIn("harness:blocked", labels)
        self.assertNotIn("harness:task", labels)
        self.assertEqual(api.marker_comments(9), [])
        comments = [c["body"] for c in api.comments.get(9, [])]
        self.assertTrue(
            any("Неизвестный target" in body and "unknown target" in body for body in comments),
            comments,
        )
        # Variable-мост для неизвестного alias запрашивался (fail-closed путь).
        self.assertIn(
            ("get_variable", CORE, "HARNESS_TARGET_NO_SUCH_TARGET_XYZ"), api.calls
        )

    def test_variable_bridge_target_still_resolves_and_dispatches(self) -> None:
        api = FakeAPI(
            [make_issue(11, ["harness:task", "target:notes"])],
            variables={
                "HARNESS_TARGET_NOTES": json.dumps(
                    {"repo": "o/notes", "branch": "main"}
                )
            },
        )
        self.assertEqual(run_main(api), 0)
        self.assertEqual(len(api.dispatch_calls), 1)
        _repo, workflow, _ref, inputs = api.dispatch_calls[0]
        self.assertEqual(workflow, "agent.yml")
        self.assertEqual(inputs["target"], "notes")
        self.assertEqual(inputs["target_repo"], "o/notes")
        self.assertNotIn("harness:blocked", api.labels_of(11))

    def test_garbage_agent_dispatch_flag_fails_closed_to_existing_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "garbage.yml").write_text(
                'repo: o/garbage\nbranch: main\nagent_dispatch: "no"\n',
                encoding="utf-8",
            )
            with mock.patch.object(common, "TARGETS_DIR", root), mock.patch.object(
                dispatch, "TARGETS_DIR", root
            ):
                api = FakeAPI([make_issue(13, ["harness:task", "target:garbage"])])
                code = run_main(api)
        self.assertEqual(code, 0)
        self.assertEqual(api.dispatch_calls, [])
        labels = api.labels_of(13)
        self.assertIn("harness:failed", labels)
        self.assertNotIn("harness:blocked", labels)
        self.assertNotIn("harness:task", labels)
        self.assertEqual(api.marker_comments(13), [])
        comments = [c["body"] for c in api.comments.get(13, [])]
        self.assertTrue(
            any(
                "Неизвестный target" in body
                and "agent_dispatch must be a boolean" in body
                for body in comments
            ),
            comments,
        )


if __name__ == "__main__":
    unittest.main()
