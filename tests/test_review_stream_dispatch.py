"""Выбор потока ревью при dispatch meta-review (канон T43/UVA-12).

Покрываются: единый ``STREAM_ANCHOR`` и производные константы (pin),
выбор по ФАКТИЧЕСКИ занятым id из lease-check-runs (без
count-аппроксимаций), lowest free, исчерпание потоков НЕ маскируется
(dispatch без stream-полей), fail-soft при ошибке API, fail-closed на
мусорном payload, отсев неактивных lease и мусорных stream id, поля
payload и интеграция в dispatch_kernel_merge / harness_edit /
premerge_gate.
"""
from __future__ import annotations

import os
import unittest
import datetime as dt
from unittest import mock

from scripts.common import HarnessError
from scripts.review_stream_dispatch import (
    LEASE_ANCHOR_SHA,
    LEASE_CHECK_NAME,
    LEASE_TTL_SECONDS,
    REVIEW_STREAM_COUNT,
    STREAM_ANCHOR,
    STREAM_IDS,
    ReviewStreamPayloadError,
    StreamAnchorError,
    list_busy_review_streams,
    select_review_stream,
    stream_payload_fields,
    validate_stream_anchor,
)
from publish import run as publish_run

_MISSING = object()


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


class RawVerifyGH:
    """Фейк без серверного фильтра: отдаёт заданный payload на каждый GET.

    Нужен для проверки клиентской валидации: live API может вернуть не то,
    что просили (другой статус, битые поля), и это не должно теряться.
    """

    def __init__(self, payload) -> None:
        self.payload = payload
        self.gets: list[str] = []

    def get(self, path: str):
        self.gets.append(path)
        if isinstance(self.payload, list):
            return {"check_runs": self.payload, "total_count": len(self.payload)}
        return self.payload


class StreamAnchorTest(unittest.TestCase):
    """Единственный источник констант: STREAM_ANCHOR + производные."""

    def test_anchor_is_pinned_exactly(self) -> None:
        # Единственный ожидаемый литерал схемы: pin против дрейфа копий.
        # Значения сверены live (fah-verify main review.streams,
        # fah-manage-settings main de2d7767 = merge #199).
        self.assertEqual(
            STREAM_ANCHOR,
            {
                "anchor_sha": "886c68151da5851f26d4b49812c4dcaddc570253",
                "lease_check_name": "meta-review-stream-lease",
                "lease_ttl_seconds": 2700,
                "lease_per_page": 100,
                "streams": [
                    {
                        "stream": 1,
                        "models": ["nvidia/nemotron-3-ultra-550b-a55b"],
                    },
                    {
                        "stream": 2,
                        "models": ["nvidia/nemotron-3-ultra-550b-a55b"],
                    },
                    {
                        "stream": 3,
                        "models": ["nvidia/nemotron-3-ultra-550b-a55b"],
                    },
                    {
                        "stream": 4,
                        "models": ["nvidia/nemotron-3-ultra-550b-a55b"],
                    },
                    {"stream": 5, "models": ["freellmapi/auto"]},
                    {
                        "stream": 6,
                        "models": ["nvidia/nemotron-3-ultra-550b-a55b"],
                    },
                ]
                + [
                    {
                        "stream": sid,
                        "models": ["nvidia/nemotron-3-ultra-550b-a55b"],
                    }
                    for sid in (7, 8, 9, 10)
                ],
            },
        )

    def test_anchor_mirrors_verify_streams_1_6(self) -> None:
        # Guard: 10 потоков (решение владельца 31.12), 1-4 и 6-10 Nemotron 3
        # Ultra, 5 freellmapi/auto. Новый поток/смена модели в fah-verify
        # без обновления якоря = drift, который иначе всплыл бы только
        # fail-closed на живой lease.
        self.assertEqual(STREAM_IDS, (1, 2, 3, 4, 5, 6, 7, 8, 9, 10))
        models = {
            entry["stream"]: entry["models"] for entry in STREAM_ANCHOR["streams"]
        }
        for stream in (1, 2, 3, 4, 6, 7, 8, 9, 10):
            self.assertEqual(
                models[stream], ["nvidia/nemotron-3-ultra-550b-a55b"]
            )
        self.assertEqual(models[5], ["freellmapi/auto"])

    def test_derived_constants_come_from_anchor(self) -> None:
        self.assertEqual(LEASE_ANCHOR_SHA, STREAM_ANCHOR["anchor_sha"])
        self.assertEqual(LEASE_CHECK_NAME, STREAM_ANCHOR["lease_check_name"])
        self.assertEqual(LEASE_TTL_SECONDS, STREAM_ANCHOR["lease_ttl_seconds"])
        self.assertEqual(REVIEW_STREAM_COUNT, len(STREAM_ANCHOR["streams"]))
        self.assertEqual(
            STREAM_IDS,
            tuple(entry["stream"] for entry in STREAM_ANCHOR["streams"]),
        )

    def test_garbage_anchor_fails_closed(self) -> None:
        valid_stream = {
            "stream": 1,
            "models": ["nvidia/nemotron-3-ultra-550b-a55b"],
        }
        cases = [
            None,
            "not-a-dict",
            {},
            {**STREAM_ANCHOR, "unknown": 1},
            {**STREAM_ANCHOR, "anchor_sha": "xyz"},
            {**STREAM_ANCHOR, "anchor_sha": 123},
            {**STREAM_ANCHOR, "lease_check_name": ""},
            {**STREAM_ANCHOR, "lease_check_name": None},
            {**STREAM_ANCHOR, "lease_ttl_seconds": 0},
            {**STREAM_ANCHOR, "lease_ttl_seconds": True},
            {**STREAM_ANCHOR, "lease_per_page": "100"},
            {**STREAM_ANCHOR, "streams": []},
            {**STREAM_ANCHOR, "streams": "streams"},
            {**STREAM_ANCHOR, "streams": [{"stream": 0, "models": ["a/b"]}]},
            {**STREAM_ANCHOR, "streams": [{"stream": True, "models": ["a/b"]}]},
            {**STREAM_ANCHOR, "streams": [{"stream": 1, "models": []}]},
            {**STREAM_ANCHOR, "streams": [{"stream": 1, "models": [""]}]},
            {**STREAM_ANCHOR, "streams": [{"stream": 1, "models": [1]}]},
            {
                **STREAM_ANCHOR,
                "streams": [{**valid_stream, "extra": 1}],
            },
            {
                **STREAM_ANCHOR,
                "streams": [
                    valid_stream,
                    {"stream": 1, "models": ["freellmapi/auto"]},
                ],
            },
        ]
        for case in cases:
            with self.subTest(case=case):
                with self.assertRaises(StreamAnchorError):
                    validate_stream_anchor(case)
        validate_stream_anchor(STREAM_ANCHOR)  # валидный anchor не падает


class ListBusyStreamsTest(unittest.TestCase):
    def test_busy_ids_from_actual_leases(self) -> None:
        gh = FakeVerifyGH([_lease_row(100, 1), _lease_row(101, 3)])
        self.assertEqual(list_busy_review_streams(gh, "o/fah-verify"), [1, 3])
        self.assertIn("/commits/", gh.gets[0])
        self.assertIn("check_name=meta-review-stream-lease", gh.gets[0])

    def test_stream_is_read_from_nested_output_title_only(self) -> None:
        # Live-форма API: заголовок в output.title. Top-level title
        # (старая неверная форма) и не-объект output — явный отказ.
        flat = _lease_row(100, 1)
        flat["title"] = flat.pop("output")["title"]
        with self.assertRaises(ReviewStreamPayloadError):
            list_busy_review_streams(FakeVerifyGH([flat]), "o/fah-verify")
        broken = _lease_row(101, 2)
        broken["output"] = "stream=2"
        with self.assertRaises(ReviewStreamPayloadError):
            list_busy_review_streams(FakeVerifyGH([broken]), "o/fah-verify")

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
                        "check_runs": [_lease_row(i, 1) for i in range(1, 101)],
                        "total_count": 101,
                    }
                return {"check_runs": [_lease_row(200, 2)], "total_count": 101}

        gh = PagedGH()
        self.assertEqual(list_busy_review_streams(gh, "o/fah-verify"), [1, 2])
        self.assertEqual(sum("page=2" in path for path in gh.gets), 1)

    def test_completed_lease_does_not_hold_capacity(self) -> None:
        # Ответ API с неактивным статусом не делает поток занятым, даже
        # если остальные поля мусорные: статус отсеивается первым.
        done = _lease_row(100, 2)
        done["status"] = "completed"
        done["output"] = {"title": "garbage"}
        self.assertEqual(list_busy_review_streams(RawVerifyGH([done]), "o/fah-verify"), [])

    def test_stale_lease_does_not_hold_capacity(self) -> None:
        stale = _lease_row(102, 2, age_seconds=10_000)
        gh = FakeVerifyGH([stale, _lease_row(103, 1)])
        self.assertEqual(list_busy_review_streams(gh, "o/fah-verify"), [1])

    def test_stream_zero_and_negative_do_not_hold_capacity(self) -> None:
        # Мусорный stream=0/отрицательный не учитывается (не поток).
        runs = [_lease_row(100, 0), _lease_row(101, -1)]
        self.assertEqual(list_busy_review_streams(RawVerifyGH(runs), "o/fah-verify"), [])

    def test_unknown_stream_is_explicit_anchor_drift_error(self) -> None:
        # 1-6 известны якорю; 7 = drift (новый поток в fah-verify без
        # обновления якоря) обязан быть явной ошибкой, не тихим выбором.
        with self.assertRaises(ReviewStreamPayloadError):
            list_busy_review_streams(RawVerifyGH([_lease_row(100, 11)]), "o/fah-verify")

    def test_started_at_is_used_for_live_payload(self) -> None:
        # Live check-runs API не отдаёт created_at у check run: TTL считается
        # по started_at, иначе активная lease всегда выглядела бы мёртвой.
        live = _lease_row(100, 1)
        live["started_at"] = live.pop("created_at")
        self.assertEqual(list_busy_review_streams(RawVerifyGH([live]), "o/fah-verify"), [1])
        old = _lease_row(101, 2, age_seconds=10_000)
        old["started_at"] = old.pop("created_at")
        self.assertEqual(list_busy_review_streams(RawVerifyGH([old]), "o/fah-verify"), [])

    def test_invalid_created_at_is_not_masked_by_started_at(self) -> None:
        row = _lease_row(100, 1)
        row["created_at"] = "garbage"
        row["started_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        with self.assertRaises(ReviewStreamPayloadError):
            list_busy_review_streams(RawVerifyGH([row]), "o/fah-verify")

    def test_missing_timestamp_fails_closed(self) -> None:
        row = _lease_row(100, 1)
        row.pop("created_at")
        with self.assertRaises(ReviewStreamPayloadError):
            list_busy_review_streams(RawVerifyGH([row]), "o/fah-verify")

    def test_api_error_returns_none(self) -> None:
        gh = FakeVerifyGH(RuntimeError("boom"))
        self.assertIsNone(list_busy_review_streams(gh, "o/fah-verify"))

    def test_unexpected_payload_returns_none(self) -> None:
        # Не-объект от клиента = ошибка API (пустой/чужой ответ): fail-soft.
        self.assertIsNone(
            list_busy_review_streams(RawVerifyGH("not-a-dict"), "o/fah-verify")
        )

    def test_non_list_check_runs_fails_closed(self) -> None:
        # Нит ревью #309: ``{"check_runs": 42}`` не должен давать TypeError.
        for runs in (42, None, {}, "runs"):
            with self.subTest(runs=runs):
                with self.assertRaises(ReviewStreamPayloadError):
                    list_busy_review_streams(
                        RawVerifyGH({"check_runs": runs}), "o/fah-verify"
                    )
        with self.assertRaises(ReviewStreamPayloadError):
            list_busy_review_streams(RawVerifyGH({}), "o/fah-verify")

    def test_garbage_lease_fields_fail_closed(self) -> None:
        def mutate(**changes) -> dict:
            row = _lease_row(100, 1)
            for key, value in changes.items():
                if value is _MISSING:
                    row.pop(key, None)
                else:
                    row[key] = value
            return row

        cases = {
            "run not object": 42,
            "id missing": mutate(id=_MISSING),
            "id bool": mutate(id=True),
            "id zero": mutate(id=0),
            "id string": mutate(id="100"),
            "created_at int": mutate(created_at=12345),
            "created_at garbage": mutate(created_at="not-a-date"),
            "output missing": mutate(output=_MISSING),
            "output title missing": mutate(output={}),
            "output title int": mutate(output={"title": 1}),
            "title no stream": mutate(output={"title": "meta-review"}),
            "title non-numeric": mutate(output={"title": "stream=abc"}),
            "title trailing garbage": mutate(output={"title": "stream=1 extra"}),
            "title two streams": mutate(output={"title": "stream=1 stream=2"}),
            "title empty": mutate(output={"title": ""}),
            "wrong name": mutate(name="other-check"),
        }
        for label, row in cases.items():
            with self.subTest(case=label):
                with self.assertRaises(ReviewStreamPayloadError):
                    list_busy_review_streams(RawVerifyGH([row]), "o/fah-verify")

    def test_payload_error_is_harness_error(self) -> None:
        # harness_edit ловит только HarnessError: отказ обязан им быть,
        # чтобы не обрывать run уже после создания PR.
        self.assertTrue(issubclass(ReviewStreamPayloadError, HarnessError))
        self.assertTrue(issubclass(StreamAnchorError, HarnessError))


class SelectReviewStreamTest(unittest.TestCase):
    def test_no_active_leases_picks_stream1(self) -> None:
        gh = FakeVerifyGH([])
        self.assertEqual(
            select_review_stream(gh, "o/fah-verify"),
            (1, [], "2,3,4,5,6,7,8,9,10"),
        )

    def test_lowest_free_by_actual_busy_ids(self) -> None:
        # Заняты 1 и 3 → свободный lowest = 2 (не по счётчику прогонов).
        gh = FakeVerifyGH([_lease_row(100, 1), _lease_row(101, 3)])
        self.assertEqual(
            select_review_stream(gh, "o/fah-verify"),
            (2, [1, 3], "1,3,4,5,6,7,8,9,10"),
        )

    def test_exhaustion_is_not_masked(self) -> None:
        # Канон UVA-12: все потоки заняты — dispatcher не маскирует:
        # dispatch без stream-полей, ревьюер даст явную capacity-ошибку.
        gh = FakeVerifyGH(
            [
                _lease_row(100, 1),
                _lease_row(101, 2),
                _lease_row(102, 3),
                _lease_row(103, 4),
                _lease_row(104, 5),
                _lease_row(105, 6),
                _lease_row(106, 7),
                _lease_row(107, 8),
                _lease_row(108, 9),
                _lease_row(109, 10),
            ]
        )
        self.assertEqual(
            select_review_stream(gh, "o/fah-verify"),
            (None, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10], None),
        )

    def test_api_error_fails_soft_without_stream(self) -> None:
        gh = FakeVerifyGH(RuntimeError("boom"))
        self.assertEqual(
            select_review_stream(gh, "o/fah-verify"), (None, None, None)
        )

    def test_garbage_payload_propagates_fail_closed(self) -> None:
        gh = RawVerifyGH({"check_runs": 42})
        with self.assertRaises(ReviewStreamPayloadError):
            select_review_stream(gh, "o/fah-verify")


class StreamPayloadFieldsTest(unittest.TestCase):
    def test_fields_when_selected(self) -> None:
        self.assertEqual(
            stream_payload_fields(2, [1], "1,3,4,5,6,7,8,9,10"),
            {
                "stream": 2,
                "fallback_streams": "1,3,4,5,6,7,8,9,10",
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
        self.assertEqual(payload["fallback_streams"], "1,3,4,5,6,7,8,9,10")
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
        # Нет активных lease → поток 1 (Nemotron).
        self.assertEqual(payload["stream"], 1)
        self.assertEqual(payload["fallback_streams"], "2,3,4,5,6,7,8,9,10")

    def test_garbage_payload_is_reported_not_raised(self) -> None:
        # Мусорный payload не обрывает run_edit: HarnessError-контракт
        # превращается в статус "failed: ...", dispatch не уходит.
        from scripts import harness_edit

        verify = mock.Mock()
        verify.get.return_value = {"check_runs": 42}
        with mock.patch.object(harness_edit, "GitHub", return_value=verify):
            status = harness_edit.dispatch_meta_review(
                verify_repo="owner/fah-verify",
                verify_token="verify-token",
                work_repo="owner/fah-work",
                pr_number=7,
                head_sha="b" * 40,
            )
        self.assertTrue(status.startswith("failed:"))
        verify.post.assert_not_called()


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
        self.assertEqual(payload["fallback_streams"], "1,3,4,5,6,7,8,9,10")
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
