"""Core-часть quality-тестов (#208/#301, rework #297 после #280).

build_report/render_markdown классы исходного #297 (ValidPr/Patch/Cost/
Evidence/Aggregates) и CompareQualityTest тестируют leaf-скрипты
ab_report/ab_compare и в core не переносятся — они уходят в fah-shell PR
вместе с этими скриптами. Здесь: те же факты на уровне хелперов
scripts.ab_quality (бывший ab_report) + BatchQualityTest из #297 как есть.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ab_batch, ab_compare, ab_quality  # noqa: E402

PATCH_A = (
    "diff --git a/src/a.py b/src/a.py\n"
    "--- a/src/a.py\n"
    "+++ b/src/a.py\n"
    "@@ -1 +1 @@\n"
    "-old\n"
    "+new\n"
    "+new2\n"
)
PATCH_AB = PATCH_A + (
    "diff --git a/src/b.py b/src/b.py\n"
    "--- a/src/b.py\n"
    "+++ b/src/b.py\n"
    "@@ -1 +1 @@\n"
    "-x\n"
    "+y\n"
)
VERIFY_OK = [{"name": "unit", "ok": True}, {"name": "lint", "ok": True}]


class ComputeValidPrTest(unittest.TestCase):
    def test_valid_pr_true_from_all_facts(self) -> None:
        self.assertIs(ab_quality.compute_valid_pr(
            pr_exists=True, patch_size=3, patch_files=["src/a.py"],
            status="success", review_passed=True), True)

    def test_valid_pr_false_components(self) -> None:
        base = dict(pr_exists=True, patch_size=3, patch_files=["src/a.py"],
                    status="success", review_passed=True)
        self.assertIs(ab_quality.compute_valid_pr(
            **{**base, "patch_size": 0, "patch_files": []}), False)
        self.assertIs(ab_quality.compute_valid_pr(
            **{**base, "status": "partial"}), False)
        self.assertIs(ab_quality.compute_valid_pr(
            **{**base, "review_passed": False}), False)
        self.assertIs(ab_quality.compute_valid_pr(
            **{**base, "pr_exists": False}), False)

    def test_valid_pr_unknown_without_review_or_pr(self) -> None:
        # Нет review-evidence — unknown, а не ложное False/True.
        self.assertIsNone(ab_quality.compute_valid_pr(
            pr_exists=True, patch_size=3, patch_files=["src/a.py"],
            status="success", review_passed=None))
        # До find_pr в run_mode компонента PR ещё нет: unknown, не True.
        self.assertIsNone(ab_quality.compute_valid_pr(
            pr_exists=None, patch_size=3, patch_files=["src/a.py"],
            status="success", review_passed=True))


class PatchStatsTest(unittest.TestCase):
    def test_patch_size_counts_insertions_deletions_and_files(self) -> None:
        # a.py: -old +new +new2 = 3; b.py: -x +y = 2; заголовки +++/--- не считаются.
        self.assertEqual(ab_quality.parse_patch_text(PATCH_AB),
                         (5, ["src/a.py", "src/b.py"]))
        self.assertEqual(ab_quality.parse_patch_text(""), (0, []))

    def test_patch_stats_from_dir_missing_and_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            self.assertEqual(ab_quality.patch_stats_from_dir(run), (None, None))
            (run / "patch.diff").write_text("", encoding="utf-8")
            self.assertEqual(ab_quality.patch_stats_from_dir(run), (0, []))
            (run / "patch.diff").write_text(PATCH_A, encoding="utf-8")
            self.assertEqual(ab_quality.patch_stats_from_dir(run),
                             (3, ["src/a.py"]))

    def test_patch_partial_fallback_and_header_like_content(self) -> None:
        # Контентная строка "-- old comment" рендерится как "--- old comment",
        # "++ new comment" — как "+++ new comment": это не заголовки файлов.
        partial = (
            "diff --git a/src/p.py b/src/p.py\n"
            "--- a/src/p.py\n"
            "+++ b/src/p.py\n"
            "@@ -1,2 +1,2 @@\n"
            "--- old comment\n"
            "+++ new comment\n"
            " keep\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            (run / "patch-partial-glm.patch").write_text(partial, encoding="utf-8")
            self.assertEqual(ab_quality.patch_stats_from_dir(run),
                             (2, ["src/p.py"]))

    def test_patch_partial_prefers_newest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            old = run / "patch-partial-a.patch"
            new = run / "patch-partial-b.patch"
            old.write_text(
                "diff --git a/old.py b/old.py\n--- a/old.py\n+++ b/old.py\n"
                "@@ -1 +1 @@\n-x\n+y\n", encoding="utf-8")
            new.write_text(
                "diff --git a/new.py b/new.py\n--- a/new.py\n+++ b/new.py\n"
                "@@ -1 +1 @@\n-x\n+y\n", encoding="utf-8")
            os.utime(old, (1000, 1000))
            os.utime(new, (2000, 2000))
            self.assertEqual(ab_quality.patch_stats_from_dir(run),
                             (2, ["new.py"]))


class VerifyReviewHelpersTest(unittest.TestCase):
    def test_verify_last_attempt_wins_and_failures(self) -> None:
        retry = {"attempts": [
            {"verify": [{"name": "unit", "ok": False}]},
            {"verify": VERIFY_OK},
        ]}
        fail = {"attempts": [
            {"verify": [{"name": "unit", "ok": True}, {"name": "lint", "ok": False}]},
        ]}
        nochecks = {"attempts": [{"verify": []}]}
        broken = {"attempts": [{"verify": ["oops"]}]}
        self.assertIs(ab_quality.verify_passed_from_sources([retry]), True)
        self.assertIs(ab_quality.verify_passed_from_sources([fail]), False)
        # Пустые чеки — неизвестно, а не «пройдено».
        self.assertIsNone(ab_quality.verify_passed_from_sources([nochecks]))
        self.assertIs(ab_quality.verify_passed_from_sources([broken]), False)

    def test_verify_explicit_flag_fallback_without_checks(self) -> None:
        self.assertIs(ab_quality.verify_passed_from_sources(
            [{"verify_passed": True}]), True)
        self.assertIsNone(ab_quality.verify_passed_from_sources([{}]))

    def test_review_passed_from_words_and_flags(self) -> None:
        self.assertIs(ab_quality.review_passed_from_sources([{"review": "PASS"}]), True)
        self.assertIs(ab_quality.review_passed_from_sources([{"review": "approved"}]), True)
        self.assertIs(ab_quality.review_passed_from_sources([{"review": "FAIL"}]), False)
        self.assertIs(ab_quality.review_passed_from_sources(
            [{"review_passed": False}]), False)
        self.assertIsNone(ab_quality.review_passed_from_sources([{"review": "???"}]))
        self.assertIsNone(ab_quality.review_passed_from_sources([{}]))

    def test_review_from_agent_attempt_dict(self) -> None:
        # Реальный meta: attempts[-1]["review"] = dict субагента run_chain.
        passed = {"attempts": [
            {"review": {"status": "completed", "result": "FAIL: nope"}},
            {"review": {"status": "completed", "result": "PASS: looks good"}},
        ]}
        failed = {"attempts": [
            {"review": {"status": "completed", "result": "PASS"}},
            {"review": {"status": "completed", "result": "FAIL: broken"}},
        ]}
        errored = {"attempts": [
            {"review": {"status": "failed", "result": "", "error": "deadline"}},
        ]}
        unknown = {"attempts": [
            {"review": {"status": "completed", "result": "LGTM"}},
        ]}
        self.assertIs(ab_quality.review_passed_from_sources([passed]), True)
        self.assertIs(ab_quality.review_passed_from_sources([failed]), False)
        self.assertIs(ab_quality.review_passed_from_sources([errored]), False)
        self.assertIsNone(ab_quality.review_passed_from_sources([unknown]))
        # Явный verdict внутри dict важнее текста.
        self.assertIs(ab_quality.review_passed_from_sources(
            [{"review": {"verdict": "approve", "result": "FAIL"}}]), True)


class ScalarHelpersTest(unittest.TestCase):
    def test_int_str_file_list_edges(self) -> None:
        self.assertIsNone(ab_quality.int_or_none(True))  # bool — не число
        self.assertEqual(ab_quality.int_or_none("17"), 17)
        self.assertEqual(ab_quality.int_or_none(2.0), 2)
        self.assertIsNone(ab_quality.int_or_none(-1))
        self.assertIsNone(ab_quality.int_or_none("bogus"))
        self.assertEqual(ab_quality.str_or_none(" x "), "x")
        self.assertIsNone(ab_quality.str_or_none("  "))
        self.assertEqual(ab_quality.file_list_or_none([]), [])
        self.assertEqual(ab_quality.file_list_or_none(
            [{"path": "a.py"}, "b.py", "a.py"]), ["a.py", "b.py"])
        # Непустой, но ни одного читаемого пути — unknown, не [].
        self.assertIsNone(ab_quality.file_list_or_none([123]))

    def test_regression_files_scope_logic(self) -> None:
        self.assertEqual(ab_quality.regression_from(
            ["src/a.py", "src/b.py"], ["src/a.py"]), ["src/b.py"])
        self.assertEqual(ab_quality.regression_from(
            ["src/b.py", "src/a.py"], ["src/keep.py"]),
            ["src/a.py", "src/b.py"])  # отсортировано
        # Без scope или без списка файлов — unknown, а не [].
        self.assertIsNone(ab_quality.regression_from(["src/a.py"], None))
        self.assertIsNone(ab_quality.regression_from(None, ["src/a.py"]))

    def test_seed_or_none_and_sources(self) -> None:
        self.assertEqual(ab_quality.seed_or_none(0), 0)  # 0 валиден
        self.assertEqual(ab_quality.seed_or_none("42"), 42)
        self.assertIsNone(ab_quality.seed_or_none(True))  # bool — не seed
        self.assertIsNone(ab_quality.seed_or_none("bogus"))
        self.assertIsNone(ab_quality.seed_or_none(None))
        self.assertEqual(ab_quality.seed_from_sources(
            [{"seed": "bogus"}, {"seed": 7}], "seed"), 7)

    def test_cost_unknown_constant(self) -> None:
        self.assertEqual(ab_quality.COST_UNKNOWN, "unknown")


class FakeApi:
    """Минимум GitHub API для Batch.collect_metrics/run_mode без сети."""

    def __init__(self) -> None:
        self.variables: dict[tuple[str, str], str] = {}
        self.artifacts: dict[int, dict] = {}
        self.labels: list[tuple[str, int, list[str]]] = []

    def get_variable(self, repo, name):
        return self.variables.get((repo, name))

    def set_variable(self, repo, name, value):
        self.variables[(repo, name)] = value

    def delete_variable(self, repo, name):
        self.variables.pop((repo, name), None)

    def add_labels(self, repo, number, names):
        self.labels.append(("add", int(number), list(names)))

    def remove_label(self, repo, number, names):
        self.labels.append(("remove", int(number), list(names)))

    def download_artifact_named(self, repo, run_id, name, dest):
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        for filename, content in self.artifacts[int(run_id)].items():
            (dest / filename).write_text(content, encoding="utf-8")
        return dest


def make_batch_cfg(tmpdir: str) -> dict:
    return {
        "target": "fain",
        "target_repo": "o/fain",
        "issue_repo": "o/fah-core",
        "work_repo": "o/fah-work",
        "model_route": "glm-test",
        "report": str(Path(tmpdir) / "ab_batch_report.json"),
        "dry_run": True,
        "run_timeout": 60,
        "publish_timeout": 60,
    }


class BatchQualityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeApi()
        self.batch = ab_batch.Batch(self.fake, make_batch_cfg(self.tmp.name))

    def test_collect_metrics_quality_and_unknown_cost(self) -> None:
        meta = {
            "status": "success",
            "attempts": [{"kind": "route", "duration_s": 5, "verify": VERIFY_OK}],
            "retries": 1,
            "retry_reason": "verify failed",
            "scope_files": ["src/a.py"],
        }
        self.fake.artifacts[555] = {
            "meta.json": json.dumps(meta),
            "patch.diff": PATCH_AB,
            "usage-x.json": json.dumps({"estimated_cost_usd": 0.25, "api_calls": 1}),
        }
        metrics = self.batch.collect_metrics(555)
        self.assertEqual(metrics["cost_usd"], 0.25)
        self.assertEqual(metrics["patch_size"], 5)
        self.assertEqual(metrics["patch_files"], ["src/a.py", "src/b.py"])
        self.assertIs(metrics["verify_passed"], True)
        self.assertEqual(metrics["retries"], 1)
        self.assertEqual(metrics["retry_reason"], "verify failed")
        self.assertEqual(metrics["regression_files"], ["src/b.py"])

        self.fake.artifacts[556] = {"meta.json": json.dumps({"status": "success"})}
        metrics = self.batch.collect_metrics(556)
        self.assertEqual(metrics["cost_usd"], "unknown")
        self.assertIsNone(metrics["patch_size"])
        self.assertIsNone(metrics["verify_passed"])

    def test_collect_metrics_cost_without_price_is_unknown(self) -> None:
        # usage есть, но цены в файле нет: aggregate дал бы 0.0 — это не known.
        self.fake.artifacts[557] = {
            "meta.json": json.dumps({"status": "success"}),
            "usage-x.json": json.dumps(
                {"api_calls": 2, "input_tokens": 10, "output_tokens": 5}),
        }
        self.assertEqual(self.batch.collect_metrics(557)["cost_usd"], "unknown")
        # Одна строка с ценой, другая без — сумма неполная, значит unknown.
        self.fake.artifacts[558] = {
            "meta.json": json.dumps({"status": "success"}),
            "usage-a.json": json.dumps({"estimated_cost_usd": 0.25}),
            "usage-b.json": json.dumps({"api_calls": 1}),
        }
        self.assertEqual(self.batch.collect_metrics(558)["cost_usd"], "unknown")
        # Явная нулевая цена остаётся known.
        self.fake.artifacts[559] = {
            "meta.json": json.dumps({"status": "success"}),
            "usage-x.json": json.dumps({"api_calls": 1, "estimated_cost_usd": 0}),
        }
        self.assertEqual(self.batch.collect_metrics(559)["cost_usd"], 0.0)

    def test_collect_metrics_meta_fallbacks(self) -> None:
        self.fake.artifacts[560] = {"meta.json": json.dumps({
            "status": "success",
            "patch_size": 7,
            "files": ["src/m.py", {"path": "src/n.py"}],
            "merge_commit_sha": "c" * 40,
            "retry_count": 2,
            "retry_reason": "429",
        })}
        metrics = self.batch.collect_metrics(560)
        self.assertEqual(metrics["patch_size"], 7)
        self.assertEqual(metrics["patch_files"], ["src/m.py", "src/n.py"])
        self.assertEqual(metrics["merge_sha"], "c" * 40)
        self.assertEqual(metrics["retries"], 2)
        self.assertEqual(metrics["retry_reason"], "429")

        self.fake.artifacts[561] = {"meta.json": json.dumps({
            "status": "success",
            "patch_files": ["src/o.py"],
            "retries": 0,
            "retry_reason": "stale",
        })}
        metrics = self.batch.collect_metrics(561)
        self.assertEqual(metrics["patch_files"], ["src/o.py"])
        self.assertEqual(metrics["retries"], 0)
        self.assertIsNone(metrics["retry_reason"])  # 0 retries → причина не выводится

    def test_collect_metrics_review_attempt_evidence(self) -> None:
        self.fake.artifacts[562] = {"meta.json": json.dumps({
            "status": "success",
            "attempts": [
                {"kind": "preflight", "duration_s": 1.0},
                {"kind": "route", "duration_s": 2.0,
                 "review": {"status": "completed", "result": "PASS: ok"}},
            ],
        })}
        metrics = self.batch.collect_metrics(562)
        self.assertIs(metrics["review_passed"], True)
        self.assertEqual(metrics["attempts"], 1)  # preflight не считается

    def _run_leg(self, pr_number):
        self.batch.dispatch_and_wait = lambda *a, **k: {
            "id": 900, "conclusion": "success",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:01:00Z",
        }
        self.batch.collect_metrics = lambda run_id: {
            "attempts": 1, "wall_s": 10.0, "cost_usd": "unknown", "lessons": 0,
            "meta_status": "success", "patch_size": 3,
            "patch_files": ["src/a.py"], "verify_passed": True,
            "review_passed": True, "merge_sha": None, "retries": None,
            "retry_reason": None, "regression_files": None,
        }
        self.batch.find_pr = lambda *a, **k: pr_number
        entry: dict = {}
        pair = {"pair": "pair1", "baseline": 1, "retrieved": 2}
        return self.batch.run_mode(pair, "retrieved", 2, "a" * 40, entry)

    def test_run_mode_leg_carries_quality(self) -> None:
        result = self._run_leg(321)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["pr"], 321)
        self.assertIs(result["valid_pr"], True)
        self.assertEqual(result["cost_usd"], "unknown")
        self.assertEqual(result["patch_size"], 3)
        self.assertIs(result["verify_passed"], True)

    def test_run_mode_missing_pr_is_known_false(self) -> None:
        result = self._run_leg(None)
        self.assertIsNone(result["pr"])
        self.assertIs(result["valid_pr"], False)


class SourcesHelpersTest(unittest.TestCase):
    def test_pr_from_sources(self) -> None:
        self.assertEqual(ab_quality.pr_from_sources([{"pr": 42}]), (42, True))
        self.assertEqual(ab_quality.pr_from_sources([{"pr": 0}]), (None, False))
        self.assertEqual(ab_quality.pr_from_sources([{"pr": True}]), (None, True))
        self.assertEqual(ab_quality.pr_from_sources(
            [{"pr": {"number": 7}}]), (7, True))
        self.assertEqual(ab_quality.pr_from_sources(
            [{"pr_url": "https://github.com/o/r/pull/9"}]), (9, True))
        self.assertEqual(ab_quality.pr_from_sources(
            [{"url": "https://github.com/o/r/pull/10/files?x=1"}]), (10, True))
        # html_url из GitHub API распознаётся так же, как url (#367).
        self.assertEqual(ab_quality.pr_from_sources(
            [{"html_url": "https://github.com/o/r/pull/11"}]), (11, True))
        self.assertEqual(ab_quality.pr_from_sources([{}]), (None, None))

    def test_list_from_sources_priority_and_known_empty(self) -> None:
        self.assertEqual(
            ab_quality.list_from_sources(
                [{"files": ["a.py", {"path": "b.py"}, "a.py"]}], "patch_files", "files"),
            ["a.py", "b.py"],
        )
        # Пустой список — известное [], дальше по ключам/источникам не идём.
        self.assertEqual(
            ab_quality.list_from_sources([{"files": []}, {"files": ["x.py"]}], "files"),
            [],
        )
        # Мусор в первом источнике пропускается, берётся следующий.
        self.assertEqual(
            ab_quality.list_from_sources(
                [{"files": [123]}, {"scope_files": ["s.py"]}], "files", "scope_files"),
            ["s.py"],
        )
        self.assertIsNone(ab_quality.list_from_sources([{}], "files"))

    def test_load_dry_run_entries_forms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(ab_quality.load_dry_run_entries(root), {})
            path = root / "dry_run_prs.json"
            path.write_text(json.dumps(
                {"pair1": {"pr": 1}, "pair2": {"pr": 2}}), encoding="utf-8")
            self.assertEqual(ab_quality.load_dry_run_entries(root),
                             {"pair1": {"pr": 1}, "pair2": {"pr": 2}})
            path.write_text(json.dumps(
                {"run": "pair3", "patch_size": 3}), encoding="utf-8")
            self.assertEqual(ab_quality.load_dry_run_entries(root),
                             {"pair3": {"run": "pair3", "patch_size": 3}})
            path.write_text(json.dumps(
                [{"run": "pair4", "pr": 4}, {"pr": 5}]), encoding="utf-8")
            self.assertEqual(ab_quality.load_dry_run_entries(root),
                             {"pair4": {"run": "pair4", "pr": 4}})
            path.write_text("not json", encoding="utf-8")
            self.assertEqual(ab_quality.load_dry_run_entries(root), {})



class Ported367QualityTest(unittest.TestCase):
    """#367: quality-факты, которых не было в ab_quality (diffstat, glob-scope,
    retry-хелперы, общий extract_quality)."""

    def test_patch_size_from_sources_forms(self) -> None:
        self.assertEqual(
            ab_quality.patch_size_from_sources([{"patch_size": 7}]), 7)
        self.assertEqual(
            ab_quality.patch_size_from_sources(
                [{"diffstat": {"additions": 10, "deletions": 2}}]), 12)
        self.assertEqual(
            ab_quality.patch_size_from_sources(
                [{"diffstat": {"insertions": 3, "deletions": 1}}]), 4)
        self.assertEqual(
            ab_quality.patch_size_from_sources(
                [{"diffstat": {"total_lines": 9}}]), 9)
        self.assertEqual(
            ab_quality.patch_size_from_sources([{"patch": PATCH_AB}]), 5)
        self.assertEqual(
            ab_quality.patch_size_from_sources(
                [{"diffstat": [{"additions": 1, "deletions": 0}, PATCH_A]}]), 4)
        # Первый читаемый источник побеждает; мусор пропускается.
        self.assertEqual(
            ab_quality.patch_size_from_sources(
                [{"patch_size": None},
                 {"diffstat": {"additions": 2, "deletions": 3}}]), 5)

    def test_patch_size_from_sources_unknown_not_zero(self) -> None:
        for sources in (
            [{}],
            [{"patch_size": "not a diff"}],
            [{"diffstat": {"additions": 1}}],  # нет deletions
            [{"diffstat": [{"additions": 1, "deletions": 0}, "garbage"]}],
        ):
            with self.subTest(sources=sources):
                self.assertIsNone(ab_quality.patch_size_from_sources(sources))
        # Пустой diff и нулевой diffstat — известный 0, не unknown.
        self.assertEqual(
            ab_quality.patch_size_from_sources([{"patch": ""}]), 0)
        self.assertEqual(
            ab_quality.patch_size_from_sources(
                [{"diffstat": {"additions": 0, "deletions": 0}}]), 0)

    def test_regression_from_glob_and_directory_scope(self) -> None:
        files = ["src/z.py", "src/a.py", "README.md", "tests/test_x.py"]
        self.assertEqual(
            ab_quality.regression_from(files, ["src/**", "tests/"]),
            ["README.md"])
        # Точные имена и прежнее поведение не изменились.
        self.assertEqual(
            ab_quality.regression_from(["src/a.py", "src/b.py"], ["src/a.py"]),
            ["src/b.py"])

    def test_scope_files_from_sources_forms(self) -> None:
        self.assertEqual(
            ab_quality.scope_files_from_sources([{"scope_files": ["src/**"]}]),
            ["src/**"])
        self.assertEqual(
            ab_quality.scope_files_from_sources(
                [{"task_scope": {"files": ["docs/**"]}}]), ["docs/**"])
        self.assertEqual(
            ab_quality.scope_files_from_sources(
                [{"issue": {"allowed_files": ["tests/**"]}}]), ["tests/**"])
        # Пустой scope — отсутствие правил, а не запрет всего.
        self.assertIsNone(
            ab_quality.scope_files_from_sources([{"scope_files": []}]))
        self.assertIsNone(ab_quality.scope_files_from_sources([{}]))

    def test_verify_check_with_error_is_failure_even_if_ok(self) -> None:
        meta = {"verify": [{"name": "unit", "ok": True, "error": "boom"}]}
        self.assertIs(ab_quality.verify_passed_from_sources([meta]), False)
        ok = {"verify": [{"name": "unit", "ok": True, "error": ""}]}
        self.assertIs(ab_quality.verify_passed_from_sources([ok]), True)

    def test_retries_and_reason_helpers(self) -> None:
        self.assertEqual(
            ab_quality.retries_from_sources([{"retry_count": 2}]), 2)
        self.assertEqual(
            ab_quality.retry_reason_from_sources(
                [{"retries": 1, "retry_reason": "verify failed"}]),
            "verify failed")
        # Fallback на последнюю попытку, когда явного поля нет.
        self.assertEqual(
            ab_quality.retry_reason_from_sources(
                [{"attempts": [{"retry_reason": "429"},
                               {"retry_reason": "timeout"}]}]),
            "timeout")
        # Ноль повторов гасит устаревшую причину; attempts не догадка.
        self.assertIsNone(ab_quality.retry_reason_from_sources(
            [{"retries": 0, "retry_reason": "stale"}]))
        self.assertIsNone(ab_quality.retry_reason_from_sources(
            [{"attempts": [{}, {}]}]))
        self.assertIsNone(ab_quality.retry_reason_from_sources([{}]))

    def test_nested_pr_sources_are_flattened(self) -> None:
        pr = {"review": "PASS", "diffstat": {"additions": 2, "deletions": 1}}
        sources = ab_quality.nested_sources([{"pr": pr}, {"x": 1}])
        self.assertEqual(sources, [{"pr": pr}, pr, {"x": 1}])

    def test_extract_quality_composes_evidence(self) -> None:
        quality = ab_quality.extract_quality(
            {"status": "success"},
            {"pr": 17, "review": "PASS",
             "diffstat": {"additions": 10, "deletions": 2}},
        )
        self.assertEqual(quality["pr"], 17)
        self.assertIs(quality["valid_pr"], True)
        self.assertEqual(quality["patch_size"], 12)
        self.assertIsNone(quality["verify_passed"])
        self.assertIsNone(quality["merge_sha"])

    def test_extract_quality_failure_dominates_and_missing_is_unknown(self) -> None:
        good = {"pr": 17, "review": "PASS",
                "diffstat": {"additions": 10, "deletions": 2}}
        failures = {
            "status": ({"status": "failed"}, good),
            "review": ({"status": "success"}, {**good, "review": "FAIL"}),
            "patch": ({"status": "success"},
                      {**good, "diffstat": {"additions": 0, "deletions": 0}}),
        }
        for name, (meta, outcome) in failures.items():
            with self.subTest(failure=name):
                self.assertIs(
                    ab_quality.extract_quality(meta, outcome)["valid_pr"], False)
        unknowns = {
            "pr": ({"status": "success"},
                   {"review": "PASS",
                    "diffstat": {"additions": 1, "deletions": 0}}),
            "patch": ({"status": "success"}, {"pr": 1, "review": "PASS"}),
            "status": ({}, good),
            "review": ({"status": "success"},
                       {"pr": 1, "diffstat": {"additions": 1, "deletions": 0}}),
        }
        for name, (meta, outcome) in unknowns.items():
            with self.subTest(unknown=name):
                self.assertIsNone(
                    ab_quality.extract_quality(meta, outcome)["valid_pr"])

    def test_extract_quality_sources_priority_and_scope(self) -> None:
        meta = {
            "status": "success",
            "files": ["src/a.py", "README.md"],
            "task_scope": {"files": ["src/**"]},
            "merge_sha": "from-meta",
        }
        outcome = {"merge_sha": "from-outcome", "retries": 1,
                   "retry_reason": "verify failed"}
        quality = ab_quality.extract_quality(meta, outcome)
        self.assertEqual(quality["merge_sha"], "from-outcome")
        self.assertEqual(quality["retries"], 1)
        self.assertEqual(quality["retry_reason"], "verify failed")
        self.assertEqual(quality["regression_files"], ["README.md"])


def arm(**overrides) -> dict:
    data = {
        "status": "success", "pr": 1, "attempts": 1, "wall_s": 100.0,
        "cost_usd": 0.01, "lessons": 0,
    }
    data.update(overrides)
    return data


class CompareQualityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def compare(self, pairs: list[dict], **kwargs) -> dict:
        path = self.root / "ab_batch_report.json"
        path.write_text(json.dumps({
            "version": 1, "status": "completed",
            "finished_at": "2026-01-01T00:00:00+00:00",
            "pairs": pairs,
        }), encoding="utf-8")
        return ab_compare.compare([str(path)], **kwargs)

    def test_quality_rates_unknown_excluded_and_winner_unchanged(self) -> None:
        pairs = [
            {"pair": "p1",
             "baseline": arm(valid_pr=True, verify_passed=True,
                             merge_sha="abc123", patch_size=10, retries=1,
                             cost_usd="unknown",
                             regression_files=["src/b.py"]),
             "retrieved": arm(valid_pr=False, verify_passed=None,
                              merged=False, patch_size=20, retries=None,
                              cost_usd=0.02, regression_files=[])},
            {"pair": "p2", "baseline": arm(cost_usd="unknown"),
             "retrieved": arm(cost_usd="unknown")},
        ]
        result = self.compare(pairs, min_pairs=2)
        baseline, retrieved = result["baseline"], result["retrieved"]
        self.assertEqual(baseline["valid_pr_rate"], 1.0)
        self.assertEqual(baseline["valid_pr_known"], 1)
        self.assertEqual(retrieved["valid_pr_rate"], 0.0)
        self.assertEqual(baseline["verify_pass_rate"], 1.0)
        self.assertIsNone(retrieved["verify_pass_rate"])
        self.assertEqual(baseline["merge_rate"], 1.0)
        self.assertEqual(retrieved["merge_rate"], 0.0)
        self.assertEqual(baseline["patch_size_avg"], 10.0)
        self.assertEqual(retrieved["patch_size_avg"], 20.0)
        self.assertEqual(baseline["retries_sum"], 1)
        self.assertIsNone(retrieved["retries_sum"])
        self.assertEqual(baseline["regression_files_total"], 1)
        self.assertEqual(retrieved["regression_files_total"], 0)
        # "unknown" cost не посчитан нулём: у baseline нет известных стоимостей.
        self.assertIsNone(baseline["cost_usd_sum"])
        self.assertEqual(baseline["cost_usd_count"], 0)
        self.assertEqual(result["delta"]["valid_pr_rate"], -1.0)
        self.assertIsNone(result["delta"]["verify_pass_rate"])
        # Вердикт прежний: success PR и wall равны, cost baseline неизвестен.
        self.assertEqual(result["winner"], "tie")
        markdown = ab_compare.format_md(result)
        self.assertIn("valid PR rate", markdown)
        self.assertIn("verify pass rate", markdown)

    def test_old_report_without_quality_fields(self) -> None:
        result = self.compare([
            {"pair": "p1", "baseline": arm(), "retrieved": arm()},
        ])
        self.assertIsNone(result["baseline"]["valid_pr_rate"])
        self.assertIsNone(result["baseline"]["verify_pass_rate"])
        self.assertIsNone(result["baseline"]["merge_rate"])
        self.assertIsNone(result["delta"]["valid_pr_rate"])
        markdown = ab_compare.format_md(result)
        self.assertIn("valid PR rate", markdown)
        self.assertIn("n/a", markdown)



if __name__ == "__main__":
    unittest.main()
