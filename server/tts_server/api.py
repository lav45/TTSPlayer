"""Маршруты К2: приём сессий и сообщений. Операции — только через Store."""

import json
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import get_args
from urllib.parse import unquote, urlsplit

from tts_server.store import Kind, Store

# Предел тела запроса по К2: 1 МБ
MAX_BODY = 1024 * 1024
KINDS = get_args(Kind.__value__)
JSON = "application/json; charset=utf-8"


class ApiError(Exception):
    """Отказ по К2: код 4xx и причина, которая уходит клиенту в {"error": …}."""

    def __init__(self, status: HTTPStatus, reason: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.headers = headers or {}


class Handler(BaseHTTPRequestHandler):
    """Таблица маршрутов — `ROUTES` (ниже класса); `server.store` — хранилище, которое ставит `make_server`."""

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

    def json_object(self) -> dict:
        try:
            fields = json.loads(self.body)
        except ValueError:
            raise ApiError(HTTPStatus.BAD_REQUEST, "тело: не JSON") from None
        if not isinstance(fields, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "тело: нужен JSON-объект")
        return fields

    def reply_json(self, status: HTTPStatus, content: dict, headers: dict[str, str] | None = None) -> None:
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


# Таблица маршрутов К2: (путь, метод, обработчик); путь с несколькими методами — несколько строк
ROUTES = (
    (re.compile(r"/sessions"), "POST", Handler.open_session),
    (re.compile(r"/sessions/([^/]+)"), "DELETE", Handler.close_session),
    (re.compile(r"/sessions/([^/]+)/select"), "POST", Handler.select_session),
    (re.compile(r"/sessions/([^/]+)/messages"), "POST", Handler.add_message),
)
Handler.routes = ROUTES


def string_field(fields: dict, name: str, *, empty: bool = True) -> str:
    value = fields.get(name)
    if not isinstance(value, str):
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{name}: нужна строка")
    if not empty and not value.strip():
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{name}: нужна непустая строка")
    return value


def make_server(store: Store, host: str, port: int) -> ThreadingHTTPServer:
    """HTTP-сервер К2 над `store`; port 0 — любой свободный."""
    server = ThreadingHTTPServer((host, port), Handler)
    server.store = store
    return server
