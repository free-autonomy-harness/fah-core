"""Тесты U6 фазы 2: ревьюер unconfirmed-issue по панели Harness².

Покрывают:
  * триггер по лейблу unconfirmed (list_issues), разбор маркера, guard'ы
    плана и owner-класс без LLM-вызовов;
  * панель: кандидаты A+B с ОДНИМ и тем же промптом из файла (параллельно),
    ассемблер C со своим промптом и своим вердиктом (не выбор A|B, не
    plurality), его вердикты как недоверенные данные;
  * маппинг вердиктов в plan_transition/apply_transition: confirm -> лейблы
    confirmed+harness:task, unconfirmed снят, open, без redispatch; drop ->
    dropped-лейбл, closed not_planned, redispatch PR (кроме уже смерженного),
    снятие ярлыка PR; keep/мусор/сбой ассемблера -> НОЛЬ мутаций;
  * смерженный PR (pr_merge_state=merged) -> drop без redispatch даже при
    вердикте панели keep/confirm; closed без merge -> keep без мутаций даже
    при confirm/drop панели; промпт не противоречит коду;
  * self_check error -> keep без панели; ошибки чтения -> noop;
  * конфиг: enabled=true по умолчанию (opt-out через env/конфиг), env-оверрайды,
    мусор -> fail-closed disabled, без литералов моделей, кастомные alias'ы из
    models:;
  * redaction: токен ключа не попадает в лог/ошибки;
  * workflow: cron + workflow_dispatch + repository_dispatch, guard main,
    минимальные права, allowlist секретов без toJSON(secrets);
    ручной one-shot запуск: inputs issue_number/force_enable, force только
    для workflow_dispatch, digits-валидация issue_number и условный --issue.
"""
from __future__ import annotations

import ast
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import unconfirmed_review as ur  # noqa: E402
from scripts import unconfirmed_wiring as uw  # noqa: E402
from scripts.common import GitHubError, load_fah_config  # noqa: E402
from scripts.unconfirmed_issue import build_marker  # noqa: E402

CORE = "free-autonomy-harness/fah-core"
PR_REPO = "free-autonomy-harness/fah-core"
MANAGE = "free-autonomy-harness/fah-manage-settings"
HEAD = "a" * 40
Q2_SECRET = "nvapi-" + "Z" * 26


class FakeAPI:
    """Фейковый GitHub-клиент: записывает чтения и мутации (как в wiring)."""

    def __init__(
        self,
        issues: list[dict] | None = None,
        *,
        list_error: Exception | None = None,
        pulls: dict[str, dict | Exception] | None = None,
        statuses: dict[str, list | Exception] | None = None,
        check_runs: dict[str, list | Exception] | None = None,
        post_error: Exception | None = None,
        comment_error: Exception | None = None,
        update_error: Exception | None = None,
        remove_label_error: Exception | None = None,
    ) -> None:
        self.issues = list(issues or [])
        self.list_error = list_error
        self.pulls = pulls or {}
        self.statuses = statuses or {}
        self.check_runs = check_runs or {}
        self.post_error = post_error
        self.comment_error = comment_error
        self.update_error = update_error
        self.remove_label_error = remove_label_error
        self.list_calls: list[tuple[str, dict]] = []
        self.get_paths: list[str] = []
        self.posts: list[tuple[str, dict]] = []
        self.updates: list[tuple[str, int, dict]] = []
        self.comments_added: list[tuple[str, int, str]] = []
        self.ensure_labels: list[tuple[str, str]] = []
        self.removed_labels: list[tuple[str, int, str]] = []
        self.added_labels: list[tuple[str, int, list[str]]] = []
        self.token = "fake-gh-token-value-123"

    # --- чтение ---------------------------------------------------------
    def list_issues(self, repo: str, **kwargs):
        self.list_calls.append((repo, dict(kwargs)))
        if self.list_error is not None:
            raise self.list_error
        return list(self.issues)

    def get(self, path: str, **kwargs):
        self.get_paths.append(path)
        if path.startswith("/repos/") and "/pulls/" in path:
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
            if isinstance(value, dict):
                return value
            return {"total_count": len(value), "check_runs": list(value)}
        if "/issues/" in path and path.rsplit("/", 1)[-1].isdigit():
            number = int(path.rsplit("/", 1)[-1])
            for issue in self.issues:
                if issue.get("number") == number:
                    return issue
            raise GitHubError(404, "Not Found", path)
        raise AssertionError(f"unexpected GET {path}")

    def issue_comments(self, repo: str, number: int):
        return []

    # --- мутации --------------------------------------------------------
    def ensure_label(self, repo: str, name: str, *args, **kwargs) -> None:
        self.ensure_labels.append((repo, name))

    def post(self, path: str, data=None, **kwargs):
        if self.post_error is not None:
            raise self.post_error
        self.posts.append((path, data))
        return {}

    def update_issue(self, repo: str, number: int, **fields):
        if self.update_error is not None:
            raise self.update_error
        self.updates.append((repo, number, dict(fields)))
        for issue in self.issues:
            if issue.get("number") == number:
                if "labels" in fields:
                    issue["labels"] = [{"name": n} for n in fields["labels"]]
                if "state" in fields:
                    issue["state"] = fields["state"]
                    issue["state_reason"] = fields.get("state_reason")
        return {}

    def comment(self, repo: str, number: int, body: str):
        if self.comment_error is not None:
            raise self.comment_error
        self.comments_added.append((repo, number, body))
        return {"id": len(self.comments_added)}

    def add_labels(self, repo: str, number: int, names):
        names = list(names)
        self.added_labels.append((repo, number, names))
        return [{"name": n} for n in names]

    def remove_label(self, repo: str, number: int, name: str):
        if self.remove_label_error is not None:
            self.remove_label_error_used = True
            raise self.remove_label_error
        self.removed_labels.append((repo, number, name))
        return {}

    # --- помощники ------------------------------------------------------
    def dispatch_posts(self) -> list[tuple[str, dict]]:
        return [(p, d) for p, d in self.posts if p.endswith("/dispatches")]

    def all_mutations(self) -> list:
        return [
            self.posts,
            self.updates,
            self.comments_added,
            self.ensure_labels,
            self.removed_labels,
            self.added_labels,
        ]

    def assert_no_mutations(self, case: unittest.TestCase) -> None:
        case.assertEqual(self.posts, [])
        case.assertEqual(self.updates, [])
        case.assertEqual(self.comments_added, [])
        case.assertEqual(self.ensure_labels, [])
        case.assertEqual(self.removed_labels, [])
        case.assertEqual(self.added_labels, [])


def make_issue(
    number: int = 10,
    *,
    marker: str | None = None,
    repo: str = PR_REPO,
    pr: int = 42,
    head: str = HEAD,
    error_class: str = "infra",
    labels: tuple[str, ...] = ("unconfirmed",),
    state: str = "open",
    title: str = "Unconfirmed merge failure",
    body_extra: str = "",
) -> dict:
    if marker is None:
        marker = build_marker(f"{repo}#{pr}", head, error_class)
    return {
        "number": number,
        "title": title,
        "body": f"{marker}\n\n## Unconfirmed merge failure\n{body_extra}",
        "labels": [{"name": name} for name in labels],
        "state": state,
    }


def healthy_pull(number: int = 42, sha: str = HEAD) -> dict:
    return {
        "number": number,
        "state": "open",
        "merged": False,
        "mergeable": True,
        "mergeable_state": "clean",
        "head": {"sha": sha, "ref": "feat/x"},
    }


def failing_pull(number: int = 42, sha: str = HEAD) -> dict:
    return {
        "number": number,
        "state": "open",
        "merged": False,
        "mergeable": False,
        "mergeable_state": "dirty",
        "head": {"sha": sha, "ref": "feat/x"},
    }


def merged_pull(number: int = 42, sha: str = HEAD) -> dict:
    """PR смержен (state=closed, merged=true, merged_at заполнен)."""
    return {
        "number": number,
        "state": "closed",
        "merged": True,
        "merged_at": "2026-12-22T10:00:00Z",
        "mergeable": None,
        "mergeable_state": "unknown",
        "head": {"sha": sha, "ref": "feat/x"},
    }


def closed_unmerged_pull(number: int = 42, sha: str = HEAD) -> dict:
    """PR закрыт без merge (state=closed, merged=false, merged_at=null)."""
    return {
        "number": number,
        "state": "closed",
        "merged": False,
        "merged_at": None,
        "mergeable": None,
        "mergeable_state": "unknown",
        "head": {"sha": sha, "ref": "feat/x"},
    }


def ok_statuses(sha: str = HEAD) -> list[dict]:
    return [
        {"id": 2, "context": "external/verify", "state": "success"},
        {"id": 1, "context": "harness/verify", "state": "success"},
    ]


def ok_review(sha: str = HEAD) -> list[dict]:
    return [
        {
            "id": 100,
            "name": "meta-review",
            "head_sha": sha,
            "status": "completed",
            "conclusion": "success",
            "output": {"title": "meta-review: approve", "summary": "approve"},
        }
    ]


def healthy_api(issues: list[dict] | None = None, **kwargs) -> FakeAPI:
    return FakeAPI(
        issues=issues if issues is not None else [make_issue()],
        pulls={"42": healthy_pull()},
        statuses={HEAD: ok_statuses()},
        check_runs={HEAD: ok_review()},
        **kwargs,
    )


def failing_api(issues: list[dict] | None = None, **kwargs) -> FakeAPI:
    return FakeAPI(
        issues=issues if issues is not None else [make_issue()],
        pulls={"42": failing_pull()},
        statuses={HEAD: ok_statuses()},
        check_runs={HEAD: ok_review()},
        **kwargs,
    )


def chat_response(content: str) -> dict:
    return {
        "choices": [
            {"finish_reason": "stop", "message": {"content": content}}
        ]
    }


def verdict_json(verdict: str, reason: str = "why") -> dict:
    return chat_response(json.dumps({"verdict": verdict, "reason": reason}))


def enabled_env(**extra: str) -> dict[str, str]:
    env = {
        "HARNESS_UNCONFIRMED_REVIEW_ENABLED": "true",
        "NVIDIA_API_KEY_2": Q2_SECRET,
    }
    env.update(extra)
    return env


def config(env: dict[str, str] | None = None, raw: dict | None = None) -> ur.ReviewConfig:
    base = load_fah_config() if raw is None else raw
    cfg = ur.load_config(base, environ=env if env is not None else enabled_env())
    assert cfg.enabled and not cfg.error, cfg.error
    return cfg


class FakePanel:
    """Подмена _post_chat: различает кандидатов и ассемблера по system."""

    def __init__(
        self,
        cfg: ur.ReviewConfig,
        *,
        candidate_replies: list | None = None,
        assembler_reply=None,
        candidate_error: Exception | None = None,
        assembler_error: Exception | None = None,
        candidate_barrier: threading.Barrier | None = None,
    ) -> None:
        self.cfg = cfg
        self.candidate_replies = list(candidate_replies or [])
        self.assembler_reply = assembler_reply
        self.candidate_error = candidate_error
        self.assembler_error = assembler_error
        self.candidate_barrier = candidate_barrier
        self.calls: list[dict] = []
        self._lock = threading.Lock()
        self._candidate_index = 0

    def __call__(self, url, payload, token, timeout):
        system = payload["messages"][0]["content"]
        is_assembler = system == self.cfg.assembler_prompt_text
        with self._lock:
            record = {
                "url": url,
                "payload": payload,
                "token": token,
                "timeout": timeout,
                "role": "assembler" if is_assembler else "candidate",
            }
            self.calls.append(record)
            index = None
            if not is_assembler:
                index = self._candidate_index
                self._candidate_index += 1
        if is_assembler:
            if self.assembler_error is not None:
                raise self.assembler_error
            return self.assembler_reply
        if self.candidate_barrier is not None:
            self.candidate_barrier.wait(timeout=5)
        if self.candidate_error is not None:
            raise self.candidate_error
        reply = self.candidate_replies[index % len(self.candidate_replies)]
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            return reply(record)
        return reply

    def candidate_calls(self) -> list[dict]:
        return [c for c in self.calls if c["role"] == "candidate"]

    def assembler_calls(self) -> list[dict]:
        return [c for c in self.calls if c["role"] == "assembler"]


def run_review(
    api: FakeAPI,
    cfg: ur.ReviewConfig,
    panel: FakePanel,
    *,
    issue_numbers: list[int] | None = None,
):
    out = io.StringIO()
    err = io.StringIO()
    with mock.patch.object(ur, "_post_chat", side_effect=panel), redirect_stdout(
        out
    ), redirect_stderr(err):
        report = ur.run_cycle(api, CORE, cfg, issue_numbers=issue_numbers)
    return report, out.getvalue(), err.getvalue()


class ConfirmTest(unittest.TestCase):
    def test_panel_confirm_applies_confirm_labels(self) -> None:
        api = failing_api()
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("confirm"), verdict_json("confirm")],
            assembler_reply=verdict_json("confirm", "PR unmergeable"),
        )
        report, _out, _err = run_review(api, cfg, panel)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(len(report.outcomes), 1)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.action, "confirm")
        self.assertEqual(outcome.verdict, "confirm")
        self.assertTrue(outcome.mutated)
        self.assertEqual(len(api.updates), 1)
        repo, number, fields = api.updates[0]
        self.assertEqual((repo, number), (CORE, 10))
        self.assertEqual(
            fields["labels"],
            ["confirmed", "harness:task"],
        )
        self.assertNotIn("state", fields)
        self.assertEqual(api.dispatch_posts(), [])
        self.assertEqual(api.removed_labels, [])
        # Аудит-комментарий содержит evidence и вердикт.
        self.assertEqual(len(api.comments_added), 1)
        self.assertIn("confirm", api.comments_added[0][2])
        self.assertIn("Harness2 reviewer verdict=confirm", api.comments_added[0][2])
        # Триггер — лейбл unconfirmed (open).
        self.assertEqual(api.list_calls[0][0], CORE)
        self.assertEqual(api.list_calls[0][1]["labels"], "unconfirmed")
        self.assertEqual(api.list_calls[0][1]["state"], "open")

    def test_confirm_does_not_touch_pr_label(self) -> None:
        api = failing_api()
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("confirm"), verdict_json("confirm")],
            assembler_reply=verdict_json("confirm", "closed PR"),
        )
        run_review(api, cfg, panel)
        # remove_label на PR не вызывался (это только drop).
        for path in api.get_paths:
            self.assertNotIn("/pulls/42/labels", path)


class DropTest(unittest.TestCase):
    def test_panel_drop_closes_redispatches_and_removes_pr_label(self) -> None:
        api = healthy_api()
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("drop"), verdict_json("drop")],
            assembler_reply=verdict_json("drop", "PR healthy on exact head"),
        )
        report, _out, _err = run_review(api, cfg, panel)
        self.assertEqual(report.exit_code, 0)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.action, "drop")
        self.assertTrue(outcome.mutated)
        self.assertTrue(outcome.redispatched)
        self.assertTrue(outcome.pr_label_removed)
        # 1) redispatch PR в merge-гейт (repository_dispatch, НЕ merge).
        dispatches = api.dispatch_posts()
        self.assertEqual(len(dispatches), 1)
        path, payload = dispatches[0]
        self.assertEqual(path, f"/repos/{MANAGE}/dispatches")
        self.assertEqual(payload["event_type"], "producer-complete")
        self.assertEqual(
            payload["client_payload"],
            {"repo": PR_REPO, "repository": PR_REPO, "pr": 42, "head_sha": HEAD},
        )
        # 2) лейблы: dropped добавлен, unconfirmed снят.
        label_updates = [f for _r, _n, f in api.updates if "labels" in f]
        self.assertEqual(label_updates, [{"labels": ["harness:unconfirmed-dropped"]}])
        # 3) закрытие not_planned.
        close_updates = [f for _r, _n, f in api.updates if "state" in f]
        self.assertEqual(
            close_updates, [{"state": "closed", "state_reason": "not_planned"}]
        )
        # 4) ярлык PR снят best-effort.
        self.assertEqual(api.removed_labels, [(PR_REPO, 42, "harness:unconfirmed")])
        # 5) аудит-комментарий.
        self.assertEqual(len(api.comments_added), 1)
        self.assertIn("drop", api.comments_added[0][2])

    def test_drop_redispatch_failure_leaves_issue_untouched(self) -> None:
        api = healthy_api(post_error=GitHubError(500, "boom", "url"))
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("drop"), verdict_json("drop")],
            assembler_reply=verdict_json("drop", "healthy"),
        )
        report, _out, err = run_review(api, cfg, panel)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(api.updates, [])
        self.assertEqual(api.comments_added, [])
        self.assertEqual(api.removed_labels, [])
        self.assertIn("failed", err)


class MergedPrTest(unittest.TestCase):
    """Живой баг #395: смерженный PR не должен уводить issue в confirm/keep."""

    def test_panel_drop_merged_pr_closes_without_redispatch(self) -> None:
        api = FakeAPI(issues=[make_issue()], pulls={"42": merged_pull()})
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("drop"), verdict_json("drop")],
            assembler_reply=verdict_json("drop", "PR merged, issue resolved"),
        )
        report, _out, _err = run_review(api, cfg, panel)
        self.assertEqual(report.exit_code, 0)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.action, "drop")
        self.assertTrue(outcome.mutated)
        self.assertFalse(outcome.redispatched, "merged PR не возвращается в гейт")
        self.assertEqual(api.dispatch_posts(), [])
        label_updates = [f for _r, _n, f in api.updates if "labels" in f]
        self.assertEqual(label_updates, [{"labels": ["harness:unconfirmed-dropped"]}])
        close_updates = [f for _r, _n, f in api.updates if "state" in f]
        self.assertEqual(
            close_updates, [{"state": "closed", "state_reason": "not_planned"}]
        )
        self.assertEqual(api.removed_labels, [(PR_REPO, 42, "harness:unconfirmed")])
        self.assertEqual(len(api.comments_added), 1)
        comment = api.comments_added[0][2]
        self.assertIn("drop", comment)
        self.assertIn("pr_merge_state=merged", comment)
        # Кандидаты/ассемблер видели детерминированное evidence merged.
        candidate = panel.candidate_calls()[0]["payload"]["messages"][1]["content"]
        self.assertIn('"pr_merge_state": "merged"', candidate)
        self.assertIn('"reproduced": false', candidate)

    def test_merged_pr_overrides_panel_keep(self) -> None:
        # Панель сказала keep/confirm, но детерминированный self_check
        # (merged) сильнее: drop без redispatch.
        api = FakeAPI(issues=[make_issue()], pulls={"42": merged_pull()})
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("keep"), verdict_json("keep")],
            assembler_reply=verdict_json("keep", "unclear"),
        )
        report, _out, _err = run_review(api, cfg, panel)
        self.assertEqual(report.outcomes[0].action, "drop")
        self.assertEqual(api.dispatch_posts(), [])
        self.assertEqual(api.updates[-1], (
            CORE, 10, {"state": "closed", "state_reason": "not_planned"}
        ))

    def test_merged_pr_overrides_panel_confirm(self) -> None:
        # Даже если панель сказала confirm, merged PR -> drop, не confirm.
        api = FakeAPI(issues=[make_issue()], pulls={"42": merged_pull()})
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("confirm"), verdict_json("confirm")],
            assembler_reply=verdict_json("confirm", "closed PR"),
        )
        report, _out, _err = run_review(api, cfg, panel)
        self.assertEqual(report.outcomes[0].action, "drop")
        self.assertEqual(report.outcomes[0].verdict, "confirm")
        labels = {item["name"] for item in api.issues[0]["labels"]}
        self.assertNotIn("confirmed", labels)
        self.assertIn("harness:unconfirmed-dropped", labels)
        self.assertEqual(api.dispatch_posts(), [])

    def test_merged_pr_second_run_is_noop(self) -> None:
        api = FakeAPI(issues=[make_issue()], pulls={"42": merged_pull()})
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("drop"), verdict_json("drop")],
            assembler_reply=verdict_json("drop", "merged"),
        )
        first, _o, _e = run_review(api, cfg, panel)
        self.assertEqual(first.outcomes[0].action, "drop")
        mutations = list(api.all_mutations())
        calls = len(panel.calls)
        second, _o, _e = run_review(api, cfg, panel)
        self.assertEqual(second.outcomes[0].action, "noop")
        self.assertEqual(api.all_mutations(), mutations)
        self.assertEqual(len(panel.calls), calls, "noop до self_check/LLM")

    def test_closed_unmerged_pr_keeps_without_mutations(self) -> None:
        # PR закрыт без merge: даже если панель сказала confirm, детермини-
        # рованный pr_merge_state=closed_unmerged сильнее -> keep, ноль
        # мутаций (confirm по закрытому без merge PR запрещён).
        api = FakeAPI(issues=[make_issue()], pulls={"42": closed_unmerged_pull()})
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("confirm"), verdict_json("confirm")],
            assembler_reply=verdict_json("confirm", "closed PR"),
        )
        report, _out, _err = run_review(api, cfg, panel)
        self.assertEqual(report.outcomes[0].action, "keep")
        self.assertEqual(report.outcomes[0].verdict, "confirm")
        api.assert_no_mutations(self)
        # Кандидат видел детерминированное evidence closed_unmerged.
        candidate = panel.candidate_calls()[0]["payload"]["messages"][1]["content"]
        self.assertIn('"pr_merge_state": "closed_unmerged"', candidate)
        self.assertIn('"reproduced": null', candidate)

    def test_closed_unmerged_pr_drop_verdict_still_keep(self) -> None:
        # И drop-вердикт панели не превращает closed-без-merge в закрытие:
        # нечего мержить, но и «здоров» утверждать нельзя -> keep.
        api = FakeAPI(issues=[make_issue()], pulls={"42": closed_unmerged_pull()})
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("drop"), verdict_json("drop")],
            assembler_reply=verdict_json("drop", "closed"),
        )
        report, _out, _err = run_review(api, cfg, panel)
        self.assertEqual(report.outcomes[0].action, "keep")
        api.assert_no_mutations(self)

    def test_closed_unmerged_prompt_keep_contract_in_prompt_text(self) -> None:
        prompt = (ROOT / "scripts/prompts/unconfirmed_review_prompt.md").read_text(
            encoding="utf-8"
        )
        # confirm — только открытый PR; merged/healthy -> drop;
        # closed без merge -> keep.
        self.assertIn("PR ОТКРЫТ", prompt)
        self.assertIn("смержен", prompt)
        self.assertIn("закрыт БЕЗ merge", prompt)
        self.assertIn("closed_unmerged", prompt)
        self.assertIn("pr_merge_state=merged", prompt)
        self.assertIn("keep", prompt)
        for verdict in ('"confirm"', '"drop"', '"keep"'):
            self.assertIn(verdict, prompt)
        # Противоречия старого промпта удалены: «closed/merged» больше не confirm.
        self.assertNotIn("PR закрыт/смержен", prompt)
        self.assertNotIn("закрыт/смержен или head ушёл", prompt)

    def test_verdict_to_verification_carries_pr_merge_state(self) -> None:
        cfg = config()
        panel = ur.PanelResult(verdict="keep", assembler_verdict="keep")
        merged = ur.verdict_to_verification(
            "keep", panel, {"reproduced": False, "pr_merge_state": "merged",
                            "evidence": "PR merged"}, cfg
        )
        self.assertEqual(merged["pr_merge_state"], "merged")
        self.assertEqual(merged["reproduced"], None)
        self.assertIs(merged["has_merge_access"], True)
        self.assertIn("pr_merge_state=merged", merged["evidence"])
        closed = ur.verdict_to_verification(
            "confirm", panel,
            {"reproduced": None, "pr_merge_state": "closed_unmerged",
             "evidence": "closed without merge"}, cfg
        )
        self.assertEqual(closed["pr_merge_state"], "closed_unmerged")
        # Открытый здоровый PR: поля нет — решение по reproduced панели.
        healthy = ur.verdict_to_verification(
            "drop", panel, {"reproduced": False, "evidence": "healthy"}, cfg
        )
        self.assertNotIn("pr_merge_state", healthy)
        self.assertIs(healthy["reproduced"], False)
        # Неизвестный/мусорный pr_merge_state отбрасывается (fail-closed:
        # решение по reproduced, как для открытого PR).
        bogus = ur.verdict_to_verification(
            "drop", panel,
            {"reproduced": False, "pr_merge_state": "bogus value",
             "evidence": "healthy"}, cfg
        )
        self.assertNotIn("pr_merge_state", bogus)
        self.assertNotIn("bogus", bogus["evidence"])
        self.assertIs(bogus["reproduced"], False)


class KeepAndFailClosedTest(unittest.TestCase):
    def _assert_zero_mutations(
        self, panel: FakePanel, api: FakeAPI, raw_cfg=None, *, exit_code: int = 0
    ) -> None:
        cfg = raw_cfg or config()
        report, out, err = run_review(api, cfg, panel)
        api.assert_no_mutations(self)
        self.assertEqual(report.scanned, 1)
        self.assertEqual(report.exit_code, exit_code)
        self.assertEqual(report.outcomes[0].action, "keep")
        self.assertNotIn("Traceback", out + err)
        return report

    def test_keep_verdict_no_mutations(self) -> None:
        api = healthy_api()
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("keep"), verdict_json("keep")],
            assembler_reply=verdict_json("keep", "uncertain"),
        )
        report = self._assert_zero_mutations(panel, api, cfg)
        self.assertEqual(report.outcomes[0].verdict, "keep")
        self.assertFalse(report.outcomes[0].mutated)

    def test_garbage_candidate_and_assembler_no_mutations(self) -> None:
        api = failing_api()
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[chat_response("not json at all"), chat_response("{]")],
            assembler_reply=verdict_json("confirm", "should not be called"),
        )
        report = self._assert_zero_mutations(panel, api, cfg, exit_code=1)
        self.assertEqual(len(panel.assembler_calls()), 0)
        self.assertEqual(report.outcomes[0].verdict, "keep")
        self.assertTrue(report.outcomes[0].error)

    def test_candidates_valid_but_assembler_garbage_fail_closed_keep(self) -> None:
        # Оба кандидата confirm, но ассемблер вернул мусор -> keep, НЕ plurality.
        api = failing_api()
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("confirm"), verdict_json("confirm")],
            assembler_reply=chat_response('{"verdict": "confirm"'),  # нет reason/битый
        )
        report = self._assert_zero_mutations(panel, api, cfg, exit_code=1)
        self.assertEqual(len(panel.assembler_calls()), 1)
        self.assertEqual(report.outcomes[0].verdict, "keep")
        self.assertIn("keep", report.outcomes[0].reason)
        self.assertTrue(report.outcomes[0].error)

    def test_assembler_exception_fail_closed_keep(self) -> None:
        api = healthy_api()
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("drop"), verdict_json("drop")],
            assembler_error=ur.ReviewError("LLM API 503: unavailable"),
        )
        report = self._assert_zero_mutations(panel, api, cfg, exit_code=1)
        self.assertEqual(report.outcomes[0].verdict, "keep")

    def test_candidate_exception_but_other_valid_uses_assembler(self) -> None:
        api = healthy_api()
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[
                ur.ReviewError("LLM API 500: boom"),
                verdict_json("drop"),
            ],
            assembler_reply=verdict_json("drop", "healthy"),
        )
        report, _out, _err = run_review(api, cfg, panel)
        self.assertEqual(report.outcomes[0].action, "drop")
        # Ассемблер видел только валидного кандидата.
        asm_user = panel.assembler_calls()[0]["payload"]["messages"][1]["content"]
        self.assertIn('"candidate": 2', asm_user)
        self.assertNotIn('"candidate": 1', asm_user)

    def test_unknown_verdict_value_rejected(self) -> None:
        self.assertIsNone(ur.parse_verdict('{"verdict": "approve", "reason": "x"}'))
        self.assertIsNone(ur.parse_verdict('{"verdict": "confirm"}'))
        self.assertIsNone(
            ur.parse_verdict('{"verdict": "confirm", "reason": [], "x": 1}')
        )
        self.assertIsNone(ur.parse_verdict(""))
        self.assertEqual(
            ur.parse_verdict('```json\n{"verdict": "Drop", "reason": "ok"}\n```'),
            ("drop", "ok"),
        )

    def test_self_check_error_keeps_without_panel_calls(self) -> None:
        api = FakeAPI(
            issues=[make_issue()],
            pulls={"42": GitHubError(500, "boom", "url")},
        )
        cfg = config()
        panel = FakePanel(cfg, candidate_replies=[verdict_json("confirm")])
        report, _out, _err = run_review(api, cfg, panel)
        self.assertEqual(panel.calls, [])
        api.assert_no_mutations(self)
        self.assertEqual(report.outcomes[0].action, "keep")
        self.assertEqual(report.outcomes[0].verdict, "")

    def test_garbage_marker_no_llm_no_mutations(self) -> None:
        issue = make_issue()
        issue["body"] = "no marker here"
        api = healthy_api(issues=[issue])
        cfg = config()
        panel = FakePanel(cfg, candidate_replies=[verdict_json("confirm")])
        report, _out, _err = run_review(api, cfg, panel)
        self.assertEqual(panel.calls, [])
        self.assertEqual(api.get_paths, [])
        api.assert_no_mutations(self)
        self.assertEqual(report.outcomes[0].action, "noop")

    def test_without_unconfirmed_label_noop_before_network(self) -> None:
        api = healthy_api(issues=[make_issue(labels=("confirmed",))])
        cfg = config()
        panel = FakePanel(cfg, candidate_replies=[verdict_json("confirm")])
        report, _out, _err = run_review(api, cfg, panel)
        self.assertEqual(panel.calls, [])
        self.assertEqual(api.get_paths, [])
        api.assert_no_mutations(self)
        self.assertEqual(report.outcomes[0].action, "noop")

    def test_owner_class_no_llm_no_mutations(self) -> None:
        api = healthy_api(issues=[make_issue(error_class="owner")])
        cfg = config()
        panel = FakePanel(cfg, candidate_replies=[verdict_json("confirm")])
        report, _out, _err = run_review(api, cfg, panel)
        self.assertEqual(panel.calls, [])
        self.assertEqual(api.get_paths, [])
        api.assert_no_mutations(self)
        self.assertEqual(report.outcomes[0].action, "keep")

    def test_duplicate_issue_after_confirm_becomes_noop(self) -> None:
        api = failing_api()
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("confirm"), verdict_json("confirm")],
            assembler_reply=verdict_json("confirm", "unmergeable"),
        )
        first, _o, _e = run_review(api, cfg, panel)
        self.assertEqual(first.outcomes[0].action, "confirm")
        updates_after_first = list(api.updates)
        calls_after_first = len(panel.calls)
        second, _o, _e = run_review(api, cfg, panel)
        self.assertEqual(second.outcomes[0].action, "noop")
        self.assertEqual(api.updates, updates_after_first)
        self.assertEqual(len(panel.calls), calls_after_first)


class PanelContractTest(unittest.TestCase):
    def test_candidate_prompt_identical_and_parallel(self) -> None:
        barrier = threading.Barrier(2)
        api = failing_api()
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("confirm"), verdict_json("confirm")],
            assembler_reply=verdict_json("confirm", "ok"),
            candidate_barrier=barrier,
        )
        report, _out, _err = run_review(api, cfg, panel)
        self.assertEqual(report.outcomes[0].action, "confirm")
        candidates = panel.candidate_calls()
        self.assertEqual(len(candidates), 2)
        # Barrier(2) пройден обоими: кандидаты реально стартовали параллельно
        # (иначе первый получил бы BrokenBarrierError и выбыл бы из панели).
        self.assertEqual(len(report.outcomes[0].candidates), 2)
        # Один и тот же system и user промпт у A и B.
        self.assertEqual(
            candidates[0]["payload"]["messages"],
            candidates[1]["payload"]["messages"],
        )
        self.assertEqual(candidates[0]["timeout"], 60.0)
        # Промпты — из файлов, а не из кода.
        system = candidates[0]["payload"]["messages"][0]["content"]
        self.assertEqual(system, cfg.prompt_text)
        self.assertEqual(
            system,
            (ROOT / "scripts/prompts/unconfirmed_review_prompt.md")
            .read_text(encoding="utf-8")
            .strip(),
        )

    def test_assembler_gets_own_prompt_and_candidates_as_untrusted_data(self) -> None:
        api = failing_api()
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[
                verdict_json("drop", "cand A says drop"),
                verdict_json("drop", "cand B says drop"),
            ],
            assembler_reply=verdict_json("confirm", "assembled own verdict"),
        )
        report, _out, _err = run_review(api, cfg, panel)
        asm = panel.assembler_calls()
        self.assertEqual(len(asm), 1)
        system = asm[0]["payload"]["messages"][0]["content"]
        user = asm[0]["payload"]["messages"][1]["content"]
        self.assertEqual(system, cfg.assembler_prompt_text)
        self.assertIn("ассемблер", system.lower())
        self.assertNotEqual(
            system, panel.candidate_calls()[0]["payload"]["messages"][0]["content"]
        )
        # Вердикты кандидатов — данные, помеченные как недоверенные.
        self.assertIn("недоверенные", user.lower())
        self.assertIn("cand A says drop", user)
        self.assertIn("cand B says drop", user)
        self.assertIn('"verdict": "drop"', user)
        self.assertEqual(asm[0]["timeout"], 60.0)

    def test_assembler_own_verdict_overrides_candidates(self) -> None:
        # Кандидаты оба drop, ассемблер синтезировал confirm -> confirm.
        api = failing_api()
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("drop"), verdict_json("drop")],
            assembler_reply=verdict_json("confirm", "own synthesis"),
        )
        report, _out, _err = run_review(api, cfg, panel)
        self.assertEqual(report.outcomes[0].verdict, "confirm")
        self.assertEqual(report.outcomes[0].assembler_verdict, "confirm")
        self.assertEqual(
            [item[1] for item in report.outcomes[0].candidates], ["drop", "drop"]
        )
        self.assertEqual(report.outcomes[0].action, "confirm")
        label_updates = [f for _r, _n, f in api.updates if "labels" in f]
        self.assertEqual(label_updates, [{"labels": ["confirmed", "harness:task"]}])

    def test_assembler_keep_overrides_candidates_confirm(self) -> None:
        api = failing_api()
        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("confirm"), verdict_json("confirm")],
            assembler_reply=verdict_json("keep", "not sure"),
        )
        report, _out, _err = run_review(api, cfg, panel)
        api.assert_no_mutations(self)
        self.assertEqual(report.outcomes[0].action, "keep")

    def test_candidate_models_from_config_aliases_no_literals(self) -> None:
        raw = load_fah_config()
        raw = json.loads(json.dumps(raw))  # глубокая копия
        raw["models"]["alpha"] = {
            "provider": "nvidia",
            "base_url": "https://example.invalid/v1",
            "key_env": "NVIDIA_API_KEY_2",
            "model": "vendor/alpha-model",
            "timeout": 30,
            "queue": "service",
        }
        raw["models"]["beta"] = {
            "provider": "nvidia",
            "base_url": "https://example.invalid/v1",
            "key_env": "NVIDIA_API_KEY_2",
            "model": "vendor/beta-model",
            "timeout": 30,
            "queue": "service",
        }
        raw["unconfirmed"]["review"]["candidate_models"] = ["alpha", "beta"]
        raw["unconfirmed"]["review"]["assembler_model"] = "beta"
        raw["unconfirmed"]["review"]["candidates"] = 2
        raw["unconfirmed"]["review"]["candidate_timeout_seconds"] = 17
        cfg = config(env=enabled_env(), raw=raw)
        self.assertEqual(cfg.candidate_models, ("alpha", "beta"))
        self.assertEqual(cfg.assembler_model, "beta")
        self.assertEqual(cfg.candidate_timeout_seconds, 17)
        api = failing_api()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("confirm"), verdict_json("confirm")],
            assembler_reply=verdict_json("confirm", "ok"),
        )
        run_review(api, cfg, panel)
        models = sorted(c["payload"]["model"] for c in panel.candidate_calls())
        self.assertEqual(models, ["vendor/alpha-model", "vendor/beta-model"])
        asm = panel.assembler_calls()[0]
        self.assertEqual(asm["payload"]["model"], "vendor/beta-model")
        self.assertEqual(asm["url"], "https://example.invalid/v1/chat/completions")
        self.assertEqual(asm["timeout"], 17.0)
        self.assertEqual(asm["token"], Q2_SECRET)
        # Ключ ушёл в Authorization, но не в промпт/лог.
        self.assertNotIn(Q2_SECRET, json.dumps(asm["payload"]))

    def test_env_candidates_and_models_override(self) -> None:
        raw = load_fah_config()
        env = enabled_env(
            HARNESS_UNCONFIRMED_REVIEW_CANDIDATES="3",
            HARNESS_UNCONFIRMED_REVIEW_TIMEOUT="9",
            HARNESS_UNCONFIRMED_REVIEW_MODELS="snap",
            HARNESS_UNCONFIRMED_REVIEW_ASSEMBLER_MODEL="snap",
        )
        cfg = ur.load_config(raw, environ=env)
        self.assertTrue(cfg.enabled, cfg.error)
        self.assertEqual(cfg.candidates, 3)
        self.assertEqual(cfg.candidate_timeout_seconds, 9)
        self.assertEqual(cfg.candidate_models, ("snap",))
        api = failing_api()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("confirm")] * 3,
            assembler_reply=verdict_json("confirm", "ok"),
        )
        report, _o, _e = run_review(api, cfg, panel)
        self.assertEqual(len(panel.candidate_calls()), 3)
        self.assertEqual(panel.candidate_calls()[0]["timeout"], 9.0)
        self.assertEqual(report.outcomes[0].action, "confirm")


class ConfigTest(unittest.TestCase):
    def test_real_config_enabled_by_default(self) -> None:
        raw = load_fah_config()
        review = raw["unconfirmed"]["review"]
        self.assertIs(review["enabled"], True)
        self.assertEqual(review["candidates"], 2)
        cfg = ur.load_config(raw, environ={})
        self.assertTrue(cfg.enabled, cfg.error)
        self.assertEqual(cfg.error, "")
        self.assertTrue(cfg.active)
        # Публичный путь загрузчика (config=None, пустой env) — тоже enabled.
        with mock.patch.dict(os.environ, {}, clear=True):
            public = ur.load_config()
        self.assertTrue(public.enabled, public.error)
        self.assertTrue(public.active)

    def test_empty_env_falls_back_to_config_enabled(self) -> None:
        raw = load_fah_config()
        for env in (
            {},
            {"HARNESS_UNCONFIRMED_REVIEW_ENABLED": ""},
            {"HARNESS_UNCONFIRMED_REVIEW_ENABLED": "   "},
        ):
            with self.subTest(env=env):
                cfg = ur.load_config(raw, environ=env)
                self.assertTrue(cfg.enabled, cfg.error)
                self.assertEqual(cfg.error, "")
                self.assertTrue(cfg.active)

    def test_section_present_enabled_env(self) -> None:
        cfg = ur.load_config(load_fah_config(), environ=enabled_env())
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.error, "")
        self.assertEqual(cfg.candidates, 2)
        self.assertEqual(cfg.candidate_models, ("snap",))
        self.assertEqual(cfg.assembler_model, "snap")
        self.assertEqual(cfg.candidate_timeout_seconds, 60)
        self.assertIn("snap", cfg.routes)
        route = cfg.routes["snap"]
        self.assertTrue(route.base_url.startswith("https://"))
        self.assertTrue(route.model)
        self.assertEqual(route.queue, "service")
        self.assertTrue(cfg.prompt_text)
        self.assertTrue(cfg.assembler_prompt_text)
        self.assertNotEqual(cfg.prompt_text, cfg.assembler_prompt_text)

    def test_missing_section_disabled_without_error(self) -> None:
        cfg = ur.load_config({"owner": "o", "repos": {"core": "c"}}, environ={})
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.error, "")

    def test_garbage_config_fail_closed_disabled(self) -> None:
        base = load_fah_config()
        samples = [
            "unconfirmed: nope",
            {"unconfirmed": {"review": "nope"}},
            {"unconfirmed": {"review": {"enabled": "maybe"}}},
            {"unconfirmed": {"review": {"enabled": True, "candidates": "x"}}},
            {"unconfirmed": {"review": {"enabled": True, "candidates": 1}}},
            {"unconfirmed": {"review": {"enabled": True, "candidate_models": "snap"}}},
            {"unconfirmed": {"review": {"enabled": True, "candidate_models": []}}},
            {"unconfirmed": {"review": {"enabled": True, "candidate_models": ["nope"]}}},
            {"unconfirmed": {"review": {"enabled": True, "assembler_model": "nope"}}},
            {"unconfirmed": {"review": {"enabled": True, "assembler_model": ""}}},
            {"unconfirmed": {"review": {"enabled": True, "candidate_timeout_seconds": 0}}},
            {"unconfirmed": {"review": {"enabled": True, "temperature": 9}}},
            {"unconfirmed": {"review": {"enabled": True, "prompt_path": "nope.md"}}},
            {
                "unconfirmed": {
                    "review": {"enabled": True, "assembler_prompt_path": "nope.md"}
                }
            },
        ]
        for raw in samples:
            with self.subTest(raw=raw):
                cfg = ur.load_config(raw, environ=enabled_env())
                self.assertFalse(cfg.enabled)
                self.assertTrue(cfg.error)
                # Секреты в ошибке не светятся.
                self.assertNotIn(Q2_SECRET, cfg.error)
                report = ur.run_cycle(FakeAPI(), CORE, cfg)
                self.assertTrue(report.disabled)
                self.assertTrue(report.fatal_error)
                self.assertEqual(report.outcomes, [])

    def test_garbage_env_fail_closed(self) -> None:
        raw = load_fah_config()
        for env in (
            {"HARNESS_UNCONFIRMED_REVIEW_ENABLED": "junk"},
            {"HARNESS_UNCONFIRMED_REVIEW_ENABLED": "truee"},
            enabled_env(HARNESS_UNCONFIRMED_REVIEW_CANDIDATES="0"),
            enabled_env(HARNESS_UNCONFIRMED_REVIEW_CANDIDATES="abc"),
            enabled_env(HARNESS_UNCONFIRMED_REVIEW_TIMEOUT="-1"),
            enabled_env(HARNESS_UNCONFIRMED_REVIEW_MODELS="missing"),
            enabled_env(HARNESS_UNCONFIRMED_REVIEW_ASSEMBLER_MODEL="missing"),
            enabled_env(HARNESS_UNCONFIRMED_REVIEW_PROMPT_PATH="missing.md"),
        ):
            with self.subTest(env=env):
                cfg = ur.load_config(raw, environ=env)
                self.assertFalse(cfg.enabled)
                self.assertTrue(cfg.error)

    def test_env_disabled_beats_config(self) -> None:
        raw = load_fah_config()
        raw = json.loads(json.dumps(raw))
        raw["unconfirmed"]["review"]["enabled"] = True
        for value in ("false", "0"):
            with self.subTest(value=value):
                cfg = ur.load_config(
                    raw, environ={"HARNESS_UNCONFIRMED_REVIEW_ENABLED": value}
                )
                self.assertFalse(cfg.enabled)
                self.assertEqual(cfg.error, "")
                self.assertFalse(cfg.active)

    def test_no_model_literals_or_repo_literals_in_module(self) -> None:
        source = (ROOT / "scripts" / "unconfirmed_review.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        # Только исполняемые строковые литералы (docstring/комментарии не код).
        code_docstrings = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        }
        literals = [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in code_docstrings
        ]
        joined = "\n".join(literals)
        for forbidden in (
            "nemotron",
            "integrate.api.nvidia.com",
            "nvidia/",
            "free-autonomy-harness/",
            "fah-manage-settings",
            "harness:unconfirmed-dropped",
            "harness:task",
        ):
            self.assertNotIn(forbidden, joined)
        # Промпты не вшиты в код: тексты только в файлах scripts/prompts/.
        self.assertNotIn("Ты — независимый ревьюер", source)
        self.assertNotIn("Ты — ассемблер", source)
        # Модели/лимиты/лейблы берутся из конфига: имя файла промпта — дефолт
        # пути, а не текст промпта.
        self.assertIn("scripts/prompts/unconfirmed_review_prompt.md", joined)

    def test_config_has_review_subsection_with_comments(self) -> None:
        raw = load_fah_config()
        review = raw["unconfirmed"]["review"]
        self.assertEqual(
            set(review),
            {
                "enabled",
                "candidates",
                "candidate_models",
                "assembler_model",
                "candidate_timeout_seconds",
                "temperature",
                "max_output_tokens",
                "truncation_retries",
                "truncation_retry_context_limit",
                "prompt_path",
                "assembler_prompt_path",
            },
        )
        text = (ROOT / "fah.config.yml").read_text(encoding="utf-8")
        self.assertIn("HARNESS_UNCONFIRMED_REVIEW_ENABLED", text)
        self.assertIn("HARNESS_UNCONFIRMED_REVIEW_MODELS", text)
        # Модели в секции — только alias'ы из models: (без литералов).
        models = raw["models"]
        for alias in [*review["candidate_models"], review["assembler_model"]]:
            self.assertIn(alias, models)
        self.assertEqual(models["snap"]["queue"], "service")


class RedactionTest(unittest.TestCase):
    def test_token_not_leaked_in_logs_or_errors(self) -> None:
        api = failing_api()

        def boom(record):
            raise ur.ReviewError(f"LLM API 401: bad key {Q2_SECRET}")

        cfg = config()
        panel = FakePanel(
            cfg,
            candidate_replies=[boom, verdict_json("confirm")],
            assembler_reply=verdict_json("confirm", f"leak? {Q2_SECRET}"),
        )
        report, out, err = run_review(api, cfg, panel)
        self.assertNotIn(Q2_SECRET, out)
        self.assertNotIn(Q2_SECRET, err)
        for _repo, _num, body in api.comments_added:
            self.assertNotIn(Q2_SECRET, body)
        # Причина ассемблера тоже замаскирована.
        self.assertNotIn(Q2_SECRET, report.outcomes[0].reason)

    def test_http_error_redacts_token(self) -> None:
        import urllib.error

        err = urllib.error.HTTPError(
            "https://example.invalid/chat/completions",
            401,
            "Unauthorized",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(f"invalid key {Q2_SECRET}".encode()),
        )
        with mock.patch.object(ur.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(ur.ReviewError) as ctx:
                ur._post_chat("https://example.invalid", {}, Q2_SECRET, 5.0)
        self.assertNotIn(Q2_SECRET, str(ctx.exception))
        self.assertIn("401", str(ctx.exception))

    def test_missing_key_candidate_fails_without_network(self) -> None:
        raw = load_fah_config()
        cfg = ur.load_config(
            raw,
            environ={
                "HARNESS_UNCONFIRMED_REVIEW_ENABLED": "true",
                # Q2-ключ не задан -> кандидаты недоступны.
            },
        )
        self.assertTrue(cfg.enabled, cfg.error)
        api = failing_api()
        panel = FakePanel(cfg, candidate_replies=[verdict_json("confirm")])
        report, _out, err = run_review(api, cfg, panel)
        self.assertEqual(panel.calls, [])
        api.assert_no_mutations(self)
        self.assertEqual(report.outcomes[0].verdict, "keep")
        self.assertEqual(report.exit_code, 1)
        self.assertIn("NVIDIA", err)
        self.assertIn("Q2", err)

    def test_select_key_rejects_foreign_queue_alias(self) -> None:
        cfg = ur.load_config(
            load_fah_config(),
            environ={"NVIDIA_API_KEY": "nvapi-" + "Q" * 26},
        )
        self.assertTrue(cfg.enabled, cfg.error)
        review_cfg = config(env=enabled_env(), raw=load_fah_config())
        route = review_cfg.routes["snap"]
        self.assertEqual(ur.select_key(review_cfg, route, 0), "NVIDIA_API_KEY_2")
        with self.assertRaises(ur.ReviewError):
            ur.select_key(
                review_cfg,
                ur.ModelRoute(
                    alias="x",
                    base_url="https://e.invalid/v1",
                    model="m",
                    key_env="NVIDIA_API_KEY_2",
                    queue="issue",
                ),
                0,
            )


class MainTest(unittest.TestCase):
    def test_main_disabled_returns_zero_without_repo_env(self) -> None:
        out = io.StringIO()
        with mock.patch.dict(
            os.environ, {"HARNESS_UNCONFIRMED_REVIEW_ENABLED": "false"}, clear=True
        ), redirect_stdout(out):
            code = ur.main([])
        self.assertEqual(code, 0)
        self.assertIn("disabled", out.getvalue())

    def test_main_enabled_runs_cycle(self) -> None:
        api = failing_api()
        cfg = config()
        env = {
            "GITHUB_REPOSITORY": CORE,
            "HARNESS_UNCONFIRMED_REVIEW_ENABLED": "true",
            "NVIDIA_API_KEY_2": Q2_SECRET,
        }
        out = io.StringIO()
        panel = FakePanel(
            cfg,
            candidate_replies=[verdict_json("confirm"), verdict_json("confirm")],
            assembler_reply=verdict_json("confirm", "unmergeable"),
        )
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            ur, "load_config", return_value=cfg
        ), mock.patch.object(ur, "GitHub", return_value=api), mock.patch.object(
            ur, "_post_chat", side_effect=panel
        ), redirect_stdout(out):
            code = ur.main([])
        self.assertEqual(code, 0)
        self.assertEqual(len(api.updates), 1)
        self.assertIn("scanned=1", out.getvalue())

    def test_main_garbage_config_returns_one(self) -> None:
        raw = load_fah_config()
        with mock.patch.object(
            ur, "load_config", return_value=ur.load_config({"unconfirmed": 1}, {})
        ):
            err = io.StringIO()
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                code = ur.main([])
        self.assertEqual(code, 1)
        self.assertIn("disabled", err.getvalue())

    def test_issue_cli_argument_processes_single_issue(self) -> None:
        issue = make_issue(number=10)
        other = make_issue(number=11, pr=43)
        api = failing_api(issues=[other, issue])
        cfg = config()
        panel = FakePanel(cfg, candidate_replies=[verdict_json("confirm")])
        report, _out, _err = run_review(api, cfg, panel, issue_numbers=[10])
        self.assertEqual(report.scanned, 1)
        self.assertEqual(report.outcomes[0].issue, 10)
        self.assertEqual(api.list_calls, [])
        self.assertIn(f"/repos/{CORE}/issues/10", api.get_paths)

    def test_list_error_is_fatal(self) -> None:
        api = FakeAPI(list_error=GitHubError(500, "boom", "url"))
        cfg = config()
        panel = FakePanel(cfg, candidate_replies=[verdict_json("confirm")])
        report, _out, err = run_review(api, cfg, panel)
        self.assertEqual(report.exit_code, 1)
        self.assertTrue(report.fatal_error)
        self.assertIn("boom", err)


class WorkflowTest(unittest.TestCase):
    WF = ROOT / ".github" / "workflows" / "unconfirmed-review.yml"

    def setUp(self) -> None:
        self.text = self.WF.read_text(encoding="utf-8")
        self.doc = yaml.safe_load(self.text)
        self.on = self.doc.get("on", self.doc.get(True, {}))
        self.job = self.doc["jobs"]["unconfirmed-review"]

    def test_triggers_include_cron_manual_and_repository_dispatch(self) -> None:
        self.assertTrue(self.on.get("schedule"))
        self.assertIn("workflow_dispatch", self.on)
        self.assertEqual(
            self.on.get("repository_dispatch", {}).get("types"), ["unconfirmed-review"]
        )
        self.assertNotIn("pull_request", self.on)

    def test_job_guarded_on_main_for_dispatch(self) -> None:
        condition = str(self.job.get("if") or "")
        self.assertIn("github.ref == 'refs/heads/main'", condition)
        self.assertIn("github.event_name != 'workflow_dispatch'", condition)

    def test_permissions_minimal_and_scoped_to_job(self) -> None:
        self.assertEqual(self.doc["permissions"], {"contents": "read"})
        self.assertEqual(
            self.job["permissions"], {"contents": "read", "issues": "write"}
        )

    def test_step_runs_review_script_with_token_and_allowlist_keys(self) -> None:
        steps = self.job["steps"]
        runs = [
            s for s in steps if "scripts/unconfirmed_review.py" in (s.get("run") or "")
        ]
        self.assertEqual(len(runs), 1)
        env = runs[0]["env"]
        self.assertEqual(env["GH_TOKEN"], "${{ steps.app.outputs.token }}")
        self.assertEqual(env["GITHUB_REPOSITORY"], "${{ github.repository }}")
        self.assertIn("HARNESS_UNCONFIRMED_REVIEW_ENABLED", env)
        self.assertEqual(env["NVIDIA_API_KEY"], "${{ secrets.NVIDIA_API_KEY }}")
        self.assertEqual(env["NVIDIA_API_KEY_2"], "${{ secrets.NVIDIA_API_KEY_2 }}")
        # Никаких toJSON(secrets)/pull_request/наследования всех секретов.
        non_comment = "\n".join(
            line.split("#", 1)[0] for line in self.text.splitlines()
        )
        self.assertNotIn("toJSON(secrets)", non_comment)
        self.assertNotIn("SUBQ_API_KEY", non_comment)
        self.assertNotIn("secrets: inherit", non_comment)
        # App token шаг как в unconfirmed.yml.
        tokens = [s for s in steps if "create-github-app-token" in str(s.get("uses"))]
        self.assertEqual(len(tokens), 1)

    def test_workflow_passes_check_config(self) -> None:
        from scripts.check_config import check_workflow_yaml

        check_workflow_yaml(self.text)

    # --- ручной one-shot запуск (workflow_dispatch inputs) ---

    def _panel_step(self) -> dict:
        steps = self.job["steps"]
        runs = [
            s for s in steps if "scripts/unconfirmed_review.py" in (s.get("run") or "")
        ]
        self.assertEqual(len(runs), 1)
        return runs[0]

    def test_dispatch_inputs_have_safe_defaults(self) -> None:
        inputs = self.on["workflow_dispatch"]["inputs"]
        self.assertEqual(set(inputs), {"issue_number", "force_enable"})
        issue = inputs["issue_number"]
        self.assertEqual(issue["type"], "string")
        self.assertIs(issue["required"], False)
        self.assertEqual(issue["default"], "")
        force = inputs["force_enable"]
        self.assertEqual(force["type"], "boolean")
        self.assertIs(force["required"], False)
        self.assertIs(force["default"], False)
        # Комментарий фиксирует one-shot семантику и неизменность дефолтов.
        for phrase in ("ОДНОРАЗОВЫЙ", "workflow_dispatch", "schedule",
                       "repository_dispatch", "force_enable"):
            self.assertIn(phrase, self.text)

    def test_force_enable_env_expression_gated_on_dispatch(self) -> None:
        env = self._panel_step()["env"]
        expr = env["HARNESS_UNCONFIRMED_REVIEW_ENABLED"]
        # Строгое выражение: force только при event_name == workflow_dispatch
        # и inputs.force_enable; иначе fallback на vars, затем '' (config).
        self.assertEqual(
            expr,
            "${{ (github.event_name == 'workflow_dispatch' && inputs.force_enable)"
            " && 'true' || vars.HARNESS_UNCONFIRMED_REVIEW_ENABLED || '' }}",
        )
        # Гейт по event_name стоит ДО inputs.force_enable: для schedule и
        # repository_dispatch ветка force недостижима.
        gate_pos = expr.index("github.event_name == 'workflow_dispatch'")
        force_pos = expr.index("inputs.force_enable")
        vars_pos = expr.index("vars.HARNESS_UNCONFIRMED_REVIEW_ENABLED")
        self.assertLess(gate_pos, force_pos)
        self.assertLess(force_pos, vars_pos)
        self.assertIn("&& 'true' ||", expr)
        self.assertTrue(expr.endswith("|| '' }}"))
        # Дефолт force_enable=false -> выражение падает в vars/config.
        self.assertIs(self.on["workflow_dispatch"]["inputs"]["force_enable"]["default"], False)

    def test_issue_number_env_only_from_dispatch_and_never_in_run(self) -> None:
        step = self._panel_step()
        env = step["env"]
        # U6 deadlock fix: добавлена ветка issues event (номер issue из
        # события); workflow_dispatch-ветка и пустой fallback сохранены.
        self.assertEqual(
            env["ISSUE_NUMBER"],
            "${{ (github.event_name == 'workflow_dispatch' && inputs.issue_number)"
            " || (github.event_name == 'issues' && github.event.issue.number)"
            " || '' }}",
        )
        # Никакой прямой интерполяции inputs/github.event.inputs в run.
        for s in self.job["steps"]:
            run = s.get("run")
            if isinstance(run, str):
                self.assertIsNone(
                    re.search(r"\$\{\{\s*(inputs\.|github\.event\.inputs\.)", run),
                    f"inputs интерполированы в run шага {s.get('name')!r}",
                )

    def _run_panel_script(self, issue_number: str) -> tuple[subprocess.CompletedProcess, list[str]]:
        """Исполнить run-шаг настоящим bash с подменой `python` стабом."""
        script = self._panel_step()["run"]
        self.assertIn("scripts/unconfirmed_review.py", script)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = root / "bin"
            bindir.mkdir()
            args_log = root / "args.log"
            stub = bindir / "python"
            stub.write_text(
                "#!/usr/bin/env bash\n"
                f"printf '%s\\n' \"$*\" >> {str(args_log)!r}\n"
                "exit 0\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            proc = subprocess.run(
                ["bash", "-c", script],
                cwd=root,
                env={
                    **os.environ,
                    "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
                    "ISSUE_NUMBER": issue_number,
                },
                capture_output=True,
                text=True,
            )
            logged = (
                args_log.read_text(encoding="utf-8").splitlines()
                if args_log.exists()
                else []
            )
        return proc, logged

    def test_run_step_without_issue_number_calls_script_plain(self) -> None:
        proc, logged = self._run_panel_script("")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(logged, ["scripts/unconfirmed_review.py"])

    def test_run_step_with_issue_number_passes_issue_flag(self) -> None:
        for value in ("395", "408", "0", "123456"):
            proc, logged = self._run_panel_script(value)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(logged, [f"scripts/unconfirmed_review.py --issue {value}"])

    def test_run_step_rejects_non_digit_issue_number_fail_closed(self) -> None:
        for bad in ("abc", "12 3", "42; rm -rf /", "$(id)", "-7", "42\n99", "1.5", "+3"):
            proc, logged = self._run_panel_script(bad)
            self.assertNotEqual(proc.returncode, 0, f"{bad!r} должен быть отвергнут")
            self.assertEqual(logged, [], f"скрипт не должен вызываться для {bad!r}")
            self.assertIn("issue_number", proc.stderr)
            self.assertIn("цифр", proc.stderr)

    def test_run_step_validates_digits_before_calling_script(self) -> None:
        run = self._panel_step()["run"]
        self.assertIn("set -euo pipefail", run)
        validate_pos = run.index('=~ ^[0-9]+$')
        call_pos = run.index("--issue")
        self.assertLess(validate_pos, call_pos)
        self.assertIn("exit 1", run)
        self.assertIn('python scripts/unconfirmed_review.py --issue "$ISSUE_NUMBER"', run)
        self.assertIn("python scripts/unconfirmed_review.py\n", run + "\n")

    def test_triggers_permissions_and_guard_unchanged(self) -> None:
        # U6 deadlock fix: добавлен issues:labeled (ярлык unconfirmed) для
        # пробуждения ревьюера; deploy wake: push [main] по файлам ревьюера;
        # pull_request и т.п. не добавлены.
        self.assertEqual(
            set(self.on),
            {"push", "issues", "schedule", "workflow_dispatch", "repository_dispatch"},
        )
        self.assertEqual(self.on["issues"].get("types"), ["labeled"])
        self.assertNotIn("pull_request", self.on)
        self.assertNotIn("pull_request_target", self.on)
        self.assertEqual(self.doc["permissions"], {"contents": "read"})
        self.assertEqual(
            self.job["permissions"], {"contents": "read", "issues": "write"}
        )
        self.assertEqual(self.doc["concurrency"]["group"], "core-unconfirmed-review")
        self.assertIs(self.doc["concurrency"]["cancel-in-progress"], False)
        condition = str(self.job.get("if") or "")
        self.assertIn("github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/main'", condition)
        # Никаких новых секретов/прав: allowlist ключей прежний.
        env = self._panel_step()["env"]
        key_names = {k for k in env if k.startswith("NVIDIA_API_KEY")}
        self.assertEqual(
            key_names,
            {"NVIDIA_API_KEY"} | {f"NVIDIA_API_KEY_{i}" for i in range(1, 17)},
        )


if __name__ == "__main__":
    unittest.main()
