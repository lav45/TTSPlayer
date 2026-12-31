"""Источник серверов К7: по потоку К3 и клиенту К6 на каждый сервер из настроек — вызовы ядра плеера в цикле GLib.

ServerFeed держит по рабочему потоку на сервер: поток читает EventStream (К3) и зовёт FeedPort ядра через
GLib.idle_add, чтобы ядро не знало о потоках. Курсор потока каждого сервера (Last-Event-ID) лежит в файле
JSON между запусками и сдвигается только в главном цикле, после вызова ядра с событием: недоставленное
событие не теряется, а приходит снова после перезапуска. Только стандартная библиотека и GLib.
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
from tts_player.throttled_write import ThrottledWrite

log = logging.getLogger(__name__)

SYNC_RETRY_SECONDS = 3.0  # пауза между попытками GET /sessions, пока сервер не отвечает
STOP_JOIN_SECONDS = 1.0  # на остановку всех потоков источника
CURSOR_WRITE_INTERVAL = 1.0  # файл курсоров с fsync пишется не чаще раза в секунду, кроме курсора после состояния


class FeedPort(Protocol):
    """Что источник серверов зовёт у ядра плеера; вызовы идут в главном цикле GLib."""

    def session_opened(self, server: str, session: SessionInfo) -> None: ...

    def session_closed(self, server: str, session_id: str) -> None: ...

    def session_selected(self, server: str, session_id: str) -> None: ...

    def messages_listed(self, server: str, session_id: str, items: list[MessageInfo], older_done: bool) -> None: ...

    def message_created(self, server: str, session_id: str, item: MessageInfo) -> None: ...

    def server_online(self, server: str, online: bool) -> None:
        """Поток К3 сервера открыт (True) или кончился (False); сервер убран из настроек — False."""

    def server_reset(self, server: str, epoch_changed: bool) -> None:
        """stream.reset: кэш этого сервера забыт; epoch_changed — хранилище сервера пересоздано (эпоха курсора другая),
        номера прослушанного этого сервера тоже забыты."""


def epoch_of(event_id: str) -> str:
    """Эпоха из id события К3 вида <эпоха>:<n>."""
    return event_id.rsplit(":", 1)[0]


def run_once(call: Callable, args: tuple) -> bool:
    """Вызов в цикле GLib один раз."""
    call(*args)
    return GLib.SOURCE_REMOVE


class CursorStore:
    """Курсоры потоков К3 по адресу сервера в файле JSON {адрес: Last-Event-ID}; каталог файла создаётся при записи.

    Работает в главном цикле GLib: запись отложена до CURSOR_WRITE_INTERVAL с прошлой (ThrottledWrite), flush пишет
    сразу."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.cursors = self.load()
        self.writer = ThrottledWrite(CURSOR_WRITE_INTERVAL, self.write)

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
        return self.cursors.get(url)

    def set(self, url: str, cursor: str, *, at_once: bool = False) -> None:
        if self.cursors.get(url) != cursor:
            self.cursors[url] = cursor
            self.writer.changed(at_once=at_once)

    def forget(self, url: str) -> None:
        if self.cursors.pop(url, None) is not None:
            self.writer.changed(at_once=False)

    def flush(self) -> None:
        self.writer.flush()

    def write(self) -> None:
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


@dataclass(eq=False)
class Fetch:
    """Запрос текста сообщения: on_text зовётся ровно один раз."""
    on_text: Callable[[str | None], None]
    answered: bool = False


class ServerLink:
    """Связь с одним сервером: рабочий поток читает К3, активные сессии берёт у К6 и зовёт порт ядра."""

    def __init__(self, url: str, port: FeedPort, cursors: CursorStore, cursor: str | None) -> None:
        self.url = url
        self.port = port
        self.cursors = cursors
        self.cursor = cursor  # с чем начинать поток: курсор прошлого запуска
        self.epoch = None if cursor is None else epoch_of(cursor)  # эпоха последнего id этого сервера
        # после stream.reset до первого id: вызовы ядра ждут, пока не станет известно, сменилась ли эпоха
        self.reset_lock = threading.Lock()
        self.resetting = False
        self.held: list[tuple[str, tuple]] = []
        self.api = ServerApi(url)
        self.stop = threading.Event()
        self.known_sessions: set[str] = set()  # переданные ядру и не закрытые: состояние потока их не повторяет
        # после GET /sessions до конца состояния потока: что вернул GET и что пришло в состоянии
        self.listed: set[str] | None = None
        self.state_sessions: set[str] = set()
        self.fetches: set[Fetch] = set()  # запросы текста без ответа; трогает только главный цикл
        self.pages_lock = threading.Lock()
        self.older_pages: dict[str, OlderPages] = {}
        self.thread = threading.Thread(target=self.run, name=f"feed {url}", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def run(self) -> None:
        stream = EventStream(self.url, self.cursor, on_cursor_block=self.end_of_state, on_online=self.report_online)
        if self.cursor is None and not self.sync_sessions():
            return
        for event in stream.follow(self.stop):
            if event.id is not None:
                self.settle_reset(event.id)
            self.handle(event)
            if event.id is not None:  # событие пропущено или передано — курсор встаёт за ним после вызова ядра
                self.post_cursor(event.id, at_once=False)

    def report_online(self, online: bool) -> None:
        """Связь — не данные сервера: идёт ядру сразу, не дожидаясь эпохи после stream.reset."""
        self.deliver_later(self.port.server_online, self.url, online)

    def end_of_state(self, cursor: str) -> None:
        """Блок с одним id кончает состояние потока: сессии, которых в нём нет, закрылись между GET и потоком."""
        self.settle_reset(cursor)
        if self.listed is not None:
            for session_id in sorted(self.listed - self.state_sessions):
                self.known_sessions.discard(session_id)
                self.post("session_closed", session_id)
            self.listed = None
        self.post_cursor(cursor, at_once=True)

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
        self.listed = {session.session_id for session in sessions}
        self.state_sessions = set()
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
            with self.reset_lock:
                self.resetting = True
            self.sync_sessions()
        elif event.type == "session.opened":
            session = ServerApi.build(SessionInfo, data)
            self.state_sessions.add(session.session_id)
            self.open_session(session)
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

    def forget_older(self, session_id: str) -> None:
        """Страница в полёте после этого отбрасывается: её листание уже не то, что в older_pages."""
        with self.pages_lock:
            self.older_pages.pop(session_id, None)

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
                # prev_iterator null при done false (сервер так не отвечает, но формат допускает): следующий older
                # запросит ту же страницу снова — безвредно, ядро отбросит повтор по номерам (MessageQueue.has_number)
                pages.iterator = page.prev_iterator or pages.iterator
                pages.done = page.done
            self.post("messages_listed", session_id, [] if page is None else page.items, pages.done)

    def fetch_text(self, session_id: str, message_id: int, on_text: Callable[[str | None], None]) -> None:
        fetch = Fetch(on_text)
        self.fetches.add(fetch)
        self.in_background(self.load_text, session_id, message_id, fetch)

    def load_text(self, session_id: str, message_id: int, fetch: Fetch) -> None:
        try:
            message = self.api.message(session_id, message_id)
        except ServerError as error:
            log.warning("текст сообщения %s сессии %s сервера %s не получен: %s",
                        message_id, session_id, self.url, error)
            message = None
        GLib.idle_add(run_once, self.answer, (fetch, None if message is None else message.text))

    def answer(self, fetch: Fetch, text: str | None) -> None:
        """Ответ на запрос текста в главном цикле; остановленная связь отвечает None — ответ один."""
        if not fetch.answered:
            fetch.answered = True
            self.fetches.discard(fetch)
            fetch.on_text(None if self.stop.is_set() else text)

    def cancel(self) -> None:
        """Связь больше не зовёт ядро; запросы текста без ответа получают None."""
        self.stop.set()
        for fetch in list(self.fetches):
            GLib.idle_add(run_once, self.answer, (fetch, None))

    @staticmethod
    def in_background(call: Callable, *args) -> None:
        threading.Thread(target=call, args=args, daemon=True).start()

    def settle_reset(self, event_id: str) -> None:
        """Первый id после stream.reset называет эпоху: ядру — server_reset с признаком её смены, затем вызовы,
        отложенные до него (сессии состояния)."""
        epoch = epoch_of(event_id)
        with self.reset_lock:
            if self.resetting:
                self.resetting = False
                held, self.held = self.held, []
                self.deliver_later(self.port.server_reset, self.url, epoch != self.epoch)
                for method, args in held:
                    self.deliver_later(getattr(self.port, method), self.url, *args)
            self.epoch = epoch

    def post(self, method: str, *args) -> None:
        """Вызов порта в главном цикле GLib; остановленная связь вызовов уже не делает. После stream.reset до
        первого id вызов ждёт (settle_reset)."""
        with self.reset_lock:
            if self.resetting:
                self.held.append((method, args))
                return
        self.deliver_later(getattr(self.port, method), self.url, *args)

    def post_cursor(self, cursor: str, *, at_once: bool) -> None:
        """Курсор встаёт в главном цикле после вызовов ядра, поставленных раньше."""
        self.deliver_later(self.cursors.set, self.url, cursor, at_once=at_once)

    def deliver_later(self, call: Callable, *args, **kwargs) -> None:
        GLib.idle_add(self.deliver, call, args, kwargs)

    def deliver(self, call: Callable, args: tuple, kwargs: dict) -> bool:
        if not self.stop.is_set():
            call(*args, **kwargs)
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
            self.links[url] = ServerLink(url, self.port, self.cursors, self.cursors.get(url))
            self.links[url].start()

    def drop(self, link: ServerLink) -> None:
        link.cancel()
        self.cursors.forget(link.url)
        self.port.server_online(link.url, False)  # остановленная связь своё False ядру уже не доставит
        self.port.server_reset(link.url, False)  # ядро забывает сервер целиком; эпоха не сравнивалась

    def forget_older(self, server: str, session_id: str) -> None:
        """Листание сессии забыто: следующий older — снова с самой новой страницы."""
        link = self.links.get(server)
        if link is not None:
            link.forget_older(session_id)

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
            link.cancel()
        deadline = time.monotonic() + STOP_JOIN_SECONDS
        for link in self.links.values():
            link.thread.join(max(0.0, deadline - time.monotonic()))
        self.cursors.flush()
