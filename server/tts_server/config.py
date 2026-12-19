"""Окружение serve: адрес, порт и каталог данных."""

from dataclasses import dataclass
from pathlib import Path

HOST_ENV = "TTS_SERVER_HOST"
PORT_ENV = "TTS_SERVER_PORT"
DATA_ENV = "TTS_SERVER_DATA"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8737
DEFAULT_DATA = "/data"
# Номер TCP-порта — 16 бит; порт 0 («любой свободный») в К2 не допускается
MAX_PORT = 65535
DATABASE = "server.db"


class ConfigError(Exception):
    """Причина отказа читать окружение serve, одной строкой, начинается с имени переменной."""


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    data: Path

    @property
    def database(self) -> Path:
        return self.data / DATABASE


def load_config(environ: dict[str, str]) -> Config:
    """Config из окружения; нет переменной — значение по умолчанию."""
    return Config(
        host=read_text(environ, HOST_ENV, DEFAULT_HOST),
        port=read_port(environ, PORT_ENV, DEFAULT_PORT),
        data=Path(read_text(environ, DATA_ENV, DEFAULT_DATA)),
    )


def read_text(environ: dict[str, str], name: str, default: str) -> str:
    value = environ.get(name, default)
    if not value:
        raise ConfigError(f"{name}: нужна непустая строка")
    return value


def read_port(environ: dict[str, str], name: str, default: int) -> int:
    port = environ.get(name, str(default))
    # int() принял бы пробелы, знак и «1_0», а на длинной строке цифр бросил бы ValueError: порт — только ASCII-цифры,
    # значащих не больше, чем в MAX_PORT
    significant = port.lstrip("0")
    digits = port.isascii() and port.isdigit() and len(significant) <= len(str(MAX_PORT))
    number = int(significant or "0") if digits else 0
    if not 1 <= number <= MAX_PORT:
        raise ConfigError(f"{name}: целое от 1 до {MAX_PORT}, а не {port[:20]!r}")
    return number
