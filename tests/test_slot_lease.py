from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import slot_lease  # noqa: E402
from scripts.common import GitHub  # noqa: E402

REPO = "o/core"


def lease_json(holder: str, issue: int, *, at: datetime | None = None, ttl: int = 120) -> str:
    return json.dumps(
        {
            "holder": holder,
            "issue": issue,
            "at": (at or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
            "ttl_seconds": ttl,
        }
    )


class FakeApi:
    def __init__(self) -> None:
        self.variables: dict[tuple[str, str], str] = {}
        self.delete_calls: list[tuple[str, str]] = []

    def get_variable(self, repo: str, name: str) -> str | None:
        return self.variables.get((repo, name))

    def set_variable(self, repo: str, name: str, value: str) -> None:
        self.variables[(repo, name)] = value

    def delete_variable(self, repo: str, name: str) -> None:
        self.delete_calls.append((repo, name))
        self.variables.pop((repo, name), None)


class RacingApi(FakeApi):
    """Both contenders read an empty lease, then both write before read-back."""

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._lease_reads = 0
        self._lease_writes = 0
        self._read_barrier = threading.Barrier(2)
        self._write_barrier = threading.Barrier(2)

    def get_variable(self, repo: str, name: str) -> str | None:
        if name != slot_lease.SLOT_LEASE_VAR:
            return super().get_variable(repo, name)
        value = super().get_variable(repo, name)
        with self._lock:
            self._lease_reads += 1
            read_number = self._lease_reads
        if read_number <= 2:
            self._read_barrier.wait(timeout=5)
        return value

    def set_variable(self, repo: str, name: str, value: str) -> None:
        if name != slot_lease.SLOT_LEASE_VAR:
            super().set_variable(repo, name, value)
            return
        with self._lock:
            self._lease_writes += 1
            write_number = self._lease_writes
        if write_number <= 2:
            self._write_barrier.wait(timeout=5)
        super().set_variable(repo, name, value)


class SlotLeaseTest(unittest.TestCase):
    def test_live_foreign_lease_defers_and_is_not_overwritten(self) -> None:
        api = FakeApi()
        api.variables[(REPO, slot_lease.ACTIVE_IDLE_MINUTES_VAR)] = "2"
        api.variables[(REPO, slot_lease.SLOT_LEASE_VAR)] = lease_json("dispatch:other", 70)
        before = api.variables[(REPO, slot_lease.SLOT_LEASE_VAR)]

        with self.assertRaises(slot_lease.SlotBusyError) as caught:
            slot_lease.acquire_slot_lease(api, REPO, 91, "ab-batch:mine", settle_seconds=0)

        self.assertEqual(caught.exception.issue, 70)
        self.assertEqual(api.variables[(REPO, slot_lease.SLOT_LEASE_VAR)], before)

    def test_expired_lease_can_be_taken_over_after_ttl(self) -> None:
        api = FakeApi()
        api.variables[(REPO, slot_lease.ACTIVE_IDLE_MINUTES_VAR)] = "2"
        dead_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        api.variables[(REPO, slot_lease.SLOT_LEASE_VAR)] = lease_json(
            "dead-owner", 70, at=dead_at, ttl=60
        )

        lease = slot_lease.acquire_slot_lease(api, REPO, 91, "new-owner", settle_seconds=0)

        self.assertEqual((lease.holder, lease.issue), ("new-owner", 91))
        self.assertTrue(slot_lease.lease_is_owned(api, REPO, lease))

    def test_ttl_never_exceeds_active_idle_minutes(self) -> None:
        api = FakeApi()
        api.variables[(REPO, slot_lease.ACTIVE_IDLE_MINUTES_VAR)] = "0.5"

        lease = slot_lease.acquire_slot_lease(api, REPO, 91, "owner", settle_seconds=0)

        self.assertEqual(lease.ttl_seconds, 30)
        # stored value could be forged longer, but live-check caps it
        forged = slot_lease.SlotLease("dead", 70, lease.at, 99999)
        self.assertFalse(
            slot_lease.lease_is_live(
                forged,
                max_ttl_seconds=30,
                now=datetime.now(timezone.utc) + timedelta(seconds=31),
            )
        )

    def test_active_idle_limit_env_fallback(self) -> None:
        api = FakeApi()
        with mock.patch.dict(
            os.environ, {slot_lease.ACTIVE_IDLE_MINUTES_VAR: "3"}, clear=False
        ):
            lease = slot_lease.acquire_slot_lease(
                api, REPO, 91, "owner", settle_seconds=0
            )
        self.assertEqual(lease.ttl_seconds, 180)

    def test_future_timestamp_does_not_extend_lease(self) -> None:
        future = datetime.now(timezone.utc) + timedelta(hours=1)
        lease = slot_lease.SlotLease("h", 70, future.isoformat(timespec="seconds"), 60)
        self.assertFalse(
            slot_lease.lease_is_live(
                lease,
                max_ttl_seconds=60,
                now=datetime.now(timezone.utc) + timedelta(seconds=61),
            )
        )

    def test_malformed_lease_is_ignored(self) -> None:
        api = FakeApi()
        api.variables[(REPO, slot_lease.SLOT_LEASE_VAR)] = "not-json"
        lease = slot_lease.acquire_slot_lease(api, REPO, 91, "owner", settle_seconds=0)
        self.assertEqual(lease.holder, "owner")

    def test_lost_read_back_race_raises_busy(self) -> None:
        api = FakeApi()
        api.variables[(REPO, slot_lease.ACTIVE_IDLE_MINUTES_VAR)] = "2"
        other = lease_json("winner", 91)

        def steal(repo: str, name: str, value: str) -> None:
            # Simulate a competing writer landing between our write and read.
            if name == slot_lease.SLOT_LEASE_VAR:
                api.variables[(repo, name)] = other

        api.set_variable = mock.Mock(side_effect=steal)  # type: ignore[method-assign]

        with self.assertRaises(slot_lease.SlotBusyError) as caught:
            slot_lease.acquire_slot_lease(api, REPO, 91, "loser", settle_seconds=0)
        self.assertEqual(caught.exception.issue, 91)

    def test_concurrent_acquisition_has_exactly_one_winner(self) -> None:
        api = RacingApi()
        api.variables[(REPO, slot_lease.ACTIVE_IDLE_MINUTES_VAR)] = "2"

        def acquire(item: tuple[str, int]) -> tuple[str, Any]:
            holder, issue = item
            try:
                lease = slot_lease.acquire_slot_lease(
                    api, REPO, issue, holder, settle_seconds=0.05
                )
                return ("won", lease)
            except slot_lease.SlotBusyError as exc:
                return ("busy", exc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(acquire, [("a", 70), ("b", 91)]))

        self.assertEqual(sorted(status for status, _ in results), ["busy", "won"])
        winner = next(value for status, value in results if status == "won")
        self.assertEqual(slot_lease.read_slot_lease(api, REPO), winner)

    def test_release_only_own_issue_and_holder(self) -> None:
        api = FakeApi()
        api.variables[(REPO, slot_lease.SLOT_LEASE_VAR)] = lease_json("owner", 70)

        self.assertFalse(slot_lease.release_slot_lease(api, REPO, 71, holder="owner"))
        self.assertIn((REPO, slot_lease.SLOT_LEASE_VAR), api.variables)
        self.assertFalse(slot_lease.release_slot_lease(api, REPO, 70, holder="other"))
        self.assertIn((REPO, slot_lease.SLOT_LEASE_VAR), api.variables)
        self.assertTrue(slot_lease.release_slot_lease(api, REPO, 70, holder="owner"))
        self.assertNotIn((REPO, slot_lease.SLOT_LEASE_VAR), api.variables)

    def test_removing_active_label_releases_lease(self) -> None:
        api = GitHub()
        api.delete = mock.Mock()
        api.get_variable = mock.Mock(return_value=lease_json("owner", 70))
        api.delete_variable = mock.Mock()

        api.remove_label(REPO, 70, slot_lease.ACTIVE_LABEL)

        api.delete.assert_called_once_with(
            "/repos/o/core/issues/70/labels/harness%3Aactive"
        )
        api.delete_variable.assert_called_once_with(REPO, slot_lease.SLOT_LEASE_VAR)

    def test_removing_active_does_not_release_foreign_issue_lease(self) -> None:
        api = GitHub()
        api.delete = mock.Mock()
        api.get_variable = mock.Mock(return_value=lease_json("owner", 70))
        api.delete_variable = mock.Mock()

        api.remove_label(REPO, 71, slot_lease.ACTIVE_LABEL)

        api.delete_variable.assert_not_called()

    def test_huge_active_idle_minutes_caps_ttl_without_overflow(self) -> None:
        for raw in ("1e308", "1e30", str(slot_lease.MAX_LEASE_TTL_SECONDS // 60 + 1)):
            with self.subTest(raw=raw):
                api = FakeApi()
                api.variables[(REPO, slot_lease.ACTIVE_IDLE_MINUTES_VAR)] = raw
                self.assertEqual(
                    slot_lease.lease_ttl_seconds(api, REPO),
                    slot_lease.MAX_LEASE_TTL_SECONDS,
                )
                lease = slot_lease.acquire_slot_lease(
                    api, REPO, 91, "owner", settle_seconds=0
                )
                self.assertEqual(lease.ttl_seconds, slot_lease.MAX_LEASE_TTL_SECONDS)

        env_api = FakeApi()
        with mock.patch.dict(
            os.environ, {slot_lease.ACTIVE_IDLE_MINUTES_VAR: "1e308"}, clear=False
        ):
            self.assertEqual(
                slot_lease.lease_ttl_seconds(env_api, REPO),
                slot_lease.MAX_LEASE_TTL_SECONDS,
            )

    def test_normal_active_idle_minutes_not_capped(self) -> None:
        api = FakeApi()
        api.variables[(REPO, slot_lease.ACTIVE_IDLE_MINUTES_VAR)] = "2"
        self.assertEqual(slot_lease.lease_ttl_seconds(api, REPO), 120)

    def test_parse_rejects_absurd_ttl_seconds(self) -> None:
        raw = lease_json("forged", 70, ttl=10**12)
        self.assertIsNone(slot_lease.parse_slot_lease(raw))
        data = json.loads(raw)
        data["ttl_seconds"] = float("inf")
        self.assertIsNone(slot_lease.parse_slot_lease(json.dumps(data)))

    def test_lease_is_live_huge_ttl_fails_closed_without_overflow(self) -> None:
        now = datetime.now(timezone.utc)
        for ttl in (10**12, 10**30, 10**100):
            with self.subTest(ttl=ttl):
                lease = slot_lease.SlotLease(
                    "forged", 70, now.isoformat(timespec="seconds"), ttl
                )
                self.assertFalse(slot_lease.lease_is_live(lease, now=now))
                self.assertFalse(
                    slot_lease.lease_is_live(lease, max_ttl_seconds=ttl, now=now)
                )
        # Even a huge cap cannot resurrect an absurd record.
        lease = slot_lease.SlotLease(
            "forged", 70, now.isoformat(timespec="seconds"), 10**12
        )
        self.assertFalse(
            slot_lease.lease_is_live(lease, max_ttl_seconds=10**12, now=now)
        )

    def test_non_finite_active_idle_minutes_falls_back_to_default(self) -> None:
        for raw in ("inf", "-inf", "nan", "Infinity", "NaN"):
            with self.subTest(raw=raw):
                api = FakeApi()
                api.variables[(REPO, slot_lease.ACTIVE_IDLE_MINUTES_VAR)] = raw
                self.assertEqual(
                    slot_lease.active_idle_limit_minutes(api, REPO),
                    slot_lease.DEFAULT_ACTIVE_IDLE_MINUTES,
                )
                self.assertEqual(
                    slot_lease.lease_ttl_seconds(api, REPO),
                    int(slot_lease.DEFAULT_ACTIVE_IDLE_MINUTES * 60),
                )

                env_api = FakeApi()
                with mock.patch.dict(
                    os.environ, {slot_lease.ACTIVE_IDLE_MINUTES_VAR: raw}, clear=False
                ):
                    self.assertEqual(
                        slot_lease.active_idle_limit_minutes(env_api, REPO),
                        slot_lease.DEFAULT_ACTIVE_IDLE_MINUTES,
                    )
                    self.assertEqual(
                        slot_lease.lease_ttl_seconds(env_api, REPO),
                        int(slot_lease.DEFAULT_ACTIVE_IDLE_MINUTES * 60),
                    )


if __name__ == "__main__":
    unittest.main()
