"""Собственные настройки плеера: сколько последних реплик озвучивать (tail),
кнопка автовоспроизведения ⏩ (autoplay: открываются ли новые сессии и ввод текста сами), пауза других проигрывателей на время речи (pause_others) и
тишина до и после речи, пока они стоят (gap_ms), адрес и порт HTTP API плеера — его
единственного входа (listen_host, listen_port; tts_player.api_server), адрес TTS сервиса
(tts_url), голос озвучки (voice, speaker, lang, speed — поля POST /synthesize, К5), адреса серверов
сообщений (servers: К3 и К6, tts_player.server_feed) и сроки кэша плеера — текста и озвучки, каждого
по количеству сообщений и дням (text_cache_count, text_cache_days, audio_cache_count,
audio_cache_days; решение плана К7: 500 и 30, 200 и 7).

Файл $XDG_CONFIG_HOME/tts-player/settings.json (иначе ~/.config/tts-player/settings.json):
{"tail": <целое 1-20>, "autoplay": <true|false>, "pause_others": <true|false>,
 "gap_ms": <целое 0-10000>, "listen_host": <строка>, "listen_port": <целое 1-65535>,
 "tts_url": "http://<хост>:<порт>", "voice": <строка>, "speaker": <целое ≥ 0>,
 "lang": <строка>, "speed": <число 0.5-4.0>, "servers": ["http://<хост>:<порт>", …],
 "text_cache_count": <целое ≥ 1>, "text_cache_days": <целое ≥ 1>,
 "audio_cache_count": <целое ≥ 1>, "audio_cache_days": <целое ≥ 1>}.
Голос по умолчанию — персона supertonic-3, которую ставил install.sh (claude_tts_config);
первый запуск без голоса в файле берёт его из активной персоны claude-tts (import_voice).
Лишние ключи игнорируются (и dictation_gap_ms прежних версий: поле «Продолжать после диктовки
через» убрано — диктовка ставит озвучку на паузу, продолжает ▶). Чтение не бросает:
на любой порче возвращаются значения по умолчанию и пишется предупреждение в лог (stderr).
"""
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from tts_player import atomic_json
from tts_player.claude_tts_config import SUPERTONIC, SUPERTONIC_PERSONA
from tts_player.model import SpeechVoice
from tts_player.server_address import parse_server_address
from tts_player.settings_error import SettingsError

log = logging.getLogger(__name__)

APP_DIR = "tts-player"
FILE_NAME = "settings.json"
CACHE_LIMITS = ("text_cache_count", "text_cache_days", "audio_cache_count", "audio_cache_days")


@dataclass(frozen=True)
class Prefs:
    tail: int = 5
    autoplay: bool = True
    pause_others: bool = True
    gap_ms: int = 3000
    listen_host: str = "127.0.0.1"
    listen_port: int = 8737
    tts_url: str = "http://127.0.0.1:8738"  # TTS сервис на хосте (tts/.env)
    voice: str = SUPERTONIC
    speaker: int = SUPERTONIC_PERSONA["speaker_sherpa"]
    lang: str = "ru"  # персона SUPERTONIC — русский
    speed: float = SUPERTONIC_PERSONA["speed"]
    servers: tuple[str, ...] = ("http://127.0.0.1:8737",)  # сервер на этой машине (server/.env)
    text_cache_count: int = 500
    text_cache_days: int = 30
    audio_cache_count: int = 200
    audio_cache_days: int = 7

    @property
    def speech_voice(self) -> SpeechVoice:
        return SpeechVoice(self.voice, self.speaker, self.lang, self.speed)


class PlayerSettings:
    TAIL_MIN = 1
    TAIL_MAX = 20
    GAP_MIN_MS = 0
    GAP_MAX_MS = 10000
    PORT_MIN = 1  # API — единственный вход плеера: «не слушать» нет
    PORT_MAX = 65535
    SPEED_MIN = 0.5  # TTS сервис: speed вне 0.5–4.0 — 400 (К5)
    SPEED_MAX = 4.0

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    @staticmethod
    def default_path(env: Mapping[str, str]) -> Path:
        """XDG_CONFIG_HOME, если задан и не пуст, иначе HOME/.config (HOME из env)."""
        base = env.get("XDG_CONFIG_HOME")
        if base:
            return Path(base) / APP_DIR / FILE_NAME
        home = env.get("HOME")
        root = Path(home) if home else Path.home()
        return root / ".config" / APP_DIR / FILE_NAME

    def load(self) -> Prefs:
        defaults = Prefs()
        data = self._read_object()
        if data is None:
            return defaults
        tail = data.get("tail", defaults.tail)
        if not self._tail_valid(tail):
            log.warning("%s: tail %r вне %d-%d или не целое, взято %d",
                        self._path, tail, self.TAIL_MIN, self.TAIL_MAX, defaults.tail)
            tail = defaults.tail
        autoplay = data.get("autoplay", defaults.autoplay)
        if not isinstance(autoplay, bool):  # 0/1 — тоже не bool
            log.warning("%s: autoplay %r не true/false, взято %s",
                        self._path, autoplay, str(defaults.autoplay).lower())
            autoplay = defaults.autoplay
        pause_others = data.get("pause_others", defaults.pause_others)
        if not isinstance(pause_others, bool):
            log.warning("%s: pause_others %r не true/false, взято %s",
                        self._path, pause_others, str(defaults.pause_others).lower())
            pause_others = defaults.pause_others
        gap_ms = data.get("gap_ms", defaults.gap_ms)
        if not self._gap_valid(gap_ms):
            log.warning("%s: gap_ms %r вне %d-%d или не целое, взято %d",
                        self._path, gap_ms, self.GAP_MIN_MS, self.GAP_MAX_MS, defaults.gap_ms)
            gap_ms = defaults.gap_ms
        listen_host = data.get("listen_host", defaults.listen_host)
        if not self._host_valid(listen_host):
            log.warning("%s: listen_host %r не непустая строка, взято %s",
                        self._path, listen_host, defaults.listen_host)
            listen_host = defaults.listen_host
        listen_port = data.get("listen_port", defaults.listen_port)
        if not self._port_valid(listen_port):
            log.warning("%s: listen_port %r вне %d-%d или не целое, взято %d",
                        self._path, listen_port, self.PORT_MIN, self.PORT_MAX,
                        defaults.listen_port)
            listen_port = defaults.listen_port
        return Prefs(tail=tail, autoplay=autoplay, pause_others=pause_others, gap_ms=gap_ms,
                     listen_host=listen_host, listen_port=listen_port,
                     tts_url=self._loaded(data, "tts_url", defaults, self._url_valid),
                     voice=self._loaded(data, "voice", defaults, self._text_valid),
                     speaker=self._loaded(data, "speaker", defaults, self._speaker_valid),
                     lang=self._loaded(data, "lang", defaults, self._text_valid),
                     speed=self._loaded(data, "speed", defaults, self._speed_valid),
                     servers=tuple(self._loaded(data, "servers", defaults, self._servers_valid)),
                     **{key: self._loaded(data, key, defaults, self._cache_limit_valid)
                        for key in CACHE_LIMITS})

    def _loaded(self, data: dict, key: str, defaults: Prefs, valid: Callable[[object], bool]):
        """Значение key из файла; нет — по умолчанию молча, негодное — по умолчанию с
        предупреждением."""
        default = getattr(defaults, key)
        value = data.get(key, default)
        if not valid(value):
            log.warning("%s: %s %r негодно, взято %r", self._path, key, value, default)
            return default
        return value

    def import_voice(self, persona: dict) -> None:
        """Первый запуск: голоса в файле нет — значения persona (voice, speaker, speed из
        активной персоны claude-tts, claude_tts_config.persona_voice) записываются в файл.
        Голос в файле уже есть или persona пуста — ничего."""
        data = self._read_object() or {}
        valid = {"voice": self._text_valid, "speaker": self._speaker_valid,
                 "speed": self._speed_valid}
        persona = {key: value for key, value in persona.items() if valid[key](value)}
        if "voice" in data or not persona:
            return
        prefs = replace(self.load(), **persona)
        log.info("голос из персоны claude-tts перенесён в настройки плеера: %s", persona)
        self.save(prefs)

    def save(self, prefs: Prefs) -> None:
        if not self._tail_valid(prefs.tail):
            raise SettingsError(
                f"tail {prefs.tail!r} вне диапазона {self.TAIL_MIN}-{self.TAIL_MAX}"
            )
        if not self._gap_valid(prefs.gap_ms):
            raise SettingsError(
                f"gap_ms {prefs.gap_ms!r} вне диапазона {self.GAP_MIN_MS}-{self.GAP_MAX_MS}"
            )
        if not self._host_valid(prefs.listen_host):
            raise SettingsError("Адрес API плеера пуст или содержит пробелы")
        if not self._port_valid(prefs.listen_port):
            raise SettingsError(
                f"Порт {prefs.listen_port!r} вне диапазона {self.PORT_MIN}-{self.PORT_MAX}"
            )
        if not self._url_valid(prefs.tts_url):
            raise SettingsError(f"Адрес TTS сервиса {prefs.tts_url!r} не http://хост:порт")
        if not self._text_valid(prefs.voice) or not self._text_valid(prefs.lang):
            raise SettingsError("Голос и язык не должны быть пустыми")
        if not self._speaker_valid(prefs.speaker):
            raise SettingsError(f"Говорящий {prefs.speaker!r} не целое ≥ 0")
        if not self._speed_valid(prefs.speed):
            raise SettingsError(
                f"Скорость {prefs.speed!r} вне диапазона {self.SPEED_MIN}-{self.SPEED_MAX}"
            )
        bad = next((url for url in prefs.servers if not self._url_valid(url)), None)
        if bad is not None:
            raise SettingsError(f"Адрес сервера {bad!r} не http://хост:порт")
        for key in CACHE_LIMITS:
            if not self._cache_limit_valid(getattr(prefs, key)):
                raise SettingsError(f"{key} {getattr(prefs, key)!r} не целое ≥ 1")
        data = {"tail": prefs.tail, "autoplay": prefs.autoplay,
                "pause_others": prefs.pause_others, "gap_ms": prefs.gap_ms,
                "listen_host": prefs.listen_host, "listen_port": prefs.listen_port,
                "tts_url": prefs.tts_url, "voice": prefs.voice, "speaker": prefs.speaker,
                "lang": prefs.lang, "speed": prefs.speed, "servers": list(prefs.servers),
                **{key: getattr(prefs, key) for key in CACHE_LIMITS}}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            atomic_json.write_json(self._path, data)
        except OSError as e:
            raise SettingsError(f"Не удалось записать {self._path}: {e.strerror or e}") from e

    def _read_object(self) -> dict | None:
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as e:
            log.warning("Не удалось прочитать %s: %s", self._path, e.strerror or e)
            return None
        try:
            data = json.loads(text)
        except ValueError as e:
            log.warning("%s не является корректным JSON: %s", self._path, e)
            return None
        if not isinstance(data, dict):
            log.warning("%s: ожидался JSON-объект", self._path)
            return None
        return data

    @classmethod
    def _tail_valid(cls, value) -> bool:
        return cls._int_within(value, cls.TAIL_MIN, cls.TAIL_MAX)

    @classmethod
    def _gap_valid(cls, value) -> bool:
        return cls._int_within(value, cls.GAP_MIN_MS, cls.GAP_MAX_MS)

    @classmethod
    def _port_valid(cls, value) -> bool:
        return cls._int_within(value, cls.PORT_MIN, cls.PORT_MAX)

    @staticmethod
    def _url_valid(value) -> bool:
        if not isinstance(value, str):
            return False
        try:
            parse_server_address(value)
        except ValueError:
            return False
        return True

    @classmethod
    def _servers_valid(cls, value) -> bool:
        return isinstance(value, (list, tuple)) and all(cls._url_valid(url) for url in value)

    @staticmethod
    def _cache_limit_valid(value) -> bool:
        """Сколько сообщений или дней хранить: целое ≥ 1 (кэш на ноль ничего не хранил бы)."""
        return not isinstance(value, bool) and isinstance(value, int) and value >= 1

    @staticmethod
    def _text_valid(value) -> bool:
        return isinstance(value, str) and bool(value.strip())

    @staticmethod
    def _speaker_valid(value) -> bool:
        return not isinstance(value, bool) and isinstance(value, int) and value >= 0

    @classmethod
    def _speed_valid(cls, value) -> bool:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        return cls.SPEED_MIN <= value <= cls.SPEED_MAX

    @staticmethod
    def _host_valid(value) -> bool:
        return isinstance(value, str) and bool(value) and not any(c.isspace() for c in value)

    @staticmethod
    def _int_within(value, low: int, high: int) -> bool:
        """Целое (bool — не целое) в пределах [low, high]."""
        if isinstance(value, bool) or not isinstance(value, int):
            return False
        return low <= value <= high

