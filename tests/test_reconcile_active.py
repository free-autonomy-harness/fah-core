"""Reconcile застрявших harness:active / HARNESS_SLOT_LEASE (инцидент #245).

Контракт:
- все связанные run'ы (progress/state/lease) завершены или не существуют →
  active снимается, ставится failed, progress больше не показывает running;
- хотя бы один живой run → no-op;
- истёкший/мёртвый lease очищается, живой не трогается;
- dry-run ничего не пишет; повторный запуск идемпотентен.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import reconcile_active, slot_lease  # noqa: E402
from scripts.common import (  # noqa: E402
    PROGRESS_MARKER,
    STATE_MARKER,
    extract_marked_json,
    GitHubError,
)

BOT = "free-autonomy-harness-bot[bot]"
CORE = "free-autonomy-harness/fah-core"
WORK = "free-autonomy-harness/fah-work"
WORK_RUN = "49365165178"
DISPATCH_RUN = "49365003530"


def iso(minutes_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat(
        timespec="seconds"
    )


def marked(marker: str, payload: dict) -> str:
    return f"text\n\n{marker}\n```json\n{json.dumps(payload)}\n```\n"


def progress_comment(comment_id: int, payload: dict) -> dict:
    return {"id": comment_id, "user": {"login": BOT}, "body": marked(PROGRESS_MARKER, payload)}


def state_comment(comment_id: int, payload: dict) -> dict:
    return {"id": comment_id, "user": {"login": BOT}, "body": marked(STATE_MARKER, payload)}


def make_issue(
    number: int = 245,
    labels: tuple[str, ...] = ("harness:active",),
    *,
    state: str = "open",
) -> dict:
    return {
        "number": number,
        "state": state,
        "labels": [{"name": name} for name in labels],
    }


def make_run(
    *,
    status: str = "completed",
    conclusion: str = "cancelled",
    updated_minutes_ago: float = 200,
) -> dict:
    return {
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "updated_at": iso(updated_minutes_ago),
    }


def lease_payload(
    issue: int = 245,
    *,
    holder: str = f"dispatch:{DISPATCH_RUN}:abc123",
    at_minutes_ago: float = 120,
    ttl: int = 5400,
) -> str:
    return json.dumps(
        {
            "holder": holder,
            "issue": issue,
            "at": iso(at_minutes_ago),
            "ttl_seconds": ttl,
        }
    )


class FakeApi:
    def __init__(self) -> None:
        self.variables: dict[tuple[str, str], str] = {}
        self.issues: list[dict] = []
        self.comments: dict[int, list[dict]] = {}
        self.runs: dict[tuple[str, str], dict] = {}
        self.run_errors: dict[tuple[str, str], int] = {}
        self.repos: set[str] = set()
        self.removed: list[tuple[str, int, str]] = []
        self.added: list[tuple[str, int, list[str]]] = []
        self.deleted_variables: list[tuple[str, str]] = []
        self.updated_comments: list[tuple[str, int, str]] = []
        self.created_comments: list[tuple[str, int, str]] = []
        self.fail_add_labels = False
        self.fail_update_comment = False
        self._next_comment_id = 1000

    def list_issues(self, repo: str, *, labels=None, state: str = "open", **kwargs):
        wanted = {
            "open": {"open"},
            "closed": {"closed"},
            "all": {"open", "closed"},
        }.get(state, {"open"})
        out = []
        for issue in self.issues:
            if str(issue.get("state") or "open") not in wanted:
                continue
            names = {
                item.get("name") if isinstance(item, dict) else item
                for item in issue.get("labels") or []
            }
            if labels and labels not in names:
                continue
            out.append(issue)
        return out

    def issue_comments(self, repo: str, number: int) -> list[dict]:
        return self.comments.get(number, [])

    def get_workflow_run(self, repo: str, run_id):
        key = (repo, str(run_id))
        if key in self.run_errors:
            raise GitHubError(self.run_errors[key], "boom", f"/repos/{repo}/actions/runs/{run_id}")
        if key not in self.runs:
            raise GitHubError(404, "Not Found", f"/repos/{repo}/actions/runs/{run_id}")
        return self.runs[key]

    def get_repo(self, repo: str) -> dict:
        if repo not in self.repos:
            raise GitHubError(404, "Not Found", f"/repos/{repo}")
        return {"full_name": repo}

    def get_variable(self, repo: str, name: str) -> str | None:
        return self.variables.get((repo, name))

    def set_variable(self, repo: str, name: str, value: str) -> None:
        self.variables[(repo, name)] = value

    def delete_variable(self, repo: str, name: str) -> None:
        self.deleted_variables.append((repo, name))
        self.variables.pop((repo, name), None)

    def remove_label(self, repo: str, number: int, name: str) -> None:
        self.removed.append((repo, number, name))
        for issue in self.issues:
            if issue["number"] == number:
                issue["labels"] = [
                    item
                    for item in issue["labels"]
                    if (item.get("name") if isinstance(item, dict) else item) != name
                ]

    def add_labels(self, repo: str, number: int, names) -> None:
        if self.fail_add_labels:
            raise GitHubError(500, "boom", f"/repos/{repo}/issues/{number}/labels")
        names = list(names)
        self.added.append((repo, number, names))
        for issue in self.issues:
            if issue["number"] == number:
                existing = {
                    item.get("name") if isinstance(item, dict) else item
                    for item in issue["labels"]
                }
                issue["labels"] += [
                    {"name": name} for name in names if name not in existing
                ]

    def update_comment(self, repo: str, comment_id: int, body: str) -> None:
        if self.fail_update_comment:
            raise GitHubError(500, "boom", f"/repos/{repo}/issues/comments/{comment_id}")
        self.updated_comments.append((repo, comment_id, body))
        for items in self.comments.values():
            for comment in items:
                if comment["id"] == comment_id:
                    comment["body"] = body

    def comment(self, repo: str, number: int, body: str) -> dict:
        self._next_comment_id += 1
        item = {
            "id": self._next_comment_id,
            "user": {"login": BOT},
            "body": body,
        }
        self.comments.setdefault(number, []).append(item)
        self.created_comments.append((repo, number, body))
        return item


def stale_api() -> FakeApi:
    """Инцидент #245: work-run отменён, dispatch-run завершён, lease истёк."""
    api = FakeApi()
    api.repos.update({CORE, WORK})
    api.issues.append(make_issue())
    api.comments[245] = [
        progress_comment(
            1,
            {
                "run_started_at": iso(1000),
                "dispatch": {
                    "state": "done",
                    "detail": "work/agent dispatch'ован",
                    "url": f"https://github.com/{CORE}/actions/runs/{DISPATCH_RUN}",
                },
                "agent": {
                    "state": "running",
                    "detail": "агент выполняется ~992 мин, ждём work / notify",
                    "url": f"https://github.com/{WORK}/actions/runs/{WORK_RUN}",
                },
                "done": {"state": "pending"},
            },
        )
    ]
    api.runs[(CORE, DISPATCH_RUN)] = make_run(
        conclusion="success", updated_minutes_ago=990
    )
    api.runs[(WORK, WORK_RUN)] = make_run(
        conclusion="cancelled", updated_minutes_ago=960
    )
    api.variables[(CORE, slot_lease.SLOT_LEASE_VAR)] = lease_payload(at_minutes_ago=1000)
    return api


class EnvMixin(unittest.TestCase):
    def setUp(self) -> None:
        self.env = mock.patch.dict(
            os.environ, {"HARNESS_BOT_LOGIN": BOT}, clear=False
        )
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()


class ReconcileIssueTest(EnvMixin):
    def test_stale_active_with_completed_run_is_reconciled(self) -> None:
        api = stale_api()

        result = reconcile_active.reconcile_issue(
            api, CORE, api.issues[0], apply=True, bot=BOT
        )

        self.assertEqual(result["action"], "reconciled")
        self.assertIn(
            f"прервано: run {WORK_RUN} завершён cancelled без финального состояния",
            result["detail"],
        )
        removed = [name for _, _, name in api.removed]
        self.assertEqual(
            removed, ["harness:active", "harness:task", "harness:continue"]
        )
        self.assertEqual(api.added, [(CORE, 245, ["harness:failed"])])
        self.assertNotIn((CORE, slot_lease.SLOT_LEASE_VAR), api.variables)

        body = api.updated_comments[-1][2]
        progress = extract_marked_json(body, PROGRESS_MARKER)
        self.assertEqual(progress["agent"]["state"], "failed")
        self.assertEqual(progress["done"]["state"], "failed")
        self.assertIn("прервано:", progress["done"]["detail"])
        for stage in ("agent", "done"):
            self.assertNotEqual(progress[stage]["state"], "running")

    def test_live_run_is_noop(self) -> None:
        api = stale_api()
        api.runs[(WORK, WORK_RUN)] = make_run(
            status="in_progress", updated_minutes_ago=1
        )

        result = reconcile_active.reconcile_issue(
            api, CORE, api.issues[0], apply=True, bot=BOT
        )

        self.assertEqual(result["action"], "noop")
        self.assertEqual(api.removed, [])
        self.assertEqual(api.added, [])
        self.assertEqual(api.updated_comments, [])
        self.assertIn((CORE, slot_lease.SLOT_LEASE_VAR), api.variables)

    def test_missing_run_marks_failed(self) -> None:
        api = stale_api()
        del api.runs[(WORK, WORK_RUN)]

        result = reconcile_active.reconcile_issue(
            api, CORE, api.issues[0], apply=True, bot=BOT
        )

        self.assertEqual(result["action"], "reconciled")
        self.assertIn(
            f"прервано: run {WORK_RUN} не существует", result["detail"]
        )
        self.assertIn(("harness:failed"), [name for names in api.added for name in names[2]])

    def test_dry_run_writes_nothing(self) -> None:
        api = stale_api()

        result = reconcile_active.reconcile_issue(
            api, CORE, api.issues[0], apply=False, bot=BOT
        )

        self.assertEqual(result["action"], "dry-run")
        self.assertEqual(api.removed, [])
        self.assertEqual(api.added, [])
        self.assertEqual(api.updated_comments, [])
        self.assertEqual(api.deleted_variables, [])
        self.assertIn((CORE, slot_lease.SLOT_LEASE_VAR), api.variables)

    def test_recent_completion_respects_quiet_period(self) -> None:
        api = stale_api()
        api.runs[(WORK, WORK_RUN)] = make_run(
            conclusion="cancelled", updated_minutes_ago=3
        )

        result = reconcile_active.reconcile_issue(
            api, CORE, api.issues[0], apply=True, bot=BOT
        )

        self.assertEqual(result["action"], "noop")
        self.assertIn("quiet period", result["detail"])
        self.assertEqual(api.removed, [])

    def test_unlinked_work_run_with_recent_dispatch_is_noop(self) -> None:
        # dispatch завершился 16 мин назад (quiet period пройден), но work run
        # ещё не записан в progress: прогон мог только что стартовать.
        api = FakeApi()
        api.repos.add(CORE)
        api.issues.append(make_issue())
        api.comments[245] = [
            progress_comment(
                1,
                {
                    "run_started_at": iso(16),
                    "dispatch": {
                        "state": "done",
                        "url": f"https://github.com/{CORE}/actions/runs/{DISPATCH_RUN}",
                    },
                    "agent": {"state": "pending", "detail": "work run ещё не записан"},
                },
            )
        ]
        api.runs[(CORE, DISPATCH_RUN)] = make_run(
            conclusion="success", updated_minutes_ago=16
        )

        result = reconcile_active.reconcile_issue(
            api, CORE, api.issues[0], apply=True, bot=BOT
        )

        self.assertEqual(result["action"], "noop")
        self.assertIn("idle-лимит", result["detail"])
        self.assertEqual(api.removed, [])
        self.assertEqual(api.added, [])
        self.assertEqual(api.updated_comments, [])

    def test_running_stage_without_run_link_is_skipped(self) -> None:
        api = FakeApi()
        api.repos.add(CORE)
        api.issues.append(make_issue())
        api.comments[245] = [
            progress_comment(
                1,
                {
                    "run_started_at": iso(300),
                    "agent": {"state": "running", "detail": "work run ещё не записан"},
                },
            )
        ]

        result = reconcile_active.reconcile_issue(
            api, CORE, api.issues[0], apply=True, bot=BOT
        )

        self.assertEqual(result["action"], "skip")
        self.assertIn("без ссылки на run", result["detail"])
        self.assertEqual(api.removed, [])
        self.assertEqual(api.added, [])
        self.assertEqual(api.updated_comments, [])

    def test_progress_write_failure_keeps_active(self) -> None:
        api = stale_api()
        api.fail_update_comment = True

        result = reconcile_active.reconcile_issue(
            api, CORE, api.issues[0], apply=True, bot=BOT
        )

        self.assertEqual(result["action"], "error")
        self.assertIn("active оставлен", result["detail"])
        self.assertEqual(api.removed, [])
        self.assertEqual(api.added, [])
        self.assertIn((CORE, slot_lease.SLOT_LEASE_VAR), api.variables)
        names = {item["name"] for item in api.issues[0]["labels"]}
        self.assertIn("harness:active", names)

    def test_failed_label_failure_keeps_active(self) -> None:
        api = stale_api()
        api.fail_add_labels = True

        result = reconcile_active.reconcile_issue(
            api, CORE, api.issues[0], apply=True, bot=BOT
        )

        self.assertEqual(result["action"], "error")
        self.assertIn("active оставлен", result["detail"])
        self.assertEqual(api.removed, [])
        self.assertIn((CORE, slot_lease.SLOT_LEASE_VAR), api.variables)
        names = {item["name"] for item in api.issues[0]["labels"]}
        self.assertIn("harness:active", names)

    def test_dry_run_label_is_skipped(self) -> None:
        api = stale_api()
        api.issues[0]["labels"].append({"name": "harness:dry-run"})

        result = reconcile_active.reconcile_issue(
            api, CORE, api.issues[0], apply=True, bot=BOT
        )

        self.assertEqual(result["action"], "skip")
        self.assertEqual(api.removed, [])
        self.assertEqual(api.added, [])

    def test_closed_issue_clears_active_queue_and_progress(self) -> None:
        api = stale_api()
        api.issues[0]["state"] = "closed"

        result = reconcile_active.reconcile_issue(
            api, CORE, api.issues[0], apply=True, bot=BOT
        )

        self.assertEqual(result["action"], "reconciled")
        self.assertEqual(
            [name for _, _, name in api.removed],
            ["harness:active", "harness:task", "harness:continue"],
        )
        self.assertEqual(api.added, [])
        self.assertNotIn((CORE, slot_lease.SLOT_LEASE_VAR), api.variables)
        body = api.updated_comments[-1][2]
        progress = extract_marked_json(body, PROGRESS_MARKER)
        self.assertEqual(progress["agent"]["state"], "failed")
        self.assertIn("закрыта", progress["done"]["detail"])

    def test_closed_issue_with_live_run_keeps_active(self) -> None:
        api = stale_api()
        api.issues[0]["state"] = "closed"
        api.runs[(WORK, WORK_RUN)] = make_run(
            status="in_progress", updated_minutes_ago=1
        )

        result = reconcile_active.reconcile_issue(
            api, CORE, api.issues[0], apply=True, bot=BOT
        )

        self.assertEqual(result["action"], "noop")
        self.assertIn("active оставлен", result["detail"])
        self.assertEqual(api.removed, [])
        self.assertEqual(api.added, [])
        self.assertEqual(api.updated_comments, [])
        self.assertIn((CORE, slot_lease.SLOT_LEASE_VAR), api.variables)

    def test_unreadable_run_is_skipped_not_failed(self) -> None:
        api = stale_api()
        api.run_errors[(WORK, WORK_RUN)] = 403

        result = reconcile_active.reconcile_issue(
            api, CORE, api.issues[0], apply=True, bot=BOT
        )

        self.assertEqual(result["action"], "skip")
        self.assertEqual(api.removed, [])
        self.assertEqual(api.added, [])

    def test_active_without_run_refs_is_skipped(self) -> None:
        api = FakeApi()
        api.repos.add(CORE)
        api.issues.append(make_issue())

        result = reconcile_active.reconcile_issue(
            api, CORE, api.issues[0], apply=True, bot=BOT
        )

        self.assertEqual(result["action"], "skip")
        self.assertEqual(api.removed, [])

    def test_state_comment_run_is_used_when_progress_has_no_urls(self) -> None:
        api = FakeApi()
        api.repos.update({CORE, WORK})
        api.issues.append(make_issue())
        api.comments[245] = [
            progress_comment(1, {"run_started_at": iso(600), "agent": {"state": "running"}}),
            state_comment(
                2,
                {
                    "run_id": WORK_RUN,
                    "work_run_url": f"https://github.com/{WORK}/actions/runs/{WORK_RUN}",
                },
            ),
        ]
        api.runs[(WORK, WORK_RUN)] = make_run(
            conclusion="failure", updated_minutes_ago=500
        )

        result = reconcile_active.reconcile_issue(
            api, CORE, api.issues[0], apply=True, bot=BOT
        )

        self.assertEqual(result["action"], "reconciled")
        self.assertIn(f"run {WORK_RUN} завершён failure", result["detail"])


class ReconcileLeaseTest(EnvMixin):
    def test_expired_lease_is_cleared(self) -> None:
        api = FakeApi()
        api.variables[(CORE, slot_lease.SLOT_LEASE_VAR)] = lease_payload(
            at_minutes_ago=120, ttl=60
        )

        result = reconcile_active.reconcile_lease(api, CORE, apply=True)

        self.assertEqual(result["action"], "cleared")
        self.assertIn("TTL", result["detail"])
        self.assertNotIn((CORE, slot_lease.SLOT_LEASE_VAR), api.variables)

    def test_live_lease_with_live_run_is_not_touched(self) -> None:
        api = FakeApi()
        api.variables[(CORE, slot_lease.SLOT_LEASE_VAR)] = lease_payload(
            at_minutes_ago=1, ttl=600
        )
        api.runs[(CORE, DISPATCH_RUN)] = make_run(
            status="in_progress", updated_minutes_ago=1
        )

        result = reconcile_active.reconcile_lease(api, CORE, apply=True)

        self.assertEqual(result["action"], "noop")
        self.assertIn((CORE, slot_lease.SLOT_LEASE_VAR), api.variables)

    def test_live_ttl_but_completed_run_is_cleared(self) -> None:
        api = FakeApi()
        api.variables[(CORE, slot_lease.SLOT_LEASE_VAR)] = lease_payload(
            at_minutes_ago=1, ttl=600
        )
        api.runs[(CORE, DISPATCH_RUN)] = make_run(
            conclusion="success", updated_minutes_ago=5
        )

        result = reconcile_active.reconcile_lease(api, CORE, apply=True)

        self.assertEqual(result["action"], "cleared")
        self.assertIn(DISPATCH_RUN, result["detail"])

    def test_dry_run_does_not_delete_lease(self) -> None:
        api = FakeApi()
        api.variables[(CORE, slot_lease.SLOT_LEASE_VAR)] = lease_payload(
            at_minutes_ago=120, ttl=60
        )

        result = reconcile_active.reconcile_lease(api, CORE, apply=False)

        self.assertEqual(result["action"], "dry-run")
        self.assertEqual(api.deleted_variables, [])
        self.assertIn((CORE, slot_lease.SLOT_LEASE_VAR), api.variables)

    def test_lease_of_other_issue_is_ignored(self) -> None:
        # Lease чужой issue не должен связываться с этим прогоном.
        lease = slot_lease.parse_slot_lease(lease_payload(issue=999))
        refs = reconcile_active.collect_run_refs(
            {}, None, lease, CORE, issue_number=245
        )

        self.assertEqual(refs, [])

    def test_other_issue_lease_does_not_trigger_reconcile(self) -> None:
        api = FakeApi()
        api.repos.add(CORE)
        api.issues.append(make_issue())
        api.variables[(CORE, slot_lease.SLOT_LEASE_VAR)] = lease_payload(issue=999)
        api.runs[(CORE, DISPATCH_RUN)] = make_run(
            conclusion="success", updated_minutes_ago=120
        )

        result = reconcile_active.reconcile_issue(
            api, CORE, api.issues[0], apply=True, bot=BOT
        )

        self.assertEqual(result["action"], "skip")
        self.assertIn("нет связанных run", result["detail"])
        self.assertEqual(api.removed, [])
        self.assertIn((CORE, slot_lease.SLOT_LEASE_VAR), api.variables)

    def test_lease_changed_before_delete_is_kept(self) -> None:
        # TOCTOU: между проверкой и удалением lease перехватил другой holder.
        api = FakeApi()
        expired = slot_lease.parse_slot_lease(
            lease_payload(at_minutes_ago=120, ttl=60)
        )
        replacement = slot_lease.parse_slot_lease(
            lease_payload(holder="dispatch:999999:new", at_minutes_ago=1, ttl=600)
        )
        with mock.patch.object(
            reconcile_active, "read_slot_lease", side_effect=[expired, replacement]
        ):
            result = reconcile_active.reconcile_lease(api, CORE, apply=True)

        self.assertEqual(result["action"], "noop")
        self.assertIn("изменился", result["detail"])
        self.assertEqual(api.deleted_variables, [])


class ReconcileMainTest(EnvMixin):
    def _run_main(self, api: FakeApi, argv: list[str]) -> int:
        with mock.patch.dict(
            os.environ,
            {"GITHUB_REPOSITORY": CORE, "HARNESS_BOT_LOGIN": BOT},
            clear=False,
        ), mock.patch.object(reconcile_active, "GitHub", return_value=api):
            return reconcile_active.main(argv)

    def test_repeated_run_is_idempotent(self) -> None:
        api = stale_api()

        self.assertEqual(self._run_main(api, ["--apply"]), 0)
        removed_once = list(api.removed)
        added_once = list(api.added)
        updated_once = list(api.updated_comments)
        self.assertEqual(
            [name for _, _, name in removed_once],
            ["harness:active", "harness:task", "harness:continue"],
        )
        self.assertEqual(added_once, [(CORE, 245, ["harness:failed"])])
        self.assertTrue(updated_once)
        self.assertNotIn((CORE, slot_lease.SLOT_LEASE_VAR), api.variables)

        self.assertEqual(self._run_main(api, ["--apply"]), 0)

        self.assertEqual(api.removed, removed_once)
        self.assertEqual(api.added, added_once)
        self.assertEqual(api.updated_comments, updated_once)

    def test_dry_run_main_has_no_side_effects(self) -> None:
        api = stale_api()

        self.assertEqual(self._run_main(api, []), 0)

        self.assertEqual(api.removed, [])
        self.assertEqual(api.added, [])
        self.assertEqual(api.updated_comments, [])
        self.assertEqual(api.deleted_variables, [])


if __name__ == "__main__":
    unittest.main()
