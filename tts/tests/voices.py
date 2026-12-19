"""Папки голосов Supertonic на временных данных тестов."""

import struct
from pathlib import Path


def make_voice(folder: Path, voice_id: str, speakers: int = 10) -> Path:
    """Папка голоса voice_id в folder: tts.json и voice.bin, в заголовке voice.bin — speakers говорящих."""
    voice = folder / voice_id
    voice.mkdir(parents=True)
    (voice / "tts.json").write_text("{}")
    # заголовок voice.bin Supertonic в sherpa-onnx: шесть int64 — формы ttl и dp, первое число — говорящие
    (voice / "voice.bin").write_bytes(struct.pack("<6q", speakers, 50, 256, speakers, 8, 16) + b"\0" * 64)
    return voice
