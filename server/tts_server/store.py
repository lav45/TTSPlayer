"""Хранилище сервера: сессии, сообщения и журнал событий в sqlite."""

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, NamedTuple

type Kind = Literal["reply", "intermediate", "question"]

# Сессию открыло сообщение, а не клиент: каким harness'ом, неизвестно.
UNKNOWN_HARNESS = "unknown"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    cwd        TEXT,
    harness    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions (session_id),
    kind       TEXT NOT NULL,
    text       TEXT NOT NULL,
    at         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    n    INTEGER PRIMARY KEY,
    type TEXT NOT NULL,
    data TEXT NOT NULL,
    at   TEXT NOT NULL
);
"""


class Event(NamedTuple):
    n: int
    type: str
    data: dict
    at: str


class Store:
    def __init__(self, path: Path) -> None:
        # Маршруты сервера и разборщик хуков зовут хранилище из потоков; операции идут по одной (_lock). Блокировка
        # повторная: операция внутри transaction() того же потока — её часть.
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._lock = threading.RLock()
        # Вложенность transaction() в потоке, который держит _lock: BEGIN и COMMIT — только у внешней
        self._depth = 0
        # Ждущие новых событий (wait_after); уведомляются после фиксации транзакции и по wake().
        self._changed = threading.Condition(self._lock)
        self._woken = False
        self._db.executescript(SCHEMA)
        self.epoch = self._read_or_create_epoch()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def open_session(self, session_id: str, cwd: str | None, harness: str) -> bool:
        with self.transaction():
            return self._open_session(session_id, cwd, harness)

    def add_message(self, session_id: str, kind: Kind, text: str) -> int:
        with self.transaction():
            self._open_session(session_id, None, UNKNOWN_HARNESS)
            number = self._next_number()
            at = _now()
            self._db.execute(
                "INSERT INTO messages (id, session_id, kind, text, at) VALUES (?, ?, ?, ?, ?)",
                (number, session_id, kind, text, at),
            )
            data = {"id": number, "session_id": session_id, "kind": kind, "text": text, "at": at}
            self._record(number, "message.created", data, at)
            return number

    def close_session(self, session_id: str) -> None:
        with self.transaction():
            if not self._is_known(session_id):
                return
            self._db.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            # текст сообщения уходит и из журнала; номер события не переиспользуется (_next_number)
            self._db.execute(
                "DELETE FROM events WHERE type = 'message.created' AND json_extract(data, '$.session_id') = ?",
                (session_id,),
            )
            self._db.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
            self._record(self._next_number(), "session.closed", {"session_id": session_id}, _now())

    def select_session(self, session_id: str) -> bool:
        with self.transaction():
            if not self._is_known(session_id):
                return False
            self._record(self._next_number(), "session.selected", {"session_id": session_id}, _now())
            return True

    def events_after(self, n: int) -> list[Event]:
        with self._lock:
            return self._events_after(n)

    def state(self) -> tuple[list[Event], int]:
        """Текущее состояние для нового клиента и последний номер журнала на тот же момент."""
        with self._lock:
            rows = self._db.execute(
                """
                SELECT n, type, data, at FROM events
                WHERE json_extract(data, '$.session_id') IN (SELECT session_id FROM sessions)
                  AND (type = 'message.created'
                       OR (type = 'session.opened'
                           AND n IN (SELECT MAX(n) FROM events WHERE type = 'session.opened'
                                     GROUP BY json_extract(data, '$.session_id'))))
                ORDER BY n
                """
            ).fetchall()
            last = self._last_number()
        return _events(rows), last

    def last_number(self) -> int:
        """Последний номер журнала: номер последнего записанного события, журнал пуст — 0."""
        with self._lock:
            return self._last_number()

    def wait_after(self, n: int, timeout: float) -> list[Event]:
        """События с номером больше `n`; их нет — ждёт новое до `timeout` секунд, не дождался — пустой список."""
        with self._changed:
            self._changed.wait_for(lambda: self._woken or self._has_events_after(n), timeout)
            return self._events_after(n)

    def wake(self) -> None:
        """Будит все wait_after, и ждущие, и будущие: они возвращают, что есть, не дожидаясь (остановка сервера)."""
        with self._changed:
            self._woken = True
            self._changed.notify_all()

    def _events_after(self, n: int) -> list[Event]:
        rows = self._db.execute("SELECT n, type, data, at FROM events WHERE n > ? ORDER BY n", (n,)).fetchall()
        return _events(rows)

    def _has_events_after(self, n: int) -> bool:
        return self._db.execute("SELECT 1 FROM events WHERE n > ?", (n,)).fetchone() is not None

    def _open_session(self, session_id: str, cwd: str | None, harness: str) -> bool:
        if self._is_known(session_id):
            return False
        self._db.execute(
            "INSERT INTO sessions (session_id, cwd, harness) VALUES (?, ?, ?)",
            (session_id, cwd, harness),
        )
        at = _now()
        data = {"session_id": session_id, "cwd": cwd, "harness": harness, "at": at}
        self._record(self._next_number(), "session.opened", data, at)
        return True

    def _is_known(self, session_id: str) -> bool:
        row = self._db.execute("SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        return row is not None

    def _last_number(self) -> int:
        # Счётчик в meta, а не MAX(n): удаление последних событий не возвращает их номера.
        # MAX(n) в максимуме — для журнала, записанного до счётчика.
        row = self._db.execute("SELECT value FROM meta WHERE key = 'last_n'").fetchone()
        last = int(row[0]) if row else 0
        newest = self._db.execute("SELECT COALESCE(MAX(n), 0) FROM events").fetchone()[0]
        return max(last, newest)

    def _next_number(self) -> int:
        number = self._last_number() + 1
        self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('last_n', ?)", (str(number),))
        return number

    def _record(self, number: int, event_type: str, data: dict, at: str) -> None:
        self._db.execute(
            "INSERT INTO events (n, type, data, at) VALUES (?, ?, ?, ?)",
            (number, event_type, json.dumps(data, ensure_ascii=False), at),
        )

    def _read_or_create_epoch(self) -> str:
        with self.transaction():
            row = self._db.execute("SELECT value FROM meta WHERE key = 'epoch'").fetchone()
            if row:
                return row[0]
            epoch = uuid.uuid4().hex
            self._db.execute("INSERT INTO meta (key, value) VALUES ('epoch', ?)", (epoch,))
            return epoch

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Одна транзакция на всё, что поток делает внутри: операции Store и запросы к своим таблицам той же базы через
        отданное соединение фиксируются или откатываются вместе. Соединение — только внутри блока."""
        with self._lock:
            if self._depth:
                self._depth += 1
                try:
                    yield self._db
                finally:
                    self._depth -= 1
                return
            self._db.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                yield self._db
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            else:
                # после фиксации: ждущий читает журнал уже с новым событием
                self._changed.notify_all()
            finally:
                self._depth = 0


def _events(rows: list[tuple]) -> list[Event]:
    return [Event(number, event_type, json.loads(data), at) for number, event_type, data, at in rows]


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()
