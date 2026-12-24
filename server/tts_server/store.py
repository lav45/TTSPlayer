"""Хранилище сервера: сессии, сообщения и журнал событий в sqlite."""

import json
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, NamedTuple, TypedDict

type Kind = Literal["reply", "intermediate", "question"]

# Сессию открыло сообщение, а не клиент: каким harness'ом, неизвестно.
UNKNOWN_HARNESS = "unknown"
TITLE_CHARS = 120  # заголовок сообщения (title) не длиннее, с CUT_MARK
CUT_MARK = "…"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    cwd        TEXT,
    harness    TEXT NOT NULL,
    closed     INTEGER NOT NULL DEFAULT 0,
    -- номер и время последнего session.opened: список активных сессий и состояние не читают журнал
    opened_n   INTEGER NOT NULL DEFAULT 0,
    opened_at  TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions (session_id),
    kind       TEXT NOT NULL,
    text       TEXT NOT NULL,
    at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_by_session ON messages (session_id, id);
-- срок хранения сравнивается по julianday(at) (purge): по такому выражению индекс и нужен
CREATE INDEX IF NOT EXISTS messages_by_time ON messages (julianday(at));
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


class Page(TypedDict):
    """Страница сообщений сессии по К6: элементы без текста по возрастанию id; iterator — id последнего (шаг вперёд),
    prevIterator — минус id первого (шаг назад), пустая страница — оба None; done — в сторону запроса больше нет."""

    data: list[dict]
    iterator: str | None
    prevIterator: str | None
    done: bool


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
        # Таблицы других модулей по сессиям: чистятся вместе с удалённой сессией (on_sessions_removed)
        self._forgetters: list[Callable[[sqlite3.Connection, list[str]], None]] = []
        self._db.executescript(SCHEMA)
        self._migrate()
        self.epoch = self._read_or_create_epoch()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def open_session(self, session_id: str, cwd: str | None, harness: str) -> bool:
        with self.transaction():
            return self._open_session(session_id, cwd, harness)

    def add_message(self, session_id: str, kind: Kind, text: str) -> int:
        """Номер сообщения; незнакомая сессия открывается без cwd, закрытая — снова, со своими cwd и harness."""
        with self.transaction():
            known = self._db.execute("SELECT cwd, harness FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
            cwd, harness = known or (None, UNKNOWN_HARNESS)
            self._open_session(session_id, cwd, harness)
            number = self._next_number()
            at = _now()
            self._db.execute(
                "INSERT INTO messages (id, session_id, kind, text, at) VALUES (?, ?, ?, ?, ?)",
                (number, session_id, kind, text, at),
            )
            # текст — только по номеру (message): в журнале и потоке событий — его заголовок
            data = {"id": number, "session_id": session_id, "kind": kind, "title": title(text), "at": at}
            self._record(number, "message.created", data, at)
            return number

    def close_session(self, session_id: str) -> None:
        """Активная сессия отмечается закрытой; её сообщения хранятся до конца срока (purge)."""
        with self.transaction():
            closing = self._db.execute(
                "UPDATE sessions SET closed = 1 WHERE session_id = ? AND NOT closed", (session_id,)
            )
            if closing.rowcount:
                self._record(self._next_number(), "session.closed", {"session_id": session_id}, _now())

    def on_sessions_removed(self, forget: Callable[[sqlite3.Connection, list[str]], None]) -> None:
        """Модуль со своей таблицей по сессиям: forget(db, session_ids) зовётся в транзакции purge с номерами сессий,
        удаляемых из хранилища, и убирает их строки."""
        self._forgetters.append(forget)

    def purge(self, now: datetime, retention: timedelta) -> int:
        """Удаляет сообщения старше retention на момент now вместе с их message.created, session.selected старше
        retention и закрытые сессии, в которых сообщений не осталось, вместе с их событиями и строками модулей
        (on_sessions_removed); число удалённых сообщений. Номера удалённых событий не переиспользуются (_next_number)."""
        # время сообщения — с его часовым поясом: сравнивает julianday, а не строки
        expired = "julianday(at) < julianday(?) - ?"
        bound = (now.isoformat(), retention / timedelta(days=1))
        with self.transaction():
            # номер сообщения — номер его message.created
            self._db.execute(
                f"DELETE FROM events WHERE type = 'message.created' AND n IN (SELECT id FROM messages WHERE {expired})",
                bound,
            )
            removed = self._db.execute(f"DELETE FROM messages WHERE {expired}", bound).rowcount
            self._db.execute(f"DELETE FROM events WHERE type = 'session.selected' AND {expired}", bound)
            gone = [
                row[0]
                for row in self._db.execute(
                    """
                    SELECT session_id FROM sessions
                    WHERE closed AND NOT EXISTS (SELECT 1 FROM messages WHERE messages.session_id = sessions.session_id)
                    """
                )
            ]
            if gone:
                listed = json.dumps(gone)
                self._db.execute(
                    "DELETE FROM events WHERE json_extract(data, '$.session_id') IN (SELECT value FROM json_each(?))",
                    (listed,),
                )
                for forget in self._forgetters:
                    forget(self._db, gone)
                self._db.execute("DELETE FROM sessions WHERE session_id IN (SELECT value FROM json_each(?))", (listed,))
            return removed

    def page(self, session_id: str, iterator: str | None, limit: int) -> Page | None:
        """Сообщения сессии постранично (К6): без iterator — самые новые limit; "<id>" — новее id; "-<id>" — старее id.
        Нет сессии — None; закрытая листается до конца срока хранения."""
        newer = iterator is not None and not iterator.startswith("-")
        if iterator is None:
            condition, bound = "", ()
        elif newer:
            condition, bound = "AND id > ?", (int(iterator),)
        else:
            condition, bound = "AND id < ?", (int(iterator.removeprefix("-")),)
        order = "ASC" if newer else "DESC"
        with self._lock:
            if self._db.execute("SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)).fetchone() is None:
                return None
            # на одну строку больше страницы: есть ли что-то дальше в сторону запроса
            rows = self._db.execute(
                f"SELECT id, kind, text, at FROM messages WHERE session_id = ? {condition} ORDER BY id {order} LIMIT ?",
                (session_id, *bound, limit + 1),
            ).fetchall()
        items = sorted(({"id": number, "kind": kind, "title": title(text), "at": at}
                        for number, kind, text, at in rows[:limit]),
                       key=lambda item: item["id"])
        return Page(
            data=items,
            iterator=str(items[-1]["id"]) if items else None,
            prevIterator=f"-{items[0]['id']}" if items else None,
            done=len(rows) <= limit,
        )

    def message(self, session_id: str, message_id: int) -> dict | None:
        """Сообщение с текстом; нет его в этой сессии (или срок хранения истёк) — None."""
        with self._lock:
            row = self._db.execute(
                "SELECT id, session_id, kind, text, at FROM messages WHERE id = ? AND session_id = ?",
                (message_id, session_id),
            ).fetchone()
        if row is None:
            return None
        return dict(zip(("id", "session_id", "kind", "text", "at"), row))

    def select_session(self, session_id: str) -> bool:
        with self.transaction():
            if not self._is_active(session_id):
                return False
            self._record(self._next_number(), "session.selected", {"session_id": session_id}, _now())
            return True

    def events_after(self, n: int) -> list[Event]:
        with self._lock:
            return self._events_after(n)

    def state(self) -> tuple[list[Event], int]:
        """Текущее состояние для нового клиента — последний session.opened каждой активной сессии — и последний номер
        журнала на тот же момент. Сообщения сессий клиент берёт постранично (page)."""
        with self._lock:
            events = self._active_opened()
            last = self._last_number()
        return events, last

    def active_sessions(self) -> list[dict]:
        """Активные сессии по времени открытия: {session_id, cwd, harness, at} их последнего session.opened."""
        with self._lock:
            return [event.data for event in self._active_opened()]

    def _active_opened(self) -> list[Event]:
        """Последний session.opened каждой активной сессии, по номеру: из таблицы сессий, не из журнала."""
        rows = self._db.execute(
            "SELECT opened_n, session_id, cwd, harness, opened_at FROM sessions WHERE NOT closed ORDER BY opened_n"
        ).fetchall()
        return [
            Event(number, "session.opened", _opened_data(session_id, cwd, harness, at), at)
            for number, session_id, cwd, harness, at in rows
        ]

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
        """Новая или закрытая сессия становится активной с этими cwd и harness, session.opened; активная — False."""
        if self._is_active(session_id):
            return False
        number = self._next_number()
        at = _now()
        self._db.execute(
            """
            INSERT INTO sessions (session_id, cwd, harness, closed, opened_n, opened_at) VALUES (?, ?, ?, 0, ?, ?)
            ON CONFLICT (session_id) DO UPDATE SET
                cwd = excluded.cwd, harness = excluded.harness, closed = 0,
                opened_n = excluded.opened_n, opened_at = excluded.opened_at
            """,
            (session_id, cwd, harness, number, at),
        )
        self._record(number, "session.opened", _opened_data(session_id, cwd, harness, at), at)
        return True

    def _is_active(self, session_id: str) -> bool:
        row = self._db.execute("SELECT 1 FROM sessions WHERE session_id = ? AND NOT closed", (session_id,)).fetchone()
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

    def _migrate(self) -> None:
        """Файл, записанный до отметки закрытия: колонка добавляется, его сессии — активные (закрытые тогда
        удалялись). Файл без номера и времени открытия: они берутся из последнего session.opened сессии. Журнал до К6
        хранил текст в message.created: текст убирается, он отдаётся только по номеру сообщения. message.created без
        заголовка получает его из текста сообщения."""
        with self.transaction():
            self._db.execute(
                "UPDATE events SET data = json_remove(data, '$.text') "
                "WHERE type = 'message.created' AND json_type(data, '$.text') IS NOT NULL"
            )
            untitled = self._db.execute(
                "SELECT events.n, messages.text FROM events JOIN messages ON messages.id = events.n "
                "WHERE events.type = 'message.created' AND json_type(events.data, '$.title') IS NULL"
            ).fetchall()
            for number, text in untitled:
                self._db.execute(
                    "UPDATE events SET data = json_set(data, '$.title', ?) WHERE n = ?", (title(text), number)
                )
            columns = {row[1] for row in self._db.execute("PRAGMA table_info(sessions)")}
            if "closed" not in columns:
                self._db.execute("ALTER TABLE sessions ADD COLUMN closed INTEGER NOT NULL DEFAULT 0")
            if "opened_n" not in columns:
                self._db.execute("ALTER TABLE sessions ADD COLUMN opened_n INTEGER NOT NULL DEFAULT 0")
                self._db.execute("ALTER TABLE sessions ADD COLUMN opened_at TEXT NOT NULL DEFAULT ''")
                self._db.execute(
                    """
                    UPDATE sessions SET (opened_n, opened_at) = (
                        SELECT n, at FROM events
                        WHERE type = 'session.opened' AND json_extract(data, '$.session_id') = sessions.session_id
                        ORDER BY n DESC LIMIT 1
                    )
                    WHERE EXISTS (
                        SELECT 1 FROM events
                        WHERE type = 'session.opened' AND json_extract(data, '$.session_id') = sessions.session_id
                    )
                    """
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


def _opened_data(session_id: str, cwd: str | None, harness: str, at: str) -> dict:
    return {"session_id": session_id, "cwd": cwd, "harness": harness, "at": at}


def _events(rows: list[tuple]) -> list[Event]:
    return [Event(number, event_type, json.loads(data), at) for number, event_type, data, at in rows]


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


def title(text: str) -> str:
    """Заголовок сообщения: текст одной строкой (пробелы и переводы строк — один пробел) не длиннее TITLE_CHARS;
    длиннее — обрезан по последнему пробелу (слова без пробелов — по TITLE_CHARS) и кончается CUT_MARK."""
    line = " ".join(text.split())
    if len(line) <= TITLE_CHARS:
        return line
    head = line[: TITLE_CHARS - len(CUT_MARK) + 1]
    cut = head.rfind(" ")
    head = head[:cut] if cut > 0 else head[:-1]
    return head.rstrip(" ,.;:—-") + CUT_MARK
