from __future__ import annotations

import contextlib
import hashlib
import io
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
    derive_valid_pr,
    group_pairs,
    main,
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
    patch_text: str | None = None,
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
    if patch_text is not None:
        (run / "patch.diff").write_text(patch_text, encoding="utf-8")
    return run


# Живой unified diff (формат .harness-state/ab_live/artifacts/pair1-*):
# 3 файла, добавлений и удалений — по строкам +/- без заголовков +++ / ---.
LIVE_PATCH = (
    "diff --git a/harness-state.json b/harness-state.json\n"
    "new file mode 100644\n"
    "index 0000000..bccffb8\n"
    "--- /dev/null\n"
    "+++ b/harness-state.json\n"
    "@@ -0,0 +1,3 @@\n"
    "+{\n"
    '+  "finished": true\n'
    "+}\n"
    "diff --git a/src/lib/utils.ts b/src/lib/utils.ts\n"
    "new file mode 100644\n"
    "index 0000000..1111111\n"
    "--- /dev/null\n"
    "+++ b/src/lib/utils.ts\n"
    "@@ -0,0 +1,2 @@\n"
    "+export function truncate(text: string, maxLength: number): string {\n"
    "+  return text;\n"
    "+}\n"
)
# LIVE_PATCH: additions=6, deletions=0, files=2.


def live_attempts(review_result: str) -> list[dict]:
    """attempts в живом формате meta.json: preflight + route с verify/review."""
    return [
        {"kind": "preflight", "route": "kimi-k31-pro-nvidia",
         "model": "moonshotai/kimi-k3.1-pro", "exit": 1, "duration_s": 15.25,
         "error": "NVIDIA API 503: overloaded"},
        {"kind": "route", "route": "mistral-large-4-nvidia",
         "model": "mistralai/mistral-large-4-1t-a52b", "exit": 0,
         "duration_s": 779.89, "completed": True, "failed": False,
         "error": None,
         "verify": [
             {"name": "readme-exists", "ok": True, "duration_s": 0.02, "error": None},
             {"name": "no-generated-artifacts", "ok": True, "duration_s": 0.01,
              "error": None},
             {"name": "no-client-secrets", "ok": True, "duration_s": 0.02,
              "error": None},
         ],
         "review": {"id": "req-ffa5f6b64b33", "type": "review",
                    "route_id": "mistral-large-4-nvidia-6f0e324c",
                    "status": "completed", "result": review_result}},
    ]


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
        """Quality-поля берутся из meta.json / outcomes.json, без выдумок.

        valid_pr готовым флагом не читается: без ингредиентов (patch/PR/
        review) он unknown, даже если outcomesvalid_pr=True (см. derive).
        """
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
        self.assertIsNone(row["valid_pr"])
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
        """valid_pr/verify_passed — в конце строки пары, не между позиционными полями.

        valid_pr здесь вычисляется: baseline — все ингредиенты + review PASS,
        retrieved — review FAIL (готовый outcomes.valid_pr=False не читается).
        """
        def attempts(result: str) -> list[dict]:
            return [
                {"kind": "preflight", "duration_s": 1},
                {"kind": "route", "duration_s": 60},
                {"kind": "route", "duration_s": 30,
                 "review": {"type": "review", "status": "completed",
                            "result": result}},
            ]

        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="same body", patch_text=LIVE_PATCH,
                 meta_extra={"issue": 18,
                             "attempts": attempts("PASS\n\nok")})
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="same body",
                 patch_text=LIVE_PATCH,
                 meta_extra={"issue": 19,
                             "attempts": attempts("FAIL\n\nnope")})
        (self.dir.parent / "dry_run_prs.json").write_text(json.dumps({
            "18": "https://github.com/free-autonomy-harness/harness-sandbox/pull/18",
            "19": "https://github.com/free-autonomy-harness/harness-sandbox/pull/17",
        }))
        outcomes = {
            "pair1-baseline": {"merged": True, "reverted": False, "iterations": 1,
                               "valid_pr": False, "verify_passed": True},
            "pair1-retrieved": {"merged": False, "reverted": True, "iterations": 2,
                                "valid_pr": True, "verify_passed": True},
        }
        (self.dir.parent / "outcomes.json").write_text(json.dumps(outcomes))
        report = build_report(self.dir, self.dir.parent / "outcomes.json")
        text = render_markdown(report)
        # Новый порядок колонок: пара, режим, прогон, merged, attempts, …, body,
        # valid_pr и verify_passed — последними.
        self.assertIn("| пара | режим | прогон | merged | attempts |", text)
        self.assertNotIn("merged | valid_pr | verify_passed | attempts", text)
        self.assertIn(
            "| pair1 | baseline | pair1-baseline | да | 2 | 91.0 | 0.5 | 1 | — | 6 | — | "
            "ok | да | да |",
            text,
        )
        self.assertIn(
            "|  | retrieved | pair1-retrieved | нет | 2 | 91.0 | 0.5 | 2 | — | 6 | — |  | "
            "нет | да |",
            text,
        )

    def test_quality_fields_from_meta_branch_when_outcomes_missing(self) -> None:
        """Meta-ветка: без outcomes quality-поля берутся из meta.json.

        Кроме valid_pr: готовый meta.valid_pr=False не читается, а
        вычисляется — без patch/PR/review ингредиентов это unknown.
        """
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
        # Вычисленный valid_pr=False: явный patch_size=0 — известное
        # доказательство пустого patch (не флаг valid_pr=False из meta).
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
        """Единый приоритет meta/outcomes для флаговых полей; valid_pr же
        вычисляется и приоритет флага meta>outcomes к нему не применяется."""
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
        # valid_pr: ни meta False, ни outcomes True флагами не читаются.
        self.assertIsNone(row["valid_pr"])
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
        # valid_pr не берётся флагами ни из meta, ни из outcomes; здесь
        # False вычислен: outcomes.patch_size=0 — известное отсутствие patch.
        self.assertIs(row["valid_pr"], False)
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


class AbValidPrTest(unittest.TestCase):
    """valid_pr вычисляется из артефактов, а не читается готовым флагом (#208).

    Фикстуры повторяют живой формат .harness-state/ab_live: meta.status /
    meta.issue / meta.attempts[].review.result (PASS…/FAIL… первой строкой),
    patch.diff (unified diff), dry_run_prs.json (`{"18": ".../pull/18"}`),
    outcomes.json (`{merged, reverted, iterations}`).
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def _write_dry_run_prs(self, mapping: dict) -> Path:
        path = self.dir.parent / "dry_run_prs.json"
        path.write_text(json.dumps(mapping), encoding="utf-8")
        return path

    def _valid_run(self, name: str, *, issue: int = 18,
                   review: str = "PASS\n\nThe implementation matches.",
                   status: str = "success", patch_text: str | None = LIVE_PATCH,
                   meta_extra: dict | None = None,
                   memory: dict | None = None) -> Path:
        extra: dict = {
            "issue": issue,
            "files": ["harness-state.json", "src/lib/utils.ts"],
            "patch_sha256": "c41026d0859b15f9b5e6214111625d0ed596c9e7193401c73b65e275f15b705e",
            "attempts": live_attempts(review),
        }
        if meta_extra:
            extra.update(meta_extra)
        return make_run(
            self.dir, name, status=status, memory={} if memory is None else memory,
            patch_text=patch_text, meta_extra=extra,
        )

    def test_live_format_all_ingredients_true_and_diffstat(self) -> None:
        run = self._valid_run("pair1-baseline", issue=18)
        self._write_dry_run_prs({
            "18": "https://github.com/free-autonomy-harness/harness-sandbox/pull/18",
            "19": "https://github.com/free-autonomy-harness/harness-sandbox/pull/17",
        })
        outcomes_path = self.dir.parent / "outcomes.json"
        outcomes_path.write_text(json.dumps(
            {"pair1-baseline": {"merged": False, "reverted": False, "iterations": 1}}))
        report = build_report(self.dir, outcomes_path)
        row = report["rows"][0]
        self.assertIs(row["valid_pr"], True)
        # patch_size — diffstat LIVE_PATCH: 6 добавлений, 0 удалений.
        self.assertEqual(row["patch_size"], 6)
        self.assertEqual(report["by_mode"]["baseline"]["valid_pr_rate"], 1.0)
        baseline_line = next(
            ln for ln in render_markdown(report).splitlines()
            if ln.startswith("| baseline |"))
        self.assertTrue(baseline_line.endswith("| 100% |"), baseline_line)
        # Прямой вызов derive_valid_pr на живых ключах meta.
        meta = json.loads((run / "meta.json").read_text(encoding="utf-8"))
        self.assertIs(derive_valid_pr(
            run, meta, {"merged": False},
            {"18": "https://github.com/free-autonomy-harness/harness-sandbox/pull/18"},
        ), True)

    def test_last_review_attempt_wins_with_pr_evidence(self) -> None:
        def route(result: str) -> dict:
            return {"kind": "route", "duration_s": 10,
                    "review": {"type": "review", "status": "completed",
                               "result": result}}

        pr = {"pr_url": "https://github.com/free-autonomy-harness/harness-sandbox/pull/99"}
        self._valid_run("run-fail-then-pass", meta_extra={
            **pr, "attempts": [route("FAIL\n\nRequired tests are missing"),
                               route("PASS\n\nStatic review ok")]})
        self._valid_run("run-pass-then-fail", meta_extra={
            **pr, "attempts": [route("PASS\n\nok"),
                               route("FAIL\n\nAll earlier checks PASS, "
                                     "but this patch is rejected")]})
        self._valid_run("run-lowercase-pass", meta_extra={
            **pr, "attempts": [route("pass\n\nlowercase verdict")]})
        rows = {r["run"]: r for r in build_report(self.dir, None)["rows"]}
        self.assertIs(rows["run-fail-then-pass"]["valid_pr"], True)
        self.assertIs(rows["run-pass-then-fail"]["valid_pr"], False)
        self.assertIs(rows["run-lowercase-pass"]["valid_pr"], True)

    def test_known_false_conditions_are_false_not_unknown(self) -> None:
        self._valid_run("run-partial", status="partial")
        self._valid_run("run-empty-patch", patch_text="")
        self._valid_run("run-zero-pr", meta_extra={"pr_number": 0})
        self._write_dry_run_prs({
            "18": "https://github.com/free-autonomy-harness/harness-sandbox/pull/18",
        })
        # run-zero-pr: явный pr_number=0 в meta, но dry_run_prs по issue=18
        # даёт положительный PR — положительное доказательство побеждает.
        report = build_report(self.dir, None)
        rows = {r["run"]: r for r in report["rows"]}
        self.assertIs(rows["run-partial"]["valid_pr"], False)
        self.assertIs(rows["run-empty-patch"]["valid_pr"], False)
        self.assertEqual(rows["run-empty-patch"]["patch_size"], 0)
        self.assertIs(rows["run-zero-pr"]["valid_pr"], True)

    def test_explicit_zero_pr_without_other_evidence_is_false(self) -> None:
        run = self._valid_run("run-zero-pr", meta_extra={"pr_number": 0})
        meta = json.loads((run / "meta.json").read_text(encoding="utf-8"))
        self.assertIs(derive_valid_pr(run, meta, {}, None), False)

    def test_missing_ingredients_are_unknown_not_false(self) -> None:
        # Нет patch.diff и явного patch_size.
        self._valid_run("run-no-patch", patch_text=None,
                        meta_extra={"pr_url": "https://example/pull/1"})
        # Нет PR: ни dry_run_prs, ни pr_url/pr_number.
        self._valid_run("run-no-pr")
        # Нет review: route без review, orchestrator.json нет.
        self._valid_run("run-no-review",
                        meta_extra={"pr_url": "https://example/pull/1",
                                    "attempts": [{"kind": "route", "duration_s": 60}]})
        rows = {r["run"]: r for r in build_report(self.dir, None)["rows"]}
        for name in ("run-no-patch", "run-no-pr", "run-no-review"):
            self.assertIsNone(rows[name]["valid_pr"], name)
        # Нет status.
        run = self.dir / "run-no-pr"
        meta = json.loads((run / "meta.json").read_text(encoding="utf-8"))
        del meta["status"]
        self.assertIsNone(derive_valid_pr(run, meta, {}, None))
        # Review есть, но без вердикта PASS/FAIL первой строкой.
        meta["status"] = "success"
        meta["attempts"] = [{"kind": "route", "duration_s": 60,
                             "review": {"type": "review", "status": "completed",
                                        "result": "looks good, no verdict given"}}]
        meta["pr_url"] = "https://example/pull/1"
        self.assertIsNone(derive_valid_pr(run, meta, {}, None))

    def test_explicit_valid_pr_flag_is_ignored(self) -> None:
        # Флаг False при всех ингредиентах не мешает вычисленному True.
        self._valid_run("run-flag-false", meta_extra={
            "valid_pr": False,
            "pr_url": "https://example/pull/1",
        })
        # Флаг True без ингредиентов не создаёт True.
        make_run(self.dir, "run-flag-true", status="success", memory={},
                 meta_extra={"valid_pr": True})
        outcomes_path = self.dir.parent / "outcomes.json"
        outcomes_path.write_text(json.dumps(
            {"run-flag-true": {"valid_pr": True}}))
        rows = {r["run"]: r for r in build_report(self.dir, outcomes_path)["rows"]}
        self.assertIs(rows["run-flag-false"]["valid_pr"], True)
        self.assertIsNone(rows["run-flag-true"]["valid_pr"])

    def test_pr_evidence_sources(self) -> None:
        run = self._valid_run("run-pr-sources")
        meta = json.loads((run / "meta.json").read_text(encoding="utf-8"))
        url = "https://github.com/free-autonomy-harness/harness-sandbox/pull/18"
        self.assertIs(derive_valid_pr(run, {**meta, "pr_url": url}, {}, None), True)
        self.assertIs(derive_valid_pr(run, meta, {"pr_number": 42}, None), True)
        self.assertIs(derive_valid_pr(run, meta, {}, {"18": url}), True)
        self.assertIs(derive_valid_pr(run, meta, {}, {"run-pr-sources": url}), True)
        self.assertIs(derive_valid_pr(
            run, meta, {}, {"18": {"number": 18, "html_url": url}}), True)
        self.assertIsNone(derive_valid_pr(run, meta, {}, {}))
        self.assertIsNone(derive_valid_pr(run, meta, {}, {"18": "unknown"}))

    def test_patch_evidence_fallback_without_patch_file(self) -> None:
        run = self._valid_run("run-no-file", patch_text=None)
        meta = json.loads((run / "meta.json").read_text(encoding="utf-8"))
        base = {**meta, "pr_url": "https://example/pull/1"}
        del base["patch_sha256"]
        self.assertIsNone(derive_valid_pr(run, base, {}, None))
        self.assertIs(derive_valid_pr(run, {**base, "patch_size": 5}, {}, None), True)
        self.assertIs(derive_valid_pr(run, {**base, "patch_size": 0}, {}, None), False)

    def test_patch_size_fallback_and_explicit_priority(self) -> None:
        self._valid_run("run-diffstat")
        self._valid_run("run-explicit", meta_extra={"patch_size": 999})
        rows = {r["run"]: r for r in build_report(self.dir, None)["rows"]}
        self.assertEqual(rows["run-diffstat"]["patch_size"], 6)
        # Явный meta.patch_size выигрывает у diffstat, как и прежде у outcomes.
        self.assertEqual(rows["run-explicit"]["patch_size"], 999)

    def test_orchestrator_review_fallback(self) -> None:
        route_no_review = [{"kind": "route", "duration_s": 60}]
        run_pass = self._valid_run(
            "run-orch-pass",
            meta_extra={"pr_url": "https://example/pull/1",
                        "attempts": route_no_review})
        (run_pass / "orchestrator.json").write_text(json.dumps([
            {"id": "req-1", "type": "explore", "status": "completed",
             "result": "findings"},
            {"id": "req-2", "type": "review", "status": "completed",
             "result": "PASS\n\nNo blockers found."},
        ]))
        run_fail = self._valid_run(
            "run-orch-fail",
            meta_extra={"pr_url": "https://example/pull/1",
                        "attempts": route_no_review})
        (run_fail / "orchestrator.json").write_text(json.dumps([
            {"id": "req-3", "type": "review", "status": "completed",
             "result": "FAIL\n\nOnly harness-state.json changed."},
        ]))
        rows = {r["run"]: r for r in build_report(self.dir, None)["rows"]}
        self.assertIs(rows["run-orch-pass"]["valid_pr"], True)
        self.assertIs(rows["run-orch-fail"]["valid_pr"], False)

    def test_by_mode_valid_pr_rate_known_denominator(self) -> None:
        pr = {"pr_url": "https://example/pull/1"}
        self._valid_run("base-true", meta_extra=pr)
        self._valid_run("base-false", review="FAIL\n\nrejected",
                        meta_extra=pr)
        self._valid_run("base-unknown", patch_text=None, meta_extra=pr)
        self._valid_run("retr-unknown", patch_text=None, meta_extra=pr,
                        memory={"enabled": True})
        report = build_report(self.dir, None)
        # Знаменатель — только известные valid_pr: 1 True из 2 известных.
        self.assertEqual(report["by_mode"]["baseline"]["valid_pr_rate"], 0.5)
        self.assertIsNone(report["by_mode"]["retrieved"]["valid_pr_rate"])
        text = render_markdown(report)
        baseline_line = next(
            ln for ln in text.splitlines() if ln.startswith("| baseline |"))
        retrieved_line = next(
            ln for ln in text.splitlines() if ln.startswith("| retrieved |"))
        self.assertTrue(baseline_line.endswith("| 50% |"), baseline_line)
        self.assertTrue(retrieved_line.endswith("| — |"), retrieved_line)

    def test_cli_dry_run_prs_flag_and_missing_file_strict(self) -> None:
        self._valid_run("run-cli", issue=18)
        elsewhere = self.dir.parent / "elsewhere"
        elsewhere.mkdir()
        prs_path = elsewhere / "prs.json"
        prs_path.write_text(json.dumps(
            {"18": "https://github.com/free-autonomy-harness/harness-sandbox/pull/18"}))
        report_path = self.dir.parent / "report.json"
        with contextlib.redirect_stdout(io.StringIO()):
            rc = main(["--artifacts", str(self.dir),
                       "--dry-run-prs", str(prs_path),
                       "--report", str(report_path)])
        self.assertEqual(rc, 0)
        written = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertIs(written["rows"][0]["valid_pr"], True)
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            rc_missing = main(["--artifacts", str(self.dir),
                               "--dry-run-prs", str(self.dir.parent / "nope.json")])
        self.assertEqual(rc_missing, 1)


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
