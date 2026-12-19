"""Входящая таблица хуков и разборщик.

Принятая запись уже в sqlite (`accept` возвращается после записи). Разборщик отдаёт записи обработчику по порядку
прихода, по одной на сессию: следующая запись сессии ждёт, пока разбирается предыдущая, другие сессии не ждут.
Разобранная запись удаляется; упавшая помечается (`failed` — причина) и больше не разбирается, причина — строкой в
stderr. Остановка не теряет записей: неразобранные и прерванные (`Stopped`) остаются и разбираются после запуска.
"""

import json
import sqlite3
import sys
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox (
    id         INTEGER PRIMARY KEY,
    event      TEXT NOT NULL,
    session_id TEXT NOT NULL,
    body       TEXT NOT NULL,
    at         TEXT NOT NULL,
    failed     TEXT
);
"""


class Stopped(Exception):
    """Разборщик останавливается: запись не принята (`accept`) или её разбор прерван обработчиком — она остаётся
    неразобранной и разбирается после запуска."""


# Обработчик записи: (событие, JSON-объект записи, флаг остановки, который ждут вместо sleep)
type Handle = Callable[[str, dict, threading.Event], None]


class Record(NamedTuple):
    id: int
    event: str
    session_id: str
    body: str


class Inbox:
    def __init__(self, path: Path, handle: Handle) -> None:
        # accept зовут потоки запросов, разбор идёт в своих потоках; операции с базой — по одной (_lock)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.executescript(SCHEMA)
        self._handle = handle
        self._lock = threading.Lock()
        # будит разборщик (новая запись, конец разбора, остановка) и остановку (конец разбора)
        self._changed = threading.Condition(self._lock)
        self._stopping = threading.Event()
        self._closed = False
        # сессии, запись которых сейчас разбирается
        self._busy: set[str] = set()
        self._dispatcher: threading.Thread | None = None

    def accept(self, event: str, fields: dict) -> None:
        """Запись в таблицу; разборщик останавливается — Stopped, запись не принята."""
        session_id = fields.get("session_id")
        with self._changed:
            if self._stopping.is_set():
                raise Stopped
            self._db.execute(
                "INSERT INTO inbox (event, session_id, body, at) VALUES (?, ?, ?, ?)",
                (event, session_id if isinstance(session_id, str) else "", json.dumps(fields, ensure_ascii=False), _now()),
            )
            self._changed.notify_all()

    def start(self) -> None:
        self._dispatcher = threading.Thread(target=self._dispatch, name="inbox", daemon=True)
        self._dispatcher.start()

    def stop(self) -> None:
        """Новые записи не принимаются, начатый разбор кончается или прерывается (`Stopped`), база закрывается."""
        with self._changed:
            if self._closed:
                return
            self._stopping.set()
            self._changed.notify_all()
        if self._dispatcher is not None:
            self._dispatcher.join()
        with self._changed:
            self._changed.wait_for(lambda: not self._busy)
            self._closed = True
            self._db.close()

    def _dispatch(self) -> None:
        with self._changed:
            while not self._stopping.is_set():
                for record in self._ready():
                    self._busy.add(record.session_id)
                    threading.Thread(target=self._work, args=(record,), name=f"inbox-{record.id}", daemon=True).start()
                self._changed.wait()

    def _ready(self) -> list[Record]:
        """Первая неразобранная запись каждой сессии, которая сейчас не разбирается, по порядку прихода."""
        rows = self._db.execute(
            """
            SELECT id, event, session_id, body FROM inbox
            WHERE id IN (SELECT MIN(id) FROM inbox WHERE failed IS NULL GROUP BY session_id)
            ORDER BY id
            """
        ).fetchall()
        return [record for record in map(Record._make, rows) if record.session_id not in self._busy]

    def _work(self, record: Record) -> None:
        try:
            self._handle(record.event, json.loads(record.body), self._stopping)
        except Stopped:
            finish = None
        except Exception as error:
            reason = f"{type(error).__name__}: {error}"
            print(f"inbox: запись {record.id} ({record.event}, сессия {record.session_id!r}) не разобрана: {reason}",
                  file=sys.stderr, flush=True)
            finish = ("UPDATE inbox SET failed = ? WHERE id = ?", (reason, record.id))
        else:
            finish = ("DELETE FROM inbox WHERE id = ?", (record.id,))
        with self._changed:
            if finish is not None:
                self._db.execute(*finish)
            self._busy.discard(record.session_id)
            self._changed.notify_all()


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()
