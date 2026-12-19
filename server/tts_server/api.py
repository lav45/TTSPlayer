"""Маршруты К1 (хуки Claude Code — во входящую таблицу), К2 (приём сессий и сообщений), К3 (поток событий
`GET /events`) и К6 (активные сессии, сообщения сессии постранично и по номеру). Операции — только через Store, хуки —
через Inbox."""

import json
import re
import socket
import threading
from contextlib import contextmanager, suppress
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple, get_args
from urllib.parse import parse_qs, unquote, urlsplit

from tts_server.claude_code import EVENTS
from tts_server.config import MAX_PAGE_LIMIT
from tts_server.inbox import Inbox, Stopped
from tts_server.store import Event, Kind, Store

# Предел тела запроса по К2: 1 МБ
MAX_BODY = 1024 * 1024
KINDS = get_args(Kind.__value__)
JSON = "application/json; charset=utf-8"
EVENT_STREAM = "text/event-stream; charset=utf-8"
# Пауза переподключения клиента потока событий по К3, мс
RETRY_MS = 3000
# Без событий поток событий пишет пинг раз в столько секунд
PING_INTERVAL = 15
# Наибольшее целое INTEGER в sqlite (64 бита со знаком): номер больше не бывает ни у сообщения, ни у события
MAX_INTEGER = 2**63 - 1


class ApiError(Exception):
    """Отказ по К2: код 4xx и причина, которая уходит клиенту в {"error": …}."""

    def __init__(self, status: HTTPStatus, reason: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.headers = headers or {}


class Start(NamedTuple):
    """Начало потока событий по `Last-Event-ID`."""

    events: list[Event]
    # номер, после которого поток ждёт новые события
    position: int
    # events — текущее состояние: за ним блок с одним id, курсор клиента встаёт на position
    state: bool
    # перед состоянием — stream.reset: курсор клиента не годится
    reset: bool


class Handler(BaseHTTPRequestHandler):
    """Таблица маршрутов — `ROUTES` (ниже класса); `server` — `EventServer`, его `store` — хранилище."""

    protocol_version = "HTTP/1.1"
    routes: tuple

    def __getattr__(self, name: str):
        # do_GET, do_PUT, do_PATCH…: любой метод идёт в диспетчер, а он отвечает 405
        if name.startswith("do_"):
            return self.dispatch
        raise AttributeError(name)

    def dispatch(self) -> None:
        try:
            self.body = self.read_body()
            handler, groups = self.find_route()
            handler(self, *groups)
        except ApiError as error:
            self.reply_json(error.status, {"error": error.reason}, error.headers)
        except Exception as error:
            self.log_error("%r", error)
            self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "внутренняя ошибка сервера"})

    def read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = -1
        if length < 0:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Content-Length: нужно целое неотрицательное число")
        if length > MAX_BODY:
            # тело не читается: соединение закрывается, остаток тела не станет началом следующего запроса
            self.close_connection = True
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"тело запроса больше {MAX_BODY} байт")
        return self.rfile.read(length)

    def find_route(self):
        path = urlsplit(self.path).path
        known = [(method, handler, match) for route, method, handler in self.routes if (match := route.fullmatch(path))]
        if not known:
            raise ApiError(HTTPStatus.NOT_FOUND, f"нет пути {path}")
        for method, handler, match in known:
            if method == self.command:
                return handler, [unquote(group) for group in match.groups()]
        allowed = ", ".join(method for method, _, _ in known)
        reason = f"{self.command} не поддерживается, разрешено: {allowed}"
        raise ApiError(HTTPStatus.METHOD_NOT_ALLOWED, reason, {"Allow": allowed})

    def open_session(self) -> None:
        fields = self.json_object()
        session_id = string_field(fields, "session_id", empty=False)
        cwd = string_field(fields, "cwd")
        harness = string_field(fields, "harness", empty=False)
        created = self.server.store.open_session(session_id, cwd, harness)
        self.reply_empty(HTTPStatus.CREATED if created else HTTPStatus.OK)

    def close_session(self, session_id: str) -> None:
        self.server.store.close_session(session_id)
        self.reply_empty(HTTPStatus.NO_CONTENT)

    def select_session(self, session_id: str) -> None:
        if not self.server.store.select_session(session_id):
            raise ApiError(HTTPStatus.NOT_FOUND, f"нет сессии {session_id}")
        self.reply_empty(HTTPStatus.NO_CONTENT)

    def add_message(self, session_id: str) -> None:
        fields = self.json_object()
        text = string_field(fields, "text", empty=False)
        kind = string_field(fields, "kind", empty=False)
        if kind not in KINDS:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"kind: {', '.join(KINDS)}, а не {kind!r}")
        number = self.server.store.add_message(session_id, kind, text)
        self.reply_json(HTTPStatus.CREATED, {"id": number})

    def list_sessions(self) -> None:
        self.reply_json(HTTPStatus.OK, self.server.store.active_sessions())

    def list_messages(self, session_id: str) -> None:
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        limit = self.query_limit(query)
        iterator = self.query_iterator(query)
        page = self.server.store.page(session_id, iterator, limit)
        if page is None:
            raise ApiError(HTTPStatus.NOT_FOUND, f"нет сессии {session_id}")
        self.reply_json(HTTPStatus.OK, page)

    def show_message(self, session_id: str, message_id: str) -> None:
        number = ascii_number(message_id)
        message = None if number is None else self.server.store.message(session_id, number)
        if message is None:
            raise ApiError(HTTPStatus.NOT_FOUND, f"нет сообщения {message_id} в сессии {session_id}")
        self.reply_json(HTTPStatus.OK, message)

    def query_limit(self, query: dict[str, list[str]]) -> int:
        values = query.get("limit")
        if values is None:
            return self.server.page_limit
        number = ascii_number(values[0]) if len(values) == 1 else None
        if number is None or not 1 <= number <= MAX_PAGE_LIMIT:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"limit: целое от 1 до {MAX_PAGE_LIMIT}")
        return number

    def query_iterator(self, query: dict[str, list[str]]) -> str | None:
        """iterator как есть: «<id>» или «-<id>», id — целое из цифр ASCII."""
        values = query.get("iterator")
        if values is None:
            return None
        iterator = values[0]
        if len(values) != 1 or ascii_number(iterator.removeprefix("-")) is None:
            raise ApiError(HTTPStatus.BAD_REQUEST, "iterator: номер сообщения или минус и номер")
        return iterator

    def accept_hook(self, event: str) -> None:
        if event not in EVENTS:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"событие: {', '.join(EVENTS)}, а не {event!r}")
        fields = self.json_object()
        try:
            self.server.inbox.accept(event, fields)
        except Stopped:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "сервер останавливается") from None
        self.reply_empty(HTTPStatus.ACCEPTED)

    def stream_events(self) -> None:
        with self.server.streaming(self.connection):
            start = self.replay(self.headers.get("Last-Event-ID"))
            self.close_connection = True
            try:
                self.write_stream(start)
            except OSError:
                pass  # клиент ушёл или остановка закрыла сокет: поток кончается, это не ошибка
            except Exception as error:
                # ответ уже начат: второй ответ (500) в поток не пишется
                self.log_error("%r", error)

    def write_stream(self, start: Start) -> None:
        store = self.server.store
        position = start.position
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", EVENT_STREAM)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(f"retry: {RETRY_MS}\n\n".encode())
        if start.reset:
            self.wfile.write(b"event: stream.reset\ndata: {}\n\n")
        self.write_events(start.events)
        if start.state:
            # без data события нет, но по SSE id двигает курсор клиента: после обрыва он не получит событий старше
            # состояния (session.selected в состояние не входят)
            self.wfile.write(f"id: {store.epoch}:{position}\n\n".encode())
        while True:
            events = store.wait_after(position, self.server.ping_interval)
            if self.server.stopping:
                return
            if events:
                self.write_events(events)
                position = events[-1].n
            else:
                self.wfile.write(b": ping\n\n")

    def replay(self, cursor: str | None) -> Start:
        """Нет курсора — текущее состояние; курсор своей эпохи не дальше журнала — события после него; иначе — сброс и
        текущее состояние."""
        store = self.server.store
        if cursor is not None:
            number = cursor_number(cursor, store.epoch)
            if number is not None and number <= store.last_number():
                after = store.events_after(number)
                return Start(after, after[-1].n if after else number, state=False, reset=False)
        events, last = store.state()
        return Start(events, last, state=True, reset=cursor is not None)

    def write_events(self, events: list[Event]) -> None:
        epoch = self.server.store.epoch
        for event in events:
            data = json.dumps(event.data, ensure_ascii=False)
            self.wfile.write(f"id: {epoch}:{event.n}\nevent: {event.type}\ndata: {data}\n\n".encode())

    def json_object(self) -> dict:
        try:
            fields = json.loads(self.body)
        except ValueError:
            raise ApiError(HTTPStatus.BAD_REQUEST, "тело: не JSON") from None
        if not isinstance(fields, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "тело: нужен JSON-объект")
        return fields

    def reply_json(self, status: HTTPStatus, content: dict | list, headers: dict[str, str] | None = None) -> None:
        self.reply(status, json.dumps(content, ensure_ascii=False).encode(), headers or {})

    def reply_empty(self, status: HTTPStatus) -> None:
        self.reply(status, b"", {})

    def reply(self, status: HTTPStatus, data: bytes, headers: dict[str, str]) -> None:
        self.send_response(status)
        if data:
            self.send_header("Content-Type", JSON)
        for name, value in headers.items():
            self.send_header(name, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        # 204 — без тела и без Content-Length (RFC 9110)
        if status != HTTPStatus.NO_CONTENT:
            self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_request(self, *_args) -> None:
        """Журнал запросов не ведётся; ошибки (`log_error`) идут в stderr."""


# Таблица маршрутов К1, К2, К3 и К6: (путь, метод, обработчик); путь с несколькими методами — несколько строк
ROUTES = (
    (re.compile(r"/sessions"), "GET", Handler.list_sessions),
    (re.compile(r"/sessions"), "POST", Handler.open_session),
    (re.compile(r"/sessions/([^/]+)"), "DELETE", Handler.close_session),
    (re.compile(r"/sessions/([^/]+)/select"), "POST", Handler.select_session),
    (re.compile(r"/sessions/([^/]+)/messages"), "GET", Handler.list_messages),
    (re.compile(r"/sessions/([^/]+)/messages"), "POST", Handler.add_message),
    (re.compile(r"/sessions/([^/]+)/messages/([^/]+)"), "GET", Handler.show_message),
    (re.compile(r"/events"), "GET", Handler.stream_events),
    (re.compile(r"/claude-code/([^/]+)"), "POST", Handler.accept_hook),
)
Handler.routes = ROUTES


def string_field(fields: dict, name: str, *, empty: bool = True) -> str:
    value = fields.get(name)
    if not isinstance(value, str):
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{name}: нужна строка")
    if not empty and not value.strip():
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{name}: нужна непустая строка")
    return value


class EventServer(ThreadingHTTPServer):
    """HTTP-сервер К1, К2, К3 и К6; `server_close` кончает открытые потоки событий и ждёт, пока они выйдут."""

    def __init__(self, address: tuple[str, int], store: Store, inbox: Inbox, page_limit: int) -> None:
        # до super().__init__: не заняв адрес, он зовёт server_close
        self.store = store
        self.inbox = inbox
        # размер страницы сообщений К6 без limit в запросе
        self.page_limit = page_limit
        self.ping_interval = PING_INTERVAL
        self.stopping = False
        # сокеты открытых потоков событий
        self._streams: set[socket.socket] = set()
        self._streams_changed = threading.Condition()
        super().__init__(address, Handler)

    @contextmanager
    def streaming(self, connection: socket.socket):
        """Учёт открытого потока событий на сокете `connection`: остановка ждёт его конца; сервер уже
        останавливается — отказ 503, хранилища поток не касается."""
        with self._streams_changed:
            if self.stopping:
                raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "сервер останавливается")
            self._streams.add(connection)
        try:
            yield
        finally:
            with self._streams_changed:
                self._streams.discard(connection)
                self._streams_changed.notify_all()

    def server_close(self) -> None:
        # потоки запросов — демоны, ThreadingMixIn их не ждёт; поток событий после остановки не должен трогать хранилище
        with self._streams_changed:
            self.stopping = True
            connections = list(self._streams)
        self.store.wake()
        for connection in connections:
            # запись клиенту, который не читает, стоит на полном буфере: закрытый сокет её обрывает
            with suppress(OSError):  # клиент уже закрыл соединение
                connection.shutdown(socket.SHUT_RDWR)
        with self._streams_changed:
            self._streams_changed.wait_for(lambda: not self._streams)
        super().server_close()


def ascii_number(text: str) -> int | None:
    """Целое ≥ 0 из одних цифр ASCII, не больше MAX_INTEGER; иначе None (int() принял бы пробелы, знак, «1_0» и
    арабские цифры, а на очень длинной строке цифр бросил бы ValueError)."""
    if not (text.isascii() and text.isdigit()) or len(text) > len(str(MAX_INTEGER)):
        return None
    number = int(text)
    return number if number <= MAX_INTEGER else None


def cursor_number(cursor: str, epoch: str) -> int | None:
    """Номер из `Last-Event-ID` вида `<эпоха>:<n>`; чужая эпоха или n не целое ≥ 0 — None."""
    cursor_epoch, _, number = cursor.partition(":")
    if cursor_epoch != epoch:
        return None
    return ascii_number(number)


def make_server(store: Store, inbox: Inbox, host: str, port: int, page_limit: int) -> EventServer:
    """HTTP-сервер К1, К2, К3 и К6 над `store`, хуки — во входящую таблицу `inbox`; port 0 — любой свободный;
    page_limit — размер страницы К6 без `limit` в запросе."""
    return EventServer((host, port), store, inbox, page_limit)
