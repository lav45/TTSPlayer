import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from tts_server.store import Store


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
            {"id": number, "session_id": "s1", "kind": "reply", "text": "привет", "at": events[1].at},
            events[1].data,
        )

    def test_numbers_grow_by_one_with_every_event(self):
        self.store.open_session("s1", "/proj", "opencode")

        first = self.store.add_message("s1", "reply", "раз")
        second = self.store.add_message("s1", "intermediate", "два")

        self.assertEqual([1, 2, 3], [event.n for event in self.events()])
        self.assertEqual((2, 3), (first, second))

    def test_unknown_session_is_opened_without_cwd_first(self):
        number = self.store.add_message("s9", "question", "вопрос")

        events = self.events()
        self.assertEqual(["session.opened", "message.created"], [event.type for event in events])
        self.assertIsNone(events[0].data["cwd"])
        self.assertEqual("s9", events[0].data["session_id"])
        self.assertEqual(2, number)


class CloseSessionTest(StoreTestCase):
    def test_writes_event_and_removes_session_with_its_messages(self):
        self.store.open_session("s1", "/proj", "opencode")
        self.store.add_message("s1", "reply", "раз")
        self.store.open_session("s2", "/other", "opencode")
        self.store.add_message("s2", "reply", "два")

        self.store.close_session("s1")

        last = self.events()[-1]
        self.assertEqual(("session.closed", {"session_id": "s1"}), (last.type, last.data))
        self.assertEqual([("s2",)], self.rows("SELECT session_id FROM sessions"))
        self.assertEqual([("s2",)], self.rows("SELECT session_id FROM messages"))

    def test_messages_of_closed_session_leave_the_journal_others_stay(self):
        self.store.open_session("s1", "/proj", "opencode")
        self.store.add_message("s1", "reply", "секрет")
        self.store.open_session("s2", "/other", "opencode")
        self.store.add_message("s2", "reply", "два")

        self.store.close_session("s1")

        events = self.events()
        self.assertEqual(
            ["session.opened", "session.opened", "message.created", "session.closed"],
            [event.type for event in events],
        )
        self.assertEqual(["s2"], [event.data["session_id"] for event in events if event.type == "message.created"])
        self.assertNotIn("секрет", json.dumps([event.data for event in events], ensure_ascii=False))

    def test_numbers_keep_growing_after_the_last_events_are_deleted(self):
        self.store.open_session("s1", "/proj", "opencode")
        last = self.store.add_message("s1", "reply", "раз")
        self.store.close_session("s1")

        self.store.open_session("s1", "/proj", "opencode")
        number = self.store.add_message("s1", "reply", "два")

        self.assertGreater(number, last)
        numbers = [event.n for event in self.events()]
        self.assertEqual(sorted(set(numbers)), numbers)
        self.assertEqual(numbers[-1], number)

    def test_unknown_session_writes_no_event(self):
        self.store.close_session("nope")

        self.assertEqual([], self.events())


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

    def test_sessions_messages_and_events_survive_reopening(self):
        self.store.open_session("s1", "/proj", "opencode")
        number = self.store.add_message("s1", "reply", "раз")
        events = self.events()

        self.reopen()

        self.assertEqual(events, self.events())
        self.assertFalse(self.store.open_session("s1", "/proj", "opencode"))
        self.assertEqual(number + 1, self.store.add_message("s1", "reply", "два"))


class TransactionTest(StoreTestCase):
    def test_reader_does_not_see_event_of_a_transaction_that_rolls_back(self):
        inserted = threading.Event()
        release = threading.Event()

        def failing_writer():
            try:
                with self.store._transaction():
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
