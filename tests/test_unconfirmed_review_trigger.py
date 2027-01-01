"""Тесты триггера ревьюера unconfirmed-issue (U6 deadlock 01.01.2027).

Покрываются оба механизма пробуждения ревьюера:
  * sender в scripts/dispatch.py: после успешного создания unconfirmed issue
    и ПОСЛЕ шага ярлыка PR шлётся fail-soft repository_dispatch
    ``unconfirmed-review`` в core с client_payload ``{"issue_number": N}``;
    ошибка POST не меняет код возврата 0 и не логирует секреты; при сбое
    создания issue dispatch не отправляется;
  * workflow .github/workflows/unconfirmed-review.yml: добавлен
    issues:labeled с label-guard'ом ``unconfirmed`` (литерал = UNCONFIRMED_LABEL),
    ISSUE_NUMBER покрывает issues event, ручной workflow_dispatch и полный
    скан сохранены, schedule и repository_dispatch не тронуты.
"""
from __future__ import annotations

import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import dispatch  # noqa: E402
from scripts.common import GitHubError  # noqa: E402
from scripts.unconfirmed_issue import UNCONFIRMED_LABEL  # noqa: E402

CORE = "free-autonomy-harness/fah-core"
PR_REPO = "free-autonomy-harness/fah-work"
HEAD = "a" * 40
WF = ROOT / ".github" / "workflows" / "unconfirmed-review.yml"


def valid_signal(**changes) -> dict:
    data = {
        "kind": "merge-failure-signal",
        "version": 1,
        "repo": PR_REPO,
        "pr": 7,
        "head_sha": HEAD,
        "run_id": 123456789,
        "details_url": f"https://github.com/{PR_REPO}/actions/runs/123456789",
        "error_class": "infra",
        "reason_masked": "merger failed: dispatch error for channel fah-work-7",
        "checked": ["channel", "head_sha"],
    }
    data.update(changes)
    return data


class FakeAPI:
    """Фейковый клиент с журналом порядка вызовов (ярлык PR vs dispatch)."""

    def __init__(
        self,
        existing: list[dict] | None = None,
        *,
        create_error: Exception | None = None,
        add_labels_error: Exception | None = None,
        post_error: Exception | None = None,
        has_post: bool = True,
    ) -> None:
        self.existing = list(existing or [])
        self.create_error = create_error
        self.add_labels_error = add_labels_error
        self.post_error = post_error
        self.calls: list[str] = []
        self.created: list[dict] = []
        self.added_labels: list[tuple[str, int, list[str]]] = []
        self.posts: list[tuple[str, object]] = []
        if not has_post:
            self.post = None  # type: ignore[assignment]

    def list_issues(self, repo: str, **kwargs):
        return list(self.existing)

    def ensure_label(self, repo: str, name: str, color: str = "", description: str = ""):
        return {"name": name}

    def create_issue(self, repo: str, title: str, body: str, labels=None):
        self.calls.append("create_issue")
        if self.create_error is not None:
            raise self.create_error
        issue = {
            "number": 100 + len(self.created),
            "title": title,
            "body": body,
            "labels": list(labels or []),
        }
        self.created.append(issue)
        return issue

    def add_labels(self, repo: str, number: int, names):
        self.calls.append("add_labels")
        if self.add_labels_error is not None:
            raise self.add_labels_error
        names = list(names)
        self.added_labels.append((repo, number, names))
        return [{"name": name} for name in names]

    def post(self, path: str, data=None, **kwargs):
        self.calls.append("post")
        if self.post_error is not None:
            raise self.post_error
        self.posts.append((path, data))
        return None

    def comment(self, repo: str, number: int, body: str):
        return {"id": 1}


class SenderTest(unittest.TestCase):
    def run_handler(self, payload, api: FakeAPI) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.object(dispatch, "_load_fah_config", return_value={}), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HARNESS_UNCONFIRMED_PR_LABEL", None)
            with redirect_stdout(out):
                code = dispatch.handle_merge_failure(api, CORE, payload)
        return code, out.getvalue()

    def test_create_dispatches_review_after_pr_label(self) -> None:
        api = FakeAPI()
        code, output = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 0)
        self.assertEqual(len(api.created), 1)
        issue_number = api.created[0]["number"]
        self.assertEqual(
            api.posts,
            [
                (
                    f"/repos/{CORE}/dispatches",
                    {
                        "event_type": dispatch.UNCONFIRMED_REVIEW_EVENT,
                        "client_payload": {"issue_number": issue_number},
                    },
                )
            ],
        )
        self.assertEqual(dispatch.UNCONFIRMED_REVIEW_EVENT, "unconfirmed-review")
        # Порядок критичен: ярлык PR навешен ДО dispatch (drop-ревьюер снимает
        # ярлык PR, dispatch не должен опережать навешивание).
        self.assertEqual(api.calls, ["create_issue", "add_labels", "post"])
        self.assertLess(api.calls.index("add_labels"), api.calls.index("post"))
        self.assertEqual(api.added_labels, [(PR_REPO, 7, ["harness:unconfirmed"])])
        self.assertIn(issue_number.__str__(), output)

    def test_dispatch_still_sent_when_pr_label_failed(self) -> None:
        api = FakeAPI(
            add_labels_error=GitHubError(403, "Resource not accessible by integration")
        )
        code, _ = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 0)
        self.assertEqual(len(api.created), 1)
        self.assertEqual(api.added_labels, [])
        self.assertEqual(api.calls, ["create_issue", "add_labels", "post"])
        self.assertEqual(len(api.posts), 1)
        self.assertEqual(
            api.posts[0][1]["client_payload"],
            {"issue_number": api.created[0]["number"]},
        )

    def test_dispatch_post_failure_is_fail_soft_return_zero(self) -> None:
        api = FakeAPI(post_error=GitHubError(403, "Resource not accessible by integration"))
        code, output = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 0)
        self.assertEqual(len(api.created), 1, "issue уже создан — не откатывается")
        self.assertEqual(len(api.added_labels), 1)
        self.assertIn("repository_dispatch", output)
        self.assertIn("unconfirmed-review", output)
        self.assertIn("403", output)
        self.assertIn(f"issue #{api.created[0]['number']} создан", output)

    def test_dispatch_post_generic_exception_is_fail_soft_no_raise(self) -> None:
        api = FakeAPI(post_error=RuntimeError("boom network"))
        code, output = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 0)
        self.assertEqual(len(api.posts), 0)
        self.assertIn("не отправлен", output)
        self.assertIn("RuntimeError", output)

    def test_dispatch_post_failure_masks_secret(self) -> None:
        secret = "ghp_" + "a1b2c3d4e5" * 3
        api = FakeAPI(post_error=RuntimeError(f"boom token={secret}"))
        code, output = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 0)
        self.assertNotIn(secret, output)
        self.assertIn("не отправлен", output)

    def test_no_dispatch_when_issue_creation_failed(self) -> None:
        api = FakeAPI(
            create_error=GitHubError(403, "Resource not accessible by integration")
        )
        code, output = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 1)
        self.assertEqual(api.created, [])
        self.assertEqual(api.posts, [])
        self.assertEqual(api.calls, ["create_issue"])

    def test_no_dispatch_for_noop_content_class(self) -> None:
        for payload in (
            valid_signal(error_class="content"),
            valid_signal(error_class="retryable"),
        ):
            with self.subTest(error_class=payload["error_class"]):
                api = FakeAPI()
                code, _ = self.run_handler(payload, api)
                self.assertEqual(code, 0)
                self.assertEqual(api.created, [])
                self.assertEqual(api.posts, [])

    def test_no_dispatch_when_client_lacks_post(self) -> None:
        api = FakeAPI(has_post=False)
        code, output = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 0)
        self.assertEqual(len(api.created), 1)
        self.assertIn("нет post", output)
        self.assertIn(f"issue #{api.created[0]['number']} создан", output)


class WorkflowContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = WF.read_text(encoding="utf-8")
        self.doc = yaml.safe_load(self.text)
        self.on = self.doc.get("on", self.doc.get(True, {}))
        self.job = self.doc["jobs"]["unconfirmed-review"]

    def _panel_step(self) -> dict:
        runs = [
            s
            for s in self.job["steps"]
            if "scripts/unconfirmed_review.py" in (s.get("run") or "")
        ]
        self.assertEqual(len(runs), 1)
        return runs[0]

    def test_yaml_strict_valid(self) -> None:
        from scripts.check_config import check_workflow_yaml

        check_workflow_yaml(self.text)

    def test_issues_labeled_trigger_added_and_old_triggers_retained(self) -> None:
        self.assertIn("issues", self.on)
        self.assertEqual(self.on["issues"].get("types"), ["labeled"])
        self.assertTrue(self.on.get("schedule"))
        self.assertIn("workflow_dispatch", self.on)
        self.assertEqual(
            self.on.get("repository_dispatch", {}).get("types"),
            ["unconfirmed-review"],
        )
        self.assertNotIn("pull_request", self.on)
        self.assertNotIn("pull_request_target", self.on)
        self.assertEqual(
            set(self.on),
            {"push", "issues", "schedule", "workflow_dispatch", "repository_dispatch"},
        )

    def test_job_if_guards_issues_event_by_unconfirmed_label(self) -> None:
        condition = " ".join(str(self.job.get("if") or "").split())
        self.assertIn(
            "github.event.label.name == 'unconfirmed'", condition
        )
        # Литерал в guard'е обязан совпадать с константой UNCONFIRMED_LABEL.
        self.assertEqual(UNCONFIRMED_LABEL, "unconfirmed")
        self.assertIn(f"github.event.label.name == '{UNCONFIRMED_LABEL}'", condition)
        # Старый guard для workflow_dispatch сохранён без изменений.
        self.assertIn(
            "github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/main'",
            condition,
        )
        self.assertIn("github.event_name != 'issues'", condition)
        # Actor gate для issues не добавлен: условие шага прежнее.
        gates = [s for s in self.job["steps"] if s.get("name") == "Actor gate"]
        self.assertEqual(len(gates), 1)
        self.assertEqual(
            gates[0].get("if"),
            "github.event_name == 'workflow_dispatch' || github.run_attempt > 1",
        )

    def test_issue_number_env_covers_issues_and_dispatch(self) -> None:
        env = self._panel_step()["env"]
        expr = env["ISSUE_NUMBER"]
        self.assertIn("github.event_name == 'workflow_dispatch'", expr)
        self.assertIn("inputs.issue_number", expr)
        self.assertIn("github.event_name == 'issues'", expr)
        self.assertIn("github.event.issue.number", expr)
        self.assertTrue(expr.endswith("|| '' }}"))
        # workflow_dispatch-ветка идёт первой (поведение ручного запуска то же).
        self.assertLess(expr.index("inputs.issue_number"), expr.index("github.event.issue.number"))
        # В run по-прежнему никакой прямой интерполяции.
        run = self._panel_step()["run"]
        self.assertNotIn("${{", run)
        self.assertIn("--issue", run)
        self.assertIn("^[0-9]+$", run)

    def test_header_documents_both_wired_triggers(self) -> None:
        header = self.text.split("on:", 1)[0]
        self.assertIn("issues:labeled", header)
        self.assertIn("repository_dispatch [unconfirmed-review]", header)
        self.assertIn("UNCONFIRMED_LABEL", header)

    def test_permissions_and_allowlist_unchanged(self) -> None:
        self.assertEqual(self.doc["permissions"], {"contents": "read"})
        self.assertEqual(
            self.job["permissions"], {"contents": "read", "issues": "write"}
        )
        env = self._panel_step()["env"]
        key_names = {k for k in env if k.startswith("NVIDIA_API_KEY")}
        self.assertEqual(
            key_names,
            {"NVIDIA_API_KEY"} | {f"NVIDIA_API_KEY_{i}" for i in range(1, 17)},
        )
        self.assertEqual(
            self.doc["concurrency"]["group"], "core-unconfirmed-review"
        )
        self.assertIs(self.doc["concurrency"]["cancel-in-progress"], False)


if __name__ == "__main__":
    unittest.main()
