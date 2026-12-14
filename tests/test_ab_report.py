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
    _bool_unknown,
    _first,
    _first_valid,
    _int_unknown,
    _str_unknown,
    baseline_prompt_check,
    build_report,
    derive_mode,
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
    meta_extra: dict | None = None,
    usage_extra: dict | None = None,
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
    if meta_extra:
        meta.update(meta_extra)
    (run / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    if memory is not None:
        (run / "memory.json").write_text(json.dumps(memory), encoding="utf-8")
    if prompt is not None:
        (run / "prompt.txt").write_text(prompt, encoding="utf-8")
    usage = {"api_calls": 3, "input_tokens": 100, "output_tokens": 50,
             "estimated_cost": cost}
    if usage_extra:
        usage.update(usage_extra)
    (run / "usage.json").write_text(
        json.dumps(usage),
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

    def test_quality_fields_extracted_from_artefacts(self) -> None:
        """Quality-поля берутся из meta.json / outcomes.json, без выдумок."""
        make_run(self.dir, "run-1", status="success", memory={})
        outcomes = {
            "run-1": {
                "merged": True,
                "valid_pr": True,
                "verify_passed": False,
                "merge_sha": "abcdef1234567890abcdef1234567890abcdef12",
                "retry_reason": "conflict",
                "patch_size": 142,
            }
        }
        (self.dir.parent / "outcomes.json").write_text(json.dumps(outcomes),
                                                       encoding="utf-8")
        report = build_report(self.dir, self.dir.parent / "outcomes.json")
        row = report["rows"][0]
        self.assertIs(row["valid_pr"], True)
        self.assertIs(row["verify_passed"], False)
        self.assertEqual(row["retry_reason"], "conflict")
        self.assertEqual(row["patch_size"], 142)
        self.assertEqual(row["merge_sha"],
                         "abcdef1234567890abcdef1234567890abcdef12")
        self.assertIs(row["merged"], True)

    def test_quality_fields_unknown_when_missing(self) -> None:
        """Отсутствующие данные — None ("unknown"), а не ложный вывод."""
        make_run(self.dir, "run-1", status="success", memory={})
        report = build_report(self.dir, None)
        row = report["rows"][0]
        self.assertIsNone(row["valid_pr"])
        self.assertIsNone(row["verify_passed"])
        self.assertIsNone(row["retry_reason"])
        self.assertIsNone(row["patch_size"])
        self.assertIsNone(row["merge_sha"])
        # merge_rate по режиму без исходов — не определена, а не 0.0.
        self.assertIsNone(report["by_mode"]["baseline"]["merged_rate"])

    def test_quality_fields_render_unknown_when_missing(self) -> None:
        """В markdown отсутствующие quality-поля — unknown, в конце строки."""
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="same body")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="same body")
        report = build_report(self.dir, None)
        text = render_markdown(report)
        # Позиционный порядок не ломается: merged сразу после прогона,
        # за ним attempts/wall/cost/iterations/…/body, а quality-колонки — в конце.
        self.assertIn("| pair1 | baseline | pair1-baseline | — | 2 |", text)
        self.assertIn("| ok | unknown | unknown |", text)
        self.assertNotIn("| pair1 | baseline | pair1-baseline | — | unknown |", text)
        self.assertNotIn("| pair1 | baseline | pair1-baseline | — | нет |", text)

    def test_bool_unknown_accepts_int_one_zero(self) -> None:
        """int 1/0 — известные булевы значения, а не «unknown»."""
        self.assertIs(_bool_unknown(1), True)
        self.assertIs(_bool_unknown(0), False)
        self.assertIs(_bool_unknown(True), True)
        self.assertIs(_bool_unknown(False), False)
        self.assertIsNone(_bool_unknown(None))
        self.assertIsNone(_bool_unknown(2))
        self.assertIsNone(_bool_unknown(-1))
        self.assertIsNone(_bool_unknown("1"))
        self.assertIsNone(_bool_unknown("true"))

    def test_merge_and_revert_rate_with_int_flags(self) -> None:
        """int 1/0 в outcomes — известный исход, не разбавляется «unknown»."""
        make_run(self.dir, "run-1", status="success", memory={"enabled": True})
        make_run(self.dir, "run-2", status="success", memory={"enabled": True})
        outcomes = {
            "run-1": {"merged": 1, "reverted": 0},
            "run-2": {"merged": 0, "reverted": 1},
        }
        (self.dir.parent / "outcomes.json").write_text(json.dumps(outcomes))
        report = build_report(self.dir, self.dir.parent / "outcomes.json")
        self.assertEqual(report["by_mode"]["retrieved"]["merged_rate"], 0.5)
        self.assertEqual(report["by_mode"]["retrieved"]["revert_rate"], 0.5)
        rows = {r["run"]: r for r in report["rows"]}
        self.assertIs(rows["run-1"]["merged"], True)
        self.assertIs(rows["run-1"]["reverted"], False)
        self.assertIs(rows["run-2"]["merged"], False)
        self.assertIs(rows["run-2"]["reverted"], True)

    def test_quality_columns_at_end_of_markdown_row(self) -> None:
        """valid_pr/verify_passed — в конце строки пары, не между позиционными полями."""
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="same body")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="same body")
        outcomes = {
            "pair1-baseline": {"merged": True, "reverted": False, "iterations": 1,
                               "valid_pr": True, "verify_passed": True},
            "pair1-retrieved": {"merged": False, "reverted": True, "iterations": 2,
                                "valid_pr": False, "verify_passed": True},
        }
        (self.dir.parent / "outcomes.json").write_text(json.dumps(outcomes))
        report = build_report(self.dir, self.dir.parent / "outcomes.json")
        text = render_markdown(report)
        # Новый порядок колонок: пара, режим, прогон, merged, attempts, …, body,
        # valid_pr и verify_passed — последними.
        self.assertIn("| пара | режим | прогон | merged | attempts |", text)
        self.assertNotIn("merged | valid_pr | verify_passed | attempts", text)
        self.assertIn(
            "| pair1 | baseline | pair1-baseline | да | 2 | 91.0 | 0.5 | 1 | — | — | — | "
            "ok | да | да |",
            text,
        )
        self.assertIn(
            "|  | retrieved | pair1-retrieved | нет | 2 | 91.0 | 0.5 | 2 | — | — | — |  | "
            "нет | да |",
            text,
        )

    def test_quality_fields_from_meta_branch_when_outcomes_missing(self) -> None:
        """Meta-ветка: без outcomes все quality-поля берутся из meta.json."""
        make_run(
            self.dir, "pair1-baseline", status="success", memory={},
            issue_body="same body",
            meta_extra={
                "valid_pr": False,
                "verify_passed": True,
                "retry_reason": "meta-retry",
                "patch_size": 0,
                "merge_sha": "metasha1234567890abcdef",
            },
        )
        report = build_report(self.dir, None)
        row = report["rows"][0]
        self.assertIs(row["valid_pr"], False)
        self.assertIs(row["verify_passed"], True)
        self.assertEqual(row["retry_reason"], "meta-retry")
        # patch_size=0 — известное значение, а не unknown.
        self.assertEqual(row["patch_size"], 0)
        self.assertIsNotNone(row["patch_size"])
        self.assertEqual(row["merge_sha"], "metasha1234567890abcdef")
        text = render_markdown(report)
        self.assertIn("| meta-retry | 0 | metasha12345 | ok | нет | да |", text)

    def test_quality_priority_is_meta_first_for_all_fields(self) -> None:
        """Единый приоритет meta/outcomes: валидный meta выигрывает у outcomes."""
        make_run(
            self.dir, "run-1", status="success", memory={},
            meta_extra={
                "valid_pr": False,
                "verify_passed": True,
                "retry_reason": "meta-reason",
                "patch_size": 12,
                "merge_sha": "metasha-meta-sha",
            },
        )
        outcomes = {
            "run-1": {
                "valid_pr": True,
                "verify_passed": False,
                "retry_reason": "outcomes-reason",
                "patch_size": 999,
                "merge_sha": "outcomes-sha-value",
            }
        }
        (self.dir.parent / "outcomes.json").write_text(json.dumps(outcomes))
        row = build_report(self.dir, self.dir.parent / "outcomes.json")["rows"][0]
        self.assertIs(row["valid_pr"], False)
        self.assertIs(row["verify_passed"], True)
        self.assertEqual(row["retry_reason"], "meta-reason")
        self.assertEqual(row["patch_size"], 12)
        self.assertEqual(row["merge_sha"], "metasha-meta-sha")

    def test_invalid_meta_does_not_mask_valid_outcomes(self) -> None:
        """Пустое/мусорное значение в meta не маскирует валидное из outcomes."""
        make_run(
            self.dir, "run-1", status="success", memory={},
            meta_extra={
                "valid_pr": "junk",
                "verify_passed": "   ",
                "retry_reason": "   ",
                "patch_size": "garbage",
                "merge_sha": 12345,
            },
        )
        outcomes = {
            "run-1": {
                "valid_pr": True,
                "verify_passed": False,
                "retry_reason": "outcomes-retry",
                "patch_size": 0,
                "merge_sha": "outcomessha1234567890",
            }
        }
        (self.dir.parent / "outcomes.json").write_text(json.dumps(outcomes))
        row = build_report(self.dir, self.dir.parent / "outcomes.json")["rows"][0]
        self.assertIs(row["valid_pr"], True)
        self.assertIs(row["verify_passed"], False)
        self.assertEqual(row["retry_reason"], "outcomes-retry")
        # Валидный 0 из второго источника — не None и не маскируется мусором.
        self.assertEqual(row["patch_size"], 0)
        self.assertIsNotNone(row["patch_size"])
        self.assertEqual(row["merge_sha"], "outcomessha1234567890")

    def test_int_str_unknown_and_first_valid_reject_garbage(self) -> None:
        """_int_unknown/_str_unknown: мусор — None; 0/False — валидны."""
        self.assertIsNone(_int_unknown(True))
        self.assertIsNone(_int_unknown(False))
        self.assertIsNone(_int_unknown("garbage"))
        self.assertIsNone(_int_unknown("12.5"))
        self.assertIsNone(_int_unknown(12.5))
        self.assertIsNone(_int_unknown(None))
        self.assertIsNone(_int_unknown([]))
        self.assertIsNone(_int_unknown({}))
        self.assertEqual(_int_unknown(0), 0)
        self.assertEqual(_int_unknown("0"), 0)
        self.assertEqual(_int_unknown("  42 "), 42)
        self.assertIsNone(_str_unknown(""))
        self.assertIsNone(_str_unknown("   "))
        self.assertIsNone(_str_unknown(123))
        self.assertIsNone(_str_unknown(None))
        self.assertIsNone(_str_unknown(True))
        self.assertIsNone(_str_unknown([]))
        self.assertEqual(_str_unknown("  reason  "), "reason")
        # _first пропускает None/пустые строки, но не False/0.
        self.assertEqual(_first("", "x"), "x")
        self.assertEqual(_first("   ", 0), 0)
        self.assertIs(_first(None, False), False)
        self.assertIs(_first(False, True), False)
        # _first_valid: мусор первого источника не маскирует второй.
        self.assertEqual(_first_valid(("garbage", 142), _int_unknown), 142)
        self.assertEqual(_first_valid((0, 99), _int_unknown), 0)
        self.assertIs(_first_valid((False, True), _bool_unknown), False)
        self.assertEqual(_first_valid((123, "fallback"), _str_unknown), "fallback")
        self.assertIsNone(_first_valid(("", None), _str_unknown))

    def test_cost_unknown_marker_renders_unknown_not_zero(self) -> None:
        """cost_status=unknown / cost_source=none — unknown, а не 0.0."""
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="same", usage_extra={"cost_status": "unknown"})
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="same",
                 usage_extra={"cost_source": "none"})
        make_run(self.dir, "pair2-baseline", status="success", memory={},
                 issue_body="other",
                 usage_extra={"cost_status": " UNKNOWN ", "cost_source": " None "})
        make_run(self.dir, "pair2-retrieved", status="success",
                 memory={"enabled": True}, issue_body="other", cost=0.25)
        report = build_report(self.dir, None)
        rows = {r["run"]: r for r in report["rows"]}
        self.assertIsNone(rows["pair1-baseline"]["cost_usd"])
        self.assertIsNone(rows["pair1-retrieved"]["cost_usd"])
        self.assertIsNone(rows["pair2-baseline"]["cost_usd"])
        self.assertEqual(rows["pair2-retrieved"]["cost_usd"], 0.25)
        # Итог по режиму: хотя бы один unknown — итог тоже unknown (None).
        self.assertIsNone(report["by_mode"]["baseline"]["total_cost_usd"])
        self.assertIsNone(report["by_mode"]["retrieved"]["total_cost_usd"])
        text = render_markdown(report)
        self.assertIn(
            "| pair1 | baseline | pair1-baseline | — | 2 | 91.0 | unknown | — |",
            text,
        )
        self.assertIn(
            "|  | retrieved | pair1-retrieved | — | 2 | 91.0 | unknown | — |",
            text,
        )
        for run in ("pair1-baseline", "pair1-retrieved", "pair2-baseline"):
            line = next(ln for ln in text.splitlines() if run in ln)
            self.assertIn("| unknown |", line)
            self.assertNotIn("| 0.5 |", line)
            self.assertNotIn("| 0.0 |", line)
            self.assertNotIn("| None |", line)

    def test_pair_table_has_14_columns_in_all_branches(self) -> None:
        """Header/separator/строки (вкл. dup и без режимов) — 14 колонок."""
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="same")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="same")
        make_run(self.dir, "pair1-retrieved-retry", status="success",
                 memory={"enabled": True}, issue_body="same")
        report = build_report(self.dir, None)
        # Ветка «пара без распознанных режимов»: через build_report такая
        # пара не возникает (пары строятся из строк), поэтому подмешиваем
        # пустую запись напрямую в рендер.
        report["by_pair"]["pair9"] = {
            "body_mismatch": False,
            "body_unverified": True,
        }
        text = render_markdown(report)
        lines = text.splitlines()
        header_idx = next(
            i for i, ln in enumerate(lines) if ln.startswith("| пара | режим |")
        )
        table_lines = []
        for ln in lines[header_idx:]:
            if not ln.startswith("|"):
                break
            table_lines.append(ln)
        # header + separator + baseline + retrieved + retrieved (dup) + pair9.
        self.assertEqual(len(table_lines), 6)
        for ln in table_lines:
            cells = ln.strip().split("|")[1:-1]
            self.assertEqual(len(cells), 14, ln)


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
