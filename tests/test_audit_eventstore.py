"""Строка event-store с int >4300 цифр не должна ломать чтение и запись.

Контракт: битые строки пропускаются. ValueError от лимита CPython на
int-строку раньше вылетал из read_events и из dedup-скана append_event.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.event_store import append_event, read_events


class EventStoreJsonLimitsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "data" / "events.jsonl"
        self.path.parent.mkdir(parents=True)
        self.path.write_text(
            '{"schema": "fah-event/v1", "n": ' + "9" * 5000 + "}\n",
            encoding="utf-8",
        )

    def test_read_skips_huge_int_line(self) -> None:
        self.assertEqual(read_events(self.path), [])

    def test_append_skips_huge_int_line_in_dedup_scan(self) -> None:
        record, created = append_event(
            self.path, {"type": "daily_digest", "title": "Daily"}
        )
        self.assertTrue(created)
        self.assertEqual([item["id"] for item in read_events(self.path)], [record["id"]])


if __name__ == "__main__":
    unittest.main()
