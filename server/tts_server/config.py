"""Окружение serve: адрес, порт, каталог данных, срок хранения сообщений и размер страницы К6."""

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

HOST_ENV = "TTS_SERVER_HOST"
PORT_ENV = "TTS_SERVER_PORT"
DATA_ENV = "TTS_SERVER_DATA"
RETENTION_ENV = "TTS_SERVER_RETENTION_DAYS"
PAGE_LIMIT_ENV = "TTS_SERVER_PAGE_LIMIT"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8737
DEFAULT_DATA = "/data"
DEFAULT_RETENTION_DAYS = 30
DEFAULT_PAGE_LIMIT = 10
# Номер TCP-порта — 16 бит; порт 0 («любой свободный») в К2 не допускается
MAX_PORT = 65535
# Наибольший срок, который вмещает timedelta
MAX_RETENTION_DAYS = timedelta.max.days
# limit страницы К6 — 1…250; размер страницы по умолчанию — в тех же границах
MAX_PAGE_LIMIT = 250
DATABASE = "server.db"


class ConfigError(Exception):
    """Причина отказа читать окружение serve, одной строкой, начинается с имени переменной."""


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    data: Path
    # сообщения старше срока удаляются (Store.purge)
    retention: timedelta
    # размер страницы сообщений К6 без limit в запросе
    page_limit: int

    @property
    def database(self) -> Path:
        return self.data / DATABASE


def load_config(environ: dict[str, str]) -> Config:
    """Config из окружения; нет переменной — значение по умолчанию."""
    return Config(
        host=read_text(environ, HOST_ENV, DEFAULT_HOST),
        port=read_number(environ, PORT_ENV, DEFAULT_PORT, MAX_PORT),
        data=Path(read_text(environ, DATA_ENV, DEFAULT_DATA)),
        retention=timedelta(days=read_number(environ, RETENTION_ENV, DEFAULT_RETENTION_DAYS, MAX_RETENTION_DAYS)),
        page_limit=read_number(environ, PAGE_LIMIT_ENV, DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT),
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
