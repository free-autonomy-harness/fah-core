"""P4.2: отдельный токен/repo для harness-event в fah-connection.

GH_TOKEN в daily — App-токен со scope только на core; repository_dispatch
во внешний репо отвечал бы 403. Фиксируется: выбор токена (dedicated,
пустой = skip, fallback только по явному флагу), fail-soft 403/404 в
kick_integrations и статическая проводка workflow daily.yml (отдельный
token-step, core-token не расширяется на внешний репо).
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import daily  # noqa: E402
from scripts.daily import render_digest  # noqa: E402
import yaml  # noqa: E402

WORKFLOW = ROOT / ".github" / "workflows" / "daily.yml"


class CredentialsTest(unittest.TestCase):
    def test_dedicated_token_and_repo_preferred(self) -> None:
        env = {
            "INTEGRATIONS_GH_TOKEN": "int-tok",
            "INTEGRATIONS_REPO": "o/fah-connection",
            "GH_TOKEN": "core-tok",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                daily.integrations_credentials(), ("int-tok", "o/fah-connection")
            )

    def test_empty_dedicated_token_is_explicit_skip_without_fallback(self) -> None:
        """Workflow передаёт переменную всегда: пустая = коннектор отключён."""
        env = {"INTEGRATIONS_GH_TOKEN": "", "GH_TOKEN": "core-tok"}
        with mock.patch.dict(os.environ, env, clear=True):
            token, _ = daily.integrations_credentials()
        self.assertEqual(token, "")

    def test_fallback_to_core_token_only_with_explicit_flag(self) -> None:
        env = {"GH_TOKEN": "core-tok"}
        with mock.patch.dict(os.environ, env, clear=True):
            token, _ = daily.integrations_credentials()
        self.assertEqual(token, "")
        env["INTEGRATIONS_ALLOW_CORE_TOKEN"] = "true"
        with mock.patch.dict(os.environ, env, clear=True):
            token, _ = daily.integrations_credentials()
        self.assertEqual(token, "core-tok")

    def test_repo_unset_is_default_empty_is_skip(self) -> None:
        with mock.patch.dict(os.environ, {"INTEGRATIONS_GH_TOKEN": "t"}, clear=True):
            _, repo = daily.integrations_credentials()
        self.assertEqual(repo, "free-autonomy-harness/fah-connection")
        env = {"INTEGRATIONS_GH_TOKEN": "t", "INTEGRATIONS_REPO": ""}
        with mock.patch.dict(os.environ, env, clear=True):
            _, repo = daily.integrations_credentials()
        self.assertEqual(repo, "")


class EventIdentityTest(unittest.TestCase):
    """T64: harness-event несёт стабильный id и run_id из GITHUB_RUN_ID."""

    def test_id_is_stable_for_the_same_event(self) -> None:
        first = daily.integration_payload("daily_digest", "t", "d", "u", run_id="123")
        second = daily.integration_payload("daily_digest", "t", "d", "u", run_id="123")
        self.assertEqual(first, second)
        self.assertTrue(first["id"])

    def test_id_depends_only_on_run_type_url(self) -> None:
        """Контракт: тот же run+type+url -> тот же id (title/detail не влияют)."""
        first = daily.integration_payload("daily_digest", "t1", "d1", "u", run_id="5")
        second = daily.integration_payload("daily_digest", "t2", "d2", "u", run_id="5")
        self.assertEqual(first["id"], second["id"])

    def test_id_is_unique_for_different_events(self) -> None:
        # env очищен: вызов без run_id не должен подхватить живой GITHUB_RUN_ID
        # (иначе при значении ровно "123" id совпал бы с base и тест схлопнулся).
        with mock.patch.dict(os.environ, {}, clear=True):
            base = daily.integration_payload("daily_digest", "t", "d", "u", run_id="123")
            variants = [
                daily.integration_payload("daily_digest", "t", "d", "other", run_id="123"),
                daily.integration_payload("other_event", "t", "d", "u", run_id="123"),
                daily.integration_payload("daily_digest", "t", "d", "u", run_id="124"),
                daily.integration_payload("daily_digest", "t", "d", "u"),
            ]
        # Кейс отсутствия env: run_id не передан и GITHUB_RUN_ID нет -> поля нет.
        self.assertNotIn("run_id", variants[-1])
        ids = {base["id"], *(item["id"] for item in variants)}
        self.assertEqual(len(ids), len(variants) + 1)

    def test_run_id_comes_from_github_run_id(self) -> None:
        with mock.patch.dict(os.environ, {"GITHUB_RUN_ID": "987654"}, clear=True):
            payload = daily.integration_payload("daily_digest", "t")
        self.assertEqual(payload["run_id"], "987654")
        self.assertEqual(
            payload["id"], daily.integration_event_id("daily_digest", "", "987654")
        )

    def test_run_id_normalized_to_canonical_decimal(self) -> None:
        with mock.patch.dict(os.environ, {"GITHUB_RUN_ID": "000123"}, clear=True):
            payload = daily.integration_payload("daily_digest", "t")
        self.assertEqual(payload["run_id"], "123")

    def test_run_id_omitted_when_empty_or_invalid(self) -> None:
        """Пустую строку схема не допускает: поле просто отсутствует."""
        for value in ("", "   ", "abc", "0", "-5", "12.5", "1e6"):
            with self.subTest(value=value):
                with mock.patch.dict(os.environ, {"GITHUB_RUN_ID": value}, clear=True):
                    payload = daily.integration_payload("daily_digest", "t")
                self.assertNotIn("run_id", payload)

    def test_run_id_omitted_for_unicode_digits_without_raising(self) -> None:
        """str.isdigit() пропускает "²" и юникод-цифры, int() на них падал.

        Строгая ASCII-проверка: поле отсутствует, исключения нет.
        """
        for value in ("²", "١٢٣", "１２３", "٣"):
            with self.subTest(value=value):
                with mock.patch.dict(os.environ, {"GITHUB_RUN_ID": value}, clear=True):
                    payload = daily.integration_payload("daily_digest", "t")
                self.assertNotIn("run_id", payload)
                self.assertTrue(payload["id"])

    def test_lone_surrogates_do_not_raise_and_keep_id_injective(self) -> None:
        """Lone surrogate легален в str (os.environ/json.loads) и падал на encode.

        ``ensure_ascii=False`` оставляет суррогат в canonical JSON, а обычный
        ``.encode("utf-8")`` бросает UnicodeEncodeError. ``surrogatepass``
        кодирует его инъективно: id детерминирован и не совпадает с id
        «очищенного» варианта той же строки.
        """
        normal = daily.integration_event_id("daily_digest", "https://x/u", "123")
        canonical = json.dumps(
            {"run_id": "123", "type": "daily_digest", "url": "https://x/u"},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        # Нормальные строки кодируются как раньше: id не изменился.
        self.assertEqual(
            normal, "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        )
        cases = [
            ("event_type", "bad\ud800type", "badtype"),
            ("url", "https://x/\udfff", "https://x/"),
            ("run_id", "12\ud8003", "123"),
        ]
        base = {"event_type": "daily_digest", "url": "https://x/u", "run_id": "123"}
        for field, dirty, clean in cases:
            with self.subTest(field=field):
                dirty_kwargs = dict(base, **{field: dirty})
                first = daily.integration_event_id(**dirty_kwargs)
                second = daily.integration_event_id(**dirty_kwargs)
                self.assertEqual(first, second)
                self.assertTrue(first.startswith("sha256:"))
                self.assertNotEqual(
                    first, daily.integration_event_id(**dict(base, **{field: clean}))
                )

    def test_huge_int_type_and_url_do_not_raise(self) -> None:
        """Low-3: str(type/url) на 10**5000 упирался в int→str лимит."""
        huge = 10 ** 5000
        event_id = daily.integration_event_id(huge, url=huge)
        self.assertTrue(event_id.startswith("sha256:"))
        # Id считается от безопасной формы, а не падает на str(huge).
        self.assertEqual(event_id, daily.integration_event_id("…", url="…"))
        payload = daily.integration_payload(huge, huge, huge, huge, run_id=huge)
        self.assertEqual(
            (payload["type"], payload["title"], payload["detail"], payload["url"]),
            ("…", "…", "…", "…"),
        )
        self.assertNotIn("run_id", payload)
        json.dumps(payload, allow_nan=False)

    def test_payload_matches_connection_schema(self) -> None:
        """Ключи — подмножество схемы #7; run_id положительный целый."""
        allowed = {"schema", "id", "run_id", "type", "title", "detail", "url", "source"}
        with mock.patch.dict(os.environ, {"GITHUB_RUN_ID": "42"}, clear=True):
            payload = daily.integration_payload("daily_digest", "Дайджест", "d", "")
        self.assertLessEqual(set(payload), allowed)
        self.assertTrue(payload["type"])
        self.assertTrue(payload["title"])
        self.assertRegex(payload["run_id"], r"^[1-9][0-9]*$")

    def test_no_secret_values_in_payload(self) -> None:
        env = {
            "INTEGRATIONS_GH_TOKEN": "super-secret-token",
            "INTEGRATIONS_REPO": "o/i",
            "GITHUB_RUN_ID": "777",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            payload = daily.integration_payload(
                "daily_digest", "t", "d", "https://example.com/x"
            )
        dumped = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("super-secret-token", dumped)
        # id только хеширует входы и не выдаёт их открытым текстом.
        self.assertNotIn("daily_digest", payload["id"])
        self.assertNotIn("example.com", payload["id"])


class KickIntegrationsTest(unittest.TestCase):
    def test_dispatch_uses_dedicated_token_repo_and_payload(self) -> None:
        calls: list[tuple[str, str, dict]] = []

        class FakeGitHub:
            def __init__(self, token: str = "") -> None:
                self.token = token

            def dispatch_event(self, repo: str, payload: dict) -> None:
                calls.append((repo, self.token, payload))

        env = {
            "INTEGRATIONS_GH_TOKEN": "int-tok",
            "INTEGRATIONS_REPO": "o/fah-connection",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(daily, "GitHub", FakeGitHub):
                daily.kick_integrations("daily_digest", "Дайджест", detail="d", url="u")
        self.assertEqual(len(calls), 1)
        repo, token, payload = calls[0]
        self.assertEqual((repo, token), ("o/fah-connection", "int-tok"))
        self.assertEqual(payload["event_type"], "harness-event")
        client = payload["client_payload"]
        # Точное равенство полного dict: лишние ключи тоже проваливают тест.
        self.assertEqual(
            client,
            {
                "id": daily.integration_event_id("daily_digest", "u", ""),
                "type": "daily_digest",
                "title": "Дайджест",
                "detail": "d",
                "url": "u",
            },
        )
        # id детерминирован по (run, type, url); GITHUB_RUN_ID в env нет.
        self.assertEqual(client["id"], daily.integration_event_id("daily_digest", "u", ""))
        self.assertNotIn("run_id", client)

    def test_skip_without_token_or_repo(self) -> None:
        for env in (
            {"INTEGRATIONS_GH_TOKEN": ""},
            {"INTEGRATIONS_GH_TOKEN": "t", "INTEGRATIONS_REPO": ""},
        ):
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch.object(daily, "GitHub") as fake:
                    daily.kick_integrations("daily_digest", "t")
                fake.assert_not_called()

    def test_http_403_404_fail_soft(self) -> None:
        """403/404 от внешнего репо не поднимаются и не роняют daily."""
        for code in (403, 404):
            with self.subTest(code=code):
                env = {"INTEGRATIONS_GH_TOKEN": "t", "INTEGRATIONS_REPO": "o/i"}
                with mock.patch.dict(os.environ, env, clear=True):
                    with mock.patch.object(
                        daily.GitHub,
                        "dispatch_event",
                        side_effect=daily.GitHubError(f"GitHub API {code} for url"),
                    ):
                        daily.kick_integrations("daily_digest", "t")  # не должно подниматься

    def test_network_error_fail_soft(self) -> None:
        env = {"INTEGRATIONS_GH_TOKEN": "t", "INTEGRATIONS_REPO": "o/i"}
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(
                daily.GitHub, "dispatch_event", side_effect=OSError("network down")
            ):
                daily.kick_integrations("daily_digest", "t")  # не должно подниматься

    def test_huge_int_event_type_fail_soft(self) -> None:
        """Low-3: payload строится внутри try, огромный int не роняет цикл."""
        calls: list[dict] = []

        class FakeGitHub:
            def __init__(self, token: str = "") -> None:
                pass

            def dispatch_event(self, repo: str, payload: dict) -> None:
                calls.append(payload)

        env = {"INTEGRATIONS_GH_TOKEN": "t", "INTEGRATIONS_REPO": "o/i"}
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(daily, "GitHub", FakeGitHub):
                daily.kick_integrations(10 ** 5000, 10 ** 5000)  # не поднимает
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["client_payload"]["type"], "…")

    def test_cli_main_kicks_integrations_fail_soft(self) -> None:
        """kick_integrations вызывается из main(); его сбой не меняет exit code."""
        calls: list[tuple[str, str, dict]] = []

        class FakeGitHub:
            def __init__(self, token: str = "") -> None:
                pass

            def dispatch_event(self, repo: str, payload: dict) -> None:
                calls.append((repo, payload))

            def list_issues(self, *a, **k):
                return []

            def issue_comments(self, *a, **k):
                return []

            def list_workflow_runs(self, *a, **k):
                return {"workflow_runs": []}

        env = {"INTEGRATIONS_GH_TOKEN": "int-tok", "INTEGRATIONS_REPO": "o/fah-connection"}
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "digest.md"
            with mock.patch.dict(os.environ, env, clear=False):
                with mock.patch.object(daily, "GitHub", FakeGitHub):
                    code = daily.main(
                        ["--issue-repo", "o/core", "--target-repo", "o/sandbox", "--out", str(out)]
                    )
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 1)
        repo, payload = calls[0]
        self.assertEqual(repo, "o/fah-connection")
        self.assertEqual(payload["event_type"], "harness-event")
        self.assertEqual(payload["client_payload"]["type"], "daily_digest")


class DailyWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        cls.steps = cls.doc["jobs"]["daily"]["steps"]
        cls.resolve = next(s for s in cls.steps if s.get("id") == "integrations")
        cls.token = next(s for s in cls.steps if s.get("id") == "integrations-token")
        cls.core_token = next(s for s in cls.steps if s.get("id") == "core-token")
        cls.digest = next(s for s in cls.steps if (s.get("name") or "").startswith("Daily digest"))

    def test_token_step_is_separate_and_minimal(self) -> None:
        with_ = self.token["with"]
        self.assertTrue(str(self.token.get("uses", "")).startswith("actions/create-github-app-token"))
        self.assertEqual(with_["owner"], "${{ github.repository_owner }}")
        # repositories — только имя без owner, из resolve-шага.
        self.assertEqual(with_["repositories"], "${{ steps.integrations.outputs.name }}")
        self.assertNotIn("fah-connection", str(with_["repositories"]))
        self.assertEqual(with_.get("permission-actions"), "write")
        # repository_dispatch требует ещё и Contents: write (403 без него).
        self.assertEqual(with_.get("permission-contents"), "write")
        permissions = {k: v for k, v in with_.items() if k.startswith("permission-")}
        self.assertEqual(list(permissions), ["permission-contents", "permission-actions"])

    def test_token_step_is_fail_soft(self) -> None:
        self.assertTrue(self.token.get("continue-on-error"))
        self.assertEqual(self.token["if"], "steps.integrations.outputs.skip != 'true'")

    def test_resolve_applies_default_and_skip_guard(self) -> None:
        env = self.resolve["env"]
        self.assertEqual(
            env["INTEGRATIONS_REPO"],
            "${{ vars.INTEGRATIONS_REPO || format('{0}/fah-connection', github.repository_owner) }}",
        )
        self.assertIn('name="${INTEGRATIONS_REPO#*/}"', self.resolve["run"])
        self.assertIn("skip=true", self.resolve["run"])

    def test_core_token_not_extended(self) -> None:
        """Core-токен остаётся scoped на этот репозиторий, не на внешний."""
        self.assertEqual(
            self.core_token["with"]["repositories"],
            "${{ github.event.repository.name }}",
        )

    def test_digest_step_uses_separate_token_and_kicks(self) -> None:
        env = self.digest["env"]
        self.assertEqual(env["GH_TOKEN"], "${{ steps.core-token.outputs.token }}")
        self.assertEqual(
            env["INTEGRATIONS_GH_TOKEN"], "${{ steps.integrations-token.outputs.token }}"
        )
        self.assertIn("INTEGRATIONS_REPO", env)
        self.assertIn("kick_integrations", self.digest["run"])
        self.assertIn('"daily_digest"', self.digest["run"])

    def test_resolve_precedes_token_step(self) -> None:
        ids = [s.get("id") for s in self.steps]
        self.assertLess(ids.index("integrations"), ids.index("integrations-token"))



FROZEN_NOW = datetime(2026, 12, 8, 6, 0, tzinfo=timezone.utc)
RUN_TODAY = {
    "id": 501, "name": "test-user", "status": "completed",
    "conclusion": "success", "created_at": "2026-12-08T05:00:00Z",
}
RUN_YESTERDAY = {
    "id": 502, "name": "agent", "status": "completed",
    "conclusion": "success", "created_at": "2026-12-07T23:00:00Z",
}
RUN_LAST_WEEK = {
    "id": 503, "name": "agent", "status": "completed",
    "conclusion": "success", "created_at": "2026-12-01T10:00:00Z",
}
USAGE_RICH = {"api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
              "estimated_cost": 0.25}
USAGE_POOR = {"api_calls": 1, "input_tokens": 10, "output_tokens": 5}


def make_usage_zip(files: dict[str, dict | str]) -> bytes:
    """Zip с usage*.json — то, что отдаёт скачивание артефакта прогона.

    Строковый payload пишется как есть: так тест кладёт в JSON литерал
    длиннее int→str лимита (json.dumps на нём сам падает).
    """
    import io
    import zipfile as zf

    buffer = io.BytesIO()
    with zf.ZipFile(buffer, "w") as archive:
        for name, payload in files.items():
            text = payload if isinstance(payload, str) else json.dumps(payload)
            archive.writestr(name, text)
    return buffer.getvalue()


def make_corrupt_deflate_zip() -> bytes:
    """Zip, у которого испорчен deflate-поток члена: extractall → zlib.error."""
    import struct
    import zipfile as zf

    buffer = io.BytesIO()
    with zf.ZipFile(buffer, "w", compression=zf.ZIP_DEFLATED) as archive:
        archive.writestr("usage-1.json", json.dumps(USAGE_RICH))
    raw = bytearray(buffer.getvalue())
    # Локальный заголовок: 30 байт + имя + extra; дальше сжатые данные.
    *_, name_len, extra_len = struct.unpack("<IHHHHHIIIHH", raw[:30])
    data_start = 30 + name_len + extra_len
    raw[data_start:data_start + 4] = b"\xff\xff\xff\xff"  # reserved deflate block
    return bytes(raw)


def make_encrypted_flag_zip() -> bytes:
    """Zip с флагом шифрования в central directory: extractall → RuntimeError."""
    import zipfile as zf

    buffer = io.BytesIO()
    with zf.ZipFile(buffer, "w") as archive:
        archive.writestr("usage-1.json", json.dumps(USAGE_RICH))
    raw = bytearray(buffer.getvalue())
    pos = raw.index(b"PK\x01\x02")  # central directory header
    raw[pos + 8] |= 0x1  # general purpose flag: bit 0 = encrypted
    return bytes(raw)



class CostGitHub:
    """Фейк для collect_cost: прогоны, артефакты, zip-скачивание."""

    def __init__(
        self,
        runs: list[dict] | None = None,
        artifacts_by_run: dict[int, list[dict]] | None = None,
        zips_by_artifact: dict[int, bytes] | None = None,
        artifacts_error: bool = False,
    ) -> None:
        self.runs = runs or []
        self.artifacts_by_run = artifacts_by_run or {}
        self.zips_by_artifact = zips_by_artifact or {}
        self.artifacts_error = artifacts_error
        self.downloaded: list[int] = []

    def list_workflow_runs(self, repo, per_page=30):
        return {"total_count": len(self.runs), "workflow_runs": self.runs[:per_page]}

    def list_run_artifacts(self, repo, run_id):
        if self.artifacts_error:
            raise daily.GitHubError("GitHub API 403 for artifacts")
        return list(self.artifacts_by_run.get(int(run_id), []))

    def download_artifact(self, repo, artifact_id, dest):
        payload = self.zips_by_artifact.get(int(artifact_id))
        if payload is None:
            raise daily.GitHubError("GitHub API 404 for artifact zip")
        self.downloaded.append(int(artifact_id))
        from pathlib import Path as _Path

        dest = _Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
        return dest



class CollectCostRobustnessTest(unittest.TestCase):
    """T64: стоимость дня из usage-артефактов не ломается на мусорных данных."""

    def cost_gh(self, runs, artifacts=None, zips=None, **kwargs) -> CostGitHub:
        return CostGitHub(
            runs, artifacts or {}, zips or {}, **kwargs
        )

    def test_known_cost_but_none_total_is_unknown(self) -> None:
        """aggregate вернул None (переполнение): не маскируем нулём.

        Строка прогона знает цену, но итог агрегата — None: прогон не
        считается «известным», cost_unknown инкрементируется.
        """
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        report = {
            "rows": [{
                "file": "usage-1.json", "route": "test",
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": 0.25, "cost_missing": False,
            }],
            "totals": {
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": None, "cost_unknown_count": 0,
            },
        }
        with mock.patch.object(daily, "usage_aggregate", return_value=report):
            cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["status"], "ok")
        self.assertIsNone(cost["estimated_cost_usd"])
        self.assertEqual(cost["cost_unknown_count"], 1)
        self.assertIsNone(cost["rows"][0]["estimated_cost_usd"])

    def test_overflowing_aggregate_total_is_unknown(self) -> None:
        """Реальный aggregate: 1e308 + 1e308 = inf → unknown, не «$inf»."""
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({
                "usage-1.json": {"api_calls": 1, "estimated_cost_usd": 1e308},
                "usage-2.json": {"api_calls": 1, "estimated_cost_usd": 1e308},
            })},
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["status"], "ok")
        self.assertIsNone(cost["estimated_cost_usd"])
        self.assertEqual(cost["cost_unknown_count"], 1)
        self.assertIsNone(cost["rows"][0]["estimated_cost_usd"])
        text = render_digest({"cost": cost}, date_iso="2026-12-08")
        # Ни строка прогона, ни итог не показывают «$0.0000»/«$inf».
        self.assertIn("| н/д |", text)
        self.assertIn("Всего: н/д", text)
        self.assertNotIn("$0.0000", text)
        self.assertNotIn("$inf", text)

    def test_nan_total_is_unknown(self) -> None:
        """NaN-итог агрегата — тот же класс, что inf: не known."""
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        report = {
            "rows": [{
                "file": "usage-1.json", "route": "test",
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": 0.25, "cost_missing": False,
            }],
            "totals": {
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": float("nan"), "cost_unknown_count": 0,
            },
        }
        with mock.patch.object(daily, "usage_aggregate", return_value=report):
            cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertIsNone(cost["estimated_cost_usd"])
        self.assertEqual(cost["cost_unknown_count"], 1)
        self.assertIsNone(cost["rows"][0]["estimated_cost_usd"])

    def test_cross_run_sum_overflow_is_unknown(self) -> None:
        """Сумма конечных итогов прогонов тоже может переполниться."""
        gh = self.cost_gh(
            [RUN_TODAY, RUN_YESTERDAY],
            artifacts={
                501: [{"id": 11, "name": "harness-output"}],
                502: [{"id": 12, "name": "harness-output"}],
            },
            zips={
                11: make_usage_zip({"usage-1.json": {"estimated_cost_usd": 1e308}}),
                12: make_usage_zip({"usage-1.json": {"estimated_cost_usd": 1e308}}),
            },
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertIsNone(cost["estimated_cost_usd"])
        # F2: переполнение суммы — тоже «неизвестно», а не 0.
        self.assertGreaterEqual(cost["cost_unknown_count"], 1)
        text = render_digest({"cost": cost}, date_iso="2026-12-08")
        self.assertIn("Всего: н/д (сумма цен переполнена)", text)
        self.assertNotIn("цена в usage-артефактах отсутствует", text)

    def test_negative_aggregate_total_is_unknown(self) -> None:
        """Low-1: минус-итог aggregate не known: total None, а не "$-1.0000"."""
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        report = {
            "rows": [{
                "file": "usage-1.json", "route": "test",
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": 0.25, "cost_missing": False,
            }],
            "totals": {
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": -1, "cost_unknown_count": 0,
            },
        }
        with mock.patch.object(daily, "usage_aggregate", return_value=report):
            cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertIsNone(cost["estimated_cost_usd"])
        self.assertEqual(cost["cost_unknown_count"], 1)
        self.assertIsNone(cost["rows"][0]["estimated_cost_usd"])
        text = render_digest({"cost": cost}, date_iso="2026-12-08")
        self.assertNotIn("$-1", text)

    def test_garbage_run_metadata_is_fail_soft(self) -> None:
        """Low-4: str(name)/str(created_at) на 10**5000 не роняют collect_cost."""
        huge = 10 ** 5000
        gh = self.cost_gh(
            [dict(RUN_TODAY, name=huge, created_at=huge)],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["status"], "ok")
        self.assertEqual(cost["rows"][0]["name"], "…")
        self.assertEqual(cost["rows"][0]["created_at"], "…")
        json.dumps(cost, allow_nan=False)

    def test_garbage_artifact_metadata_is_fail_soft(self) -> None:
        """Low-4: не-dict артефакт и str(name) на 10**5000 не роняют cost."""
        huge = 10 ** 5000
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [1, {"id": 11, "name": huge}]},
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["rows"], [])
        self.assertEqual(cost["errors"], [])
        self.assertEqual(gh.downloaded, [])

    def test_garbage_artifact_id_is_recorded_not_raised(self) -> None:
        """Low-4: int(artifact id) на [1] → TypeError; safe-count пишет ошибку."""
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": [1], "name": "harness-output"}]},
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["rows"], [])
        self.assertTrue(cost["errors"])
        self.assertEqual(gh.downloaded, [])

    def test_overlong_or_bool_artifact_id_is_rejected(self) -> None:
        """Low residual: мусорный id артефакта отбрасывается, а не капится.

        Раньше ``_count`` капил 10**5000 до COUNT_MAX и скачивание шло с
        фейковым id; теперь ``_run_number`` даёт None: прогон пропускается
        с ошибкой «у usage-артефакта нет валидного id».
        """
        cases = (("huge-int", 10 ** 5000), ("long-str", "9" * 30), ("bool", True))
        for label, bad in cases:
            with self.subTest(artifact_id=label):
                gh = self.cost_gh(
                    [RUN_TODAY],
                    artifacts={501: [{"id": bad, "name": "harness-output"}]},
                )
                cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
                self.assertEqual(cost["rows"], [])
                self.assertEqual(gh.downloaded, [])
                self.assertTrue(
                    any("нет валидного id" in error for error in cost["errors"])
                )

    def test_type_error_from_aggregate_is_caught(self) -> None:
        """Low-4: TypeError в caught tuple, мусор aggregate не роняет cost."""
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        with mock.patch.object(daily, "usage_aggregate", side_effect=TypeError("bad")):
            cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["rows"], [])
        self.assertTrue(cost["errors"])

    def test_bad_run_ids_are_skipped_not_raised(self) -> None:
        """Мусорный id: fail-soft skip, без ValueError/TypeError и усечения."""
        for bad in ("abc", "\ud800", [1], {"x": 1}, 1.5, True, "9" * 5000):
            with self.subTest(run_id=bad):
                gh = self.cost_gh(
                    [dict(RUN_TODAY, id=bad)],
                    artifacts={1: [{"id": 11, "name": "harness-output"}]},
                    zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
                )
                cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
                self.assertEqual(cost["rows"], [])
                self.assertEqual(gh.downloaded, [])

    def test_overlong_run_id_is_skipped_before_str(self) -> None:
        """F1/F3: id длиннее 20 цифр не доходит до f-string (int→str limit)."""
        for bad in (10 ** 5000, -(10 ** 5000), "9" * 21, "9" * 4300):
            key = int(bad) if isinstance(bad, str) else bad
            size = len(bad) if isinstance(bad, str) else bad.bit_length()
            with self.subTest(kind=type(bad).__name__, size=size):
                gh = self.cost_gh(
                    [dict(RUN_TODAY, id=bad)],
                    # Артефакт есть: без отсечения id дошёл бы до
                    # f"cost-{run_id}-" и упал на лимите цифр int→str.
                    artifacts={key: [{"id": 11, "name": "harness-output"}]},
                    zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
                )
                cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
                self.assertEqual(cost["rows"], [])
                self.assertEqual(cost["errors"], [])
                self.assertEqual(gh.downloaded, [])

    def test_run_id_at_digit_cap_is_accepted(self) -> None:
        """20 цифр — ещё id; отсекаем строго длиннее."""
        run_id = int("9" * 20)
        gh = self.cost_gh(
            [dict(RUN_TODAY, id=run_id)],
            artifacts={run_id: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual([row["run_id"] for row in cost["rows"]], [run_id])

    def test_long_run_id_never_reaches_error_text(self) -> None:
        """F3: ~4.3 КБ цифр id не попадают в errors (id отсечён заранее)."""
        gh = self.cost_gh([dict(RUN_TODAY, id="9" * 4300)], artifacts_error=True)
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["errors"], [])

    def test_non_finite_totals_are_normalized(self) -> None:
        """F4: nan/inf в totals → счётчики 0, без ValueError/OverflowError."""
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        report = {
            "rows": [{
                "file": "usage-1.json", "route": "test",
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": 0.25, "cost_missing": False,
            }],
            "totals": {
                "api_calls": float("nan"), "input_tokens": float("inf"),
                "output_tokens": float("-inf"),
                "estimated_cost_usd": 0.25,
                "cost_unknown_count": float("inf"),
            },
        }
        with mock.patch.object(daily, "usage_aggregate", return_value=report):
            cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["api_calls"], 0)
        self.assertEqual(cost["input_tokens"], 0)
        self.assertEqual(cost["output_tokens"], 0)
        self.assertEqual(cost["cost_unknown_count"], 0)
        self.assertEqual(cost["estimated_cost_usd"], 0.25)

    def test_huge_totals_are_capped_and_json_safe(self) -> None:
        """F5: 10**5000 в totals: кап, рендер и allow_nan=False без исключений."""
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        huge = 10 ** 5000
        report = {
            "rows": [{
                "file": "usage-1.json", "route": "test",
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": 0.25, "cost_missing": False,
            }],
            "totals": {
                "api_calls": huge, "input_tokens": huge,
                "output_tokens": -huge, "estimated_cost_usd": 0.25,
                "cost_unknown_count": huge,
            },
        }
        with mock.patch.object(daily, "usage_aggregate", return_value=report):
            cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        # Кап и отсечка минуса: огромный int не доходит до int→str.
        self.assertEqual(cost["api_calls"], daily.COUNT_MAX)
        self.assertEqual(cost["input_tokens"], daily.COUNT_MAX)
        self.assertEqual(cost["output_tokens"], 0)
        self.assertEqual(cost["cost_unknown_count"], daily.COUNT_MAX)
        text = render_digest({"cost": cost}, date_iso="2026-12-08")
        self.assertIn("## Стоимость", text)
        # Рендер и сериализация не бросают ValueError на лимите цифр.
        json.dumps(cost, allow_nan=False)

    def test_real_usage_json_huge_int_is_fail_soft(self) -> None:
        """F5: реальный usage-json с гигантским числом не роняет collect_cost.

        400-значный int не влезает в float, 5001-значный литерал упирается в
        int→str лимит json.loads: usage.aggregate отсекает оба на уровне
        файла/поля (unknown, не 0). collect_cost при этом жив, цена прогона
        неизвестна (None), а не $0.
        """
        cases = {
            "float-overflow": {"api_calls": int("9" * 400)},
            "json-int-limit": '{"api_calls": ' + "9" * 5001 + "}",
        }
        for label, payload in cases.items():
            with self.subTest(case=label):
                gh = self.cost_gh(
                    [RUN_TODAY],
                    artifacts={501: [{"id": 11, "name": "harness-output"}]},
                    zips={11: make_usage_zip({"usage-1.json": payload})},
                )
                cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
                # Прогон жив в дайджесте, но цена честно неизвестна.
                self.assertEqual(cost["status"], "ok")
                self.assertEqual(len(cost["rows"]), 1)
                self.assertIsNone(cost["estimated_cost_usd"])
                self.assertEqual(cost["cost_unknown_count"], 1)
                self.assertEqual(cost["errors"], [])
                text = render_digest({"cost": cost}, date_iso="2026-12-08")
                self.assertIn("н/д", text)
                json.dumps(cost, allow_nan=False)

    def test_negative_cost_is_unknown(self) -> None:
        """F6: отрицательная цена — не known: н/д, а не $-1.0000."""
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({
                "usage-1.json": {"api_calls": 1, "estimated_cost_usd": -1},
            })},
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertIsNone(cost["estimated_cost_usd"])
        self.assertIsNone(cost["rows"][0]["estimated_cost_usd"])
        self.assertEqual(cost["cost_unknown_count"], 1)
        text = render_digest({"cost": cost}, date_iso="2026-12-08")
        self.assertNotIn("$-1", text)
        json.dumps(cost, allow_nan=False)

    def test_negative_unknown_count_is_zero(self) -> None:
        """F6: cost_unknown_count=-1 не доходит до рендера как «ещё прогоны»."""
        gh = self.cost_gh(
            [RUN_TODAY],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        report = {
            "rows": [{
                "file": "usage-1.json", "route": "test",
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": 0.25, "cost_missing": False,
            }],
            "totals": {
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": 0.25, "cost_unknown_count": -1,
            },
        }
        with mock.patch.object(daily, "usage_aggregate", return_value=report):
            cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual(cost["cost_unknown_count"], 0)
        text = render_digest({"cost": cost}, date_iso="2026-12-08")
        self.assertNotIn("нижняя граница", text)
        json.dumps(cost, allow_nan=False)

    def test_broken_zip_member_is_run_error_not_crash(self) -> None:
        """NIT: битый deflate/зашифрованный член zip → ошибка прогона, не падение."""
        cases = {
            "corrupt-deflate": make_corrupt_deflate_zip(),
            "encrypted-flag": make_encrypted_flag_zip(),
        }
        for label, payload in cases.items():
            with self.subTest(case=label):
                gh = self.cost_gh(
                    [RUN_TODAY],
                    artifacts={501: [{"id": 11, "name": "harness-output"}]},
                    zips={11: payload},
                )
                cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
                self.assertEqual(cost["status"], "error")
                self.assertEqual(cost["rows"], [])
                self.assertTrue(cost["errors"])
                text = render_digest({"cost": cost}, date_iso="2026-12-08")
                self.assertIn("н/д", text)
                json.dumps(cost, allow_nan=False)

    def test_non_positive_run_id_is_skipped(self) -> None:
        """NIT: 0/отрицательный id не id прогона: skip без скачивания."""
        for bad in (0, -5):
            with self.subTest(run_id=bad):
                gh = self.cost_gh(
                    [dict(RUN_TODAY, id=bad)],
                    artifacts={bad: [{"id": 11, "name": "harness-output"}]},
                    zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
                )
                cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
                self.assertEqual(cost["rows"], [])
                self.assertEqual(gh.downloaded, [])

    def test_zero_string_run_id_is_not_an_id(self) -> None:
        """NIT: "0"/"00" — тот же не-id, что int 0, а не прогон 0."""
        for bad in ("0", "00"):
            with self.subTest(run_id=bad):
                gh = self.cost_gh(
                    [dict(RUN_TODAY, id=bad)],
                    artifacts={0: [{"id": 11, "name": "harness-output"}]},
                    zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
                )
                cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
                self.assertEqual(cost["rows"], [])
                self.assertEqual(gh.downloaded, [])

    def test_digit_string_run_id_is_accepted(self) -> None:
        gh = self.cost_gh(
            [dict(RUN_TODAY, id="501")],
            artifacts={501: [{"id": 11, "name": "harness-output"}]},
            zips={11: make_usage_zip({"usage-1.json": USAGE_RICH})},
        )
        cost = daily.collect_cost(gh, "o/work", now=FROZEN_NOW)
        self.assertEqual([row["run_id"] for row in cost["rows"]], [501])



class RenderCostRobustnessTest(unittest.TestCase):
    """T64: секция «Стоимость» честна к огромным/нечисловым значениям."""

    def test_non_finite_unknown_count_renders(self) -> None:
        """F4: подменённый cost_unknown_count=inf не роняет рендер."""
        text = render_digest({
            "cost": {"status": "ok", "rows": [{
                "run_id": 501, "name": "test-user", "created_at": "2026-12-08T05:00:00Z",
                "api_calls": 3, "input_tokens": 1000, "output_tokens": 200,
                "estimated_cost_usd": 0.25, "cost_unknown_count": 0,
            }], "estimated_cost_usd": 0.25,
                "cost_unknown_count": float("inf")},
        }, date_iso="2026-12-08")
        self.assertIn("Всего: $0.2500", text)

    def test_render_survives_huge_ints(self) -> None:
        """F5: любые int в cost-словаре не роняют _cost_section/_cell."""
        huge = 10 ** 5000
        text = render_digest({
            "cost": {
                "status": "ok", "repo": huge, "window_hours": huge,
                "since": huge, "runs_in_window": huge, "runs_scanned": huge,
                "rows": [{
                    "run_id": huge, "name": huge, "created_at": huge,
                    "api_calls": huge, "input_tokens": huge,
                    "output_tokens": huge, "estimated_cost_usd": huge,
                }],
                "estimated_cost_usd": huge,
                "cost_unknown_count": -1,
            },
        }, date_iso="2026-12-08")
        self.assertIn("## Стоимость", text)
        self.assertIn("Всего: н/д", text)

    def test_negative_zero_cost_is_canonicalized(self) -> None:
        """NIT: -0.0 проходит >= 0, но рендерится «-0.0000»; канонизируем в 0.0."""
        self.assertEqual(repr(daily._finite_cost(-0.0)), "0.0")
        text = render_digest({
            "cost": {
                "status": "ok",
                "rows": [{
                    "run_id": 501, "name": "test-user",
                    "created_at": "2026-12-08T05:00:00Z", "api_calls": 1,
                    "input_tokens": 10, "output_tokens": 5,
                    "estimated_cost_usd": -0.0, "cost_unknown_count": 0,
                }],
                "estimated_cost_usd": -0.0, "cost_unknown_count": 0,
            },
        }, date_iso="2026-12-08")
        self.assertIn("$0.0000", text)
        self.assertNotIn("-0.0000", text)

    def test_huge_finite_cost_renders_exponent_not_300_digits(self) -> None:
        """NIT #4: 1e300 рендерится экспонентой, а не 300+ цифрами."""
        text = render_digest({
            "cost": {
                "status": "ok",
                "rows": [{
                    "run_id": 501, "name": "test-user",
                    "created_at": "2026-12-08T05:00:00Z", "api_calls": 1,
                    "input_tokens": 10, "output_tokens": 5,
                    "estimated_cost_usd": 1e300, "cost_unknown_count": 0,
                }],
                "estimated_cost_usd": 1e300, "cost_unknown_count": 0,
            },
        }, date_iso="2026-12-08")
        self.assertIn("1.0000e+300", text)
        self.assertNotIn("0" * 100, text)

    def test_negative_cost_is_unknown(self) -> None:
        """Low-1: мутация `and result >= 0` в _finite_cost не выживает."""
        for value in (-1, -0.5, -1e300, float("-inf")):
            with self.subTest(value=value):
                self.assertIsNone(daily._finite_cost(value))

    def test_cell_container_with_huge_int_is_fail_soft(self) -> None:
        """NIT: str([10**5000]) упирается в int→str лимит; _cell не падает."""
        self.assertEqual(daily._cell([10 ** 5000]), "…")
        self.assertEqual(daily._cell([1, 2]), "[1, 2]")


class NormalizeRunIdTest(unittest.TestCase):
    """F6: run_id для harness-event ограничен той же длиной, что id прогонов."""

    def test_overlong_run_id_is_dropped(self) -> None:
        for value in ("9" * 21, "9" * 5000, 10 ** 5000, -(10 ** 5000)):
            with self.subTest(kind=type(value).__name__):
                self.assertEqual(daily._normalize_run_id(value), "")

    def test_cap_length_is_accepted_and_normalized(self) -> None:
        self.assertEqual(daily._normalize_run_id("9" * 20), "9" * 20)
        self.assertEqual(daily._normalize_run_id("000123"), "123")
        self.assertEqual(daily._normalize_run_id(123), "123")

    def test_overlong_run_id_omitted_from_payload(self) -> None:
        payload = daily.integration_payload(
            "daily_digest", "t", run_id="9" * 5000
        )
        self.assertNotIn("run_id", payload)
        self.assertTrue(payload["id"])

class DailyFuzzHardeningTest(unittest.TestCase):
    """Info-находки фаззинга PR #374: мусорные значения не роняют daily."""

    def test_usd_non_finite_and_huge_are_unknown(self) -> None:
        """nan/inf/10**5000 -> «н/д»: без «nan»/«inf» и без OverflowError."""
        for value in (float("nan"), float("inf"), float("-inf"), 10 ** 5000, "abc", None):
            with self.subTest(kind=type(value).__name__):
                self.assertEqual(daily._usd(value), "н/д")
        # Обычные и большие конечные цены рендерятся как раньше.
        self.assertEqual(daily._usd(0.25), "0.2500")
        self.assertEqual(daily._usd(1e300), "1.0000e+300")

    def test_integration_event_id_huge_run_id_does_not_raise(self) -> None:
        """Огромный run_id не бросает int→str ValueError и равен пустому."""
        empty = daily.integration_event_id("daily_digest", "u", "")
        for value in (10 ** 5000, -(10 ** 5000), "9" * 5000):
            with self.subTest(kind=type(value).__name__):
                event_id = daily.integration_event_id("daily_digest", "u", value)
                self.assertTrue(event_id.startswith("sha256:"))
                self.assertEqual(event_id, empty)
        payload = daily.integration_payload("daily_digest", "t", run_id=10 ** 5000)
        self.assertNotIn("run_id", payload)
        self.assertTrue(payload["id"])

    def test_render_survives_garbage_fields(self) -> None:
        """backlog.count/canary.additions/active_issues[].number/runs[] не падают."""
        huge = 10 ** 5000
        digest = {
            "backlog": {"count": huge},
            "active_issues": [
                {"number": float("inf"), "title": "x"},
                {"number": "abc"},
            ],
            "runs": [{"created_at": huge}, 10 ** 5000],
            "canary": {"additions": float("inf")},
        }
        text = render_digest(digest, date_iso="2026-12-08")
        self.assertIn("## Очередь", text)
        self.assertIn("## Канареечный вопрос недели", text)
        # Не-dict контейнеры тоже не роняют рендер.
        text = render_digest(
            {"backlog": [1], "runs": {"a": 1}, "canary": [1]}, date_iso="2026-12-08"
        )
        self.assertIn("# Дневной дайджест 2026-12-08", text)

    def test_render_survives_garbage_list_items(self) -> None:
        """Не-dict элементы списков digest не роняют render_digest.

        Находки фаззинга #374: мусор внутри backlog.items/titles,
        active_issues, failed_issues, failed_closed_issues, outcomes,
        projects, test_user, canary.additions_items и canary.error.
        Значимые dict-элементы при этом не теряются, а allow_nan=False
        проходит по отрендеренному тексту.
        """
        huge = 10 ** 5000
        junk = [huge, float("nan"), None]
        cases: dict[str, tuple[dict, str]] = {
            "backlog-items": (
                {"backlog": {"items": junk + [{"number": 5, "title": "живая очередь"}]}},
                "- #5 живая очередь",
            ),
            "backlog-titles": (
                {"backlog": {"titles": junk + ["строка очереди"]}},
                "- строка очереди",
            ),
            "active-issues": (
                {"active_issues": junk + [{"number": 3, "title": "активная"}]},
                "- #3 активная",
            ),
            "failed-issues": (
                {"failed_issues": junk + [{"number": 4, "title": "провал"}]},
                "- #4 провал",
            ),
            "failed-closed-issues": (
                {"failed_closed_issues": junk + [{"number": 6, "title": "закрытый провал"}]},
                "- #6 закрытый провал",
            ),
            "outcomes": (
                {"outcomes": junk + [{
                    "number": 7, "status": "done", "summary": "итог дня",
                    "closed_at": "2026-12-08T00:00:00Z",
                }]},
                "| 7 | done | итог дня |",
            ),
            "projects": (
                {"projects": junk + [{
                    "alias": "live-proj", "live_url": "https://x",
                    "last_run": "daily", "status": "ok",
                }]},
                "| live-proj | https://x | daily | ok |",
            ),
            "test-user": (
                {"test_user": junk + [{
                    "project": "proj-x", "verdict": "ok",
                    "mismatches": 0, "tasks": 2, "date": "2026-12-08",
                }]},
                "| proj-x | ok | 0 | 2 | 2026-12-08 |",
            ),
            "canary-additions": (
                {"canary": {"additions_items": junk + [{"number": 9, "title": "новая"}]}},
                "- новая #9 новая",
            ),
            "canary-error": (
                {"canary": {"status": "error", "error": huge}},
                "нет данных (…)",
            ),
        }
        for name, (digest, marker) in cases.items():
            with self.subTest(case=name):
                text = render_digest(digest, date_iso="2026-12-08")
                self.assertIn(marker, text)
                json.dumps(text, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
