"""Входящая таблица и разборщик: порядок разбора, упавшие записи, сохранность при остановке и перезапуске. Обработчик —
запись вызовов теста; ожидание разбора — по его событиям, не sleep."""

import contextlib
import http.client
import io
import json
import os
import queue
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import tts_server
from tts_server import inbox as inbox_module
from tts_server.inbox import Inbox, Stopped
from tts_server.store import Store

# Сколько тест ждёт вызов обработчика, с
WAIT = 5


class InboxTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "server.db"
        self.calls = queue.Queue()

    def open_inbox(self, handle=None, store_class=Store):
        self.store = store_class(self.database)
        self.addCleanup(self.store.close)
        inbox = Inbox(self.store, handle or self.record)
        self.addCleanup(inbox.stop)
        return inbox

    def record(self, event, data, _stopping):
        self.calls.put((event, data["n"]))
        return None

    def next_call(self):
        return self.calls.get(timeout=WAIT)

    def pending(self):
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            return db.execute("SELECT event, body FROM inbox WHERE failed IS NULL ORDER BY id").fetchall()


class OrderTest(InboxTestCase):
    def test_records_of_one_session_are_handled_in_arrival_order(self):
        inbox = self.open_inbox()
        for n in range(5):
            inbox.accept("stop", {"session_id": "s1", "n": n})

        inbox.start()

        self.assertEqual([("stop", n) for n in range(5)], [self.next_call() for _ in range(5)])

    def test_next_record_of_a_session_waits_for_the_one_being_handled(self):
        release = threading.Event()
        handled = []

        def slow(event, data, _stopping):
            handled.append(data["n"])
            if data["n"] == 0:
                self.calls.put("first")
                release.wait(WAIT)
            self.calls.put(data["n"])

        inbox = self.open_inbox(slow)
        inbox.start()
        inbox.accept("stop", {"session_id": "s1", "n": 0})
        inbox.accept("stop", {"session_id": "s1", "n": 1})
        self.assertEqual("first", self.next_call())

        self.assertEqual([0], handled)
        release.set()
        self.assertEqual([0, 1], [self.next_call(), self.next_call()])

    def test_other_session_is_not_held_by_a_slow_one(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def slow(event, data, _stopping):
            if data["session_id"] == "slow":
                release.wait(WAIT)
            self.calls.put(data["session_id"])

        inbox = self.open_inbox(slow)
        inbox.start()
        inbox.accept("prompt", {"session_id": "slow", "n": 0})

        inbox.accept("stop", {"session_id": "fast", "n": 1})

        self.assertEqual("fast", self.next_call())
        release.set()
        self.assertEqual("slow", self.next_call())


class FailureTest(InboxTestCase):
    def test_failed_record_is_marked_reported_and_not_repeated(self):
        attempts = []

        def failing(event, data, stopping):
            if data["n"] == 0:
                attempts.append(data["n"])
                raise ValueError("битая запись")
            return self.record(event, data, stopping)

        inbox = self.open_inbox(failing)
        inbox.accept("stop", {"session_id": "s1", "n": 0})
        inbox.accept("stop", {"session_id": "s1", "n": 1})
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            inbox.start()
            self.assertEqual(("stop", 1), self.next_call())
            inbox.stop()

        self.assertEqual([0], attempts)
        self.assertIn("битая запись", stderr.getvalue())
        self.assertEqual([], self.pending())
        restarted = self.open_inbox(failing)
        restarted.start()
        restarted.accept("end", {"session_id": "s1", "n": 2})
        self.assertEqual(("end", 2), self.next_call())
        self.assertEqual([0], attempts)


class Failing:
    """Соединение, на котором запрос с началом из `broken["prefixes"]` бросает OperationalError, пока
    `broken["fails"]` не дойдёт до 0; None — всегда."""

    def __init__(self, db, broken):
        self.db, self.broken = db, broken

    def execute(self, sql, *args):
        broken = self.broken
        if broken["fails"] != 0 and sql.lstrip().startswith(broken["prefixes"]):
            if broken["fails"] is not None:
                broken["fails"] -= 1
            # как настоящая ошибка sqlite: код SQLITE_BUSY
            error = sqlite3.OperationalError("database is locked")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error
        return self.db.execute(sql, *args)


def failing_store(prefixes, fails):
    """Класс Store, соединение транзакции которого — Failing; поломку меняет `<класс>.broken`."""

    class FailingStore(Store):
        broken = {"prefixes": prefixes, "fails": fails}

        @contextmanager
        def transaction(self):
            with super().transaction() as db:
                yield Failing(db, FailingStore.broken)

    return FailingStore


class BrokenDatabaseTest(InboxTestCase):
    def test_result_not_recorded_is_reported_and_session_goes_on(self):
        self.enterContext(mock.patch.object(inbox_module, "RESULT_RETRY", 0.01))
        broken = failing_store(("DELETE FROM inbox", "UPDATE inbox"), None)
        inbox = self.open_inbox(store_class=broken)
        inbox.accept("stop", {"session_id": "s1", "n": 0})
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            inbox.start()
            self.assertEqual(("stop", 0), self.next_call())
            # итог первой записи не записался, а следующая запись сессии всё же разбирается
            inbox.accept("stop", {"session_id": "s1", "n": 1})
            self.assertEqual(("stop", 1), self.next_call())
            stopper = threading.Thread(target=inbox.stop)
            stopper.start()
            stopper.join(WAIT)

        self.assertFalse(stopper.is_alive(), "stop() не вернулся")
        # вторая запись к остановке ещё в паузе повтора: остановка её прерывает, запись остаётся до запуска
        self.assertIn("запись 1 (stop, сессия 's1'): итог разбора не записан", stderr.getvalue())

    def test_transient_failure_recording_result_is_retried_not_marked_failed(self):
        """«database is locked» при записи итога: запись не помечается упавшей, итог записывается повтором; следующая
        запись сессии ждёт его."""
        inbox = self.open_inbox(self.writing, store_class=failing_store(("DELETE FROM inbox",), 1))
        inbox.accept("stop", {"session_id": "s1", "n": 0})
        inbox.accept("stop", {"session_id": "s1", "n": 1})
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            inbox.start()

            self.assertEqual([("stop", 0), ("write", 0), ("write", 0), ("stop", 1), ("write", 1)],
                             [self.next_call() for _ in range(5)])
            inbox.stop()

        self.assertIn("database is locked", stderr.getvalue())
        self.assertEqual([], self.pending())
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0])

    def test_permanent_database_error_recording_result_marks_record_failed(self):
        """OperationalError не «база занята» (нет таблицы, синтаксис) повтором не лечится: запись падает сразу."""
        def broken_write(event, data, stopping):
            self.record(event, data, stopping)

            def write():
                with self.store.transaction() as db:
                    db.execute("SELECT * FROM nowhere")

            return write if data["n"] == 0 else None

        inbox = self.open_inbox(broken_write)
        inbox.accept("stop", {"session_id": "s1", "n": 0})
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            inbox.start()
            self.assertEqual(("stop", 0), self.next_call())
            inbox.accept("stop", {"session_id": "s1", "n": 1})
            self.assertEqual(("stop", 1), self.next_call())
            inbox.stop()

        self.assertNotIn("повтор", stderr.getvalue())
        self.assertIn("no such table: nowhere", stderr.getvalue())
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            self.assertEqual([("stop",)], db.execute("SELECT event FROM inbox WHERE failed IS NOT NULL").fetchall())

    def writing(self, event, data, stopping):
        self.record(event, data, stopping)
        return lambda: self.calls.put(("write", data["n"]))

    def test_queue_read_failure_is_reported_and_retried(self):
        inbox = self.open_inbox(store_class=failing_store(("SELECT id, event",), 1))
        inbox.accept("start", {"session_id": "s1", "n": 0})
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            inbox.start()

            self.assertEqual(("start", 0), self.next_call())

        self.assertIn("database is locked", stderr.getvalue())

    def test_store_write_and_record_removal_are_one_transaction(self):
        def half_written(event, data, stopping):
            self.record(event, data, stopping)

            def write():
                self.store.open_session("s1", "/p", "h")
                raise ValueError("сбой после операции хранилища")

            return write

        inbox = self.open_inbox(half_written)
        inbox.accept("start", {"session_id": "s1", "n": 0})
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            inbox.start()
            self.assertEqual(("start", 0), self.next_call())
            inbox.stop()

        self.assertEqual([], self.store.events_after(0))
        self.assertEqual([], self.pending())
        self.assertIn("сбой после операции хранилища", stderr.getvalue())


class DurabilityTest(InboxTestCase):
    def test_accepted_record_is_handled_after_reopen(self):
        self.open_inbox().accept("start", {"session_id": "s1", "n": 0})

        self.open_inbox().start()

        self.assertEqual(("start", 0), self.next_call())

    def test_record_interrupted_by_stop_stays_and_is_handled_after_reopen(self):
        def interrupted(_event, _data, stopping):
            self.calls.put("waiting")
            stopping.wait()
            raise Stopped

        inbox = self.open_inbox(interrupted)
        inbox.start()
        inbox.accept("prompt", {"session_id": "s1", "n": 0})
        self.assertEqual("waiting", self.next_call())

        inbox.stop()

        self.assertEqual(1, len(self.pending()))
        self.open_inbox().start()
        self.assertEqual(("prompt", 0), self.next_call())

    def test_accept_after_stop_is_refused(self):
        inbox = self.open_inbox()
        inbox.stop()

        with self.assertRaises(Stopped):
            inbox.accept("start", {"session_id": "s1", "n": 0})


class ServeTest(unittest.TestCase):
    """Процесс serve: 202 — только после записи, SIGTERM не теряет неразобранное."""

    PACKAGE_ROOT = Path(tts_server.__file__).resolve().parent.parent
    TIMEOUT = 20

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]

    def start(self):
        env = {**os.environ, "TTS_SERVER_DATA": str(self.data), "TTS_SERVER_HOST": "127.0.0.1",
               "TTS_SERVER_PORT": str(self.port)}
        process = subprocess.Popen(
            [sys.executable, "-m", "tts_server", "serve"],
            cwd=self.PACKAGE_ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(process.wait, self.TIMEOUT)
        self.addCleanup(process.kill)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stderr.close)
        process.stdout.readline()
        return process

    def hook(self, event, body):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=self.TIMEOUT)
        self.addCleanup(connection.close)
        connection.request("POST", f"/claude-code/{event}", body=json.dumps(body).encode())
        return connection.getresponse().status

    def wait_for(self, event_type):
        """Событие журнала типа `event_type` в базе процесса; ждёт его по событиям хранилища."""
        store = Store(self.data / "server.db")
        self.addCleanup(store.close)
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            if event_type in [event.type for event in store.events_after(0)]:
                return
            # другой процесс пишет в файл: уведомления хранилища до этого соединения не доходят, ждём с пределом
            store.wait_after(store.last_number(), 0.05)
        raise AssertionError(f"нет события {event_type} за {WAIT} с")

    def test_record_accepted_before_sigkill_is_handled_after_restart(self):
        process = self.start()

        self.assertEqual(202, self.hook("start", {"session_id": "s1", "cwd": "/p"}))
        process.kill()
        process.wait(self.TIMEOUT)

        self.start()
        self.wait_for("session.opened")

    def test_sigterm_keeps_record_being_handled_and_restart_handles_it(self):
        process = self.start()
        self.assertEqual(202, self.hook("start", {"session_id": "s1", "cwd": "/p"}))
        self.wait_for("session.opened")
        # без source и записи в transcript разбор prompt ждёт её PROMPT_WAIT
        self.assertEqual(202, self.hook("prompt", {"session_id": "s1", "prompt": "привет"}))

        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        _, stderr = process.communicate(timeout=self.TIMEOUT)

        self.assertEqual((0, ""), (process.returncode, stderr))
        self.assertLess(time.monotonic() - started, 2)
        with contextlib.closing(sqlite3.connect(self.data / "server.db")) as db:
            self.assertEqual([("prompt",)], db.execute("SELECT event FROM inbox").fetchall())
        self.start()
        self.wait_for("session.selected")


if __name__ == "__main__":
    unittest.main()
