"""Подкоманда `tts-player sink [опции] <wav>`: проигрыватель демона claude-tts (player_command в
~/.claude-tts/config.json). Не играет, а отдаёт фразу плееру через его API (POST /sentence,
tts_player.player_api) и выходит, когда плеер её принял; звук играет плеер. Модуль не импортирует
плеер и gi: демон зовёт его на каждое предложение.

Запрос несёт WAV, id задачи — CLAUDE_TTS_MESSAGE_ID от демона, если это [0-9a-f]{1,64}, иначе
"unknown", — и имя файла демона; плеер кладёт его в store/ под именем <recv_ns>_<id>_<имя WAV>
(контракт (13)): порядок приёма — порядок вызовов. Опции (afplay -r у демона на macOS) не читаются,
<wav> — последний аргумент. Объявления демона (tts_announce.wav, tts_daemon_announce.wav)
пропускаются.

Выход 1: нет аргумента, WAV не читается, плеер не отвечает или отказал. Демон не читает ни код, ни
stderr, поэтому сбой идёт и в stderr, и в syslog (journalctl -t tts-player-sink; на macOS —
Console.app, поиск по tts-player-sink).
"""
import os
import re
import sys
import syslog
from pathlib import Path

from tts_player import player_api
from tts_player.model import UNKNOWN_TASK
from tts_player.player_api import PlayerError, PlayerUnavailable

ANNOUNCEMENTS = ("tts_announce.wav", "tts_daemon_announce.wav")
TASK_ID = re.compile(r"[0-9a-f]{1,64}")


def main(args: list[str]) -> int:
    if not args:
        return fail("не указан WAV-файл")
    wav = Path(args[-1])
    if wav.name in ANNOUNCEMENTS:
        return 0
    task_id = os.environ.get("CLAUDE_TTS_MESSAGE_ID", "")
    if not TASK_ID.fullmatch(task_id):
        task_id = UNKNOWN_TASK
    try:
        data = wav.read_bytes()
    except OSError as error:
        return fail(f"не удалось прочитать {wav}: {error}")
    try:
        player_api.sentence(data, task_id, wav.name)
    except (PlayerUnavailable, PlayerError) as error:
        return fail(f"{wav.name} не отдан плееру: {error}")
    return 0


def fail(message: str) -> int:
    print(f"tts-player sink: {message}", file=sys.stderr)
    syslog.openlog("tts-player-sink")
    syslog.syslog(syslog.LOG_ERR, message)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
