"""Окружение serve: адрес, порт и папка голосов."""

from dataclasses import dataclass
from pathlib import Path

HOST_ENV = "TTS_SERVICE_HOST"
PORT_ENV = "TTS_SERVICE_PORT"
VOICES_ENV = "TTS_SERVICE_VOICES"
GITHUB_API_ENV = "TTS_SERVICE_GITHUB_API"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8738
DEFAULT_VOICES = "/voices"
DEFAULT_GITHUB_API = "https://api.github.com"
# Номер TCP-порта — 16 бит; порт 0 («любой свободный») не допускается
MAX_PORT = 65535


class ConfigError(Exception):
    """Причина отказа читать окружение serve, одной строкой, начинается с имени переменной."""


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    # папка голосов: подпапка с tts.json и voice.bin — голос
    voices: Path
    # адрес API GitHub, из которого берётся каталог голосов; в тестах — заглушка
    github_api: str


def load_config(environ: dict[str, str]) -> Config:
    """Config из окружения; нет переменной — значение по умолчанию."""
    return Config(
        host=read_text(environ, HOST_ENV, DEFAULT_HOST),
        port=read_number(environ, PORT_ENV, DEFAULT_PORT, MAX_PORT),
        voices=Path(read_text(environ, VOICES_ENV, DEFAULT_VOICES)),
        github_api=read_text(environ, GITHUB_API_ENV, DEFAULT_GITHUB_API).rstrip("/"),
    )


def read_text(environ: dict[str, str], name: str, default: str) -> str:
    value = environ.get(name, default)
    if not value:
        raise ConfigError(f"{name}: нужна непустая строка")
    return value


def read_number(environ: dict[str, str], name: str, default: int, maximum: int) -> int:
    """Целое от 1 до maximum."""
    value = environ.get(name, str(default))
    # int() принял бы пробелы, знак и «1_0», а на длинной строке цифр бросил бы ValueError: только ASCII-цифры,
    # значащих не больше, чем в maximum
    significant = value.lstrip("0")
    digits = value.isascii() and value.isdigit() and len(significant) <= len(str(maximum))
    number = int(significant or "0") if digits else 0
    if not 1 <= number <= maximum:
        raise ConfigError(f"{name}: целое от 1 до {maximum}, а не {value[:20]!r}")
    return number
