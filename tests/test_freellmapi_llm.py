"""Маркер `llm: freellmapi` в теле issue и --llm в ab_batch.

Контракт:
- dispatch: issue с маркером `llm: freellmapi` → work/agent получает input
  llm=freellmapi; без маркера input отсутствует (прежнее поведение);
- ab_batch: `--llm freellmapi` или поле `llm: freellmapi` в манифесте →
  agent.yml вызывается с llm=freellmapi; созданные A/B-issue получают
  маркер в теле; иначе вход llm не передаётся.
"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ab_batch, dispatch  # noqa: E402
from scripts.common import HarnessError  # noqa: E402


def make_issue(number: int, body: str, labels: list[str] | None = None) -> dict:
    return {
        "number": number,
        "title": f"[sandbox] задача {number}",
        "body": body,
        "created_at": "2026-12-10T09:00:00Z",
        "updated_at": "2026-12-10T09:00:00Z",
        "author_association": "OWNER",
        "user": {"login": "alice"},
        "labels": [{"name": name} for name in (labels or ["harness:task", "target:sandbox"])],
    }


class IssueLlmTest(unittest.TestCase):
    def test_marker_variants(self) -> None:
        for body in (
            "llm: freellmapi",
            "текст\nllm: freellmapi\nещё текст",
            "LLM: FreeLLMAPI",
            "  llm:freellmapi  ",
            "`llm: freellmapi`",
        ):
            self.assertEqual(dispatch.issue_llm({"body": body}), "freellmapi", body)

    def test_no_marker(self) -> None:
        for body in (
            "",
            "llm: openai",
            "llm:freellmapi2",
            "xlm: freellmapi",
            "используй llm: freellmapi пожалуйста",  # не целая строка
            None,
        ):
            self.assertIsNone(dispatch.issue_llm({"body": body}), repr(body))


def run_dispatch(api, issue: dict) -> dict:
    with ExitStack() as stack:
        stack.enter_context(mock.patch.dict("os.environ", {"GITHUB_REPOSITORY": "o/r"}, clear=True))
        stack.enter_context(mock.patch.object(dispatch, "GitHub", return_value=api))
        stack.enter_context(
            mock.patch.object(
                dispatch,
                "load_target",
                return_value={"repo": "o/harness-sandbox", "branch": "main"},
            )
        )
        stack.enter_context(mock.patch.object(dispatch, "upsert_progress"))
        stack.enter_context(mock.patch.object(dispatch, "upsert_state", return_value="created"))
        out = io.StringIO()
        with redirect_stdout(out):
            dispatch.main()
    calls = [c for c in api.dispatch_workflow.call_args_list if c.args[1] == "agent.yml"]
    return calls[0].args[3] if calls else {}


def dispatch_api(issue: dict):
    api = mock.Mock()
    variables: dict[tuple[str, str], str] = {}

    def get_variable(repo: str, name: str) -> str | None:
        if (repo, name) in variables:
            return variables[(repo, name)]
        return "false" if name == "HARNESS_PAUSED" else None

    def set_variable(repo: str, name: str, value: str) -> None:
        variables[(repo, name)] = value

    api.get_variable.side_effect = get_variable
    api.set_variable.side_effect = set_variable
    api.list_issues.side_effect = lambda repo, labels=None, **kwargs: (
        [issue] if labels == "harness:task" else []
    )
    api.issue_comments.return_value = []
    api.get_issue.return_value = issue
    api.default_branch.return_value = "main"
    api.branch_sha.return_value = "a" * 40
    return api


class DispatchMarkerTest(unittest.TestCase):
    def test_marker_passes_llm_input(self) -> None:
        issue = make_issue(42, "Сделай X\n\nllm: freellmapi\n")
        inputs = run_dispatch(dispatch_api(issue), issue)
        self.assertEqual(inputs.get("llm"), "freellmapi")

    def test_no_marker_no_llm_input(self) -> None:
        issue = make_issue(43, "Сделай Y")
        inputs = run_dispatch(dispatch_api(issue), issue)
        self.assertNotIn("llm", inputs)


# ---------- ab_batch ----------


def make_cfg(tmpdir: str, **overrides):
    cfg = {
        "pairs": [{"pair": "pair11", "baseline": 46, "retrieved": 47}],
        "target": "fain",
        "target_repo": "o/fain",
        "issue_repo": "o/fah-core",
        "work_repo": "o/fah-work",
        "model_route": "nemotron-super-vl-nvidia",
        "chain": list(ab_batch.DEFAULT_CHAIN),
        "dry_run": True,
        "max_pairs": None,
        "report": str(Path(tmpdir) / "ab_batch_report.json"),
        "poll_interval": 0,
        "run_timeout": 60,
        "publish_timeout": 60,
        "preflight_timeout": 60,
        "skip_preflight": True,
    }
    cfg.update(overrides)
    return cfg


class NormalizeLlmTest(unittest.TestCase):
    def test_normalize(self) -> None:
        self.assertEqual(ab_batch.normalize_llm(""), "")
        self.assertEqual(ab_batch.normalize_llm("freellmapi"), "freellmapi")
        self.assertEqual(ab_batch.normalize_llm(" FreeLLMAPI "), "freellmapi")
        with self.assertRaises(HarnessError):
            ab_batch.normalize_llm("openai")

    def test_pair_llm_precedence(self) -> None:
        self.assertEqual(ab_batch.pair_llm({"llm": "freellmapi"}, ""), "freellmapi")
        self.assertEqual(ab_batch.pair_llm({}, "freellmapi"), "freellmapi")
        self.assertEqual(ab_batch.pair_llm({"llm": ""}, "freellmapi"), "freellmapi")
        self.assertEqual(ab_batch.pair_llm({}, ""), "")

    def test_parse_pairs_file_with_llm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.yml"
            path.write_text(
                "target: fain\nmodel_route: nemotron-super-vl-nvidia\n"
                "pairs:\n"
                "  - {pair: pair11, baseline: 46, retrieved: 47, llm: freellmapi}\n"
                "  - {pair: pair12, baseline: 70, retrieved: 71}\n",
                encoding="utf-8",
            )
            pairs, _ = ab_batch.load_pairs_file(path)
        self.assertEqual(pairs[0]["llm"], "freellmapi")
        self.assertNotIn("llm", pairs[1])

    def test_parse_new_pairs_with_llm(self) -> None:
        data = {
            "new_pairs": [
                {"pair": "pair90", "title": "t", "body": "b", "llm": "freellmapi"},
                {"pair": "pair91", "title": "t", "body": "b"},
            ]
        }
        pairs = ab_batch.parse_new_pairs(data)
        self.assertEqual(pairs[0]["llm"], "freellmapi")
        self.assertNotIn("llm", pairs[1])
        with self.assertRaises(HarnessError):
            ab_batch.parse_new_pairs({"new_pairs": [{"pair": "p", "title": "t", "body": "b", "llm": "openai"}]})

    def test_ensure_llm_marker(self) -> None:
        body = "## Задача\n\nтекст\n"
        marked = ab_batch.ensure_llm_marker(body, "freellmapi")
        self.assertRegex(marked, r"(?m)^llm: freellmapi$")
        # Идемпотентно: второй раз маркер не дублируется.
        self.assertEqual(ab_batch.ensure_llm_marker(marked, "freellmapi").count("llm: freellmapi"), 1)
        self.assertEqual(ab_batch.ensure_llm_marker(body, ""), body)


class FakeGitHub:
    """Минимальный фейк GitHub API для проверки inputs agent.yml."""

    def __init__(self) -> None:
        self.variables: dict[tuple[str, str], str] = {}
        self.run_seq = 1000
        self.runs: dict[int, dict] = {}
        self.workflows: dict[tuple[str, str], list[int]] = {}
        self.dispatch_log: list[dict] = []
        self.issues: dict[int, dict] = {}
        self.issue_seq = 500
        self.created_bodies: list[str] = []
        self.agent_run_id: int | None = None

    # variables
    def get_variable(self, repo, name):
        return self.variables.get((repo, name))

    def set_variable(self, repo, name, value):
        self.variables[(repo, name)] = value

    def delete_variable(self, repo, name):
        self.variables.pop((repo, name), None)

    # repo info
    def default_branch(self, repo):
        return "main"

    def branch_sha(self, repo, branch):
        return "a" * 40

    # actions
    def dispatch_workflow(self, repo, workflow, ref, inputs):
        self.run_seq += 1
        run_id = self.run_seq
        self.runs[run_id] = {
            "id": run_id,
            "status": "completed",
            "conclusion": "success",
            "created_at": "2026-12-12T00:00:00Z",
            "updated_at": "2026-12-12T00:05:00Z",
        }
        self.workflows.setdefault((repo, workflow), []).append(run_id)
        self.dispatch_log.append({"repo": repo, "workflow": workflow, "ref": ref, "inputs": dict(inputs)})
        if workflow == "agent.yml":
            self.agent_run_id = run_id

    def get(self, path, **kwargs):
        if "/actions/workflows/" in path:
            repo = path.split("/repos/")[1].split("/actions/workflows/")[0]
            workflow = path.split("/actions/workflows/")[1].split("/runs")[0]
            ids = self.workflows.get((repo, workflow), [])
            return {"workflow_runs": [self.runs[i] for i in reversed(ids)]}
        raise AssertionError(f"unexpected GET {path}")

    def get_workflow_run(self, repo, run_id):
        return dict(self.runs[int(run_id)])

    def download_artifact_named(self, repo, run_id, name, dest):
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        meta = {"status": "success", "attempts": [{"kind": "route", "duration_s": 10}]}
        (dest / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

    # issues
    def list_issues(self, repo, *, labels=None, state="open", limit=100, **kwargs):
        return []

    def create_issue(self, repo, title, body, labels=None):
        self.issue_seq += 1
        self.created_bodies.append(body)
        self.issues[self.issue_seq] = {
            "number": self.issue_seq,
            "title": title,
            "body": body,
            "state": "open",
            "labels": [{"name": name} for name in (labels or [])],
        }
        return dict(self.issues[self.issue_seq])

    def ensure_label(self, repo, name, color="ededed", description=""):
        return None

    def add_labels(self, repo, number, names):
        return None

    def remove_label(self, repo, number, name):
        return None

    def list_pulls(self, repo, *, state="open", head=None, base=None):
        return []


class AbBatchLlmTest(unittest.TestCase):
    def _run_pair(self, cfg: dict):
        api = FakeGitHub()
        batch = ab_batch.Batch(api, cfg)
        with mock.patch("time.sleep", lambda *_: None):
            batch.run()
        return api

    def _agent_inputs(self, api: FakeGitHub):
        return [c["inputs"] for c in api.dispatch_log if c["workflow"] == "agent.yml"]

    def test_cli_llm_flag_reaches_agent_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, llm="freellmapi")
            api = self._run_pair(cfg)
        inputs = self._agent_inputs(api)
        self.assertTrue(inputs)
        self.assertTrue(all(i.get("llm") == "freellmapi" for i in inputs))

    def test_pair_llm_overrides_cli_llm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, pairs=[{"pair": "pair11", "baseline": 46, "retrieved": 47, "llm": "freellmapi"}],
                           llm="")
            api = self._run_pair(cfg)
        self.assertTrue(all(i.get("llm") == "freellmapi" for i in self._agent_inputs(api)))

    def test_default_no_llm_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp)
            api = self._run_pair(cfg)
        self.assertTrue(all("llm" not in i for i in self._agent_inputs(api)))

    def test_created_issue_gets_llm_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(
                tmp,
                pairs=[],
                new_pairs=[{"pair": "pair90", "title": "t", "body": "## Задача\n\nтекст", "llm": "freellmapi"}],
                create_issues=True,
                llm="",
            )
            batch = ab_batch.Batch(FakeGitHub(), cfg)
            batch.ensure_pair({"pair": "pair90", "title": "t", "body": "## Задача\n\nтекст", "llm": "freellmapi"})
            body = batch.api.created_bodies[0]
            self.assertRegex(body, r"(?m)^llm: freellmapi$")


if __name__ == "__main__":
    unittest.main()
