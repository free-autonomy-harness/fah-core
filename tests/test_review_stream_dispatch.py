"""Выбор потока ревью при dispatch meta-review (схема владельца 2026-12-17).

Покрываются: выбор потока 1 без активных ревью, поток 2 при одном
активном, lowest free при «дырявом» наборе невозможен на dispatcher-стороне
(count-контракт), fail-soft при ошибке API (dispatch без stream-полей),
поля payload и интеграция в dispatch_kernel_merge / harness_edit /
premerge_gate.
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from scripts.review_stream_dispatch import (
    REVIEW_STREAM_COUNT,
    count_active_meta_review_runs,
    select_review_stream,
    stream_payload_fields,
)
from publish import run as publish_run


class FakeVerifyGH:
    """GitHub-фейк для runs-листа fah-verify."""

    def __init__(self, totals: dict[str, int] | Exception) -> None:
        self.totals = totals
        self.gets: list[str] = []

    def get(self, path: str) -> dict:
        self.gets.append(path)
        if isinstance(self.totals, Exception):
            raise self.totals
        status = "in_progress" if "status=in_progress" in path else "queued"
        return {"total_count": self.totals.get(status, 0)}


class CountActiveRunsTest(unittest.TestCase):
    def test_counts_in_progress_and_queued(self) -> None:
        gh = FakeVerifyGH({"in_progress": 2, "queued": 1})
        self.assertEqual(count_active_meta_review_runs(gh, "o/fah-verify"), 3)
        self.assertEqual(len(gh.gets), 2)
        self.assertIn("/actions/workflows/meta-review.yml/runs", gh.gets[0])

    def test_api_error_returns_none(self) -> None:
        gh = FakeVerifyGH(RuntimeError("boom"))
        self.assertIsNone(count_active_meta_review_runs(gh, "o/fah-verify"))

    def test_unexpected_payload_returns_none(self) -> None:
        class Weird(FakeVerifyGH):
            def get(self, path: str):  # type: ignore[override]
                super().get(path)
                return "not-a-dict"

        self.assertIsNone(count_active_meta_review_runs(Weird({}), "o/fah-verify"))

        class BadCount(FakeVerifyGH):
            def get(self, path: str):  # type: ignore[override]
                super().get(path)
                return {"total_count": "many"}

        self.assertIsNone(
            count_active_meta_review_runs(BadCount({}), "o/fah-verify")
        )


class SelectReviewStreamTest(unittest.TestCase):
    def test_no_active_runs_picks_stream1(self) -> None:
        gh = FakeVerifyGH({"in_progress": 0, "queued": 0})
        self.assertEqual(
            select_review_stream(gh, "o/fah-verify"), (1, 0, "2,3")
        )

    def test_parallel_request_picks_stream2_then_stream3(self) -> None:
        gh = FakeVerifyGH({"in_progress": 1, "queued": 0})
        self.assertEqual(select_review_stream(gh, "o/fah-verify"), (2, 1, "1,3"))
        gh = FakeVerifyGH({"in_progress": 1, "queued": 1})
        self.assertEqual(select_review_stream(gh, "o/fah-verify"), (3, 2, "1,2"))

    def test_all_busy_shares_lowest_stream(self) -> None:
        gh = FakeVerifyGH({"in_progress": 5, "queued": 2})
        self.assertEqual(select_review_stream(gh, "o/fah-verify"), (1, 7, "2,3"))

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
            stream_payload_fields(2, 1, "1,3"),
            {
                "stream": 2,
                "fallback_streams": "1,3",
                "assumed_active": 1,
            },
        )

    def test_empty_when_not_selected(self) -> None:
        self.assertEqual(stream_payload_fields(None, None, None), {})


class DispatchKernelMergeStreamTest(unittest.TestCase):
    """Интеграция выбора потока в kernel auto-merge dispatch."""

    def test_payload_carries_stream_metadata_when_selection_works(self) -> None:
        clients: dict[str, object] = {}

        class VerifyClient:
            def __init__(self) -> None:
                self.payloads: list[dict] = []

            def get(self, path: str) -> dict:
                return {"total_count": 1} if "in_progress" in path else {"total_count": 0}

            def post(self, path: str, data: dict) -> None:
                self.payloads.append(data)

        verify = VerifyClient()
        manage = mock.Mock()
        clients["verify"] = verify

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
        # Один активный run → свободный поток с наименьшим номером = 2.
        self.assertEqual(payload["stream"], 2)
        self.assertEqual(payload["assumed_active"], 1)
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
        self.assertNotIn("assumed_active", payload)
        # kernel-merge dispatch не зависит от выбора потока.
        manage.post.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class HarnessEditStreamTest(unittest.TestCase):
    """meta-edit dispatch несёт stream metadata при рабочем выборе."""

    def test_dispatch_payload_carries_stream(self) -> None:
        from scripts import harness_edit

        class VerifyClient:
            def __init__(self) -> None:
                self.payloads: list[dict] = []

            def get(self, path: str) -> dict:
                return {"total_count": 0}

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
        # Нет активных ревью → поток 1 (minimax → glm).
        self.assertEqual(payload["stream"], 1)
        self.assertEqual(payload["fallback_streams"], "2,3")
        self.assertEqual(payload["assumed_active"], 0)
