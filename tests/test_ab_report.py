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
    SIDECAR_FILES,
    _norm_merged,
    _norm_verdict,
    _opt_int,
    _opt_number,
    _opt_str,
    baseline_prompt_check,
    build_report,
    derive_mode,
    feature_key,
    features_of,
    group_pairs,
    load_sidecar,
    load_sidecars,
    render_markdown,
    sidecar_coverage,
    sidecar_quality,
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
    files: dict[str, str] | None = None,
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
    for filename, content in (files or {}).items():
        (run / filename).write_text(content, encoding="utf-8")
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
            "full",
        )
        # full = обе memory-секции в prompt; shadow с playbook без enabled
        # остаётся shadow (prompt не меняется).
        self.assertEqual(
            derive_mode({"playbook": True, "shadow": True, "enabled": True}),
            "full",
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


class AbFeaturesReportTest(unittest.TestCase):
    """Aggregate by arm features + quality: tri-state не занижает rate."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def row(self, report: dict, run: str) -> dict:
        return next(r for r in report["rows"] if r["run"] == run)

    def test_features_of_source_priority(self) -> None:
        memory = {"enabled": True}
        self.assertEqual(
            features_of(memory, {"memory_mode": "full", "en_prompt_ru_response": "on"},
                        {"features": ["memory_lessons"]}, ["en_prompt"]),
            (["en_prompt"], "arms"),
        )
        self.assertEqual(
            features_of(memory, {"memory_mode": "full"}, {"features": ["memory_lessons"]}),
            (["memory_full"], "features.json"),
        )
        self.assertEqual(
            features_of(memory, {}, {"features": ["memory_full", "en_prompt"]}),
            (["memory_full", "en_prompt"], "batch-report"),
        )
        self.assertEqual(features_of(memory), (["memory_lessons"], "memory"))
        self.assertEqual(features_of({}), ([], "memory"))

    def test_by_features_groups_same_feature_set(self) -> None:
        for name in ("pair1-retrieved", "pair2-retrieved"):
            make_run(self.dir, name, status="success", memory={"enabled": True},
                     files={"features.json": json.dumps(
                         {"memory_mode": "full", "en_prompt_ru_response": "on"})})
        make_run(self.dir, "pair1-baseline", status="success", memory={})
        report = build_report(self.dir, None)

        grouped = report["by_features"]
        self.assertEqual(set(grouped), {"bare", "en_prompt+memory_full"})
        full = grouped["en_prompt+memory_full"]
        self.assertEqual(full["runs"], 2)
        self.assertEqual(full["features"], ["memory_full", "en_prompt"])
        self.assertTrue(full["little_data"])  # 2 < 3
        self.assertEqual(grouped["bare"]["runs"], 1)
        self.assertEqual(self.row(report, "pair1-retrieved")["features_source"], "features.json")
        self.assertEqual(self.row(report, "pair1-baseline")["feature_key"], "bare")

    def test_tristate_rate_ignores_unknown(self) -> None:
        batch = Path(self.dir.parent) / "ab_batch_report.json"
        batch.write_text(json.dumps({"pairs": [
            {"pair": "p1", "features": {"baseline": [], "retrieved": ["memory_full"]},
             "baseline": {"issue": 1, "run_id": 11, "valid_pr": True, "verify_passed": False,
                          "patch_size": {"files": 2, "additions": 5, "deletions": 1, "lines": 6},
                          "review_verdict": "pass"},
             "retrieved": {"issue": 2, "run_id": 12, "valid_pr": None, "verify_passed": None,
                           "patch_size": {"files": 2, "additions": 5, "deletions": 1, "lines": 6},
                           "review_verdict": "missing"}},
            {"pair": "p2", "features": {"baseline": [], "retrieved": ["memory_full"]},
             "baseline": {"issue": 3, "run_id": 13, "valid_pr": True, "verify_passed": True,
                          "review_verdict": "pass"},
             "retrieved": {"issue": 4, "run_id": 14, "valid_pr": None, "verify_passed": True,
                           "review_verdict": "missing"}},
        ]}), encoding="utf-8")
        make_run(self.dir, "run-a", status="success", memory={}, extra_meta={"run_id": 11})
        make_run(self.dir, "run-b", status="success", memory={"enabled": True},
                 extra_meta={"run_id": 12})
        make_run(self.dir, "run-c", status="success", memory={}, extra_meta={"run_id": 13})
        make_run(self.dir, "run-d", status="success", memory={"enabled": True},
                 extra_meta={"run_id": 14})
        report = build_report(self.dir, None, batch_report_path=batch)

        # bare: valid_pr True+True, verify False+True → rate не разбавлен None
        bare = report["by_features"]["bare"]
        self.assertEqual(bare["valid_pr"], {"known": 2, "passed": 2, "rate": 1.0})
        self.assertEqual(bare["verify_passed"], {"known": 2, "passed": 1, "rate": 0.5})
        # memory_full: valid_pr оба None → нет rate (не 0%!), verify True у одного
        full = report["by_features"]["memory_full"]
        self.assertEqual(full["valid_pr"], {"known": 0, "passed": 0, "rate": None})
        self.assertEqual(full["verify_passed"], {"known": 1, "passed": 1, "rate": 1.0})
        # patch_size из батч-отчёта попал в строку и в средние
        self.assertEqual(full["avg_patch_files"], 2.0)
        self.assertEqual(full["avg_patch_lines"], 6.0)

    def test_arms_override_and_batch_report_index(self) -> None:
        batch = Path(self.dir.parent) / "ab_batch_report.json"
        batch.write_text(json.dumps({"pairs": [
            {"pair": "p1", "features": {"retrieved": ["memory_full"]},
             "baseline": {"issue": 7, "run_id": 21, "verify_passed": True},
             "retrieved": {"issue": 8, "run_id": 22, "verify_passed": False}},
        ]}), encoding="utf-8")
        arms = Path(self.dir.parent) / "arms.json"
        arms.write_text(json.dumps({"run-a": ["en_prompt"]}), encoding="utf-8")
        make_run(self.dir, "run-a", status="success", memory={}, extra_meta={"run_id": 21})
        make_run(self.dir, "run-b", status="success", memory={"enabled": True},
                 extra_meta={"run_id": 22})
        report = build_report(self.dir, None, batch_report_path=batch, arms_path=arms)

        a, b = self.row(report, "run-a"), self.row(report, "run-b")
        self.assertEqual((a["features"], a["features_source"]), (["en_prompt"], "arms"))
        self.assertEqual((b["features"], b["features_source"]), (["memory_full"], "batch-report"))
        self.assertEqual(a["verify_passed"], True)  # quality из батч-отчёта
        self.assertEqual(b["verify_passed"], False)

    def test_by_mode_unchanged_by_features(self) -> None:
        make_run(self.dir, "pair1-baseline", status="success", memory={})
        make_run(self.dir, "pair1-retrieved", status="success", memory={"enabled": True})
        before = build_report(self.dir, None)["by_mode"]
        for name in ("pair1-baseline", "pair1-retrieved"):
            (self.dir / name / "features.json").write_text(
                json.dumps({"memory_mode": "full", "en_prompt_ru_response": "on"}),
                encoding="utf-8",
            )
        after = build_report(self.dir, None)
        self.assertEqual(after["by_mode"], before)
        # by_mode группирует по memory.json (derive_mode), а не по features.json
        self.assertEqual(after["by_mode"]["baseline"]["runs"], 1)
        self.assertEqual(after["by_mode"]["retrieved"]["runs"], 1)
        self.assertEqual(after["by_mode"]["full"]["runs"], 0)
        self.assertEqual(after["rows"][0]["feature_key"], "en_prompt+memory_full")

    def test_quality_from_sidecars(self) -> None:
        make_run(
            self.dir, "run-a", status="success", memory={},
            files={
                "pr.json": json.dumps({
                    "number": 12, "state": "open", "head": {"sha": "abc123"},
                    "changed_files": 2, "additions": 10, "deletions": 3,
                }),
                "publish-report.json": json.dumps({"conclusion": "success"}),
                "meta-review.json": json.dumps({"verdict": "approve"}),
                "judge.json": json.dumps({"passed": True, "score": 0.8}),
            },
        )
        row = self.row(build_report(self.dir, None), "run-a")
        self.assertEqual(row["pr"], 12)
        self.assertEqual(row["pr_head_sha"], "abc123")
        self.assertEqual((row["patch_files"], row["patch_lines"]), (2, 13))
        self.assertEqual(row["verify_passed"], True)
        self.assertEqual(row["review_verdict"], "pass")
        self.assertEqual(row["valid_pr"], True)
        self.assertEqual(row["judge_score"], 0.8)
        for name in ("pr.json", "publish-report.json", "meta-review.json", "judge.json"):
            self.assertIn(name, row["quality_source"])

    def test_sidecar_pending_is_unknown_not_failure(self) -> None:
        make_run(
            self.dir, "run-a", status="success", memory={},
            files={
                "publish-report.json": json.dumps({"conclusion": "queued"}),
                "meta-review.json": json.dumps({"verdict": "pending"}),
                "pr.json": json.dumps({"number": 13, "state": "open"}),
            },
        )
        row = self.row(build_report(self.dir, None), "run-a")
        self.assertIsNone(row["verify_passed"])  # pending ≠ False
        self.assertEqual(row["review_verdict"], "missing")
        self.assertIsNone(row["valid_pr"])  # PR есть, размер патча неизвестен
        self.assertEqual(row["pr"], 13)

    def test_no_sidecars_quality_unknown(self) -> None:
        make_run(self.dir, "run-a", status="success", memory={})
        self.assertEqual(sidecar_quality(self.dir / "run-a"), {})
        row = self.row(build_report(self.dir, None), "run-a")
        self.assertIsNone(row["valid_pr"])
        self.assertIsNone(row["verify_passed"])
        self.assertEqual(row["review_verdict"], "missing")

    def test_feature_key_is_order_insensitive(self) -> None:
        self.assertEqual(feature_key(["memory_full", "en_prompt"]), "en_prompt+memory_full")
        self.assertEqual(feature_key([]), "bare")
        self.assertEqual(feature_key(None), "bare")


class AbReportQualitySidecarTest(unittest.TestCase):
    """Sidecar-контракт: None вместо False/0, merged, by_mode и markdown."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def row(self, report: dict, run: str) -> dict:
        return next(r for r in report["rows"] if r["run"] == run)

    # ---- нормализаторы ---------------------------------------------------
    def test_opt_normalizers_bool_is_not_number_and_absence_is_none(self) -> None:
        self.assertIsNone(_opt_number(True))
        self.assertIsNone(_opt_number(False))
        self.assertIsNone(_opt_number(None))
        self.assertIsNone(_opt_number("0.5"))
        self.assertEqual(_opt_number(0), 0.0)
        self.assertEqual(_opt_number(7), 7.0)
        self.assertIsNone(_opt_int(True))
        self.assertIsNone(_opt_int(False))
        self.assertIsNone(_opt_int(1.5))
        self.assertEqual(_opt_int(2.0), 2)
        self.assertIsNone(_opt_str(0))
        self.assertIsNone(_opt_str(False))
        self.assertIsNone(_opt_str("   "))
        self.assertEqual(_opt_str(" main "), "main")

    def test_norm_verdict(self) -> None:
        self.assertEqual(_norm_verdict(True), "pass")
        self.assertEqual(_norm_verdict(False), "fail")
        self.assertEqual(_norm_verdict("approve"), "pass")
        self.assertEqual(_norm_verdict("request_changes"), "fail")
        self.assertEqual(_norm_verdict({"verdict": "LGTM"}), "pass")
        self.assertEqual(_norm_verdict({"passed": False}), "fail")
        self.assertIsNone(_norm_verdict("pending"))
        self.assertIsNone(_norm_verdict(None))
        self.assertIsNone(_norm_verdict(1))  # число не угадывается в pass

    def test_norm_merged_only_bool_state_or_merged_at(self) -> None:
        self.assertIsNone(_norm_merged({}))
        self.assertIsNone(_norm_merged({"merged": "true"}))
        self.assertIsNone(_norm_merged({"merged": 1}))
        self.assertIsNone(_norm_merged({"state": "closed"}))
        self.assertIs(_norm_merged({"merged": False}), False)
        self.assertIs(_norm_merged({"merged": True}), True)
        self.assertIs(_norm_merged({"state": "merged"}), True)
        self.assertIs(_norm_merged({"merged_at": "2026-01-01T00:00:00Z"}), True)

    # ---- sidecar-файлы ---------------------------------------------------
    def test_load_sidecars_roles_and_aliases(self) -> None:
        run = make_run(self.dir, "run-a", status="success", memory={}, files={
            "publish_report.json": json.dumps({"conclusion": "success"}),
            "pr.json": json.dumps({"number": 1}),
            "judge.json": json.dumps({"score": 0.5}),
        })
        found = load_sidecars(run)
        self.assertEqual(set(found), {"publish-report", "pr", "judge"})
        self.assertEqual(found["publish-report"]["file"], "publish_report.json")
        self.assertIsNone(load_sidecar(run, "meta-review"))
        self.assertEqual(
            [role for role, _ in SIDECAR_FILES],
            ["publish-report", "pr", "meta-review", "judge"],
        )

    def test_broken_first_sidecar_alias_is_not_replaced(self) -> None:
        run = make_run(self.dir, "run-a", status="success", memory={}, files={
            "publish-report.json": "{broken",
            "publish_report.json": json.dumps({"conclusion": "success"}),
        })
        self.assertIsNone(load_sidecar(run, "publish-report"))
        self.assertEqual(load_sidecars(run), {})

    # ---- merged ----------------------------------------------------------
    def test_merged_priority_outcomes_pr_publish(self) -> None:
        make_run(self.dir, "run-a", status="success", memory={}, files={
            "pr.json": json.dumps({"merged": True}),
            "publish-report.json": json.dumps({"merged": True}),
        })
        make_run(self.dir, "run-b", status="success", memory={}, files={
            "pr.json": json.dumps({"merged": False}),
            "publish-report.json": json.dumps({"merged": True}),
        })
        make_run(self.dir, "run-c", status="success", memory={}, files={
            "publish-report.json": json.dumps({"merged": True}),
        })
        make_run(self.dir, "run-d", status="success", memory={}, files={
            "publish-report.json": json.dumps({"merged": "true"}),
        })
        outcomes = {"run-a": {"merged": False}}
        (self.dir.parent / "outcomes.json").write_text(json.dumps(outcomes))
        report = build_report(self.dir, self.dir.parent / "outcomes.json")
        self.assertIs(self.row(report, "run-a")["merged"], False)  # outcomes главнее
        self.assertIs(self.row(report, "run-b")["merged"], False)  # pr главнее publish
        self.assertIs(self.row(report, "run-c")["merged"], True)
        self.assertIsNone(self.row(report, "run-d")["merged"])  # строка ≠ bool
        self.assertAlmostEqual(report["by_mode"]["baseline"]["merged_rate"], 1 / 3)

    # ---- строка отчёта ---------------------------------------------------
    def test_row_quality_fields_default_none_without_sidecars(self) -> None:
        make_run(self.dir, "run-a", status="success", memory={})
        row = self.row(build_report(self.dir, None), "run-a")
        for field in (
            "pr", "pr_head_sha", "pr_state", "valid_pr", "verify_passed",
            "patch_size", "patch_files", "patch_lines", "regression",
            "judge_score", "merged",
        ):
            self.assertIn(field, row)
            self.assertIsNone(row[field], field)
        self.assertEqual(row["review_verdict"], "missing")
        self.assertEqual(row["quality_source"], "artifact")

    def test_judge_score_rejects_bool_and_string(self) -> None:
        cases = {"run-bool": True, "run-str": "0.9", "run-zero": 0}
        for name, value in cases.items():
            make_run(self.dir, name, status="success", memory={},
                     files={"judge.json": json.dumps({"score": value})})
        make_run(self.dir, "run-empty", status="success", memory={},
                 files={"judge.json": "{}"})
        report = build_report(self.dir, None)
        self.assertIsNone(self.row(report, "run-bool")["judge_score"])
        self.assertIsNone(self.row(report, "run-str")["judge_score"])
        self.assertEqual(self.row(report, "run-zero")["judge_score"], 0.0)
        self.assertIsNone(self.row(report, "run-empty")["judge_score"])

    # ---- by_mode: approve_rate/avg_judge_score/sidecars ------------------
    def test_by_mode_approve_rate_avg_judge_and_sidecars(self) -> None:
        make_run(self.dir, "r1", status="success", memory={"enabled": True}, files={
            "meta-review.json": json.dumps({"verdict": "approve"}),
            "judge.json": json.dumps({"score": 0.8}),
        })
        make_run(self.dir, "r2", status="success", memory={"enabled": True}, files={
            "meta-review.json": json.dumps({"verdict": "reject"}),
            "judge.json": json.dumps({"score": 0.4}),
        })
        make_run(self.dir, "r3", status="success", memory={"enabled": True}, files={
            "meta-review.json": json.dumps({"verdict": "pending"}),
            "judge.json": json.dumps({"score": "0.9"}),
        })
        make_run(self.dir, "r4", status="success", memory={})
        report = build_report(self.dir, None)
        retrieved = report["by_mode"]["retrieved"]
        self.assertEqual(retrieved["approve_rate"], 0.5)
        self.assertEqual(retrieved["avg_judge_score"], 0.6)
        self.assertEqual(
            retrieved["sidecars"],
            {"runs": 3, "with_sidecars": 3, "publish-report": 0, "pr": 0,
             "meta-review": 3, "judge": 3},
        )
        baseline = report["by_mode"]["baseline"]
        self.assertIsNone(baseline["approve_rate"])
        self.assertIsNone(baseline["avg_judge_score"])
        self.assertEqual(baseline["sidecars"]["with_sidecars"], 0)
        self.assertEqual(
            sidecar_coverage(report["rows"])["with_sidecars"], 3
        )

    # ---- markdown --------------------------------------------------------
    def test_markdown_quality_columns_only_with_data_and_same_width(self) -> None:
        make_run(self.dir, "pair1-baseline", status="success", memory={})
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True})
        plain = render_markdown(build_report(self.dir, None))
        self.assertNotIn("approve rate", plain)
        self.assertNotIn("avg judge", plain)
        self.assertNotIn("| judge |", plain)

        files = {
            "pr.json": json.dumps({
                "number": 7, "state": "open", "changed_files": 2,
                "additions": 3, "deletions": 1,
            }),
            "meta-review.json": json.dumps({"verdict": "approve"}),
            "judge.json": json.dumps({"score": 0.75}),
        }
        make_run(self.dir, "pair2-first-baseline", status="success", memory={},
                 files=files)
        make_run(self.dir, "pair2-second-baseline", status="success", memory={},
                 files=files)  # dup того же режима
        make_run(self.dir, "pair2-retrieved", status="success",
                 memory={"enabled": True}, files=files)
        report = build_report(self.dir, None)
        # Пара без распознанных режимов (ветка «нет строк») — вручную: через
        # derive_mode такой пары не получить, но рендер обязан держать ширину.
        report["by_pair"]["pair-empty"] = {
            "body_mismatch": False, "body_unverified": False,
        }
        text = render_markdown(report)
        self.assertIn("approve rate", text)
        self.assertIn("avg judge", text)
        self.assertIn("| judge |", text)
        self.assertIn("(dup)", text)
        self.assertIn("| pair-empty | — | нет строк |", text)

        # Внутри каждой markdown-таблицы одинаковое число колонок во всех
        # ветках: header/separator/обычные/dup/без-режимов строки.
        blocks: list[list[str]] = []
        current: list[str] = []
        for line in text.splitlines():
            if line.startswith("|"):
                current.append(line)
            elif current:
                blocks.append(current)
                current = []
        if current:
            blocks.append(current)
        self.assertTrue(blocks)
        for block in blocks:
            self.assertEqual(len({line.count("|") for line in block}), 1, block)


if __name__ == "__main__":
    unittest.main()
