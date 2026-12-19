import json
import sqlite3
import tempfile
import threading
import time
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

    def test_open_sessions_with_latest_opened_and_their_messages_in_order(self):
        self.store.open_session("s1", "/p", "claude-code")
        self.store.add_message("s1", "reply", "раз")
        self.store.open_session("s2", "/q", "opencode")
        self.store.add_message("s1", "reply", "два")
        self.store.select_session("s2")
        self.store.open_session("s3", "/gone", "opencode")
        self.store.add_message("s3", "reply", "секрет")
        self.store.close_session("s3")

        events, last = self.store.state()

        self.assertEqual(
            [("session.opened", "s1"), ("session.opened", "s2"), ("message.created", "s1"), ("message.created", "s1")],
            sorted(((event.type, event.data["session_id"]) for event in events), key=lambda pair: pair[0] != "session.opened"),
        )
        self.assertEqual([event.n for event in events], sorted(event.n for event in events))
        opened = {event.data["session_id"]: event.data for event in events if event.type == "session.opened"}
        self.assertEqual(("/p", "claude-code"), (opened["s1"]["cwd"], opened["s1"]["harness"]))
        self.assertEqual(["раз", "два"], [event.data["text"] for event in events if event.type == "message.created"])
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
