"""Входящая таблица хуков и разборщик.

Принятая запись уже в sqlite (`accept` возвращается после записи). Разборщик отдаёт записи обработчику по порядку
прихода, по одной на сессию: следующая запись сессии ждёт, пока разбирается предыдущая, другие сессии не ждут.
Обработчик решает (и может ждать), запись в хранилище, которую он вернул, и удаление записи из таблицы — одна
транзакция Store. Упавшая запись помечается (`failed` — причина) и больше не разбирается, причина — строкой в stderr.
База занята (SQLITE_BUSY, SQLITE_LOCKED) при записи итога — запись не упала: итог записывается повтором.
Остановка не теряет записей: неразобранные и прерванные (`Stopped`) остаются и разбираются после запуска.
"""

import json
import sqlite3
import sys
import threading
from collections.abc import Callable
from typing import NamedTuple

from tts_server.store import Store

SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox (
    id         INTEGER PRIMARY KEY,
    event      TEXT NOT NULL,
    session_id TEXT NOT NULL,
    body       TEXT NOT NULL,
    failed     TEXT
)
"""
# Очередь не прочиталась (сбой базы) — разборщик пробует снова через столько секунд
DISPATCH_RETRY = 1.0
# Итог разбора не записался, потому что база занята (SQLITE_BUSY, SQLITE_LOCKED: «database is locked»), — столько попыток
# через столько секунд; не записался и после них — запись до перезапуска не берётся
RESULT_ATTEMPTS = 3
RESULT_RETRY = 1.0


class Stopped(Exception):
    """Разборщик останавливается: запись не принята (`accept`) или её разбор прерван обработчиком — она остаётся
    неразобранной и разбирается после запуска."""


# Запись в хранилище, которую вернул обработчик: операции Store, выполняются в транзакции разборщика
type Write = Callable[[], object]
# Обработчик записи: (событие, JSON-объект записи, флаг остановки, который ждут вместо sleep) → запись или None
type Handle = Callable[[str, dict, threading.Event], Write | None]


class Record(NamedTuple):
    id: int
    event: str
    session_id: str
    body: str


class Inbox:
    def __init__(self, store: Store, handle: Handle) -> None:
        # таблица — в базе хранилища, запросы — в его транзакциях (Store.transaction)
        self._store = store
        with store.transaction() as db:
            db.execute(SCHEMA)
        self._handle = handle
        # Порядок блокировок: эта, затем блокировка Store — не наоборот.
        self._lock = threading.Lock()
        # будит разборщик (новая запись, конец разбора, остановка) и остановку (конец разбора)
        self._changed = threading.Condition(self._lock)
        self._stopping = threading.Event()
        self._stopped = False
        # сессии, запись которых сейчас разбирается
        self._busy: set[str] = set()
        # записи, итог разбора которых не записался (сбой базы): до перезапуска не берутся, иначе повторялись бы без конца
        self._skipped: set[int] = set()
        self._dispatcher: threading.Thread | None = None

    def accept(self, event: str, fields: dict) -> None:
        """Запись в таблицу; разборщик останавливается — Stopped, запись не принята."""
        session_id = fields.get("session_id")
        with self._changed:
            if self._stopping.is_set():
                raise Stopped
            with self._store.transaction() as db:
                db.execute(
                    "INSERT INTO inbox (event, session_id, body) VALUES (?, ?, ?)",
                    (event, session_id if isinstance(session_id, str) else "", json.dumps(fields, ensure_ascii=False)),
                )
            self._changed.notify_all()

    def start(self) -> None:
        self._dispatcher = threading.Thread(target=self._dispatch, name="inbox", daemon=True)
        self._dispatcher.start()

    def stop(self) -> None:
        """Новые записи не принимаются, начатый разбор кончается или прерывается (`Stopped`). Хранилище не закрывается."""
        with self._changed:
            if self._stopped:
                return
            self._stopping.set()
            self._changed.notify_all()
        if self._dispatcher is not None:
            self._dispatcher.join()
        with self._changed:
            self._changed.wait_for(lambda: not self._busy)
            self._stopped = True

    def _dispatch(self) -> None:
        with self._changed:
            while not self._stopping.is_set():
                try:
                    records = self._ready()
                except Exception as error:
                    _report(f"очередь не прочитана, повтор через {DISPATCH_RETRY:g} с: {_reason(error)}")
                    self._changed.wait_for(self._stopping.is_set, DISPATCH_RETRY)
                    continue
                for record in records:
                    self._busy.add(record.session_id)
                    threading.Thread(target=self._work, args=(record,), name=f"inbox-{record.id}", daemon=True).start()
                self._changed.wait()

    def _ready(self) -> list[Record]:
        """Первая неразобранная запись каждой сессии, которая сейчас не разбирается, по порядку прихода."""
        with self._store.transaction() as db:
            rows = db.execute(
                """
                SELECT id, event, session_id, body FROM inbox
                WHERE id IN (SELECT MIN(id) FROM inbox
                             WHERE failed IS NULL AND id NOT IN (SELECT value FROM json_each(?))
                             GROUP BY session_id)
                ORDER BY id
                """,
                (json.dumps(sorted(self._skipped)),),
            ).fetchall()
        return [record for record in map(Record._make, rows) if record.session_id not in self._busy]

    def _work(self, record: Record) -> None:
        recorded = False
        try:
            self._finish(record)
            recorded = True
        except Exception as error:
            _report(f"{_title(record)}: итог разбора не записан, до перезапуска не разбирается: {_reason(error)}")
        finally:
            with self._changed:
                if not recorded:
                    self._skipped.add(record.id)
                self._busy.discard(record.session_id)
                self._changed.notify_all()

    def _finish(self, record: Record) -> None:
        """Разбор записи: запись в хранилище и удаление из таблицы — одна транзакция; сбой — пометка `failed`, кроме
        занятой базы и после повторов — она наружу: итог не записан, пометка тоже не записалась бы."""
        try:
            write = self._handle(record.event, json.loads(record.body), self._stopping)
            self._record(record, write)
        except Stopped:
            return
        except sqlite3.OperationalError as error:
            if _busy(error):
                raise
            self._fail(record, error)
        except Exception as error:
            self._fail(record, error)

    def _fail(self, record: Record, error: Exception) -> None:
        _report(f"{_title(record)} не разобрана: {_reason(error)}")
        with self._store.transaction() as db:
            db.execute("UPDATE inbox SET failed = ? WHERE id = ?", (_reason(error), record.id))

    def _record(self, record: Record, write: Write | None) -> None:
        """Запись в хранилище и удаление записи из таблицы — одна транзакция. База занята — повтор через RESULT_RETRY,
        последней попытки — наружу; другая ошибка — наружу сразу; остановка во время паузы — Stopped, запись остаётся."""
        for attempt in range(1, RESULT_ATTEMPTS + 1):
            try:
                with self._store.transaction() as db:
                    if write is not None:
                        write()
                    db.execute("DELETE FROM inbox WHERE id = ?", (record.id,))
                return
            except sqlite3.OperationalError as error:
                if attempt == RESULT_ATTEMPTS or not _busy(error):
                    raise
                _report(f"{_title(record)}: база не записала итог, повтор через {RESULT_RETRY:g} с: {_reason(error)}")
                if self._stopping.wait(RESULT_RETRY):
                    raise Stopped


def _busy(error: sqlite3.OperationalError) -> bool:
    """База занята другим соединением — повтор поможет; остальные OperationalError (нет таблицы, синтаксис) — нет."""
    code = getattr(error, "sqlite_errorcode", None)
    return code is not None and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _title(record: Record) -> str:
    return f"запись {record.id} ({record.event}, сессия {record.session_id!r})"


def _reason(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"


def _report(text: str) -> None:
    print(f"inbox: {text}", file=sys.stderr, flush=True)
