"""Источник серверов К7: по потоку К3 и клиенту К6 на каждый сервер из настроек — вызовы ядра плеера в цикле GLib.

ServerFeed держит по рабочему потоку на сервер: поток читает EventStream (К3) и зовёт FeedPort ядра через
GLib.idle_add, чтобы ядро не знало о потоках. Курсор потока каждого сервера (Last-Event-ID) лежит в файле
JSON между запусками. Только стандартная библиотека и GLib.
"""
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from gi.repository import GLib

from tts_player.atomic_json import write_json
from tts_player.server_address import parse_server_address
from tts_player.server_api import MessageInfo, ServerApi, ServerError, SessionInfo
from tts_player.server_reply import field
from tts_player.sse_client import EventStream, ServerEvent

log = logging.getLogger(__name__)

SYNC_RETRY_SECONDS = 3.0  # пауза между попытками GET /sessions, пока сервер не отвечает
STOP_JOIN_SECONDS = 1.0  # на остановку всех потоков источника


class FeedPort(Protocol):
    """Что источник серверов зовёт у ядра плеера; вызовы идут в главном цикле GLib."""

    def session_opened(self, server: str, session: SessionInfo) -> None: ...

    def session_closed(self, server: str, session_id: str) -> None: ...

    def session_selected(self, server: str, session_id: str) -> None: ...

    def messages_listed(self, server: str, session_id: str, items: list[MessageInfo], older_done: bool) -> None: ...

    def message_created(self, server: str, session_id: str, item: MessageInfo) -> None: ...

    def server_reset(self, server: str) -> None:
        """stream.reset: кэш этого сервера забыт."""


def run_once(call: Callable, args: tuple) -> bool:
    """Вызов в цикле GLib один раз."""
    call(*args)
    return GLib.SOURCE_REMOVE


class CursorStore:
    """Курсоры потоков К3 по адресу сервера в файле JSON {адрес: Last-Event-ID}; каталог файла создаётся при записи."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()
        self.cursors = self.load()

    def load(self) -> dict[str, str]:
        try:
            cursors = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as error:
            log.warning("курсоры серверов %s не прочитаны, потоки начнутся с состояния: %s", self.path, error)
            return {}
        if not isinstance(cursors, dict):
            log.warning("курсоры серверов %s: не объект JSON, потоки начнутся с состояния", self.path)
            return {}
        return {url: cursor for url, cursor in cursors.items() if isinstance(cursor, str)}

    def get(self, url: str) -> str | None:
        with self.lock:
            return self.cursors.get(url)

    def set(self, url: str, cursor: str) -> None:
        with self.lock:
            if self.cursors.get(url) != cursor:
                self.cursors[url] = cursor
                self.save()

    def forget(self, url: str) -> None:
        with self.lock:
            if self.cursors.pop(url, None) is not None:
                self.save()

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_json(self.path, self.cursors)
        except OSError as error:
            log.warning("курсоры серверов %s не записаны: %s", self.path, error)


@dataclass
class OlderPages:
    """Где остановилось листание сессии назад: iterator следующей страницы (None — ещё с самой новой) и конец."""
    iterator: str | None = None
    done: bool = False
    loading: bool = False


class ServerLink:
    """Связь с одним сервером: рабочий поток читает К3, активные сессии берёт у К6 и зовёт порт ядра."""

    def __init__(self, url: str, port: FeedPort, cursors: CursorStore) -> None:
        self.url = url
        self.port = port
        self.cursors = cursors
        self.api = ServerApi(url)
        self.stop = threading.Event()
        self.known_sessions: set[str] = set()  # переданные ядру и не закрытые: состояние потока их не повторяет
        self.pages_lock = threading.Lock()
        self.older_pages: dict[str, OlderPages] = {}
        self.thread = threading.Thread(target=self.run, name=f"feed {url}", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def run(self) -> None:
        stream = EventStream(self.url, self.cursors.get(self.url))
        try:
            if stream.last_event_id is None and not self.sync_sessions():
                return
            for event in stream.follow(self.stop):
                self.handle(event)
                self.remember(stream)
        finally:
            self.remember(stream)

    def remember(self, stream: EventStream) -> None:
        if stream.last_event_id is not None:
            self.cursors.set(self.url, stream.last_event_id)

    def sync_sessions(self) -> bool:
        """GET /sessions → session_opened по каждой; повторяет, пока сервер не ответит; False — остановили раньше."""
        reported = False
        while True:
            try:
                sessions = self.api.sessions()
                break
            except ServerError as error:
                if not reported:  # сервер лежит минутами: строка на каждую попытку — шум
                    log.warning("сессии сервера %s не получены, повтор каждые %s с: %s",
                                self.url, SYNC_RETRY_SECONDS, error)
                    reported = True
                if self.stop.wait(SYNC_RETRY_SECONDS):
                    return False
        for session in sessions:
            self.open_session(session)
        return True

    def open_session(self, session: SessionInfo) -> None:
        if session.session_id not in self.known_sessions:
            self.known_sessions.add(session.session_id)
            self.post("session_opened", session)

    def handle(self, event: ServerEvent) -> None:
        try:
            self.dispatch(event)
        except (KeyError, TypeError) as error:
            log.warning("событие %r (%s) сервера %s пропущено: %r", event.id, event.type, self.url, error)

    def dispatch(self, event: ServerEvent) -> None:
        data = event.data
        if event.type == "stream.reset":
            self.known_sessions.clear()
            with self.pages_lock:
                self.older_pages.clear()
            self.post("server_reset")
            self.sync_sessions()
        elif event.type == "session.opened":
            self.open_session(ServerApi.build(SessionInfo, data))
        elif event.type == "session.closed":
            session_id = field(data, "session_id", str)
            self.known_sessions.discard(session_id)
            with self.pages_lock:
                self.older_pages.pop(session_id, None)
            self.post("session_closed", session_id)
        elif event.type == "session.selected":
            self.post("session_selected", field(data, "session_id", str))
        elif event.type == "message.created":
            self.post("message_created", field(data, "session_id", str), ServerApi.build(MessageInfo, data))

    def older(self, session_id: str) -> None:
        with self.pages_lock:
            pages = self.older_pages.setdefault(session_id, OlderPages())
            if pages.loading:
                return
            if pages.done:
                self.post("messages_listed", session_id, [], True)
                return
            pages.loading = True
        self.in_background(self.load_older, session_id, pages)

    def load_older(self, session_id: str, pages: OlderPages) -> None:
        try:
            page = self.api.messages(session_id, pages.iterator)
        except ServerError as error:
            log.warning("страница сообщений сессии %s сервера %s не получена: %s", session_id, self.url, error)
            page = None
            failed = True
        else:
            failed = False
        with self.pages_lock:
            pages.loading = False
            if failed or self.older_pages.get(session_id) is not pages:  # сессию закрыли или сервер сбросили
                return
            if page is None:  # сессии на сервере нет: листать нечего
                pages.done = True
            else:
                pages.iterator = page.prev_iterator or pages.iterator
                pages.done = page.done
            self.post("messages_listed", session_id, [] if page is None else page.items, pages.done)

    def fetch_text(self, session_id: str, message_id: int, on_text: Callable[[str | None], None]) -> None:
        self.in_background(self.load_text, session_id, message_id, on_text)

    def load_text(self, session_id: str, message_id: int, on_text: Callable[[str | None], None]) -> None:
        try:
            message = self.api.message(session_id, message_id)
        except ServerError as error:
            log.warning("текст сообщения %s сессии %s сервера %s не получен: %s",
                        message_id, session_id, self.url, error)
            message = None
        self.deliver_later(on_text, None if message is None else message.text)

    @staticmethod
    def in_background(call: Callable, *args) -> None:
        threading.Thread(target=call, args=args, daemon=True).start()

    def post(self, method: str, *args) -> None:
        """Вызов порта в главном цикле GLib; остановленная связь вызовов уже не делает."""
        self.deliver_later(getattr(self.port, method), self.url, *args)

    def deliver_later(self, call: Callable, *args) -> None:
        GLib.idle_add(self.deliver, call, args)

    def deliver(self, call, args: tuple) -> bool:
        if not self.stop.is_set():
            call(*args)
        return GLib.SOURCE_REMOVE


class ServerFeed:
    """Серверы из настроек плеера → вызовы FeedPort; курсоры потоков — в файле cursor_file."""

    def __init__(self, servers: list[str], port: FeedPort, cursor_file: Path) -> None:
        self.port = port
        self.cursors = CursorStore(cursor_file)
        self.links: dict[str, ServerLink] = {}
        self.set_servers(servers)

    def set_servers(self, servers: list[str]) -> None:
        """Связи — ровно с servers: новые стартуют, убранные останавливаются и забываются (server_reset)."""
        for url in servers:
            parse_server_address(url)
        wanted = list(dict.fromkeys(servers))
        for url in [url for url in self.links if url not in wanted]:
            self.drop(self.links.pop(url))
        for url in [url for url in wanted if url not in self.links]:
            self.links[url] = ServerLink(url, self.port, self.cursors)
            self.links[url].start()

    def drop(self, link: ServerLink) -> None:
        link.stop.set()
        link.thread.join(STOP_JOIN_SECONDS)
        self.cursors.forget(link.url)
        self.port.server_reset(link.url)

    def older(self, server: str, session_id: str) -> None:
        link = self.links.get(server)
        if link is None:
            log.warning("older: сервера %s нет в настройках", server)
        else:
            link.older(session_id)

    def fetch_text(self, server: str, session_id: str, message_id: int,
                   on_text: Callable[[str | None], None]) -> None:
        link = self.links.get(server)
        if link is None:
            log.warning("fetch_text: сервера %s нет в настройках", server)
            GLib.idle_add(run_once, on_text, (None,))
        else:
            link.fetch_text(session_id, message_id, on_text)

    def stop(self) -> None:
        for link in self.links.values():
            link.stop.set()
        deadline = time.monotonic() + STOP_JOIN_SECONDS
        for link in self.links.values():
            link.thread.join(max(0.0, deadline - time.monotonic()))
