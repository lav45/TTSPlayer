"""Маршруты К5: список голосов папки и синтез предложения в WAV."""

import contextlib
import json
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

from tts_service.catalog import Catalog, CatalogError, NotInCatalogError
from tts_service.engine import SynthesisError, Synthesizer
from tts_service.voices import Voice, Voices

# Предел тела запроса: text не длиннее MAX_TEXT символов занимает в JSON не больше 12 байт на символ
# (\uXXXX\uXXXX) — 1 МБ вмещает его вместе с остальными полями
MAX_BODY = 1024 * 1024
# Предел text по К5, символов
MAX_TEXT = 10_000
# Скорость речи по К5
MIN_SPEED = 0.5
MAX_SPEED = 4.0
JSON = "application/json; charset=utf-8"
WAV = "audio/wav"


class ApiError(Exception):
    """Отказ по К5: код и причина, которая уходит клиенту в {"error": …}."""

    def __init__(self, status: HTTPStatus, reason: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.headers = headers or {}


class Handler(BaseHTTPRequestHandler):
    """Таблица маршрутов — `ROUTES` (ниже класса); `server` — `ServiceServer`."""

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
            self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "внутренняя ошибка сервиса"})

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

    def list_voices(self) -> None:
        voices = self.server.voices.list()
        self.reply_json(HTTPStatus.OK, [{"id": voice.id, "speakers": voice.speakers, "langs": voice.langs}
                                        for voice in voices])

    def install_voice(self, voice_id: str) -> None:
        try:
            with gateway_errors():
                voice, installed_now = self.server.catalog.install(voice_id)
        except NotInCatalogError:
            raise ApiError(HTTPStatus.NOT_FOUND, f"в каталоге нет голоса {voice_id}") from None
        status = HTTPStatus.CREATED if installed_now else HTTPStatus.OK
        self.reply_json(status, {"id": voice.id, "speakers": voice.speakers, "langs": voice.langs})

    def delete_voice(self, voice_id: str) -> None:
        if not self.server.catalog.remove(voice_id):
            raise ApiError(HTTPStatus.NOT_FOUND, f"нет голоса {voice_id}")
        # модель выгружается после удаления папки: запрос, который успел найти голос, не загрузит её заново из папки,
        # которой уже нет, и не оставит в памяти
        self.server.synthesizer.unload(voice_id)
        self.reply(HTTPStatus.NO_CONTENT, b"", JSON, {})

    def list_catalog(self) -> None:
        with gateway_errors():
            assets = self.server.catalog.list()
        self.reply_json(HTTPStatus.OK, [{"id": asset.id, "bytes": asset.bytes,
                                         "installed": self.server.catalog.installed(asset)} for asset in assets])

    def synthesize(self) -> None:
        fields = self.json_object()
        text = text_field(fields)
        voice_id = string_field(fields, "voice")
        speed = speed_field(fields)
        voice = self.server.voices.find(voice_id)
        if voice is None:
            raise ApiError(HTTPStatus.NOT_FOUND, f"нет голоса {voice_id}")
        speaker = speaker_field(fields, voice)
        lang = string_field(fields, "lang")
        if lang not in voice.langs:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"lang: {', '.join(voice.langs)}, а не {lang!r}")
        try:
            wav = self.server.synthesizer.synthesize(voice, text, speaker, speed, lang)
        except SynthesisError as error:
            self.log_error("%s", error)
            raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, f"синтез не удался: {error}") from None
        self.reply(HTTPStatus.OK, wav, WAV, {})

    def json_object(self) -> dict:
        try:
            fields = json.loads(self.body)
        except ValueError:
            raise ApiError(HTTPStatus.BAD_REQUEST, "тело: не JSON") from None
        if not isinstance(fields, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "тело: нужен JSON-объект")
        return fields

    def reply_json(self, status: HTTPStatus, content: dict | list, headers: dict[str, str] | None = None) -> None:
        self.reply(status, json.dumps(content, ensure_ascii=False).encode(), JSON, headers or {})

    def reply(self, status: HTTPStatus, data: bytes, content_type: str, headers: dict[str, str]) -> None:
        self.send_response(status)
        if data:
            self.send_header("Content-Type", content_type)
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


# Таблица маршрутов К5: (путь, метод, обработчик); путь с несколькими методами — несколько строк
ROUTES = (
    (re.compile(r"/voices"), "GET", Handler.list_voices),
    (re.compile(r"/voices/catalog"), "GET", Handler.list_catalog),
    (re.compile(r"/voices/([^/]+)"), "POST", Handler.install_voice),
    (re.compile(r"/voices/([^/]+)"), "DELETE", Handler.delete_voice),
    (re.compile(r"/synthesize"), "POST", Handler.synthesize),
)
Handler.routes = ROUTES


@contextlib.contextmanager
def gateway_errors():
    """Сбой GitHub (CatalogError) — 502 с причиной."""
    try:
        yield
    except CatalogError as error:
        raise ApiError(HTTPStatus.BAD_GATEWAY, str(error)) from None


def string_field(fields: dict, name: str) -> str:
    """Непустая строка."""
    value = fields.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{name}: нужна непустая строка")
    return value


def text_field(fields: dict) -> str:
    text = string_field(fields, "text")
    if len(text) > MAX_TEXT:
        raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"text: не длиннее {MAX_TEXT} символов, а не {len(text)}")
    return text


def speed_field(fields: dict) -> float:
    speed = fields.get("speed")
    # bool в Python — тоже int, а в JSON true — не число
    if isinstance(speed, bool) or not isinstance(speed, int | float) or not MIN_SPEED <= speed <= MAX_SPEED:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"speed: число от {MIN_SPEED} до {MAX_SPEED}")
    return float(speed)


def speaker_field(fields: dict, voice: Voice) -> int:
    speaker = fields.get("speaker")
    if isinstance(speaker, bool) or not isinstance(speaker, int) or not 0 <= speaker < voice.speakers:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"speaker: целое от 0 до {voice.speakers - 1} у голоса {voice.id}")
    return speaker


class ServiceServer(ThreadingHTTPServer):
    """HTTP-сервер К5 над папкой голосов voices, синтезом synthesizer и каталогом catalog."""

    def __init__(self, address: tuple[str, int], voices: Voices, synthesizer: Synthesizer, catalog: Catalog) -> None:
        self.voices = voices
        self.synthesizer = synthesizer
        self.catalog = catalog
        super().__init__(address, Handler)


def make_server(voices: Voices, synthesizer: Synthesizer, catalog: Catalog, host: str, port: int) -> ServiceServer:
    """HTTP-сервер К5; port 0 — любой свободный."""
    return ServiceServer((host, port), voices, synthesizer, catalog)
