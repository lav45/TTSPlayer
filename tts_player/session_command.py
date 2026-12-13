"""Подкоманда `tts-player session add|remove|clear|select|has`: клиент API плеера (tts_player.player_api).
Гейт хука Claude Code зовёт её на каждом хуке, поэтому модуль не импортирует плеер и gi.

add, remove, clear и select — POST /session: ответ приходит, когда плеер запрос выполнил. has — GET
/sessions. Плеер не отвечает: add — код 1 (сессия не добавлена: хук `start` запускает плеер и ждёт его
раньше add); remove, clear, select — код 0, делать нечего; has — код 1. Плеер ответил ошибкой — код 1.
"""
import sys

from tts_player import player_api
from tts_player.player_api import PlayerError, PlayerUnavailable

SESSION_USAGE = ("usage: tts-player session add <uuid> <cwd> | remove <uuid> | clear <uuid> <cwd> | "
                 "select <uuid> | has <uuid>")


def main(args: list[str]) -> int:
    if len(args) == 3 and args[0] == "add":
        return session_add(args[1], args[2])
    if len(args) == 2 and args[0] == "remove":
        return session_remove(args[1])
    if len(args) == 3 and args[0] == "clear":
        return session_clear(args[1], args[2])
    if len(args) == 2 and args[0] == "select":
        return session_select(args[1])
    if len(args) == 2 and args[0] == "has":
        return session_has(args[1])
    print(SESSION_USAGE, file=sys.stderr)
    return 2


def session_has(session_id: str) -> int:
    """0 — сессия в списке запущенного плеера; иначе 1 (плеер не отвечает, ответил ошибкой, сессии
    нет). Ничего не печатает."""
    try:
        listed = player_api.sessions().get("sessions")
    except (PlayerUnavailable, PlayerError):
        return 1
    if not isinstance(listed, list):
        return 1
    return 0 if any(isinstance(s, dict) and s.get("id") == session_id for s in listed) else 1


def session_add(session_id: str, cwd: str) -> int:
    return request("add", session_id, cwd, done="сессия в списке плеера",
                   offline="плеер не запущен — сессия не добавлена", offline_code=1)


def session_remove(session_id: str) -> int:
    return request("remove", session_id, None, done="сессия убрана из плеера",
                   offline="плеер не запущен — убирать нечего", offline_code=0)


def session_clear(session_id: str, cwd: str) -> int:
    """`/clear` в Claude Code: плеер убирает сессию, как remove; новая сессия, что придёт следом
    (`add`), откроется сама, как любая новая."""
    return request("clear", session_id, cwd, done="сессия убрана из плеера",
                   offline="плеер не запущен — убирать нечего", offline_code=0)


def session_select(session_id: str) -> int:
    """Ввод текста в сессии (хук UserPromptSubmit): плеер делает её активной, как клик по папке
    (при отжатой ⏩ — ничего)."""
    return request("select", session_id, None, done="сессия передана плееру на выбор",
                   offline="плеер не запущен — выбирать некому", offline_code=0)


def request(op: str, session_id: str, cwd: str | None, done: str, offline: str,
            offline_code: int) -> int:
    try:
        player_api.session(op, session_id, cwd)
    except PlayerUnavailable as error:
        print(f"{offline} ({error})")
        return offline_code
    except PlayerError as error:
        print(f"tts-player: session {op}: {error}", file=sys.stderr)
        return 1
    print(done)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
