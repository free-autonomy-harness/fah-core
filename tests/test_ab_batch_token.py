"""Регрессии автообновления App-токена в ab_batch (TTL 1ч vs max_pairs=2).

App-токен живёт 1 час и умирает посреди активной фазы длинного батча
(run 48832128829: пары не завершились, restore HARNESS_DRY_RUN /
HERMES_DISABLED_ROUTES упал с 401). Фикс: скрипт перевыпускает
installation-токен сам (JWT RS256 через openssl → POST
/app/installations/{id}/access_tokens) — проактивно на границах пар и перед
restore, реактивно по 401 (ровно один повтор; 401 не скрывается). Ожидание
слота остаётся в отдельном шаге без App-токена и TTL не расходует
(workflow-покрытие — в test_ab_batch_workflow).
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections import deque
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ab_batch  # noqa: E402
from scripts.common import GitHubError, HarnessError  # noqa: E402

CORE = "o/fah-core"
WORK = "o/fah-work"
TARGET_REPO = "o/fain"

# Проверяем только активные значения YAML-ключей repositories/repository во
# всех workflow: historical comments и prose не являются token scope и не
# должны заставлять workflow меняться.
WORKFLOW_DIR = ROOT / ".github" / "workflows"
STALE_REPO_NAMES = {"harness-core", "harness-work", "harness-console"}

PAIRS = [
    {"pair": "pair11", "baseline": 46, "retrieved": 47},
    {"pair": "pair12", "baseline": 70, "retrieved": 71},
]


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
        "skip_preflight": True,
    }
    cfg.update(overrides)
    return cfg


class StubSource:
    """AppTokenSource-заглушка: фиксирует mint() и раздаёт токены по очереди."""

    def __init__(self, tokens=("tok-2", "tok-3")):
        self.tokens = list(tokens)
        self.mints: list[str] = []
        self.fail = False

    def mint(self) -> str:
        if self.fail:
            raise HarnessError("mint down")
        token = self.tokens[len(self.mints)] if len(self.mints) < len(self.tokens) else f"tok-extra-{len(self.mints)}"
        self.mints.append(token)
        return token


class FlakyApi:
    """Фейк GitHub: первые fail_times запросов дают GitHubError(status)."""

    def __init__(self, fail_times: int = 1, status: int = 401):
        self.token = "tok-1"
        self.calls: list[tuple] = []
        self.fail_times = fail_times
        self.status = status

    def get_workflow_run(self, repo, run_id):
        self.calls.append(("get_workflow_run", repo, run_id))
        if self.fail_times > 0:
            self.fail_times -= 1
            raise GitHubError(self.status, "Bad credentials", f"https://api.github.com/x/runs/{run_id}")
        return {"id": int(run_id), "status": "completed", "conclusion": "success"}


def run_batch(fake, cfg, source=None):
    with mock.patch("time.sleep", lambda *_: None):
        return ab_batch.Batch(fake, cfg, token_source=source).run()


class FakeAppApi:
    """Фейк класса scripts.common.GitHub для App-эндпоинтов (JWT-аутентификация)."""

    instances: list["FakeAppApi"] = []
    scenario = "ok"  # ok | no_token | no_installation

    def __init__(self, token=None, api="https://api.github.com"):
        self.bearer = token
        self.api = api
        self.calls: list[tuple] = []
        if FakeAppApi.scenario == "no_installation":
            self.installations: list[dict] = [{"id": 1, "account": {"login": "other-org"}}]
        else:
            self.installations = [{"id": 777, "account": {"login": "o"}}]
        self.token_response: dict = {} if FakeAppApi.scenario == "no_token" else {"token": "minted-token"}
        FakeAppApi.instances.append(self)

    @classmethod
    def reset(cls, scenario: str = "ok") -> None:
        cls.instances = []
        cls.scenario = scenario

    def get(self, path, **kwargs):
        self.calls.append(("GET", path))
        return self.installations

    def post(self, path, data=None, **kwargs):
        self.calls.append(("POST", path, data))
        return self.token_response


class AppTokenSourceTest(unittest.TestCase):
    def _source(self, **kwargs) -> ab_batch.AppTokenSource:
        return ab_batch.AppTokenSource(
            "123", "-----BEGIN PRIVATE KEY-----\nX\n-----END PRIVATE KEY-----",
            [CORE, WORK, TARGET_REPO], signer=lambda data: b"sig", **kwargs,
        )

    def test_requires_app_id_key_and_repos(self):
        with self.assertRaises(HarnessError):
            ab_batch.AppTokenSource("", "key", [CORE], signer=lambda d: b"s")
        with self.assertRaises(HarnessError):
            ab_batch.AppTokenSource("1", "", [CORE], signer=lambda d: b"s")
        with self.assertRaises(HarnessError):
            ab_batch.AppTokenSource("1", "key", [], signer=lambda d: b"s")

    def test_repositories_normalized(self):
        src = ab_batch.AppTokenSource("1", "key", ["o/a", "o/a", "", "noslash"], signer=lambda d: b"s")
        self.assertEqual(src.repositories, ["o/a"])

    def test_mint_scopes_to_repositories_and_caches_installation(self):
        FakeAppApi.reset()
        source = self._source()
        with mock.patch.object(ab_batch, "GitHub", FakeAppApi):
            self.assertEqual(source.mint(), "minted-token")
            self.assertEqual(source.mint(), "minted-token")
        self.assertEqual(len(FakeAppApi.instances), 2)  # один JWT-клиент на mint
        calls = [c for instance in FakeAppApi.instances for c in instance.calls]
        gets = [c for c in calls if c[0] == "GET"]
        posts = [c for c in calls if c[0] == "POST"]
        self.assertEqual(len(gets), 1)  # installation закэширован между mint'ами
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0][1], "/app/installations/777/access_tokens")
        self.assertEqual(posts[0][2], {"repositories": ["fah-core", "fah-work", "fain"]})
        # Аутентификация эндпоинтов — App-JWT (3 сегмента), не installation-токен.
        for instance in FakeAppApi.instances:
            self.assertEqual(len(instance.bearer.split(".")), 3)

    def test_mint_without_token_raises(self):
        FakeAppApi.reset("no_token")
        with mock.patch.object(ab_batch, "GitHub", FakeAppApi):
            with self.assertRaises(HarnessError):
                self._source().mint()

    def test_installation_not_found_raises(self):
        FakeAppApi.reset("no_installation")
        with mock.patch.object(ab_batch, "GitHub", FakeAppApi):
            with self.assertRaises(HarnessError):
                self._source().mint()


def _b64pad(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


class JwtRs256OpensslTest(unittest.TestCase):
    """Настоящая подпись: openssl (как на runner'е), проверка публичным ключом."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        key_path = root / "key.pem"
        pub_path = root / "pub.pem"
        subprocess.run(
            ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048",
             "-out", str(key_path)],
            check=True, capture_output=True,
        )
        subprocess.run(["openssl", "pkey", "-in", str(key_path), "-pubout", "-out", str(pub_path)],
                       check=True, capture_output=True)
        cls.private_key = key_path.read_text(encoding="utf-8")
        cls.public_key = pub_path.read_text(encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_jwt_structure_and_signature(self):
        source = ab_batch.AppTokenSource("424242", self.private_key, [CORE], signer=None)
        jwt_token = source._jwt()
        header_b64, payload_b64, sig_b64 = jwt_token.split(".")
        header = json.loads(_b64pad(header_b64))
        payload = json.loads(_b64pad(payload_b64))
        self.assertEqual(header["alg"], "RS256")
        self.assertEqual(payload["iss"], "424242")
        self.assertEqual(payload["exp"] - payload["iat"], 60 + ab_batch.JWT_TTL_SECONDS)
        # Подпись RS256 (PKCS#1 v1.5 + SHA-256) проверяется публичным ключом.
        root = Path(self.tmp.name)
        sig_path = root / "sig.bin"
        data_path = root / "data.bin"
        sig_path.write_bytes(_b64pad(sig_b64))
        data_path.write_text(f"{header_b64}.{payload_b64}", encoding="ascii")
        verify = subprocess.run(
            ["openssl", "dgst", "-sha256", "-verify", str(root / "pub.pem"),
             "-signature", str(sig_path), str(data_path)],
            capture_output=True, text=True,
        )
        self.assertEqual(verify.returncode, 0, verify.stdout + verify.stderr)

    def test_sign_failure_is_clear_error(self):
        source = ab_batch.AppTokenSource("1", "not a pem key", [CORE], signer=None)
        with self.assertRaises(HarnessError) as ctx:
            source._jwt()
        self.assertIn("openssl", str(ctx.exception))


class RefreshingGitHubTest(unittest.TestCase):
    def test_401_refreshes_and_retries_once(self):
        inner = FlakyApi(fail_times=1)
        source = StubSource(tokens=["tok-2"])
        wrapper = ab_batch.RefreshingGitHub(inner, source)
        self.assertEqual(wrapper.get_workflow_run("o/r", 5), {"id": 5, "status": "completed", "conclusion": "success"})
        self.assertEqual(inner.token, "tok-2")
        self.assertEqual(source.mints, ["tok-2"])
        self.assertEqual(wrapper.refreshes[0]["reason"], "401 на get_workflow_run")

    def test_401_after_refresh_propagates(self):
        inner = FlakyApi(fail_times=99)
        wrapper = ab_batch.RefreshingGitHub(inner, StubSource(tokens=["tok-2"]))
        with self.assertRaises(GitHubError) as ctx:
            wrapper.get_workflow_run("o/r", 5)
        self.assertEqual(ctx.exception.status, 401)  # исходная 401 не скрыта
        self.assertEqual(len(wrapper.refreshes), 1)  # ровно один повтор

    def test_refresh_failure_propagates_original_401(self):
        inner = FlakyApi(fail_times=99)
        source = StubSource(tokens=["tok-2"])
        source.fail = True
        wrapper = ab_batch.RefreshingGitHub(inner, source)
        with self.assertRaises(GitHubError):
            wrapper.get_workflow_run("o/r", 5)
        self.assertEqual(source.mints, [])

    def test_non_auth_error_not_retried(self):
        inner = FlakyApi(fail_times=1, status=500)
        source = StubSource()
        wrapper = ab_batch.RefreshingGitHub(inner, source)
        with self.assertRaises(GitHubError) as ctx:
            wrapper.get_workflow_run("o/r", 5)
        self.assertEqual(ctx.exception.status, 500)
        self.assertEqual(source.mints, [])

    def test_attribute_delegation_is_transparent(self):
        inner = FlakyApi(fail_times=0)
        wrapper = ab_batch.RefreshingGitHub(inner, StubSource())
        self.assertEqual(wrapper.token, "tok-1")

    def test_refresh_if_stale_by_clock(self):
        inner = FlakyApi(fail_times=0)
        source = StubSource(tokens=["tok-2"])
        now = [100.0]
        wrapper = ab_batch.RefreshingGitHub(inner, source, stale_after=2700, clock=lambda: now[0])
        self.assertFalse(wrapper.refresh_if_stale())
        now[0] += 2701
        self.assertTrue(wrapper.refresh_if_stale())
        self.assertEqual(source.mints, ["tok-2"])
        self.assertEqual(inner.token, "tok-2")
        self.assertFalse(wrapper.refresh_if_stale())  # сразу после refresh — не stale

    def test_refresh_error_does_not_raise(self):
        inner = FlakyApi(fail_times=0)
        source = StubSource(tokens=["tok-2"])
        source.fail = True
        wrapper = ab_batch.RefreshingGitHub(inner, source, stale_after=0)
        self.assertFalse(wrapper.refresh_if_stale())  # проактивный путь не роняет батч


class FakeGitHub:
    """Минимальный фейк GitHub API для сквозных прогонов Batch (см. test_ab_batch)."""

    def __init__(self) -> None:
        self.variables: dict[tuple[str, str], str] = {}
        self.issues: dict[int, dict] = {}
        self.label_calls: list[tuple] = []
        self.run_seq = 1000
        self.workflows: dict[tuple[str, str], list[int]] = {}
        self.runs: dict[int, dict] = {}
        self.prs: dict[str, int] = {}
        self.agent_conclusions: deque[str] = deque(["success"] * 8)
        self.publish_conclusions: deque[str] = deque(["success"] * 8)
        self.fail_set_variable_times = 0
        self.fail_get_run_times = 0

    # variables
    def get_variable(self, repo, name):
        return self.variables.get((repo, name))

    def set_variable(self, repo, name, value):
        if self.fail_set_variable_times > 0:
            self.fail_set_variable_times -= 1
            raise GitHubError(401, "Bad credentials", f"https://api.github.com/repos/{repo}/variables/{name}")
        self.variables[(repo, name)] = value

    def delete_variable(self, repo, name):
        self.variables.pop((repo, name), None)

    # repos
    def default_branch(self, repo):
        return "main"

    def branch_sha(self, repo, branch):
        return "a" * 40

    # issues / labels
    def list_issues(self, repo, *, labels=None, state="open", limit=100, **kwargs):
        return []

    def add_labels(self, repo, number, names):
        self.label_calls.append(("add", int(number), names))
        issue = self.issues.setdefault(int(number), {"number": int(number), "labels": []})
        have = {label["name"] for label in issue["labels"]}
        issue["labels"] += [{"name": n} for n in names if n not in have]

    def remove_label(self, repo, number, name):
        self.label_calls.append(("remove", int(number), [name]))
        issue = self.issues.setdefault(int(number), {"number": int(number), "labels": []})
        issue["labels"] = [label for label in issue["labels"] if label["name"] != name]

    # actions
    def _new_run(self, repo, workflow, inputs):
        self.run_seq += 1
        run_id = self.run_seq
        if workflow == "agent.yml":
            conclusion = self.agent_conclusions.popleft() if self.agent_conclusions else "success"
        else:
            conclusion = self.publish_conclusions.popleft() if self.publish_conclusions else "success"
        self.runs[run_id] = {
            "id": run_id, "status": "completed", "conclusion": conclusion,
            "created_at": "2026-12-12T00:00:00Z", "updated_at": "2026-12-12T00:10:00Z",
        }
        self.workflows.setdefault((repo, workflow), []).append(run_id)

    def dispatch_workflow(self, repo, workflow, ref, inputs):
        self._new_run(repo, workflow, inputs)

    def get(self, path, **kwargs):
        if "/actions/workflows/" in path and path.endswith("/runs?event=workflow_dispatch&per_page=20"):
            repo = path.split("/repos/")[1].split("/actions/workflows/")[0]
            workflow = path.split("/actions/workflows/")[1].split("/runs")[0]
            ids = self.workflows.get((repo, workflow), [])
            return {"workflow_runs": [self.runs[i] for i in reversed(ids)]}
        raise AssertionError(f"unexpected GET {path}")

    def get_workflow_run(self, repo, run_id):
        if self.fail_get_run_times > 0:
            self.fail_get_run_times -= 1
            raise GitHubError(401, "Bad credentials", f"https://api.github.com/repos/{repo}/actions/runs/{run_id}")
        return dict(self.runs[int(run_id)])

    def download_artifact_named(self, repo, run_id, name, dest):
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "meta.json").write_text(
            json.dumps({"status": "success", "attempts": [{"kind": "route", "duration_s": 1.0}]}),
            encoding="utf-8",
        )

    # pulls
    def list_pulls(self, repo, *, state="open", head=None, base=None):
        return [
            {"number": number, "head": {"ref": branch}, "base": {"ref": base or "main"}}
            for branch, number in self.prs.items()
        ]


class BatchTokenRefreshTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_fresh_token_per_pair_and_before_restore(self):
        """stale_after=0: refresh на границе каждой пары и перед restore."""
        fake = FakeGitHub()
        cfg = make_config(self.tmp.name, PAIRS, token_stale_after=0)
        source = StubSource(tokens=["tok-p1", "tok-p2", "tok-restore"])
        report = run_batch(fake, cfg, source)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(source.mints, ["tok-p1", "tok-p2", "tok-restore"])
        self.assertEqual(
            [r["reason"] for r in report["token_refreshes"]],
            ["токен старше 0 мин", "токен старше 0 мин", "токен старше 0 мин"],
        )

    def test_no_refresh_while_token_fresh(self):
        """Дефолт (45 мин): короткий фейковый батч не тратит mint'ы вовсе."""
        fake = FakeGitHub()
        cfg = make_config(self.tmp.name, PAIRS)
        source = StubSource()
        report = run_batch(fake, cfg, source)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(source.mints, [])
        self.assertNotIn("token_refreshes", report)

    def test_restore_after_401_mid_active_phase(self):
        """Токен умер посреди активной фазы: restore обновляет токен и проходит."""
        fake = FakeGitHub()
        fake.variables[(CORE, "HARNESS_DRY_RUN")] = "false"
        cfg = make_config(self.tmp.name, PAIRS[:1])
        source = StubSource(tokens=["tok-restore"])
        batch = ab_batch.Batch(fake, cfg, token_source=source)
        batch._saved_vars = [(CORE, "HARNESS_DRY_RUN", "false")]
        fake.fail_set_variable_times = 1  # первая попытка restore — 401
        batch.restore_variables()
        self.assertEqual(fake.variables[(CORE, "HARNESS_DRY_RUN")], "false")
        self.assertEqual(source.mints, ["tok-restore"])
        self.assertNotIn("warnings", batch.report)

    def test_401_mid_pair_poll_recovers(self):
        """401 при поллинге agent-run посреди пары: refresh → повтор → пара done."""
        fake = FakeGitHub()
        fake.fail_get_run_times = 1
        cfg = make_config(self.tmp.name, PAIRS[:1])
        source = StubSource(tokens=["tok-mid"])
        report = run_batch(fake, cfg, source)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(source.mints, ["tok-mid"])
        self.assertEqual([r["reason"] for r in report["token_refreshes"]], ["401 на get_workflow_run"])

    def test_without_source_401_propagates_as_before(self):
        """Локальный запуск без APP_ID/APP_PRIVATE_KEY: прежнее поведение."""
        fake = FakeGitHub()
        fake.fail_get_run_times = 1
        cfg = make_config(self.tmp.name, PAIRS[:1])
        report = run_batch(fake, cfg, None)
        self.assertEqual(report["status"], "failed")
        self.assertIn("GitHub token expired (TTL 1h)", report["error"])


class TokenSourceFromEnvTest(unittest.TestCase):
    CFG = {"issue_repo": CORE, "work_repo": WORK, "target_repo": TARGET_REPO}

    def test_absent_env_returns_none(self):
        env = {k: v for k, v in os.environ.items() if k not in ("APP_ID", "APP_PRIVATE_KEY")}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsNone(ab_batch.token_source_from_env(self.CFG))
        with mock.patch.dict(os.environ, {"APP_ID": "123"}, clear=True):
            self.assertIsNone(ab_batch.token_source_from_env(self.CFG))
        with mock.patch.dict(os.environ, {"APP_PRIVATE_KEY": "key"}, clear=True):
            self.assertIsNone(ab_batch.token_source_from_env(self.CFG))

    def test_both_env_vars_build_source_in_batch_scope(self):
        with mock.patch.dict(os.environ, {"APP_ID": " 123 ", "APP_PRIVATE_KEY": "key"}, clear=True):
            source = ab_batch.token_source_from_env(self.CFG)
        self.assertEqual(source.app_id, "123")
        self.assertEqual(source.repositories, [CORE, WORK, TARGET_REPO])


def _workflow_scope_values(node) -> list[str]:
    """Все значения YAML-ключей repositories/repository в workflow."""
    values: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key in {"repositories", "repository"}:
                if isinstance(value, str):
                    values.append(value)
                elif isinstance(value, list):
                    values.extend(str(item) for item in value)
            values.extend(_workflow_scope_values(value))
    elif isinstance(node, list):
        for value in node:
            values.extend(_workflow_scope_values(value))
    return values


def _literal_repo_names(scope: str) -> set[str]:
    """Repo names из scope; GitHub-выражения не считаются литералами."""
    names: set[str] = set()
    for part in scope.split(","):
        part = part.strip()
        if not part or "${{" in part:
            continue
        names.add(part.rsplit("/", 1)[-1])
    return names


class WorkflowTokenScopeRenameTest(unittest.TestCase):
    """Rename-регрессии для App-token scopes во всех workflow."""

    def test_all_workflows_have_no_stale_repo_scopes(self) -> None:
        stale: list[str] = []
        for path in sorted(WORKFLOW_DIR.glob("*.yml")):
            relative = path.relative_to(ROOT)
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            for scope in _workflow_scope_values(data):
                for name in _literal_repo_names(scope):
                    if name in STALE_REPO_NAMES:
                        stale.append(f"{relative}: {name}")
        self.assertEqual(stale, [])

    def test_daily_work_token_targets_fah_work(self) -> None:
        path = ROOT / ".github" / "workflows" / "daily.yml"
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        steps = data["jobs"]["daily"]["steps"]
        ids = [s.get("id") for s in steps]
        resolve = next(s for s in steps if s.get("id") == "work")
        token = next(s for s in steps if s.get("id") == "work-token")
        # Токен скоупится именем из resolve-шага (литерального скоупа больше
        # нет); fallback resolve'а без переменной — fah-work у owner'а репо.
        self.assertLess(ids.index("work"), ids.index("work-token"))
        self.assertEqual(
            token["with"]["repositories"], "${{ steps.work.outputs.name }}"
        )
        self.assertEqual(
            resolve["env"]["WORK_REPO"],
            "${{ vars.HARNESS_WORK_REPO || format('{0}/fah-work', github.repository_owner) }}",
        )
        # Имя для токена — последний сегмент, owner сверяется с репозиторием.
        self.assertIn("${WORK_REPO##*/}", resolve["run"])
        self.assertIn('[ "$owner" != "$REPO_OWNER" ]', resolve["run"])
        self.assertNotIn("harness-work", token["with"]["repositories"])


if __name__ == "__main__":
    unittest.main()
