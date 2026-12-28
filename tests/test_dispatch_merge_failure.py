"""merge-failure (U3): repository_dispatch от merger'а (fah-manage-settings#142).

Покрывается core-сторона контракта:
  * строгая валидация payload: ровно известные ключи, owner/name, pr int>0,
    40 lowercase hex, error_class из набора U1, непустой masked reason,
    checked-список; мусор отклоняется без эха значений;
  * валидный infra-сигнал -> create: маркер дедупа, masked тело, лейбл
    unconfirmed, заголовок из masked reason;
  * дубль по маркеру -> noop, cap 3 открытых unconfirmed -> noop;
  * content/owner/retryable -> issue не создаётся (owner: комментарий только
    в уже существующий unconfirmed issue того же PR, иначе лог);
  * 403 на create -> явная ошибка без имитации успеха;
  * значения payload/секреты не попадают в лог.
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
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
from scripts.unconfirmed_issue import build_marker  # noqa: E402

CORE = "free-autonomy-harness/fah-core"
PR_REPO = "free-autonomy-harness/fah-work"
HEAD = "a" * 40
OTHER_HEAD = "b" * 40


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


def existing_issue(
    number: int = 1,
    *,
    marker: str = "",
    labels: tuple[str, ...] = ("unconfirmed",),
    state: str = "open",
    body: str = "",
) -> dict:
    text = "\n".join(item for item in (marker, body) if item)
    return {
        "number": number,
        "state": state,
        "labels": [{"name": name} for name in labels],
        "body": text,
    }


class FakeAPI:
    """Минимальная поверхность GitHub-клиента, которую использует handler."""

    def __init__(
        self,
        existing: list[dict] | None = None,
        *,
        list_error: Exception | None = None,
        create_error: Exception | None = None,
        comment_error: Exception | None = None,
        add_labels_error: Exception | None = None,
        has_add_labels: bool = True,
    ) -> None:
        self.existing = list(existing or [])
        self.list_error = list_error
        self.create_error = create_error
        self.comment_error = comment_error
        self.add_labels_error = add_labels_error
        self.has_add_labels = has_add_labels
        self.list_calls: list[tuple[str, dict]] = []
        self.created: list[dict] = []
        self.comments: list[dict] = []
        self.labels: list[tuple[str, str]] = []
        self.added_labels: list[tuple[str, int, list[str]]] = []
        if not has_add_labels:
            # Минимальный клиент без add_labels: dispatch обязан деградировать
            # в warning и всё равно вернуть успех создания issue.
            self.add_labels = None  # type: ignore[assignment]

    def add_labels(self, repo: str, number: int, names):
        if self.add_labels_error is not None:
            raise self.add_labels_error
        names = list(names)
        self.added_labels.append((repo, number, names))
        return [{"name": name} for name in names]

    def list_issues(self, repo: str, **kwargs):
        self.list_calls.append((repo, kwargs))
        if self.list_error is not None:
            raise self.list_error
        return list(self.existing)

    def ensure_label(self, repo: str, name: str, color: str = "", description: str = ""):
        self.labels.append((repo, name))

    def create_issue(self, repo: str, title: str, body: str, labels=None):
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

    def comment(self, repo: str, number: int, body: str):
        if self.comment_error is not None:
            raise self.comment_error
        self.comments.append({"repo": repo, "number": number, "body": body})
        return {"id": len(self.comments)}


class ValidateMergeFailurePayloadTest(unittest.TestCase):
    def test_valid_signal_is_normalized(self) -> None:
        signal = dispatch.validate_merge_failure_payload(valid_signal())
        self.assertEqual(
            set(signal),
            {
                "kind",
                "version",
                "repo",
                "pr",
                "head_sha",
                "run_id",
                "details_url",
                "error_class",
                "reason_masked",
                "checked",
            },
        )
        self.assertEqual(signal["repo"], PR_REPO)
        self.assertEqual(signal["pr"], 7)
        self.assertEqual(signal["head_sha"], HEAD)
        self.assertEqual(signal["checked"], ["channel", "head_sha"])
        self.assertEqual(signal["details_url"], f"https://github.com/{PR_REPO}/actions/runs/123456789")

    def test_empty_details_url_allowed(self) -> None:
        signal = dispatch.validate_merge_failure_payload(
            valid_signal(details_url="", run_id=0)
        )
        self.assertEqual(signal["details_url"], "")
        self.assertEqual(signal["run_id"], 0)

    def assert_rejected(self, payload, field: str) -> str:
        with self.assertRaises(dispatch.MergeFailurePayloadError) as ctx:
            dispatch.validate_merge_failure_payload(payload)
        message = str(ctx.exception)
        self.assertIn(field, message)
        return message

    def test_payload_must_be_object(self) -> None:
        for payload in (None, [], "signal", 7):
            with self.subTest(payload=payload):
                self.assert_rejected(payload, "payload")

    def test_unknown_and_missing_keys_rejected(self) -> None:
        payload = valid_signal(evil="x")
        message = self.assert_rejected(payload, "payload keys mismatch")
        self.assertIn("unknown=['evil']", message)
        drop = valid_signal()
        drop.pop("checked")
        message = self.assert_rejected(drop, "payload keys mismatch")
        self.assertIn("missing=['checked']", message)

    def test_non_string_keys_rejected(self) -> None:
        payload = valid_signal()
        payload[1] = "x"
        self.assert_rejected(payload, "payload keys")

    def test_kind_and_version_strict(self) -> None:
        self.assert_rejected(valid_signal(kind="other"), "kind")
        self.assert_rejected(valid_signal(version=2), "version")
        self.assert_rejected(valid_signal(version=True), "version")
        self.assert_rejected(valid_signal(version="1"), "version")

    def test_repo_owner_name_strict(self) -> None:
        for repo in ("owner", "owner/", "/name", "a/b/c", "../x", "owner/name.git"):
            with self.subTest(repo=repo):
                self.assert_rejected(valid_signal(repo=repo), "repo")

    def test_pr_positive_int_strict(self) -> None:
        for pr in (0, -1, True, "7", 1.5, None):
            with self.subTest(pr=pr):
                self.assert_rejected(valid_signal(pr=pr), "pr")

    def test_head_sha_40_lowercase_hex(self) -> None:
        for sha in ("", "a" * 39, "a" * 41, "A" * 40, "g" * 40, 123, None):
            with self.subTest(sha=sha):
                self.assert_rejected(valid_signal(head_sha=sha), "head_sha")

    def test_error_class_from_known_set(self) -> None:
        for error_class in ("banana", "", None, ["infra"], {"class": "infra"}):
            with self.subTest(error_class=error_class):
                self.assert_rejected(valid_signal(error_class=error_class), "error_class")

    def test_reason_masked_nonempty_text(self) -> None:
        for reason in ("", "   ", None, 7, ["x"]):
            with self.subTest(reason=reason):
                self.assert_rejected(valid_signal(reason_masked=reason), "reason_masked")
        self.assert_rejected(valid_signal(reason_masked="a" * 3001), "reason_masked")
        self.assert_rejected(valid_signal(reason_masked="bad\x00text"), "reason_masked")

    def test_reason_must_be_masked_without_echo(self) -> None:
        secret = "ghp_" + "a1b2c3d4e5" * 3
        message = self.assert_rejected(
            valid_signal(reason_masked=f"token leak {secret}"), "reason_masked"
        )
        self.assertNotIn(secret, message)
        env_secret = "merge-failure-env-secret-value"
        with mock.patch.dict(os.environ, {"MERGE_FAILURE_TOKEN": env_secret}):
            message = self.assert_rejected(
                valid_signal(reason_masked=f"merger saw {env_secret}"), "reason_masked"
            )
        self.assertNotIn(env_secret, message)

    def test_checked_must_be_list_of_text(self) -> None:
        for checked in ("channel", {"channel": True}, None, [1], [""], ["a" * 201]):
            with self.subTest(checked=checked):
                self.assert_rejected(valid_signal(checked=checked), "checked")
        too_many = [f"stage-{index}" for index in range(21)]
        self.assert_rejected(valid_signal(checked=too_many), "checked")

    def test_run_id_nonnegative_int(self) -> None:
        for run_id in (-1, True, "123", 1.5, None):
            with self.subTest(run_id=run_id):
                self.assert_rejected(valid_signal(run_id=run_id), "run_id")

    def test_details_url_http_only(self) -> None:
        for url in ("ftp://example.com/x", "https://example.com/a b", 7, ["x"]):
            with self.subTest(url=url):
                self.assert_rejected(valid_signal(details_url=url), "details_url")


class MergeFailureHandlerTest(unittest.TestCase):
    def run_handler(self, payload, api: FakeAPI) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = dispatch.handle_merge_failure(api, CORE, payload)
        return code, out.getvalue()

    def test_valid_infra_signal_creates_issue(self) -> None:
        api = FakeAPI()
        code, output = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 0)
        self.assertEqual(len(api.created), 1)
        created = api.created[0]
        self.assertEqual(created["labels"], ["unconfirmed"])
        self.assertIn(("unconfirmed"), [name for _repo, name in api.labels])
        marker = build_marker(f"{PR_REPO}#7", HEAD, "infra")
        self.assertIn(marker, created["body"])
        self.assertIn("merger failed: dispatch error for channel fah-work-7", created["body"])
        self.assertIn("- channel", created["body"])
        self.assertIn("- head_sha", created["body"])
        self.assertIn("123456789", created["body"])
        self.assertIn(f"https://github.com/{PR_REPO}/actions/runs/123456789", created["body"])
        self.assertIn("unconfirmed: merge infra failure", created["title"])
        self.assertIn(f"{PR_REPO}#7", created["title"])
        # Лог не эхует reason/тело.
        self.assertNotIn("merger failed", output)
        self.assertEqual(
            api.list_calls,
            [(CORE, {"labels": "unconfirmed", "state": "open", "limit": "all"})],
        )
        # План 1.2: после создания issue на PR (repo/pr из сигнала) повешен
        # ярлык harness:unconfirmed (дефолт константы/конфига).
        self.assertEqual(api.added_labels, [(PR_REPO, 7, ["harness:unconfirmed"])])
        self.assertIn("harness:unconfirmed", output)
        self.assertIn(f"{PR_REPO}#7", output)

    def test_pr_label_from_env_override(self) -> None:
        api = FakeAPI()
        env = {"HARNESS_UNCONFIRMED_PR_LABEL": "custom:waiting"}
        with mock.patch.dict(os.environ, env, clear=False):
            code, output = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 0)
        self.assertEqual(len(api.created), 1)
        self.assertEqual(api.added_labels, [(PR_REPO, 7, ["custom:waiting"])])
        self.assertIn("custom:waiting", output)

    def test_pr_label_from_config_override(self) -> None:
        api = FakeAPI()
        cfg = {
            "owner": "free-autonomy-harness",
            "repos": {"manage": "fah-manage-settings"},
            "unconfirmed": {"labels": {"pr_unconfirmed": "cfg:waiting"}},
        }
        with mock.patch.object(
            dispatch, "_load_fah_config", return_value=cfg
        ), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HARNESS_UNCONFIRMED_PR_LABEL", None)
            code, output = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 0)
        self.assertEqual(api.added_labels, [(PR_REPO, 7, ["cfg:waiting"])])
        self.assertIn("cfg:waiting", output)

    def test_pr_label_failure_is_fail_soft_issue_still_created(self) -> None:
        api = FakeAPI(
            add_labels_error=GitHubError(
                403, "Resource not accessible by integration"
            )
        )
        code, output = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 0)
        self.assertEqual(len(api.created), 1, "issue уже создан — не откатывается")
        self.assertEqual(api.added_labels, [])
        self.assertIn("403", output)
        self.assertIn("issue создан", output)
        self.assertIn("harness:unconfirmed", output)

    def test_pr_label_failure_masks_secret_in_warning(self) -> None:
        secret = "ghp_" + "a1b2c3d4e5" * 3
        api = FakeAPI(add_labels_error=RuntimeError(f"boom token={secret}"))
        code, output = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 0)
        self.assertEqual(len(api.created), 1)
        self.assertNotIn(secret, output)
        self.assertIn("issue создан", output)

    def test_pr_label_404_is_fail_soft(self) -> None:
        api = FakeAPI(add_labels_error=GitHubError(404, "Not Found"))
        code, output = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 0)
        self.assertEqual(len(api.created), 1)
        self.assertIn("404", output)
        self.assertIn("issue создан", output)

    def test_no_pr_label_when_issue_not_created(self) -> None:
        # content/duplicate/403 на create -> ярлык на PR не вешается.
        api = FakeAPI()
        code, _ = self.run_handler(valid_signal(error_class="content"), api)
        self.assertEqual(code, 0)
        self.assertEqual(api.added_labels, [])
        api_dup = FakeAPI(
            [existing_issue(marker=build_marker(f"{PR_REPO}#7", HEAD, "infra"))]
        )
        code, _ = self.run_handler(valid_signal(), api_dup)
        self.assertEqual(code, 0)
        self.assertEqual(api_dup.added_labels, [])
        api_forbidden = FakeAPI(
            create_error=GitHubError(403, "Resource not accessible by integration")
        )
        code, _ = self.run_handler(valid_signal(), api_forbidden)
        self.assertEqual(code, 1)
        self.assertEqual(api_forbidden.added_labels, [])

    def test_pr_label_not_added_when_client_lacks_add_labels(self) -> None:
        api = FakeAPI(has_add_labels=False)
        code, output = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 0)
        self.assertEqual(len(api.created), 1)
        self.assertIn("add_labels", output)
        self.assertIn("issue создан", output)

    def test_duplicate_marker_is_noop(self) -> None:
        marker = build_marker(f"{PR_REPO}#7", HEAD, "infra")
        api = FakeAPI([existing_issue(marker=marker)])
        code, _ = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 0)
        self.assertEqual(api.created, [])

    def test_cap_three_is_noop(self) -> None:
        api = FakeAPI(
            [existing_issue(number) for number in (1, 2, 3)]
        )
        code, output = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 0)
        self.assertEqual(api.created, [])
        self.assertIn("cap 3", output)

    def test_closed_issue_does_not_block(self) -> None:
        marker = build_marker(f"{PR_REPO}#7", HEAD, "infra")
        api = FakeAPI([existing_issue(marker=marker, state="closed")])
        code, _ = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 0)
        self.assertEqual(len(api.created), 1)

    def test_content_class_creates_no_issue(self) -> None:
        api = FakeAPI()
        code, _ = self.run_handler(valid_signal(error_class="content"), api)
        self.assertEqual(code, 0)
        self.assertEqual(api.created, [])
        self.assertEqual(api.comments, [])

    def test_retryable_class_creates_no_issue(self) -> None:
        api = FakeAPI()
        code, _ = self.run_handler(valid_signal(error_class="retryable"), api)
        self.assertEqual(code, 0)
        self.assertEqual(api.created, [])
        self.assertEqual(api.comments, [])

    def test_owner_class_without_issue_only_logs(self) -> None:
        api = FakeAPI()
        code, output = self.run_handler(valid_signal(error_class="owner"), api)
        self.assertEqual(code, 0)
        self.assertEqual(api.created, [])
        self.assertEqual(api.comments, [])
        self.assertIn("escalate", output)

    def test_owner_class_comments_existing_pr_issue(self) -> None:
        marker = build_marker(f"{PR_REPO}#7", OTHER_HEAD, "infra")
        api = FakeAPI([existing_issue(number=5, marker=marker)])
        payload = valid_signal(
            error_class="owner", reason_masked="owner action required: app permission"
        )
        code, _ = self.run_handler(payload, api)
        self.assertEqual(code, 0)
        self.assertEqual(api.created, [])
        self.assertEqual(len(api.comments), 1)
        self.assertEqual(api.comments[0]["number"], 5)
        self.assertIn("owner action required: app permission", api.comments[0]["body"])

    def test_create_403_is_explicit_error_without_fake_success(self) -> None:
        api = FakeAPI(
            create_error=GitHubError(403, "Resource not accessible by integration")
        )
        code, output = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 1)
        self.assertEqual(api.created, [])
        self.assertIn("403", output)
        self.assertIn("issues:write", output)
        self.assertIn("НЕ создан", output)

    def test_list_failure_is_fail_closed(self) -> None:
        api = FakeAPI(list_error=GitHubError(500, "boom"))
        code, output = self.run_handler(valid_signal(), api)
        self.assertEqual(code, 1)
        self.assertEqual(api.created, [])
        self.assertIn("fail-closed", output)

    def test_comment_failure_is_explicit(self) -> None:
        marker = build_marker(f"{PR_REPO}#7", OTHER_HEAD, "infra")
        api = FakeAPI(
            [existing_issue(number=5, marker=marker)],
            comment_error=GitHubError(403, "Resource not accessible by integration"),
        )
        code, output = self.run_handler(valid_signal(error_class="owner"), api)
        self.assertEqual(code, 1)
        self.assertIn("403", output)

    def test_garbage_rejected_without_echo(self) -> None:
        api = FakeAPI()
        code, output = self.run_handler(valid_signal(pr="not-a-number"), api)
        self.assertEqual(code, 1)
        self.assertNotIn("not-a-number", output)
        self.assertEqual(api.created, [])

    def test_unmasked_secret_never_reaches_log(self) -> None:
        secret = "ghp_" + "a1b2c3d4e5" * 3
        api = FakeAPI()
        code, output = self.run_handler(
            valid_signal(reason_masked=f"leak {secret}"), api
        )
        self.assertEqual(code, 1)
        self.assertNotIn(secret, output)
        self.assertEqual(api.created, [])


class MergeFailureWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.doc = yaml.safe_load(
            (ROOT / ".github" / "workflows" / "dispatch.yml").read_text(
                encoding="utf-8"
            )
        )
        self.on = self.doc.get("on", self.doc.get(True, {}))

    def test_repository_dispatch_declares_both_types(self) -> None:
        types = self.on["repository_dispatch"]["types"]
        # Точный список: лишний/неожиданный тип триггера должен ломать тест.
        self.assertEqual(types, ["review-fix", "merge-failure"])

    def test_issue_write_permission_scoped_to_merge_failure_job(self) -> None:
        # Workflow-level права не расширены: issues: write нет у остальных
        # прогонов dispatch (cron/issues/issue_comment/review-fix).
        self.assertEqual(self.doc["permissions"], {"contents": "read"})
        self.assertNotIn("issues", self.doc["jobs"]["dispatch"].get("permissions", {}))
        merge_failure = self.doc["jobs"]["merge-failure"]
        self.assertEqual(
            merge_failure["permissions"], {"contents": "read", "issues": "write"}
        )

    def test_merge_failure_job_is_event_scoped(self) -> None:
        condition = self.doc["jobs"]["merge-failure"]["if"]
        self.assertIn("github.event_name == 'repository_dispatch'", condition)
        self.assertIn("github.event.action == 'merge-failure'", condition)
        # Обычный job не должен обрабатывать merge-failure повторно.
        self.assertIn(
            "!(github.event_name == 'repository_dispatch' && "
            "github.event.action == 'merge-failure')",
            self.doc["jobs"]["dispatch"]["if"],
        )


class MergeFailureMainWiringTest(unittest.TestCase):
    def test_main_routes_merge_failure_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            event_path = Path(tmp) / "event.json"
            event_path.write_text(
                json.dumps(
                    {"action": "merge-failure", "client_payload": valid_signal()}
                ),
                encoding="utf-8",
            )
            api = mock.Mock()
            api.get_variable.return_value = "false"
            env = {
                "GITHUB_REPOSITORY": CORE,
                "GITHUB_EVENT_NAME": "repository_dispatch",
                "GITHUB_EVENT_PATH": str(event_path),
            }
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
                dispatch, "GitHub", return_value=api
            ), mock.patch.object(
                dispatch, "rescue_comment_commands", return_value=0
            ), mock.patch.object(
                dispatch, "handle_merge_failure", return_value=0
            ) as handler:
                code = dispatch.main()
        self.assertEqual(code, 0)
        handler.assert_called_once()
        self.assertEqual(handler.call_args.args[2], valid_signal())

    def test_main_skips_merge_failure_when_paused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            event_path = Path(tmp) / "event.json"
            event_path.write_text(
                json.dumps(
                    {"action": "merge-failure", "client_payload": valid_signal()}
                ),
                encoding="utf-8",
            )
            api = mock.Mock()
            api.get_variable.return_value = "true"
            env = {
                "GITHUB_REPOSITORY": CORE,
                "GITHUB_EVENT_NAME": "repository_dispatch",
                "GITHUB_EVENT_PATH": str(event_path),
            }
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
                dispatch, "GitHub", return_value=api
            ), mock.patch.object(
                dispatch, "rescue_comment_commands", return_value=0
            ), mock.patch.object(
                dispatch, "handle_merge_failure"
            ) as handler:
                code = dispatch.main()
        self.assertEqual(code, 0)
        handler.assert_not_called()

    def test_main_rejects_merge_failure_without_client_payload(self) -> None:
        # Fail-closed: событие merge-failure без client_payload (ключа нет
        # или null) не должно тихо уходить в обычный queue-путь.
        for event in (
            {"action": "merge-failure"},
            {"action": "merge-failure", "client_payload": None},
        ):
            with self.subTest(event=event), tempfile.TemporaryDirectory() as tmp:
                event_path = Path(tmp) / "event.json"
                event_path.write_text(json.dumps(event), encoding="utf-8")
                api = mock.Mock()
                api.get_variable.return_value = "false"
                env = {
                    "GITHUB_REPOSITORY": CORE,
                    "GITHUB_EVENT_NAME": "repository_dispatch",
                    "GITHUB_EVENT_PATH": str(event_path),
                }
                out = io.StringIO()
                with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
                    dispatch, "GitHub", return_value=api
                ), mock.patch.object(
                    dispatch, "rescue_comment_commands", return_value=0
                ), mock.patch.object(
                    dispatch, "handle_merge_failure"
                ) as handler, redirect_stdout(out):
                    code = dispatch.main()
                self.assertEqual(code, 1)
                handler.assert_not_called()
                # Очередь issue не тронута.
                api.list_issues.assert_not_called()
                self.assertIn("fail-closed", out.getvalue())


if __name__ == "__main__":
    unittest.main()
