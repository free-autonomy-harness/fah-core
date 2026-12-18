from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ab_report import (  # noqa: E402
    UNKNOWN,
    baseline_prompt_check,
    build_report,
    derive_mode,
    extract_quality,
    group_pairs,
    render_markdown,
)


def make_run(
    root: Path,
    name: str,
    *,
    status: str,
    memory: dict | None,
    cost: float = 0.5,
    issue_body: str | None = None,
    prompt: str | None = None,
    extra_meta: dict | None = None,
) -> Path:
    run = root / name
    run.mkdir(parents=True)
    meta = {
        "status": status,
        "route": "nemotron",
        "model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "attempts": [
            {"kind": "preflight", "duration_s": 1},
            {"kind": "route", "duration_s": 60},
            {"kind": "route", "duration_s": 30},
        ],
    }
    if issue_body is not None:
        meta["issue_body"] = issue_body
    if extra_meta:
        meta.update(extra_meta)
    (run / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    if memory is not None:
        (run / "memory.json").write_text(json.dumps(memory), encoding="utf-8")
    if prompt is not None:
        (run / "prompt.txt").write_text(prompt, encoding="utf-8")
    (run / "usage.json").write_text(
        json.dumps({"api_calls": 3, "input_tokens": 100, "output_tokens": 50,
                    "estimated_cost": cost}),
        encoding="utf-8",
    )
    return run


def body_hash(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


class AbReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def test_mode_derivation(self) -> None:
        self.assertEqual(derive_mode({}), "baseline")
        self.assertEqual(derive_mode({"enabled": False, "shadow": False}), "baseline")
        self.assertEqual(derive_mode({"enabled": False, "shadow": True}), "shadow")
        self.assertEqual(derive_mode({"enabled": True, "shadow": True}), "retrieved")
        self.assertEqual(
            derive_mode({"playbook": True, "shadow": False, "enabled": False}),
            "playbook",
        )
        # Shadow означает «prompt не менять»: даже включённый playbook не должен
        # превращать такой прогон в отдельный экспериментальный режим.
        self.assertEqual(
            derive_mode({"playbook": True, "shadow": True, "enabled": False}),
            "shadow",
        )
        self.assertEqual(
            derive_mode({"playbook": True, "shadow": False, "enabled": True}),
            "retrieved",
        )

    def test_report_groups_modes_and_aggregates(self) -> None:
        make_run(self.dir, "run-baseline", status="success", memory={})
        make_run(self.dir, "run-shadow", status="success",
                 memory={"enabled": False, "shadow": True, "lesson_ids": ["a"],
                         "filtered": {"skipped": {"expired": 2}}})
        make_run(self.dir, "run-retrieved", status="partial",
                 memory={"enabled": True, "lesson_ids": ["a", "b"]})
        outcomes = {"run-baseline": {"merged": True, "reverted": False, "iterations": 1},
                    "run-shadow": {"merged": True, "reverted": False, "iterations": 1},
                    "run-retrieved": {"merged": False, "reverted": True, "iterations": 2}}
        (self.dir.parent / "outcomes.json").write_text(json.dumps(outcomes))
        report = build_report(self.dir, self.dir.parent / "outcomes.json")
        self.assertEqual([r["run"] for r in report["rows"]],
                         ["run-baseline", "run-retrieved", "run-shadow"])
        self.assertEqual(report["by_mode"]["baseline"]["runs"], 1)
        self.assertEqual(report["by_mode"]["shadow"]["runs"], 1)
        self.assertEqual(report["by_mode"]["retrieved"]["runs"], 1)
        self.assertEqual(report["by_mode"]["shadow"]["avg_lessons_selected"], 1)
        self.assertEqual(report["rows"][2]["lessons_skipped"], 2)
        self.assertEqual(report["by_mode"]["baseline"]["merged_rate"], 1.0)
        self.assertEqual(report["by_mode"]["retrieved"]["merged_rate"], 0.0)
        self.assertEqual(report["by_mode"]["retrieved"]["revert_rate"], 1.0)
        self.assertEqual(report["rows"][0]["api_calls"], 3)
        self.assertEqual(report["rows"][0]["wall_time_s"], 91.0)

    def test_playbook_mode_has_own_aggregate_and_digest(self) -> None:
        make_run(
            self.dir,
            "run-playbook",
            status="success",
            memory={"playbook": True, "shadow": False, "enabled": False,
                    "playbook_sha256": "abc123"},
        )
        report = build_report(self.dir, None)
        self.assertEqual(report["rows"][0]["mode"], "playbook")
        self.assertEqual(report["rows"][0]["playbook_sha256"], "abc123")
        self.assertEqual(report["by_mode"]["playbook"]["runs"], 1)
        self.assertEqual(report["by_mode"]["baseline"]["runs"], 0)
        markdown = render_markdown(report)
        self.assertIn("| playbook | 1 |", markdown)

    def test_empty_memory_json_is_baseline_and_missing_run_skipped(self) -> None:
        make_run(self.dir, "run-1", status="success", memory=None)
        (self.dir / "run-2").mkdir()  # без meta.json — пропускается
        report = build_report(self.dir, None)
        self.assertEqual(len(report["rows"]), 1)
        self.assertEqual(report["rows"][0]["mode"], "baseline")
        self.assertIsNone(report["by_mode"]["baseline"]["merged_rate"])

    def test_revert_rate_uses_known_outcomes_only(self) -> None:
        """Неполный outcomes.json не разбавляет долю откатов unknown-прогонами."""
        make_run(self.dir, "run-1", status="success", memory={"enabled": True})
        make_run(self.dir, "run-2", status="success", memory={"enabled": True})
        make_run(self.dir, "run-3", status="success", memory={"enabled": True})
        outcomes = {"run-1": {"reverted": True, "merged": False}}
        (self.dir.parent / "outcomes.json").write_text(json.dumps(outcomes))
        report = build_report(self.dir, self.dir.parent / "outcomes.json")
        self.assertEqual(report["by_mode"]["retrieved"]["revert_rate"], 1.0)
        self.assertEqual(report["by_mode"]["retrieved"]["merged_rate"], 0.0)
        # Без исходов метрика не определена, а не 0%.
        self.assertIsNone(
            build_report(self.dir, None)["by_mode"]["retrieved"]["revert_rate"]
        )

    def test_markdown_table_renders(self) -> None:
        make_run(self.dir, "run-shadow", status="success",
                 memory={"shadow": True, "lesson_ids": ["a"]})
        text = render_markdown(build_report(self.dir, None))
        self.assertIn("| режим | прогонов |", text)
        self.assertIn("| baseline |", text)
        self.assertIn("| shadow | 1 |", text)
        self.assertIn("Вердикт", text)


class AbQualityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()
        self.good_outcome = {
            "pr": 17,
            "review": "PASS",
            "diffstat": {"additions": 10, "deletions": 2},
        }

    def test_valid_pr_requires_every_positive_prerequisite(self) -> None:
        quality = extract_quality({"status": "success"}, self.good_outcome)
        self.assertIs(quality["valid_pr"], True)
        self.assertEqual(quality["patch_size"], 12)

    def test_valid_pr_explicit_failure_dominates_other_evidence(self) -> None:
        cases = {
            "pr": ({"status": "success"}, {**self.good_outcome, "pr": None}),
            "patch": (
                {"status": "success"},
                {**self.good_outcome, "diffstat": {"additions": 0, "deletions": 0}},
            ),
            "status": ({"status": "failed"}, self.good_outcome),
            "review": ({"status": "success"}, {**self.good_outcome, "review": "FAIL"}),
        }
        for name, (meta, outcome) in cases.items():
            with self.subTest(prerequisite=name):
                self.assertIs(extract_quality(meta, outcome)["valid_pr"], False)

    def test_valid_pr_missing_each_prerequisite_is_unknown(self) -> None:
        cases = {
            "pr": (
                {"status": "success"},
                {"review": "PASS", "diffstat": {"additions": 1, "deletions": 0}},
            ),
            "patch": ({"status": "success"}, {"pr": 1, "review": "PASS"}),
            "status": ({}, self.good_outcome),
            "review": (
                {"status": "success"},
                {"pr": 1, "diffstat": {"additions": 1, "deletions": 0}},
            ),
        }
        for name, (meta, outcome) in cases.items():
            with self.subTest(prerequisite=name):
                self.assertIs(extract_quality(meta, outcome)["valid_pr"], UNKNOWN)

    def test_bare_url_field_is_not_pr_evidence(self) -> None:
        """Голый `url` (issue/прогон) не доказывает существование PR."""
        meta = {"status": "success", "url": "https://example.com/issues/1"}
        no_pr_outcome = {
            "review": "PASS",
            "diffstat": {"additions": 10, "deletions": 2},
        }
        self.assertIs(extract_quality(meta, no_pr_outcome)["valid_pr"], UNKNOWN)
        # Однозначные PR-поля по-прежнему считаются доказательством.
        for key in ("pr", "pr_number", "number", "pr_url", "html_url"):
            outcome = {**self.good_outcome, key: 17 if key != "pr_url" and key != "html_url" else "https://example.com/pull/17"}
            self.assertIs(extract_quality(meta, outcome)["valid_pr"], True, key)

    def test_inconclusive_review_verdict_is_unknown_not_failure(self) -> None:
        """`pending`/`unknown` у review — нет вердикта, а не провал PR."""
        for verdict in ("pending", "unknown", "n/a", ""):
            outcome = {**self.good_outcome, "review": verdict}
            with self.subTest(verdict=verdict):
                self.assertIs(extract_quality({"status": "success"}, outcome)["valid_pr"], UNKNOWN)
        # Явный другой вердикт — по-прежнему провал.
        failed = {**self.good_outcome, "review": "CHANGES_REQUESTED"}
        self.assertIs(extract_quality({"status": "success"}, failed)["valid_pr"], False)

    def test_verify_requires_nonempty_all_ok_checks_without_errors(self) -> None:
        meta = {
            "status": "success",
            "attempts": [
                {"kind": "route", "verify": [{"name": "unit", "ok": True}]},
                {"kind": "route", "verify": [{"name": "config", "ok": True}]},
            ],
        }
        self.assertIs(extract_quality(meta)["verify_passed"], True)
        failed = {"verify": {"checks": [{"name": "unit", "ok": False}]}}
        self.assertIs(extract_quality(failed)["verify_passed"], False)
        errored = {"verify": {"checks": [{"name": "unit", "ok": True, "error": "boom"}]}}
        self.assertIs(extract_quality(errored)["verify_passed"], False)

    def test_verify_missing_empty_or_malformed_is_not_vacuous_success(self) -> None:
        for meta in (
            {},
            {"verify": []},
            {"verify": {"checks": []}},
            {"verify": [{"name": "unit"}]},
            {"verify": {"ok": True}},
        ):
            with self.subTest(meta=meta):
                self.assertIs(extract_quality(meta)["verify_passed"], UNKNOWN)

    def test_known_retry_patch_regression_and_real_merge(self) -> None:
        make_run(
            self.dir,
            "run-retrieved",
            status="success",
            memory={"enabled": True},
            cost=0,
            extra_meta={
                "retries": 2,
                "retry_reason": "verify failed",
                "files": ["src/z.py", "README.md", "src/a.py", "README.md"],
                "scope_files": ["src/**"],
                "verify_checks": [{"name": "unit", "ok": True}],
            },
        )
        outcomes = {
            "run-retrieved": {
                **self.good_outcome,
                "merged": True,
                "merge_sha": "abc123",
            }
        }
        outcomes_path = self.dir.parent / "outcomes.json"
        outcomes_path.write_text(json.dumps(outcomes), encoding="utf-8")
        first = build_report(self.dir, outcomes_path)
        second = build_report(self.dir, outcomes_path)
        self.assertEqual(first, second)
        row = first["rows"][0]
        self.assertIs(row["valid_pr"], True)
        self.assertIs(row["verify_passed"], True)
        self.assertEqual(row["retries"], 2)
        self.assertEqual(row["retry_reason"], "verify failed")
        self.assertEqual(row["regression_files"], ["README.md"])
        self.assertEqual(row["patch_size"], 12)
        self.assertEqual(row["merge_sha"], "abc123")
        self.assertEqual(row["cost_usd"], 0.0)  # записанный ноль — известная стоимость
        aggregate = first["by_mode"]["retrieved"]
        self.assertEqual(aggregate["valid_pr_rate"], 1.0)
        self.assertEqual(aggregate["verify_passed_rate"], 1.0)
        self.assertEqual(aggregate["merge_rate"], 1.0)
        self.assertEqual(aggregate["total_cost_usd"], 0.0)
        self.assertEqual(aggregate["regression_files"], ["README.md"])

    def test_old_minimal_artifacts_keep_legacy_metrics_and_unknown_quality(self) -> None:
        run = make_run(self.dir, "run-baseline", status="success", memory={})
        (run / "usage.json").unlink()
        report = build_report(self.dir, None)
        row = report["rows"][0]
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["wall_time_s"], 91.0)
        self.assertEqual(row["api_calls"], 0)
        for field in (
            "valid_pr",
            "verify_passed",
            "merge_sha",
            "retries",
            "retry_reason",
            "regression_files",
            "patch_size",
            "cost_usd",
        ):
            self.assertEqual(row[field], UNKNOWN, field)
        # Два route attempts — не доказательство двух retry.
        self.assertEqual(row["retries"], UNKNOWN)
        aggregate = report["by_mode"]["baseline"]
        self.assertEqual(aggregate["valid_pr_rate"], UNKNOWN)
        self.assertEqual(aggregate["valid_pr_known"], 0)
        self.assertEqual(aggregate["valid_pr_unknown"], 1)
        self.assertEqual(aggregate["total_cost_usd"], UNKNOWN)

    def test_partial_known_cost_does_not_become_complete_zero_total(self) -> None:
        make_run(self.dir, "run-1", status="success", memory={"enabled": True}, cost=0)
        missing = make_run(
            self.dir, "run-2", status="success", memory={"enabled": True}, cost=0.5
        )
        (missing / "usage.json").unlink()
        aggregate = build_report(self.dir, None)["by_mode"]["retrieved"]
        self.assertEqual(aggregate["total_cost_usd"], UNKNOWN)
        self.assertEqual(aggregate["known_cost_usd_total"], 0.0)
        self.assertEqual(aggregate["cost_usd_known"], 1)
        self.assertEqual(aggregate["cost_usd_unknown"], 1)

    def test_dry_run_pr_does_not_fabricate_merge(self) -> None:
        make_run(self.dir, "run-retrieved", status="success", memory={"enabled": True})
        dry_run = [
            {
                "run": "run-retrieved",
                "number": 23,
                "review": {"verdict": "PASS"},
                "diffstat": {"additions": 3, "deletions": 1},
                "verify": {"checks": [{"name": "unit", "ok": True}]},
            }
        ]
        (self.dir.parent / "dry_run_prs.json").write_text(
            json.dumps(dry_run), encoding="utf-8"
        )
        report = build_report(self.dir, None)
        row = report["rows"][0]
        self.assertIs(row["valid_pr"], True)
        self.assertIs(row["verify_passed"], True)
        self.assertEqual(row["merge_sha"], UNKNOWN)
        self.assertIsNone(row["merged"])
        self.assertEqual(report["by_mode"]["retrieved"]["merge_rate"], UNKNOWN)

    def test_saved_run_report_is_evidence_and_known_zero_cost(self) -> None:
        run = make_run(self.dir, "run-baseline", status="success", memory={})
        (run / "usage.json").unlink()
        (run / "ab_report.json").write_text(
            json.dumps({**self.good_outcome, "cost_usd": 0}), encoding="utf-8"
        )
        row = build_report(self.dir, None)["rows"][0]
        self.assertIs(row["valid_pr"], True)
        self.assertEqual(row["cost_usd"], 0)

    def test_changed_files_without_scope_are_unknown_not_no_regressions(self) -> None:
        for meta in (
            {"files": ["README.md"]},
            {"files": ["README.md"], "scope_files": []},
            {"scope_files": ["src/**"]},
        ):
            with self.subTest(meta=meta):
                self.assertEqual(extract_quality(meta)["regression_files"], UNKNOWN)

    def test_baseline_retrieved_quality_uses_known_denominators(self) -> None:
        make_run(self.dir, "pair1-a-baseline", status="success", memory={})
        make_run(self.dir, "pair1-b-baseline", status="success", memory={})
        make_run(
            self.dir, "pair1-a-retrieved", status="success", memory={"enabled": True}
        )
        make_run(
            self.dir, "pair1-b-retrieved", status="success", memory={"enabled": True}
        )
        outcomes = {
            "pair1-a-baseline": {
                **self.good_outcome,
                "verify": {"checks": [{"name": "unit", "ok": True}]},
                "merged": True,
                "merge_sha": "abc123",
            },
            "pair1-a-retrieved": {
                **self.good_outcome,
                "review": "FAIL",
                "verify": {"checks": [{"name": "unit", "ok": False}]},
                "merged": False,
            },
        }
        outcomes_path = self.dir.parent / "outcomes.json"
        outcomes_path.write_text(json.dumps(outcomes), encoding="utf-8")
        report = build_report(self.dir, outcomes_path)
        baseline = report["by_mode"]["baseline"]
        retrieved = report["by_mode"]["retrieved"]
        self.assertEqual((baseline["valid_pr_rate"], baseline["valid_pr_known"]), (1.0, 1))
        self.assertEqual((retrieved["valid_pr_rate"], retrieved["valid_pr_known"]), (0.0, 1))
        self.assertEqual(baseline["valid_pr_unknown"], 1)
        self.assertEqual(retrieved["valid_pr_unknown"], 1)
        self.assertEqual(baseline["verify_passed_rate"], 1.0)
        self.assertEqual(retrieved["verify_passed_rate"], 0.0)
        self.assertEqual(baseline["merge_rate"], 1.0)
        self.assertEqual(retrieved["merge_rate"], 0.0)
        markdown = render_markdown(report)
        self.assertIn("## Quality по прогонам", markdown)
        self.assertIn("valid_pr", markdown)
        self.assertIn("100% (1 unknown)", markdown)
        self.assertIn("abc123", markdown)


class AbPairGroupingTest(unittest.TestCase):
    """P-H2.1: парная группировка A/B-отчёта, хэши тел issue, baseline-проверка."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def test_pair_grouping_by_pairs_json(self) -> None:
        runs = {
            "pair1": ["r-b1", "r-r1", "r-p1"],
            "pair2": ["r-b2", "r-r2", "r-p2"],
            "pair3": ["r-b3", "r-r3", "r-p3"],
        }
        memories = [
            {},
            {"enabled": True, "lesson_ids": ["a"]},
            {"playbook": True, "shadow": False, "enabled": False},
        ]
        modes = ["baseline", "retrieved", "playbook"]
        for pair_id, names in runs.items():
            for name, memory in zip(names, memories):
                make_run(self.dir, name, status="success", memory=memory,
                         issue_body=f"body of {pair_id}")
        pairs = {name: pair_id
                 for pair_id, names in runs.items() for name in names}
        pairs_path = self.dir.parent / "pairs.json"
        pairs_path.write_text(json.dumps(pairs), encoding="utf-8")
        report = build_report(self.dir, None, pairs_path)
        self.assertEqual(set(report["by_pair"]), {"pair1", "pair2", "pair3"})
        for pair_id, names in runs.items():
            entry = report["by_pair"][pair_id]
            self.assertEqual(
                {k for k in entry
                 if k not in ("body_mismatch", "body_unverified", "duplicates")},
                set(modes),
            )
            for name, mode in zip(names, modes):
                self.assertEqual(entry[mode]["run"], name)
                self.assertEqual(entry[mode]["pair"], pair_id)
            self.assertIs(entry["body_mismatch"], False)
        by_run = {r["run"]: r for r in report["rows"]}
        self.assertEqual(by_run["r-b1"]["pair"], "pair1")
        self.assertEqual(by_run["r-r3"]["pair"], "pair3")
        # group_pairs и напрямую: rows + mapping
        direct = group_pairs(report["rows"], pairs)
        self.assertEqual(set(direct), {"pair1", "pair2", "pair3"})

    def test_pair_name_convention_fallback(self) -> None:
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="same body")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="same body")
        make_run(self.dir, "pair2-baseline", status="success", memory={},
                 issue_body="other body")
        make_run(self.dir, "unrelated-run", status="success", memory={})
        report = build_report(self.dir, None)  # без --pairs: fallback по имени
        self.assertEqual(set(report["by_pair"]), {"pair1", "pair2"})
        self.assertEqual(report["by_pair"]["pair1"]["baseline"]["run"],
                         "pair1-baseline")
        self.assertEqual(report["by_pair"]["pair1"]["retrieved"]["run"],
                         "pair1-retrieved")
        by_run = {r["run"]: r for r in report["rows"]}
        self.assertEqual(by_run["pair1-baseline"]["pair"], "pair1")
        self.assertIsNone(by_run["unrelated-run"]["pair"])
        self.assertNotIn("unrelated-run", report["by_pair"].get("pair1", {}))

    def test_pair_body_mismatch_flagged(self) -> None:
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="body one")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="body two")
        make_run(self.dir, "pair2-baseline", status="success", memory={},
                 issue_body="body three")
        make_run(self.dir, "pair2-retrieved", status="success",
                 memory={"enabled": True}, issue_body="body three")
        report = build_report(self.dir, None)
        self.assertIs(report["by_pair"]["pair1"]["body_mismatch"], True)
        self.assertIs(report["by_pair"]["pair2"]["body_mismatch"], False)
        by_run = {r["run"]: r for r in report["rows"]}
        # sha256 первых 4096 символов тела из meta.json
        self.assertEqual(by_run["pair1-baseline"]["issue_sha256"],
                         body_hash("body one"))
        self.assertEqual(by_run["pair1-retrieved"]["issue_sha256"],
                         body_hash("body two"))
        long_body = "x" * 5000
        make_run(self.dir, "pair3-baseline", status="success", memory={},
                 issue_body=long_body)
        make_run(self.dir, "pair3-retrieved", status="success",
                 memory={"enabled": True}, issue_body=long_body + "tail")
        report = build_report(self.dir, None)
        # хэш полного тела: различие после 4096-го символа тоже mismatch
        # (регрессия: раньше хэшировались первые 4096 символов — ложноотрицательный ok)
        self.assertEqual(by_hash(report, "pair3-baseline"),
                         body_hash(long_body))
        self.assertIs(report["by_pair"]["pair3"]["body_mismatch"], True)

    def test_run_summary_block_ignored_in_body_hash(self) -> None:
        """Run-сводка (`harness-summary`) не участвует в сверке тел пары.

        Живой факт 2026-12-06: у baseline/retrieved прогонов пар сводка в
        теле issue разная по построению («Следующий шаг», «План»), и пары
        18/19, 20/21, 22/23 давали body_mismatch при одинаковой постановке
        задачи. Сверяется задача — тело без блока сводки.
        """
        task = "<!-- ab-pair:pair1 -->\n\n## Задача\n\nСделай truncate.\n"
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body=task + "<!-- harness-summary v1 -->\n"
                          "## Harness: текущее состояние\n"
                          "- Следующий шаг: Задача выполнена.\n"
                          "<!-- /harness-summary -->\n")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True},
                 issue_body=task + "<!-- harness-summary v1 -->\n"
                          "## Harness: текущее состояние\n"
                          "- Следующий шаг: Критерии выполнены, шагов нет.\n"
                          "<!-- /harness-summary -->\n")
        report = build_report(self.dir, None)
        pair = report["by_pair"]["pair1"]
        self.assertIs(pair["body_mismatch"], False)
        self.assertIs(pair["body_unverified"], False)
        by_run = {r["run"]: r for r in report["rows"]}
        self.assertEqual(by_run["pair1-baseline"]["issue_sha256"],
                         by_run["pair1-retrieved"]["issue_sha256"])

    def test_unclosed_summary_block_stripped_to_end(self) -> None:
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="task\n<!-- harness-summary v1 -->\nобрыв прогона A")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True},
                 issue_body="task\n<!-- harness-summary v1 -->\nобрыв прогона B")
        report = build_report(self.dir, None)
        self.assertIs(report["by_pair"]["pair1"]["body_mismatch"], False)

    def test_pair_without_bodies_is_unverified(self) -> None:
        """Нет issue_body ни у одного прогона пары — «n/a», а не ложное «ok»."""
        make_run(self.dir, "pair1-baseline", status="success", memory={})
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True})
        report = build_report(self.dir, None)
        entry = report["by_pair"]["pair1"]
        self.assertIs(entry["body_mismatch"], False)
        self.assertIs(entry["body_unverified"], True)
        text = render_markdown(report)
        self.assertIn("| n/a |", text)
        self.assertNotIn("| ok |", text)

    def test_duplicate_mode_run_kept_and_counted(self) -> None:
        """Повторный прогон режима не затирает первый и участвует в сверке тел.

        Регрессия: раньше by_pair[pair][mode] перезаписывался, и retry с другим
        телом молча скрывал body_mismatch.
        """
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="A")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="B")
        make_run(self.dir, "pair1-retrieved-retry", status="success",
                 memory={"enabled": True}, issue_body="A")
        report = build_report(self.dir, None)
        self.assertEqual(len(report["rows"]), 3)
        entry = report["by_pair"]["pair1"]
        self.assertEqual(entry["retrieved"]["run"], "pair1-retrieved")
        self.assertEqual([d["run"] for d in entry["duplicates"]["retrieved"]],
                         ["pair1-retrieved-retry"])
        # хэши по всем строкам пары: A vs B vs A → mismatch не потерялся
        self.assertIs(entry["body_mismatch"], True)
        text = render_markdown(report)
        self.assertIn("pair1-retrieved-retry", text)
        self.assertIn("(dup)", text)

    def test_outcomes_with_non_dict_entries_no_crash(self) -> None:
        """outcomes `{"run": null}` и attempts не-список не роняют отчёт."""
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="A")
        meta_path = self.dir / "pair1-broken" / "meta.json"
        meta_path.parent.mkdir()
        meta_path.write_text(json.dumps(
            {"status": "success", "attempts": "garbage"}), encoding="utf-8")
        outcomes_path = self.dir.parent / "outcomes.json"
        outcomes_path.write_text(json.dumps({"pair1-baseline": None}), encoding="utf-8")
        report = build_report(self.dir, outcomes_path)
        self.assertIsNone(report["rows"][0]["merged"])
        self.assertEqual(report["rows"][1]["attempts"], 0)
        self.assertEqual(report["rows"][1]["wall_time_s"], 0.0)

    def test_strict_rejects_bad_pairs_and_outcomes(self) -> None:
        make_run(self.dir, "pair1-baseline", status="success", memory={})
        bad_pairs = self.dir.parent / "pairs.json"
        bad_pairs.write_text("[]", encoding="utf-8")
        with self.assertRaises(ValueError):
            build_report(self.dir, None, bad_pairs, strict=True)
        bad_outcomes = self.dir.parent / "outcomes.json"
        bad_outcomes.write_text("[1, 2]", encoding="utf-8")
        with self.assertRaises(ValueError):
            build_report(self.dir, bad_outcomes, None, strict=True)
        missing = self.dir.parent / "nope.json"
        with self.assertRaises(ValueError):
            build_report(self.dir, None, missing, strict=True)
        # не-strict (библиотечный вызов) остаётся мягким: битый pairs-файл
        # игнорируется, пары собираются по имени (fallback pair<N>-)
        report = build_report(self.dir, None, bad_pairs)
        self.assertEqual(set(report["by_pair"]), {"pair1"})

    def test_baseline_prompt_identical_across_runs_passes(self) -> None:
        """Промпты baseline РАЗНЫХ пар закономерно различаются (issue в шаблоне).

        Регрессия: раньше все baseline пакета сравнивались с одним эталоном —
        корректный пакет с разными задачами браковался.
        """
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 prompt="PROMPT for issue 101")
        make_run(self.dir, "pair2-baseline", status="success", memory=None,
                 prompt="PROMPT for issue 102")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, prompt="PROMPT for issue 101 + memory")
        self.assertEqual(baseline_prompt_check(self.dir), [])
        report = build_report(self.dir, None)
        self.assertEqual(report["baseline_check"], [])

    def test_baseline_prompt_divergence_is_reported(self) -> None:
        """Два baseline одной пары с разными промптами — нарушение (смещение базы)."""
        make_run(self.dir, "pair1-a-baseline", status="success", memory={},
                 prompt="PROMPT-A")
        make_run(self.dir, "pair1-b-baseline", status="success", memory={},
                 prompt="PROMPT-A (подменён)")
        violations = baseline_prompt_check(self.dir)
        self.assertTrue(violations)
        self.assertTrue(any("pair1-b-baseline" in v for v in violations))
        report = build_report(self.dir, None)
        self.assertEqual(report["baseline_check"], violations)

    def test_baseline_prompt_divergence_needs_pairs_map_for_custom_names(self) -> None:
        """Имена без `pair<N>-` связываются через --pairs (JSON run->pair):
        с картой — сверка внутри пары идёт (идентичные промпты проходят),
        без карты у baseline нет эталона и промпт-сверки не происходит."""
        make_run(self.dir, "exp1-base", status="success", memory={},
                 prompt="P-1")
        make_run(self.dir, "exp1-again", status="success", memory=None,
                 prompt="P-1")
        make_run(self.dir, "exp1-other", status="success", memory=None,
                 prompt="P-1")
        pairs = {"exp1-base": "p1", "exp1-again": "p1", "exp1-other": "p1"}
        self.assertEqual(baseline_prompt_check(self.dir, pairs), [])
        self.assertEqual(baseline_prompt_check(self.dir), [])
        # связка реально работает: подменённый промпт в паре ловится
        (self.dir / "exp1-other" / "prompt.txt").write_text("P-2", encoding="utf-8")
        self.assertTrue(any("exp1-other" in v
                            for v in baseline_prompt_check(self.dir, pairs)))
        # и через build_report: --pairs передаётся в baseline_check
        pairs_path = self.dir.parent / "pairs.json"
        pairs_path.write_text(json.dumps(pairs), encoding="utf-8")
        report = build_report(self.dir, None, pairs_path)
        self.assertTrue(report["baseline_check"])

    def test_baseline_memory_flags_must_be_off(self) -> None:
        # Имя говорит baseline, а memory.json включил память — нарушение.
        make_run(self.dir, "pair1-baseline", status="success",
                 memory={"enabled": True}, prompt="P")
        make_run(self.dir, "pair2-baseline", status="success",
                 memory={"playbook": True, "shadow": False, "enabled": False},
                 prompt="P")
        make_run(self.dir, "pair3-baseline", status="success", memory={},
                 prompt="P")
        violations = baseline_prompt_check(self.dir)
        self.assertTrue(any("pair1-baseline" in v and "enabled" in v
                            for v in violations))
        self.assertTrue(any("pair2-baseline" in v and "playbook" in v
                            for v in violations))
        # pair3-baseline чист: флаги выключены, промпт совпадает с pair1/pair2
        self.assertFalse(any("pair3-baseline" in v for v in violations))

    def test_markdown_renders_pair_table(self) -> None:
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="same", prompt="P")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="DIFFERENT", prompt="P+m")
        outcomes = {
            "pair1-baseline": {"merged": True, "reverted": False, "iterations": 1},
            "pair1-retrieved": {"merged": False, "reverted": True, "iterations": 3},
        }
        (self.dir.parent / "outcomes.json").write_text(json.dumps(outcomes))
        report = build_report(self.dir, self.dir.parent / "outcomes.json")
        text = render_markdown(report)
        self.assertIn("## Пары", text)
        self.assertIn("| пара | режим | прогон |", text)
        self.assertIn("| pair1 | baseline | pair1-baseline | да |", text)
        self.assertIn("|  | retrieved | pair1-retrieved | нет |", text)
        self.assertIn("⚠ MISMATCH", text)
        self.assertIn("## Baseline-проверка", text)


def by_hash(report: dict, run: str) -> str:
    return next(r["issue_sha256"] for r in report["rows"] if r["run"] == run)


if __name__ == "__main__":
    unittest.main()
