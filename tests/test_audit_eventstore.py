"""Битые строки event-store не должны ломать чтение и запись.

Контракт: битые строки (огромный int, битый UTF-8, мусорный хвост)
пропускаются, а не валят read_events и dedup-скан append_event. Append не
склеивает новую запись с последней строкой без `\\n`, BOM в начале файла не
отбрасывает первую запись, а неоткрываемый путь даёт доменную EventError.
read_events на отсутствующий файл отдаёт `[]`, а на битый симлинк, каталог
или файл без прав — EventError (а не сырой OSError и не молчаливый `[]`).
Несериализуемые значения в самом событии (огромный int, set/object(),
не-str type/title) тоже дают доменную EventError и не создают файл.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.event_store import (
    SCHEMA,
    EventError,
    append_event,
    read_events,
    redact_text,
)


def _line(event_id: str) -> bytes:
    return (
        json.dumps({"schema": SCHEMA, "id": event_id, "type": "t", "title": "x"}) + "\n"
    ).encode("utf-8")


# Отдельный процесс на каждый PYTHONHASHSEED: в одном процессе seed уже
# зафиксирован, поэтому порядок set там не переиграть.
_HASH_SEED_SCRIPT = """\
import json
import sys

from scripts.event_store import append_event

record, _ = append_event(
    sys.argv[1],
    {"type": "t", "title": "x", "detail": sys.argv[2]},
    secret_values=sys.argv[3:],
)
print(json.dumps({"id": record["id"], "detail": record["detail"]}))
"""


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


class EventStoreWriteSideValuesTest(unittest.TestCase):
    """Несериализуемые значения в самом событии → доменная EventError.

    Огромный int (лимит int→str в ``json.dumps``), ``set``/``object()`` и
    не-str ``type``/``title`` раньше давали сырые ValueError/TypeError/
    AttributeError; при наличии ``id`` файл успевал создаться пустым до
    падения сериализации.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "data" / "events.jsonl"

    def test_huge_int_in_event_is_domain_error(self) -> None:
        cases = {
            "field": {"type": "daily_digest", "title": "ok", "detail": 10**5000},
            "field with id": {
                "type": "daily_digest",
                "title": "ok",
                "id": "fixed",
                "detail": 10**5000,
            },
            "id": {"type": "daily_digest", "title": "ok", "id": 10**5000},
            "run_id": {"type": "daily_digest", "title": "ok", "run_id": 10**5000},
        }
        for name, event in cases.items():
            with self.subTest(case=name), self.assertRaises(EventError):
                append_event(self.path, event)
        self.assertFalse(self.path.exists())

    def test_non_json_value_in_event_is_domain_error(self) -> None:
        cases = {
            "set": {"type": "daily_digest", "title": "ok", "detail": {1, 2}},
            "object": {"type": "daily_digest", "title": "ok", "detail": object()},
            "object with id": {
                "type": "daily_digest",
                "title": "ok",
                "id": "fixed",
                "detail": object(),
            },
        }
        for name, event in cases.items():
            with self.subTest(case=name), self.assertRaises(EventError):
                append_event(self.path, event)
        self.assertFalse(self.path.exists())

    def test_non_string_type_and_title_are_domain_error(self) -> None:
        for field in ("type", "title"):
            for value in (5, None, ["x"]):
                event = {"type": "daily_digest", "title": "ok", field: value}
                with self.subTest(field=field, value=value), self.assertRaises(
                    EventError
                ):
                    append_event(self.path, event)
        self.assertFalse(self.path.exists())

    def test_invalid_event_does_not_touch_existing_store(self) -> None:
        record, created = append_event(
            self.path, {"type": "daily_digest", "title": "first"}
        )
        self.assertTrue(created)
        before = self.path.read_bytes()
        cases = (
            {"type": "daily_digest", "title": "ok", "detail": 10**5000},
            {"type": "daily_digest", "title": "ok", "detail": {1, 2}},
            {"type": 5, "title": "ok"},
        )
        for event in cases:
            with self.assertRaises(EventError):
                append_event(self.path, event)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(read_events(self.path), [record])


class EventStoreDedupTest(unittest.TestCase):
    """Dedup сравнивает только строковые id: иначе id=5 и "5" (или
    отсутствующий id и "None") ложно считались бы одним событием."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "data" / "events.jsonl"
        self.path.parent.mkdir(parents=True)

    def test_non_string_ids_do_not_match(self) -> None:
        self.path.write_text(
            json.dumps({"schema": SCHEMA, "id": 5, "type": "t", "title": "int"}) + "\n"
            + json.dumps({"schema": SCHEMA, "type": "t", "title": "no id"}) + "\n",
            encoding="utf-8",
        )
        record, created = append_event(self.path, {"type": "t", "title": "x", "id": "5"})
        self.assertTrue(created)
        self.assertEqual(record["id"], "5")
        record, created = append_event(
            self.path, {"type": "t", "title": "x", "id": "None"}
        )
        self.assertTrue(created)
        self.assertEqual(record["id"], "None")

    def test_lines_read_events_rejects_do_not_match(self) -> None:
        # read_events отбрасывает строку без schema/с чужим schema/с битым
        # id: dedup по такому id терял бы новое событие (created=False, но
        # прочитать его нельзя).
        lines = (
            b'{"id": "x"}\n',
            b'{"schema": "other", "id": "x"}\n',
            b'{"schema": "fah-event/v1", "id": "x", "type": "t", "title": "\\ud800"}\n',
        )
        for index, line in enumerate(lines):
            with self.subTest(line=line):
                path = Path(self.tmp.name) / f"case-{index}" / "events.jsonl"
                path.parent.mkdir(parents=True)
                path.write_bytes(line)
                self.assertEqual(read_events(path), [])
                record, created = append_event(
                    path, {"type": "t", "title": "x", "id": "x"}
                )
                self.assertTrue(created)
                self.assertEqual(record["id"], "x")
                self.assertEqual([item["id"] for item in read_events(path)], ["x"])


class EventStoreCorruptBytesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "data" / "events.jsonl"
        self.path.parent.mkdir(parents=True)

    def test_read_skips_invalid_utf8_bytes(self) -> None:
        self.path.write_bytes(
            b"\xff\xfe broken at start\n"
            + _line("valid-1")
            + b"\x80 broken in middle\n"
            + _line("valid-2")
            + b"\xff broken at end"
        )
        self.assertEqual(
            [item["id"] for item in read_events(self.path)], ["valid-1", "valid-2"]
        )

    def test_append_dedup_scan_skips_invalid_utf8_bytes(self) -> None:
        first, created = append_event(
            self.path, {"type": "daily_digest", "title": "First", "run_id": "1"}
        )
        self.assertTrue(created)
        with self.path.open("ab") as handle:
            handle.write(b"\xff\xfe broken\n")
        existing, created = append_event(
            self.path, {"type": "daily_digest", "title": "First", "run_id": "1"}
        )
        self.assertFalse(created)
        self.assertEqual(existing["id"], first["id"])
        second, created = append_event(
            self.path, {"type": "daily_digest", "title": "Second", "run_id": "2"}
        )
        self.assertTrue(created)
        self.assertEqual(
            [item["id"] for item in read_events(self.path)],
            [first["id"], second["id"]],
        )

    def test_append_after_line_without_trailing_newline(self) -> None:
        first, _ = append_event(
            self.path, {"type": "daily_digest", "title": "First", "run_id": "1"}
        )
        data = self.path.read_bytes()
        self.assertTrue(data.endswith(b"\n"))
        self.path.write_bytes(data[:-1])
        second, created = append_event(
            self.path, {"type": "daily_digest", "title": "Second", "run_id": "2"}
        )
        self.assertTrue(created)
        self.assertEqual(
            [item["id"] for item in read_events(self.path)],
            [first["id"], second["id"]],
        )

    def test_append_after_garbage_tail_without_trailing_newline(self) -> None:
        first, _ = append_event(
            self.path, {"type": "daily_digest", "title": "First", "run_id": "1"}
        )
        with self.path.open("ab") as handle:
            handle.write(b'{"broken":')
        second, created = append_event(
            self.path, {"type": "daily_digest", "title": "Second", "run_id": "2"}
        )
        self.assertTrue(created)
        self.assertEqual(
            [item["id"] for item in read_events(self.path)],
            [first["id"], second["id"]],
        )

    def test_append_to_empty_file_starts_without_blank_line(self) -> None:
        record, created = append_event(
            self.path, {"type": "daily_digest", "title": "Daily"}
        )
        self.assertTrue(created)
        self.assertEqual(read_events(self.path), [record])
        self.assertFalse(self.path.read_bytes().startswith(b"\n"))

    def test_bom_at_start_is_ignored(self) -> None:
        record, _ = append_event(
            self.path, {"type": "daily_digest", "title": "Bom", "run_id": "7"}
        )
        self.path.write_bytes(b"\xef\xbb\xbf" + self.path.read_bytes())
        self.assertEqual([item["id"] for item in read_events(self.path)], [record["id"]])
        existing, created = append_event(
            self.path, {"type": "daily_digest", "title": "Bom", "run_id": "7"}
        )
        self.assertFalse(created)
        self.assertEqual(existing["id"], record["id"])

    def test_append_broken_symlink_is_domain_error(self) -> None:
        os.symlink(self.path.parent / "no-such-dir" / "target.jsonl", self.path)
        with self.assertRaises(EventError) as raised:
            append_event(self.path, {"type": "daily_digest", "title": "Daily"})
        message = str(raised.exception)
        self.assertIn(str(self.path), message)
        self.assertIn("symlink", message)

    def test_append_broken_symlink_does_not_create_target(self) -> None:
        # O_CREAT у open("a+b") создал бы цель симлинка и записал туда
        # событие, хотя read_events на этот путь отдаёт EventError.
        target = self.path.parent / "target.jsonl"
        os.symlink(target, self.path)
        with self.assertRaises(EventError):
            append_event(self.path, {"type": "daily_digest", "title": "Daily"})
        self.assertFalse(target.exists())

    def test_append_valid_symlink_is_domain_error_and_victim_untouched(self) -> None:
        # P2 core-audit4: валидный симлинк store.jsonl -> victim.txt раньше
        # открывался, и append_event дописывал JSON в victim (write outside).
        # Любой симлинк — fail-closed EventError.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        victim = self.path.parent / "victim.txt"
        victim.write_bytes(b"ORIGINAL\n")
        os.symlink(victim, self.path)
        with self.assertRaises(EventError) as raised:
            append_event(self.path, {"type": "daily_digest", "title": "Daily"})
        message = str(raised.exception)
        self.assertIn(str(self.path), message)
        self.assertIn("symlink", message)
        self.assertEqual(victim.read_bytes(), b"ORIGINAL\n")
        self.assertTrue(self.path.is_symlink())

    def test_read_valid_symlink_is_domain_error(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        victim = self.path.parent / "victim.txt"
        victim.write_bytes(_line("existing"))
        os.symlink(victim, self.path)
        with self.assertRaises(EventError) as raised:
            read_events(self.path)
        self.assertIn("symlink", str(raised.exception))

    def test_append_symlink_toctou_is_rejected_by_o_nofollow(self) -> None:
        # Мутант O_NOFOLLOW->0 выживал: is_symlink()-проверку можно обойти
        # (гонка подмены после lstat или monkeypatch), и тогда только
        # O_NOFOLLOW даёт ELOOP. Без него append дописал бы JSON в victim.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        victim = self.path.parent / "victim.txt"
        victim.write_bytes(b"ORIGINAL\n")
        os.symlink(victim, self.path)
        with mock.patch.object(Path, "is_symlink", lambda _self: False):
            with self.assertRaises(EventError) as raised:
                append_event(self.path, {"type": "daily_digest", "title": "Daily"})
        self.assertIn("symlink", str(raised.exception))
        self.assertEqual(victim.read_bytes(), b"ORIGINAL\n")

    def test_read_symlink_toctou_is_rejected_by_o_nofollow(self) -> None:
        # Аналогично для чтения: без O_NOFOLLOW read_events прочитал бы
        # victim через симлинк, хотя is_symlink-проверка обойдена.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        victim = self.path.parent / "victim.txt"
        victim.write_bytes(_line("existing"))
        os.symlink(victim, self.path)
        with mock.patch.object(Path, "is_symlink", lambda _self: False):
            with self.assertRaises(EventError) as raised:
                read_events(self.path)
        self.assertIn("symlink", str(raised.exception))

    @unittest.skipUnless(Path("/dev/null").exists(), "/dev/null is required")
    def test_non_regular_store_is_domain_error(self) -> None:
        # Мутант S_ISREG выживал: /dev/null (символьное устройство) не
        # симлинк, и без fstat-проверки read_events отдал бы [] как пустой
        # store, а append_event «успешно» записал бы событие в устройство.
        with self.assertRaises(EventError) as raised:
            read_events(Path("/dev/null"))
        self.assertIn("not a regular file", str(raised.exception))
        with self.assertRaises(EventError) as raised:
            append_event(Path("/dev/null"), {"type": "daily_digest", "title": "Daily"})
        self.assertIn("not a regular file", str(raised.exception))

    def test_append_still_writes_regular_store_byte_for_byte(self) -> None:
        record, created = append_event(
            self.path, {"type": "daily_digest", "title": "Daily"}
        )
        self.assertTrue(created)
        expected = (
            json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False)
            + "\n"
        ).encode("utf-8")
        self.assertEqual(self.path.read_bytes(), expected)
        self.assertFalse(self.path.is_symlink())


class EventStoreInvalidUtf8InStringTest(unittest.TestCase):
    """Битый UTF-8 внутри JSON-строки: строка пропускается, не искажается в U+FFFD.

    Замена байтов на U+FFFD делала строку валидным JSON: событие читалось
    искажённым, а dedup мог совпасть с такой искажённой записью.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "data" / "events.jsonl"
        self.path.parent.mkdir(parents=True)

    def test_read_skips_line_with_invalid_utf8_inside_json_string(self) -> None:
        self.path.write_bytes(
            _line("valid-1")
            + b'{"schema": "fah-event/v1", "id": "bad\x80id", "type": "t", "title": "x"}\n'
            + _line("valid-2")
        )
        ids = [item["id"] for item in read_events(self.path)]
        self.assertEqual(ids, ["valid-1", "valid-2"])
        self.assertNotIn("bad\ufffdid", ids)

    def test_append_dedup_does_not_match_invalid_utf8_line(self) -> None:
        self.path.write_bytes(
            b'{"schema": "fah-event/v1", "id": "dup\x80id", "type": "t", "title": "x"}\n'
        )
        record, created = append_event(
            self.path, {"type": "t", "title": "x", "id": "dup\ufffdid"}
        )
        self.assertTrue(created)
        self.assertEqual(record["id"], "dup\ufffdid")
        self.assertEqual(
            [item["id"] for item in read_events(self.path)], ["dup\ufffdid"]
        )


class EventStoreSurrogateTest(unittest.TestCase):
    """Lone surrogate несериализуем в UTF-8 → доменная EventError до записи."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "data" / "events.jsonl"

    def test_append_lone_surrogate_is_domain_error(self) -> None:
        events = (
            {"type": "daily_digest", "title": "bad \ud800"},
            {"type": "daily_digest", "title": "ok", "detail": ["\ud800"]},
            {"type": "daily_digest", "title": "ok", "detail": ("\ud800",)},
            {"type": "daily_digest", "title": "ok", "detail": {"\udfff": "v"}},
        )
        for event in events:
            with self.subTest(event=event), self.assertRaises(EventError):
                append_event(self.path, event)
        self.assertFalse(self.path.exists())

    def test_append_deeply_nested_detail_is_domain_error(self) -> None:
        detail: list = []
        cursor = detail
        for _ in range(100_000):
            nested: list = []
            cursor.append(nested)
            cursor = nested
        with self.assertRaises(EventError):
            append_event(
                self.path,
                {"type": "daily_digest", "title": "ok", "detail": detail},
            )
        self.assertFalse(self.path.exists())

    def test_read_skips_line_with_lone_surrogate_escape(self) -> None:
        # JSON-escape "\ud800" декодируется в Python-строку с lone
        # surrogate: downstream encode упал бы сырым UnicodeEncodeError.
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(
            _line("valid-1")
            + b'{"schema": "fah-event/v1", "id": "bad", "type": "t", "title": "\\ud800"}\n'
            + _line("valid-2")
        )
        self.assertEqual(
            [item["id"] for item in read_events(self.path)], ["valid-1", "valid-2"]
        )

    def test_append_non_bmp_character_is_written_intact(self) -> None:
        record, created = append_event(
            self.path, {"type": "daily_digest", "title": "ok \U0001F600"}
        )
        self.assertTrue(created)
        self.assertEqual(read_events(self.path), [record])


class EventStoreReadPathErrorsTest(unittest.TestCase):
    """read_events: нет файла → [], остальные ошибки пути → EventError."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "data" / "events.jsonl"

    def test_read_missing_store_returns_empty(self) -> None:
        self.assertEqual(read_events(self.path), [])

    def test_read_directory_is_domain_error(self) -> None:
        self.path.mkdir(parents=True)
        with self.assertRaises(EventError) as raised:
            read_events(self.path)
        self.assertIn(str(self.path), str(raised.exception))

    @unittest.skipIf(os.geteuid() == 0, "root ignores file permission bits")
    def test_read_unreadable_file_is_domain_error(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text("", encoding="utf-8")
        self.path.chmod(0)
        self.addCleanup(self.path.chmod, 0o600)
        with self.assertRaises(EventError) as raised:
            read_events(self.path)
        self.assertIn(str(self.path), str(raised.exception))

    def test_read_broken_symlink_is_domain_error(self) -> None:
        self.path.parent.mkdir(parents=True)
        os.symlink(self.path.parent / "no-such-dir" / "target.jsonl", self.path)
        with self.assertRaises(EventError) as raised:
            read_events(self.path)
        message = str(raised.exception)
        self.assertIn(str(self.path), message)
        self.assertIn("symlink", message)

    def test_null_byte_path_is_domain_error(self) -> None:
        # Path("\0") валиден, но open()/lstat() на нём дают сырой
        # ValueError("embedded null byte") вместо доменной EventError.
        for path in ("\0", "dir\0/events.jsonl", self.path.parent / "a\0b"):
            with self.subTest(path=path):
                with self.assertRaises(EventError) as raised:
                    read_events(path)
                self.assertIn("NUL", str(raised.exception))
                with self.assertRaises(EventError):
                    append_event(path, {"type": "t", "title": "x"})


class EventStoreRedactionTest(unittest.TestCase):
    """_redact обходит tuple и ключи словаря, generator secret_values не теряется.

    Находка фаззинга: tuple в detail не редактился, секрет из ключа словаря
    попадал в файл, а generator secret_values исчерпывался на первом поле.
    Не-JSON значения отклоняются до записи и без частичного исчерпания.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "data" / "events.jsonl"

    def test_secret_in_tuple_is_redacted(self) -> None:
        record, _ = append_event(
            self.path,
            {
                "type": "t",
                "title": "x",
                "detail": ({"secret": "SUPERSECRET"}, "SUPERSECRET"),
            },
            secret_values=["SUPERSECRET"],
        )
        self.assertNotIn("SUPERSECRET", self.path.read_text(encoding="utf-8"))
        self.assertEqual(record["detail"], [{"secret": "***"}, "***"])

    def test_secret_in_dict_key_is_redacted(self) -> None:
        record, _ = append_event(
            self.path,
            {
                "type": "t",
                "title": "x",
                "detail": {"SUPERSECRET": 1, "ok": "SUPERSECRET"},
            },
            secret_values=["SUPERSECRET"],
        )
        self.assertNotIn("SUPERSECRET", self.path.read_text(encoding="utf-8"))
        self.assertEqual(record["detail"], {"***": 1, "ok": "***"})

    def test_generator_secret_values_redact_every_field(self) -> None:
        record, _ = append_event(
            self.path,
            {
                "type": "t",
                "title": "SUPERSECRET",
                "detail": "SUPERSECRET",
                "source": "SUPERSECRET",
            },
            secret_values=(item for item in ["SUPERSECRET"]),
        )
        self.assertNotIn("SUPERSECRET", self.path.read_text(encoding="utf-8"))
        self.assertEqual(
            [record["title"], record["detail"], record["source"]], ["***"] * 3
        )

    def test_generator_value_is_domain_error_and_not_consumed(self) -> None:
        values = (item for item in (1, 2, 3))
        with self.assertRaises(EventError):
            append_event(self.path, {"type": "t", "title": "x", "detail": values})
        self.assertFalse(self.path.exists())
        self.assertEqual(list(values), [1, 2, 3])

    def test_object_id_and_received_at_are_domain_error(self) -> None:
        for field in ("id", "received_at"):
            with self.subTest(field=field), self.assertRaises(EventError):
                append_event(self.path, {"type": "t", "title": "x", field: object()})
        self.assertFalse(self.path.exists())

    def test_non_string_top_level_key_is_domain_error(self) -> None:
        for key in (5, object()):
            with self.subTest(key=key), self.assertRaises(EventError):
                append_event(self.path, {key: 1, "type": "t", "title": "x"})
        self.assertFalse(self.path.exists())

    def test_non_json_nested_key_is_domain_error(self) -> None:
        with self.assertRaises(EventError):
            append_event(
                self.path, {"type": "t", "title": "x", "detail": {object(): 1}}
            )
        self.assertFalse(self.path.exists())

    def test_secret_order_is_deterministic_across_hash_seeds(self) -> None:
        # Фаззинг: sorted(set(secret_values), key=len, reverse=True) оставлял
        # равные по длине пересекающиеся секреты в порядке итерации set, а он
        # зависит от PYTHONHASHSEED: 'abcd' → 'a***' или '***d', и
        # content-hash id события различался между процессами.
        root = Path(__file__).resolve().parents[1]
        cases = (
            ("abcd", ("abc", "bcd"), "***d"),
            # longest-first сохранён: длинный секрет применяется первым.
            ("abcd", ("abcd", "abc"), "***"),
        )
        for index, (text, secrets, expected) in enumerate(cases):
            with self.subTest(text=text, secrets=secrets):
                outputs = []
                for seed in ("1", "2"):
                    path = Path(self.tmp.name) / f"{index}-{seed}" / "events.jsonl"
                    completed = subprocess.run(
                        [sys.executable, "-c", _HASH_SEED_SCRIPT, str(path), text, *secrets],
                        capture_output=True,
                        text=True,
                        check=True,
                        cwd=root,
                        env={**os.environ, "PYTHONHASHSEED": seed},
                    )
                    outputs.append(json.loads(completed.stdout))
                self.assertEqual(outputs[0], outputs[1])
                # Лексикографически первый секрет равной длины идёт первым.
                self.assertEqual(outputs[0]["detail"], expected)


class EventStoreFuzzResidualsTest(unittest.TestCase):
    """Остатки фаззинга: строгий JSON, коллизии ключей, after_id, secret_values.

    1) NaN/Infinity не пишутся в events.jsonl как нестрогий JSON:
       не-конечный float отклоняется доменной EventError (fail-closed),
       файл не создаётся.
    2) Коллизия ключей после редактирования (``{"SECRET": 1, "***": 2}``)
       не теряет ключ молча, а даёт EventError.
    3) ``after_id`` сравнивается с id записи строго, как dedup:
       int-id 5 не совпадает с ``after_id="5"``.
    4) Исключение из переданного ``secret_values``-генератора
       оборачивается в EventError, а не пробрасывается сырым.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "data" / "events.jsonl"

    def test_non_finite_float_is_domain_error(self) -> None:
        for value in (float("nan"), float("inf"), float("-inf")):
            events = (
                {"type": "t", "title": "x", "detail": value},
                {"type": "t", "title": "x", "detail": [value]},
                {"type": "t", "title": "x", "detail": {"nested": value}},
            )
            for event in events:
                with self.subTest(value=value, event=event), self.assertRaises(
                    EventError
                ):
                    append_event(self.path, event)
        self.assertFalse(self.path.exists())

    def test_written_events_are_strict_json(self) -> None:
        append_event(self.path, {"type": "t", "title": "x", "detail": 1.5})
        text = self.path.read_text(encoding="utf-8")

        def reject(value: str):
            raise ValueError(f"non-strict JSON constant: {value}")

        for line in text.splitlines():
            json.loads(line, parse_constant=reject)

    def test_key_collision_after_redaction_is_domain_error(self) -> None:
        cases = (
            {"SECRET": 1, "***": 2},
            {"***": 2, "SECRET": 1},
            {"SECRET": {"SECRET": 1, "***": 2}},
            {1: "a", "1": "b"},
        )
        for detail in cases:
            with self.subTest(detail=detail), self.assertRaises(EventError):
                append_event(
                    self.path,
                    {"type": "t", "title": "x", "detail": detail},
                    secret_values=["SECRET"],
                )
        self.assertFalse(self.path.exists())

    def test_after_id_matches_string_ids_only(self) -> None:
        # dedup уже разводит int-id 5 и "5" (EventStoreDedupTest);
        # read_events не должен считать их одним id через str().
        self.path.parent.mkdir(parents=True)
        lines = (
            {"schema": SCHEMA, "id": 5, "type": "t", "title": "int id"},
            {"schema": SCHEMA, "id": "5", "type": "t", "title": "str id"},
            {"schema": SCHEMA, "id": "7", "type": "t", "title": "next"},
        )
        self.path.write_text(
            "".join(json.dumps(item) + "\n" for item in lines), encoding="utf-8"
        )
        events = read_events(self.path, after_id="5")
        self.assertEqual([item["id"] for item in events], ["7"])

    def test_secret_values_generator_error_is_domain_error(self) -> None:
        def failing_late():
            yield "SECRET"
            raise RuntimeError("boom")

        def failing_early():
            raise ValueError("bad secret source")
            yield  # pragma: no cover

        for values in (failing_late(), failing_early()):
            with self.subTest(values=values), self.assertRaises(EventError):
                append_event(
                    self.path, {"type": "t", "title": "x"}, secret_values=values
                )
        self.assertFalse(self.path.exists())


class EventStoreReviewResidualsTest(unittest.TestCase):
    """Low/Nit-находки ревью по PR #398.

    1) Low: ключи верхнего уровня события — фиксированная схема, а не
       данные. ``secret_values=["type"]`` не должен давать ``KeyError`` на
       ``record["type"]`` и не должен оставлять второй ключ ``"***"`` рядом
       с ``"schema"``; значения полей по-прежнему редактируются.
    2) Nit: ``OSError`` на flock/write/flush/fsync оборачивается в доменную
       ``EventError``, как уже обёрнуты open/mkdir.
    3) Nit: строка файла с ``NaN``/``Infinity`` (или ``1e999``) при чтении
       пропускается: writer такие значения запрещает через ``allow_nan=False``,
       значит это не наша запись и downstream снова получил бы невалидный JSON.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "data" / "events.jsonl"
        self.path.parent.mkdir(parents=True)

    def test_secret_matching_top_level_field_name_is_not_redacted(self) -> None:
        record, created = append_event(
            self.path,
            {"type": "t", "title": "type", "detail": "type secret"},
            secret_values=["type"],
        )
        self.assertTrue(created)
        self.assertEqual(record["type"], "t")
        self.assertEqual(record["schema"], SCHEMA)
        # Значения по-прежнему редактируются.
        self.assertEqual(record["title"], "***")
        self.assertEqual(record["detail"], "*** secret")
        self.assertEqual(
            sorted(record),
            ["detail", "id", "received_at", "schema", "title", "type"],
        )

    def test_secret_matching_schema_field_does_not_duplicate_key(self) -> None:
        record, _ = append_event(
            self.path,
            {"schema": SCHEMA, "type": "t", "title": "x"},
            secret_values=["schema"],
        )
        self.assertEqual(record["schema"], SCHEMA)
        line = self.path.read_text(encoding="utf-8").strip()
        self.assertEqual(line.count('"schema"'), 1)
        self.assertNotIn('"***"', line)

    def test_write_io_errors_are_domain_errors(self) -> None:
        cases = (
            (
                "fsync",
                mock.patch(
                    "scripts.event_store.os.fsync",
                    side_effect=OSError(28, "No space left on device"),
                ),
                "No space left",
            ),
            (
                "flock",
                mock.patch(
                    "scripts.event_store.fcntl.flock",
                    side_effect=OSError(5, "Input/output error"),
                ),
                "Input/output",
            ),
        )
        for name, patcher, expected in cases:
            with self.subTest(case=name), patcher:
                with self.assertRaises(EventError) as raised:
                    append_event(self.path, {"type": "t", "title": "x"})
                message = str(raised.exception)
                self.assertIn(str(self.path), message)
                self.assertIn(expected, message)

    def test_read_skips_non_finite_json_lines(self) -> None:
        lines = (
            '{"schema": "fah-event/v1", "id": "nan", "type": "t", "title": "x", "detail": NaN}',
            '{"schema": "fah-event/v1", "id": "inf", "type": "t", "title": "x", "detail": Infinity}',
            '{"schema": "fah-event/v1", "id": "neginf", "type": "t", "title": "x", "detail": -Infinity}',
            '{"schema": "fah-event/v1", "id": "overflow", "type": "t", "title": "x", "detail": 1e999}',
            '{"schema": "fah-event/v1", "id": "nested", "type": "t", "title": "x", "detail": [{"n": NaN}]}',
        )
        valid = json.dumps({"schema": SCHEMA, "id": "ok", "type": "t", "title": "x"})
        self.path.write_text(
            "\n".join(lines) + "\n" + valid + "\n", encoding="utf-8"
        )
        self.assertEqual([item["id"] for item in read_events(self.path)], ["ok"])

    def test_append_dedup_ignores_non_finite_line(self) -> None:
        self.path.write_text(
            '{"schema": "fah-event/v1", "id": "dup", "type": "t", "title": "x", "detail": NaN}\n',
            encoding="utf-8",
        )
        record, created = append_event(
            self.path, {"type": "t", "title": "x", "id": "dup"}
        )
        self.assertTrue(created)
        self.assertEqual(record["id"], "dup")
        self.assertEqual([item["id"] for item in read_events(self.path)], ["dup"])


class EventStoreArgumentAndPathResidualsTest(unittest.TestCase):
    """Остатки фаззинга: путь, ``limit`` и ``run_id`` без сырых исключений.

    1) Путь с lone surrogate вне surrogateescape-диапазона (``"\\ud800"``)
       не кодируется в UTF-8: ``open()``/``lstat()`` бросали сырой
       ``UnicodeEncodeError`` вместо доменной ``EventError``. U+DC80..U+DCFF
       наоборот легально кодируются обратно в исходные байты (``os.fsencode``).
    2) ``limit`` не-int (``1.5``, ``"5"``) падал сырым ``TypeError``:
       сравнение со str или срез списка по float.
    3) ``run_id`` через ``str.isdigit()`` принимал не-ASCII цифры
       (``"١٢٣"``, ``"²"``), а пробелы вокруг цифр (``" 1"``) отклонял,
       хотя ``_event_id`` их strip'ает.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "data" / "events.jsonl"

    def test_unencodable_path_is_domain_error(self) -> None:
        for path in (
            "\ud800",
            f"{self.tmp.name}/\ud800/events.jsonl",
            Path(self.tmp.name) / "\ud800",
        ):
            with self.subTest(path=path):
                with self.assertRaises(EventError) as raised:
                    read_events(path)
                self.assertIn("filesystem", str(raised.exception))
                with self.assertRaises(EventError):
                    append_event(path, {"type": "t", "title": "x"})

    def test_surrogateescape_path_is_not_rejected(self) -> None:
        # U+DC80 кодируется обратно в байт 0x80: это легальный путь, его
        # нельзя отклонять вместе с настоящим lone surrogate.
        path = Path(self.tmp.name) / "events-\udc80.jsonl"
        self.assertEqual(read_events(path), [])

    def test_non_int_limit_is_domain_error(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text("", encoding="utf-8")
        for limit in (1.5, "5", None, [5]):
            with self.subTest(limit=limit), self.assertRaises(EventError):
                read_events(self.path, limit=limit)

    def test_non_ascii_digits_run_id_is_domain_error(self) -> None:
        for run_id in ("١٢٣", "１２３", "²", "12١", "12.3", "-1", ""):
            with self.subTest(run_id=run_id), self.assertRaises(EventError):
                append_event(
                    self.path, {"type": "t", "title": "x", "run_id": run_id}
                )
        self.assertFalse(self.path.exists())

    def test_run_id_is_stripped_before_validation(self) -> None:
        for index, run_id in enumerate((" 1", "2 ", "\t3\n")):
            path = Path(self.tmp.name) / f"strip-{index}" / "events.jsonl"
            record, created = append_event(
                path, {"type": "t", "title": "x", "run_id": run_id}
            )
            self.assertTrue(created)
            self.assertEqual(record["id"], f"run:{run_id.strip()}:t")

    def test_run_id_dedup_uses_stripped_id(self) -> None:
        first, created = append_event(
            self.path, {"type": "t", "title": "x", "run_id": " 1"}
        )
        self.assertTrue(created)
        second, created = append_event(
            self.path, {"type": "t", "title": "x", "run_id": "1"}
        )
        self.assertFalse(created)
        self.assertEqual(second["id"], first["id"])


class EventStoreFinalReviewNitsTest(unittest.TestCase):
    """Ниты финального ревью PR #398.

    1) ``_store_path``: ``Path(None/5/bytes)`` давал сырой ``TypeError``
       вместо доменной ``EventError`` с типом аргумента.
    2) ``limit=True`` проходил как int (bool ⊂ int) и работал как limit 1.
    3) NaN/Infinity как ключ словаря молча приводился к ``"nan"``/``"inf"``,
       хотя как значение отвергается.
    4) ``after_id`` не проверялся: ``None`` был эквивалентен ``""``, а
       ``after_id=1`` совпадал с id ``True`` (``True == 1``).
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "data" / "events.jsonl"

    def test_non_pathlike_path_is_domain_error(self) -> None:
        for path in (None, 5, b"/tmp/events.jsonl"):
            with self.subTest(path=path):
                with self.assertRaises(EventError) as raised:
                    read_events(path)
                message = str(raised.exception)
                self.assertIn("path", message)
                self.assertIn(type(path).__name__, message)
                with self.assertRaises(EventError):
                    append_event(path, {"type": "t", "title": "x"})

    def test_bool_limit_is_domain_error(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text("", encoding="utf-8")
        for limit in (True, False):
            with self.subTest(limit=limit), self.assertRaises(EventError):
                read_events(self.path, limit=limit)
        # Настоящий int по-прежнему работает.
        self.assertEqual(read_events(self.path, limit=1), [])

    def test_non_finite_float_key_is_domain_error(self) -> None:
        for key in (float("nan"), float("inf"), float("-inf")):
            for detail in ({key: 1}, {"nested": {key: 1}}):
                with self.subTest(key=key, detail=detail), self.assertRaises(
                    EventError
                ):
                    append_event(
                        self.path, {"type": "t", "title": "x", "detail": detail}
                    )
        self.assertFalse(self.path.exists())

    def test_finite_float_key_is_written_as_string(self) -> None:
        # Конечный float-ключ json.dumps сам приводит к str: не переусердствуем.
        record, created = append_event(
            self.path, {"type": "t", "title": "x", "detail": {1.5: "v"}}
        )
        self.assertTrue(created)
        self.assertEqual(record["detail"], {"1.5": "v"})

    def test_after_id_must_be_string_or_none(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text(
            _line("1").decode("utf-8")
            + json.dumps(
                {"schema": SCHEMA, "id": True, "type": "t", "title": "bool id"}
            )
            + "\n",
            encoding="utf-8",
        )
        for after_id in (1, True, 5, b"1", ["1"]):
            with self.subTest(after_id=after_id), self.assertRaises(EventError):
                read_events(self.path, after_id=after_id)
        # None документирован как «без фильтра», ровно как "".
        expected = ["1", True]
        self.assertEqual(
            [item["id"] for item in read_events(self.path, after_id=None)], expected
        )
        self.assertEqual(
            [item["id"] for item in read_events(self.path, after_id="")], expected
        )


class EventStoreSecretValuesMaterializationTest(unittest.TestCase):
    """Ниты фаззинга PR #418: ``secret_values`` материализуется один раз.

    1) Stateful ``__str__`` перевычислялся на каждом строковом поле: позднее
       значение могло утечь в запись неотредактированным.
    2) ``__str__``, бросающий ``RuntimeError``, давал сырое исключение из
       ``append_event`` вместо доменной ``EventError``.
    3) ``secret_values``-строка трактовалась как итератор символов:
       редактировались отдельные буквы, а не секрет целиком.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "data" / "events.jsonl"

    def test_stateful_str_is_materialized_once(self) -> None:
        class StatefulSecret:
            def __init__(self) -> None:
                self.calls = 0

            def __str__(self) -> str:
                self.calls += 1
                return "SUPERSECRET" if self.calls == 1 else "benign"

        secret = StatefulSecret()
        record, _ = append_event(
            self.path,
            {"type": "t", "title": "SUPERSECRET", "detail": "SUPERSECRET"},
            secret_values=[secret],
        )
        self.assertEqual(secret.calls, 1)
        self.assertEqual([record["title"], record["detail"]], ["***", "***"])
        self.assertNotIn("SUPERSECRET", self.path.read_text(encoding="utf-8"))

    def test_raising_str_is_domain_error(self) -> None:
        class BrokenSecret:
            def __str__(self) -> str:
                raise RuntimeError("boom")

        with self.assertRaises(EventError) as raised:
            append_event(
                self.path,
                {"type": "t", "title": "x"},
                secret_values=[BrokenSecret()],
            )
        self.assertIn("boom", str(raised.exception))
        self.assertFalse(self.path.exists())

    def test_string_secret_values_is_one_secret(self) -> None:
        record, _ = append_event(
            self.path,
            {"type": "t", "title": "abc", "detail": "abcd"},
            secret_values="abc",
        )
        # Посимвольно было бы "*********" и "*********d": строка — один секрет.
        self.assertEqual(record["title"], "***")
        self.assertEqual(record["detail"], "***d")
        self.assertEqual(redact_text("abcd", "abc"), "***d")

    def test_redact_text_materializes_stateful_str_once(self) -> None:
        class StatefulSecret:
            def __init__(self) -> None:
                self.calls = 0

            def __str__(self) -> str:
                self.calls += 1
                return "SUPERSECRET" if self.calls == 1 else "benign"

        secret = StatefulSecret()
        # Прямой вызов: append_event материализует секреты заранее и не
        # проверил бы повторный str() внутри redact_text.
        self.assertEqual(redact_text("SUPERSECRET", [secret]), "***")
        self.assertEqual(secret.calls, 1)

    def test_redact_text_ignores_empty_secret(self) -> None:
        # Пустая строка как «секрет» дала бы "***a***b***c***" через
        # str.replace("", "***"): она обязана отбрасываться.
        self.assertEqual(redact_text("abc", [""]), "abc")


if __name__ == "__main__":
    unittest.main()
