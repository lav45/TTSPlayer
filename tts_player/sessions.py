"""Реестр сессий серверов, о которых знает плеер, и файл sessions.json.

Сессия — пара (адрес сервера, session_id): номера и id уникальны в пределах сервера (К7). Файл
$XDG_STATE_HOME/tts-player/sessions.json (runtime_dir.state_home) пишет только плеер, атомарно:
{"active": {"server": "<адрес>", "id": "<session_id>"} | null,
 "sessions": [{"server": "<адрес>", "id": "<session_id>", "project": "<последний компонент cwd>"}, …]}.
Файл до серверов (сессии без адреса) не принимается: реестр пуст, сессии придут с серверов."""
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from tts_player import atomic_json

log = logging.getLogger(__name__)

APP_DIR = "tts-player"
FILE_NAME = "sessions.json"


class SessionKey(NamedTuple):
    """Сессия в плеере: адрес сервера (как в настройках) и session_id на нём."""
    server: str
    id: str


@dataclass(frozen=True)
class Session:
    server: str
    id: str
    project: str  # папка cwd сессии; "" — сервер её не назвал

    @property
    def key(self) -> SessionKey:
        return SessionKey(self.server, self.id)


def sessions_path(runtime_dir: Path) -> Path:
    return Path(runtime_dir) / APP_DIR / FILE_NAME


def read_sessions(path: Path) -> tuple[SessionKey | None, list[Session]]:
    """(active, sessions). Нет файла — (None, []); нечитаемый или неверной формы — ValueError."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, []
    except OSError as e:
        raise ValueError(f"не прочитан {path}: {e.strerror or e}") from e
    try:
        data = json.loads(text)
    except ValueError as e:
        raise ValueError(f"{path} не является корректным JSON: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"{path}: ожидался JSON-объект")
    raw = data.get("sessions")
    if not isinstance(raw, list):
        raise ValueError(f"{path}: sessions не список")
    sessions = []
    for item in raw:
        if not (isinstance(item, dict) and _strings(item, "server", "id", "project")):
            raise ValueError(f"{path}: элемент sessions {item!r} без строковых server, id и project")
        sessions.append(Session(item["server"], item["id"], item["project"]))
    active = data.get("active")
    if active is None:
        return None, sessions
    if not (isinstance(active, dict) and _strings(active, "server", "id")):
        raise ValueError(f"{path}: active {active!r} без строковых server и id")
    key = SessionKey(active["server"], active["id"])
    if key not in {s.key for s in sessions}:
        raise ValueError(f"{path}: active {active!r} нет в sessions")
    return key, sessions


def _strings(item: dict, *names: str) -> bool:
    return all(isinstance(item.get(name), str) for name in names)


class Sessions:
    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._sessions: list[Session] = []
        self._active: SessionKey | None = None

    @property
    def sessions(self) -> list[Session]:
        return list(self._sessions)

    @property
    def active(self) -> SessionKey | None:
        return self._active

    def has(self, key: SessionKey) -> bool:
        return any(s.key == key for s in self._sessions)

    def load(self) -> None:
        """Поднимает файл прошлого запуска; битый — пустой реестр и WARNING."""
        try:
            self._active, self._sessions = read_sessions(self._path)
        except ValueError as e:
            log.warning("sessions.json не принят, реестр пуст: %s", e)
            self._active, self._sessions = None, []

    def add(self, key: SessionKey, cwd: str | None) -> bool:
        """Сессия в конец списка, имя — папка cwd (нет cwd — пустое). False — сессия уже в списке,
        файл не пишется. Активной сессию делает плеер (select) сразу после добавления."""
        if self.has(key):
            return False
        self._sessions.append(Session(key.server, key.id, Path(cwd).name if cwd else ""))
        self._write()
        return True

    def name(self, key: SessionKey, cwd: str | None) -> bool:
        """Сессия без имени (открыта сообщением) получает имя — папку cwd. False — сессия не в списке,
        уже с именем или cwd нет; файл не пишется."""
        index = next((i for i, s in enumerate(self._sessions) if s.key == key), None)
        if index is None or self._sessions[index].project or not cwd:
            return False
        self._sessions[index] = Session(key.server, key.id, Path(cwd).name)
        self._write()
        return True

    def remove(self, key: SessionKey) -> bool:
        if not self.has(key):
            return False
        self._sessions = [s for s in self._sessions if s.key != key]
        if self._active == key:
            self._active = None
        self._write()
        return True

    def move(self, key: SessionKey, index: int) -> bool:
        """Сессия встаёт на место index списка (порядок папок в окне); index за краями — к краю.
        False — сессии нет в списке или она уже там, файл не пишется."""
        keys = [s.key for s in self._sessions]
        if key not in keys:
            return False
        old = keys.index(key)
        new = max(0, min(index, len(keys) - 1))
        if new == old:
            return False
        self._sessions.insert(new, self._sessions.pop(old))
        self._write()
        return True

    def select(self, key: SessionKey) -> bool:
        """Сессия из списка становится активной. False — она уже активна или не в списке,
        файл не пишется."""
        if key == self._active or not self.has(key):
            return False
        self._active = key
        self._write()
        return True

    def deselect(self) -> bool:
        """Активной не остаётся (папка сессии закрыта). False — активной и не было, файл не
        пишется."""
        if self._active is None:
            return False
        self._active = None
        self._write()
        return True

    def _write(self) -> None:
        active = self._active
        data = {
            "active": None if active is None else {"server": active.server, "id": active.id},
            "sessions": [{"server": s.server, "id": s.id, "project": s.project} for s in self._sessions],
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            atomic_json.write_json(self._path, data)
        except OSError as e:
            log.warning("Не удалось записать %s: %s", self._path, e.strerror or e)
