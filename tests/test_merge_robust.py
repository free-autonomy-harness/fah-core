"""Устойчивый merge publish: base ушёл вперёд, конфликт, лимит попыток.

Инцидент 2026-12-15 (#247): PR fain#20 был создан от старого base, main уехал
(data/news.json, data/tg_state.json), merge три раза вернул 405 conflict,
а publish закрыл PR. Здесь проверяем: update-branch перед merge, обработку
202/422, регенерацию конфликтных data/*.json из main + дельты PR, лимит
попыток и сохранение PR открытым при конфликте.
"""
from __future__ import annotations

import json
import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publish.merge import (  # noqa: E402
    MAIN_OWNED_JSON_PATHS,
    MergeConflictError,
    _merge_json_lists,
    can_discard_pr_news_snapshot,
    is_main_owned_json,
    merge_json_three_way,
    merge_pr,
    rebase_pr_branch,
)
from publish.pr import ensure_up_to_date_branch  # noqa: E402
from scripts.common import GitHubError, HarnessError  # noqa: E402


def pull(number: int, sha: str, state: str) -> dict:
    return {
        "number": number,
        "head": {"sha": sha, "ref": "harness/issue-1-777"},
        "base": {"ref": "main"},
        "mergeable_state": state,
        "html_url": f"https://github.com/o/target/pull/{number}",
    }


class FakeApi:
    """Мини-стаб GitHub API: очередь состояний PR + запись вызовов."""

    def __init__(
        self,
        pulls: list[dict],
        *,
        put_error: Exception | None = None,
        put_errors: list[Exception | None] | None = None,
        merge_results: list[object] | None = None,
    ):
        self.pulls = list(pulls)
        self.put_error = put_error
        self.put_errors = list(put_errors) if put_errors is not None else None
        self.merge_results = list(merge_results or [])
        self.put_calls: list[tuple[str, dict]] = []
        self.merge_calls: list[str] = []
        self.events: list[tuple[str, str]] = []

    def get_pull(self, repo, number):
        pr = self.pulls.pop(0) if len(self.pulls) > 1 else self.pulls[0]
        self.events.append(("get_pull", str((pr.get("head") or {}).get("sha") or "")))
        return pr

    def put(self, path, data=None):
        self.put_calls.append((path, data or {}))
        self.events.append(("put", path))
        if self.put_errors is not None:
            error = self.put_errors.pop(0) if self.put_errors else None
            if error is not None:
                raise error
        elif self.put_error is not None:
            raise self.put_error
        return {"message": "Updating pull request branch."}

    def merge_pull(self, repo, number, sha, **kwargs):
        self.merge_calls.append(sha)
        self.events.append(("merge", sha))
        result = self.merge_results.pop(0) if self.merge_results else {"merged": True}
        if isinstance(result, Exception):
            raise result
        return result


class UpdateBeforeMergeTest(unittest.TestCase):
    def _wait_recorder(self):
        seen: list[str] = []

        def wait(sha: str) -> tuple[bool, str]:
            seen.append(sha)
            return True, "ok"

        return seen, wait

    def test_base_advanced_update_branch_called_before_merge(self) -> None:
        api = FakeApi([
            pull(7, "a" * 40, "behind"),
            pull(7, "b" * 40, "clean"),
        ])
        seen, wait = self._wait_recorder()
        with mock.patch("publish.pr.time.sleep"), mock.patch("publish.merge.time.sleep"):
            result = merge_pr(api, "o/target", 7, "a" * 40, wait_checks=wait)

        self.assertTrue(result.get("merged"))
        self.assertEqual(api.put_calls, [
            ("/repos/o/target/pulls/7/update-branch", {"expected_head_sha": "a" * 40})
        ])
        # checks перепройдены на новом head ДО merge.
        self.assertEqual(seen, ["b" * 40])
        self.assertEqual(api.merge_calls, ["b" * 40])
        put_index = api.events.index(("put", "/repos/o/target/pulls/7/update-branch"))
        merge_index = next(i for i, event in enumerate(api.events) if event[0] == "merge")
        self.assertLess(put_index, merge_index)

    def test_head_change_without_checks_callback_is_refused(self) -> None:
        api = FakeApi([
            pull(7, "a" * 40, "behind"),
            pull(7, "b" * 40, "clean"),
        ])
        with mock.patch("publish.pr.time.sleep"), mock.patch("publish.merge.time.sleep"):
            with self.assertRaises(HarnessError):
                merge_pr(api, "o/target", 7, "a" * 40)
        self.assertEqual(api.merge_calls, [])

    def test_update_branch_422_already_up_to_date_is_not_conflict(self) -> None:
        api = FakeApi(
            [pull(7, "a" * 40, "dirty")],
            put_error=GitHubError(
                422,
                '{"message":"Update branch failed: branch is already up to date"}',
                "url",
            ),
        )
        with mock.patch("publish.pr.time.sleep"):
            head, _ = ensure_up_to_date_branch(
                api, "o/target", pull(7, "a" * 40, "dirty"), head="a" * 40
            )
        self.assertEqual(head, "a" * 40)
        # merge после «already up to date» всё равно пробуется на текущем head
        api2 = FakeApi(
            [pull(7, "a" * 40, "dirty")],
            put_error=GitHubError(422, '{"message":"branch is already up to date"}', "url"),
        )
        with mock.patch("publish.pr.time.sleep"), mock.patch("publish.merge.time.sleep"):
            result = merge_pr(api2, "o/target", 7, "a" * 40)
        self.assertTrue(result.get("merged"))
        self.assertEqual(api2.merge_calls, ["a" * 40])

    def test_merge_succeeds_after_update_on_retry(self) -> None:
        api = FakeApi(
            [
                pull(7, "a" * 40, "behind"), pull(7, "b" * 40, "clean"),  # попытка 1
                pull(7, "b" * 40, "clean"),  # merged-check после 405
                pull(7, "b" * 40, "clean"), pull(7, "c" * 40, "clean"),  # попытка 2
            ],
            merge_results=[
                GitHubError(405, "Pull Request is not mergeable", "url"),
                {"merged": True, "sha": "d" * 40},
            ],
        )
        seen, wait = self._wait_recorder()
        with mock.patch("publish.pr.time.sleep"), mock.patch("publish.merge.time.sleep"):
            result = merge_pr(api, "o/target", 7, "a" * 40, wait_checks=wait)
        self.assertEqual(result.get("sha"), "d" * 40)
        self.assertEqual(seen, ["b" * 40, "c" * 40])
        self.assertEqual(api.merge_calls, ["b" * 40, "c" * 40])

    def test_head_change_inside_retry_does_not_raise_false_conflict(self) -> None:
        # Попытка 1 обновила head a→b; merge b ответил 405 (checks ещё бежали).
        # Попытка 2: update-branch «already up to date» (head не менялся) —
        # это не конфликт: merge b повторяется и проходит.
        api = FakeApi(
            [
                pull(7, "a" * 40, "behind"), pull(7, "b" * 40, "clean"),  # попытка 1
                pull(7, "b" * 40, "clean"),  # merged-check после 405
                pull(7, "b" * 40, "clean"),  # попытка 2: ensure
                pull(7, "b" * 40, "clean"),  # 422 already-up-to-date: fresh
            ],
            put_errors=[
                None,
                GitHubError(422, '{"message":"branch is already up to date"}', "url"),
            ],
            merge_results=[
                GitHubError(405, "not mergeable", "url"),
                {"merged": True, "sha": "d" * 40},
            ],
        )
        seen, wait = self._wait_recorder()
        with mock.patch("publish.pr.time.sleep"), mock.patch("publish.merge.time.sleep"):
            result = merge_pr(api, "o/target", 7, "a" * 40, wait_checks=wait)
        self.assertEqual(result.get("sha"), "d" * 40)
        # checks ровно один раз на b: повторный merge того же head не требует
        # повторного gate, а второй update head не менял.
        self.assertEqual(seen, ["b" * 40])
        self.assertEqual(api.merge_calls, ["b" * 40, "b" * 40])

    def test_attempt_limit_stops_after_n_updates(self) -> None:
        api = FakeApi(
            [
                pull(7, "a" * 40, "dirty"), pull(7, "b" * 40, "clean"),
                pull(7, "b" * 40, "clean"),  # merged-check после 405
                pull(7, "b" * 40, "clean"), pull(7, "c" * 40, "clean"),
                pull(7, "c" * 40, "clean"),  # merged-check после 405
                pull(7, "c" * 40, "clean"), pull(7, "d" * 40, "clean"),
                pull(7, "d" * 40, "clean"),  # merged-check после 405
            ],
            merge_results=[
                GitHubError(405, "not mergeable", "url"),
                GitHubError(405, "not mergeable", "url"),
                GitHubError(405, "not mergeable", "url"),
            ],
        )
        seen, wait = self._wait_recorder()
        with mock.patch("publish.pr.time.sleep"), mock.patch("publish.merge.time.sleep"):
            with self.assertRaises(MergeConflictError):
                merge_pr(api, "o/target", 7, "a" * 40, retries=3, wait_checks=wait)
        self.assertEqual(len(api.merge_calls), 3)
        self.assertEqual(api.merge_calls, ["b" * 40, "c" * 40, "d" * 40])
        self.assertEqual(seen, ["b" * 40, "c" * 40, "d" * 40])

    def test_already_merged_on_405_returns_success(self) -> None:
        merged = {
            **pull(7, "b" * 40, "unknown"),
            "merged": True,
            "state": "closed",
            "merge_commit_sha": "m" * 40,
        }
        api = FakeApi(
            [pull(7, "a" * 40, "clean"), merged],
            merge_results=[GitHubError(405, "Pull Request is not mergeable", "url")],
        )
        with mock.patch("publish.pr.time.sleep"), mock.patch("publish.merge.time.sleep"):
            result = merge_pr(api, "o/target", 7, "a" * 40)
        self.assertTrue(result.get("merged"))
        self.assertEqual(result.get("sha"), "m" * 40)

    def test_already_merged_on_update_conflict_returns_success(self) -> None:
        merged = {
            **pull(7, "b" * 40, "unknown"),
            "merged": True,
            "state": "closed",
            "merge_commit_sha": "m" * 40,
        }
        api = FakeApi(
            [pull(7, "a" * 40, "dirty"), merged],
            put_error=GitHubError(
                422, '{"message":"merge conflict between base and head"}', "url"
            ),
        )
        with mock.patch("publish.pr.time.sleep"), mock.patch("publish.merge.time.sleep"):
            result = merge_pr(api, "o/target", 7, "a" * 40)
        self.assertTrue(result.get("merged"))
        self.assertEqual(result.get("sha"), "m" * 40)


class JsonRegenerationTest(unittest.TestCase):
    def test_news_json_merges_main_and_pr_delta(self) -> None:
        base = {"items": [{"id": 1, "title": "old"}]}
        main = {"items": [{"id": 1, "title": "old"}, {"id": 2, "title": "main"}]}
        pr = {"items": [{"id": 1, "title": "old"}, {"id": 3, "title": "pr"}]}
        merged, conflicts = merge_json_three_way(base, main, pr)
        self.assertEqual(conflicts, [])
        self.assertEqual([item["id"] for item in merged["items"]], [1, 2, 3])

    def test_tg_state_merges_independent_keys(self) -> None:
        base = {"last_id": 10, "offset": 5}
        main = {"last_id": 11, "offset": 5}
        pr = {"last_id": 10, "offset": 9}
        merged, conflicts = merge_json_three_way(base, main, pr)
        self.assertEqual(conflicts, [])
        self.assertEqual(merged, {"last_id": 11, "offset": 9})

    def test_same_scalar_changed_on_both_sides_is_conflict(self) -> None:
        _, conflicts = merge_json_three_way(
            {"title": "base"}, {"title": "main"}, {"title": "pr"}
        )
        self.assertTrue(conflicts)

    def test_unhashable_identity_is_conflict_not_type_error(self) -> None:
        # id-список в identity раньше ронял merge в TypeError (unhashable
        # type: 'list'), из-за чего publish закрывал PR вместо конфликта.
        base = {"items": [{"id": ["x"], "v": 1}]}
        main = {"items": [{"id": ["x"], "v": 2}]}
        pr = {"items": [{"id": ["x"], "v": 3}]}
        merged, conflicts = merge_json_three_way(base, main, pr)
        self.assertTrue(conflicts)
        self.assertEqual(merged, pr)

    def test_merge_json_lists_with_unhashable_key_is_conflict(self) -> None:
        merged, conflicts = _merge_json_lists(
            [{"id": ["x"]}], [{"id": ["x"]}], [{"id": ["x"]}], "id"
        )
        self.assertTrue(conflicts)
        self.assertEqual(merged, [{"id": ["x"]}])


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], text=True, capture_output=True, check=True
    )


class LocalRebaseTest(unittest.TestCase):
    """Настоящий git: PR-снимок data/news.json — устаревшая генерация base.

    data/news.json main-owned: при конфликте снимок PR выбрасывается
    целиком в пользу main (старый three-way [1,2,3] для неповторяющегося
    PR-item id=3 больше не применяется — это ручная дельта, см.
    MainOwnedNewsRebaseTest).
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.origin = self.root / "origin.git"
        subprocess.run(["git", "init", "--quiet", "--bare", str(self.origin)], check=True)
        self.seed = self.root / "seed"
        subprocess.run(["git", "clone", "--quiet", str(self.origin), str(self.seed)], check=True)
        git(self.seed, "config", "user.name", "test")
        git(self.seed, "config", "user.email", "test@local")
        git(self.seed, "checkout", "-q", "-b", "main")
        (self.seed / "data").mkdir()
        self.base_news = {
            "updated_at": "2026-12-15T00:00:00Z",
            "sources": ["rss-a", "rss-b"],
            "items": [{"id": 1, "title": "one"}, {"id": 2, "title": "two"}],
        }
        self._write_news(self.base_news)
        (self.seed / "app.js").write_text("console.log(1)\n", encoding="utf-8")
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-qm", "base")
        git(self.seed, "push", "-q", "origin", "main")

        self.branch = "harness/issue-1-777"
        git(self.seed, "checkout", "-q", "-b", self.branch)
        # PR-снимок: та же генерация base, но с другим updated_at и
        # обратным порядком sources/items; настоящая дельта PR — app.js.
        self._write_news({
            "updated_at": "2026-12-15T01:00:00Z",
            "sources": ["rss-b", "rss-a"],
            "items": [{"id": 2, "title": "two"}, {"id": 1, "title": "one"}],
        })
        (self.seed / "app.js").write_text("console.log(2)\n", encoding="utf-8")
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-qm", "pr news")
        git(self.seed, "push", "-q", "origin", self.branch)

        git(self.seed, "checkout", "-q", "main")
        self.main_news = {
            "updated_at": "2026-12-15T02:00:00Z",
            "sources": ["rss-a", "rss-b", "rss-c"],
            "items": [
                {"id": 1, "title": "one"},
                {"id": 2, "title": "two"},
                {"id": 3, "title": "main"},
            ],
        }
        self._write_news(self.main_news)
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-qm", "main news")
        git(self.seed, "push", "-q", "origin", "main")
        self.main_sha = git(self.seed, "rev-parse", "main").stdout.strip()

        self.work = self.root / "work"
        subprocess.run(
            ["git", "clone", "--quiet", "--depth=1", str(self.origin), str(self.work)],
            check=True,
        )
        git(self.work, "config", "user.name", "test")
        git(self.work, "config", "user.email", "test@local")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_news(self, snapshot: dict) -> None:
        (self.seed / "data" / "news.json").write_text(
            json.dumps(snapshot, indent=2) + "\n", encoding="utf-8"
        )

    def _branch_news(self) -> dict:
        proc = subprocess.run(
            ["git", "-C", str(self.origin), "show", f"{self.branch}:data/news.json"],
            text=True, capture_output=True, check=True,
        )
        return json.loads(proc.stdout)

    def test_conflicting_generated_json_is_regenerated_and_pushed(self) -> None:
        new_head = rebase_pr_branch(self.work, self.branch, "main", "")
        self.assertIsNotNone(new_head)
        self.assertEqual(len(new_head or ""), 40)
        # Main-owned: итоговый снимок целиком равен main-снимку.
        self.assertEqual(self._branch_news(), self.main_news)
        self.assertEqual(
            [item["id"] for item in self._branch_news()["items"]], [1, 2, 3]
        )
        # Настоящая дельта PR (app.js) после rebase сохранена.
        app_js = subprocess.run(
            ["git", "-C", str(self.origin), "show", f"{self.branch}:app.js"],
            text=True, capture_output=True, check=True,
        ).stdout
        self.assertEqual(app_js, "console.log(2)\n")
        # main не переписан.
        self.assertEqual(
            git(self.seed, "rev-parse", "main").stdout.strip(), self.main_sha
        )
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(self.origin), "rev-parse", "main"],
                text=True, capture_output=True, check=True,
            ).stdout.strip(),
            self.main_sha,
        )

    def test_unresolvable_conflict_returns_none_and_keeps_branch(self) -> None:
        # Скалярный конфликт: обе стороны поменяли одно и то же значение.
        (self.seed / "data" / "tg_state.json").write_text(
            json.dumps({"cursor": "base"}) + "\n", encoding="utf-8"
        )
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-qm", "state base")
        git(self.seed, "push", "-q", "origin", "main")
        git(self.seed, "checkout", "-q", self.branch)
        (self.seed / "data" / "tg_state.json").write_text(
            json.dumps({"cursor": "pr"}) + "\n", encoding="utf-8"
        )
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-qm", "pr state")
        git(self.seed, "push", "-q", "origin", self.branch)
        branch_before = git(
            self.seed, "rev-parse", self.branch
        ).stdout.strip()
        git(self.seed, "checkout", "-q", "main")
        (self.seed / "data" / "tg_state.json").write_text(
            json.dumps({"cursor": "main"}) + "\n", encoding="utf-8"
        )
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-qm", "main state")
        git(self.seed, "push", "-q", "origin", "main")

        self.assertIsNone(rebase_pr_branch(self.work, self.branch, "main", ""))
        self.assertEqual(
            git(self.seed, "rev-parse", self.branch).stdout.strip(), branch_before
        )


class MainOwnedNewsAllowlistTest(unittest.TestCase):
    def test_exact_allowlist_only_data_news_json(self) -> None:
        self.assertEqual(
            MAIN_OWNED_JSON_PATHS, frozenset({"data/news.json"})
        )
        self.assertTrue(is_main_owned_json("data/news.json"))
        self.assertTrue(is_main_owned_json("./data/news.json"))
        for path in (
            "data/tg_state.json",
            "data/news.json.bak",
            "news.json",
            "data/News.json",
        ):
            with self.subTest(path=path):
                self.assertFalse(is_main_owned_json(path))

    def test_can_discard_stale_snapshot_but_not_manual_deltas(self) -> None:
        base = {
            "updated_at": "t0",
            "sources": ["a", "b"],
            "items": [{"id": 1, "title": "one"}, {"id": 2, "title": "two"}],
        }
        main = {
            "updated_at": "t2",
            "sources": ["a", "b", "c"],
            "items": [
                {"id": 1, "title": "one"},
                {"id": 2, "title": "two"},
                {"id": 3, "title": "three"},
            ],
        }
        # Устаревшая генерация base: другой updated_at, обратный порядок
        # sources/items, но ни одного значения вне base/main.
        stale = {
            "updated_at": "t1",
            "sources": ["b", "a"],
            "items": [{"id": 2, "title": "two"}, {"id": 1, "title": "one"}],
        }
        self.assertTrue(can_discard_pr_news_snapshot(base, main, stale))
        self.assertTrue(can_discard_pr_news_snapshot(base, main, main))
        manual_variants = {
            "new item": {
                **stale,
                "items": [*stale["items"], {"id": 99, "title": "manual"}],
            },
            "new source": {**stale, "sources": ["a", "manual-source"]},
            "item new field": {
                **stale,
                "items": [{"id": 1, "title": "one", "manual": True}],
            },
            "top-level new field": {**stale, "manual": True},
            "modified item value": {
                **stale,
                "items": [{"id": 1, "title": "changed"}],
            },
        }
        for name, pr_snapshot in manual_variants.items():
            with self.subTest(name=name):
                self.assertFalse(
                    can_discard_pr_news_snapshot(base, main, pr_snapshot)
                )

    def test_deletion_semantics_respect_50_cap_rotation(self) -> None:
        # R3 (T46): пропажа элемента объяснима только ротацией 50-cap (снимок
        # на лимите и пропал ровно хвост). Лимит 50 общий для items и sources:
        # любая не-хвостовая пропажа, которую main не удалял, — ручная дельта
        # (fail-closed).

        def items(ids: list[int]) -> list[dict]:
            return [{"id": i, "title": f"item-{i}"} for i in ids]

        def sources(ids: list[int]) -> list[str]:
            return [f"src-{i}" for i in ids]

        base_items = list(range(1, 51))
        base_sources = list(range(1, 51))
        base = {
            "updated_at": "t0",
            "sources": sources(base_sources),
            "items": items(base_items),
        }
        # Main ротировал ленту (0 в голове) и добавил source 0, но старый
        # хвост 50 не удалял: его пропажа из PR требует объяснения.
        main = {
            "updated_at": "t2",
            "sources": sources([0, *base_sources]),
            "items": items([0, *base_items]),
        }

        def snapshot(item_ids: list[int], source_ids: list[int]) -> dict:
            return {
                "updated_at": "t1",
                "sources": sources(source_ids),
                "items": items(item_ids),
            }

        # Ротация items при лимите: снимок ровно на 50, пропал только самый
        # старый; sources не тронуты.
        rotated = snapshot(list(range(0, 50)), [0, *base_sources])
        self.assertTrue(can_discard_pr_news_snapshot(base, main, rotated))

        refused = {
            "middle item dropped": snapshot(
                [0, *base_items[:24], *base_items[25:]], base_sources
            ),
            "newest item dropped": snapshot(
                [0, *base_items[1:]], base_sources
            ),
            "incomplete counter": snapshot(base_items[:-1], base_sources),
            # Не-хвостовая пропажа source при снимке ровно на 50 не
            # объяснима ротацией: лимит есть, но пропадать обязан хвост.
            "middle source dropped": snapshot(
                base_items, [0, *base_sources[:24], *base_sources[25:]]
            ),
            "incomplete source counter": snapshot(
                base_items, base_sources[:-1]
            ),
        }
        for name, pr_snapshot in refused.items():
            with self.subTest(name=name):
                self.assertFalse(
                    can_discard_pr_news_snapshot(base, main, pr_snapshot)
                )

    def test_sources_rotation_respects_50_cap(self) -> None:
        # Тот же лимит 50 применяется к sources: хвостовая пропажа при
        # снимке ровно на лимите — ротация, а не ручная дельта.
        base_sources = [f"src-{i}" for i in range(1, 51)]
        items = [{"id": i, "title": f"item-{i}"} for i in range(1, 51)]
        base = {"updated_at": "t0", "sources": base_sources, "items": items}
        main = {
            "updated_at": "t2",
            "sources": ["src-0", *base_sources],
            "items": items,
        }

        def snapshot(source_ids: list[int]) -> dict:
            return {
                "updated_at": "t1",
                "sources": [f"src-{i}" for i in source_ids],
                "items": items,
            }

        # Снимок ровно на 50: добавлен src-0, пропал только хвост src-50.
        self.assertTrue(can_discard_pr_news_snapshot(
            base, main, snapshot([0, *range(1, 50)])
        ))
        refused = {
            "head dropped": snapshot([0, *range(2, 51)]),
            "middle dropped": snapshot(
                [0, *range(1, 25), *range(26, 51)]
            ),
            "below cap": snapshot(range(1, 50)),
        }
        for name, pr_snapshot in refused.items():
            with self.subTest(name=name):
                self.assertFalse(
                    can_discard_pr_news_snapshot(base, main, pr_snapshot)
                )

    def test_duplicate_entries_are_counted_as_multiset(self) -> None:
        # Пропажа одной копии дубля: set-identity её не видел, multiset видит.
        dup = {"id": 7, "title": "dup"}
        other = {"id": 8, "title": "other"}
        base = {"updated_at": "t0", "sources": ["a"], "items": [dup, dup, other]}
        main = {"updated_at": "t2", "sources": ["a"], "items": [dup, dup, other]}
        pr = {"updated_at": "t1", "sources": ["a"], "items": [dup, other]}
        self.assertFalse(can_discard_pr_news_snapshot(base, main, pr))
        # main тоже удалил копию → не ручная дельта PR.
        main_deleted = {**main, "items": [dup, other]}
        self.assertTrue(can_discard_pr_news_snapshot(base, main_deleted, pr))

    def test_invalid_bytes_are_refused_not_raised(self) -> None:
        # T4: невалидный UTF-8 в bytes-снимке → отказ (False), а не
        # UnicodeDecodeError; валидные bytes обрабатываются как текст.
        base = {"updated_at": "t0", "sources": ["a"], "items": [{"id": 1}]}
        main = {"updated_at": "t2", "sources": ["a", "b"],
                "items": [{"id": 1}, {"id": 2}]}
        stale = {"updated_at": "t1", "sources": ["a"], "items": [{"id": 1}]}
        self.assertTrue(can_discard_pr_news_snapshot(
            json.dumps(base).encode(),
            json.dumps(main).encode(),
            json.dumps(stale).encode(),
        ))
        self.assertFalse(can_discard_pr_news_snapshot(
            base, main, b"\xff\xfe\x00not-json"
        ))
        self.assertFalse(can_discard_pr_news_snapshot(
            base, b"\xffnot-utf8", stale
        ))
        self.assertFalse(can_discard_pr_news_snapshot(
            base, main, b'{"updated_at": "\xff"}'
        ))

    def test_deeply_nested_json_is_refused_not_raised(self) -> None:
        # Валидный JSON глубже лимита рекурсии парсера: json.loads бросает
        # RecursionError. Это невалидный снимок (fail-closed отказ), а не
        # падение merge трейсбеком.
        deep = "[" * 200_000 + "]" * 200_000
        base = {"updated_at": "t0", "sources": ["a"], "items": [{"id": 1}]}
        main = {"updated_at": "t2", "sources": ["a"], "items": [{"id": 1}]}
        self.assertFalse(can_discard_pr_news_snapshot(base, main, deep))
        self.assertFalse(can_discard_pr_news_snapshot(deep, main, base))

    @staticmethod
    def _nested_payload(depth: int, leaf: str = "0") -> str:
        return '{"k": ' * depth + leaf + "}" * depth

    def test_parseable_but_deep_json_is_refused_not_raised(self) -> None:
        # Валидный JSON, который json.loads ещё принимает, но глубже лимита
        # рекурсии json.dumps/сравнения в identity: отказ, не RecursionError.
        payload = self._nested_payload(30_000)
        base = '{"updated_at": "t0", "items": [{"payload": ' + payload + "}]}"
        main = '{"updated_at": "t1", "items": [{"payload": ' + payload + "}]}"
        pr = '{"updated_at": "t2", "items": [{"payload": ' + payload + "}]}"
        self.assertFalse(can_discard_pr_news_snapshot(base, main, pr))

    def test_normal_nested_json_still_works(self) -> None:
        # Контроль: обычная глубина не превращается в отказ.
        payload = self._nested_payload(10)
        base = '{"updated_at": "t0", "items": [{"payload": ' + payload + "}]}"
        main = '{"updated_at": "t1", "items": [{"payload": ' + payload + "}]}"
        pr = '{"updated_at": "t2", "items": [{"payload": ' + payload + "}]}"
        self.assertTrue(can_discard_pr_news_snapshot(base, main, pr))


class MainOwnedNewsRebaseTest(unittest.TestCase):
    """Настоящий git по сценариям main-owned data/news.json."""

    @staticmethod
    def _news_text(updated_at: str, sources: list, items: list) -> str:
        return json.dumps(
            {"updated_at": updated_at, "sources": sources, "items": items},
            indent=2,
        ) + "\n"

    def _build(self, *, base_files: dict, pr_files: dict, main_files: dict,
               pr_files_after: dict | None = None):
        from types import SimpleNamespace

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        origin = root / "origin.git"
        seed = root / "seed"
        subprocess.run(
            ["git", "init", "--quiet", "--bare", str(origin)], check=True
        )
        subprocess.run(
            ["git", "clone", "--quiet", str(origin), str(seed)], check=True
        )
        git(seed, "config", "user.name", "test")
        git(seed, "config", "user.email", "test@local")
        git(seed, "checkout", "-q", "-b", "main")

        def write(files: dict) -> None:
            for rel_path, text in files.items():
                target = seed / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")

        def commit_push(ref: str, message: str) -> None:
            git(seed, "add", "-A")
            git(seed, "commit", "-qm", message)
            git(seed, "push", "-q", "origin", ref)

        write(base_files)
        commit_push("main", "base")
        branch = "harness/issue-247-fixture"
        git(seed, "checkout", "-q", "-b", branch)
        write(pr_files)
        commit_push(branch, "pr")
        if pr_files_after:
            write(pr_files_after)
            commit_push(branch, "pr second")
        pr_before = git(seed, "rev-parse", branch).stdout.strip()
        git(seed, "checkout", "-q", "main")
        write(main_files)
        commit_push("main", "main")
        main_ref = git(origin, "rev-parse", "main").stdout.strip()

        work = root / "work"
        subprocess.run(
            ["git", "clone", "--quiet", "--depth=1", str(origin), str(work)],
            check=True,
        )
        git(work, "config", "user.name", "test")
        git(work, "config", "user.email", "test@local")
        return SimpleNamespace(
            origin=origin, work=work, branch=branch,
            pr_before=pr_before, main_ref=main_ref,
        )

    @staticmethod
    def _origin_show(sc, ref_path: str) -> str:
        return subprocess.run(
            ["git", "-C", str(sc.origin), "show", ref_path],
            text=True, capture_output=True, check=True,
        ).stdout

    def _origin_ref(self, sc, ref: str) -> str:
        return subprocess.run(
            ["git", "-C", str(sc.origin), "rev-parse", ref],
            text=True, capture_output=True, check=True,
        ).stdout.strip()

    def _build_247_like(self):
        base_news = self._news_text(
            "t0", ["a", "b"],
            [{"id": 1, "title": "one"}, {"id": 2, "title": "two"}],
        )
        pr_news = self._news_text(
            "t1", ["b", "a"],
            [{"id": 2, "title": "two"}, {"id": 1, "title": "one"}],
        )
        main_news = self._news_text(
            "t2", ["a", "b", "c"],
            [
                {"id": 1, "title": "one"},
                {"id": 2, "title": "two"},
                {"id": 3, "title": "three"},
            ],
        )
        sc = self._build(
            base_files={
                "data/news.json": base_news,
                "app.js": "console.log(1)\n",
            },
            pr_files={
                "data/news.json": pr_news,
                "app.js": "console.log(2)\n",
            },
            main_files={"data/news.json": main_news},
        )
        return sc, main_news

    def test_247_like_conflict_rebases_to_main_blob(self) -> None:
        sc, main_news = self._build_247_like()
        new_head = rebase_pr_branch(sc.work, sc.branch, "main", "")
        self.assertIsNotNone(new_head)
        branch_text = self._origin_show(sc, f"{sc.branch}:data/news.json")
        main_text = self._origin_show(sc, "main:data/news.json")
        # Blob взят из pinned base_head без переформатирования.
        self.assertEqual(branch_text, main_text)
        self.assertEqual(branch_text, main_news)
        self.assertEqual(
            [item["id"] for item in json.loads(branch_text)["items"]],
            [1, 2, 3],
        )
        self.assertEqual(
            self._origin_show(sc, f"{sc.branch}:app.js"), "console.log(2)\n"
        )
        self.assertEqual(self._origin_ref(sc, "main"), sc.main_ref)
        self.assertEqual(self._origin_ref(sc, sc.branch), new_head)
        self.assertNotEqual(new_head, sc.pr_before)

    def test_manual_new_item_source_or_field_is_refused(self) -> None:
        base_items = [{"id": 1, "title": "one"}, {"id": 2, "title": "two"}]
        main_items = [*base_items, {"id": 3, "title": "three"}]
        variants = {
            "new item": self._news_text(
                "t1", ["b", "a"],
                [*base_items, {"id": 99, "title": "manual"}],
            ),
            "new source": self._news_text(
                "t1", ["a", "b", "manual-source"], base_items
            ),
            "new field": self._news_text(
                "t1", ["b", "a"],
                [{"id": 1, "title": "one", "manual": True}, base_items[1]],
            ),
            # R3: удаление при счётчике ниже лимита 50 не объяснимо ротацией.
            "deleted newest item": self._news_text(
                "t1", ["b", "a"], base_items[1:]
            ),
            "deleted oldest item below cap": self._news_text(
                "t1", ["b", "a"], base_items[:1]
            ),
        }
        for name, pr_news in variants.items():
            with self.subTest(name=name):
                sc = self._build(
                    base_files={
                        "data/news.json": self._news_text(
                            "t0", ["a", "b"], base_items
                        ),
                        "app.js": "console.log(1)\n",
                    },
                    pr_files={
                        "data/news.json": pr_news,
                        "app.js": "console.log(2)\n",
                    },
                    main_files={
                        "data/news.json": self._news_text(
                            "t2", ["a", "b", "c"], main_items
                        )
                    },
                )
                self.assertIsNone(
                    rebase_pr_branch(sc.work, sc.branch, "main", "")
                )
                # Ветка PR не переписана, main не тронут.
                self.assertEqual(
                    self._origin_ref(sc, sc.branch), sc.pr_before
                )
                self.assertEqual(self._origin_ref(sc, "main"), sc.main_ref)

    def test_50_cap_rotation_deletion_rebases_to_main(self) -> None:
        # R3: пропажа самого старого элемента при снимке ровно на лимите 50 —
        # воспроизводимая ротация; снимок PR выбрасывается в пользу main.
        def items(ids: list[int]) -> list[dict]:
            return [{"id": i, "title": f"item-{i}"} for i in ids]

        rotated = items(range(0, 50))
        main_news = self._news_text(
            "t2", [f"s{i}" for i in range(0, 50)], rotated
        )
        sc = self._build(
            base_files={
                "data/news.json": self._news_text(
                    "t0", [f"s{i}" for i in range(1, 51)], items(range(1, 51))
                ),
                "app.js": "console.log(1)\n",
            },
            pr_files={
                "data/news.json": self._news_text(
                    "t1",
                    [f"s{i}" for i in range(49, -1, -1)],
                    list(reversed(rotated)),
                ),
                "app.js": "console.log(2)\n",
            },
            main_files={"data/news.json": main_news},
        )
        new_head = rebase_pr_branch(sc.work, sc.branch, "main", "")
        self.assertIsNotNone(new_head)
        self.assertEqual(
            self._origin_show(sc, f"{sc.branch}:data/news.json"), main_news
        )
        self.assertEqual(
            self._origin_show(sc, f"{sc.branch}:app.js"), "console.log(2)\n"
        )
        self.assertEqual(self._origin_ref(sc, "main"), sc.main_ref)

    def test_deletion_also_made_by_main_is_not_manual_delta(self) -> None:
        # «Кроме случая, когда main тоже удалил»: пропажа элемента, которую
        # main повторил, не ручная дельта PR → снимок выбрасывается в main.
        base_items = [
            {"id": 1, "title": "one"},
            {"id": 2, "title": "two"},
            {"id": 3, "title": "three"},
        ]
        variants = {
            "main deleted it too": (
                [base_items[0], base_items[1], {"id": 4, "title": "four"}],
                True,
            ),
            "main kept it": (
                [*base_items, {"id": 4, "title": "four"}],
                False,
            ),
        }
        for name, (main_items, discardable) in variants.items():
            with self.subTest(name=name):
                main_news = self._news_text("t2", ["a", "b"], main_items)
                sc = self._build(
                    base_files={
                        "data/news.json": self._news_text(
                            "t0", ["a", "b"], base_items
                        ),
                        "app.js": "console.log(1)\n",
                    },
                    pr_files={
                        "data/news.json": self._news_text(
                            "t1", ["b", "a"], base_items[:2]
                        ),
                        "app.js": "console.log(2)\n",
                    },
                    main_files={"data/news.json": main_news},
                )
                new_head = rebase_pr_branch(sc.work, sc.branch, "main", "")
                if discardable:
                    self.assertIsNotNone(new_head)
                    self.assertEqual(
                        self._origin_show(sc, f"{sc.branch}:data/news.json"),
                        main_news,
                    )
                    self.assertEqual(
                        self._origin_show(sc, f"{sc.branch}:app.js"),
                        "console.log(2)\n",
                    )
                else:
                    self.assertIsNone(new_head)
                    self.assertEqual(
                        self._origin_ref(sc, sc.branch), sc.pr_before
                    )
                self.assertEqual(self._origin_ref(sc, "main"), sc.main_ref)

    def test_refusal_reason_is_audited(self) -> None:
        # stderr-аудит несёт новую причину отказа (не содержимое ленты) для
        # обоих списков: items и sources судятся одинаково.
        base_items = [{"id": i, "title": f"item-{i}"} for i in range(1, 4)]
        variants = {
            # Удаление головы items короче лимита 50 не объяснимо.
            "items": self._news_text("t1", ["a"], base_items[1:]),
            # Пропажа source, которую main не удалял, тоже не объяснима.
            "sources": self._news_text("t1", [], base_items),
        }
        for key, pr_news in variants.items():
            with self.subTest(key=key):
                sc = self._build(
                    base_files={
                        "data/news.json": self._news_text(
                            "t0", ["a"], base_items
                        ),
                        "app.js": "console.log(1)\n",
                    },
                    pr_files={
                        "data/news.json": pr_news,
                        "app.js": "console.log(2)\n",
                    },
                    main_files={
                        "data/news.json": self._news_text(
                            "t2", ["a", "b"],
                            [*base_items, {"id": 4, "title": "four"}],
                        )
                    },
                )
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    self.assertIsNone(
                        rebase_pr_branch(sc.work, sc.branch, "main", "")
                    )
                audit = stderr.getvalue()
                self.assertIn(
                    "news data/news.json: refuse PR snapshot", audit
                )
                self.assertIn(
                    f"{key} dropped entries without 50-cap rotation", audit
                )
                self.assertEqual(
                    self._origin_ref(sc, sc.branch), sc.pr_before
                )
                self.assertEqual(self._origin_ref(sc, "main"), sc.main_ref)

    def test_deeply_nested_news_snapshot_is_refused_not_raised(self) -> None:
        # PR-снимок news.json глубже лимита рекурсии парсера: RecursionError
        # обязан стать отказом (rebase не пушится), а не трейсбеком.
        deep = "[" * 200_000 + "]" * 200_000 + "\n"
        sc = self._build(
            base_files={
                "data/news.json": self._news_text("t0", ["a"], [{"id": 1}]),
                "app.js": "console.log(1)\n",
            },
            pr_files={
                "data/news.json": deep,
                "app.js": "console.log(2)\n",
            },
            main_files={
                "data/news.json": self._news_text("t2", ["a"], [{"id": 1}])
            },
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertIsNone(rebase_pr_branch(sc.work, sc.branch, "main", ""))
        self.assertEqual(self._origin_ref(sc, sc.branch), sc.pr_before)
        self.assertEqual(self._origin_ref(sc, "main"), sc.main_ref)

    def test_deeply_nested_regenerable_json_is_refused_not_raised(self) -> None:
        # Generic regenerable data/*.json глубже лимита рекурсии: json.loads
        # проходит, но merge_json_three_way рекурсивен. Отказ (rebase не
        # пушится), а не трейсбек.
        depth = 1500

        def deep(leaf: str) -> str:
            return '{"k": ' * depth + leaf + "}" * depth + "\n"

        sc = self._build(
            base_files={"data/feed.json": deep("0"), "app.js": "console.log(1)\n"},
            pr_files={"data/feed.json": deep("1"), "app.js": "console.log(2)\n"},
            main_files={"data/feed.json": deep("2")},
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertIsNone(rebase_pr_branch(sc.work, sc.branch, "main", ""))
        self.assertEqual(self._origin_ref(sc, sc.branch), sc.pr_before)
        self.assertEqual(self._origin_ref(sc, "main"), sc.main_ref)

    def test_news_without_conflict_is_still_main_owned(self) -> None:
        # updated_at в начале файла, main добавляет item в конец длинного
        # списка: ханки далеки, git авто-мержит без конфликта. Итог после
        # rebase всё равно обязан быть main-снимком целиком.
        base_items = [
            {"id": i, "title": f"item-{i}", "link": f"https://example.test/{i}"}
            for i in range(1, 7)
        ]
        main_items = [
            *base_items,
            {"id": 7, "title": "item-7", "link": "https://example.test/7"},
        ]
        main_news = self._news_text("t0", ["a", "b"], main_items)
        sc = self._build(
            base_files={
                "data/news.json": self._news_text("t0", ["a", "b"], base_items),
                "app.js": "console.log(1)\n",
            },
            pr_files={
                "data/news.json": self._news_text("t1", ["a", "b"], base_items),
                "app.js": "console.log(2)\n",
            },
            main_files={"data/news.json": main_news},
        )
        new_head = rebase_pr_branch(sc.work, sc.branch, "main", "")
        self.assertIsNotNone(new_head)
        branch_text = self._origin_show(sc, f"{sc.branch}:data/news.json")
        self.assertEqual(branch_text, main_news)
        self.assertEqual(json.loads(branch_text)["items"], main_items)
        self.assertEqual(
            self._origin_show(sc, f"{sc.branch}:app.js"), "console.log(2)\n"
        )
        self.assertEqual(self._origin_ref(sc, "main"), sc.main_ref)

    def test_repeated_rebase_is_idempotent(self) -> None:
        sc, main_news = self._build_247_like()
        first = rebase_pr_branch(sc.work, sc.branch, "main", "")
        self.assertIsNotNone(first)
        self.assertEqual(self._origin_ref(sc, sc.branch), first)
        second = rebase_pr_branch(sc.work, sc.branch, "main", "")
        self.assertEqual(second, first)
        self.assertEqual(self._origin_ref(sc, sc.branch), first)
        self.assertEqual(
            self._origin_show(sc, f"{sc.branch}:data/news.json"), main_news
        )
        self.assertEqual(self._origin_ref(sc, "main"), sc.main_ref)

    def test_empty_amended_commit_is_allowed_after_blob_replace(self) -> None:
        # Последний коммит PR меняет только news.json. После замены blob на
        # main-снимок он становится пустым относительно родителя (родитель
        # уже несёт main-снимок) — amend обязан пройти с --allow-empty,
        # rebase не должен отменяться.
        base_items = [{"id": i, "title": f"item-{i}"} for i in range(1, 7)]
        main_items = [*base_items, {"id": 7, "title": "item-7"}]
        main_news = self._news_text("t0", ["a", "b"], main_items)
        sc = self._build(
            base_files={
                "data/news.json": self._news_text("t0", ["a", "b"], base_items),
                "app.js": "console.log(1)\n",
            },
            pr_files={"app.js": "console.log(2)\n"},
            pr_files_after={
                "data/news.json": self._news_text("t1", ["a", "b"], base_items),
            },
            main_files={"data/news.json": main_news},
        )
        new_head = rebase_pr_branch(sc.work, sc.branch, "main", "")
        self.assertIsNotNone(new_head)
        self.assertEqual(
            self._origin_show(sc, f"{sc.branch}:data/news.json"), main_news
        )
        self.assertEqual(
            self._origin_show(sc, f"{sc.branch}:app.js"), "console.log(2)\n"
        )
        self.assertEqual(self._origin_ref(sc, "main"), sc.main_ref)

    def test_audit_discard_and_keep_decisions_in_stderr(self) -> None:
        # T8: каждое решение main-owned news.json видно в stderr.
        sc, _ = self._build_247_like()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            new_head = rebase_pr_branch(sc.work, sc.branch, "main", "")
        self.assertIsNotNone(new_head)
        audit = err.getvalue()
        self.assertIn("news data/news.json: discard PR snapshot", audit)
        self.assertIn("news data/news.json: keep PR snapshot", audit)

    def test_audit_refuse_decision_in_stderr(self) -> None:
        base_items = [{"id": 1, "title": "one"}]
        sc = self._build(
            base_files={
                "data/news.json": self._news_text("t0", ["a"], base_items),
                "app.js": "console.log(1)\n",
            },
            pr_files={
                "data/news.json": self._news_text(
                    "t1", ["a"], [*base_items, {"id": 99, "title": "manual"}]
                ),
                "app.js": "console.log(2)\n",
            },
            main_files={
                "data/news.json": self._news_text(
                    "t2", ["a", "b"], [*base_items, {"id": 2, "title": "two"}]
                )
            },
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertIsNone(rebase_pr_branch(sc.work, sc.branch, "main", ""))
        self.assertIn("news data/news.json: refuse PR snapshot", err.getvalue())

    def test_tg_state_still_uses_three_way_merge(self) -> None:
        # data/tg_state.json не main-owned: прежний three-way путь.
        # Компактный однострочный JSON обе стороны правят на той же строке.
        news = self._news_text("t0", ["a"], [{"id": 1, "title": "one"}])
        sc = self._build(
            base_files={
                "data/news.json": news,
                "data/tg_state.json": json.dumps({"last_id": 10, "offset": 5}) + "\n",
                "app.js": "console.log(1)\n",
            },
            pr_files={
                "data/tg_state.json": json.dumps({"last_id": 10, "offset": 9}) + "\n",
                "app.js": "console.log(2)\n",
            },
            main_files={
                "data/tg_state.json": json.dumps({"last_id": 11, "offset": 5}) + "\n",
            },
        )
        new_head = rebase_pr_branch(sc.work, sc.branch, "main", "")
        self.assertIsNotNone(new_head)
        tg_state = json.loads(
            self._origin_show(sc, f"{sc.branch}:data/tg_state.json")
        )
        self.assertEqual(tg_state, {"last_id": 11, "offset": 9})
        self.assertEqual(
            self._origin_show(sc, f"{sc.branch}:app.js"), "console.log(2)\n"
        )
        self.assertEqual(self._origin_ref(sc, "main"), sc.main_ref)


class KeepPrOnConflictTest(unittest.TestCase):
    def test_record_failure_keep_pr_does_not_close_or_delete(self) -> None:
        from publish.run import record_failure

        core = mock.Mock()
        core.get_variable.return_value = "0"
        core.get_issue.return_value = {"number": 5, "labels": []}
        target = mock.Mock()
        with (
            mock.patch("publish.run.increment_failure", return_value=1),
            mock.patch("publish.run.upsert_progress"),
            mock.patch("publish.run.set_status"),
            mock.patch("publish.run.close_pr") as close,
            mock.patch("publish.run.log"),
        ):
            code = record_failure(
                core,
                "o/core",
                5,
                "MergeConflictError: PR #7 конфликт",
                target_api=target,
                target_repo="o/target",
                head="a" * 40,
                pr={"number": 7},
                branch="harness/issue-5-1",
                keep_pr=True,
            )
        self.assertEqual(code, 1)
        close.assert_not_called()
        target.delete_branch.assert_not_called()
        target.post.assert_called_once()
        self.assertIn("/issues/7/comments", target.post.call_args.args[0])

    def test_record_failure_give_up_wins_over_keep_pr(self) -> None:
        from publish.run import record_failure
        from scripts.common import GIVE_UP_LABEL

        core = mock.Mock()
        core.get_issue.return_value = {
            "number": 5,
            "labels": [{"name": GIVE_UP_LABEL}],
        }
        target = mock.Mock()
        with (
            mock.patch("publish.run.upsert_progress") as progress,
            mock.patch("publish.run.set_status"),
            mock.patch("publish.run.close_pr") as close,
            mock.patch("publish.run.log"),
        ):
            code = record_failure(
                core,
                "o/core",
                5,
                "MergeConflictError: PR #7 конфликт",
                target_api=target,
                target_repo="o/target",
                head="a" * 40,
                pr={"number": 7},
                branch="harness/issue-5-1",
                keep_pr=True,
            )
        self.assertEqual(code, 1)
        close.assert_not_called()
        target.delete_branch.assert_not_called()
        target.post.assert_not_called()
        progress.assert_not_called()

    def test_publish_passes_keep_pr_for_merge_conflict(self) -> None:
        from contextlib import ExitStack
        from types import SimpleNamespace

        from publish import run as publish_run

        core = mock.Mock()
        core.issue_comments.return_value = []
        target = mock.Mock()
        core.get_issue.return_value = {
            "number": 9,
            "title": "[fain] task",
            "body": "",
            "labels": [{"name": "harness:task"}, {"name": "target:fain"}],
        }
        pr = pull(7, "a" * 40, "clean")
        target.get_pull.return_value = pr
        target.pull_files.return_value = [{"filename": "x.py"}]
        args = SimpleNamespace(
            artifact_dir="artifact", target="sandbox", issue=9, run_id="777"
        )
        env = {
            "ISSUE_REPO": "o/core",
            "TARGET_REPO": "free-autonomy-harness/harness-sandbox",
            "TARGET_TOKEN": "target-token",
            "CORE_TOKEN": "core-token",
        }
        failure_reason = MergeConflictError("PR #7: конфликт data/news.json", head="a" * 40)
        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(__import__("os").environ, env, clear=True))
            stack.enter_context(
                mock.patch.object(publish_run, "GitHub", side_effect=[core, target])
            )
            stack.enter_context(mock.patch.object(
                publish_run, "load_meta",
                return_value={"base_sha": "a" * 40, "route": "test"},
            ))
            stack.enter_context(mock.patch.object(publish_run, "validate_meta"))
            stack.enter_context(mock.patch.object(
                publish_run, "load_patch", return_value=Path("patch.diff")
            ))
            stack.enter_context(mock.patch.object(publish_run, "clone_target"))
            stack.enter_context(mock.patch.object(publish_run, "apply_patch"))
            stack.enter_context(mock.patch.object(
                publish_run, "take_state",
                return_value={"iteration": 2, "finished": True, "plan": []},
            ))
            stack.enter_context(mock.patch.object(
                publish_run, "has_staged_changes", return_value=False
            ))
            stack.enter_context(mock.patch.object(
                publish_run, "verify_in_copy",
                return_value={"ok": True, "checks": [{"name": "t", "ok": True}]},
            ))
            stack.enter_context(mock.patch.object(
                publish_run, "find_open_pr", return_value=dict(pr)
            ))
            stack.enter_context(mock.patch.object(publish_run, "checkout_ref", return_value="a" * 40))
            stack.enter_context(mock.patch.object(
                publish_run, "wait_for_checks", return_value=(True, "ok")
            ))
            stack.enter_context(mock.patch.object(
                publish_run, "dispatch_and_wait_meta_review", return_value={"id": "88"}
            ))
            stack.enter_context(mock.patch.object(
                publish_run, "premerge_gate", return_value=(True, [])
            ))
            stack.enter_context(mock.patch.object(
                publish_run, "merge_pr", side_effect=failure_reason
            ))
            stack.enter_context(mock.patch.object(
                publish_run, "changed_files", return_value=["x.py"]
            ))
            stack.enter_context(mock.patch.object(publish_run, "post_state"))
            stack.enter_context(mock.patch.object(publish_run, "upsert_progress"))
            failure = stack.enter_context(mock.patch.object(
                publish_run, "record_failure", return_value=1
            ))
            self.assertEqual(publish_run.publish(args), 1)
        self.assertIs(failure.call_args.kwargs["keep_pr"], True)


if __name__ == "__main__":
    unittest.main()
