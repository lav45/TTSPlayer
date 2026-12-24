"""Читающая сторона К6: активные сессии, сообщения сессии постранично и сообщение с текстом (GET к серверу).

ServerApi.sessions, messages и message разбирают ответы сервера в датаклассы: берутся известные поля (лишние
игнорируются), тип каждого проверяется; нет сессии или сообщения (404) — None,
любой другой сбой — ServerError с причиной. Только стандартная библиотека.
"""
import contextlib
import dataclasses
import http.client
import json
import typing
import urllib.parse
from collections.abc import Iterator
from dataclasses import dataclass

from tts_player.server_address import parse_server_address
from tts_player.server_reply import error_text, field

DEFAULT_TIMEOUT = 5.0


class ServerError(Exception):
    """Нет связи, тайм-аут, обрыв, ответ не 200 и не 404, ответ не того вида; причина — в тексте."""


@dataclass(frozen=True)
class SessionInfo:
    session_id: str
    cwd: str | None
    harness: str
    at: str


@dataclass(frozen=True)
class MessageInfo:
    id: int
    kind: str
    at: str
    title: str = ""  # заголовок сервера: начало текста одной строкой, длинный обрезан с «…»; "" — не пришёл


@dataclass(frozen=True)
class Page:
    items: list[MessageInfo]
    iterator: str | None
    prev_iterator: str | None
    done: bool


@dataclass(frozen=True)
class Message:
    id: int
    session_id: str
    kind: str
    text: str
    at: str


class ServerApi:
    """Запросы К6 одного сервера: GET {url}/sessions..., каждый на своём соединении."""

    def __init__(self, url: str, *, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.host, self.port = parse_server_address(url)
        self.url = url
        self.timeout = timeout

    def sessions(self) -> list[SessionInfo]:
        body = self.get("/sessions")
        if body is None:
            raise ServerError(f"сервер {self.url} ответил 404 на /sessions")
        with self.expect_shape():
            return [self.build(SessionInfo, item) for item in body]

    def messages(self, session_id: str, iterator: str | None = None, limit: int | None = None) -> Page | None:
        query = {name: value for name, value in (("limit", limit), ("iterator", iterator)) if value is not None}
        path = f"{self.session_path(session_id)}/messages"
        body = self.get(f"{path}?{urllib.parse.urlencode(query)}" if query else path)
        if body is None:
            return None
        with self.expect_shape():
            data = body["data"]
            if not isinstance(data, list):
                raise TypeError(f"data: {data!r} не список")
            return Page(
                [self.build(MessageInfo, item) for item in data],
                field(body, "iterator", str | None),
                field(body, "prevIterator", str | None),
                field(body, "done", bool),
            )

    def message(self, session_id: str, message_id: int) -> Message | None:
        body = self.get(f"{self.session_path(session_id)}/messages/{message_id}")
        if body is None:
            return None
        with self.expect_shape():
            return self.build(Message, body)

    @staticmethod
    def session_path(session_id: str) -> str:
        return f"/sessions/{urllib.parse.quote(session_id, safe='')}"

    @staticmethod
    def build(kind: type, item):
        """kind из известных полей объекта item; лишние поля игнорируются, поля со значением по умолчанию
        необязательны (сервер до них их не отдаёт)."""
        if not isinstance(item, dict):
            raise TypeError(f"{kind.__name__}: {item!r} не объект")
        optional = {f.name for f in dataclasses.fields(kind) if f.default is not dataclasses.MISSING}
        return kind(**{name: field(item, name, hint) for name, hint in typing.get_type_hints(kind).items()
                       if name in item or name not in optional})

    @contextlib.contextmanager
    def expect_shape(self) -> Iterator[None]:
        try:
            yield
        except (KeyError, TypeError) as error:
            raise ServerError(f"сервер {self.url}: ответ неожиданного вида: {error!r}") from error

    def get(self, path: str):
        """Разобранный JSON ответа 200; 404 — None; всё остальное — ServerError."""
        connection = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            body = response.read()
        except TimeoutError as error:
            raise ServerError(f"сервер {self.url}: тайм-аут {self.timeout} с на {path}") from error
        except (http.client.HTTPException, ConnectionResetError) as error:
            raise ServerError(f"сервер {self.url} оборвал соединение на {path}: {error!r}") from error
        except OSError as error:
            raise ServerError(f"нет связи с сервером {self.url}: {error!r}") from error
        finally:
            connection.close()
        if response.status == 404:
            return None
        if response.status != 200:
            raise ServerError(f"сервер {self.url} ответил {response.status} {response.reason}: {error_text(body)}")
        try:
            return json.loads(body)
        except ValueError as error:
            raise ServerError(f"сервер {self.url}: ответ на {path} не JSON: {error}") from error
