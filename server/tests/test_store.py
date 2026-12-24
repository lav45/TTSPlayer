import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tts_server.store import TITLE_CHARS, Store, title


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "server.db"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)

    def events(self):
        return self.store.events_after(0)

    def rows(self, sql):
        database = sqlite3.connect(self.path)
        self.addCleanup(database.close)
        return database.execute(sql).fetchall()


class OpenSessionTest(StoreTestCase):
    def test_new_session_writes_one_event_and_returns_true(self):
        created = self.store.open_session("s1", "/proj", "opencode")

        self.assertTrue(created)
        events = self.events()
        self.assertEqual(["session.opened"], [event.type for event in events])
        self.assertEqual(
            {"session_id": "s1", "cwd": "/proj", "harness": "opencode", "at": events[0].at},
            events[0].data,
        )

    def test_closed_session_is_opened_again_with_new_fields(self):
        self.store.open_session("s1", "/old", "opencode")
        self.store.close_session("s1")

        reopened = self.store.open_session("s1", "/new", "claude-code")

        self.assertTrue(reopened)
        last = self.events()[-1]
        self.assertEqual(("session.opened", "/new", "claude-code"), (last.type, last.data["cwd"], last.data["harness"]))
        self.assertFalse(self.store.open_session("s1", "/new", "claude-code"))

    def test_repeat_returns_false_and_writes_no_event(self):
        self.store.open_session("s1", "/proj", "opencode")

        created = self.store.open_session("s1", "/other", "claude-code")

        self.assertFalse(created)
        self.assertEqual(1, len(self.events()))


class AddMessageTest(StoreTestCase):
    def test_returns_number_of_its_message_created_event(self):
        self.store.open_session("s1", "/proj", "opencode")

        number = self.store.add_message("s1", "reply", "привет")

        events = self.events()
        self.assertEqual(["session.opened", "message.created"], [event.type for event in events])
        self.assertEqual(events[1].n, number)
        self.assertEqual(
            {"id": number, "session_id": "s1", "kind": "reply", "title": "привет", "at": events[1].at},
            events[1].data,
        )
        self.assertEqual(
            {"id": number, "session_id": "s1", "kind": "reply", "text": "привет", "at": events[1].at},
            self.store.message("s1", number),
        )

    def test_numbers_grow_by_one_with_every_event(self):
        self.store.open_session("s1", "/proj", "opencode")

        first = self.store.add_message("s1", "reply", "раз")
        second = self.store.add_message("s1", "intermediate", "два")

        self.assertEqual([1, 2, 3], [event.n for event in self.events()])
        self.assertEqual((2, 3), (first, second))

    def test_closed_session_is_opened_again_with_its_fields_first(self):
        self.store.open_session("s1", "/proj", "opencode")
        self.store.close_session("s1")

        number = self.store.add_message("s1", "reply", "снова")

        events = self.events()
        self.assertEqual(["session.opened", "session.closed", "session.opened", "message.created"],
                         [event.type for event in events])
        self.assertEqual(("/proj", "opencode"), (events[2].data["cwd"], events[2].data["harness"]))
        self.assertEqual(events[3].n, number)

    def test_unknown_session_is_opened_without_cwd_first(self):
        number = self.store.add_message("s9", "question", "вопрос")

        events = self.events()
        self.assertEqual(["session.opened", "message.created"], [event.type for event in events])
        self.assertIsNone(events[0].data["cwd"])
        self.assertEqual("s9", events[0].data["session_id"])
        self.assertEqual(2, number)


class CloseSessionTest(StoreTestCase):
    def test_writes_closed_event_and_keeps_messages_with_their_events(self):
        self.store.open_session("s1", "/proj", "opencode")
        number = self.store.add_message("s1", "reply", "раз")

        self.store.close_session("s1")

        events = self.events()
        self.assertEqual(["session.opened", "message.created", "session.closed"], [event.type for event in events])
        self.assertEqual({"session_id": "s1"}, events[-1].data)
        self.assertEqual("раз", self.store.message("s1", number)["text"])

    def test_second_close_writes_no_event(self):
        self.store.open_session("s1", "/proj", "opencode")
        self.store.close_session("s1")

        self.store.close_session("s1")

        self.assertEqual(["session.opened", "session.closed"], [event.type for event in self.events()])

    def test_unknown_session_writes_no_event(self):
        self.store.close_session("nope")

        self.assertEqual([], self.events())


class TransactionTest(StoreTestCase):
    def test_operations_inside_transaction_roll_back_together(self):
        with self.assertRaises(RuntimeError):
            with self.store.transaction() as db:
                self.store.open_session("s1", "/p", "h")
                db.execute("INSERT INTO meta (key, value) VALUES ('probe', '1')")
                raise RuntimeError("сбой после операций")

        self.assertEqual([], self.events())
        self.assertEqual([], self.rows("SELECT * FROM meta WHERE key = 'probe'"))

    def test_operations_inside_transaction_commit_together(self):
        with self.store.transaction() as db:
            self.store.open_session("s1", "/p", "h")
            db.execute("INSERT INTO meta (key, value) VALUES ('probe', '1')")

        self.assertEqual(["session.opened"], [event.type for event in self.events()])
        self.assertEqual([("probe", "1")], self.rows("SELECT * FROM meta WHERE key = 'probe'"))


class SelectSessionTest(StoreTestCase):
    def test_known_session_writes_event_and_returns_true(self):
        self.store.open_session("s1", "/proj", "opencode")

        selected = self.store.select_session("s1")

        last = self.events()[-1]
        self.assertTrue(selected)
        self.assertEqual(("session.selected", {"session_id": "s1"}), (last.type, last.data))

    def test_unknown_session_returns_false_without_event(self):
        selected = self.store.select_session("nope")

        self.assertFalse(selected)
        self.assertEqual([], self.events())


class StateTest(StoreTestCase):
    def test_empty_store_has_no_events_and_zero_last_number(self):
        self.assertEqual(([], 0), self.store.state())

    def test_opened_events_of_active_sessions_only_in_order(self):
        """Сообщения сессий в состояние не входят: клиент берёт их постранично (К6)."""
        self.store.open_session("s1", "/p", "claude-code")
        self.store.add_message("s1", "reply", "раз")
        self.store.open_session("s2", "/q", "opencode")
        self.store.select_session("s2")
        self.store.open_session("s3", "/gone", "opencode")
        self.store.close_session("s3")

        events, last = self.store.state()

        self.assertEqual([("session.opened", "s1"), ("session.opened", "s2")],
                         [(event.type, event.data["session_id"]) for event in events])
        self.assertEqual(("/p", "claude-code"), (events[0].data["cwd"], events[0].data["harness"]))
        self.assertEqual(self.events()[-1].n, last)

    def test_numbers_increase_through_the_whole_list(self):
        self.store.open_session("s1", "/p", "opencode")
        self.store.add_message("s1", "reply", "раз")
        self.store.open_session("s2", "/q", "opencode")

        events, _ = self.store.state()

        numbers = [event.n for event in events]
        self.assertEqual(sorted(set(numbers)), numbers)

    def test_reopened_session_has_only_its_latest_opened_event(self):
        self.store.open_session("s1", "/old", "opencode")
        self.store.add_message("s1", "reply", "старое")
        self.store.close_session("s1")
        self.store.open_session("s1", "/new", "claude-code")

        events, _ = self.store.state()

        self.assertEqual([("session.opened", "/new")], [(event.type, event.data["cwd"]) for event in events])

    def test_last_number_counts_events_state_does_not_hold(self):
        self.store.open_session("s1", "/p", "opencode")
        self.store.select_session("s1")

        events, last = self.store.state()

        self.assertEqual(1, len(events))
        self.assertEqual(2, last)


class ActiveSessionsTest(StoreTestCase):
    def test_active_sessions_by_opening_time_with_their_latest_fields(self):
        self.store.open_session("s1", "/old", "opencode")
        self.store.open_session("s2", "/q", "opencode")
        self.store.open_session("s3", "/gone", "opencode")
        self.store.close_session("s3")
        self.store.close_session("s1")
        self.store.open_session("s1", "/new", "claude-code")

        sessions = self.store.active_sessions()

        opened = {event.data["session_id"]: event.at for event in self.events() if event.type == "session.opened"}
        self.assertEqual(
            [{"session_id": "s2", "cwd": "/q", "harness": "opencode", "at": opened["s2"]},
             {"session_id": "s1", "cwd": "/new", "harness": "claude-code", "at": opened["s1"]}],
            sessions,
        )

    def test_empty_store_has_no_active_sessions(self):
        self.assertEqual([], self.store.active_sessions())


class ActiveSessionsStorageTest(StoreTestCase):
    def test_open_time_is_kept_in_the_session_row(self):
        self.store.open_session("s1", "/p", "opencode")
        self.store.open_session("s2", "/q", "opencode")
        self.store.close_session("s1")
        self.store.open_session("s1", "/p", "opencode")
        opened = [(event.n, event.at) for event in self.events() if event.type == "session.opened"]

        rows = self.rows("SELECT session_id, opened_n, opened_at FROM sessions ORDER BY session_id")

        self.assertEqual([("s1", *opened[2]), ("s2", *opened[1])], rows)

    def test_active_sessions_and_state_do_not_read_the_journal(self):
        self.store.open_session("s1", "/p", "opencode")
        with self.store.transaction() as db:
            db.execute("DELETE FROM events")

        events, _ = self.store.state()

        self.assertEqual(["s1"], [session["session_id"] for session in self.store.active_sessions()])
        self.assertEqual(["s1"], [event.data["session_id"] for event in events])

    def test_file_without_open_time_gets_it_from_the_latest_opened_event(self):
        self.store.open_session("s1", "/p", "opencode")
        self.store.close_session("s1")
        self.store.open_session("s1", "/p", "opencode")
        self.store.open_session("s2", "/q", "opencode")
        expected = self.store.state()
        self.store.close()
        with sqlite3.connect(self.path) as db:
            db.executescript(
                "ALTER TABLE sessions DROP COLUMN opened_n; ALTER TABLE sessions DROP COLUMN opened_at;"
            )
        db.close()

        self.store = Store(self.path)
        self.addCleanup(self.store.close)

        self.assertEqual(expected, self.store.state())


class MessageTest(StoreTestCase):
    def test_number_of_another_session_gives_none(self):
        number = self.store.add_message("s1", "reply", "раз")
        self.store.open_session("s2", "/q", "opencode")

        self.assertIsNone(self.store.message("s2", number))
        self.assertIsNone(self.store.message("s1", number + 100))


class PageTest(StoreTestCase):
    def fill(self, count, session_id="s1"):
        return [self.store.add_message(session_id, "reply", f"сообщение {index}") for index in range(count)]

    def ids(self, page):
        return [item["id"] for item in page["data"]]

    def test_without_iterator_gives_newest_in_ascending_order(self):
        numbers = self.fill(25)

        page = self.store.page("s1", None, 10)

        self.assertEqual(numbers[15:], self.ids(page))
        self.assertEqual((str(numbers[-1]), f"-{numbers[15]}", False), (page["iterator"], page["prevIterator"], page["done"]))
        events = {event.n: event for event in self.events()}
        self.assertEqual({"id": numbers[15], "kind": "reply", "title": "сообщение 15", "at": events[numbers[15]].at},
                         page["data"][0])

    def test_minus_iterator_steps_back_until_done(self):
        numbers = self.fill(25)
        first = self.store.page("s1", None, 10)

        second = self.store.page("s1", first["prevIterator"], 10)
        third = self.store.page("s1", second["prevIterator"], 10)

        self.assertEqual((numbers[5:15], False), (self.ids(second), second["done"]))
        self.assertEqual((numbers[:5], True), (self.ids(third), third["done"]))

    def test_iterator_steps_forward_until_done(self):
        numbers = self.fill(25)
        older = self.store.page("s1", f"-{numbers[15]}", 10)

        newer = self.store.page("s1", older["iterator"], 10)

        self.assertEqual((numbers[15:], True), (self.ids(newer), newer["done"]))

    def test_nothing_further_gives_empty_page_without_iterators(self):
        numbers = self.fill(3)

        page = self.store.page("s1", str(numbers[-1]), 10)

        self.assertEqual({"data": [], "iterator": None, "prevIterator": None, "done": True}, page)

    def test_only_messages_of_the_session(self):
        own = self.fill(2)
        self.fill(2, "s2")

        self.assertEqual(own, self.ids(self.store.page("s1", None, 10)))

    def test_closed_session_is_paged_and_unknown_gives_none(self):
        numbers = self.fill(2)
        self.store.close_session("s1")

        self.assertEqual(numbers, self.ids(self.store.page("s1", None, 10)))
        self.assertIsNone(self.store.page("nope", None, 10))


class PurgeTest(StoreTestCase):
    NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
    RETENTION = timedelta(days=30)

    def message_at(self, session_id, moment):
        """Сообщение со временем moment (часовой пояс — свой у каждого: сравнивается время, а не строка)."""
        number = self.store.add_message(session_id, "reply", "текст")
        with self.store.transaction() as db:
            db.execute("UPDATE messages SET at = ? WHERE id = ?", (moment.isoformat(), number))
        return number

    def test_removes_message_older_than_retention_with_its_event_and_keeps_younger(self):
        old = self.message_at("s1", (self.NOW - self.RETENTION - timedelta(hours=1)).astimezone(timezone(timedelta(hours=-7))))
        young = self.message_at("s1", (self.NOW - self.RETENTION + timedelta(hours=1)).astimezone(timezone(timedelta(hours=5))))

        removed = self.store.purge(self.NOW, self.RETENTION)

        self.assertEqual(1, removed)
        self.assertIsNone(self.store.message("s1", old))
        self.assertIsNotNone(self.store.message("s1", young))
        self.assertEqual([young], [event.n for event in self.events() if event.type == "message.created"])

    def test_closed_session_left_without_messages_disappears_active_stays(self):
        self.message_at("gone", self.NOW - self.RETENTION * 2)
        self.store.close_session("gone")
        self.message_at("active", self.NOW - self.RETENTION * 2)

        self.store.purge(self.NOW, self.RETENTION)

        self.assertIsNone(self.store.page("gone", None, 10))
        self.assertEqual(["active"], [session["session_id"] for session in self.store.active_sessions()])
        self.assertEqual([("active",)], self.rows("SELECT session_id FROM sessions"))

    def test_removed_session_loses_its_journal_events_active_session_keeps_them(self):
        self.message_at("gone", self.NOW - self.RETENTION * 2)
        self.store.select_session("gone")
        self.store.close_session("gone")
        self.message_at("active", self.NOW - self.RETENTION * 2)

        self.store.purge(self.NOW, self.RETENTION)

        sessions = {event.data["session_id"] for event in self.events()}
        self.assertEqual({"active"}, sessions)
        self.assertEqual(["session.opened"], [event.type for event in self.events()])

    def test_session_selected_older_than_retention_is_removed_younger_stays(self):
        self.message_at("s1", self.NOW)
        self.store.select_session("s1")
        self.store.select_session("s1")
        old, young = [event.n for event in self.events() if event.type == "session.selected"]
        with self.store.transaction() as db:
            db.execute("UPDATE events SET at = ? WHERE n = ?", ((self.NOW - self.RETENTION * 2).isoformat(), old))

        self.store.purge(self.NOW, self.RETENTION)

        self.assertEqual([young], [event.n for event in self.events() if event.type == "session.selected"])

    def test_removed_sessions_are_passed_to_registered_forgetters_in_the_same_transaction(self):
        calls = []
        self.store.on_sessions_removed(lambda db, session_ids: calls.append((db, sorted(session_ids))))
        self.message_at("gone", self.NOW - self.RETENTION * 2)
        self.store.close_session("gone")
        self.message_at("active", self.NOW - self.RETENTION * 2)

        self.store.purge(self.NOW, self.RETENTION)

        self.assertEqual([["gone"]], [session_ids for _, session_ids in calls])

    def test_forgetters_are_not_called_when_no_session_is_removed(self):
        calls = []
        self.store.on_sessions_removed(lambda db, session_ids: calls.append(session_ids))
        self.message_at("s1", self.NOW)

        self.store.purge(self.NOW, self.RETENTION)

        self.assertEqual([], calls)

    def test_expired_messages_are_found_by_index_not_by_scan(self):
        self.message_at("s1", self.NOW)

        with self.store.transaction() as db:
            plan = db.execute(
                "EXPLAIN QUERY PLAN DELETE FROM messages WHERE julianday(at) < julianday(?) - ?",
                (self.NOW.isoformat(), 30.0),
            ).fetchall()

        self.assertIn("USING INDEX messages_by_time", " ".join(row[3] for row in plan))

    def test_closed_session_with_young_message_stays(self):
        young = self.message_at("s1", self.NOW)
        self.store.close_session("s1")

        self.store.purge(self.NOW, self.RETENTION)

        self.assertEqual([young], [item["id"] for item in self.store.page("s1", None, 10)["data"]])

    def test_numbers_keep_growing_after_the_last_events_are_deleted(self):
        last = self.message_at("s1", self.NOW - self.RETENTION * 2)
        self.store.purge(self.NOW, self.RETENTION)

        number = self.store.add_message("s1", "reply", "два")

        self.assertGreater(number, last)


class LastNumberTest(StoreTestCase):
    def test_empty_store_gives_zero(self):
        self.assertEqual(0, self.store.last_number())

    def test_is_number_of_the_last_event_written(self):
        self.store.open_session("s1", "/proj", "opencode")
        self.store.add_message("s1", "reply", "раз")
        self.store.close_session("s1")

        self.assertEqual(self.events()[-1].n, self.store.last_number())


class WaitAfterTest(StoreTestCase):
    def after_delay(self, action, delay=0.2):
        timer = threading.Timer(delay, action)
        timer.start()
        self.addCleanup(timer.join)

    def test_returns_existing_events_at_once(self):
        self.store.open_session("s1", "/p", "opencode")

        started = time.monotonic()
        events = self.store.wait_after(0, 5)

        self.assertEqual(["session.opened"], [event.type for event in events])
        self.assertLess(time.monotonic() - started, 1)

    def test_returns_event_written_by_another_thread_before_the_timeout(self):
        self.after_delay(lambda: self.store.open_session("s1", "/p", "opencode"))

        started = time.monotonic()
        events = self.store.wait_after(0, 5)

        self.assertEqual(["session.opened"], [event.type for event in events])
        self.assertLess(time.monotonic() - started, 1)

    def test_times_out_with_empty_list_when_nothing_new(self):
        self.store.open_session("s1", "/p", "opencode")
        last = self.events()[-1].n

        started = time.monotonic()
        events = self.store.wait_after(last, 0.2)

        self.assertEqual([], events)
        self.assertGreaterEqual(time.monotonic() - started, 0.15)
        self.assertLess(time.monotonic() - started, 1)

    def test_wake_interrupts_waiting(self):
        self.after_delay(self.store.wake)

        started = time.monotonic()
        events = self.store.wait_after(0, 5)

        self.assertEqual([], events)
        self.assertLess(time.monotonic() - started, 1)

    def test_waiting_started_after_wake_returns_at_once(self):
        self.store.wake()

        started = time.monotonic()
        events = self.store.wait_after(0, 5)

        self.assertEqual([], events)
        self.assertLess(time.monotonic() - started, 1)


class PersistenceTest(StoreTestCase):
    def reopen(self):
        self.store.close()
        self.store = Store(self.path)
        self.addCleanup(self.store.close)

    def test_epoch_is_kept_when_the_same_file_is_reopened(self):
        epoch = self.store.epoch

        self.reopen()

        self.assertEqual(epoch, self.store.epoch)

    def test_epoch_differs_between_new_files(self):
        other = Store(self.path.with_name("other.db"))
        self.addCleanup(other.close)

        self.assertNotEqual(self.store.epoch, other.epoch)

    def test_file_written_before_closed_mark_keeps_its_data_and_sessions_stay_active(self):
        self.store.close()
        old = self.path.with_name("old.db")
        with sqlite3.connect(old) as db:
            db.executescript("""
                CREATE TABLE sessions (session_id TEXT PRIMARY KEY, cwd TEXT, harness TEXT NOT NULL);
                CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, kind TEXT NOT NULL,
                                       text TEXT NOT NULL, at TEXT NOT NULL);
                INSERT INTO sessions VALUES ('s1', '/proj', 'opencode');
                INSERT INTO messages VALUES (2, 's1', 'reply', 'раз', '2026-12-19T10:00:00+01:00');
            """)
        db.close()

        self.store = Store(old)
        self.addCleanup(self.store.close)

        self.assertEqual("раз", self.store.message("s1", 2)["text"])
        self.assertFalse(self.store.open_session("s1", "/proj", "opencode"))
        self.store.close_session("s1")
        self.assertEqual("session.closed", self.events()[-1].type)

    def test_message_created_written_with_text_loses_it_on_open(self):
        """Журнал, записанный до К6, хранил текст в message.created: теперь текст — только по номеру сообщения."""
        self.store.open_session("s1", "/proj", "opencode")
        number = self.store.add_message("s1", "reply", "раз")
        with self.store.transaction() as db:
            db.execute(
                "UPDATE events SET data = json_insert(data, '$.text', 'раз') WHERE type = 'message.created'"
            )
        self.assertIn("text", self.events()[-1].data)

        self.reopen()

        created = self.events()[-1]
        self.assertEqual(("message.created", number), (created.type, created.data["id"]))
        self.assertNotIn("text", created.data)
        self.assertEqual("раз", self.store.message("s1", number)["text"])

    def test_message_created_without_title_gets_it_from_text_on_open(self):
        """Журнал, записанный до заголовков: message.created получает title из текста сообщения."""
        number = self.store.add_message("s1", "reply", "раз\nдва")
        with self.store.transaction() as db:
            db.execute("UPDATE events SET data = json_remove(data, '$.title') WHERE type = 'message.created'")
        self.assertNotIn("title", self.events()[-1].data)

        self.reopen()

        self.assertEqual((number, "раз два"), (self.events()[-1].data["id"], self.events()[-1].data["title"]))

    def test_sessions_messages_and_events_survive_reopening(self):
        self.store.open_session("s1", "/proj", "opencode")
        number = self.store.add_message("s1", "reply", "раз")
        events = self.events()

        self.reopen()

        self.assertEqual(events, self.events())
        self.assertFalse(self.store.open_session("s1", "/proj", "opencode"))
        self.assertEqual(number + 1, self.store.add_message("s1", "reply", "два"))


class TransactionIsolationTest(StoreTestCase):
    def test_reader_does_not_see_event_of_a_transaction_that_rolls_back(self):
        inserted = threading.Event()
        release = threading.Event()

        def failing_writer():
            try:
                with self.store.transaction():
                    self.store._record(1, "session.selected", {"session_id": "s1"}, "2026-12-19T00:00:00+00:00")
                    inserted.set()
                    release.wait()
                    raise RuntimeError("отказ посреди транзакции")
            except RuntimeError:
                pass

        seen = []
        writer = threading.Thread(target=failing_writer)
        reader = threading.Thread(target=lambda: seen.extend(self.store.events_after(0)))
        writer.start()
        inserted.wait()
        reader.start()
        reader.join(timeout=0.3)
        release.set()
        writer.join()
        reader.join()

        self.assertEqual([], seen)

    def test_failure_in_the_middle_of_add_message_leaves_no_trace(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.add_message("s1", "reply", None)

        self.assertEqual([], self.events())
        self.assertEqual([], self.rows("SELECT session_id FROM sessions"))
        self.assertEqual([], self.rows("SELECT id FROM messages"))


class TitleTest(unittest.TestCase):
    def test_short_text_is_one_line(self):
        self.assertEqual("раз два три", title("  раз\n\nдва\tтри "))

    def test_long_text_is_cut_by_word_with_mark_within_limit(self):
        text = " ".join(f"слово{i}," for i in range(60))

        cut = title(text)

        self.assertLessEqual(len(cut), TITLE_CHARS)
        self.assertTrue(cut.endswith("…"))
        self.assertTrue(text.startswith(cut.removesuffix("…")))
        self.assertTrue(cut.removesuffix("…")[-1].isdigit())  # без запятой перед «…»
        self.assertGreater(len(cut), TITLE_CHARS - 12)

    def test_text_of_limit_length_is_whole(self):
        self.assertEqual("я" * TITLE_CHARS, title("я" * TITLE_CHARS))

    def test_word_longer_than_limit_is_cut_by_chars(self):
        cut = title("я" * (TITLE_CHARS * 2))

        self.assertEqual(("я" * (TITLE_CHARS - 1)) + "…", cut)
