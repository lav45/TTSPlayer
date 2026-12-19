"""Клиент TTS сервиса К5: голоса, синтез предложения в WAV, каталог голосов, установка и удаление.

TtsClient разбирает ответы сервиса в датаклассы: берутся известные поля (лишние игнорируются), тип каждого
проверяется. Любой сбой — нет связи, тайм-аут, обрыв, ответ не 2xx (404 голоса, 400, 500, 502), ответ не того
вида — это TtsError с причиной. Только стандартная библиотека.
"""
import contextlib
import http.client
import json
import urllib.parse
from collections.abc import Iterator
from dataclasses import dataclass

from tts_player.server_address import parse_server_address
from tts_player.server_api import ServerApi, error_text

DEFAULT_TIMEOUT = 60.0
DOWNLOAD_DEADLINE = 600.0  # с: дольше сервис не качает голос с GitHub (tts_service.catalog.DOWNLOAD_DEADLINE)
INSTALL_TIMEOUT = DOWNLOAD_DEADLINE + 30.0  # install ждёт ответа чуть дольше, чем сервис качает
JSON = "application/json"
WAV_MAGIC = (b"RIFF", b"WAVE")  # (байты 0–3, байты 8–11) любого WAV


class TtsError(Exception):
    """Нет связи, тайм-аут, обрыв, ответ не 2xx, ответ не того вида; причина — в тексте."""


@dataclass(frozen=True)
class Voice:
    id: str
    speakers: int
    langs: list[str]


@dataclass(frozen=True)
class CatalogVoice:
    id: str
    bytes: int
    installed: bool


class TtsClient:
    """Запросы К5 одного сервиса: каждый на своём соединении."""

    def __init__(self, url: str, *, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.host, self.port = parse_server_address(url)
        self.url = url
        self.timeout = timeout

    def voices(self) -> list[Voice]:
        with self.expect_shape():
            return [self.voice(item) for item in self.list_of(self.request_json("GET", "/voices"))]

    def synthesize(self, text: str, voice: str, speaker: int, speed: float, lang: str) -> bytes:
        """WAV одного предложения."""
        fields = {"text": text, "voice": voice, "speaker": speaker, "speed": speed, "lang": lang}
        wav = self.request("POST", "/synthesize", fields)
        if (wav[:4], wav[8:12]) != WAV_MAGIC:
            raise TtsError(f"сервис {self.url}: ответ на /synthesize — не WAV")
        return wav

    def catalog(self) -> list[CatalogVoice]:
        with self.expect_shape():
            return [self.catalog_voice(item) for item in self.list_of(self.request_json("GET", "/voices/catalog"))]

    def install(self, voice_id: str) -> None:
        self.request("POST", self.voice_path(voice_id), timeout=INSTALL_TIMEOUT)

    def remove(self, voice_id: str) -> None:
        self.request("DELETE", self.voice_path(voice_id))

    @staticmethod
    def voice_path(voice_id: str) -> str:
        return f"/voices/{urllib.parse.quote(voice_id, safe='')}"

    @staticmethod
    def list_of(body) -> list:
        if not isinstance(body, list):
            raise TypeError(f"{body!r} не список")
        return body

    @staticmethod
    def voice(item) -> Voice:
        langs = ServerApi.field(item, "langs", list)
        if not all(isinstance(lang, str) for lang in langs):
            raise TypeError(f"langs: {langs!r} не список строк")
        return Voice(ServerApi.field(item, "id", str), ServerApi.field(item, "speakers", int), langs)

    @staticmethod
    def catalog_voice(item) -> CatalogVoice:
        return CatalogVoice(
            ServerApi.field(item, "id", str),
            ServerApi.field(item, "bytes", int),
            ServerApi.field(item, "installed", bool),
        )

    @contextlib.contextmanager
    def expect_shape(self) -> Iterator[None]:
        try:
            yield
        except (KeyError, TypeError) as error:
            raise TtsError(f"сервис {self.url}: ответ неожиданного вида: {error!r}") from error

    def request_json(self, method: str, path: str):
        body = self.request(method, path)
        try:
            return json.loads(body)
        except ValueError as error:
            raise TtsError(f"сервис {self.url}: ответ на {path} не JSON: {error}") from error

    def request(self, method: str, path: str, fields: dict | None = None, *,
                timeout: float | None = None) -> bytes:
        """Тело ответа 2xx; любой другой исход — TtsError. timeout — свой, иначе — клиента."""
        timeout = self.timeout if timeout is None else timeout
        payload = None if fields is None else json.dumps(fields, ensure_ascii=False).encode()
        headers = {} if payload is None else {"Content-Type": JSON}
        connection = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            connection.request(method, path, payload, headers)
            response = connection.getresponse()
            body = response.read()
        except TimeoutError as error:
            raise TtsError(f"сервис {self.url}: тайм-аут {timeout} с на {method} {path}") from error
        except (http.client.HTTPException, ConnectionResetError) as error:
            raise TtsError(f"сервис {self.url} оборвал соединение на {method} {path}: {error!r}") from error
        except OSError as error:
            raise TtsError(f"нет связи с сервисом {self.url}: {error!r}") from error
        finally:
            connection.close()
        if not 200 <= response.status < 300:
            reason = f"{response.status} {response.reason}: {error_text(body)}"
            raise TtsError(f"сервис {self.url} ответил {reason} на {method} {path}")
        return body
