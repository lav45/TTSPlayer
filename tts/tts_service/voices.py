"""Папка голосов: голос Supertonic — подпапка с tts.json и voice.bin, id голоса — имя подпапки."""

import struct
import sys
from dataclasses import dataclass
from pathlib import Path

# Языки, которые движок Supertonic в sherpa-onnx 2.0.4 принимает в запросе (kSupertonicAvailableLangs в
# offline-tts-supertonic-impl.cc, без служебного «na»): список задаёт движок, а не файлы голоса
SUPERTONIC_LANGS = ("en", "ko", "ja", "ar", "bg", "cs", "da", "de", "el", "es", "et", "fi", "fr", "hi", "hr", "hu",
                    "id", "it", "lt", "lv", "nl", "pl", "pt", "ro", "ru", "sk", "sl", "sv", "tr", "uk", "vi")
# Файлы, по которым папка — голос Supertonic
VOICE_FILES = ("tts.json", "voice.bin")
# Заголовок voice.bin в sherpa-onnx (ParseVoiceStyleFromBinary): шесть int64 — формы ttl и dp, первое — число говорящих
VOICE_HEADER = struct.Struct("<6q")


class VoiceError(Exception):
    """Почему папка — не голос, одной строкой."""


@dataclass(frozen=True)
class Voice:
    id: str
    path: Path
    speakers: int
    langs: list[str]


class Voices:
    """Голоса папки folder; каждый вызов читает папку заново. В list() подпапка, которая не голос, пропускается со
    строкой в stderr; файлы папки голосами не бывают и пропускаются молча."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder

    @property
    def folder(self) -> Path:
        return self._folder

    def list(self) -> list[Voice]:
        """Голоса по возрастанию id."""
        voices = []
        for path in sorted(self._folder.iterdir()):
            if not is_voice_id(path.name) or not path.is_dir():
                continue
            try:
                voices.append(read_voice(path))
            except VoiceError as error:
                print(f"voices: {path.name} пропущен: {error}", file=sys.stderr, flush=True)
        return voices

    def exists(self, voice_id: str) -> bool:
        """Есть ли подпапка voice_id — голос или нет."""
        return is_voice_id(voice_id) and (self._folder / voice_id).is_dir()

    def find(self, voice_id: str) -> Voice | None:
        """Голос с этим id; нет такого — None. Читается только папка этого голоса, молча: id, который не имя подпапки
        (см. is_voice_id), — не голос."""
        if not is_voice_id(voice_id):
            return None
        path = self._folder / voice_id
        if not path.is_dir():
            return None
        try:
            return read_voice(path)
        except VoiceError:
            return None


def is_voice_id(name: str) -> bool:
    """Подходит ли name в имя подпапки голоса: не пустое, без «/» и NUL, не с точки — такие имена у служебных папок
    (временная папка скачивания) и у «.», «..»."""
    return bool(name) and not name.startswith(".") and "/" not in name and "\0" not in name


def read_voice(path: Path) -> Voice:
    missing = [name for name in VOICE_FILES if not (path / name).is_file()]
    if missing:
        raise VoiceError(f"нет {', '.join(missing)}")
    try:
        with (path / "voice.bin").open("rb") as stream:
            header = stream.read(VOICE_HEADER.size)
    except OSError as error:
        raise VoiceError(f"voice.bin: {error}") from error
    if len(header) < VOICE_HEADER.size:
        raise VoiceError(f"voice.bin: заголовок короче {VOICE_HEADER.size} байт")
    speakers = VOICE_HEADER.unpack(header)[0]
    if speakers < 1:
        raise VoiceError(f"voice.bin: число говорящих {speakers}")
    return Voice(path.name, path, speakers, list(SUPERTONIC_LANGS))
