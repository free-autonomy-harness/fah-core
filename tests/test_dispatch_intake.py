"""Интейк целевых ишью (#191): owner/member с target:* без harness:* → очередь.

Инцидент #191: owner-ишью с `target:*`, но без единого `harness:*`-лейбла
никогда не попадало в очередь — job `if` будил dispatch только по
`harness:task`/`publish`/`continue`, а выдача `harness:task` таким ишью
некому было сделать. `intake_targeted_issues` закрывает дыру:

* ровно один `target:*` + ни одного `harness:*` → кандидат;
* OWNER/MEMBER/COLLABORATOR/CONTRIBUTOR → `harness:task`;
* доверенный бот (NONE association) → `harness:backlog`;
* недоверенный автор / PR / нет target / несколько target — skip;
* идемпотентно: после выдачи лейбла у ишью есть `harness:*` → повторный
  прогон его не трогает.
"""
from __future__ import annotations

import os
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import dispatch  # noqa: E402

CORE_REPO = "o/core"

ALL_HARNESS_LABELS = [
    "harness:task",
    "harness:continue",
    "harness:backlog",
    "harness:active",
    "harness:failed",
    "harness:done",
    "harness:blocked",
    "harness:publish",
    "harness:dry-run",
    "harness:project",
    "harness:needs-labels",
    "harness:autocreated",
]


def make_issue(
    number: int,
    labels: list[str],
    *,
    association: str = "OWNER",
    login: str = "nikita",
    pull_request: bool = False,
) -> dict:
    data = {
        "number": number,
        "title": f"task {number}",
        "body": "",
        "state": "open",
        "created_at": "2026-12-14T09:00:00Z",
        "author_association": association,
        "user": {"login": login},
        "labels": [{"name": name} for name in labels],
    }
    if pull_request:
        data["pull_request"] = {"url": f"https://api.github.com/repos/o/core/pulls/{number}"}
    return data


class FakeIntakeAPI:
    """Минимальный fake: list_issues + add_labels с памятью о выданных лейблах."""

    def __init__(self, issues: list[dict]):
        self.issues = [dict(issue) for issue in issues]
        self.added: list[tuple[int, list[str]]] = []

    def list_issues(self, repo: str, *, state: str = "open", **kwargs) -> list[dict]:
        assert repo == CORE_REPO
        assert state == "open"
        # Спека #191: скан всей открытой очереди core, а не первые 100.
        assert kwargs.get("limit") == 500
        return [dict(issue) for issue in self.issues]

    def add_labels(self, repo: str, number: int, names) -> None:
        assert repo == CORE_REPO
        names = list(names)
        self.added.append((number, names))
        for item in self.issues:
            if item["number"] != number:
                continue
            existing = {label["name"] for label in item["labels"]}
            for name in names:
                if name not in existing:
                    item["labels"].append({"name": name})


def run_intake(issues: list[dict]) -> tuple[FakeIntakeAPI, list[int]]:
    api = FakeIntakeAPI(issues)
    intake = dispatch.intake_targeted_issues(api, CORE_REPO)
    return api, intake


class IntakeTargetedIssuesTest(unittest.TestCase):
    def test_owner_gets_task(self) -> None:
        api, intake = run_intake([make_issue(7, ["target:fain"], association="OWNER")])
        self.assertEqual(intake, [7])
        self.assertEqual(api.added, [(7, ["harness:task"])])

    def test_member_collaborator_contributor_get_task(self) -> None:
        for association in ("MEMBER", "COLLABORATOR", "CONTRIBUTOR"):
            with self.subTest(association=association):
                api, intake = run_intake(
                    [make_issue(8, ["target:core"], association=association)]
                )
                self.assertEqual(intake, [8])
                self.assertEqual(api.added, [(8, ["harness:task"])])

    def test_none_association_is_skipped(self) -> None:
        for association in ("NONE", "FIRST_TIMER", "FIRST_TIME_CONTRIBUTOR", "MANNEQUIN", ""):
            with self.subTest(association=association):
                api, intake = run_intake(
                    [make_issue(9, ["target:fain"], association=association, login="random-user")]
                )
                self.assertEqual(intake, [])
                self.assertEqual(api.added, [])

    def test_all_harness_labels_are_skipped(self) -> None:
        for label in ALL_HARNESS_LABELS:
            with self.subTest(label=label):
                api, intake = run_intake([make_issue(10, ["target:fain", label])])
                self.assertEqual(intake, [])
                self.assertEqual(api.added, [])

    def test_trusted_bot_gets_backlog(self) -> None:
        for login in ("free-autonomy-harness-bot[bot]", "free-autonomy-harness-settings[bot]"):
            with self.subTest(login=login):
                api, intake = run_intake(
                    [make_issue(11, ["target:console"], association="NONE", login=login)]
                )
                self.assertEqual(intake, [11])
                self.assertEqual(api.added, [(11, ["harness:backlog"])])

    def test_trusted_bot_from_env_gets_backlog(self) -> None:
        with mock.patch.dict(os.environ, {"HARNESS_TRUSTED_BOTS": "team-bot[bot]"}):
            api, intake = run_intake(
                [make_issue(12, ["target:core"], association="NONE", login="team-bot[bot]")]
            )
        self.assertEqual(intake, [12])
        self.assertEqual(api.added, [(12, ["harness:backlog"])])

    def test_bot_with_member_association_gets_task(self) -> None:
        # Ассоциация из ALLOWED_TASK_AUTHORS важнее бот-логина (как author_allowed).
        api, intake = run_intake(
            [make_issue(13, ["target:core"], association="MEMBER",
                          login="free-autonomy-harness-bot[bot]")]
        )
        self.assertEqual(intake, [13])
        self.assertEqual(api.added, [(13, ["harness:task"])])

    def test_pull_request_is_skipped(self) -> None:
        api, intake = run_intake(
            [make_issue(14, ["target:fain"], pull_request=True)]
        )
        self.assertEqual(intake, [])
        self.assertEqual(api.added, [])

    def test_two_targets_are_skipped(self) -> None:
        with mock.patch.object(dispatch, "log") as log:
            api, intake = run_intake([make_issue(15, ["target:fain", "target:core"])])
        self.assertEqual(intake, [])
        self.assertEqual(api.added, [])
        self.assertTrue(
            any("multiple target" in str(call.args[0]) for call in log.call_args_list),
            "несколько target должны пропускаться с логом",
        )

    def test_no_target_is_skipped(self) -> None:
        api, intake = run_intake([make_issue(16, ["documentation"])])
        self.assertEqual(intake, [])
        self.assertEqual(api.added, [])

    def test_harness_label_plus_target_is_skipped(self) -> None:
        # Даже failed+task (ручной retry) не трогаем: harness:* уже есть.
        api, intake = run_intake([make_issue(17, ["target:fain", "harness:failed"])])
        self.assertEqual(intake, [])
        self.assertEqual(api.added, [])

    def test_mixed_batch_labels_only_eligible(self) -> None:
        issues = [
            make_issue(21, ["target:fain"], association="OWNER"),
            make_issue(22, ["target:core", "harness:task"], association="OWNER"),
            make_issue(23, ["target:core"], association="NONE", login="random-user"),
            make_issue(24, ["target:console"], association="NONE",
                       login="free-autonomy-harness-bot[bot]"),
        ]
        api, intake = run_intake(issues)
        self.assertEqual(intake, [21, 24])
        self.assertEqual(
            api.added,
            [(21, ["harness:task"]), (24, ["harness:backlog"])],
        )

    def test_second_run_is_idempotent(self) -> None:
        api = FakeIntakeAPI([make_issue(31, ["target:fain"])])
        first = dispatch.intake_targeted_issues(api, CORE_REPO)
        second = dispatch.intake_targeted_issues(api, CORE_REPO)
        self.assertEqual(first, [31])
        self.assertEqual(second, [])
        self.assertEqual(api.added, [(31, ["harness:task"])])


class IntakeMainWiringTest(unittest.TestCase):
    """main() вызывает intake после promote_subissues и ДО выборки очереди."""

    def test_intake_runs_before_queue_fetch(self) -> None:
        order: list[object] = []
        api = mock.MagicMock()

        def list_issues(repo, labels=None, **kwargs):
            order.append(("list_issues", labels))
            return []

        api.list_issues.side_effect = list_issues

        def promote(*args, **kwargs):
            order.append("promote_subissues")
            return []

        def intake(*args, **kwargs):
            order.append("intake_targeted_issues")
            return []

        with ExitStack() as stack:
            stack.enter_context(
                mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": CORE_REPO}, clear=True)
            )
            stack.enter_context(mock.patch.object(dispatch, "GitHub", return_value=api))
            stack.enter_context(mock.patch.object(dispatch, "promote_subissues", side_effect=promote))
            stack.enter_context(mock.patch.object(dispatch, "intake_targeted_issues", side_effect=intake))
            stack.enter_context(mock.patch.object(dispatch, "upsert_progress"))
            stack.enter_context(mock.patch.object(dispatch, "upsert_state", return_value="created"))
            code = dispatch.main()
        self.assertEqual(code, 0)
        self.assertLess(order.index("promote_subissues"), order.index("intake_targeted_issues"))
        queue_fetch = order.index(("list_issues", "harness:task"))
        self.assertLess(order.index("intake_targeted_issues"), queue_fetch)
        self.assertEqual(order.count("intake_targeted_issues"), 1)


if __name__ == "__main__":
    unittest.main()
