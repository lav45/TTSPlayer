"""Настройки claude-tts для плеера: `python3 -m tts_player.claude_tts_config <tts-player>`.

Зовёт install.sh. <tts-player> — абсолютный путь к bin/tts-player (ссылке на него). В
~/.claude-tts/config.json ставятся mode = queue (хуки отдают речь демону через плеер) и
player_command = [<tts-player>, "sink"] (демон отдаёт звук плееру, а не играет сам). Персона
SUPERTONIC (модель Supertonic 3, русский) добавляется, если её нет, и тогда же становится
активной; уже настроенная не меняется. Остальные ключи файла не трогаются. Нет файла — выход 1:
его создаёт установщик claude-tts. Запись атомарная. В stdout — что сделано.

`--remove` вместо <tts-player> (зовёт uninstall.sh) убирает player_command, если он ведёт в
`tts-player sink`: демон снова играет звук сам. Режим, персоны и остальное остаются; нет файла — выход 0.
"""
import json
import os
import sys
from pathlib import Path

from tts_player.claude_settings import write_atomic

SUPERTONIC = "supertonic-3"
SUPERTONIC_PERSONA = {
    "description": "Supertonic 3, голос 3, русский с английскими словами (lang=ru)",
    "voice_sherpa": SUPERTONIC,
    "speaker_sherpa": 3,
    "speed": 1.7,
    "speed_method": "length_scale",
    "max_chars": 10000,
    "ai_type": "claude",
}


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


def player_config(config: dict, player: str) -> dict:
    """config с настройками плеера; исходный dict не меняется."""
    result = {**config, "mode": "queue", "player_command": [player, "sink"]}
    personas = dict(result.get("personas") or {})
    if SUPERTONIC not in personas:
        personas[SUPERTONIC] = SUPERTONIC_PERSONA
        result["personas"] = personas
        result["active_persona"] = SUPERTONIC
    return result


def without_player(config: dict) -> dict:
    """config без player_command плеера; чужой player_command остаётся; исходный dict не меняется."""
    command = config.get("player_command")
    is_player = (isinstance(command, list) and len(command) == 2 and command[1] == "sink"
                 and isinstance(command[0], str) and Path(command[0]).name == "tts-player")
    return {k: v for k, v in config.items() if k != "player_command"} if is_player else dict(config)


def main(args: list[str], config_path: Path | None = None) -> int:
    removing = args == ["--remove"]
    if len(args) != 1 or not (removing or os.path.isabs(args[0])):
        print("usage: python3 -m tts_player.claude_tts_config <абсолютный путь к tts-player>|--remove",
              file=sys.stderr)
        return 2
    path = Path.home() / ".claude-tts" / "config.json" if config_path is None else config_path
    if removing and not path.exists():
        print(f"{path} нет — убирать нечего")
        return 0
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"{path} не прочитан ({error}): сначала установщик claude-tts", file=sys.stderr)
        return 1
    if not isinstance(config, dict):
        print(f"{path} не объект JSON", file=sys.stderr)
        return 1
    updated = without_player(config) if removing else player_config(config, args[0])
    if updated == config:
        print(f"player_command плеера в {path} нет" if removing else f"настройки плеера уже в {path}")
        return 0
    write_atomic(path, json.dumps(updated, indent=2, ensure_ascii=False) + "\n")
    print(f"player_command плеера убран из {path}" if removing else f"настройки плеера вписаны в {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
