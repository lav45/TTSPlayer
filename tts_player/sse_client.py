"""Читающая сторона К3: поток событий сервера (GET /events, SSE) с курсором и переподключением.

EventStream.follow подключается к серверу, отдаёт события как ServerEvent и после обрыва, ошибки, ответа не 200
или тишины дольше read_timeout ждёт retry_ms и подключается снова с Last-Event-ID последнего отданного события.
Только стандартная библиотека.
"""
import codecs
import http.client
import json
import logging
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from tts_player.server_address import parse_server_address

log = logging.getLogger(__name__)

EVENT_TYPES = ("session.opened", "message.created", "session.selected", "session.closed", "stream.reset")
DEFAULT_RETRY_MS = 3000  # пока сервер не прислал retry: — как в SSE по умолчанию у сервера (modules/server.md)
READ_TIMEOUT = 45.0  # сервер пингует раз в 15 с (PING_INTERVAL): три пинга подряд пропущены — соединение мертво
STOP_POLL = 0.1  # как часто соединение проверяет stop, пока читающий поток ждёт данных в сокете
# подключение идёт попытками такой длины, между ними проверяется stop: потерянные пакеты не держат остановку
CONNECT_ATTEMPT = 0.5
READ_CHUNK = 8192
EVENTS_PATH = "/events"
LAST_EVENT_ID = "Last-Event-ID"
LINE_END = re.compile(r"\r\n|\n|\r")


@dataclass(frozen=True)
class ServerEvent:
    id: str | None  # "<эпоха>:<n>"; у stream.reset — None
    type: str  # один из EVENT_TYPES
    data: dict


@dataclass(frozen=True)
class _Frame:
    """Событие потока как оно пришло: поля id и event, data — склеенные строки data:; у блока без data: — None."""
    id: str | None
    type: str
    data: str | None


class _FrameParser:
    """Разбор потока SSE по стандарту: строка с `:` в начале — комментарий, пустая строка завершает событие.

    Блок без data: событием не становится, но его id по стандарту двигает курсор: он отдаётся как _Frame с data None;
    блок без data: и без id не отдаётся. retry: с целым числом миллисекунд зовёт on_retry.
    """

    def __init__(self, on_retry: Callable[[int], None]) -> None:
        self.on_retry = on_retry
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.pending = ""
        self.event_id: str | None = None
        self.event_type = ""
        self.data: list[str] = []
        # пришёл пинг или блок события: соединение живое
        self.heard = False

    def feed(self, chunk: bytes) -> Iterator[_Frame]:
        text = self.pending + self.decoder.decode(chunk)
        *lines, self.pending = LINE_END.split(text)
        if text.endswith("\r"):  # за \r может прийти \n: строка и разделитель дойдут вместе со следующим куском
            self.pending = lines.pop() + "\r"
        for line in lines:
            frame = self.accept(line)
            if frame is not None:
                yield frame

    def accept(self, line: str) -> _Frame | None:
        if not line:
            return self.dispatch()
        if line.startswith(":"):
            self.heard = True
            return None
        name, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if name == "id":
            self.event_id = value
        elif name == "event":
            self.event_type = value
        elif name == "data":
            self.data.append(value)
        elif name == "retry" and value.isascii() and value.isdigit():
            self.on_retry(int(value))
        return None

    def dispatch(self) -> _Frame | None:
        frame = None
        if self.data:
            frame = _Frame(self.event_id, self.event_type or "message", "\n".join(self.data))
        elif self.event_id is not None:
            frame = _Frame(self.event_id, self.event_type, None)
        self.heard = self.heard or frame is not None
        self.event_id, self.event_type, self.data = None, "", []
        return frame


class EventStream:
    """Поток К3 одного сервера: GET {url}/events, курсор last_event_id, пауза retry_ms между подключениями.

    on_cursor_block(id) зовётся в читающем потоке на блок с одним id (сервер кончает им состояние), между событиями;
    on_online(True) — сервер ответил 200 и поток открыт, on_online(False) — открытый поток кончился (обрыв, остановка)."""

    def __init__(self, url: str, last_event_id: str | None = None, *, read_timeout: float = READ_TIMEOUT,
                 on_cursor_block: Callable[[str], None] | None = None,
                 on_online: Callable[[bool], None] | None = None) -> None:
        self.host, self.port = parse_server_address(url)
        self.url = url
        self.last_event_id = last_event_id
        self.retry_ms = DEFAULT_RETRY_MS
        self.read_timeout = read_timeout
        self.failing = False
        self.on_cursor_block = on_cursor_block  # блок с одним id: события нет, курсор встал — слушателю сказать об этом
        self.on_online = on_online or (lambda online: None)

    def follow(self, stop: threading.Event) -> Iterator[ServerEvent]:
        """События сервера, пока stop не выставлен; обрыв и недоступность сервера исключений не бросают."""
        while not stop.is_set():
            yield from self.read_connection(stop)
            if stop.wait(self.retry_ms / 1000):
                return

    def read_connection(self, stop: threading.Event) -> Iterator[ServerEvent]:
        connection = http.client.HTTPConnection(self.host, self.port, timeout=self.read_timeout)
        finished = threading.Event()
        response = None
        online = False
        try:
            connection.sock = self.connect(stop)
            if connection.sock is None:
                return
            # getresponse отдаёт сокет ответу и обнуляет connection.sock: охраннику нужен свой указатель на него
            guard = threading.Thread(target=shutdown_on_stop, args=(connection.sock, stop, finished), daemon=True)
            guard.start()
            headers = {} if self.last_event_id is None else {LAST_EVENT_ID: self.last_event_id}
            connection.request("GET", EVENTS_PATH, headers=headers)
            response = connection.getresponse()
            if response.status != 200:
                self.report_failure(f"сервер {self.url} ответил {response.status} {response.reason}")
                return
            online = True
            self.on_online(True)
            parser = _FrameParser(self.set_retry)
            while chunk := response.read1(READ_CHUNK):
                for frame in parser.feed(chunk):
                    if frame.data is None:
                        self.last_event_id = frame.id
                        if self.on_cursor_block is not None:
                            self.on_cursor_block(frame.id)
                        continue
                    event = self.to_event(frame)
                    if event is None:
                        continue
                    if event.id is not None:
                        self.last_event_id = event.id
                    yield event
                    if stop.is_set():
                        return
                if parser.heard:
                    # неудачи подряд кончаются, когда сервер что-то прислал, а не на ответе 200: сервер, который
                    # отвечает и молчит, иначе давал бы строку в журнале на каждое подключение
                    self.failing = False
            log.info("сервер %s закрыл поток событий", self.url)
        except (OSError, http.client.HTTPException) as error:
            if not stop.is_set():
                self.report_failure(f"поток событий {self.url} прервался: {error!r}")
        finally:
            finished.set()
            if online:
                self.on_online(False)
            # ответ с Connection: close владеет сокетом: connection.close() его не закрывает, пока открыт ответ
            if response is not None:
                response.close()
            connection.close()

    def connect(self, stop: threading.Event) -> socket.socket | None:
        """Сокет к серверу; подключение дольше read_timeout — TimeoutError; stop выставлен раньше — None."""
        deadline = time.monotonic() + self.read_timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"подключение дольше {self.read_timeout} с")
            try:
                sock = socket.create_connection((self.host, self.port), timeout=min(CONNECT_ATTEMPT, remaining))
            except TimeoutError:
                if stop.is_set():
                    return None
                continue
            sock.settimeout(self.read_timeout)
            return sock

    def set_retry(self, milliseconds: int) -> None:
        self.retry_ms = milliseconds

    def report_failure(self, message: str) -> None:
        """В журнал — первая неудача подряд: сервер лежит минутами, строка на каждое подключение — шум."""
        if not self.failing:
            log.warning(message)
        self.failing = True

    @staticmethod
    def to_event(frame: _Frame) -> ServerEvent | None:
        if frame.type not in EVENT_TYPES:
            log.warning("событие %r неизвестного типа %r пропущено", frame.id, frame.type)
            return None
        try:
            data = json.loads(frame.data)
        except ValueError as error:
            log.warning("событие %r (%s): data не JSON, пропущено: %s", frame.id, frame.type, error)
            return None
        if not isinstance(data, dict):
            log.warning("событие %r (%s): data не объект JSON, пропущено", frame.id, frame.type)
            return None
        return ServerEvent(frame.id, frame.type, data)


def shutdown_on_stop(sock: socket.socket, stop: threading.Event, finished: threading.Event) -> None:
    """Читающий поток стоит в сокете (чтение, ожидание заголовков): stop будит его, закрывая сокет."""
    while not finished.wait(STOP_POLL):
        if stop.is_set():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # соединение уже закрыто — читающий поток и так выходит
            return
