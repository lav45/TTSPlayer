"""Голос активной персоны claude-tts (~/.claude-tts/config.json) для первого запуска плеера.

claude-tts плеер не ставит и не зовёт: файл остаётся на машине, где он стоял, и при первом запуске плеера его голос и
скорость переносятся в настройки плеера (PlayerSettings.import_voice).
"""
import json
from pathlib import Path


def persona_voice(path: Path) -> dict:
    """Голос активной персоны config.json для настроек плеера (PlayerSettings.import_voice):
    voice ← voice_sherpa (непустая строка), speaker ← speaker_sherpa (целое ≥ 0; -1 claude-tts —
    «по умолчанию»), speed ← speed (число). Sherpa-голос в claude-tts задаёт только персона
    (config.py форка: общего ключа нет); у персоны Piper его нет — голос остаётся supertonic-3
    настроек, а скорость переносится: Supertonic форк синтезирует на 1.0 и ускоряет atempo, как TTS
    сервис, Piper ускоряет при проигрывании или length_scale — тот же темп. Чего нет или что не того
    вида — не входит; файла нет или он битый — пусто."""
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
        persona = config["personas"][config["active_persona"]]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    if not isinstance(persona, dict):
        return {}
    voice = {}
    if isinstance(persona.get("voice_sherpa"), str) and persona["voice_sherpa"]:
        voice["voice"] = persona["voice_sherpa"]
    speaker = persona.get("speaker_sherpa")
    if isinstance(speaker, int) and not isinstance(speaker, bool) and speaker >= 0:
        voice["speaker"] = speaker
    speed = persona.get("speed")
    if isinstance(speed, (int, float)) and not isinstance(speed, bool):
        voice["speed"] = speed
    return voice
