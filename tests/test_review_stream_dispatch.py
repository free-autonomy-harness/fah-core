"""Выбор потока ревью при dispatch meta-review (канон T43/UVA-12).

Покрываются: выбор по ФАКТИЧЕСКИ занятым id из lease-check-runs (без
count-аппроксимаций), lowest free, исчерпание потоков НЕ маскируется
(dispatch без stream-полей), fail-soft при ошибке API, поля payload и
интеграция в dispatch_kernel_merge / harness_edit.
"""
from __future__ import annotations

import os
import unittest
import datetime as dt
from unittest import mock

from scripts.review_stream_dispatch import (
    REVIEW_STREAM_COUNT,
    list_busy_review_streams,
    select_review_stream,
    stream_payload_fields,
)
from publish import run as publish_run


def _lease_row(lease_id: int, stream: int, *, age_seconds: float = 0.0) -> dict:
    created = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=age_seconds)
    return {
        "id": lease_id,
        "name": "meta-review-stream-lease",
        "status": "in_progress",
        "created_at": created.isoformat().replace("+00:00", "Z"),
        # Live API check-runs: заголовок вложен в output.title.
        "output": {"title": f"stream={stream}"},
        "external_id": "run",
    }


class FakeVerifyGH:
    """GitHub-фейк: lease-check-runs на anchor-коммите fah-verify."""

    def __init__(self, runs: list[dict] | Exception | None = None) -> None:
        self.runs = runs if runs is not None else []
        self.gets: list[str] = []

    def get(self, path: str) -> dict:
        self.gets.append(path)
        if isinstance(self.runs, Exception):
            raise self.runs
        status = "in_progress" if "status=in_progress" in path else "queued"
        return {
            "check_runs": [r for r in self.runs if r["status"] == status],
            "total_count": 0,
        }


class ListBusyStreamsTest(unittest.TestCase):
    def test_busy_ids_from_actual_leases(self) -> None:
        gh = FakeVerifyGH([_lease_row(100, 1), _lease_row(101, 3)])
        self.assertEqual(list_busy_review_streams(gh, "o/fah-verify"), [1, 3])
        self.assertIn("/commits/", gh.gets[0])
        self.assertIn("check_name=meta-review-stream-lease", gh.gets[0])

    def test_stream_is_read_from_output_title_only(self) -> None:
        # Live-форма API: заголовок в output.title. Top-level title
        # (старая неверная форма) поток не занимает.
        flat = _lease_row(100, 1)
        flat["title"] = flat.pop("output")["title"]
        self.assertEqual(list_busy_review_streams(FakeVerifyGH([flat]), "o/fah-verify"), [])
        broken = _lease_row(101, 2)
        broken["output"] = "stream=2"
        self.assertEqual(
            list_busy_review_streams(FakeVerifyGH([broken]), "o/fah-verify"), []
        )

    def test_lease_listing_requests_filter_all(self) -> None:
        # Дефолт check-runs API — filter=latest: одновременные lease'ы с
        # одинаковым именем были бы спрятаны. Параметр обязан уходить.
        gh = FakeVerifyGH([])
        list_busy_review_streams(gh, "o/fah-verify")
        self.assertEqual(len(gh.gets), 2)
        for path in gh.gets:
            self.assertIn("filter=all", path)
            self.assertIn("per_page=100", path)

    def test_lease_listing_walks_pages_until_short_page(self) -> None:
        # Полная страница (100) не предел: листинг идёт дальше и собирает
        # lease'ы со следующей страницы.
        class PagedGH(FakeVerifyGH):
            def get(self, path: str) -> dict:  # type: ignore[override]
                self.gets.append(path)
                if "status=in_progress" not in path:
                    return {"check_runs": [], "total_count": 0}
                if "&page=1" in path:
                    return {
                        "check_runs": [_lease_row(i, 1) for i in range(100)],
                        "total_count": 101,
                    }
                return {"check_runs": [_lease_row(200, 2)], "total_count": 101}

        gh = PagedGH()
        self.assertEqual(list_busy_review_streams(gh, "o/fah-verify"), [1, 2])
        self.assertEqual(sum("page=2" in path for path in gh.gets), 1)

    def test_completed_and_stale_leases_do_not_hold_capacity(self) -> None:
        stale = _lease_row(102, 2, age_seconds=10_000)
        stale["status"] = "completed"
        gh = FakeVerifyGH([stale, _lease_row(103, 1)])
        self.assertEqual(list_busy_review_streams(gh, "o/fah-verify"), [1])

    def test_api_error_returns_none(self) -> None:
        gh = FakeVerifyGH(RuntimeError("boom"))
        self.assertIsNone(list_busy_review_streams(gh, "o/fah-verify"))

    def test_unexpected_payload_returns_none(self) -> None:
        class Weird(FakeVerifyGH):
            def get(self, path: str):  # type: ignore[override]
                super().get(path)
                return "not-a-dict"

        self.assertIsNone(list_busy_review_streams(Weird(), "o/fah-verify"))


class SelectReviewStreamTest(unittest.TestCase):
    def test_no_active_leases_picks_stream1(self) -> None:
        gh = FakeVerifyGH([])
        self.assertEqual(select_review_stream(gh, "o/fah-verify"), (1, [], "2,3,4"))

    def test_lowest_free_by_actual_busy_ids(self) -> None:
        # Заняты 1 и 3 → свободный lowest = 2 (не по счётчику прогонов).
        gh = FakeVerifyGH([_lease_row(100, 1), _lease_row(101, 3)])
        self.assertEqual(select_review_stream(gh, "o/fah-verify"), (2, [1, 3], "1,3,4"))

    def test_exhaustion_is_not_masked(self) -> None:
        # Канон UVA-12: все потоки заняты — dispatcher не маскирует:
        # dispatch без stream-полей, ревьюер даст явную capacity-ошибку.
        gh = FakeVerifyGH(
            [
                _lease_row(100, 1),
                _lease_row(101, 2),
                _lease_row(102, 3),
                _lease_row(103, 4),
            ]
        )
        self.assertEqual(
            select_review_stream(gh, "o/fah-verify"), (None, [1, 2, 3, 4], None)
        )

    def test_api_error_fails_soft_without_stream(self) -> None:
        gh = FakeVerifyGH(RuntimeError("boom"))
        self.assertEqual(
            select_review_stream(gh, "o/fah-verify"), (None, None, None)
        )

    def test_stream_count_matches_owner_scheme(self) -> None:
        # Схема владельца: четыре потока (1: minimax→glm, 2: inkling→mistral,
        # 3: kimi, 4: subq/subq-savant-1.4). Источник правды — fah-verify
        # review_streams.
        self.assertEqual(REVIEW_STREAM_COUNT, 4)


class StreamPayloadFieldsTest(unittest.TestCase):
    def test_fields_when_selected(self) -> None:
        self.assertEqual(
            stream_payload_fields(2, [1], "1,3,4"),
            {
                "stream": 2,
                "fallback_streams": "1,3,4",
                "assumed_busy": "1",
            },
        )

    def test_empty_when_not_selected(self) -> None:
        self.assertEqual(stream_payload_fields(None, None, None), {})


class DispatchKernelMergeStreamTest(unittest.TestCase):
    """Интеграция выбора потока в kernel auto-merge dispatch."""

    @staticmethod
    def _target_api(head_sha: str) -> mock.Mock:
        """target_api с валидным PR payload для pre-dispatch head-sync guard."""
        api = mock.Mock()
        api.get_pull.return_value = {
            "state": "open",
            "head": {"ref": "harness/issue-7", "sha": head_sha},
        }
        return api

    def test_payload_carries_stream_metadata_when_selection_works(self) -> None:
        class VerifyClient:
            def __init__(self) -> None:
                self.payloads: list[dict] = []

            def get(self, path: str) -> dict:
                # Активная lease на потоке 1 → dispatcher берёт поток 2.
                return {
                    "check_runs": [_lease_row(100, 1)],
                    "total_count": 0,
                }

            def post(self, path: str, data: dict) -> None:
                self.payloads.append(data)

        verify = VerifyClient()
        manage = mock.Mock()
        # main: give-up guard читает live-labels issue до dispatch.
        core = mock.Mock()
        core.get_issue.return_value = {"number": 7, "labels": []}

        pr = {"number": 59, "html_url": "https://github.com/o/fah-core/pull/59"}
        with mock.patch.dict(
            os.environ,
            {
                "VERIFY_REPO": "o/verify",
                "VERIFY_TOKEN": "verify-token",
                "MANAGE_TOKEN": "manage-token",
                "HARNESS_MANAGE_REPO": "o/fah-manage-settings",
            },
            clear=True,
        ), mock.patch.object(
            publish_run, "GitHub", side_effect=lambda token: verify if token == "verify-token" else manage
        ), mock.patch.object(
            publish_run, "upsert_progress"
        ):
            ok = publish_run.dispatch_kernel_merge(
                core,
                self._target_api("a" * 40),
                "o/fah-core",
                7,
                target_repo="o/fah-core",
                pr=pr,
                head="a" * 40,
                approval_paths=["publish/run.py"],
                run_url="https://run/1",
            )
        self.assertTrue(ok)
        payload = verify.payloads[0]["client_payload"]
        self.assertEqual(payload["stream"], 2)
        self.assertEqual(payload["assumed_busy"], "1")
        self.assertEqual(payload["fallback_streams"], "1,3,4")
        self.assertEqual(payload["head_sha"], "a" * 40)

    def test_payload_has_no_stream_fields_when_selection_fails(self) -> None:
        class VerifyClient:
            def get(self, path: str) -> dict:
                raise RuntimeError("api down")

            def post(self, path: str, data: dict) -> None:
                self.payload = data

        verify = VerifyClient()
        manage = mock.Mock()
        # main: give-up guard читает live-labels issue до dispatch.
        core = mock.Mock()
        core.get_issue.return_value = {"number": 7, "labels": []}
        pr = {"number": 59, "html_url": "https://github.com/o/fah-core/pull/59"}
        with mock.patch.dict(
            os.environ,
            {
                "VERIFY_REPO": "o/verify",
                "VERIFY_TOKEN": "verify-token",
                "MANAGE_TOKEN": "manage-token",
                "HARNESS_MANAGE_REPO": "o/fah-manage-settings",
            },
            clear=True,
        ), mock.patch.object(
            publish_run, "GitHub", side_effect=lambda token: verify if token == "verify-token" else manage
        ), mock.patch.object(
            publish_run, "upsert_progress"
        ):
            ok = publish_run.dispatch_kernel_merge(
                core,
                self._target_api("a" * 40),
                "o/fah-core",
                7,
                target_repo="o/fah-core",
                pr=pr,
                head="a" * 40,
                approval_paths=["publish/run.py"],
                run_url="https://run/1",
            )
        self.assertTrue(ok)
        payload = verify.payload["client_payload"]
        self.assertNotIn("stream", payload)
        self.assertNotIn("fallback_streams", payload)
        self.assertNotIn("assumed_busy", payload)
        # kernel-merge dispatch не зависит от выбора потока.
        manage.post.assert_called_once()


class HarnessEditStreamTest(unittest.TestCase):
    """meta-edit dispatch несёт stream metadata при рабочем выборе."""

    def test_dispatch_payload_carries_stream(self) -> None:
        from scripts import harness_edit

        class VerifyClient:
            def __init__(self) -> None:
                self.payloads: list[dict] = []

            def get(self, path: str) -> dict:
                return {"check_runs": [], "total_count": 0}

            def post(self, path: str, data: dict) -> None:
                self.payloads.append(data)

        verify = VerifyClient()
        with mock.patch.object(harness_edit, "GitHub", return_value=verify):
            status = harness_edit.dispatch_meta_review(
                verify_repo="owner/fah-verify",
                verify_token="verify-token",
                work_repo="owner/fah-work",
                pr_number=7,
                head_sha="b" * 40,
            )
        self.assertEqual(status, "dispatched")
        payload = verify.payloads[0]["client_payload"]
        # Нет активных lease → поток 1 (minimax → glm).
        self.assertEqual(payload["stream"], 1)
        self.assertEqual(payload["fallback_streams"], "2,3,4")


class PremergeGateStreamTest(unittest.TestCase):
    """Интеграция выбора потока в premerge_gate.dispatch_and_wait_meta_review."""

    HEAD = "c" * 40

    def _fresh_run(self) -> dict:
        return {
            "id": 501,
            "name": "meta-review",
            "head_sha": self.HEAD,
            "status": "completed",
            "conclusion": "success",
            "details_url": "https://github.com/o/fah-verify/actions/runs/1/job/2",
            "app": {"id": 4242},
        }

    def _dispatch(self, verify) -> dict:
        from scripts import premerge_gate

        fresh = self._fresh_run()

        class TargetAPI:
            def __init__(self) -> None:
                self.calls = 0

            def check_runs(self, repo: str, head_sha: str) -> list[dict]:
                self.calls += 1
                return [] if self.calls == 1 else [fresh]

        with mock.patch.object(premerge_gate, "GitHub", return_value=verify):
            return premerge_gate.dispatch_and_wait_meta_review(
                TargetAPI(),
                "o/fah-verify",
                "verify-token",
                "o/fah-core",
                309,
                self.HEAD,
                timeout=5,
                poll=1,
                reviewer_app_id=4242,
                issue_repo="o/fah-core",
                issue_number=309,
                head_ref="harness/issue-309",
            )

    def test_payload_carries_stream_metadata(self) -> None:
        class VerifyClient:
            def __init__(self) -> None:
                self.payloads: list[dict] = []

            def get(self, path: str) -> dict:
                # Активная lease на потоке 1 → dispatcher берёт поток 2.
                return {"check_runs": [_lease_row(100, 1)], "total_count": 0}

            def post(self, path: str, data: dict) -> None:
                self.payloads.append(data)

        verify = VerifyClient()
        run = self._dispatch(verify)
        self.assertEqual(run["id"], 501)
        payload = verify.payloads[0]["client_payload"]
        self.assertEqual(payload["stream"], 2)
        self.assertEqual(payload["assumed_busy"], "1")
        self.assertEqual(payload["fallback_streams"], "1,3,4")
        self.assertEqual(payload["head_sha"], self.HEAD)

    def test_payload_has_no_stream_fields_on_api_error(self) -> None:
        class VerifyClient:
            def __init__(self) -> None:
                self.payloads: list[dict] = []

            def get(self, path: str) -> dict:
                raise RuntimeError("api down")

            def post(self, path: str, data: dict) -> None:
                self.payloads.append(data)

        verify = VerifyClient()
        run = self._dispatch(verify)
        self.assertEqual(run["id"], 501)
        payload = verify.payloads[0]["client_payload"]
        for field in ("stream", "fallback_streams", "assumed_busy"):
            self.assertNotIn(field, payload)

    def test_unexpected_selection_error_is_fail_closed(self) -> None:
        # Нит ревью: select_review_stream внутри try dispatch'а — неожиданное
        # исключение обязано стать HarnessError, а dispatch не уйти.
        from scripts import premerge_gate

        class TargetAPI:
            def check_runs(self, repo: str, head_sha: str) -> list[dict]:
                return []

        verify = mock.Mock()
        with mock.patch.object(
            premerge_gate, "select_review_stream", side_effect=RuntimeError("boom")
        ), mock.patch.object(premerge_gate, "GitHub", return_value=verify):
            with self.assertRaises(premerge_gate.HarnessError):
                premerge_gate.dispatch_and_wait_meta_review(
                    TargetAPI(),
                    "o/fah-verify",
                    "verify-token",
                    "o/fah-core",
                    309,
                    self.HEAD,
                    timeout=5,
                    poll=1,
                    reviewer_app_id=4242,
                    issue_repo="o/fah-core",
                    issue_number=309,
                    head_ref="harness/issue-309",
                )
        verify.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
