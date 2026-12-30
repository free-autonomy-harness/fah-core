from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ab_batch, slot_lease  # noqa: E402
from scripts.common import GitHubError, HarnessError, MAX_JSON_BYTES  # noqa: E402

CORE = "o/fah-core"
WORK = "o/fah-work"
TARGET_REPO = "o/fain"


class FakeGitHub:
    """Минимальный фейк GitHub API для ab_batch."""

    def __init__(self) -> None:
        self.variables: dict[tuple[str, str], str] = {}
        self.var_calls: list[tuple[str, str, str | None]] = []
        self.runs: dict[int, dict] = {}
        self.workflows: dict[tuple[str, str], list[int]] = {}
        self.run_seq = 1000
        self.pr_seq = 700
        self.prs: dict[str, int] = {}
        self.agent_conclusions: deque[str] = deque()
        self.publish_conclusion = "success"
        self.fail_preflight = False
        self.fail_dispatch: set[str] = set()  # workflow filenames, которые бросают HarnessError
        self.artifacts: dict[int, dict] = {}
        self.dispatch_log: list[dict] = []
        self.default_branch_name = "main"
        # issues: A/B-пары (создание/переиспользование)
        self.issues: dict[int, dict] = {}
        self.issue_seq = 500
        self.issue_create_log: list[dict] = []
        self.issue_patch_log: list[tuple[int, dict]] = []
        self.label_calls: list[tuple[str, int, list[str]]] = []
        self.fail_get_run_401 = False
        self.fail_set_variable_401 = False

    # variables
    def get_variable(self, repo, name):
        return self.variables.get((repo, name))

    def set_variable(self, repo, name, value):
        if self.fail_set_variable_401:
            raise GitHubError(401, "Bad credentials", f"https://api.github.com/repos/{repo}/actions/variables/{name}")
        self.var_calls.append(("set", f"{repo}:{name}", value))
        self.variables[(repo, name)] = value

    def delete_variable(self, repo, name):
        self.var_calls.append(("delete", f"{repo}:{name}", None))
        self.variables.pop((repo, name), None)

    # repos
    def default_branch(self, repo):
        return self.default_branch_name

    def branch_sha(self, repo, branch):
        assert branch == "main"
        return "a" * 40

    # actions
    def _new_run(self, repo, workflow, inputs):
        self.run_seq += 1
        run_id = self.run_seq
        issue = int(inputs.get("issue") or 0)
        if workflow == "check-models.yml":
            conclusion = "failure" if self.fail_preflight else "success"
        elif workflow == "agent.yml":
            conclusion = self.agent_conclusions.popleft() if self.agent_conclusions else "success"
        else:
            conclusion = self.publish_conclusion
        run = {
            "id": run_id,
            "status": "completed",
            "conclusion": conclusion,
            "created_at": "2026-12-11T00:00:00Z",
            "updated_at": "2026-12-11T00:01:40Z",
            "head_sha": "a" * 40,
        }
        self.runs[run_id] = run
        self.workflows.setdefault((repo, workflow), []).append(run_id)
        if workflow == "agent.yml" and issue:
            self.prs[f"harness/issue-{issue}-{run_id}"] = self.pr_seq
            self.pr_seq += 1
        return run_id

    def dispatch_workflow(self, repo, workflow, ref, inputs):
        if workflow in self.fail_dispatch:
            raise HarnessError(f"dispatch failed for {workflow}")
        run_id = self._new_run(repo, workflow, inputs)
        self.dispatch_log.append(
            {"repo": repo, "workflow": workflow, "ref": ref, "inputs": dict(inputs),
             "run_id": run_id, "variables": dict(self.variables)}
        )

    def get(self, path, **kwargs):
        if "/actions/workflows/" in path and path.endswith("/runs?event=workflow_dispatch&per_page=20"):
            repo = path.split("/repos/")[1].split("/actions/workflows/")[0]
            workflow = path.split("/actions/workflows/")[1].split("/runs")[0]
            ids = self.workflows.get((repo, workflow), [])
            return {"workflow_runs": [self.runs[i] for i in reversed(ids)]}
        raise AssertionError(f"unexpected GET {path}")

    def get_workflow_run(self, repo, run_id):
        if self.fail_get_run_401:
            raise GitHubError(401, "Bad credentials", f"https://api.github.com/repos/{repo}/actions/runs/{run_id}")
        return dict(self.runs[int(run_id)])

    # artifacts
    def download_artifact_named(self, repo, run_id, name, dest):
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        payload = self.artifacts.get(int(run_id))
        if payload is None:
            raise HarnessError(f"artifact {name} for run {run_id} not found")
        for filename, content in payload.items():
            if isinstance(content, bytes):
                (dest / filename).write_bytes(content)
            else:
                (dest / filename).write_text(content, encoding="utf-8")
        return dest

    # pulls
    def list_pulls(self, repo, *, state="open", head=None, base=None):
        return [
            {"number": number, "head": {"ref": branch}, "base": {"ref": base or "main"}}
            for branch, number in self.prs.items()
        ]

    # issues
    def add_issue(self, title, body, labels=(), state="open"):
        self.issue_seq += 1
        number = self.issue_seq
        self.issues[number] = {
            "number": number,
            "title": title,
            "body": body,
            "state": state,
            "labels": [{"name": name} for name in labels],
        }
        return number

    def list_issues(self, repo, *, labels=None, state="open", limit=100, **kwargs):
        states = {"open": ("open",), "closed": ("closed",), "all": ("open", "closed")}
        wanted = states.get(state, ("open",))
        if isinstance(labels, str):
            wanted_labels = {part.strip() for part in labels.split(",") if part.strip()}
        else:
            wanted_labels = set(labels or [])
        return [
            {**issue, "labels": [dict(label) for label in issue["labels"]]}
            for issue in sorted(self.issues.values(), key=lambda item: item["number"])
            if issue["state"] in wanted
            and wanted_labels.issubset({label["name"] for label in issue["labels"]})
        ][:limit]

    def create_issue(self, repo, title, body, labels=None):
        names = list(labels or [])
        self.issue_create_log.append({"repo": repo, "title": title, "body": body, "labels": names})
        number = self.add_issue(title, body, names)
        return dict(self.issues[number])

    def update_issue(self, repo, number, **fields):
        self.issue_patch_log.append((int(number), dict(fields)))
        issue = self.issues[int(number)]
        issue.update(fields)
        return dict(issue)

    def ensure_label(self, repo, name, color="ededed", description=""):
        return None

    def add_labels(self, repo, number, names):
        names = [name for name in names if name]
        self.label_calls.append(("add", int(number), names))
        # issue может отсутствовать в фикстуре (например, A/B-агент помечает
        # harness:active на issue, которого в тесте нет) — заводим заглушку.
        issue = self.issues.setdefault(
            int(number), {"number": int(number), "labels": []}
        )
        have = {label["name"] for label in issue["labels"]}
        for name in names:
            if name not in have:
                issue["labels"].append({"name": name})
                have.add(name)
        return None

    def remove_label(self, repo, number, name):
        self.label_calls.append(("remove", int(number), [name]))
        issue = self.issues.setdefault(
            int(number), {"number": int(number), "labels": []}
        )
        issue["labels"] = [label for label in issue["labels"] if label["name"] != name]
        return None


def make_meta(*, error=None, wall=100.0, attempts=1):
    attempts_list = [{"kind": "preflight", "duration_s": 1.0}]
    for _ in range(attempts):
        attempts_list.append({"kind": "route", "duration_s": wall, "error": error})
    meta = {"status": "success" if not error else "failed", "attempts": attempts_list}
    if error:
        meta["error"] = error
    return json.dumps(meta)


def fake_artifact(meta: str, lessons: int = 2, cost: float = 0.01) -> dict[str, str]:
    return {
        "meta.json": meta,
        "memory.json": json.dumps({"enabled": True, "lesson_ids": [f"l{i}" for i in range(lessons)]}),
        "usage-glm.json": json.dumps({"route": "glm", "api_calls": 3, "input_tokens": 100,
                                      "output_tokens": 50, "estimated_cost_usd": cost}),
    }


class LayoutArtifactGitHub(FakeGitHub):
    """FakeGitHub, раскладывающий артефакт по layout: файл/каталог/без прав.

    Значение layout: JSON-текст файла, ``"dir"`` (каталог с именем файла)
    или ``"unreadable"`` (файл без прав на чтение).
    """

    def __init__(self, layout: dict[str, str]) -> None:
        super().__init__()
        self.layout = layout

    def download_artifact_named(self, repo, run_id, name, dest):
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        for filename, kind in self.layout.items():
            path = dest / filename
            if kind == "dir":
                path.mkdir()
            elif kind == "unreadable":
                path.write_text("{}", encoding="utf-8")
                path.chmod(0)
            elif isinstance(kind, tuple) and kind[0] == "symlink":
                path.symlink_to(kind[1])
            else:
                path.write_text(kind, encoding="utf-8")
        return dest


def make_config(tmpdir: str, pairs, **overrides):
    cfg = {
        "pairs": pairs,
        "target": "fain",
        "target_repo": TARGET_REPO,
        "issue_repo": CORE,
        "work_repo": WORK,
        "model_route": "nemotron-super-vl-nvidia",
        "chain": list(ab_batch.DEFAULT_CHAIN),
        "dry_run": True,
        "max_pairs": None,
        "report": str(Path(tmpdir) / "ab_batch_report.json"),
        "poll_interval": 0,
        "run_timeout": 60,
        "publish_timeout": 60,
        "preflight_timeout": 60,
        "skip_preflight": False,
    }
    cfg.update(overrides)
    return cfg


PAIRS = [
    {"pair": "pair11", "baseline": 46, "retrieved": 47},
    {"pair": "pair12", "baseline": 70, "retrieved": 71},
]

NEW_PAIR_BODY = "## Задача\n\nДобавить поиск по ленте.\n\n## Критерии\n\n- тесты зелёные\n"
NEW_PAIR = {"pair": "pair14", "title": "fain: поиск по ленте", "body": NEW_PAIR_BODY, "target": "fain"}


def run_batch(fake: FakeGitHub, cfg: dict):
    with mock.patch("time.sleep", lambda *_: None):
        return ab_batch.Batch(fake, cfg).run()


class ParseTest(unittest.TestCase):
    def test_parse_pairs_spec(self):
        self.assertEqual(
            ab_batch.parse_pairs_spec("pair11=46:47, pair12=70:71"),
            [{"pair": "pair11", "baseline": 46, "retrieved": 47},
             {"pair": "pair12", "baseline": 70, "retrieved": 71}],
        )

    def test_parse_pairs_spec_rejects_garbage(self):
        with self.assertRaises(HarnessError):
            ab_batch.parse_pairs_spec("pair11=46")

    def test_disabled_routes_pin(self):
        # Живой контракт fah-work: subq-маршрут + единственный NVIDIA Nemotron.
        chain = ["subq-savant-1.4-direct", "nemotron-super-vl-nvidia"]
        disabled = ab_batch.disabled_routes(chain, "nemotron-super-vl-nvidia")
        self.assertNotIn("nemotron-super-vl-nvidia", disabled.split(","))
        self.assertIn("subq-savant-1.4-direct", disabled.split(","))
        self.assertEqual(len(disabled.split(",")), len(chain) - 1)

    def test_disabled_routes_single_route_chain_is_none(self):
        # Канон DEFAULT_CHAIN = один маршрут: pin его ничего не отключает.
        self.assertEqual(
            ab_batch.disabled_routes(ab_batch.DEFAULT_CHAIN, "nemotron-super-vl-nvidia"),
            "none",
        )

    def test_default_chain_has_no_nvidia_route_but_nemotron(self):
        # Guard: все NVIDIA-модели харнеса → Nemotron; чужие NVIDIA-маршруты
        # не должны вернуться в fallback-цепочку.
        self.assertIn("nemotron-super-vl-nvidia", ab_batch.DEFAULT_CHAIN)
        nvidia_routes = [r for r in ab_batch.DEFAULT_CHAIN if "nvidia" in r]
        self.assertEqual(nvidia_routes, ["nemotron-super-vl-nvidia"])

    def test_disabled_routes_unknown_pin_fails(self):
        with self.assertRaises(HarnessError):
            ab_batch.disabled_routes(ab_batch.DEFAULT_CHAIN, "nope")

    def test_normalize_and_pair_seed(self):
        self.assertIsNone(ab_batch.normalize_seed(None))
        self.assertIsNone(ab_batch.normalize_seed(""))
        self.assertEqual(ab_batch.normalize_seed(0), 0)  # 0 валиден, не absent
        self.assertEqual(ab_batch.normalize_seed("42"), 42)
        self.assertEqual(ab_batch.pair_seed({}, None), None)
        self.assertEqual(ab_batch.pair_seed({}, 42), 42)
        self.assertEqual(ab_batch.pair_seed({"seed": 0}, 42), 0)  # пара важнее
        self.assertEqual(ab_batch.pair_seed({"seed": 7}, 42), 7)
        with self.assertRaises(HarnessError):
            ab_batch.normalize_seed("bogus")
        with self.assertRaises(HarnessError):
            ab_batch.normalize_seed(True)  # bool — не seed

    def test_load_pairs_file_yaml(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.yml"
            path.write_text(
                "target: fain\nmodel_route: nemotron-super-vl-nvidia\npairs:\n  - {pair: pair11, baseline: 46, retrieved: 47}\n",
                encoding="utf-8",
            )
            pairs, defaults = ab_batch.load_pairs_file(path)
        self.assertEqual(pairs, [{"pair": "pair11", "baseline": 46, "retrieved": 47}])
        self.assertEqual(defaults["target"], "fain")

    def test_load_pairs_file_yaml_seed_per_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.yml"
            path.write_text(
                "target: fain\nmodel_route: nemotron-super-vl-nvidia\nseed: 42\npairs:\n"
                "  - {pair: pair11, baseline: 46, retrieved: 47}\n"
                "  - {pair: pair12, baseline: 70, retrieved: 71, seed: 0}\n"
                "  - {pair: pair13, baseline: 72, retrieved: 73, seed: 7}\n",
                encoding="utf-8",
            )
            pairs, defaults = ab_batch.load_pairs_file(path)
        self.assertNotIn("seed", pairs[0])  # без per-pair — применится batch seed
        self.assertEqual(pairs[1]["seed"], 0)
        self.assertEqual(pairs[2]["seed"], 7)
        self.assertEqual(defaults["seed"], 42)

    def test_load_pairs_file_rejects_traversal_and_invalid_pair_names(self):
        bad_names = ["../outside", "a/b", "a\\b", ".", "..", "", None, True]
        for bad in bad_names:
            with self.subTest(pair=bad), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "m.json"
                path.write_text(
                    json.dumps({
                        "target": "fain",
                        "model_route": "nemotron-super-vl-nvidia",
                        "pairs": [{"pair": bad, "baseline": 46, "retrieved": 47}],
                    }),
                    encoding="utf-8",
                )
                with self.assertRaises(HarnessError):
                    ab_batch.load_pairs_file(path)

    def test_parse_pairs_spec_and_new_pairs_reject_dot_segments(self):
        for bad in (".", ".."):
            with self.subTest(spec=bad):
                with self.assertRaises(HarnessError):
                    ab_batch.parse_pairs_spec(f"{bad}=46:47")
            with self.subTest(new_pair=bad), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "m.json"
                path.write_text(
                    json.dumps({
                        "target": "fain",
                        "model_route": "nemotron-super-vl-nvidia",
                        "new_pairs": [{"pair": bad, "title": "t", "body": "b"}],
                    }),
                    encoding="utf-8",
                )
                with self.assertRaises(HarnessError):
                    ab_batch.load_pairs_file(path)


class LoadReportTest(unittest.TestCase):
    """Отчёт прошлого прогона: битый файл пропускается с warning, не роняя батч."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "ab_batch_report.json"

    def _load_bytes(self, payload: bytes) -> dict:
        self.path.write_bytes(payload)
        return ab_batch.load_report(self.path)

    def _load_text(self, payload: str) -> dict:
        return self._load_bytes(payload.encode("utf-8"))

    def _assert_skipped(self, report: dict) -> None:
        self.assertEqual(report["pairs"], [])
        self.assertEqual(report["version"], 1)
        self.assertTrue(
            any("не читается" in w or "нет объекта" in w
                for w in report.get("warnings") or []),
            report.get("warnings"),
        )

    def test_missing_report_is_empty_without_warning(self):
        self.assertEqual(
            ab_batch.load_report(self.path), {"version": 1, "pairs": []}
        )

    def test_valid_report_is_returned_unchanged(self):
        data = {
            "version": 1,
            "pairs": [{"pair": "pair11", "status": "done"}],
            "new_pairs": {},
        }
        self.assertEqual(self._load_text(json.dumps(data)), data)

    def test_bool_version_is_not_a_number(self):
        # bool не число (как в соседних гардах): True не версия 1.
        report = self._load_text('{"version": true, "pairs": []}')
        self.assertEqual(report["version"], 1)
        self.assertNotIn("warnings", report)

    def test_deep_report_is_skipped(self):
        # Глубокая вложенность: json.loads бросает RecursionError.
        self._assert_skipped(self._load_text("[" * 200000 + "]" * 200000))

    def test_huge_int_report_is_skipped(self):
        # Лимит 4300 цифр у int: json.loads бросает ValueError.
        self._assert_skipped(self._load_text('{"n": ' + "1" * 5000 + "}"))

    def test_broken_utf8_report_is_skipped(self):
        # UnicodeDecodeError (подкласс ValueError) при чтении файла.
        self._assert_skipped(self._load_bytes(b'{"pairs": "\xff"}'))

    def test_directory_report_is_skipped(self):
        self.path.mkdir()
        self._assert_skipped(ab_batch.load_report(self.path))

    def test_shape_mismatch_is_skipped(self):
        for payload in ("null", "[]", "5", '{"pairs": 5}', '{"pairs": "x"}'):
            with self.subTest(payload=payload):
                self._assert_skipped(self._load_text(payload))


class FindPrTest(unittest.TestCase):
    """PR многошаговой A/B-ноги живёт на continue-ветке, не только run-id."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeGitHub()
        self.batch = ab_batch.Batch(self.fake, make_config(self.tmp.name, PAIRS[:1]))

    def test_continue_branch_is_found(self):
        self.fake.prs["harness/issue-70-continue"] = 712
        found = self.batch.find_pr(
            TARGET_REPO,
            "harness/issue-70-49030622811",
            issue=70,
        )
        self.assertEqual(found, 712)

    def test_exact_run_id_branch_has_priority(self):
        self.fake.prs["harness/issue-70-continue"] = 712
        self.fake.prs["harness/issue-70-49030622811"] = 711
        found = self.batch.find_pr(
            TARGET_REPO,
            "harness/issue-70-49030622811",
            issue=70,
        )
        self.assertEqual(found, 711)


class BatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeGitHub()

    def good_artifacts(self):
        # run ids назначаются по порядку: 1001 preflight, 1002 agent baseline, 1003 publish,
        # 1004 agent retrieved, 1005 publish ...
        for run_id in (1002, 1004, 1006, 1008):
            self.fake.artifacts[run_id] = fake_artifact(make_meta())

    def test_happy_path_order_and_variables(self):
        self.good_artifacts()
        self.fake.variables[(CORE, "HARNESS_DRY_RUN")] = "false"  # до батча было false
        cfg = make_config(self.tmp.name, PAIRS[:1])
        report = run_batch(self.fake, cfg)

        self.assertEqual(report["status"], "completed")
        calls = [(c["workflow"], c["inputs"].get("memory_mode") or c["inputs"].get("mode")) for c in self.fake.dispatch_log]
        self.assertEqual(
            calls,
            [
                ("check-models.yml", "preflight"),
                ("agent.yml", "baseline"),
                ("publish.yml", None),
                ("agent.yml", "retrieved"),
                ("publish.yml", None),
            ],
        )
        agent_calls = [c for c in self.fake.dispatch_log if c["workflow"] == "agent.yml"]
        self.assertEqual(agent_calls[0]["inputs"]["issue"], 46)
        self.assertEqual(agent_calls[0]["inputs"]["base_sha"], "a" * 40)
        self.assertEqual(agent_calls[0]["inputs"]["issue_repo"], CORE)
        self.assertEqual(agent_calls[0]["inputs"]["target_repo"], TARGET_REPO)
        self.assertEqual(agent_calls[1]["inputs"]["issue"], 47)
        for call in agent_calls:
            self.assertEqual(call["inputs"]["memory_mode"], call["inputs"].get("memory_mode"))
        # publish: dry-run, force_merge=false, тот же run_id что и agent
        publish_calls = [c for c in self.fake.dispatch_log if c["workflow"] == "publish.yml"]
        self.assertEqual([c["inputs"]["force_merge"] for c in publish_calls], ["false", "false"])
        self.assertEqual(publish_calls[0]["inputs"]["run_id"], str(agent_calls[0]["run_id"]))
        # переменные выставлены на время прогона и восстановлены после
        self.assertEqual(self.fake.variables[(CORE, "HARNESS_DRY_RUN")], "false")
        self.assertNotIn((WORK, "HERMES_DISABLED_ROUTES"), self.fake.variables)
        # во время прогона были выставлены правильные значения
        agent0 = self.fake.dispatch_log[1]
        self.assertEqual(agent0["variables"][(CORE, "HARNESS_DRY_RUN")], "true")
        pin = agent0["variables"][(WORK, "HERMES_DISABLED_ROUTES")]
        # Единственный маршрут цепочки и есть pin — отключать нечего.
        self.assertEqual(pin, "none")
        # слот-lease снят после обеих agent-фаз
        self.assertNotIn((CORE, slot_lease.SLOT_LEASE_VAR), self.fake.variables)
        # отчёт содержит метрики
        pair = report["pairs"][0]
        self.assertEqual(pair["status"], "done")
        self.assertEqual(pair["baseline"]["status"], "success")
        self.assertEqual(pair["retrieved"]["status"], "success")
        self.assertEqual(pair["baseline"]["lessons"], 2)
        self.assertEqual(pair["baseline"]["cost_usd"], 0.01)
        self.assertTrue(pair["baseline"]["pr"])
        self.assertEqual(pair["base_sha"], "a" * 40)

    def test_seed_pinned_to_both_legs(self):
        self.good_artifacts()
        cfg = make_config(self.tmp.name, PAIRS[:1], seed=42)
        report = run_batch(self.fake, cfg)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["seed"], 42)
        pair = report["pairs"][0]
        self.assertEqual(pair["seed"], 42)
        self.assertEqual(pair["baseline"]["seed"], 42)
        self.assertEqual(pair["retrieved"]["seed"], 42)

    def test_seed_zero_pair_overrides_batch_seed(self):
        self.good_artifacts()
        pairs = [{"pair": "pair11", "baseline": 46, "retrieved": 47, "seed": 0}]
        cfg = make_config(self.tmp.name, pairs, seed=42)
        report = run_batch(self.fake, cfg)
        self.assertEqual(report["seed"], 42)  # batch-default в мета отчёта
        pair = report["pairs"][0]
        self.assertEqual(pair["seed"], 0)
        self.assertEqual(pair["baseline"]["seed"], 0)
        self.assertEqual(pair["retrieved"]["seed"], 0)

    def test_without_seed_legs_record_seed_none(self):
        # Старое поведение: без пина seed=None во всех записях (не выдуман 0).
        self.good_artifacts()
        cfg = make_config(self.tmp.name, PAIRS[:1])
        report = run_batch(self.fake, cfg)
        self.assertIsNone(report["seed"])
        pair = report["pairs"][0]
        self.assertIsNone(pair["seed"])
        self.assertIsNone(pair["baseline"]["seed"])
        self.assertIsNone(pair["retrieved"]["seed"])

    def test_seed_from_artifact_meta_when_no_pin(self):
        meta = json.dumps({
            "status": "success", "seed": 9,
            "attempts": [{"kind": "route", "duration_s": 1.0}],
        })
        for run_id in (1002, 1004):
            self.fake.artifacts[run_id] = fake_artifact(meta)
        cfg = make_config(self.tmp.name, PAIRS[:1])
        report = run_batch(self.fake, cfg)
        pair = report["pairs"][0]
        self.assertEqual(pair["baseline"]["seed"], 9)
        self.assertEqual(pair["retrieved"]["seed"], 9)

    def _seed_report(self, entry):
        report_path = Path(self.tmp.name) / "ab_batch_report.json"
        report_path.write_text(json.dumps({
            "version": 1,
            "pairs": [entry],
        }), encoding="utf-8")

    def test_resume_with_new_seed_keeps_finished_leg_seed(self):
        self._seed_report({
            "pair": "pair11", "status": "pending", "seed": 42,
            "baseline": {"status": "success", "run_id": 555, "seed": 42},
            "retrieved": None,
        })
        self.good_artifacts()
        report = run_batch(self.fake, make_config(self.tmp.name, [PAIRS[0]], seed=43))
        pair11 = report["pairs"][0]
        self.assertEqual(pair11["status"], "done")
        self.assertEqual(pair11["seed"], 42)  # новый пин не перетёр старый
        self.assertEqual(pair11["baseline"]["seed"], 42)
        self.assertEqual(pair11["retrieved"]["seed"], 42)
        self.assertTrue(any("seed 43 не применён" in w for w in report.get("warnings", [])))

    def test_resume_without_seed_keeps_finished_leg_seed(self):
        self._seed_report({
            "pair": "pair11", "status": "pending", "seed": 42,
            "baseline": {"status": "success", "run_id": 555, "seed": 42},
            "retrieved": None,
        })
        self.good_artifacts()
        report = run_batch(self.fake, make_config(self.tmp.name, [PAIRS[0]]))
        pair11 = report["pairs"][0]
        self.assertEqual(pair11["seed"], 42)  # снятый пин не стирает историю
        self.assertEqual(pair11["retrieved"]["seed"], 42)
        self.assertTrue(any("не применён" in w for w in report.get("warnings", [])))

    def test_resume_with_new_seed_updates_when_no_leg_finished(self):
        self._seed_report({
            "pair": "pair11", "status": "pending", "seed": 42,
            "baseline": {"status": "failed", "run_id": 555, "seed": 42},
            "retrieved": None,
        })
        self.good_artifacts()
        report = run_batch(self.fake, make_config(self.tmp.name, [PAIRS[0]], seed=43))
        pair11 = report["pairs"][0]
        self.assertEqual(pair11["seed"], 43)
        self.assertEqual(pair11["baseline"]["seed"], 43)
        self.assertEqual(pair11["retrieved"]["seed"], 43)
        self.assertFalse(report.get("warnings"))

    def test_done_pair_seed_not_rewritten_on_resume(self):
        self._seed_report({
            "pair": "pair11", "status": "done", "seed": 42,
            "baseline": {"status": "success", "run_id": 555, "seed": 42},
            "retrieved": {"status": "success", "run_id": 556, "seed": 42},
        })
        report = run_batch(self.fake, make_config(self.tmp.name, [PAIRS[0]], seed=43))
        self.assertEqual(report["pairs"][0]["seed"], 42)
        self.assertFalse(report.get("warnings"))

    def test_variables_restored_on_dispatch_error(self):
        self.fake.variables[(CORE, "HARNESS_DRY_RUN")] = "false"
        self.fake.variables[(WORK, "HERMES_DISABLED_ROUTES")] = "kimi-k31-pro-nvidia"
        self.fake.fail_dispatch.add("agent.yml")
        cfg = make_config(self.tmp.name, PAIRS[:1])
        report = run_batch(self.fake, cfg)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(self.fake.variables[(CORE, "HARNESS_DRY_RUN")], "false")
        self.assertEqual(self.fake.variables[(WORK, "HERMES_DISABLED_ROUTES")], "kimi-k31-pro-nvidia")

    def test_variables_deleted_when_absent_before(self):
        cfg = make_config(self.tmp.name, PAIRS[:1])
        self.good_artifacts()
        run_batch(self.fake, cfg)
        self.assertNotIn((CORE, "HARNESS_DRY_RUN"), self.fake.variables)
        self.assertNotIn((WORK, "HERMES_DISABLED_ROUTES"), self.fake.variables)

    def test_preflight_failure_stops_before_any_agent(self):
        self.fake.fail_preflight = True
        cfg = make_config(self.tmp.name, PAIRS[:1])
        report = run_batch(self.fake, cfg)
        self.assertEqual(report["status"], "preflight_failed")
        self.assertFalse(any(c["workflow"] == "agent.yml" for c in self.fake.dispatch_log))
        # переменные не выставлялись
        self.assertEqual(self.fake.variables, {})

    def test_active_issue_blocks_batch_before_preflight_and_variables(self):
        self.fake.add_issue("обычная задача", "занимает единственный слот", ["harness:active"])
        self.fake.variables[(CORE, "HARNESS_DRY_RUN")] = "false"
        self.fake.variables[(WORK, "HERMES_DISABLED_ROUTES")] = "kimi-k31-pro-nvidia"
        cfg = make_config(self.tmp.name, PAIRS[:1], create_issues=True, skip_preflight=True)
        report = run_batch(self.fake, cfg)
        self.assertEqual(report["status"], "slot_busy")
        self.assertEqual(report["busy_issues"], [501])
        self.assertIn("переменные не изменены", report["error"])
        self.assertEqual(self.fake.dispatch_log, [])
        self.assertEqual(self.fake.issue_create_log, [])
        self.assertEqual(self.fake.variables[(CORE, "HARNESS_DRY_RUN")], "false")
        self.assertEqual(self.fake.variables[(WORK, "HERMES_DISABLED_ROUTES")], "kimi-k31-pro-nvidia")

    def test_closed_active_issue_still_blocks_batch(self):
        """Cleanup закрыл issue, но harness:active ещё держит слот."""
        issue = self.fake.add_issue(
            "закрытая активная задача",
            "active не должен освобождать слот до снятия label",
            ["harness:active"],
            state="closed",
        )
        cfg = make_config(self.tmp.name, PAIRS[:1], create_issues=True, skip_preflight=True)
        report = run_batch(self.fake, cfg)
        self.assertEqual(report["status"], "slot_busy")
        self.assertEqual(report["busy_issues"], [issue])
        self.assertEqual(self.fake.dispatch_log, [])
        self.assertEqual(self.fake.issue_create_log, [])

    def test_live_foreign_lease_blocks_batch_before_preflight(self):
        self.fake.variables[(CORE, slot_lease.ACTIVE_IDLE_MINUTES_VAR)] = "2"
        self.fake.variables[(CORE, slot_lease.SLOT_LEASE_VAR)] = json.dumps(
            {
                "holder": "dispatch:other",
                "issue": 72,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "ttl_seconds": 120,
            }
        )
        before = self.fake.variables[(CORE, slot_lease.SLOT_LEASE_VAR)]
        cfg = make_config(self.tmp.name, PAIRS[:1], skip_preflight=True)
        report = run_batch(self.fake, cfg)

        self.assertEqual(report["status"], "slot_busy")
        self.assertEqual(report["busy_issues"], [72])
        self.assertEqual(self.fake.dispatch_log, [])
        self.assertEqual(self.fake.variables[(CORE, slot_lease.SLOT_LEASE_VAR)], before)

    def test_expired_lease_restores_slot_for_batch(self):
        self.good_artifacts()
        self.fake.variables[(CORE, slot_lease.ACTIVE_IDLE_MINUTES_VAR)] = "2"
        self.fake.variables[(CORE, slot_lease.SLOT_LEASE_VAR)] = json.dumps(
            {
                "holder": "dead-owner",
                "issue": 72,
                "at": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(
                    timespec="seconds"
                ),
                "ttl_seconds": 60,
            }
        )
        cfg = make_config(self.tmp.name, PAIRS[:1])
        report = run_batch(self.fake, cfg)

        self.assertEqual(report["status"], "completed")
        self.assertNotIn((CORE, slot_lease.SLOT_LEASE_VAR), self.fake.variables)

    def test_lease_released_when_agent_fails(self):
        self.fake.agent_conclusions.append("failure")
        self.fake.artifacts[1002] = fake_artifact(make_meta(error="boom"))
        cfg = make_config(self.tmp.name, PAIRS[:1])
        report = run_batch(self.fake, cfg)

        self.assertEqual(report["status"], "failed")
        self.assertNotIn((CORE, slot_lease.SLOT_LEASE_VAR), self.fake.variables)
        self.assertNotIn(
            "harness:active",
            {label["name"] for label in self.fake.issues[46]["labels"]},
        )

    def test_slot_wait_starts_after_active_issue_clears(self):
        active = self.fake.add_issue("временная задача", "освободит слот", ["harness:active"])
        self.good_artifacts()
        calls = 0
        original = self.fake.list_issues

        def clearing_list(repo, **kwargs):
            nonlocal calls
            calls += 1
            if calls > 1:
                self.fake.issues[active]["labels"] = []
            return original(repo, **kwargs)

        self.fake.list_issues = clearing_list
        cfg = make_config(self.tmp.name, PAIRS[:1], slot_wait_seconds=60)
        report = run_batch(self.fake, cfg)
        self.assertEqual(report["status"], "completed")
        self.assertGreaterEqual(calls, 2)
        self.assertEqual(self.fake.dispatch_log[0]["workflow"], "check-models.yml")

    def test_agent_failure_stops_batch_and_pair_not_counted(self):
        self.fake.agent_conclusions.append("failure")  # baseline упадёт
        self.fake.artifacts[1002] = fake_artifact(make_meta(error="boom"))
        cfg = make_config(self.tmp.name, PAIRS)  # две пары
        report = run_batch(self.fake, cfg)
        self.assertEqual(report["status"], "failed")
        pair11 = next(p for p in report["pairs"] if p["pair"] == "pair11")
        self.assertEqual(pair11["status"], "failed")
        # retrieved не запускался, pair12 не трогали
        agent_issues = [c["inputs"]["issue"] for c in self.fake.dispatch_log if c["workflow"] == "agent.yml"]
        self.assertEqual(agent_issues, [46])
        self.assertNotIn("pair12", [p["pair"] for p in report["pairs"] if p.get("status") == "done"])

    def test_provider_429_stops_batch_with_clear_status(self):
        self.fake.agent_conclusions.append("failure")
        self.fake.artifacts[1002] = fake_artifact(make_meta(error="HTTP 429 too many requests from provider"))
        cfg = make_config(self.tmp.name, PAIRS)
        report = run_batch(self.fake, cfg)
        self.assertEqual(report["status"], "provider_error")
        pair11 = next(p for p in report["pairs"] if p["pair"] == "pair11")
        self.assertEqual(pair11["status"], "provider_error")
        agent_issues = [c["inputs"]["issue"] for c in self.fake.dispatch_log if c["workflow"] == "agent.yml"]
        self.assertEqual(agent_issues, [46])

    def test_idempotent_skip_done_pairs(self):
        report_path = Path(self.tmp.name) / "ab_batch_report.json"
        report_path.write_text(json.dumps({
            "version": 1,
            "pairs": [
                {"pair": "pair11", "status": "done",
                 "baseline": {"status": "success", "run_id": 555},
                 "retrieved": {"status": "success", "run_id": 556}},
            ],
        }), encoding="utf-8")
        self.good_artifacts()
        cfg = make_config(self.tmp.name, PAIRS)
        report = run_batch(self.fake, cfg)
        dispatched_issues = [c["inputs"].get("issue") for c in self.fake.dispatch_log if c["workflow"] == "agent.yml"]
        self.assertEqual(dispatched_issues, [70, 71])  # pair11 пропущена целиком
        self.assertEqual(report["status"], "completed")

    def test_idempotent_resume_half_done_pair(self):
        report_path = Path(self.tmp.name) / "ab_batch_report.json"
        report_path.write_text(json.dumps({
            "version": 1,
            "pairs": [
                {"pair": "pair11", "status": "pending",
                 "base_sha": "b" * 40,
                 "baseline": {"status": "success", "run_id": 555},
                 "retrieved": None},
            ],
        }), encoding="utf-8")
        self.good_artifacts()
        cfg = make_config(self.tmp.name, [PAIRS[0]])
        report = run_batch(self.fake, cfg)
        agent_calls = [c for c in self.fake.dispatch_log if c["workflow"] == "agent.yml"]
        self.assertEqual([c["inputs"]["issue"] for c in agent_calls], [47])
        pair11 = report["pairs"][0]
        self.assertEqual(pair11["status"], "done")
        self.assertEqual(pair11["base_sha"], "b" * 40)  # base_sha не пересчитывается
        self.assertEqual(pair11["baseline"]["run_id"], 555)  # не перезапускался

    def test_max_pairs_limits_work(self):
        self.good_artifacts()
        cfg = make_config(self.tmp.name, PAIRS, max_pairs=1)
        report = run_batch(self.fake, cfg)
        self.assertEqual(report["status"], "partial")
        agent_issues = [c["inputs"]["issue"] for c in self.fake.dispatch_log if c["workflow"] == "agent.yml"]
        self.assertEqual(agent_issues, [46, 47])

    def test_no_dry_run_sets_false(self):
        self.good_artifacts()
        cfg = make_config(self.tmp.name, PAIRS[:1], dry_run=False)
        run_batch(self.fake, cfg)
        agent0 = next(c for c in self.fake.dispatch_log if c["workflow"] == "agent.yml")
        self.assertEqual(agent0["variables"][(CORE, "HARNESS_DRY_RUN")], "false")

    def test_report_file_written(self):
        self.good_artifacts()
        cfg = make_config(self.tmp.name, PAIRS[:1])
        run_batch(self.fake, cfg)
        data = json.loads(Path(cfg["report"]).read_text(encoding="utf-8"))
        self.assertEqual(data["status"], "completed")
        self.assertEqual(data["target"], "fain")
        self.assertIn("finished_at", data)


class EnsurePairMarkerTest(unittest.TestCase):
    def test_marker_added_once(self):
        once = ab_batch.ensure_pair_marker("тело\n", "pair14")
        twice = ab_batch.ensure_pair_marker(once, "pair14")
        self.assertEqual(once, twice)
        self.assertEqual(once.count("<!-- ab-pair:pair14 -->"), 1)

    def test_has_pair_marker_ignores_other_pair(self):
        self.assertFalse(ab_batch.has_pair_marker("pair14", "<!-- ab-pair:pair15 -->"))
        self.assertTrue(ab_batch.has_pair_marker("pair14", "x\n<!--  ab-pair:pair14  -->"))


class NewPairsTest(unittest.TestCase):
    """--create-issues: создание/переиспользование issue для new_pairs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeGitHub()

    def good_artifacts(self):
        for run_id in (1002, 1004, 1006, 1008):
            self.fake.artifacts[run_id] = fake_artifact(make_meta())

    def config(self, *, create_issues=True, new_pairs=None, pairs=None, **overrides):
        return make_config(
            self.tmp.name,
            list(pairs or []),
            new_pairs=list(new_pairs if new_pairs is not None else [dict(NEW_PAIR)]),
            create_issues=create_issues,
            **overrides,
        )

    def agent_issues(self):
        return [
            call["inputs"]["issue"]
            for call in self.fake.dispatch_log
            if call["workflow"] == "agent.yml"
        ]

    def test_creates_pair_without_harness_task_and_runs_baseline_then_retrieved(self):
        self.good_artifacts()
        report = run_batch(self.fake, self.config())

        self.assertEqual(len(self.fake.issue_create_log), 2)
        created = sorted(self.fake.issues)
        self.assertEqual(len(created), 2)
        for call in self.fake.issue_create_log:
            labels = set(call["labels"])
            self.assertEqual(labels, {"harness:backlog", "harness:dry-run", "target:fain"})
            self.assertNotIn("harness:task", labels)
            self.assertEqual(call["body"].count("<!-- ab-pair:pair14 -->"), 1)
        # baseline создан первым и запущен первым, затем retrieved
        self.assertEqual(self.agent_issues(), [created[0], created[1]])
        agent_calls = [c for c in self.fake.dispatch_log if c["workflow"] == "agent.yml"]
        self.assertEqual([c["inputs"]["memory_mode"] for c in agent_calls], ["baseline", "retrieved"])
        self.assertEqual([c["inputs"]["target"] for c in agent_calls], ["fain", "fain"])
        mapping = report["new_pairs"]["pair14"]
        self.assertEqual((mapping["baseline"], mapping["retrieved"]), tuple(created))
        self.assertEqual(mapping["action"], "created")
        self.assertEqual(report["pairs"][0]["status"], "done")

    def test_reuses_existing_open_issues_by_marker(self):
        self.good_artifacts()
        first = self.fake.add_issue(
            "fain: поиск", NEW_PAIR_BODY + "\n<!-- ab-pair:pair14 -->\n",
            labels=["harness:backlog", "harness:dry-run", "target:fain"],
        )
        second = self.fake.add_issue(
            "fain: поиск", NEW_PAIR_BODY + "\n<!-- ab-pair:pair14 -->\n",
            labels=["harness:backlog", "harness:dry-run", "target:fain"],
        )
        report = run_batch(self.fake, self.config())

        self.assertEqual(self.fake.issue_create_log, [])
        self.assertEqual(self.agent_issues(), [first, second])
        self.assertEqual(report["new_pairs"]["pair14"]["action"], "reused")

    def test_reopens_archived_issue_and_repairs_labels(self):
        self.good_artifacts()
        first = self.fake.add_issue(
            "fain: поиск", NEW_PAIR_BODY + "\n<!-- ab-pair:pair14 -->\n",
            labels=["harness:backlog", "harness:task"], state="closed",
        )
        second = self.fake.add_issue(
            "fain: поиск", NEW_PAIR_BODY + "\n<!-- ab-pair:pair14 -->\n",
            labels=[], state="closed",
        )
        report = run_batch(self.fake, self.config())

        self.assertEqual(self.fake.issue_create_log, [])
        for number in (first, second):
            issue = self.fake.issues[number]
            self.assertEqual(issue["state"], "open")
            labels = {label["name"] for label in issue["labels"]}
            self.assertIn("harness:backlog", labels)
            self.assertIn("harness:dry-run", labels)
            self.assertIn("target:fain", labels)
            self.assertNotIn("harness:task", labels)
        self.assertIn((first, {"state": "open"}), self.fake.issue_patch_log)
        self.assertEqual(self.agent_issues(), [first, second])
        prepared = report["new_pairs"]["pair14"]["prepared"]
        self.assertIn("reopened", prepared)
        self.assertIn("unqueued", prepared)

    def test_repeated_create_issues_does_not_duplicate(self):
        self.good_artifacts()
        first_report = run_batch(self.fake, self.config())
        self.assertEqual(len(self.fake.issues), 2)
        created = sorted(self.fake.issues)

        second_report = run_batch(self.fake, self.config())
        self.assertEqual(len(self.fake.issues), 2)
        self.assertEqual(len(self.fake.issue_create_log), 2)
        self.assertEqual(
            (second_report["new_pairs"]["pair14"]["baseline"],
             second_report["new_pairs"]["pair14"]["retrieved"]),
            tuple(created),
        )
        # второй запуск не диспатчил уже done-пару
        self.assertEqual(self.agent_issues(), created)
        self.assertEqual(first_report["status"], "completed")
        self.assertEqual(second_report["status"], "completed")

    def test_partial_pair_creates_only_missing_issue(self):
        self.good_artifacts()
        existing = self.fake.add_issue(
            "fain: поиск", NEW_PAIR_BODY + "\n<!-- ab-pair:pair14 -->\n",
            labels=["harness:backlog", "harness:dry-run", "target:fain"],
        )
        report = run_batch(self.fake, self.config())

        self.assertEqual(len(self.fake.issue_create_log), 1)
        numbers = sorted(self.fake.issues)
        self.assertEqual(report["new_pairs"]["pair14"]["baseline"], existing)
        self.assertEqual(self.agent_issues(), numbers)
        self.assertEqual(report["new_pairs"]["pair14"]["action"], "reused+created")

    def test_resumes_from_report_mapping_without_flag(self):
        report_path = Path(self.tmp.name) / "ab_batch_report.json"
        report_path.write_text(json.dumps({
            "version": 1,
            "new_pairs": {"pair14": {"pair": "pair14", "target": "fain",
                                     "baseline": 501, "retrieved": 502}},
            "pairs": [{"pair": "pair14", "status": "pending",
                       "baseline": {"status": "success", "run_id": 555},
                       "retrieved": None}],
        }), encoding="utf-8")
        self.good_artifacts()
        report = run_batch(self.fake, self.config(create_issues=False))
        self.assertEqual(self.fake.issue_create_log, [])
        self.assertEqual(self.agent_issues(), [502])
        self.assertEqual(report["pairs"][0]["status"], "done")

    def test_arm_features_template_reach_dispatch_and_resume_without_flag(self):
        """arm_features шаблона доходят до dispatch, а повтор без флага не падает.

        ensure_pair() обязан вернуть pair с arm_features: иначе первый прогон
        молча идёт на дефолтных фичах, а повтор без --create-issues ловит
        feature_mismatch между сохранённым и шаблонным набором.
        """
        self.good_artifacts()
        spec = dict(NEW_PAIR, arm_features={
            "baseline": [], "retrieved": ["memory_full", "en_prompt"],
        })
        report = run_batch(self.fake, self.config(new_pairs=[spec]))

        agent_calls = [c for c in self.fake.dispatch_log if c["workflow"] == "agent.yml"]
        self.assertEqual([c["inputs"]["memory_mode"] for c in agent_calls],
                         ["baseline", "full"])
        self.assertNotIn("en_prompt_ru_response", agent_calls[0]["inputs"])
        self.assertEqual(agent_calls[1]["inputs"]["en_prompt_ru_response"], "on")
        expected = {"baseline": [], "retrieved": ["memory_full", "en_prompt"]}
        self.assertEqual(report["new_pairs"]["pair14"]["features"], expected)
        self.assertEqual(report["pairs"][0]["features"], expected)

        second = run_batch(self.fake, self.config(create_issues=False, new_pairs=[spec]))
        self.assertEqual(second["status"], "completed")
        self.assertEqual(second["pairs"][0]["status"], "done")
        self.assertEqual(
            len([c for c in self.fake.dispatch_log if c["workflow"] == "agent.yml"]), 2
        )

    def test_create_issues_resume_keeps_stored_features_and_seed(self):
        """Резюме с --create-issues не перетирает сохранённый набор дефолтом."""
        stored = {"baseline": [], "retrieved": ["memory_full"]}
        first = self.fake.add_issue(
            "fain: поиск", NEW_PAIR_BODY + "\n<!-- ab-pair:pair14 -->\n",
            labels=["harness:backlog", "harness:dry-run", "target:fain"],
        )
        second = self.fake.add_issue(
            "fain: поиск", NEW_PAIR_BODY + "\n<!-- ab-pair:pair14 -->\n",
            labels=["harness:backlog", "harness:dry-run", "target:fain"],
        )
        (Path(self.tmp.name) / "ab_batch_report.json").write_text(json.dumps({
            "version": 1,
            "new_pairs": {"pair14": {
                "pair": "pair14", "target": "fain", "baseline": first,
                "retrieved": second, "seed": 7, "features": stored,
            }},
            "pairs": [{
                "pair": "pair14", "status": "pending", "seed": 7,
                "features": stored,
                "features_fingerprint": ab_batch.features_fingerprint(stored),
                "baseline": None, "retrieved": None,
            }],
        }), encoding="utf-8")
        self.good_artifacts()
        report = run_batch(self.fake, self.config(new_pairs=[dict(NEW_PAIR)]))

        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["pairs"][0]["seed"], 7)
        self.assertEqual(report["pairs"][0]["features"], stored)
        calls = [c for c in self.fake.dispatch_log if c["workflow"] == "agent.yml"]
        self.assertEqual([c["inputs"]["memory_mode"] for c in calls],
                         ["baseline", "full"])

    def test_without_flag_creates_nothing(self):
        self.good_artifacts()
        report = run_batch(self.fake, self.config(create_issues=False))

        self.assertEqual(self.fake.issue_create_log, [])
        self.assertEqual(self.fake.issues, {})
        self.assertEqual(self.agent_issues(), [])
        workflows = [call["workflow"] for call in self.fake.dispatch_log]
        self.assertEqual(workflows, ["check-models.yml"])
        self.assertEqual(report["status"], "completed")

    def test_max_new_pairs_limits_created_pairs(self):
        self.good_artifacts()
        new_pairs = [
            dict(NEW_PAIR, pair="pair14"),
            dict(NEW_PAIR, pair="pair15"),
            dict(NEW_PAIR, pair="pair16"),
        ]
        cfg = self.config(new_pairs=new_pairs, max_new_pairs=2)
        report = run_batch(self.fake, cfg)

        # не более 2 пар → 4 issue создано (по 2 на пару), третья не трогается
        self.assertEqual(len(self.fake.issue_create_log), 4)
        self.assertEqual(set(report["new_pairs"]), {"pair14", "pair15"})
        self.assertNotIn("pair16", report["new_pairs"])
        created_numbers = {n for n in self.fake.issues}
        self.assertEqual(set(self.agent_issues()), created_numbers)
        self.assertEqual(report["status"], "completed")

    def test_without_max_new_pairs_creates_all(self):
        self.good_artifacts()
        new_pairs = [
            dict(NEW_PAIR, pair="pair14"),
            dict(NEW_PAIR, pair="pair15"),
        ]
        cfg = self.config(new_pairs=new_pairs)  # без лимита — прежнее поведение
        report = run_batch(self.fake, cfg)

        self.assertEqual(len(self.fake.issue_create_log), 4)
        self.assertEqual(set(report["new_pairs"]), {"pair14", "pair15"})
        self.assertEqual(report["status"], "completed")

    def test_create_issues_only_skips_busy_slot(self):
        # --create-issues --max-pairs 0 только создаёт issue: занят слот не
        # должен блокировать (slot_busy неApply), агентов не запускает.
        self.fake.add_issue("обычная задача", "занимает слот", ["harness:active"])
        self.fake.variables[(CORE, "HARNESS_DRY_RUN")] = "false"
        report = run_batch(self.fake, self.config(max_pairs=0, skip_preflight=True))

        # max_pairs=0 → пар не было, статус partial (лимит), но не slot_busy
        self.assertNotEqual(report["status"], "slot_busy")
        self.assertNotIn("slot_busy", report.get("error") or "")
        self.assertEqual(len(self.fake.issue_create_log), 2)
        self.assertEqual(self.agent_issues(), [])
        # переменные восстановлены (агентов не было, но save/restore отработал)
        self.assertEqual(self.fake.variables[(CORE, "HARNESS_DRY_RUN")], "false")

    def test_create_issues_with_pairs_still_slot_busy(self):
        # create_issues + max_pairs>0: пары пойдут в прогон, слот проверяется
        # по-прежнему — занятый слот даёт slot_busy, issue не создаются.
        self.fake.add_issue("обычная задача", "занимает слот", ["harness:active"])
        report = run_batch(self.fake, self.config(max_pairs=1, skip_preflight=True))

        self.assertEqual(report["status"], "slot_busy")
        self.assertEqual(self.fake.issue_create_log, [])
        self.assertEqual(self.agent_issues(), [])

    def test_explicit_numbers_skip_github_lookup(self):
        self.good_artifacts()
        cfg = make_config(self.tmp.name, [], new_pairs=[], create_issues=False)
        # build_config складывает пронумерованные new_pairs в pairs — эмулируем
        cfg["pairs"] = [{"pair": "pair14", "baseline": 46, "retrieved": 47, "target": "fain"}]
        report = run_batch(self.fake, cfg)
        self.assertEqual(self.fake.issue_create_log, [])
        self.assertEqual(self.agent_issues(), [46, 47])
        self.assertEqual(report["pairs"][0]["pair"], "pair14")


class BuildConfigNewPairsTest(unittest.TestCase):
    def test_manifest_folds_numbered_and_keeps_pending(self):
        from argparse import Namespace

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.yml"
            path.write_text(
                "target: fain\n"
                "model_route: nemotron-super-vl-nvidia\n"
                "issue_repo: o/fah-core\n"
                "pairs:\n"
                "  - {pair: pair11, baseline: 46, retrieved: 47}\n"
                "new_pairs:\n"
                "  - pair: pair14\n"
                "    title: t14\n"
                "    body: b14\n"
                "  - {pair: pair15, title: t15, body: b15, baseline: 80, retrieved: 81}\n",
                encoding="utf-8",
            )
            args = Namespace(
                pairs=None, pairs_file=str(path), create_issues=True,
                target=None, model_route=None, issue_repo=None, work_repo=None,
                routes=None, dry_run=True, max_pairs=None, max_new_pairs=None,
                report=str(Path(tmp) / "r.json"), poll_interval=0,
                run_timeout=60, publish_timeout=60, preflight_timeout=60,
                skip_preflight=False,
            )
            cfg = ab_batch.build_config(args)
        self.assertTrue(cfg["create_issues"])
        self.assertEqual([p["pair"] for p in cfg["pairs"]], ["pair11", "pair15"])
        self.assertEqual([s["pair"] for s in cfg["new_pairs"]], ["pair14"])
        self.assertIsNone(cfg["seed"])  # Namespace без seed — прежний default

    def test_seed_precedence_cli_over_manifest_pair_over_batch(self):
        from argparse import Namespace

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.yml"
            path.write_text(
                "target: fain\n"
                "model_route: nemotron-super-vl-nvidia\n"
                "issue_repo: o/fah-core\n"
                "seed: 42\n"
                "pairs:\n"
                "  - {pair: pair11, baseline: 46, retrieved: 47}\n"
                "  - {pair: pair12, baseline: 70, retrieved: 71, seed: 7}\n",
                encoding="utf-8",
            )

            def build(cli_seed):
                args = Namespace(
                    pairs=None, pairs_file=str(path), create_issues=False,
                    target=None, model_route=None, issue_repo=None, work_repo=None,
                    routes=None, dry_run=True, max_pairs=None, max_new_pairs=None,
                    report=str(Path(tmp) / "r.json"), poll_interval=0,
                    run_timeout=60, publish_timeout=60, preflight_timeout=60,
                    skip_preflight=False, seed=cli_seed,
                )
                return ab_batch.build_config(args)

            cfg = build(None)
            self.assertEqual(cfg["seed"], 42)  # манифест
            self.assertEqual(ab_batch.pair_seed(cfg["pairs"][0], cfg["seed"]), 42)
            self.assertEqual(ab_batch.pair_seed(cfg["pairs"][1], cfg["seed"]), 7)
            cfg_cli = build(0)
            self.assertEqual(cfg_cli["seed"], 0)  # CLI важнее, 0 не absent


class SlotWaitGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeGitHub()

    def test_slot_wait_warning_threshold(self):
        self.assertIsNone(ab_batch.slot_wait_warning(0))
        self.assertIsNone(ab_batch.slot_wait_warning(2700))
        warning = ab_batch.slot_wait_warning(2701)
        self.assertIsNotNone(warning)
        self.assertIn("45", warning)
        self.assertIn("TTL", warning)

    def test_slot_wait_over_45_minutes_warns_in_report(self):
        for run_id in (1002, 1004):
            self.fake.artifacts[run_id] = fake_artifact(make_meta())
        cfg = make_config(self.tmp.name, PAIRS[:1], slot_wait_seconds=3000)
        report = run_batch(self.fake, cfg)
        self.assertEqual(report["status"], "completed")
        warnings = report.get("warnings") or []
        self.assertTrue(any("45" in w and "slot_wait_seconds" in w for w in warnings))

    def test_slot_wait_at_threshold_has_no_warning(self):
        for run_id in (1002, 1004):
            self.fake.artifacts[run_id] = fake_artifact(make_meta())
        cfg = make_config(self.tmp.name, PAIRS[:1], slot_wait_seconds=2700)
        report = run_batch(self.fake, cfg)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report.get("warnings"), None)


class TokenExpiry401Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeGitHub()

    def test_401_during_poll_sets_clear_token_expired_error(self):
        self.fake.fail_get_run_401 = True
        cfg = make_config(self.tmp.name, PAIRS[:1], skip_preflight=True)
        report = run_batch(self.fake, cfg)
        self.assertEqual(report["status"], "failed")
        self.assertIn("GitHub token expired (TTL 1h)", report["error"])
        self.assertIn("слот-ожидания", report["error"])

    def test_401_during_preflight_does_not_mask_as_success(self):
        self.fake.fail_get_run_401 = True
        cfg = make_config(self.tmp.name, PAIRS[:1])
        report = run_batch(self.fake, cfg)
        self.assertEqual(report["status"], "preflight_failed")

    def test_restore_401_retries_with_fresh_token_from_env(self):
        self.fake.variables[(CORE, "HARNESS_DRY_RUN")] = "false"
        cfg = make_config(self.tmp.name, PAIRS[:1])
        batch = ab_batch.Batch(self.fake, cfg)
        batch._saved_vars = [(CORE, "HARNESS_DRY_RUN", "false")]
        self.fake.fail_set_variable_401 = True

        class FreshGitHub:
            def __init__(self):
                self.token = "fresh-token"
                self.calls = []

            def set_variable(self, repo, name, value):
                self.calls.append(("set", repo, name, value))

            def delete_variable(self, repo, name):
                self.calls.append(("delete", repo, name))

        fresh = FreshGitHub()
        with mock.patch.object(ab_batch, "GitHub", lambda: fresh):
            batch.restore_variables()
        self.assertEqual(fresh.calls, [("set", CORE, "HARNESS_DRY_RUN", "false")])
        self.assertNotIn("warnings", batch.report)
        self.assertEqual(batch._saved_vars, [])

    def test_restore_401_fresh_token_also_fails_records_warning(self):
        cfg = make_config(self.tmp.name, PAIRS[:1])
        batch = ab_batch.Batch(self.fake, cfg)
        batch._saved_vars = [(CORE, "HARNESS_DRY_RUN", "false")]
        self.fake.fail_set_variable_401 = True

        class FailingFreshGitHub:
            token = "fresh-token"

            def set_variable(self, repo, name, value):
                raise GitHubError(401, "Bad credentials", "https://api.github.com/x")

            def delete_variable(self, repo, name):
                raise GitHubError(401, "Bad credentials", "https://api.github.com/x")

        with mock.patch.object(ab_batch, "GitHub", lambda: FailingFreshGitHub()):
            batch.restore_variables()  # не бросает — restore не должен маскировать исходную ошибку
        warnings = batch.report.get("warnings") or []
        self.assertTrue(any("GitHub token expired (TTL 1h)" in w for w in warnings))


class WaitOnlyModeTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeGitHub()

    def _run_wait_only(self, *argv):
        with mock.patch.object(ab_batch, "GitHub", lambda: self.fake), \
                mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": CORE, "GH_TOKEN": "x"}, clear=False):
            return ab_batch.main(["--wait-only", *argv])

    def test_wait_only_returns_0_when_slot_free(self):
        rc = self._run_wait_only("--slot-wait-seconds", "0")
        self.assertEqual(rc, 0)

    def test_wait_only_returns_3_when_slot_busy(self):
        self.fake.add_issue("обычная задача", "занимает слот", ["harness:active"])
        rc = self._run_wait_only("--slot-wait-seconds", "0")
        self.assertEqual(rc, 3)

    def test_wait_only_requires_repo(self):
        with mock.patch.object(ab_batch, "GitHub", lambda: self.fake), \
                mock.patch.dict(os.environ, {}, clear=True):
            rc = ab_batch.main(["--wait-only", "--slot-wait-seconds", "0"])
        self.assertEqual(rc, 2)

    def test_wait_only_uses_app_token_for_lease(self):
        refreshing = mock.Mock()
        refreshing.refresh.return_value = True
        refreshing.list_issues.return_value = []
        with mock.patch.object(ab_batch, "GitHub", lambda: self.fake), \
                mock.patch.object(ab_batch, "AppTokenSource") as source_cls, \
                mock.patch.object(ab_batch, "RefreshingGitHub", return_value=refreshing) as refresh_cls, \
                mock.patch.dict(os.environ, {
                    "GITHUB_REPOSITORY": CORE,
                    "GH_TOKEN": "x",
                    "APP_ID": "app",
                    "APP_PRIVATE_KEY": "key",
                }, clear=False):
            rc = ab_batch.main(["--wait-only", "--slot-wait-seconds", "0"])
        self.assertEqual(rc, 0)
        source_cls.assert_called_once_with("app", "key", [CORE])
        refresh_cls.assert_called_once()
        refreshing.refresh.assert_called_once_with("wait-for-slot App token")

    def test_wait_only_app_token_failure_is_not_slot_free(self):
        refreshing = mock.Mock()
        refreshing.refresh.return_value = False
        with mock.patch.object(ab_batch, "GitHub", lambda: self.fake), \
                mock.patch.object(ab_batch, "AppTokenSource"), \
                mock.patch.object(ab_batch, "RefreshingGitHub", return_value=refreshing), \
                mock.patch.object(ab_batch, "wait_for_free_slot") as wait_mock, \
                mock.patch.dict(os.environ, {
                    "GITHUB_REPOSITORY": CORE,
                    "GH_TOKEN": "x",
                    "APP_ID": "app",
                    "APP_PRIVATE_KEY": "key",
                }, clear=False):
            rc = ab_batch.main(["--wait-only", "--slot-wait-seconds", "0"])
        self.assertEqual(rc, 2)
        wait_mock.assert_not_called()


class RunModeActiveSlotTest(unittest.TestCase):
    """A/B-агент должен маркировать harness:active на agent-фазу (1 ключ = 1 слот)."""

    def test_retrieved_agent_marks_and_releases_active_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeGitHub()
            cfg = make_config(tmp, pairs=[])
            batch = ab_batch.Batch(api, cfg)
            batch.dispatch_and_wait = lambda *a, **k: {
                "id": 1,
                "conclusion": "success",
                "created_at": "2026-12-12T10:00:00Z",
                "updated_at": "2026-12-12T10:10:00Z",
            }
            batch.collect_metrics = lambda run_id: {
                "attempts": 1,
                "wall_s": 100.0,
                "cost_usd": 0.01,
                "lessons": 2,
            }
            pair = {"pair": "pairX", "baseline": 1, "retrieved": 2, "target": "fain"}
            entry = {}
            batch.run_mode(pair, "retrieved", 2, "abc123def456", entry)
            self.assertIn(("add", 2, ["harness:active"]), api.label_calls)
            self.assertIn(("remove", 2, ["harness:active"]), api.label_calls)
            self.assertEqual(entry["retrieved"]["conclusion"], "success")


class CollectMetricsJsonLimitsTest(unittest.TestCase):
    """Битый артефакт (int-лимит/рекурсия/bytes) не роняет сбор метрик."""

    def test_collect_metrics_survives_int_digit_limit_in_meta(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeGitHub()
            api.artifacts[560] = {"meta.json": '{"n": ' + "1" * 5000 + "}"}
            batch = ab_batch.Batch(api, make_config(tmp, pairs=[]))
            metrics = batch.collect_metrics(560)
            self.assertEqual(metrics["error"], "artifact: meta.json не парсится")
            self.assertIsNone(metrics["attempts"])

    def test_collect_metrics_survives_deep_nesting_in_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeGitHub()
            api.artifacts[561] = {"memory.json": "[" * 200000 + "]" * 200000}
            batch = ab_batch.Batch(api, make_config(tmp, pairs=[]))
            metrics = batch.collect_metrics(561)
            self.assertIsNone(metrics["lessons"])

    def test_collect_metrics_survives_broken_utf8_in_meta(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeGitHub()
            api.artifacts[562] = {"meta.json": b'{"status": "\xff"}'}
            batch = ab_batch.Batch(api, make_config(tmp, pairs=[]))
            metrics = batch.collect_metrics(562)
            self.assertEqual(metrics["error"], "artifact: meta.json не парсится")

    def _collect_artifact(self, artifact=None, *, layout=None):
        """Метрики для артефакта: обычного (artifact) или специального (layout)."""
        with tempfile.TemporaryDirectory() as tmp:
            if layout is not None:
                api = LayoutArtifactGitHub(layout)
            else:
                api = FakeGitHub()
                api.artifacts[563] = artifact or {}
            batch = ab_batch.Batch(api, make_config(tmp, pairs=[]))
            return batch.collect_metrics(563)

    def test_collect_metrics_survives_non_object_meta(self):
        # Top-level не объект: не .get по числу/строке/массиву и не падение.
        for payload in ("null", "5", '"str"', "[1, 2]"):
            with self.subTest(payload=payload):
                metrics = self._collect_artifact({"meta.json": payload})
                self.assertEqual(metrics["error"], "artifact: meta.json не объект")
                self.assertIsNone(metrics["attempts"])
                self.assertIsNone(metrics["wall_s"])

    def test_collect_metrics_survives_non_object_memory(self):
        for payload in ("null", "5", '"str"', "[1]"):
            with self.subTest(payload=payload):
                metrics = self._collect_artifact(
                    {"meta.json": make_meta(), "memory.json": payload}
                )
                self.assertEqual(metrics["error"], "artifact: memory.json не объект")
                self.assertIsNone(metrics["lessons"])

    def test_collect_metrics_survives_deep_array_meta(self):
        metrics = self._collect_artifact({"meta.json": "[" * 1000 + "]" * 1000})
        self.assertEqual(metrics["error"], "artifact: meta.json не объект")
        self.assertIsNone(metrics["attempts"])

    def test_collect_metrics_survives_garbage_attempts(self):
        cases = (("nope", None), ({"kind": "route"}, None), ([1, 2], 0))
        for attempts, expected in cases:
            with self.subTest(attempts=attempts):
                metrics = self._collect_artifact(
                    {"meta.json": json.dumps({"attempts": attempts})}
                )
                self.assertEqual(metrics["attempts"], expected)
                self.assertIsNone(metrics["wall_s"])

    def test_collect_metrics_counts_only_dict_attempts(self):
        meta = {"attempts": [
            1,
            {"kind": "route", "duration_s": 10},
            {"kind": "preflight", "duration_s": 1},
            "x",
        ]}
        metrics = self._collect_artifact({"meta.json": json.dumps(meta)})
        self.assertEqual(metrics["attempts"], 1)
        self.assertEqual(metrics["wall_s"], 10.0)

    def test_collect_metrics_survives_garbage_duration(self):
        meta = {"attempts": [{"kind": "route", "duration_s": "abc"}]}
        metrics = self._collect_artifact({"meta.json": json.dumps(meta)})
        self.assertEqual(metrics["attempts"], 1)
        self.assertIsNone(metrics["wall_s"])

    def test_collect_metrics_survives_garbage_lesson_ids(self):
        metrics = self._collect_artifact(
            {"meta.json": make_meta(), "memory.json": json.dumps({"lesson_ids": 5})}
        )
        self.assertIsNone(metrics["lessons"])

    def test_collect_metrics_survives_meta_directory(self):
        metrics = self._collect_artifact(layout={"meta.json": "dir"})
        self.assertTrue(metrics["error"].startswith("artifact: meta.json:"))
        self.assertIsNone(metrics["attempts"])

    def test_collect_metrics_survives_memory_directory(self):
        metrics = self._collect_artifact(
            layout={"meta.json": make_meta(), "memory.json": "dir"}
        )
        self.assertIsNone(metrics["lessons"])
        # OSError не глушится: явная ошибка артефакта, как у meta.json.
        self.assertTrue(metrics["error"].startswith("artifact: memory.json:"))

    def test_collect_metrics_bounds_deep_meta_error(self):
        # Глубокий (но парсибельный) error-объект: текст ошибки усечён,
        # сбор метрик не падает и не раздувает отчёт.
        deep = "0"
        for _ in range(400):
            deep = '{"a": ' + deep + "}"
        metrics = self._collect_artifact({"meta.json": '{"error": ' + deep + "}"})
        self.assertIsInstance(metrics["error"], str)
        self.assertEqual(len(metrics["error"]), ab_batch.REPORT_TEXT_MAX)

    def test_safe_text_survives_unrepresentable_values(self):
        # str() на огромном int (ValueError) и глубокой структуре
        # (RecursionError) не уходит наружу; результат всегда усечён.
        huge = 10 ** 5000  # без str-конвертации: лимит 4300 цифр не срабатывает
        deep: list = []
        node = deep
        for _ in range(50000):
            child: list = []
            node.append(child)
            node = child
        for value in (huge, deep, "x" * 5000, True, None):
            with self.subTest(kind=type(value).__name__):
                text = ab_batch.safe_text(value)
                self.assertIsInstance(text, str)
                self.assertLessEqual(len(text), ab_batch.REPORT_TEXT_MAX)

    def test_collect_metrics_survives_huge_duration_int(self):
        # int из 309/400 цифр не влезает в float: OverflowError не должен
        # уходить наружу, duration считается unknown.
        for digits in (309, 400):
            with self.subTest(digits=digits):
                metrics = self._collect_artifact(
                    {"meta.json": json.dumps({"attempts": [
                        {"kind": "route", "duration_s": int("9" * digits)},
                    ]})}
                )
                self.assertEqual(metrics["attempts"], 1)
                self.assertIsNone(metrics["wall_s"])

    def test_collect_metrics_ignores_bool_duration(self):
        # bool — не время: True/False не должны давать 1.0/0.0 s в wall_s.
        for duration in (True, False):
            with self.subTest(duration=duration):
                metrics = self._collect_artifact(
                    {"meta.json": json.dumps({"attempts": [
                        {"kind": "route", "duration_s": duration},
                    ]})}
                )
                self.assertEqual(metrics["attempts"], 1)
                self.assertIsNone(metrics["wall_s"])

    def test_collect_metrics_ignores_non_finite_or_negative_duration(self):
        # NaN/Infinity из json.loads и отрицательное время не пишем в wall_s.
        for duration in (float("nan"), float("inf"), float("-inf"), -1):
            with self.subTest(duration=duration):
                metrics = self._collect_artifact(
                    {"meta.json": json.dumps({"attempts": [
                        {"kind": "route", "duration_s": duration},
                    ]})}
                )
                self.assertIsNone(metrics["wall_s"])

    def test_collect_metrics_survives_huge_cost_int(self):
        # usage_file_has_cost: float() на int из 400 цифр → OverflowError,
        # стоимость считается unknown, сбор метрик не падает.
        metrics = self._collect_artifact(
            {
                "meta.json": make_meta(),
                "usage.json": json.dumps({"estimated_cost_usd": int("9" * 400)}),
            }
        )
        self.assertEqual(metrics["cost_usd"], ab_batch.COST_UNKNOWN)

    def test_collect_metrics_cost_sum_overflow_is_unknown(self):
        # Две конечные цены 1e308: сумма переполняется в inf, но в cost_usd
        # попадает unknown, а не inf.
        metrics = self._collect_artifact(
            {
                "meta.json": make_meta(),
                "usage-a.json": json.dumps({"estimated_cost_usd": 1e308}),
                "usage-b.json": json.dumps({"estimated_cost_usd": 1e308}),
            }
        )
        self.assertEqual(metrics["cost_usd"], ab_batch.COST_UNKNOWN)

    def test_collect_metrics_keeps_single_huge_cost(self):
        # Одиночная конечная 1e308 остаётся известной стоимостью.
        metrics = self._collect_artifact(
            {
                "meta.json": make_meta(),
                "usage.json": json.dumps({"estimated_cost_usd": 1e308}),
            }
        )
        self.assertEqual(metrics["cost_usd"], 1e308)

    def test_collect_metrics_non_finite_cost_is_unknown(self):
        # NaN/Infinity из json.loads: цена не known.
        for token in ("Infinity", "-Infinity", "NaN"):
            with self.subTest(token=token):
                metrics = self._collect_artifact(
                    {
                        "meta.json": make_meta(),
                        "usage.json": '{"estimated_cost_usd": ' + token + "}",
                    }
                )
                self.assertEqual(metrics["cost_usd"], ab_batch.COST_UNKNOWN)

    def test_collect_metrics_negative_cost_is_unknown(self):
        # Отрицательная цена из usage-JSON не проходит как known: cost_usd
        # никогда не -1.
        metrics = self._collect_artifact(
            {
                "meta.json": make_meta(),
                "usage.json": json.dumps({"estimated_cost_usd": -1}),
            }
        )
        self.assertEqual(metrics["cost_usd"], ab_batch.COST_UNKNOWN)

    def test_collect_metrics_drops_duration_sum_overflow(self):
        # Каждое значение finite, но сумма переполняется в inf.
        metrics = self._collect_artifact(
            {"meta.json": json.dumps({"attempts": [
                {"kind": "route", "duration_s": 1e308},
                {"kind": "route", "duration_s": 1e308},
            ]})}
        )
        self.assertIsNone(metrics["wall_s"])

    def test_collect_metrics_keeps_valid_duration_among_garbage(self):
        metrics = self._collect_artifact(
            {"meta.json": json.dumps({"attempts": [
                {"kind": "route", "duration_s": int("9" * 400)},
                {"kind": "route", "duration_s": -5},
                {"kind": "route", "duration_s": 2.5},
            ]})}
        )
        self.assertEqual(metrics["wall_s"], 2.5)

    @unittest.skipIf(os.geteuid() == 0, "root читает файл без прав")
    def test_collect_metrics_survives_unreadable_meta(self):
        metrics = self._collect_artifact(layout={"meta.json": "unreadable"})
        self.assertTrue(metrics["error"].startswith("artifact: meta.json:"))
        self.assertIsNone(metrics["attempts"])

    @unittest.skipIf(os.geteuid() == 0, "root читает файл без прав")
    def test_collect_metrics_survives_unreadable_memory(self):
        metrics = self._collect_artifact(
            layout={"meta.json": make_meta(), "memory.json": "unreadable"}
        )
        self.assertIsNone(metrics["lessons"])
        self.assertTrue(metrics["error"].startswith("artifact: memory.json:"))


class UsageFileHasCostTest(unittest.TestCase):
    """usage_file_has_cost: мусорные usage-файлы → False без падения."""

    def _write(self, tmp, payload):
        path = Path(tmp) / "usage.json"
        if isinstance(payload, bytes):
            path.write_bytes(payload)
        else:
            path.write_text(payload, encoding="utf-8")
        return str(path)

    def test_huge_int_is_not_cost(self):
        # int из 5000 цифр: json.loads → ValueError (лимит цифр) или
        # float() → OverflowError; оба пути дают False, не падение.
        with tempfile.TemporaryDirectory() as tmp:
            name = self._write(tmp, '{"estimated_cost_usd": ' + "9" * 5000 + "}")
            self.assertFalse(ab_batch.usage_file_has_cost(name))

    def test_deep_nesting_is_not_cost(self):
        # Вложенность 200k: json.loads → RecursionError, не наружу.
        with tempfile.TemporaryDirectory() as tmp:
            name = self._write(tmp, "[" * 200_000 + "]" * 200_000)
            self.assertFalse(ab_batch.usage_file_has_cost(name))

    def test_broken_utf8_is_not_cost(self):
        # Битый UTF-8: read_text → UnicodeDecodeError (ValueError), не наружу.
        with tempfile.TemporaryDirectory() as tmp:
            name = self._write(tmp, b'{"estimated_cost_usd": 1.0}\xff')
            self.assertFalse(ab_batch.usage_file_has_cost(name))

    def test_negative_is_not_cost(self):
        # Отрицательная цена не стоимость: aggregate даёт для неё None.
        with tempfile.TemporaryDirectory() as tmp:
            name = self._write(tmp, '{"estimated_cost_usd": -1}')
            self.assertFalse(ab_batch.usage_file_has_cost(name))

    def test_negative_first_field_falls_back_to_second(self):
        # Как и мусор, отрицательная цена не подменяет второе поле.
        with tempfile.TemporaryDirectory() as tmp:
            name = self._write(
                tmp, '{"estimated_cost": -1, "estimated_cost_usd": 0.75}'
            )
            self.assertTrue(ab_batch.usage_file_has_cost(name))


class UsageCostUsdTests(unittest.TestCase):
    """usage_cost_usd: нефинитный итог не пропускается как стоимость."""

    def _report(self, tmp, total, rows_cost=1.0):
        path = Path(tmp) / "usage.json"
        path.write_text(json.dumps({"estimated_cost_usd": rows_cost}), encoding="utf-8")
        return {
            "rows": [{"file": str(path), "estimated_cost_usd": rows_cost}],
            "totals": {"estimated_cost_usd": total, "cost_unknown_count": 0},
        }

    def test_non_finite_total_is_unknown(self):
        # Старый/чужой отчёт с inf или NaN в totals: не пропускаем наружу.
        with tempfile.TemporaryDirectory() as tmp:
            for total in (float("inf"), float("-inf"), float("nan"), None, "garbage"):
                with self.subTest(total=total):
                    self.assertEqual(
                        ab_batch.usage_cost_usd(self._report(tmp, total)),
                        ab_batch.COST_UNKNOWN,
                    )

    def test_finite_total_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            for total, expected in ((0.25, 0.25), (0.0, 0.0), (1e308, 1e308)):
                with self.subTest(total=total):
                    self.assertEqual(
                        ab_batch.usage_cost_usd(self._report(tmp, total)), expected
                    )

    def test_non_finite_file_cost_is_not_known(self):
        # usage_file_has_cost не считает NaN/Infinity ценой файла.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.json"
            path.write_text('{"estimated_cost_usd": Infinity}', encoding="utf-8")
            report = {
                "rows": [{"file": str(path)}],
                "totals": {"estimated_cost_usd": 0.0},
            }
            self.assertEqual(ab_batch.usage_cost_usd(report), ab_batch.COST_UNKNOWN)

    def test_negative_total_is_unknown(self):
        # Отрицательный итог не стоимость: cost_usd никогда не -1.
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                ab_batch.usage_cost_usd(self._report(tmp, -1.0)),
                ab_batch.COST_UNKNOWN,
            )


class ProbeArtifactsRetentionTest(unittest.TestCase):
    """P-H2.6 wiring: артефакты прогонов сохраняются для probe_budget (fah-shell)."""

    def test_collect_metrics_retains_artifact_when_probe_dir_given(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeGitHub()
            api.artifacts[555] = fake_artifact(make_meta(), cost=0.25)
            batch = ab_batch.Batch(api, make_config(tmp, pairs=[]))
            probe_dir = Path(tmp) / "probes" / "pair11-retrieved"
            metrics = batch.collect_metrics(555, probe_dir=probe_dir)
            self.assertEqual(metrics["cost_usd"], 0.25)
            self.assertEqual(metrics["lessons"], 2)
            for name in ("meta.json", "memory.json", "usage-glm.json"):
                self.assertTrue((probe_dir / name).exists(), name)

    def test_collect_metrics_replaces_stale_probe_dir(self):
        # Перезапуск режима не смешивает старый артефакт с новым.
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeGitHub()
            api.artifacts[556] = fake_artifact(make_meta())
            batch = ab_batch.Batch(api, make_config(tmp, pairs=[]))
            probe_dir = Path(tmp) / "probes" / "pair11-retrieved"
            probe_dir.mkdir(parents=True)
            (probe_dir / "stale.txt").write_text("old", encoding="utf-8")
            batch.collect_metrics(556, probe_dir=probe_dir)
            self.assertFalse((probe_dir / "stale.txt").exists())

    def test_collect_metrics_without_probe_dir_is_ephemeral(self):
        # Прежнее поведение: без --probe-artifacts-dir ничего не остаётся.
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeGitHub()
            api.artifacts[557] = fake_artifact(make_meta())
            batch = ab_batch.Batch(api, make_config(tmp, pairs=[]))
            before = set(Path(tmp).rglob("*"))
            batch.collect_metrics(557)
            self.assertEqual(set(Path(tmp).rglob("*")), before)

    def test_build_config_maps_probe_artifacts_dir(self):
        from argparse import Namespace

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.yml"
            path.write_text(
                "target: fain\n"
                "model_route: nemotron-super-vl-nvidia\n"
                "issue_repo: o/fah-core\n"
                "pairs:\n"
                "  - {pair: pair11, baseline: 46, retrieved: 47}\n",
                encoding="utf-8",
            )
            base = dict(
                pairs=None, pairs_file=str(path), create_issues=False,
                target=None, model_route=None, issue_repo=None, work_repo=None,
                routes=None, dry_run=True, max_pairs=None, max_new_pairs=None,
                report=str(Path(tmp) / "r.json"), poll_interval=0,
                run_timeout=60, publish_timeout=60, preflight_timeout=60,
                skip_preflight=False,
            )
            probes = Path(tmp) / "probes"
            cfg = ab_batch.build_config(Namespace(**base, probe_artifacts_dir=probes))
            self.assertEqual(cfg["probe_artifacts_dir"], str(probes))
            # Namespace без флага (старые вызовы) и явный None — выключено.
            self.assertIsNone(ab_batch.build_config(Namespace(**base))["probe_artifacts_dir"])
            self.assertIsNone(
                ab_batch.build_config(Namespace(**base, probe_artifacts_dir=None))[
                    "probe_artifacts_dir"
                ]
            )

    def test_run_mode_retains_probe_dir_per_pair_arm(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeGitHub()
            cfg = make_config(
                tmp, pairs=[], probe_artifacts_dir=str(Path(tmp) / "probes")
            )
            batch = ab_batch.Batch(api, cfg)
            batch.dispatch_and_wait = lambda *a, **k: {
                "id": 1,
                "conclusion": "success",
                "created_at": "2026-12-12T10:00:00Z",
                "updated_at": "2026-12-12T10:10:00Z",
            }
            seen = []

            def collect(run_id, probe_dir=None):
                seen.append(probe_dir)
                return {"attempts": 1, "wall_s": 100.0, "cost_usd": 0.01, "lessons": 2}

            batch.collect_metrics = collect
            pair = {"pair": "pairX", "baseline": 1, "retrieved": 2, "target": "fain"}
            batch.run_mode(pair, "retrieved", 2, "abc123def456", {})
            self.assertEqual(seen, [Path(tmp) / "probes" / "pairX-retrieved"])

    def test_collect_metrics_rejects_probe_dir_outside_base_without_rmtree(self):
        with tempfile.TemporaryDirectory() as tmp:
            probes = Path(tmp) / "probes"
            probes.mkdir()
            outside = Path(tmp) / "outside"
            outside.mkdir()
            sentinel = outside / "keep.txt"
            sentinel.write_text("precious", encoding="utf-8")

            api = FakeGitHub()
            api.artifacts[558] = fake_artifact(make_meta())
            batch = ab_batch.Batch(api, make_config(tmp, pairs=[], probe_artifacts_dir=str(probes)))

            with self.assertRaises(HarnessError):
                batch.collect_metrics(558, probe_dir=probes / ".." / "outside")
            self.assertTrue(sentinel.exists())

    def test_collect_metrics_rejects_symlink_probe_dir_without_rmtree(self):
        with tempfile.TemporaryDirectory() as tmp:
            probes = Path(tmp) / "probes"
            probes.mkdir()
            outside = Path(tmp) / "outside"
            outside.mkdir()
            sentinel = outside / "keep.txt"
            sentinel.write_text("precious", encoding="utf-8")
            link = probes / "pair11-retrieved"
            link.symlink_to(outside, target_is_directory=True)

            api = FakeGitHub()
            api.artifacts[559] = fake_artifact(make_meta())
            batch = ab_batch.Batch(api, make_config(tmp, pairs=[], probe_artifacts_dir=str(probes)))

            with self.assertRaises(HarnessError):
                batch.collect_metrics(559, probe_dir=link)
            self.assertTrue(sentinel.exists())

    def test_run_mode_rejects_pair_traversal_without_deleting_outside_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            probes = Path(tmp) / "probes"
            probes.mkdir()
            outside = Path(tmp) / "outside-retrieved"
            outside.mkdir()
            sentinel = outside / "keep.txt"
            sentinel.write_text("precious", encoding="utf-8")

            api = FakeGitHub()
            api.artifacts[1] = fake_artifact(make_meta())
            cfg = make_config(tmp, pairs=[], probe_artifacts_dir=str(probes))
            batch = ab_batch.Batch(api, cfg)
            batch.dispatch_and_wait = lambda *a, **k: {
                "id": 1,
                "conclusion": "success",
                "created_at": "2026-12-12T10:00:00Z",
                "updated_at": "2026-12-12T10:10:00Z",
            }
            for bad_pair in ("../outside", "sub/dir"):
                with self.subTest(pair=bad_pair):
                    with self.assertRaises(HarnessError):
                        batch.run_mode(
                            {"pair": bad_pair, "baseline": 1, "retrieved": 2, "target": "fain"},
                            "retrieved",
                            2,
                            "abc123def456",
                            {},
                        )
            self.assertTrue(sentinel.exists())

    def test_mask_github_secret_emits_add_mask_only_in_github_actions(self):
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with mock.patch.dict(ab_batch.os.environ, {"GITHUB_ACTIONS": "true"}, clear=False):
            with redirect_stdout(buf):
                ab_batch.mask_github_secret("ghs_secret123")
        self.assertEqual(buf.getvalue().strip(), "::add-mask::ghs_secret123")

        buf2 = io.StringIO()
        with mock.patch.dict(ab_batch.os.environ, {"GITHUB_ACTIONS": "false"}, clear=False):
            with redirect_stdout(buf2):
                ab_batch.mask_github_secret("ghs_secret123")
        self.assertEqual(buf2.getvalue(), "")


class ArmFeaturesConfigTest(unittest.TestCase):
    """arm_features: закрытый реестр, профили, дефолты и fingerprint."""

    def test_defaults_preserve_old_behavior(self):
        self.assertEqual(ab_batch.pair_features({"pair": "p"}, "baseline"), [])
        self.assertEqual(ab_batch.pair_features({"pair": "p"}, "retrieved"), ["memory_lessons"])
        self.assertEqual(ab_batch.arm_agent_inputs([]), {"memory_mode": "baseline"})
        self.assertEqual(ab_batch.arm_agent_inputs(["memory_lessons"]), {"memory_mode": "retrieved"})
        self.assertEqual(ab_batch.arm_agent_inputs(["memory_full"]), {"memory_mode": "full"})

    def test_unknown_feature_fails_closed_with_allowed_list(self):
        with self.assertRaises(HarnessError) as ctx:
            ab_batch.normalize_arm_features(["nope"])
        message = str(ctx.exception)
        self.assertIn("nope", message)
        for name in ab_batch.ARM_FEATURES:
            self.assertIn(name, message)
        with self.assertRaises(HarnessError):
            ab_batch.normalize_arm_features("nope")
        with self.assertRaises(HarnessError):
            ab_batch.normalize_arm_features({"memory_lessons": True})
        with self.assertRaises(HarnessError):
            ab_batch.normalize_pair_features(["memory_lessons"])  # нужен mapping arm->фичи
        with self.assertRaises(HarnessError):
            ab_batch.normalize_pair_features({"shadow": ["memory_shadow"]})  # arm'ов только 2

    def test_memory_features_are_mutually_exclusive(self):
        self.assertEqual(
            ab_batch.MEMORY_FEATURES,
            {"memory_shadow", "meta_evo_playbook", "memory_lessons", "memory_full"},
        )
        for left, right in (
            ("memory_lessons", "memory_full"),
            ("memory_full", "memory_lessons"),
            ("memory_shadow", "meta_evo_playbook"),
            ("memory_full", "memory_shadow"),
        ):
            with self.assertRaises(HarnessError):
                ab_batch.normalize_arm_features([left, right])
        # дубликаты схлопываются, не-память комбинируется с любой memory-фичей
        self.assertEqual(
            ab_batch.normalize_arm_features(["memory_lessons", "memory_lessons", "en_prompt"]),
            ["memory_lessons", "en_prompt"],
        )

    def test_profile_resolution(self):
        profiles = {"bare": [], "lessons": ["memory_lessons"],
                    "full": ["memory_full", "en_prompt"]}
        self.assertEqual(ab_batch.normalize_arm_features("full", profiles),
                         ["memory_full", "en_prompt"])
        self.assertEqual(ab_batch.normalize_arm_features("bare", profiles), [])
        # профиль раскрывается и внутри списка, дубликаты схлопываются
        self.assertEqual(
            ab_batch.normalize_arm_features(["lessons", "memory_lessons", "en_prompt"], profiles),
            ["memory_lessons", "en_prompt"],
        )
        # имя фичи зарезервировано: одноимённый профиль не перекрывает фичу
        self.assertEqual(
            ab_batch.normalize_arm_features("memory_shadow", {"memory_shadow": ["en_prompt"]}),
            ["memory_shadow"],
        )
        pair = {"pair": "pairX",
                "arm_features": {"baseline": "bare", "retrieved": "full"}}
        self.assertEqual(ab_batch.pair_features(pair, "baseline", profiles), [])
        self.assertEqual(ab_batch.pair_features(pair, "retrieved", profiles),
                         ["memory_full", "en_prompt"])
        # явно задан только retrieved: baseline получает дефолт режима
        pair = {"pair": "pairX", "arm_features": {"retrieved": "lessons"}}
        self.assertEqual(ab_batch.pair_features(pair, "baseline", profiles), [])

    def test_arm_agent_inputs_flags(self):
        self.assertEqual(
            ab_batch.arm_agent_inputs(["memory_full", "en_prompt", "complexity_grading"]),
            {"memory_mode": "full", "en_prompt_ru_response": "on",
             "complexity_grading": "on"},
        )
        self.assertEqual(ab_batch.arm_agent_inputs(["en_prompt"]),
                         {"memory_mode": "baseline", "en_prompt_ru_response": "on"})

    def test_fingerprint_is_order_insensitive_and_changes_with_features(self):
        default = {"baseline": [], "retrieved": ["memory_lessons"]}
        self.assertEqual(ab_batch.features_fingerprint(default),
                         ab_batch.features_fingerprint(dict(default)))
        self.assertEqual(
            ab_batch.features_fingerprint({"baseline": [], "retrieved": ["memory_full", "en_prompt"]}),
            ab_batch.features_fingerprint({"baseline": [], "retrieved": ["en_prompt", "memory_full"]}),
        )
        self.assertNotEqual(ab_batch.features_fingerprint(default),
                            ab_batch.features_fingerprint({"baseline": [], "retrieved": ["memory_full"]}))

    def test_manifest_profiles_and_pair_features(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.yml"
            path.write_text(
                "target: fain\n"
                "model_route: nemotron-super-vl-nvidia\n"
                "arm_profiles:\n"
                "  bare: []\n"
                "  full: [memory_full, en_prompt]\n"
                "pairs:\n"
                "  - {pair: pair41, baseline: 130, retrieved: 131,\n"
                "     arm_features: {baseline: bare, retrieved: full}}\n"
                "  - {pair: pair42, baseline: 132, retrieved: 133}\n"
                "new_pairs:\n"
                "  - {pair: pair43, title: t, body: b,\n"
                "     arm_features: {retrieved: full}}\n",
                encoding="utf-8",
            )
            pairs, defaults = ab_batch.load_pairs_file(path)
        self.assertEqual(defaults["arm_profiles"]["full"], ["memory_full", "en_prompt"])
        self.assertEqual(pairs[0]["arm_features"],
                         {"baseline": [], "retrieved": ["memory_full", "en_prompt"]})
        self.assertNotIn("arm_features", pairs[1])  # без поля поведение не меняется
        self.assertEqual(defaults["new_pairs"][0]["arm_features"], {"retrieved": ["memory_full", "en_prompt"]})

    def test_profile_named_like_feature_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.yml"
            path.write_text(
                "arm_profiles:\n"
                "  memory_full: [memory_lessons]\n"
                "pairs:\n"
                "  - {pair: pair41, baseline: 130, retrieved: 131}\n",
                encoding="utf-8",
            )
            with self.assertRaises(HarnessError) as ctx:
                ab_batch.load_pairs_file(path)
        self.assertIn("совпадает с arm-фичей", str(ctx.exception))


class ArmFeaturesRunTest(unittest.TestCase):
    """Прогон батча: dispatch inputs arm'ов и запись features/arm_inputs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeGitHub()

    def good_artifacts(self):
        for run_id in (1002, 1004):
            self.fake.artifacts[run_id] = fake_artifact(make_meta())

    def agent_calls(self):
        return [c for c in self.fake.dispatch_log if c["workflow"] == "agent.yml"]

    def test_full_arm_dispatch_inputs_and_record(self):
        self.good_artifacts()
        pair = {"pair": "pair41", "baseline": 46, "retrieved": 47,
                "arm_features": {"baseline": [], "retrieved": ["memory_full", "en_prompt"]}}
        report = run_batch(self.fake, make_config(self.tmp.name, [pair]))

        calls = self.agent_calls()
        self.assertEqual([c["inputs"]["memory_mode"] for c in calls], ["baseline", "full"])
        self.assertNotIn("en_prompt_ru_response", calls[0]["inputs"])
        self.assertEqual(calls[1]["inputs"]["en_prompt_ru_response"], "on")
        entry = report["pairs"][0]
        self.assertEqual(entry["features"],
                         {"baseline": [], "retrieved": ["memory_full", "en_prompt"]})
        self.assertEqual(entry["arm_inputs"]["retrieved"],
                         {"memory_mode": "full", "en_prompt_ru_response": "on"})
        self.assertEqual(entry["baseline"]["features"], [])
        self.assertEqual(entry["retrieved"]["features"], ["memory_full", "en_prompt"])
        self.assertEqual(entry["retrieved"]["arm_inputs"]["memory_mode"], "full")
        self.assertEqual(entry["retrieved"]["memory_mode"], "full")

    def test_default_pair_inputs_are_byte_identical(self):
        self.good_artifacts()
        report = run_batch(self.fake, make_config(self.tmp.name, PAIRS[:1]))

        calls = self.agent_calls()
        common = {
            "target": "fain",
            "base_sha": "a" * 40,
            "issue_repo": CORE,
            "target_repo": TARGET_REPO,
            "key_slot": "",
        }
        # Без arm_features inputs те же, что до фичи: memory_mode=имя arm'а и
        # никаких новых ключей (en_prompt/complexity не передаются).
        self.assertEqual(calls[0]["inputs"],
                         {**common, "issue": 46, "memory_mode": "baseline"})
        self.assertEqual(calls[1]["inputs"],
                         {**common, "issue": 47, "memory_mode": "retrieved"})
        entry = report["pairs"][0]
        self.assertEqual(entry["features"],
                         {"baseline": [], "retrieved": ["memory_lessons"]})

    def test_profiles_resolve_in_batch(self):
        self.good_artifacts()
        pair = {"pair": "pair41", "baseline": 46, "retrieved": 47,
                "arm_features": {"baseline": "bare", "retrieved": "full"}}
        cfg = make_config(self.tmp.name, [pair],
                          arm_profiles={"bare": [], "full": ["memory_full", "en_prompt"]})
        run_batch(self.fake, cfg)
        self.assertEqual([c["inputs"]["memory_mode"] for c in self.agent_calls()],
                         ["baseline", "full"])

    def test_memory_shadow_warns_but_runs(self):
        self.good_artifacts()
        pair = {"pair": "pair42", "baseline": 46, "retrieved": 47,
                "arm_features": {"baseline": [],
                                 "retrieved": ["memory_shadow", "complexity_grading"]}}
        report = run_batch(self.fake, make_config(self.tmp.name, [pair]))

        self.assertIn("memory_shadow", " ".join(report.get("warnings") or []))
        calls = self.agent_calls()
        self.assertEqual(calls[1]["inputs"]["memory_mode"], "shadow")
        self.assertEqual(calls[1]["inputs"]["complexity_grading"], "on")
        self.assertEqual(report["pairs"][0]["status"], "done")

    def write_done_report(self, features: dict[str, list[str]], *, fingerprint: bool = True):
        entry = {
            "pair": "pair11", "status": "done",
            "features": features,
            "baseline": {"status": "success", "run_id": 555},
            "retrieved": {"status": "success", "run_id": 556},
        }
        if fingerprint:
            entry["features_fingerprint"] = ab_batch.features_fingerprint(features)
        (Path(self.tmp.name) / "ab_batch_report.json").write_text(
            json.dumps({"version": 1, "pairs": [entry]}), encoding="utf-8"
        )

    def test_feature_mismatch_blocks_done_pair(self):
        self.write_done_report({"baseline": [], "retrieved": ["memory_lessons"]})
        pair = {"pair": "pair11", "baseline": 46, "retrieved": 47,
                "arm_features": {"retrieved": ["memory_full"]}}
        report = run_batch(self.fake, make_config(self.tmp.name, [pair]))

        self.assertEqual(report["status"], "feature_mismatch")
        self.assertEqual(report["pairs"][0]["status"], "feature_mismatch")
        self.assertIn("arm_features", report["pairs"][0]["error"])
        self.assertEqual(self.agent_calls(), [])

    def test_same_fingerprint_done_pair_is_skipped(self):
        self.write_done_report({"baseline": [], "retrieved": ["memory_lessons"]})
        report = run_batch(self.fake, make_config(self.tmp.name, [PAIRS[0]]))
        self.assertEqual(report["status"], "completed")
        self.assertEqual(self.agent_calls(), [])

    def test_legacy_done_entry_without_features_is_skipped(self):
        entry = {"pair": "pair11", "status": "done",
                 "baseline": {"status": "success", "run_id": 555},
                 "retrieved": {"status": "success", "run_id": 556}}
        (Path(self.tmp.name) / "ab_batch_report.json").write_text(
            json.dumps({"version": 1, "pairs": [entry]}), encoding="utf-8"
        )
        report = run_batch(self.fake, make_config(self.tmp.name, [PAIRS[0]]))
        self.assertEqual(report["status"], "completed")
        self.assertEqual(self.agent_calls(), [])

    def test_new_pair_template_change_is_mismatch(self):
        """Смена arm_features шаблона ловится даже при done-паре в отчёте.

        Fingerprint считается из манифеста, а не из сохранённого набора:
        иначе старый профиль молча переиспользовался бы под новым именем.
        """
        stored = {"baseline": [], "retrieved": ["memory_lessons"]}
        (Path(self.tmp.name) / "ab_batch_report.json").write_text(json.dumps({
            "version": 1,
            "pairs": [{
                "pair": "pair14", "status": "done",
                "features": stored,
                "features_fingerprint": ab_batch.features_fingerprint(stored),
                "baseline": {"status": "success", "run_id": 555},
                "retrieved": {"status": "success", "run_id": 556},
            }],
            "new_pairs": {"pair14": {
                "pair": "pair14", "target": "fain", "baseline": 60, "retrieved": 61,
                "features": stored,
            }},
        }), encoding="utf-8")
        spec = {"pair": "pair14", "title": "t", "body": "b", "target": "fain",
                "arm_features": {"retrieved": ["memory_full"]}}
        cfg = make_config(self.tmp.name, [], new_pairs=[spec], create_issues=False)
        report = run_batch(self.fake, cfg)
        self.assertEqual(report["status"], "feature_mismatch")
        self.assertEqual(self.agent_calls(), [])

    def test_legacy_partial_without_features_mismatches_new_features(self):
        batch = ab_batch.Batch(self.fake, make_config(self.tmp.name, []))
        entry = {"pair": "pair11", "status": "partial",
                 "baseline": {"status": "success", "run_id": 555}}
        feats = {"baseline": [], "retrieved": ["memory_full"]}
        self.assertIsNotNone(
            batch._features_mismatch(entry, feats, ab_batch.features_fingerprint(feats))
        )
        # дефолтный набор совместим с legacy-прогонами (поведение как раньше)
        default = {mode: ab_batch.default_arm_features(mode) for mode in ab_batch.MODES}
        self.assertIsNone(
            batch._features_mismatch(entry, default, ab_batch.features_fingerprint(default))
        )
        # свежая запись без прогонов: расхождения нет, features просто запишутся
        fresh = {"pair": "pair11", "status": "pending", "baseline": None, "retrieved": None}
        self.assertIsNone(
            batch._features_mismatch(fresh, feats, ab_batch.features_fingerprint(feats))
        )

    def test_known_new_pair_prefers_manifest_features(self):
        batch = ab_batch.Batch(self.fake, make_config(self.tmp.name, []))
        mapping = {"pair14": {
            "pair": "pair14", "baseline": 10, "retrieved": 11,
            "features": {"baseline": [], "retrieved": ["memory_lessons"]},
        }}
        spec = {"pair": "pair14", "arm_features": {"retrieved": ["memory_full"]}}
        pair = batch._known_new_pair(spec, mapping)
        self.assertEqual(ab_batch.pair_features(pair, "retrieved"), ["memory_full"])
        # без arm_features в шаблоне сохранённый набор не теряется
        pair = batch._known_new_pair({"pair": "pair14"}, mapping)
        self.assertEqual(ab_batch.pair_features(pair, "retrieved"), ["memory_lessons"])


class BoundedReadsTest(unittest.TestCase):
    """Bounded no-follow reads for ab_batch manifest/report/usage/meta/signature."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_limit_aligned_with_core_read_json(self):
        self.assertEqual(ab_batch.MAX_AB_JSON_BYTES, MAX_JSON_BYTES)

    def _symlink(self, name: str, target_name: str) -> Path:
        target = self.root / target_name
        target.write_text("{}", encoding="utf-8")
        link = self.root / name
        link.symlink_to(target)
        return link

    def test_manifest_oversized_is_clean_harness_error(self):
        path = self.root / "m.yml"
        body = "pairs:\n  - {pair: pair11, baseline: 46, retrieved: 47}\n"
        path.write_text(
            body + "#" * (ab_batch.MAX_AB_JSON_BYTES + 1), encoding="utf-8"
        )
        with self.assertRaises(HarnessError) as ctx:
            ab_batch.load_pairs_file(path)
        msg = str(ctx.exception)
        self.assertIn("манифест", msg)
        self.assertIn("не читается", msg)
        self.assertIn("file too large", msg)

    def test_manifest_symlink_is_rejected_not_followed(self):
        outside = self.root / "outside.yml"
        outside.write_text(
            "pairs:\n  - {pair: pair11, baseline: 46, retrieved: 47}\n",
            encoding="utf-8",
        )
        link = self.root / "m.yml"
        link.symlink_to(outside)
        with self.assertRaises(HarnessError) as ctx:
            ab_batch.load_pairs_file(link)
        self.assertIn("манифест", str(ctx.exception))
        self.assertIn("symlink", str(ctx.exception))

    def test_manifest_at_limit_parses_identically(self):
        base = (
            "target: fain\n"
            "pairs:\n"
            "  - {pair: pair11, baseline: 46, retrieved: 47}\n"
        )
        small = self.root / "small.yml"
        small.write_text(base, encoding="utf-8")
        exact_text = base.replace("pair11", "pair11")
        pad = ab_batch.MAX_AB_JSON_BYTES - len(base.encode("utf-8"))
        self.assertGreater(pad, 0)
        exact_text = base + "#" * (pad - 1) + "\n"
        self.assertEqual(
            len(exact_text.encode("utf-8")), ab_batch.MAX_AB_JSON_BYTES
        )
        exact = self.root / "exact.yml"
        exact.write_text(exact_text, encoding="utf-8")
        self.assertEqual(
            ab_batch.load_pairs_file(exact), ab_batch.load_pairs_file(small)
        )

    def test_report_oversized_is_skipped_cleanly(self):
        path = self.root / "report.json"
        path.write_text(
            '{"version": 1, "pairs": []}' + " " * (ab_batch.MAX_AB_JSON_BYTES + 1),
            encoding="utf-8",
        )
        report = ab_batch.load_report(path)
        self.assertEqual(report["pairs"], [])
        self.assertTrue(
            any("не читается" in w and "too large" in w
                for w in report.get("warnings") or []),
            report.get("warnings"),
        )

    def test_report_symlink_is_skipped_cleanly(self):
        link = self._symlink("report.json", "real.json")
        report = ab_batch.load_report(link)
        self.assertEqual(report["pairs"], [])
        self.assertTrue(
            any("не читается" in w for w in report.get("warnings") or []),
            report.get("warnings"),
        )

    def test_usage_oversized_and_symlink_are_not_cost(self):
        big = self.root / "usage-big.json"
        big.write_text(
            '{"estimated_cost_usd": 1.0}'
            + " " * (ab_batch.MAX_AB_JSON_BYTES + 1),
            encoding="utf-8",
        )
        self.assertFalse(ab_batch.usage_file_has_cost(str(big)))
        link = self._symlink("usage-link.json", "usage-real.json")
        self.assertFalse(ab_batch.usage_file_has_cost(str(link)))

    def test_usage_at_limit_is_cost(self):
        prefix = '{"estimated_cost_usd": 1.0'
        suffix = "}"
        pad = ab_batch.MAX_AB_JSON_BYTES - len(prefix) - len(suffix)
        raw = (prefix + " " * pad + suffix).encode("utf-8")
        self.assertEqual(len(raw), ab_batch.MAX_AB_JSON_BYTES)
        path = self.root / "usage-exact.json"
        path.write_bytes(raw)
        self.assertTrue(ab_batch.usage_file_has_cost(str(path)))

    def _collect(self, layout):
        api = LayoutArtifactGitHub(layout)
        batch = ab_batch.Batch(api, make_config(self.tmp.name, pairs=[]))
        return batch.collect_metrics(570)

    def test_meta_oversized_uses_existing_oserror_path(self):
        layout = {
            "meta.json": make_meta()
            + " " * (ab_batch.MAX_AB_JSON_BYTES + 1),
        }
        metrics = self._collect(layout)
        self.assertTrue(metrics["error"].startswith("artifact: meta.json:"))
        self.assertIn("too large", metrics["error"])
        self.assertIsNone(metrics["attempts"])

    def test_memory_oversized_uses_existing_oserror_path(self):
        layout = {
            "meta.json": make_meta(),
            "memory.json": '{"lesson_ids": []}'
            + " " * (ab_batch.MAX_AB_JSON_BYTES + 1),
        }
        metrics = self._collect(layout)
        self.assertTrue(metrics["error"].startswith("artifact: memory.json:"))
        self.assertIn("too large", metrics["error"])
        self.assertIsNone(metrics["lessons"])

    def test_meta_symlink_not_followed(self):
        target = self.root / "secret-meta.json"
        target.write_text(make_meta(), encoding="utf-8")
        layout = {"meta.json": ("symlink", str(target))}
        metrics = self._collect(layout)
        self.assertTrue(metrics["error"].startswith("artifact: meta.json:"))
        self.assertIsNone(metrics["attempts"])

    def test_meta_at_limit_parses_identically(self):
        meta = make_meta()
        raw = meta.encode("utf-8")
        exact = raw + b" " * (ab_batch.MAX_AB_JSON_BYTES - len(raw))
        self.assertEqual(len(exact), ab_batch.MAX_AB_JSON_BYTES)
        default_metrics = BatchBoundsHelper.collect(meta)
        exact_metrics = BatchBoundsHelper.collect(exact.decode("utf-8"))
        self.assertEqual(exact_metrics, default_metrics)

    def test_oversized_signature_fails_closed_not_prefix(self):
        source = ab_batch.AppTokenSource(
            "1", "key", [CORE], signer=lambda d: b"s"
        )

        def fake_run(cmd, **kwargs):
            out = Path(cmd[cmd.index("-out") + 1])
            out.write_bytes(b"x" * (ab_batch.MAX_SIGNATURE_BYTES + 1))
            return mock.Mock(returncode=0, stderr="")

        with mock.patch.object(ab_batch.subprocess, "run", fake_run):
            with self.assertRaises(HarnessError) as ctx:
                source._sign_rs256(b"payload")
        self.assertIn("openssl", str(ctx.exception))
        self.assertIn("too large", str(ctx.exception))

    def test_signature_at_limit_returned_whole(self):
        source = ab_batch.AppTokenSource(
            "1", "key", [CORE], signer=lambda d: b"s"
        )
        payload = b"y" * ab_batch.MAX_SIGNATURE_BYTES

        def fake_run(cmd, **kwargs):
            out = Path(cmd[cmd.index("-out") + 1])
            out.write_bytes(payload)
            return mock.Mock(returncode=0, stderr="")

        with mock.patch.object(ab_batch.subprocess, "run", fake_run):
            self.assertEqual(source._sign_rs256(b"payload"), payload)


class BatchBoundsHelper:
    """Минимальный wrapper для сбора метрик с произвольным meta.json."""

    @staticmethod
    def collect(meta_text: str) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeGitHub()
            api.artifacts[571] = {"meta.json": meta_text}
            batch = ab_batch.Batch(api, make_config(tmp, pairs=[]))
            return batch.collect_metrics(571)


if __name__ == "__main__":
    unittest.main()
