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
        self.assertEqual(select_review_stream(gh, "o/fah-verify"), (1, [], "2,3"))

    def test_lowest_free_by_actual_busy_ids(self) -> None:
        # Заняты 1 и 3 → свободный lowest = 2 (не по счётчику прогонов).
        gh = FakeVerifyGH([_lease_row(100, 1), _lease_row(101, 3)])
        self.assertEqual(select_review_stream(gh, "o/fah-verify"), (2, [1, 3], "1,3"))

    def test_exhaustion_is_not_masked(self) -> None:
        # Канон UVA-12: все потоки заняты — dispatcher не маскирует:
        # dispatch без stream-полей, ревьюер даст явную capacity-ошибку.
        gh = FakeVerifyGH([_lease_row(100, 1), _lease_row(101, 2), _lease_row(102, 3)])
        self.assertEqual(select_review_stream(gh, "o/fah-verify"), (None, [1, 2, 3], None))

    def test_api_error_fails_soft_without_stream(self) -> None:
        gh = FakeVerifyGH(RuntimeError("boom"))
        self.assertEqual(
            select_review_stream(gh, "o/fah-verify"), (None, None, None)
        )

    def test_stream_count_matches_owner_scheme(self) -> None:
        # Схема владельца: три потока (1: minimax→glm, 2: inkling→mistral,
        # 3: kimi). Источник правды — fah-verify review_streams.
        self.assertEqual(REVIEW_STREAM_COUNT, 3)


class StreamPayloadFieldsTest(unittest.TestCase):
    def test_fields_when_selected(self) -> None:
        self.assertEqual(
            stream_payload_fields(2, [1], "1,3"),
            {
                "stream": 2,
                "fallback_streams": "1,3",
                "assumed_busy": "1",
            },
        )

    def test_empty_when_not_selected(self) -> None:
        self.assertEqual(stream_payload_fields(None, None, None), {})


class DispatchKernelMergeStreamTest(unittest.TestCase):
    """Интеграция выбора потока в kernel auto-merge dispatch."""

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
                mock.Mock(),
                mock.Mock(),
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
        self.assertEqual(payload["fallback_streams"], "1,3")
        self.assertEqual(payload["head_sha"], "a" * 40)

    def test_payload_has_no_stream_fields_when_selection_fails(self) -> None:
        class VerifyClient:
            def get(self, path: str) -> dict:
                raise RuntimeError("api down")

            def post(self, path: str, data: dict) -> None:
                self.payload = data

        verify = VerifyClient()
        manage = mock.Mock()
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
                mock.Mock(),
                mock.Mock(),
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
        self.assertEqual(payload["fallback_streams"], "2,3")


if __name__ == "__main__":
    unittest.main()
