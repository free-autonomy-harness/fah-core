from __future__ import annotations

import fcntl
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.event_store import SCHEMA, EventError, append_event, read_events, redact_text


class EventStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "data" / "events.jsonl"

    def event(self, **changes):
        item = {
            "type": "daily_digest",
            "title": "Daily",
            "detail": "2 done",
            "url": "https://example.test/run/1",
            "source": "core/daily",
            "run_id": "1001",
        }
        item.update(changes)
        return item

    def test_append_and_read(self) -> None:
        record, created = append_event(self.path, self.event())
        self.assertTrue(created)
        self.assertEqual(record["schema"], SCHEMA)
        self.assertEqual(record["id"], "run:1001:daily_digest")
        self.assertTrue(record["received_at"].endswith("Z"))
        self.assertEqual(read_events(self.path), [record])

    def test_idempotent_by_run_id(self) -> None:
        first, created1 = append_event(self.path, self.event())
        second, created2 = append_event(self.path, self.event(title="changed but same run"))
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(second, first)
        self.assertEqual(len(read_events(self.path)), 1)

    def test_idempotent_by_content_hash(self) -> None:
        event = self.event(run_id=None)
        _, created1 = append_event(self.path, event)
        _, created2 = append_event(self.path, event)
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(len(read_events(self.path)), 1)

    def test_secret_values_and_query_are_redacted(self) -> None:
        record, _ = append_event(
            self.path,
            self.event(
                detail="token=supersecret",
                url="https://example.test/x?api_key=abc123&ok=1&token=zzz",
            ),
            secret_values=["supersecret"],
        )
        self.assertNotIn("supersecret", json.dumps(record))
        self.assertNotIn("abc123", record["url"])
        self.assertNotIn("zzz", record["url"])
        self.assertIn("ok=1", record["url"])

    def test_bearer_is_redacted(self) -> None:
        self.assertEqual(redact_text("Bearer abcdef123456"), "Bearer ***")

    def test_unknown_fields_rejected(self) -> None:
        with self.assertRaises(EventError):
            append_event(self.path, self.event(private_key="no"))

    def test_empty_type_and_title_rejected(self) -> None:
        for changes in ({"type": ""}, {"title": "  "}):
            with self.subTest(changes=changes), self.assertRaises(EventError):
                append_event(self.path, self.event(**changes))

    def test_bad_schema_and_run_id_rejected(self) -> None:
        for changes in ({"schema": "v2"}, {"run_id": "abc"}):
            with self.subTest(changes=changes), self.assertRaises(EventError):
                append_event(self.path, self.event(**changes))

    def test_malformed_lines_are_skipped_and_limit_applies(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text("not-json\n", encoding="utf-8")
        for index in range(4):
            append_event(self.path, self.event(run_id=str(1000 + index)))
        events = read_events(self.path, limit=2)
        self.assertEqual([item["run_id"] for item in events], ["1002", "1003"])

    def test_read_skips_deeply_nested_line(self) -> None:
        self.path.parent.mkdir(parents=True)
        valid = json.dumps({"schema": SCHEMA, "id": "ok"}) + "\n"
        self.path.write_bytes(
            b"[" * 100_000 + b"]" * 100_000 + b"\n" + valid.encode("utf-8")
        )
        self.assertEqual([item["id"] for item in read_events(self.path)], ["ok"])

    def test_after_id_returns_only_newer_records(self) -> None:
        for run_id in ("1", "2", "3"):
            append_event(self.path, self.event(run_id=run_id))
        events = read_events(self.path, after_id="run:1:daily_digest")
        self.assertEqual([item["run_id"] for item in events], ["2", "3"])

    def test_after_id_not_found_returns_empty(self) -> None:
        append_event(self.path, self.event())
        self.assertEqual(read_events(self.path, after_id="run:missing:daily_digest"), [])

    def test_missing_file_and_invalid_limit(self) -> None:
        self.assertEqual(read_events(self.path), [])
        with self.assertRaises(EventError):
            read_events(self.path, limit=0)

    def test_append_holds_exclusive_lock_around_scan_and_write(self) -> None:
        """dedup-скан и запись идут под LOCK_EX: иначе возможны дубли id.

        Детерминированная проверка критической секции без multiprocessing:
        flock берётся ровно один раз (LOCK_EX) до чтения/записи и снимается
        (LOCK_UN) на выходе. Именно эта блокировка делает пару
        «найти id → дописать» атомарной для параллельных процессов.
        """
        calls = []
        real_flock = fcntl.flock

        def spy(fd, operation):
            calls.append(operation)
            return real_flock(fd, operation)

        with mock.patch("scripts.event_store.fcntl.flock", side_effect=spy):
            append_event(self.path, self.event())
        self.assertEqual(calls, [fcntl.LOCK_EX, fcntl.LOCK_UN])


if __name__ == "__main__":
    unittest.main()
