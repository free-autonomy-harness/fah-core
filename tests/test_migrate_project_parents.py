"""Миграция sub-issues: существующие target-issues -> родитель проекта.

Дизайн — docs/plan/SUBISSUES_DESIGN.md: dry-run по умолчанию не мутирует;
apply ставит маркер `Родитель: owner/repo#N` в body, native sub_issue
(child id, не номер) и лейбл `harness:project` на родителе. A/B-пары и сам
родитель пропускаются; повторный прогон — no-op; сбой одного issue
(fail-soft) не прерывает миграцию.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import migrate_project_parents as mig  # noqa: E402
from scripts.common import (  # noqa: E402
    PARENT_MARK,
    PROJECT_LABEL,
    GitHub,
    GitHubError,
)

CORE_REPO = "o/harness-core"


def issue(number: int, *, body: str = "Сделать фичу", labels=("target:fain",),
          state: str = "open", id_: int | None = None) -> dict:
    data: dict = {
        "number": number,
        "title": f"task {number}",
        "body": body,
        "state": state,
        "labels": [{"name": label} for label in labels],
        "user": {"login": "alice"},
        "author_association": "OWNER",
    }
    if id_ is not None:
        data["id"] = id_
    return data


def make_api(issues: list[dict], *, parent_state: str = "open") -> mock.Mock:
    api = mock.Mock(spec=GitHub)
    api.list_issues.return_value = list(issues)
    api.get_issue.side_effect = lambda repo, number: (
        {"number": number, "state": parent_state, "body": "umbrella", "id": 900}
        if number == 25
        else next(i for i in issues if int(i["number"]) == number)
    )
    return api


def make_sub(*, children: list[dict] | None = None) -> mock.Mock:
    sub = mock.Mock(spec=mig.subissues.GitHub)
    sub.list_sub_issues.return_value = list(children or [])
    return sub


class DryRunTest(unittest.TestCase):
    def test_dry_run_does_not_mutate(self) -> None:
        api = make_api([issue(63, id_=5063)])
        sub = make_sub()
        with mock.patch.object(mig, "project_parents", return_value={"fain": 25}):
            report = mig.migrate(api, sub, CORE_REPO, apply=False)
        self.assertEqual([row["action"] for row in report], ["would_attach"])
        # Ни одной мутации: только чтение.
        api.patch.assert_not_called()
        api.update_issue.assert_not_called()
        api.add_labels.assert_not_called()
        api.ensure_label.assert_not_called()
        sub.add_sub_issue.assert_not_called()

    def test_dry_run_report_contains_plan(self) -> None:
        api = make_api([issue(63, id_=5063), issue(64, body="<!-- ab-pair: x -->", id_=5064)])
        sub = make_sub()
        with mock.patch.object(mig, "project_parents", return_value={"fain": 25}):
            report = mig.migrate(api, sub, CORE_REPO, apply=False)
        actions = {row["number"]: row["action"] for row in report}
        self.assertEqual(actions[63], "would_attach")
        self.assertEqual(actions[64], "skipped_ab_pair")


class ApplyTest(unittest.TestCase):
    def test_apply_attaches_marker_subissue_and_label(self) -> None:
        api = make_api([issue(63, id_=5063)])
        sub = make_sub()  # детей у родителя пока нет
        with mock.patch.object(mig, "project_parents", return_value={"fain": 25}):
            report = mig.migrate(api, sub, CORE_REPO, apply=True)
        self.assertEqual([row["action"] for row in report], ["attached"])
        # Native-связь по внутреннему id issue, не по номеру.
        sub.add_sub_issue.assert_called_once_with(CORE_REPO, 25, 5063)
        # Маркер в body — дописан к существующему тексту.
        api.patch.assert_any_call(
            f"/repos/{CORE_REPO}/issues/63",
            {"body": "Сделать фичу\n\nРодитель: o/harness-core#25\n"},
        )
        # Лейбл umbrella на родителе.
        api.ensure_label.assert_any_call(
            CORE_REPO, PROJECT_LABEL, mig.PROJECT_LABEL_COLOR, mig.PROJECT_LABEL_DESCRIPTION
        )
        api.add_labels.assert_any_call(CORE_REPO, 25, [PROJECT_LABEL])

    def test_apply_reopens_closed_parent_for_open_child(self) -> None:
        api = make_api([issue(63, id_=5063)], parent_state="closed")
        sub = make_sub()
        with mock.patch.object(mig, "project_parents", return_value={"fain": 25}):
            mig.migrate(api, sub, CORE_REPO, apply=True)
        api.patch.assert_any_call(f"/repos/{CORE_REPO}/issues/25", {"state": "open"})

    def test_apply_keeps_closed_parent_for_closed_child(self) -> None:
        api = make_api([issue(63, id_=5063, state="closed")], parent_state="closed")
        sub = make_sub()
        with mock.patch.object(mig, "project_parents", return_value={"fain": 25}):
            mig.migrate(api, sub, CORE_REPO, apply=True)
        reopen = [
            call for call in api.patch.call_args_list
            if call.args[0] == f"/repos/{CORE_REPO}/issues/25"
        ]
        self.assertEqual(reopen, [])

    def test_issue_without_id_is_refetched(self) -> None:
        """GraphQL-добор list_issues не отдаёт id — полный issue дочитывается."""
        api = make_api([issue(63)])  # нет "id"
        api.get_issue.side_effect = lambda repo, number: issue(63, id_=5063)
        sub = make_sub()
        with mock.patch.object(mig, "project_parents", return_value={"fain": 25}):
            report = mig.migrate(api, sub, CORE_REPO, apply=True)
        self.assertEqual([row["action"] for row in report], ["attached"])
        sub.add_sub_issue.assert_called_once_with(CORE_REPO, 25, 5063)


class SkipsTest(unittest.TestCase):
    def test_ab_pair_excluded(self) -> None:
        api = make_api([issue(64, body="Прогон B\n\n<!-- ab-pair: 11 -->", id_=5064)])
        sub = make_sub()
        with mock.patch.object(mig, "project_parents", return_value={"fain": 25}):
            report = mig.migrate(api, sub, CORE_REPO, apply=True)
        self.assertEqual([row["action"] for row in report], ["skipped_ab_pair"])
        sub.add_sub_issue.assert_not_called()
        api.patch.assert_not_called()

    def test_parent_itself_skipped(self) -> None:
        api = make_api([issue(25, body="Учредительное ишью", id_=900)])
        sub = make_sub()
        with mock.patch.object(mig, "project_parents", return_value={"fain": 25}):
            report = mig.migrate(api, sub, CORE_REPO, apply=True)
        self.assertEqual([row["action"] for row in report], ["skipped_parent"])
        sub.add_sub_issue.assert_not_called()

    def test_issue_without_target_label_skipped(self) -> None:
        api = make_api([issue(70, labels=("harness:task",), id_=5070)])
        sub = make_sub()
        with mock.patch.object(mig, "project_parents", return_value={"fain": 25}):
            report = mig.migrate(api, sub, CORE_REPO, apply=True)
        self.assertEqual([row["action"] for row in report], ["skipped_no_target_label"])
        sub.add_sub_issue.assert_not_called()


class IdempotencyTest(unittest.TestCase):
    def test_second_run_is_noop(self) -> None:
        # После первого прогона: маркер в body + запись в sub_issues родителя.
        api = make_api([issue(63, body=f"Сделать фичу\n\n{PARENT_MARK}o/harness-core#25\n", id_=5063)])
        sub = make_sub(children=[{"number": 63, "state": "open", "id": 5063}])
        with mock.patch.object(mig, "project_parents", return_value={"fain": 25}):
            report = mig.migrate(api, sub, CORE_REPO, apply=True)
        self.assertEqual([row["action"] for row in report], ["skipped_marker"])
        sub.add_sub_issue.assert_not_called()
        api.patch.assert_not_called()
        api.add_labels.assert_not_called()

    def test_partial_failure_is_repaired(self) -> None:
        """Маркер стоит, а native-связь потерялась (сбой прошлого прогона)."""
        api = make_api([issue(63, body=f"Сделать фичу\n\n{PARENT_MARK}o/harness-core#25\n", id_=5063)])
        sub = make_sub()  # list_sub_issues пуст — связи нет
        with mock.patch.object(mig, "project_parents", return_value={"fain": 25}):
            report = mig.migrate(api, sub, CORE_REPO, apply=True)
        self.assertEqual([row["action"] for row in report], ["relinked"])
        sub.add_sub_issue.assert_called_once_with(CORE_REPO, 25, 5063)
        api.patch.assert_not_called()  # маркер не переписывается

    def test_partial_failure_dry_run_shows_plan(self) -> None:
        api = make_api([issue(63, body=f"Сделать фичу\n\n{PARENT_MARK}o/harness-core#25\n", id_=5063)])
        sub = make_sub()
        with mock.patch.object(mig, "project_parents", return_value={"fain": 25}):
            report = mig.migrate(api, sub, CORE_REPO, apply=False)
        self.assertEqual([row["action"] for row in report], ["would_relink"])
        sub.add_sub_issue.assert_not_called()


class FailSoftTest(unittest.TestCase):
    def test_error_on_one_issue_does_not_stop_migration(self) -> None:
        api = make_api([issue(63, id_=5063), issue(64, id_=5064)])
        api.patch.side_effect = [GitHubError(422, "boom", "url"), None]
        sub = make_sub()
        with mock.patch.object(mig, "project_parents", return_value={"fain": 25}):
            report = mig.migrate(api, sub, CORE_REPO, apply=True)
        actions = [row["action"] for row in report]
        self.assertTrue(actions[0].startswith("error: GitHub API 422"), actions[0])
        self.assertEqual(actions[1], "attached")  # миграция продолжилась
        # Native-связь была ДО маркера: у #63 она создана (следующий прогон
        # увидит связь и доставит маркер), #64 привязана целиком.
        self.assertEqual(
            sub.add_sub_issue.call_args_list,
            [mock.call(CORE_REPO, 25, 5063), mock.call(CORE_REPO, 25, 5064)],
        )

    def test_list_issues_error_is_fail_soft_per_alias(self) -> None:
        api = make_api([])
        # В списке нет issues — get_issue зовётся только за родителем.
        api.get_issue.side_effect = lambda repo, number: {
            "number": number, "state": "open", "body": "umbrella", "id": 900,
        }
        api.list_issues.side_effect = [
            GitHubError(500, "boom", "url"),
            [issue(90, id_=5090, labels=("target:console",))],
        ]
        sub = make_sub()
        with mock.patch.object(
            mig, "project_parents", return_value={"fain": 25, "console": 48}
        ):
            report = mig.migrate(api, sub, CORE_REPO, apply=True)
        actions = {row["alias"]: row["action"] for row in report}
        self.assertIn("error: list_issues", actions["fain"])
        self.assertEqual(actions["console"], "attached")

    def test_list_sub_issues_error_falls_back_to_direct_post(self) -> None:
        """list_sub_issues недоступен — POST всё равно выполняется (fail-soft)."""
        api = make_api([issue(63, id_=5063)])
        sub = make_sub()
        sub.list_sub_issues.side_effect = GitHubError(403, "rate limit", "url")
        with mock.patch.object(mig, "project_parents", return_value={"fain": 25}):
            report = mig.migrate(api, sub, CORE_REPO, apply=True)
        self.assertEqual([row["action"] for row in report], ["attached"])
        sub.add_sub_issue.assert_called_once_with(CORE_REPO, 25, 5063)


class ProjectParentsTest(unittest.TestCase):
    def test_reads_live_manifests(self) -> None:
        parents = mig.project_parents(["fain", "console"])
        self.assertEqual(parents, {"fain": 25, "console": 48})

    def test_unknown_alias_is_absent(self) -> None:
        self.assertEqual(mig.project_parents(["no-such-target"]), {})


if __name__ == "__main__":
    unittest.main()
