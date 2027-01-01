"""Wake merge-train из fah-core: scripts/wake_train.py + проводка workflow.

Контур: merge-train (fah-manage-settings) слушает ``workflow_run`` только
своего репозитория, ``repository_dispatch producer-complete`` и голодающий
``schedule``. Завершение ``ci``/``core / verify-pr`` в fah-core до него не
доходит, поэтому workflow fah-core сами шлют producer-complete в manage-репо.

Проверяем офлайн (без сети):
  * чистая сборка payload'а/валидация координат (repo/pr/head_sha/workflow/
    run_id, строго как merge_train.producer_complete_payload);
  * wake_train: валидный payload -> POST /repos/<manage>/dispatches с
    {"event_type":"producer-complete","client_payload":{...}}, pr и run_id —
    int, head_sha — 40 lowercase hex;
  * невалидные repo/pr/sha/event_type -> POST не отправляется;
  * ошибка HTTP/сети -> (False, redacted), без исключения (fail-soft);
  * пустой токен -> пропуск с логом, без HTTP-вызова; секрет не печатается;
  * target manage-репо — из HARNESS_MANAGE_REPO / canonical_repo("manage")
    (без литералов в модуле);
  * проводка ci.yml и verify-pr.yml: guard/always()/fail-soft шаги, токен
    только с APP_ID/APP_PRIVATE_KEY, repositories manage, permission-contents:
    write (не шире), payload только через env (не интерполяцией в run).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import wake_train as wt  # noqa: E402
from scripts.common import GitHub, canonical_repo  # noqa: E402

WF_DIR = ROOT / ".github" / "workflows"
CI_WF = WF_DIR / "ci.yml"
VERIFY_WF = WF_DIR / "verify-pr.yml"

CORE = "free-autonomy-harness/fah-core"
MANAGE = "free-autonomy-harness/fah-manage-settings"
HEAD = "a" * 40
SECRET_TOKEN = "ghs_" + "Z" * 30
ENV_SECRET = "FAH_TEST_WAKE_TOKEN"
ENV_SECRET_VALUE = "supersecretvalue-wake-token"


def load_wf(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def step_by_name(steps: list[dict], name: str) -> dict:
    found = [s for s in steps if s.get("name") == name]
    if len(found) != 1:
        raise AssertionError(f"шаг {name!r}: найдено {len(found)}")
    return found[0]


class FakeAPI:
    """Фейковый GitHub-клиент: пишет POST'ы, умеет падать."""

    def __init__(self, token: str = SECRET_TOKEN, error: Exception | None = None):
        self.token = token
        self.error = error
        self.posts: list[tuple[str, object]] = []
        self.timeouts: list[object] = []

    def post(self, path, data=None, **kwargs):
        if self.error is not None:
            raise self.error
        self.posts.append((path, data))
        self.timeouts.append(kwargs.get("timeout"))
        return None

    def dispatch_posts(self):
        return [(p, d) for p, d in self.posts if p.endswith("/dispatches")]


class _Resp:
    status = 204
    headers: dict = {}

    def read(self) -> bytes:
        return b""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class BuildPayloadTest(unittest.TestCase):
    def test_valid_payload_matches_merge_train_contract(self) -> None:
        payload = wt.build_dispatch_payload(
            repository=CORE,
            pr=42,
            head_sha=HEAD,
            workflow="ci",
            run_id=123456,
        )
        self.assertEqual(payload["event_type"], "producer-complete")
        inner = payload["client_payload"]
        self.assertEqual(inner, {
            "repository": CORE,
            "pr": 42,
            "head_sha": HEAD,
            "workflow": "ci",
            "run_id": 123456,
        })
        self.assertIsInstance(inner["pr"], int)
        self.assertIsInstance(inner["run_id"], int)
        self.assertIsInstance(inner["head_sha"], str)

    def test_optional_fields_omitted_when_none(self) -> None:
        inner = wt.build_client_payload(repository=CORE, pr=7, head_sha=HEAD)
        self.assertEqual(inner, {"repository": CORE, "pr": 7, "head_sha": HEAD})

    def test_event_type_is_named_constant(self) -> None:
        self.assertEqual(wt.PRODUCER_COMPLETE_EVENT, "producer-complete")

    def test_invalid_repository_rejected(self) -> None:
        for bad in ("", "no-slash", "../evil/x", "a/b/c", "owner/", "/repo",
                    "own er/repo", "owner/re po", None, 123):
            with self.subTest(repository=bad):
                with self.assertRaises(wt.WakePayloadError):
                    wt.build_client_payload(
                        repository=bad, pr=1, head_sha=HEAD
                    )

    def test_invalid_pr_rejected(self) -> None:
        for bad in (0, -1, True, False, "42", 4.2, None):
            with self.subTest(pr=bad):
                with self.assertRaises(wt.WakePayloadError):
                    wt.build_client_payload(
                        repository=CORE, pr=bad, head_sha=HEAD
                    )

    def test_invalid_head_sha_rejected(self) -> None:
        for bad in (
            "",
            "a" * 39,
            "a" * 41,
            "A" * 40,
            "g" * 40,
            HEAD + "\n",
            None,
        ):
            with self.subTest(sha=bad):
                with self.assertRaises(wt.WakePayloadError):
                    wt.build_client_payload(
                        repository=CORE, pr=1, head_sha=bad
                    )

    def test_invalid_workflow_and_run_id_rejected(self) -> None:
        for bad in ("", "   ", "x" * (wt.MAX_WORKFLOW_LEN + 1), "ci\nrun", 5):
            with self.subTest(workflow=bad):
                with self.assertRaises(wt.WakePayloadError):
                    wt.build_client_payload(
                        repository=CORE, pr=1, head_sha=HEAD, workflow=bad
                    )
        for bad in (0, -5, True, "123", 1.5):
            with self.subTest(run_id=bad):
                with self.assertRaises(wt.WakePayloadError):
                    wt.build_client_payload(
                        repository=CORE, pr=1, head_sha=HEAD, run_id=bad
                    )

    def test_invalid_event_type_rejected(self) -> None:
        for bad in ("", "a b", "a/b", "x" * 100, None):
            with self.subTest(event_type=bad):
                with self.assertRaises(wt.WakePayloadError):
                    wt.build_dispatch_payload(
                        repository=CORE, pr=1, head_sha=HEAD, event_type=bad
                    )


class ResolveTargetTest(unittest.TestCase):
    def test_default_target_is_manage_from_config(self) -> None:
        self.assertEqual(wt.resolve_manage_repo(environ={}), MANAGE)
        self.assertEqual(
            wt.resolve_manage_repo(environ={}), canonical_repo("manage")
        )

    def test_env_override_full_repo(self) -> None:
        target = wt.resolve_manage_repo(
            environ={"HARNESS_MANAGE_REPO": "owner/custom-manage"}
        )
        self.assertEqual(target, "owner/custom-manage")

    def test_env_override_role_name(self) -> None:
        self.assertEqual(
            wt.resolve_manage_repo(environ={"HARNESS_MANAGE_REPO": "manage"}),
            MANAGE,
        )

    def test_invalid_env_override_raises(self) -> None:
        for bad in ("../evil/x", "owner/", "a/b/c", "bad repo/name"):
            with self.subTest(raw=bad):
                with self.assertRaises(wt.WakeError):
                    wt.resolve_manage_repo(
                        environ={"HARNESS_MANAGE_REPO": bad}
                    )

    def test_no_hardcoded_repo_literals_in_module(self) -> None:
        text = (ROOT / "scripts" / "wake_train.py").read_text(encoding="utf-8")
        self.assertNotIn("free-autonomy-harness/", text)
        self.assertNotIn("fah-manage-settings", text)


class WakeTrainTest(unittest.TestCase):
    def test_valid_payload_posts_to_manage_dispatches(self) -> None:
        api = FakeAPI()
        ok, message = wt.wake_train(
            api,
            target_repo=MANAGE,
            repository=CORE,
            pr=42,
            head_sha=HEAD,
            workflow="ci",
            run_id=777,
        )
        self.assertTrue(ok, message)
        dispatches = api.dispatch_posts()
        self.assertEqual(len(dispatches), 1)
        path, payload = dispatches[0]
        self.assertEqual(path, f"/repos/{MANAGE}/dispatches")
        self.assertEqual(payload, {
            "event_type": "producer-complete",
            "client_payload": {
                "repository": CORE,
                "pr": 42,
                "head_sha": HEAD,
                "workflow": "ci",
                "run_id": 777,
            },
        })
        self.assertEqual(api.timeouts, [wt.DEFAULT_TIMEOUT_SECONDS])
        self.assertNotIn(SECRET_TOKEN, message)

    def test_invalid_coordinates_do_not_post(self) -> None:
        cases = (
            {"repository": "not-a-repo", "pr": 1, "head_sha": HEAD},
            {"repository": CORE, "pr": 0, "head_sha": HEAD},
            {"repository": CORE, "pr": 1, "head_sha": "abc"},
            {"repository": CORE, "pr": 1, "head_sha": "A" * 40},
            {"repository": CORE, "pr": 1, "head_sha": HEAD, "run_id": 0},
            {"repository": CORE, "pr": 1, "head_sha": HEAD, "workflow": ""},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                api = FakeAPI()
                ok, message = wt.wake_train(
                    api, target_repo=MANAGE, **kwargs
                )
                self.assertFalse(ok)
                self.assertEqual(api.dispatch_posts(), [])
                self.assertIn("пропуск", message)

    def test_empty_token_in_api_skips_without_post(self) -> None:
        api = FakeAPI(token="")
        ok, message = wt.wake_train(
            api,
            target_repo=MANAGE,
            repository=CORE,
            pr=1,
            head_sha=HEAD,
        )
        self.assertFalse(ok)
        self.assertIn("пропуск", message)
        self.assertEqual(api.posts, [])

    def test_invalid_target_does_not_post(self) -> None:
        api = FakeAPI()
        ok, _message = wt.wake_train(
            api,
            target_repo="../evil",
            repository=CORE,
            pr=1,
            head_sha=HEAD,
        )
        self.assertFalse(ok)
        self.assertEqual(api.posts, [])

    def test_http_error_returns_failure_without_raising(self) -> None:
        error = wt_gh_error(422, '{"message":"Validation Failed"}')
        api = FakeAPI(error=error)
        ok, message = wt.wake_train(
            api,
            target_repo=MANAGE,
            repository=CORE,
            pr=1,
            head_sha=HEAD,
            workflow="ci",
            run_id=5,
        )
        self.assertFalse(ok)
        self.assertIn("fail-soft", message)
        self.assertEqual(api.dispatch_posts(), [])

    def test_network_error_is_redacted_fail_soft(self) -> None:
        error = RuntimeError(f"boom token={SECRET_TOKEN}")
        api = FakeAPI(error=error)
        with mock.patch.dict(os.environ, {ENV_SECRET: ENV_SECRET_VALUE}):
            ok, message = wt.wake_train(
                api,
                target_repo=MANAGE,
                repository=CORE,
                pr=1,
                head_sha=HEAD,
            )
        self.assertFalse(ok)
        self.assertNotIn(SECRET_TOKEN, message)
        self.assertNotIn(ENV_SECRET_VALUE, message)
        self.assertIn("fail-soft", message)


def wt_gh_error(status: int, body: str) -> Exception:
    from scripts.common import GitHubError

    return GitHubError(status, body, "https://api.github.com/x")


class MainCliTest(unittest.TestCase):
    def _run(self, env: dict, fake_api=None):
        out = io.StringIO()
        err = io.StringIO()
        patcher = mock.patch.object(wt, "GitHub", return_value=fake_api)
        with mock.patch.dict(os.environ, env, clear=True), patcher, \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = wt.main([])
        return code, out.getvalue() + err.getvalue()

    def test_missing_token_skips_without_http(self) -> None:
        api = FakeAPI()
        code, log = self._run(
            {
                "WAKE_REPOSITORY": CORE,
                "WAKE_PR": "42",
                "WAKE_HEAD_SHA": HEAD,
                "WAKE_WORKFLOW": "ci",
                "WAKE_RUN_ID": "99",
            },
            fake_api=api,
        )
        self.assertEqual(code, 0)
        self.assertEqual(api.posts, [])
        self.assertIn("пропуск", log)

    def test_env_driven_wake_posts_payload(self) -> None:
        api = FakeAPI()
        code, _log = self._run(
            {
                "WAKE_TOKEN": SECRET_TOKEN,
                "WAKE_REPOSITORY": CORE,
                "WAKE_PR": "42",
                "WAKE_HEAD_SHA": HEAD,
                "WAKE_WORKFLOW": "verify-pr.yml",
                "WAKE_RUN_ID": "555",
            },
            fake_api=api,
        )
        self.assertEqual(code, 0)
        dispatches = api.dispatch_posts()
        self.assertEqual(len(dispatches), 1)
        path, payload = dispatches[0]
        self.assertEqual(path, f"/repos/{MANAGE}/dispatches")
        self.assertEqual(payload["event_type"], "producer-complete")
        self.assertEqual(payload["client_payload"], {
            "repository": CORE,
            "pr": 42,
            "head_sha": HEAD,
            "workflow": "verify-pr.yml",
            "run_id": 555,
        })

    def test_invalid_pr_in_env_skips_without_post(self) -> None:
        for bad in ("abc", "0", "-3", "", "9" * 100):
            with self.subTest(pr=bad):
                api = FakeAPI()
                code, log = self._run(
                    {
                        "WAKE_TOKEN": SECRET_TOKEN,
                        "WAKE_REPOSITORY": CORE,
                        "WAKE_PR": bad,
                        "WAKE_HEAD_SHA": HEAD,
                        "WAKE_RUN_ID": "1",
                    },
                    fake_api=api,
                )
                self.assertEqual(code, 0)
                self.assertEqual(api.posts, [])
                self.assertNotIn(SECRET_TOKEN, log)

    def test_http_failure_in_main_is_fail_soft(self) -> None:
        api = FakeAPI(error=wt_gh_error(500, "server error"))
        code, log = self._run(
            {
                "WAKE_TOKEN": SECRET_TOKEN,
                "WAKE_REPOSITORY": CORE,
                "WAKE_PR": "42",
                "WAKE_HEAD_SHA": HEAD,
            },
            fake_api=api,
        )
        self.assertEqual(code, 0)
        self.assertIn("fail-soft", log)
        self.assertNotIn(SECRET_TOKEN, log)

    def test_unresolvable_target_is_fail_soft_skip(self) -> None:
        api = FakeAPI()
        with mock.patch.object(
            wt, "resolve_manage_repo", side_effect=wt.WakeError("bad config")
        ), mock.patch.dict(
            os.environ,
            {
                "WAKE_TOKEN": SECRET_TOKEN,
                "WAKE_REPOSITORY": CORE,
                "WAKE_PR": "1",
                "WAKE_HEAD_SHA": HEAD,
            },
            clear=True,
        ), contextlib.redirect_stdout(io.StringIO()) as out:
            code = wt.main([])
        self.assertEqual(code, 0)
        self.assertEqual(api.posts, [])
        self.assertIn("пропуск", out.getvalue())

    def test_unexpected_exception_is_fail_soft(self) -> None:
        with mock.patch.object(
            wt, "_run_wake", side_effect=RuntimeError(f"x {SECRET_TOKEN}")
        ), mock.patch.dict(
            os.environ, {"WAKE_TOKEN": SECRET_TOKEN}, clear=True
        ), contextlib.redirect_stdout(io.StringIO()) as out:
            code = wt.main([])
        self.assertEqual(code, 0)
        self.assertNotIn(SECRET_TOKEN, out.getvalue())
        self.assertIn("fail-soft", out.getvalue())

    def test_print_target_outputs_repo_and_name(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = wt.main(["--print-target"])
        self.assertEqual(code, 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(lines, [f"repo={MANAGE}", f"name={MANAGE.split('/')[1]}"])

    def test_real_http_path_posts_once_to_api(self) -> None:
        # Реальный scripts.common.GitHub + подменённый opener: проверяем URL,
        # метод, Authorization и тело запроса без сети.
        captured: list[urllib.request.Request] = []

        def fake_open(req, timeout=None):
            captured.append(req)
            return _Resp()

        env = {
            "WAKE_TOKEN": SECRET_TOKEN,
            "WAKE_REPOSITORY": CORE,
            "WAKE_PR": "42",
            "WAKE_HEAD_SHA": HEAD,
            "WAKE_WORKFLOW": "ci",
            "WAKE_RUN_ID": "321",
        }
        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "scripts.common._HTTP_OPENER.open", side_effect=fake_open
        ), contextlib.redirect_stdout(io.StringIO()):
            code = wt.main([])
        self.assertEqual(code, 0)
        self.assertEqual(len(captured), 1)
        req = captured[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.full_url, f"https://api.github.com/repos/{MANAGE}/dispatches")
        self.assertEqual(req.get_header("Authorization"), f"Bearer {SECRET_TOKEN}")
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body, {
            "event_type": "producer-complete",
            "client_payload": {
                "repository": CORE,
                "pr": 42,
                "head_sha": HEAD,
                "workflow": "ci",
                "run_id": 321,
            },
        })

    def test_real_http_422_is_fail_soft(self) -> None:
        def fake_open(req, timeout=None):
            raise urllib.error.HTTPError(
                req.full_url, 422, "Unprocessable", {}, io.BytesIO(b"bad payload")
            )

        env = {
            "WAKE_TOKEN": SECRET_TOKEN,
            "WAKE_REPOSITORY": CORE,
            "WAKE_PR": "42",
            "WAKE_HEAD_SHA": HEAD,
        }
        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "scripts.common._HTTP_OPENER.open", side_effect=fake_open
        ), contextlib.redirect_stdout(io.StringIO()) as out:
            code = wt.main([])
        self.assertEqual(code, 0)
        self.assertIn("fail-soft", out.getvalue())
        self.assertNotIn(SECRET_TOKEN, out.getvalue())


class CiWorkflowWakeWiringTest(unittest.TestCase):
    """ci.yml: wake merge-train после тестов, только pull_request своего репо."""

    def setUp(self) -> None:
        self.doc = load_wf(CI_WF)
        self.job = self.doc["jobs"]["test"]
        self.steps = self.job["steps"]
        self.names = [s.get("name") for s in self.steps]
        self.resolve = step_by_name(self.steps, "Resolve manage repo (wake merge-train)")
        self.token = step_by_name(self.steps, "Wake token (dispatch to manage repo only)")
        self.wake = step_by_name(self.steps, "Wake merge-train (producer-complete, fail-soft)")

    def test_wake_steps_are_last_after_config_check(self) -> None:
        for step in (self.resolve, self.token, self.wake):
            self.assertGreater(
                self.names.index(step["name"]),
                self.names.index("Config check"),
            )
        self.assertGreater(
            self.names.index(self.token["name"]), self.names.index(self.resolve["name"])
        )
        self.assertGreater(
            self.names.index(self.wake["name"]), self.names.index(self.token["name"])
        )

    def test_wake_steps_guarded_to_same_repo_pull_request_and_always(self) -> None:
        for step in (self.resolve, self.token, self.wake):
            with self.subTest(step=step["name"]):
                cond = str(step.get("if") or "")
                self.assertIn("always()", cond)
                self.assertIn("github.event_name == 'pull_request'", cond)
                self.assertIn(
                    "github.event.pull_request.head.repo.full_name == github.repository",
                    cond,
                )
                self.assertTrue(step.get("continue-on-error"), "wake обязан быть fail-soft")

    def test_token_step_minimal_scope_to_manage_repo_only(self) -> None:
        self.assertTrue(
            str(self.token["uses"]).startswith("actions/create-github-app-token@")
        )
        self.assertTrue(self.token.get("continue-on-error"))
        with_block = self.token["with"]
        self.assertEqual(with_block["app-id"], "${{ secrets.APP_ID }}")
        self.assertEqual(with_block["private-key"], "${{ secrets.APP_PRIVATE_KEY }}")
        self.assertEqual(with_block["owner"], "${{ github.repository_owner }}")
        self.assertEqual(
            with_block["repositories"], "${{ steps.wake-manage.outputs.name }}"
        )
        permissions = {
            k.removeprefix("permission-"): v
            for k, v in with_block.items()
            if k.startswith("permission-")
        }
        self.assertEqual(permissions, {"contents": "write"})
        # Пустой resolve (сбой/нет конфига) → токен не минтится (скоуп не пуст).
        self.assertIn(
            "steps.wake-manage.outputs.name != ''", str(self.token.get("if") or "")
        )

    def test_resolve_step_uses_script_and_outputs_target(self) -> None:
        self.assertEqual(self.resolve["run"], "python .wake/scripts/wake_train.py --print-target >> \"$GITHUB_OUTPUT\"")
        self.assertTrue(self.resolve.get("continue-on-error"))

    def test_wake_script_comes_from_trusted_main_not_pr_code(self) -> None:
        # ci.yml на pull_request чекаутит код PR; App-токен на manage-репо
        # не должен исполнять скрипт из PR. Wake-скрипт — только из main
        # (отдельный checkout ref: main, path: .wake, sparse scripts/+конфиг).
        wake_checkouts = [
            s for s in self.steps
            if str(s.get("uses", "")).startswith("actions/checkout")
            and (s.get("with") or {}).get("path") == ".wake"
        ]
        self.assertEqual(len(wake_checkouts), 1)
        checkout = wake_checkouts[0]
        with_block = checkout["with"]
        self.assertEqual(with_block["ref"], "main")
        self.assertFalse(with_block["persist-credentials"])
        sparse = str(with_block.get("sparse-checkout") or "")
        self.assertIn("scripts/", sparse)
        self.assertIn("fah.config.yml", sparse)
        # checkout доверенного main стоит до resolve/token/wake.
        self.assertLess(
            self.steps.index(checkout), self.steps.index(self.resolve)
        )
        # Первый checkout (код PR) остаётся без токена (persist-credentials: false).
        self.assertFalse(self.steps[0]["with"]["persist-credentials"])

    def test_payload_passed_via_env_only(self) -> None:
        env = self.wake["env"]
        self.assertEqual(env["WAKE_TOKEN"], "${{ steps.wake-token.outputs.token }}")
        self.assertEqual(env["WAKE_REPOSITORY"], "${{ github.repository }}")
        self.assertEqual(env["WAKE_PR"], "${{ github.event.pull_request.number }}")
        self.assertEqual(env["WAKE_HEAD_SHA"], "${{ github.event.pull_request.head.sha }}")
        self.assertEqual(env["WAKE_WORKFLOW"], "ci")
        self.assertEqual(env["WAKE_RUN_ID"], "${{ github.run_id }}")
        self.assertIn("HARNESS_MANAGE_REPO", env)
        self.assertEqual(self.wake["run"], "python .wake/scripts/wake_train.py")
        for step in (self.resolve, self.token, self.wake):
            run = str(step.get("run") or "")
            self.assertNotIn("${{", run, f"{step['name']}: интерполяция в run")

    def test_top_permissions_stay_read_only(self) -> None:
        self.assertEqual(self.doc["permissions"], {"contents": "read"})
        self.assertNotIn("permissions", self.job)
        # Никаких toJSON(secrets) и прочих секретов, кроме App-ключей.
        text = CI_WF.read_text(encoding="utf-8")
        self.assertNotIn("toJSON(secrets)", text)
        self.assertNotIn("GITHUB_TOKEN", text)


class VerifyPrWorkflowWakeWiringTest(unittest.TestCase):
    """verify-pr.yml: wake merge-train в report job всегда после вердикта."""

    def setUp(self) -> None:
        self.doc = load_wf(VERIFY_WF)
        self.steps = self.doc["jobs"]["report"]["steps"]
        self.names = [s.get("name") for s in self.steps]
        self.resolve = step_by_name(self.steps, "Resolve manage repo (wake merge-train)")
        self.token = step_by_name(self.steps, "Wake token (dispatch to manage repo only)")
        self.wake = step_by_name(self.steps, "Wake merge-train (producer-complete, fail-soft)")
        self.report = step_by_name(
            self.steps, "Report (final harness/verify status by all gates)"
        )

    def test_wake_steps_after_report_and_ordered(self) -> None:
        report_idx = self.names.index(self.report["name"])
        resolve_idx = self.names.index(self.resolve["name"])
        token_idx = self.names.index(self.token["name"])
        wake_idx = self.names.index(self.wake["name"])
        self.assertLess(report_idx, resolve_idx)
        self.assertLess(resolve_idx, token_idx)
        self.assertLess(token_idx, wake_idx)

    def test_wake_steps_run_unconditionally_after_report_fail_soft(self) -> None:
        for step in (self.resolve, self.token, self.wake):
            with self.subTest(step=step["name"]):
                cond = str(step.get("if") or "")
                self.assertIn("always()", cond)
                # Упавший report (failure) wake получает; skipped (actor gate
                # или prepare отклонён) — нет, токен не минтится.
                self.assertIn("steps.report.outcome != 'skipped'", cond)
                self.assertTrue(step.get("continue-on-error"), "wake обязан быть fail-soft")

    def test_token_step_minimal_scope_to_manage_repo_only(self) -> None:
        self.assertTrue(
            str(self.token["uses"]).startswith("actions/create-github-app-token@")
        )
        self.assertTrue(self.token.get("continue-on-error"))
        with_block = self.token["with"]
        self.assertEqual(with_block["app-id"], "${{ secrets.APP_ID }}")
        self.assertEqual(with_block["private-key"], "${{ secrets.APP_PRIVATE_KEY }}")
        self.assertEqual(with_block["owner"], "${{ github.repository_owner }}")
        self.assertEqual(
            with_block["repositories"], "${{ steps.wake-manage.outputs.name }}"
        )
        permissions = {
            k.removeprefix("permission-"): v
            for k, v in with_block.items()
            if k.startswith("permission-")
        }
        self.assertEqual(permissions, {"contents": "write"})
        # Пустой resolve (сбой/нет конфига) → токен не минтится (скоуп не пуст).
        self.assertIn(
            "steps.wake-manage.outputs.name != ''", str(self.token.get("if") or "")
        )

    def test_payload_passed_via_env_only(self) -> None:
        env = self.wake["env"]
        self.assertEqual(env["WAKE_TOKEN"], "${{ steps.wake-token.outputs.token }}")
        self.assertEqual(env["WAKE_REPOSITORY"], "${{ steps.target.outputs.repo }}")
        self.assertEqual(env["WAKE_PR"], "${{ inputs.pr }}")
        self.assertEqual(env["WAKE_HEAD_SHA"], "${{ needs.prepare.outputs.head_sha }}")
        self.assertEqual(env["WAKE_WORKFLOW"], "verify-pr.yml")
        self.assertEqual(env["WAKE_RUN_ID"], "${{ github.run_id }}")
        self.assertIn("HARNESS_MANAGE_REPO", env)
        # report job уже чекаутит доверенный main (ref: main) в корень —
        # скрипт исполняется из рабочего дерева main, не из ветки PR.
        self.assertEqual(self.wake["run"], "python scripts/wake_train.py")
        for step in (self.resolve, self.token, self.wake):
            run = str(step.get("run") or "")
            self.assertNotIn("${{", run, f"{step['name']}: интерполяция в run")

    def test_wake_token_is_distinct_from_status_token(self) -> None:
        # status-token остаётся на harness-core; wake-токен на manage-репо —
        # отдельный App-токен (не переиспользуем и не смешиваем права).
        by_id = {s.get("id"): s for s in self.steps if s.get("id")}
        self.assertEqual(by_id["status-token"]["id"], "status-token")
        self.assertEqual(by_id["wake-token"]["id"], "wake-token")
        self.assertNotEqual(
            by_id["status-token"]["with"]["repositories"],
            by_id["wake-token"]["with"]["repositories"],
        )


if __name__ == "__main__":
    unittest.main()
