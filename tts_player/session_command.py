"""Подкоманда `tts-player session add|remove|clear|select|has`: гейт хука Claude Code зовёт её на каждом хуке,
поэтому модуль не импортирует плеер и gi — только instance, sessions и стандартную библиотеку.

add, remove, clear и select не трогают sessions.json: кладут запрос в <runtime>/tts-player/control/<ns>.json (tts_player.runtime_dir)
(atomic_json.write_json: временный *.tmp рядом, затем rename; сбой убирает его);
список меняет плеер. has только читает sessions.json.
"""
import sys
import time
from pathlib import Path

from tts_player.atomic_json import write_json
from tts_player.instance import is_locked
from tts_player.runtime_dir import MISSING, runtime_dir
from tts_player.sessions import control_dir, read_sessions, sessions_path

SESSION_USAGE = "usage: tts-player session add <uuid> <cwd> | remove <uuid> | clear <uuid> <cwd> | select <uuid> | has <uuid>"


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
    """0 — UUID в sessions.json запущенного плеера; иначе 1 (нет runtime-каталога, плеера,
    файла, битый файл, нет UUID). Ничего не создаёт и не пишет."""
    runtime = runtime_dir()
    if runtime is None or not is_locked(runtime):
        return 1
    try:
        _active, sessions = read_sessions(sessions_path(runtime))
    except ValueError:
        return 1
    return 0 if any(s.id == session_id for s in sessions) else 1


def is_listed(runtime: Path, session_id: str) -> bool:
    """В sessions.json; нет файла или он битый — список пуст."""
    try:
        _active, sessions = read_sessions(sessions_path(runtime))
    except ValueError:
        return False
    return any(s.id == session_id for s in sessions)


def has_pending_requests(runtime: Path) -> bool:
    """В control/ лежит запрос, который плеер ещё не забрал: sessions.json за ним не поспевает."""
    control = control_dir(runtime)
    if not control.is_dir():
        return False
    return any(not p.name.startswith(".") for p in control.glob("*.json"))


def session_add(session_id: str, cwd: str) -> int:
    request = {"op": "add", "session": session_id, "cwd": cwd}
    return submit(session_id, request, noop_text="сессия уже в списке", sent_text="сессия передана плееру",
                  offline_text="плеер не запущен — сессия добавится при его запуске", noop_when_listed=True)


def session_remove(session_id: str) -> int:
    return submit_drop(session_id, {"op": "remove", "session": session_id})


def session_clear(session_id: str, cwd: str) -> int:
    """`/clear` в Claude Code: плеер убирает сессию, как remove; новая сессия, что придёт следом
    (`add`), откроется сама, как любая новая. cwd в запросе плеер больше не использует."""
    return submit_drop(session_id, {"op": "clear", "session": session_id, "cwd": cwd})


def session_select(session_id: str) -> int:
    """Ввод текста в сессии (хук UserPromptSubmit): плеер делает её активной, как клик по папке.
    Запрос не нужен, когда плеер не запущен (некому выбирать) или сессия уже активна, а
    необработанных запросов в control/ нет."""
    runtime = runtime_dir()
    if runtime is None:
        print(f"tts-player: {MISSING}", file=sys.stderr)
        return 1
    if not is_locked(runtime):
        print("плеер не запущен — выбирать некому")
        return 0
    if not has_pending_requests(runtime) and active_session(runtime) == session_id:
        print("сессия уже активна")
        return 0
    try:
        write_request(runtime, {"op": "select", "session": session_id})
    except OSError as e:
        print(f"tts-player: запрос не записан: {e}", file=sys.stderr)
        return 1
    print("сессия передана плееру на выбор")
    return 0


def active_session(runtime: Path) -> str | None:
    """active из sessions.json; нет файла или он битый — None."""
    try:
        active, _sessions = read_sessions(sessions_path(runtime))
    except ValueError:
        return None
    return active


def submit_drop(session_id: str, request: dict) -> int:
    """Общая часть remove и clear: запрос нужен, пока UUID в списке (или список отстаёт от control/)."""
    return submit(session_id, request, noop_text="сессия не в списке", sent_text="сессия передана плееру на удаление",
                  offline_text="плеер не запущен — сессия уберётся при его запуске", noop_when_listed=False)


def submit(session_id: str, request: dict, noop_text: str, sent_text: str, offline_text: str,
           noop_when_listed: bool) -> int:
    """Запрос не нужен, если список уже в нужном состоянии: add — UUID есть, remove и clear — UUID нет.
    Но пока в control/ лежат необработанные запросы, sessions.json устарел: тогда пишем всегда
    (add, remove и clear в плеере идемпотентны)."""
    runtime = runtime_dir()
    if runtime is None:
        print(f"tts-player: {MISSING}", file=sys.stderr)
        return 1
    if not has_pending_requests(runtime) and is_listed(runtime, session_id) == noop_when_listed:
        print(noop_text)
        return 0
    try:
        write_request(runtime, request)
    except OSError as e:
        print(f"tts-player: запрос не записан: {e}", file=sys.stderr)
        return 1
    print(sent_text if is_locked(runtime) else offline_text)
    return 0


def write_request(runtime: Path, request: dict) -> None:
    control = control_dir(runtime)
    control.mkdir(parents=True, exist_ok=True)
    write_json(control / f"{time.time_ns()}.json", request)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
