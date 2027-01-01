"""Тесты issue-watcher (scripts/issue_watcher.py): delete/resurrect/leave.

Покрывают:
  * конфиг из реальной секции ``issue_watcher`` fah.config.yml + env;
  * мусор в секции/env -> fail-closed disabled, ноль вызовов GitHub;
  * resurrect open (stuck): blocked/failed/archive/done на OPEN, порог
    возраста (ровно min_age_days), окно активности, снятие терминальных,
    queue-лейбл, маркер-комментарий;
  * resurrect closed: failed без done, граница закрытия, done/без failed —
    leave, reopen + снятие failed/archive/done + queue;
  * лимит попыток: на пределе leave + один escalate, повторно не комментирует;
  * delete: точный дубликат (нормализация) закрывает НОВЕЙШИЙ not_planned с
    ссылкой на старейший; stale (>= stale_days, 0 комментариев, без target:/
    active) закрывается not_planned; target:/active/комментарии — leave;
  * umbrella/active/recent untouched;
  * идемпотентность: маркер в комментарии -> второй прогон noop;
  * dry-run: план печатается, ноль мутаций;
  * ошибка API по одному issue не останавливает остальные;
  * --dry-run CLI, main, workflow-проводка (cron, dispatch, main-guard,
    App token, минимум прав, без provider-секретов, enabled env пусто->конфиг).
"""
from __future__ import annotations

import io
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import issue_watcher as iw  # noqa: E402
from scripts.common import GitHubError, HarnessError, load_fah_config  # noqa: E402

CORE = "free-autonomy-harness/fah-core"
NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class FakeAPI:
    """Фейковый GitHub-клиент watcher'а: чтения + мутации."""

    def __init__(
        self,
        issues: list[dict] | None = None,
        *,
        comments: dict[int, list[dict]] | None = None,
        list_error: Exception | None = None,
        closed_error: Exception | None = None,
        comments_error: dict[int, Exception] | None = None,
        update_error: dict[int, Exception] | None = None,
        comment_error: dict[int, Exception] | None = None,
    ) -> None:
        self.issues = [dict(item) for item in (issues or [])]
        self.comments: dict[int, list[dict]] = {
            k: list(v) for k, v in (comments or {}).items()
        }
        self.list_error = list_error
        self.closed_error = closed_error
        self.comments_error = comments_error or {}
        self.update_error = update_error or {}
        self.comment_error = comment_error or {}
        self.get_paths: list[str] = []
        self.updates: list[tuple[str, int, dict]] = []
        self.comments_added: list[tuple[str, int, str]] = []
        self.ensure_labels: list[tuple[str, str]] = []
        self.added_labels: list[tuple[str, int, list[str]]] = []
        self.removed_labels: list[tuple[str, int, str]] = []
        self.token = "fake-token-value-watcher"

    def _filter_state(self, state: str) -> list[dict]:
        return [
            item for item in self.issues
            if str(item.get("state") or "open").lower() == state
        ]

    def get(self, path: str, **kwargs):
        self.get_paths.append(path)
        if "/issues?" in path:
            if "state=closed" in path:
                if self.closed_error is not None:
                    raise self.closed_error
                return self._filter_state("closed")
            if self.list_error is not None:
                raise self.list_error
            return self._filter_state("open")
        if "/comments" in path:
            number = int(path.split("/issues/")[1].split("/")[0])
            err = self.comments_error.get(number)
            if err is not None:
                raise err
            return list(self.comments.get(number, []))
        raise AssertionError(f"unexpected GET {path}")

    def issue_comments(self, repo: str, number: int):
        err = self.comments_error.get(number)
        if err is not None:
            raise err
        return list(self.comments.get(number, []))

    def ensure_label(self, repo: str, name: str, *args, **kwargs) -> None:
        self.ensure_labels.append((repo, name))

    def update_issue(self, repo: str, number: int, **fields):
        err = self.update_error.get(number)
        if err is not None:
            raise err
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
        err = self.comment_error.get(number)
        if err is not None:
            raise err
        self.comments_added.append((repo, number, body))
        self.comments.setdefault(number, []).append({"body": body})
        return {"id": len(self.comments_added)}

    def add_labels(self, repo: str, number: int, names):
        self.added_labels.append((repo, number, list(names)))
        return []

    def remove_label(self, repo: str, number: int, name: str):
        self.removed_labels.append((repo, number, name))
        return {}

    def mutations(self) -> int:
        return (
            len(self.updates)
            + len(self.comments_added)
            + len(self.added_labels)
            + len(self.removed_labels)
        )


def make_issue(
    number: int,
    *,
    title: str | None = None,
    state: str = "open",
    labels: tuple[str, ...] = (),
    created_days_ago: float = 10,
    updated_days_ago: float | None = None,
    closed_days_ago: float | None = None,
    comments_count: int = 0,
) -> dict:
    created = NOW - timedelta(days=created_days_ago)
    updated_ago = created_days_ago if updated_days_ago is None else updated_days_ago
    item = {
        "number": number,
        "title": title or f"Issue {number}",
        "body": "",
        "labels": [{"name": name} for name in labels],
        "state": state,
        "created_at": iso(created),
        "updated_at": iso(NOW - timedelta(days=updated_ago)),
        "comments": comments_count,
    }
    if state == "closed":
        closed_ago = 5 if closed_days_ago is None else closed_days_ago
        item["closed_at"] = iso(NOW - timedelta(days=closed_ago))
    return item


def cfg(**overrides) -> iw.IssueWatcherConfig:
    raw = load_fah_config()
    loaded = iw.load_config(raw, environ={})
    if not overrides:
        return loaded
    data = {f.name: getattr(loaded, f.name) for f in loaded.__dataclass_fields__.values()}
    data.update(overrides)
    return iw.IssueWatcherConfig(**data)


def run(api: FakeAPI, c: iw.IssueWatcherConfig | None = None, **kwargs):
    out = io.StringIO()
    with redirect_stdout(out):
        report = iw.run_cycle(api, CORE, c or cfg(), now=NOW, **kwargs)
    return report, out.getvalue()


class ConfigTest(unittest.TestCase):
    def test_real_config_section_loads(self) -> None:
        raw = load_fah_config()
        self.assertIn("issue_watcher", raw)
        c = iw.load_config(raw, environ={})
        self.assertEqual(c.error, "")
        self.assertTrue(c.enabled)
        self.assertEqual(c.min_age_days, 1)
        self.assertEqual(c.stale_days, 90)
        self.assertEqual(c.max_resurrect_attempts, 3)
        self.assertIn("harness:blocked", c.label_terminal)
        self.assertIn("harness:failed", c.label_terminal)
        self.assertIn("harness:archive", c.label_terminal)
        self.assertIn("harness:done", c.label_terminal)
        self.assertEqual(c.label_queue, "harness:task")
        self.assertEqual(c.label_umbrella, "harness:project")
        self.assertEqual(c.label_active, "harness:active")
        self.assertEqual(c.target_label_prefix, "target:")
        self.assertIn("issue-watcher", c.marker_prefix)
        self.assertEqual(c.close_reason, "not_planned")
        self.assertGreater(c.max_issues_per_run, 0)
        self.assertGreater(c.max_pages, 0)
        self.assertGreater(c.activity_window_days, 0)

    def test_env_overrides(self) -> None:
        env = {
            "HARNESS_ISSUE_WATCHER_ENABLED": "true",
            "HARNESS_ISSUE_WATCHER_MIN_AGE_DAYS": "2",
            "HARNESS_ISSUE_WATCHER_STALE_DAYS": "30",
            "HARNESS_ISSUE_WATCHER_ACTIVITY_WINDOW_DAYS": "3",
            "HARNESS_ISSUE_WATCHER_MAX_RESURRECT_ATTEMPTS": "5",
            "HARNESS_ISSUE_WATCHER_MAX_ISSUES_PER_RUN": "7",
            "HARNESS_ISSUE_WATCHER_MAX_PAGES": "2",
            "HARNESS_ISSUE_WATCHER_REQUEST_TIMEOUT": "9",
            "HARNESS_ISSUE_WATCHER_CLOSED_WINDOW_DAYS": "14",
            "HARNESS_ISSUE_WATCHER_LABEL_TERMINAL": "t1,t2",
            "HARNESS_ISSUE_WATCHER_LABEL_FAILED": "f1",
            "HARNESS_ISSUE_WATCHER_LABEL_DONE": "d1",
            "HARNESS_ISSUE_WATCHER_LABEL_RESURRECT": "r1,r2",
            "HARNESS_ISSUE_WATCHER_LABEL_QUEUE": "q1",
            "HARNESS_ISSUE_WATCHER_LABEL_ACTIVE": "a1",
            "HARNESS_ISSUE_WATCHER_LABEL_UMBRELLA": "u1",
            "HARNESS_ISSUE_WATCHER_LABEL_ACTIVE_PROGRESS": "p1,p2",
            "HARNESS_ISSUE_WATCHER_TARGET_LABEL_PREFIX": "tgt:",
            "HARNESS_ISSUE_WATCHER_MARKER_PREFIX": "<!-- w2 -->",
            "HARNESS_ISSUE_WATCHER_CLOSE_REASON": "completed",
            "HARNESS_ISSUE_WATCHER_ALLOW_DUPLICATES": "false",
            "HARNESS_ISSUE_WATCHER_ALLOW_STALE_CLOSE": "false",
        }
        c = iw.load_config(load_fah_config(), environ=env)
        self.assertEqual(c.error, "")
        self.assertEqual(c.min_age_days, 2)
        self.assertEqual(c.stale_days, 30)
        self.assertEqual(c.activity_window_days, 3)
        self.assertEqual(c.max_resurrect_attempts, 5)
        self.assertEqual(c.max_issues_per_run, 7)
        self.assertEqual(c.max_pages, 2)
        self.assertEqual(c.request_timeout, 9)
        self.assertEqual(c.closed_window_days, 14)
        self.assertEqual(c.label_terminal, ("t1", "t2"))
        self.assertEqual(c.label_failed, ("f1",))
        self.assertEqual(c.label_done, ("d1",))
        self.assertEqual(c.label_resurrect, ("r1", "r2"))
        self.assertEqual(c.label_queue, "q1")
        self.assertEqual(c.label_active, "a1")
        self.assertEqual(c.label_umbrella, "u1")
        self.assertEqual(c.label_active_progress, ("p1", "p2"))
        self.assertEqual(c.target_label_prefix, "tgt:")
        self.assertEqual(c.marker_prefix, "<!-- w2 -->")
        self.assertEqual(c.close_reason, "completed")
        self.assertIs(c.allow_duplicates, False)
        self.assertIs(c.allow_stale_close, False)

    def test_env_disabled(self) -> None:
        c = iw.load_config(
            load_fah_config(),
            environ={"HARNESS_ISSUE_WATCHER_ENABLED": "false"},
        )
        self.assertEqual(c.error, "")
        self.assertFalse(c.enabled)

    def test_empty_env_does_not_override_config(self) -> None:
        # workflow передаёт vars.X || '' — пустой env = значение из конфига.
        c = iw.load_config(
            load_fah_config(),
            environ={
                "HARNESS_ISSUE_WATCHER_ENABLED": "",
                "HARNESS_ISSUE_WATCHER_MIN_AGE_DAYS": "",
            },
        )
        self.assertEqual(c.error, "")
        self.assertTrue(c.enabled)
        self.assertEqual(c.min_age_days, 1)

    def test_garbage_section_or_env_disables(self) -> None:
        cases = [
            {"issue_watcher": "not-a-mapping"},
            {"issue_watcher": {"enabled": "maybe"}},
            {"issue_watcher": {"min_age_days": "abc"}},
            {"issue_watcher": {"min_age_days": -1}},
            {"issue_watcher": {"stale_days": 0}},
            {"issue_watcher": {"activity_window_days": "x"}},
            {"issue_watcher": {"max_resurrect_attempts": 0}},
            {"issue_watcher": {"max_issues_per_run": "x"}},
            {"issue_watcher": {"max_pages": 0}},
            {"issue_watcher": {"request_timeout": "x"}},
            {"issue_watcher": {"closed_window_days": "x"}},
            {"issue_watcher": {"allow_duplicates": "nope"}},
            {"issue_watcher": {"allow_stale_close": "nope"}},
            {"issue_watcher": {"labels": "x"}},
            {"issue_watcher": {"labels": {"terminal": []}}},
            {"issue_watcher": {"labels": {"queue": 123}}},
            {"issue_watcher": {"labels": {"queue": "  "}}},
            {"issue_watcher": {"marker_prefix": ""}},
            "garbage-top-level",
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                c = iw.load_config(raw, environ={})
                self.assertFalse(c.enabled)
                self.assertTrue(c.error)

    def test_garbage_env_disables(self) -> None:
        for name, value in (
            ("HARNESS_ISSUE_WATCHER_ENABLED", "maybe"),
            ("HARNESS_ISSUE_WATCHER_MIN_AGE_DAYS", "abc"),
            ("HARNESS_ISSUE_WATCHER_STALE_DAYS", "-5"),
            ("HARNESS_ISSUE_WATCHER_MAX_RESURRECT_ATTEMPTS", "0"),
            ("HARNESS_ISSUE_WATCHER_ALLOW_DUPLICATES", "yes-ish"),
        ):
            with self.subTest(name=name, value=value):
                c = iw.load_config(load_fah_config(), environ={name: value})
                self.assertFalse(c.enabled)
                self.assertTrue(c.error)

    def test_garbage_config_zero_api_calls(self) -> None:
        api = FakeAPI(issues=[make_issue(1, labels=("harness:blocked",))])
        bad = iw.load_config({"issue_watcher": {"min_age_days": "abc"}}, environ={})
        out = io.StringIO()
        with redirect_stdout(out):
            report = iw.run_cycle(api, CORE, bad, now=NOW)
        self.assertEqual(api.get_paths, [])
        self.assertEqual(api.mutations(), 0)
        self.assertTrue(report.config_error)
        self.assertEqual(report.exit_code, 1)

    def test_no_hardcoded_repo_literals(self) -> None:
        text = (ROOT / "scripts" / "issue_watcher.py").read_text(encoding="utf-8")
        self.assertNotIn("free-autonomy-harness/", text)
        self.assertNotIn("fah-core", text)

    def test_no_label_literals_in_decide_logic(self) -> None:
        """Метки в решающей логике берутся из конфига, не из литералов."""
        text = (ROOT / "scripts" / "issue_watcher.py").read_text(encoding="utf-8")
        # Единственные допустимые упоминания harness:* — fallback-дефолты
        # конфига (DEFAULT_*). В теле decide/apply/process литералов нет.
        body = text.split("def decide(", 1)[1].split("# --------------------------------------------------------------------- API", 1)[0]
        for literal in ("harness:", "target:"):
            self.assertNotIn(literal, body)


class DecideTest(unittest.TestCase):
    def _state(self, **kwargs) -> iw.IssueState:
        base = dict(
            number=1,
            title="x",
            state="open",
            labels=(),
            created_at=iso(NOW - timedelta(days=10)),
            updated_at=iso(NOW - timedelta(days=5)),
            closed_at="",
            comments_count=0,
            last_activity_at="",
            watcher_markers=0,
            escalate_marked=False,
            is_duplicate_of=None,
        )
        base.update(kwargs)
        return iw.IssueState(**base)

    def test_active_untouched(self) -> None:
        st = self._state(labels=("harness:active", "harness:blocked"))
        d = iw.decide(st, NOW, cfg())
        self.assertEqual(d.action, "leave")
        self.assertEqual(d.code, "active")

    def test_active_progress_untouched(self) -> None:
        st = self._state(labels=("harness:continue",))
        d = iw.decide(st, NOW, cfg())
        self.assertEqual(d.action, "leave")
        self.assertEqual(d.code, "active-progress")

    def test_umbrella_untouched(self) -> None:
        st = self._state(labels=("harness:project", "harness:blocked"))
        d = iw.decide(st, NOW, cfg())
        self.assertEqual(d.action, "leave")
        self.assertEqual(d.code, "umbrella")

    def test_young_untouched(self) -> None:
        st = self._state(
            labels=("harness:blocked",),
            created_at=iso(NOW - timedelta(hours=23)),
            updated_at=iso(NOW - timedelta(hours=23)),
        )
        d = iw.decide(st, NOW, cfg())
        self.assertEqual(d.action, "leave")
        self.assertEqual(d.code, "too-young")

    def test_exact_min_age_boundary_triggers(self) -> None:
        st = self._state(
            labels=("harness:failed",),
            created_at=iso(NOW - timedelta(days=1)),
            updated_at=iso(NOW - timedelta(days=2)),
        )
        d = iw.decide(st, NOW, cfg())
        self.assertEqual(d.action, "resurrect")
        self.assertEqual(d.code, "resurrect-open")

    def test_recent_activity_untouched(self) -> None:
        st = self._state(
            labels=("harness:blocked",),
            created_at=iso(NOW - timedelta(days=10)),
            updated_at=iso(NOW - timedelta(hours=3)),
        )
        d = iw.decide(st, NOW, cfg())
        self.assertEqual(d.action, "leave")
        self.assertEqual(d.code, "recent-activity")

    def test_open_done_label_resurrects(self) -> None:
        for label in ("harness:blocked", "harness:failed", "harness:archive", "harness:done"):
            with self.subTest(label=label):
                st = self._state(labels=(label,))
                d = iw.decide(st, NOW, cfg())
                self.assertEqual(d.action, "resurrect")
                self.assertEqual(d.code, "resurrect-open")
                self.assertIn(label, d.remove_labels)
                self.assertIn("harness:task", d.add_labels)
                self.assertIn(cfg().marker_prefix, d.comment)
                self.assertTrue(d.count_attempt)

    def test_open_terminal_resurrect_removes_all_terminal_adds_queue(self) -> None:
        st = self._state(labels=("harness:blocked", "harness:failed", "harness:task"))
        d = iw.decide(st, NOW, cfg())
        self.assertEqual(d.action, "resurrect")
        self.assertEqual(set(d.remove_labels), {"harness:blocked", "harness:failed"})
        # queue уже есть -> не дублируем в add
        self.assertNotIn("harness:task", d.add_labels)

    def test_closed_failed_resurrects(self) -> None:
        st = self._state(
            number=5,
            state="closed",
            labels=("harness:failed", "harness:archive"),
            closed_at=iso(NOW - timedelta(days=2)),
        )
        d = iw.decide(st, NOW, cfg())
        self.assertEqual(d.action, "resurrect")
        self.assertEqual(d.code, "resurrect-closed")
        self.assertTrue(d.reopen)
        self.assertEqual(set(d.remove_labels), {"harness:failed", "harness:archive"})
        self.assertEqual(d.add_labels, ("harness:task",))
        self.assertIn("resurrect-closed", d.comment)

    def test_closed_done_untouched(self) -> None:
        for labels in (("harness:done",), ("harness:done", "harness:failed"), ("harness:task",)):
            with self.subTest(labels=labels):
                st = self._state(
                    state="closed",
                    labels=labels,
                    closed_at=iso(NOW - timedelta(days=10)),
                )
                d = iw.decide(st, NOW, cfg())
                self.assertEqual(d.action, "leave")
                self.assertEqual(d.code, "closed-not-failed")

    def test_closed_unconfirmed_dropped_untouched(self) -> None:
        # Живой баг #395: unconfirmed-issue, закрытый drop'ом как not planned
        # (harness:unconfirmed-dropped), рядом может остаться harness:failed.
        # Это терминальное решение, а не провал: watcher не переоткрывает.
        c = cfg()
        self.assertIn("harness:unconfirmed-dropped", c.label_done)
        for labels in (
            ("harness:unconfirmed-dropped",),
            ("harness:failed", "target:core", "harness:unconfirmed-dropped"),
        ):
            with self.subTest(labels=labels):
                st = self._state(
                    state="closed",
                    labels=labels,
                    closed_at=iso(NOW - timedelta(days=10)),
                )
                d = iw.decide(st, NOW, c)
                self.assertEqual(d.action, "leave")
                self.assertEqual(d.code, "closed-not-failed")
                self.assertEqual(d.comment, "")

    def test_closed_failed_recent_untouched(self) -> None:
        st = self._state(
            state="closed",
            labels=("harness:failed",),
            closed_at=iso(NOW - timedelta(hours=12)),
        )
        d = iw.decide(st, NOW, cfg())
        self.assertEqual(d.action, "leave")
        self.assertEqual(d.code, "closed-too-young")

    def test_closed_failed_exact_boundary_resurrects(self) -> None:
        st = self._state(
            state="closed",
            labels=("harness:failed",),
            closed_at=iso(NOW - timedelta(days=1)),
        )
        d = iw.decide(st, NOW, cfg())
        self.assertEqual(d.action, "resurrect")
        self.assertEqual(d.code, "resurrect-closed")

    def test_attempts_cap_leave_and_escalate_once(self) -> None:
        c = cfg()
        st = self._state(
            labels=("harness:blocked",),
            watcher_markers=c.max_resurrect_attempts,
        )
        d = iw.decide(st, NOW, c)
        self.assertEqual(d.action, "leave")
        self.assertEqual(d.code, "attempts-capped-escalate")
        self.assertIn("escalate", d.comment_kind)
        self.assertIn("escalate", d.comment)
        self.assertFalse(d.count_attempt)

        st2 = self._state(
            labels=("harness:blocked",),
            watcher_markers=c.max_resurrect_attempts,
            escalate_marked=True,
        )
        d2 = iw.decide(st2, NOW, c)
        self.assertEqual(d2.action, "leave")
        self.assertEqual(d2.code, "attempts-capped")
        self.assertEqual(d2.comment, "")

    def test_closed_failed_attempts_cap_escalates(self) -> None:
        c = cfg()
        st = self._state(
            state="closed",
            labels=("harness:failed",),
            closed_at=iso(NOW - timedelta(days=5)),
            watcher_markers=c.max_resurrect_attempts,
        )
        d = iw.decide(st, NOW, c)
        self.assertEqual(d.action, "leave")
        self.assertEqual(d.code, "attempts-capped-escalate")

    def test_duplicate_delete(self) -> None:
        st = self._state(is_duplicate_of=3)
        d = iw.decide(st, NOW, cfg())
        self.assertEqual(d.action, "delete")
        self.assertEqual(d.code, "duplicate")
        self.assertTrue(d.close)
        self.assertIn("#3", d.comment)
        self.assertEqual(d.comment_kind, "delete-duplicate")

    def test_duplicate_disabled_by_config(self) -> None:
        st = self._state(is_duplicate_of=3)
        d = iw.decide(st, NOW, cfg(allow_duplicates=False))
        self.assertEqual(d.action, "leave")

    def test_stale_zero_activity_closed(self) -> None:
        st = self._state(
            created_at=iso(NOW - timedelta(days=90)),
            updated_at=iso(NOW - timedelta(days=90)),
            comments_count=0,
        )
        d = iw.decide(st, NOW, cfg())
        self.assertEqual(d.action, "delete")
        self.assertEqual(d.code, "stale")
        self.assertTrue(d.close)

    def test_stale_not_before_threshold(self) -> None:
        st = self._state(
            created_at=iso(NOW - timedelta(days=89)),
            updated_at=iso(NOW - timedelta(days=89)),
        )
        d = iw.decide(st, NOW, cfg())
        self.assertEqual(d.action, "leave")

    def test_stale_with_comments_or_target_or_active_untouched(self) -> None:
        old = iso(NOW - timedelta(days=120))
        cases = [
            dict(comments_count=1),
            dict(labels=("target:fain",)),
            dict(labels=("harness:active",)),
            dict(labels=("harness:continue",)),
            dict(labels=("harness:project",)),
        ]
        for extra in cases:
            with self.subTest(extra=extra):
                st = self._state(created_at=old, updated_at=old, **extra)
                d = iw.decide(st, NOW, cfg())
                self.assertNotEqual(d.action, "delete")

    def test_stale_disabled_by_config(self) -> None:
        old = iso(NOW - timedelta(days=200))
        st = self._state(created_at=old, updated_at=old)
        d = iw.decide(st, NOW, cfg(allow_stale_close=False))
        self.assertEqual(d.action, "leave")

    def test_mapping_input_accepted(self) -> None:
        d = iw.decide(
            {
                "number": 1,
                "state": "open",
                "labels": ["harness:blocked"],
                "created_at": iso(NOW - timedelta(days=5)),
                "updated_at": iso(NOW - timedelta(days=5)),
            },
            NOW,
            cfg(),
        )
        self.assertEqual(d.action, "resurrect")


class CycleTest(unittest.TestCase):
    def test_open_blocked_resurrected_labels_and_comment(self) -> None:
        api = FakeAPI(issues=[
            make_issue(7, labels=("harness:blocked", "harness:failed", "harness:task"))
        ])
        report, out = run(api)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.counts()["resurrected"], 1)
        self.assertEqual(len(api.updates), 1)
        repo, number, fields = api.updates[0]
        self.assertEqual((repo, number), (CORE, 7))
        self.assertEqual(set(fields["labels"]), {"harness:task"})
        self.assertEqual(len(api.comments_added), 1)
        self.assertIn("issue-watcher", api.comments_added[0][2])
        self.assertIn("resurrect-open", api.comments_added[0][2])

    def test_closed_failed_reopened(self) -> None:
        api = FakeAPI(issues=[
            make_issue(
                8, state="closed", labels=("harness:failed", "harness:archive"),
                closed_days_ago=3,
            )
        ])
        report, out = run(api)
        self.assertEqual(report.counts()["resurrected"], 1)
        self.assertEqual(len(api.updates), 1)
        fields = api.updates[0][2]
        self.assertEqual(fields.get("state"), "open")
        self.assertEqual(set(fields.get("labels")), {"harness:task"})
        self.assertEqual(len(api.comments_added), 1)
        self.assertIn("resurrect-closed", api.comments_added[0][2])

    def test_closed_done_not_touched(self) -> None:
        api = FakeAPI(issues=[
            make_issue(9, state="closed", labels=("harness:done",), closed_days_ago=3)
        ])
        report, out = run(api)
        self.assertEqual(api.mutations(), 0)
        self.assertEqual(report.counts()["left"], 1)

    def test_active_and_recent_untouched(self) -> None:
        api = FakeAPI(issues=[
            make_issue(1, labels=("harness:active", "harness:blocked")),
            make_issue(2, labels=("harness:blocked",), created_days_ago=0.2, updated_days_ago=0.1),
            make_issue(3, labels=("harness:blocked",), updated_days_ago=0.2),
            make_issue(4, labels=("harness:project", "harness:failed")),
        ])
        report, out = run(api)
        self.assertEqual(api.mutations(), 0)
        self.assertEqual(report.counts()["left"], 4)

    def test_duplicate_newer_closed_with_link(self) -> None:
        api = FakeAPI(issues=[
            make_issue(20, title="Fix broken thing", created_days_ago=12, updated_days_ago=12),
            make_issue(21, title="  fix   BROKEN thing. ", created_days_ago=5, updated_days_ago=5),
        ])
        report, out = run(api)
        self.assertEqual(report.counts()["deleted"], 1)
        self.assertEqual(len(api.updates), 1)
        repo, number, fields = api.updates[0]
        self.assertEqual(number, 21)
        self.assertEqual(fields.get("state"), "closed")
        self.assertEqual(fields.get("state_reason"), "not_planned")
        self.assertEqual(len(api.comments_added), 1)
        self.assertEqual(api.comments_added[0][1], 21)
        self.assertIn("#20", api.comments_added[0][2])

    def test_non_exact_title_not_duplicate(self) -> None:
        api = FakeAPI(issues=[
            make_issue(30, title="Fix broken thing", created_days_ago=12, updated_days_ago=12),
            make_issue(31, title="Fix broken thing 2", created_days_ago=5, updated_days_ago=5),
        ])
        report, out = run(api)
        self.assertEqual(api.mutations(), 0)

    def test_stale_zero_activity_closed(self) -> None:
        api = FakeAPI(issues=[
            make_issue(
                40, created_days_ago=95, updated_days_ago=95, comments_count=0,
            ),
        ])
        report, out = run(api)
        self.assertEqual(report.counts()["deleted"], 1)
        self.assertEqual(len(api.updates), 1)
        repo, number, fields = api.updates[0]
        self.assertEqual(number, 40)
        self.assertEqual(fields.get("state"), "closed")
        self.assertEqual(fields.get("state_reason"), "not_planned")
        self.assertEqual(len(api.comments_added), 1)
        self.assertIn("delete-stale", api.comments_added[0][2])

    def test_stale_with_target_or_comments_not_closed(self) -> None:
        api = FakeAPI(issues=[
            make_issue(41, created_days_ago=95, updated_days_ago=95, labels=("target:fain",)),
            make_issue(42, created_days_ago=95, updated_days_ago=95, comments_count=2),
        ])
        report, out = run(api)
        self.assertEqual(api.mutations(), 0)

    def test_attempts_cap_leave_then_escalate_once(self) -> None:
        c = cfg()
        comments = {
            50: [{"body": f"{c.marker_prefix} resurrect-open\nattempt"} for _ in range(c.max_resurrect_attempts)]
        }
        api = FakeAPI(
            issues=[make_issue(50, labels=("harness:blocked",))],
            comments=comments,
        )
        report, out = run(api, c)
        self.assertEqual(len(api.updates), 0)
        self.assertEqual(len(api.comments_added), 1)
        self.assertIn("escalate", api.comments_added[0][2])

        # Второй прогон: escalate-маркер уже есть -> тишина.
        report2, out2 = run(api, c)
        self.assertEqual(len(api.updates), 0)
        self.assertEqual(len(api.comments_added), 1)

    def test_marker_dedup_second_run_noop(self) -> None:
        c = cfg()
        # Первый прогон resurrect'ит issue #60 (open с blocked).
        api = FakeAPI(issues=[make_issue(60, labels=("harness:blocked",))])
        report1, _ = run(api, c)
        self.assertEqual(report1.counts()["resurrected"], 1)
        added = len(api.comments_added)
        updates = len(api.updates)
        # Эмулируем состояние: лейбл вернулся (например, оператор снова
        # повесил blocked), а resurrect-маркер уже есть в комментариях.
        api.issues = [make_issue(60, labels=("harness:blocked",))]
        report2, _ = run(api, c)
        self.assertEqual(len(api.comments_added), added)
        self.assertEqual(len(api.updates), updates)
        self.assertEqual(report2.counts()["resurrected"], 0)

    def test_closed_failed_marker_dedup_and_attempt_cap(self) -> None:
        c = cfg()
        api = FakeAPI(issues=[
            make_issue(61, state="closed", labels=("harness:failed",), closed_days_ago=3)
        ])
        report1, _ = run(api, c)
        self.assertEqual(report1.counts()["resurrected"], 1)
        # Повторное закрытие failed: resurrect-маркер уже есть -> noop.
        api.issues = [
            make_issue(61, state="closed", labels=("harness:failed",), closed_days_ago=3)
        ]
        api.updates.clear()
        report2, _ = run(api, c)
        self.assertEqual(len(api.updates), 0)
        self.assertEqual(report2.counts()["resurrected"], 0)

    def test_dry_run_zero_mutations(self) -> None:
        api = FakeAPI(issues=[
            make_issue(70, labels=("harness:blocked",)),
            make_issue(71, title="Dup", created_days_ago=9, updated_days_ago=9),
            make_issue(72, title="dup", created_days_ago=4, updated_days_ago=4),
            make_issue(73, created_days_ago=100, updated_days_ago=100),
            make_issue(74, state="closed", labels=("harness:failed",), closed_days_ago=4),
        ])
        report, out = run(api, dry_run=True)
        self.assertEqual(api.mutations(), 0)
        self.assertEqual(api.updates, [])
        self.assertEqual(api.comments_added, [])
        self.assertIn("DRY-RUN", out)
        self.assertIn("plan=resurrect", out)
        self.assertIn("plan=delete", out)
        self.assertTrue(report.dry_run)

    def test_one_issue_api_error_does_not_stop_scan(self) -> None:
        api = FakeAPI(
            issues=[
                make_issue(80, labels=("harness:blocked",)),
                make_issue(81, labels=("harness:blocked",)),
            ],
            comments_error={80: GitHubError(500, "boom", "https://x")},
        )
        report, out = run(api)
        self.assertEqual(len(api.updates), 1)
        self.assertEqual(api.updates[0][1], 81)
        codes = {o.issue: o.code for o in report.outcomes}
        self.assertEqual(codes[80], "error")
        self.assertEqual(codes[81], "resurrect-open")
        self.assertEqual(report.exit_code, 1)

    def test_mutation_error_one_issue_continues(self) -> None:
        api = FakeAPI(
            issues=[
                make_issue(82, labels=("harness:blocked",)),
                make_issue(83, labels=("harness:blocked",)),
            ],
            update_error={82: GitHubError(502, "bad gateway", "https://x")},
        )
        report, out = run(api)
        self.assertEqual(len(api.updates), 1)
        self.assertEqual(api.updates[0][1], 83)
        self.assertEqual(report.counts()["errors"], 1)

    def test_list_error_is_fatal_fail_closed(self) -> None:
        api = FakeAPI(list_error=GitHubError(500, "boom", "https://x"))
        report, out = run(api)
        self.assertTrue(report.fatal_error)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(api.mutations(), 0)

    def test_pull_requests_skipped(self) -> None:
        pr = make_issue(90, labels=("harness:blocked",))
        pr["pull_request"] = {"url": "x"}
        api = FakeAPI(issues=[pr])
        report, out = run(api)
        self.assertEqual(report.scanned, 0)
        self.assertEqual(api.mutations(), 0)

    def test_secrets_not_in_logs_or_comments(self) -> None:
        secret = "ghp_" + "Z" * 30
        api = FakeAPI(
            issues=[make_issue(95, labels=("harness:blocked",))],
            comments_error={95: GitHubError(500, f"token={secret}", "https://x")},
        )
        api.token = secret
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"GH_TOKEN": secret}, clear=False):
            with redirect_stdout(out):
                iw.run_cycle(api, CORE, cfg(), now=NOW)
        self.assertNotIn(secret, out.getvalue())


class MainTest(unittest.TestCase):
    def _env(self) -> dict[str, str]:
        return {
            "GITHUB_REPOSITORY": CORE,
            "HARNESS_ISSUE_WATCHER_ENABLED": "true",
        }

    def test_main_dry_run_makes_zero_mutations(self) -> None:
        api = FakeAPI(issues=[make_issue(1, labels=("harness:blocked",))])
        out = io.StringIO()
        with mock.patch.dict(os.environ, self._env(), clear=True), mock.patch.object(
            iw, "GitHub", return_value=api
        ), mock.patch.object(iw, "load_config", return_value=cfg()), redirect_stdout(out):
            code = iw.main(["--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual(api.mutations(), 0)
        self.assertIn("DRY-RUN", out.getvalue())

    def test_main_runs_cycle_and_prints_summary(self) -> None:
        api = FakeAPI(issues=[make_issue(1, labels=("harness:blocked",))])
        out = io.StringIO()
        with mock.patch.dict(os.environ, self._env(), clear=True), mock.patch.object(
            iw, "GitHub", return_value=api
        ), mock.patch.object(iw, "load_config", return_value=cfg()), redirect_stdout(out):
            code = iw.main([])
        self.assertEqual(code, 0)
        self.assertEqual(len(api.updates), 1)
        self.assertIn("resurrected=1", out.getvalue())
        self.assertIn("deleted=0", out.getvalue())
        self.assertIn("left=0", out.getvalue())
        self.assertIn("errors=0", out.getvalue())

    def test_main_garbage_config_disabled_zero_github_calls(self) -> None:
        bad = iw.load_config({"issue_watcher": {"min_age_days": "abc"}}, environ={})
        err = io.StringIO()
        with mock.patch.dict(os.environ, self._env(), clear=True), mock.patch.object(
            iw, "GitHub"
        ) as gh, mock.patch.object(iw, "load_config", return_value=bad), redirect_stderr(err):
            code = iw.main([])
        self.assertEqual(code, 1)
        gh.assert_not_called()

    def test_main_disabled_exit_zero(self) -> None:
        off = iw.load_config(load_fah_config(), environ={"HARNESS_ISSUE_WATCHER_ENABLED": "false"})
        out = io.StringIO()
        with mock.patch.dict(os.environ, self._env(), clear=True), mock.patch.object(
            iw, "GitHub"
        ) as gh, mock.patch.object(iw, "load_config", return_value=off), redirect_stdout(out):
            code = iw.main([])
        self.assertEqual(code, 0)
        gh.assert_not_called()

    def test_main_fails_closed_without_repo(self) -> None:
        err = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            iw, "load_config", return_value=cfg()
        ), redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = iw.main([])
        self.assertEqual(code, 1)


class WorkflowTest(unittest.TestCase):
    WF = ROOT / ".github" / "workflows" / "issue-watch.yml"

    def setUp(self) -> None:
        self.text = self.WF.read_text(encoding="utf-8")
        self.doc = yaml.safe_load(self.text)
        self.on = self.doc.get("on", self.doc.get(True, {}))
        self.job = self.doc["jobs"]["issue-watch"]

    def test_triggers_include_cron_manual_and_repo_dispatch(self) -> None:
        self.assertTrue(self.on.get("schedule"))
        self.assertIn("workflow_dispatch", self.on)
        self.assertIn("issue-watch", self.on.get("repository_dispatch", {}).get("types", []))

    def test_job_guarded_on_main_for_dispatch(self) -> None:
        condition = str(self.job.get("if") or "")
        self.assertIn("github.ref == 'refs/heads/main'", condition)
        self.assertIn("github.event_name != 'workflow_dispatch'", condition)

    def test_permissions_minimal_and_scoped_to_job(self) -> None:
        self.assertEqual(self.doc["permissions"], {"contents": "read"})
        self.assertEqual(
            self.job["permissions"], {"contents": "read", "issues": "write"}
        )

    def test_step_runs_watcher_with_token_and_enabled_env(self) -> None:
        steps = self.job["steps"]
        runs = [s for s in steps if "scripts/issue_watcher.py" in (s.get("run") or "")]
        self.assertEqual(len(runs), 1)
        env = runs[0]["env"]
        self.assertEqual(env["GH_TOKEN"], "${{ steps.app.outputs.token }}")
        self.assertEqual(env["GITHUB_REPOSITORY"], "${{ github.repository }}")
        self.assertEqual(
            env["HARNESS_ISSUE_WATCHER_ENABLED"],
            "${{ vars.HARNESS_ISSUE_WATCHER_ENABLED || '' }}",
        )

    def test_app_token_step_present(self) -> None:
        uses = [str(s.get("uses") or "") for s in self.job["steps"]]
        self.assertTrue(any("actions/create-github-app-token" in u for u in uses))

    def test_no_provider_keys_or_llm_secrets(self) -> None:
        for banned in ("NVIDIA_API_KEY", "SUBQ_API_KEY", "toJSON(secrets)", "API_KEY"):
            self.assertNotIn(banned, self.text)

    def test_checkout_no_persist_credentials(self) -> None:
        checkouts = [s for s in self.job["steps"] if "actions/checkout" in str(s.get("uses") or "")]
        self.assertEqual(len(checkouts), 1)
        self.assertIs(checkouts[0]["with"]["persist-credentials"], False)


if __name__ == "__main__":
    unittest.main()
