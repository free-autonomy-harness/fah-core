"""Operator trigger ``core / give-up`` (#200 slice 1): reachability + actor gate.

До этого среза ``give_up_issue`` вызывался только из ``record_stagnation`` —
доверенного ручного пути не существовало. Здесь фиксируется контракт нового
workflow: только main, только ``HARNESS_OPERATOR``, inputs issue+reason, и
CLI ``scripts/give_up.py`` гейтит повторно до создания GitHub клиента.
"""
from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows" / "give-up.yml"
PUBLISH_WF = ROOT / ".github" / "workflows" / "publish.yml"

from scripts import give_up  # noqa: E402
from publish import run as publish_run  # noqa: E402
from scripts.common import GIVE_UP_LABEL  # noqa: E402


class GiveUpWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.doc = yaml.safe_load(WF.read_text(encoding="utf-8"))
        self.on = self.doc.get("on", self.doc.get(True, {}))
        self.job = self.doc["jobs"]["give-up"]
        self.steps = self.job["steps"]

    def _step(self, name: str) -> dict:
        return next(s for s in self.steps if s.get("name") == name)

    def test_only_workflow_dispatch_with_issue_and_reason(self) -> None:
        self.assertEqual(set(self.on), {"workflow_dispatch"})
        inputs = self.on["workflow_dispatch"]["inputs"]
        self.assertTrue(inputs["issue"]["required"])
        self.assertTrue(inputs["reason"]["required"])
        self.assertIn("expected_head_sha", inputs)

    def test_job_if_ref_main_and_actor_gate(self) -> None:
        job_if = str(self.job["if"])
        self.assertIn("github.ref == 'refs/heads/main'", job_if)
        self.assertIn("vars.HARNESS_OPERATOR != ''", job_if)
        self.assertIn("github.actor == vars.HARNESS_OPERATOR", job_if)

    def test_actor_gate_is_first_step_before_checkout_and_token(self) -> None:
        first = self.steps[0]
        self.assertEqual(first.get("name"), "Actor gate")
        self.assertEqual(first["env"]["ACTOR"], "${{ github.actor }}")
        self.assertEqual(first["env"]["HARNESS_OPERATOR"], "${{ vars.HARNESS_OPERATOR }}")
        self.assertIn('[ -z "$HARNESS_OPERATOR" ]', first["run"])
        self.assertIn('[ "$ACTOR" != "$HARNESS_OPERATOR" ]', first["run"])
        names = [str(s.get("name") or s.get("uses") or "") for s in self.steps]
        gate_idx = names.index("Actor gate")
        checkout_idx = next(i for i, s in enumerate(self.steps) if "uses" in s and "checkout" in s["uses"])
        token_idx = next(i for i, s in enumerate(self.steps) if "create-github-app-token" in str(s.get("uses", "")))
        self.assertLess(gate_idx, checkout_idx)
        self.assertLess(gate_idx, token_idx)

    def test_checkout_is_main_and_pin_checked_with_git(self) -> None:
        checkout = next(s for s in self.steps if "checkout" in str(s.get("uses", "")))
        self.assertEqual(checkout["with"]["ref"], "main")
        pin = self._step("Head pin gate")
        self.assertIn("git rev-parse HEAD", pin["run"])
        self.assertIn("EXPECTED_HEAD_SHA", pin["run"])

    def test_no_input_interpolation_in_run_scripts(self) -> None:
        for step in self.steps:
            self.assertNotIn("${{ inputs.", str(step.get("run") or ""), step.get("name"))

    def test_final_step_calls_give_up_cli_via_env(self) -> None:
        step = self._step("Give up issue")
        self.assertIn("scripts/give_up.py", step["run"])
        self.assertEqual(step["env"]["GIVE_UP_ISSUE"], "${{ inputs.issue }}")
        self.assertEqual(step["env"]["GIVE_UP_REASON"], "${{ inputs.reason }}")
        self.assertEqual(step["env"]["HARNESS_OPERATOR"], "${{ vars.HARNESS_OPERATOR }}")
        self.assertNotIn("${{ inputs.", step["run"])

    def test_token_scoped_to_this_repo(self) -> None:
        token = next(s for s in self.steps if "create-github-app-token" in str(s.get("uses", "")))
        self.assertEqual(token.get("id"), "app")
        self.assertEqual(
            token["with"]["repositories"], "${{ github.event.repository.name }}"
        )
        # Основной токен обязан остаться без permission-*: любой из них
        # сузил бы токен и сломал issues/variables, нужные самому give-up.
        self.assertEqual(
            [k for k in token["with"] if k.startswith("permission-")], []
        )

    def test_cancel_token_actions_write_only_on_cancel_candidates(self) -> None:
        # Slice 3: отдельный cancel-only токен — ровно Actions write и
        # ровно три репозитория-кандидата отмены slice 2, ничего лишнего.
        # Fail-soft: его неудача не должна ронять операторский give-up.
        cancel = next(s for s in self.steps if s.get("id") == "cancel-app")
        self.assertTrue(str(cancel.get("uses", "")).startswith("actions/create-github-app-token"))
        self.assertTrue(cancel.get("continue-on-error"))
        # A-39: repositories для cancel-токена строится шагом Resolve cancel
        # repo scope из fah.config.yml (canonical_repo), без литералов имён.
        self.assertEqual(
            cancel["with"]["repositories"],
            "${{ steps.cancel-scope.outputs.repositories }}",
        )
        scope_idx = next(
            i for i, s in enumerate(self.steps) if s.get("id") == "cancel-scope"
        )
        cancel_idx = self.steps.index(cancel)
        self.assertLess(scope_idx, cancel_idx)
        permissions = {
            k: v for k, v in cancel["with"].items() if k.startswith("permission-")
        }
        self.assertEqual(permissions, {"permission-actions": "write"})

    def test_give_up_step_receives_cancel_token_separately(self) -> None:
        step = self._step("Give up issue")
        self.assertEqual(step["env"]["GH_TOKEN"], "${{ steps.app.outputs.token }}")
        self.assertEqual(
            step["env"]["GIVE_UP_CANCEL_TOKEN"],
            "${{ steps.cancel-app.outputs.token }}",
        )


class GiveUpCliGateTest(unittest.TestCase):
    def test_operator_allowed_exact_match_only(self) -> None:
        self.assertTrue(give_up.operator_allowed("alice", "alice"))
        self.assertTrue(give_up.operator_allowed(" alice ", "alice"))
        self.assertFalse(give_up.operator_allowed("mallory", "alice"))
        self.assertFalse(give_up.operator_allowed("alice", ""))
        self.assertFalse(give_up.operator_allowed("", "alice"))
        self.assertFalse(give_up.operator_allowed(None, "alice"))
        self.assertFalse(give_up.operator_allowed("alice", None))

    def test_validate_head_pin(self) -> None:
        sha = "a" * 40
        give_up.validate_head_pin("", None)
        give_up.validate_head_pin(None, "whatever")
        give_up.validate_head_pin(sha, sha)
        with self.assertRaises(ValueError):
            give_up.validate_head_pin(sha, "b" * 40)
        with self.assertRaises(ValueError):
            give_up.validate_head_pin("ABC", sha)
        with self.assertRaises(ValueError):
            give_up.validate_head_pin("A" * 40, sha)

    def test_main_denies_non_operator_before_github_client(self) -> None:
        with mock.patch.object(give_up, "GitHub") as github_cls:
            code = give_up.main([
                "--issue", "9", "--reason", "stop",
                "--actor", "mallory", "--operator", "alice",
            ])
        self.assertEqual(code, 2)
        github_cls.assert_not_called()

    def test_main_denies_empty_operator_var(self) -> None:
        with mock.patch.dict(os.environ, {"HARNESS_OPERATOR": ""}, clear=False):
            with mock.patch.object(give_up, "GitHub") as github_cls:
                code = give_up.main([
                    "--issue", "9", "--reason", "stop",
                    "--actor", "alice", "--operator", "",
                ])
        self.assertEqual(code, 2)
        github_cls.assert_not_called()

    def test_main_rejects_blank_reason_and_bad_issue_before_client(self) -> None:
        with mock.patch.object(give_up, "GitHub") as github_cls:
            self.assertEqual(give_up.main([
                "--issue", "9", "--reason", "  ",
                "--actor", "alice", "--operator", "alice",
            ]), 2)
            self.assertEqual(give_up.main([
                "--issue", "0", "--reason", "stop",
                "--actor", "alice", "--operator", "alice",
            ]), 2)
            self.assertEqual(give_up.main([
                "--issue", "x", "--reason", "stop",
                "--actor", "alice", "--operator", "alice",
            ]), 2)
        github_cls.assert_not_called()

    def test_main_idempotent_when_give_up_already_set(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = {
            "number": 9,
            "labels": [{"name": GIVE_UP_LABEL}],
        }
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/core"}, clear=True),
            mock.patch.object(give_up, "GitHub", return_value=api),
            mock.patch.object(publish_run, "upsert_progress") as progress,
            mock.patch.object(publish_run, "release_slot_lease"),
        ):
            code = give_up.main([
                "--issue", "9", "--reason", "stop again",
                "--actor", "alice", "--operator", "alice",
            ])
        self.assertEqual(code, 0)
        api.comment.assert_not_called()
        api.add_labels.assert_not_called()
        progress.assert_not_called()

    def test_main_fails_when_label_not_confirmed_after_call(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = {"number": 9, "labels": []}
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/core"}, clear=True),
            mock.patch.object(give_up, "GitHub", return_value=api),
            mock.patch.object(give_up, "give_up_issue", return_value=1),
        ):
            code = give_up.main([
                "--issue", "9", "--reason", "stop",
                "--actor", "alice", "--operator", "alice",
            ])
        self.assertEqual(code, 1)


class PublishCancelTokenWorkflowTest(unittest.TestCase):
    """Slice 3: publish-путь получает cancel-токены, не расширяя прочие."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.doc = yaml.safe_load(PUBLISH_WF.read_text(encoding="utf-8"))
        cls.steps = cls.doc["jobs"]["publish"]["steps"]
        cls.by_id = {s.get("id"): s for s in cls.steps if s.get("id")}

    @staticmethod
    def _permissions(step: dict) -> dict:
        return {
            k: v for k, v in step["with"].items() if k.startswith("permission-")
        }

    def test_work_download_token_stays_read_only(self) -> None:
        # Артефактный токен не расширяем до write: для cancel — свой шаг.
        work = self.by_id["work-token"]
        self.assertEqual(self._permissions(work), {"permission-actions": "read"})
        self.assertEqual(
            work["with"]["repositories"], "${{ steps.target.outputs.work_name }}"
        )

    def test_work_cancel_token_actions_write_only_on_work_repo(self) -> None:
        cancel = self.by_id["work-cancel-token"]
        self.assertTrue(cancel.get("continue-on-error"))
        self.assertEqual(
            cancel["with"]["repositories"], "${{ steps.target.outputs.work_name }}"
        )
        self.assertEqual(
            self._permissions(cancel), {"permission-actions": "write"}
        )

    def test_core_token_not_extended_to_other_repos(self) -> None:
        core = self.by_id["core-token"]
        self.assertEqual(
            core["with"]["repositories"], "${{ github.event.repository.name }}"
        )
        self.assertEqual(self._permissions(core), {})

    def test_publish_step_receives_cancel_tokens_via_env(self) -> None:
        publish = next(s for s in self.steps if s.get("id") == "publish")
        env = publish["env"]
        self.assertEqual(
            env["WORK_CANCEL_TOKEN"], "${{ steps.work-cancel-token.outputs.token }}"
        )
        # Manage-токен уже был actions:write на manage-репо — теперь его
        # же специализированный клиент используется и для cancel.
        self.assertEqual(
            env["MANAGE_TOKEN"], "${{ steps.manage-token.outputs.token }}"
        )
        self.assertEqual(
            env["HARNESS_MANAGE_REPO"], "${{ steps.manage.outputs.repo }}"
        )
        self.assertEqual(
            env["CORE_TOKEN"], "${{ steps.core-token.outputs.token }}"
        )


class GiveUpCliCancelClientsTest(unittest.TestCase):
    """Slice 3: CLI строит cancel-клиенты только из cancel-токена."""

    def test_cancel_clients_cover_exactly_three_candidate_repos(self) -> None:
        made: list[str | None] = []

        def fake_github(token: str | None = None) -> str:
            made.append(token)
            return f"client:{token}"

        with (
            mock.patch.dict(
                os.environ, {"GIVE_UP_CANCEL_TOKEN": "cancel-token"}, clear=True
            ),
            mock.patch.object(give_up, "GitHub", side_effect=fake_github),
        ):
            clients = give_up.cancel_clients_for("o/core")

        # Имена work/manage берутся из fah.config.yml (роль), не литералами:
        # для owner "o" это канонические имена из конфига.
        from scripts.common import repo_full_for_owner
        self.assertEqual(
            clients,
            {
                "o/core": "client:cancel-token",
                repo_full_for_owner("o", "work"): "client:cancel-token",
                repo_full_for_owner("o", "manage"): "client:cancel-token",
            },
        )
        self.assertEqual(made, ["cancel-token"] * 3)

    def test_missing_cancel_token_means_no_clients_and_no_fallback(self) -> None:
        # GitHub("") молча подхватил бы GH_TOKEN основного потока —
        # пустой cancel-токен обязан давать None, а не клиент.
        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "main-token"}, clear=True),
            mock.patch.object(give_up, "GitHub") as github_cls,
        ):
            self.assertIsNone(give_up.cancel_clients_for("o/core"))
        github_cls.assert_not_called()

    def test_main_passes_cancel_clients_to_give_up_issue(self) -> None:
        api = mock.Mock()
        api.get_issue.return_value = {
            "number": 9,
            "labels": [{"name": GIVE_UP_LABEL}],
        }
        clients = {"o/fah-work": mock.Mock()}
        with (
            mock.patch.dict(
                os.environ,
                {
                    "GITHUB_REPOSITORY": "o/core",
                    "GIVE_UP_CANCEL_TOKEN": "cancel-token",
                },
                clear=True,
            ),
            mock.patch.object(give_up, "GitHub", return_value=api) as github_cls,
            mock.patch.object(give_up, "cancel_clients_for", return_value=clients) as build,
            mock.patch.object(give_up, "give_up_issue", return_value=1) as give_up_issue,
        ):
            code = give_up.main([
                "--issue", "9", "--reason", "stop",
                "--actor", "alice", "--operator", "alice",
            ])

        self.assertEqual(code, 0)
        build.assert_called_once_with("o/core")
        self.assertIs(give_up_issue.call_args.kwargs["cancel_clients"], clients)
        github_cls.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
