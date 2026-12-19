"""Плеер для тестов клиентов API: настоящий ApiServer (tts_player.api_server) над настоящим списком
сессий (Sessions во временном файле); задачи и предложения запоминаются. Вызовы плеера — прямо в потоке
сервера (on_main), без цикла GLib."""
import socket
import threading
from pathlib import Path

from tts_player.api_server import ApiServer
from tts_player.sentence_store import SentenceStore
from tts_player.sessions import SessionKey, Sessions

API = "api"  # сессии старого входа — без сервера: один условный адрес на всех


class ApiSessions:
    """Список сессий старого входа по session_id: Sessions с одним условным сервером API."""

    def __init__(self, path: Path) -> None:
        self._sessions = Sessions(path)

    @property
    def active(self) -> str | None:
        active = self._sessions.active
        return None if active is None else active.id

    @property
    def sessions(self):
        return self._sessions.sessions

    def has(self, session_id: str) -> bool:
        return self._sessions.has(SessionKey(API, session_id))

    def add(self, session_id: str, cwd: str) -> bool:
        return self._sessions.add(SessionKey(API, session_id), cwd)

    def remove(self, session_id: str) -> bool:
        return self._sessions.remove(SessionKey(API, session_id))

    def select(self, session_id: str) -> bool:
        return self._sessions.select(SessionKey(API, session_id))


def free_port() -> int:
    """Порт, который сейчас никто не слушает (для «плеер не запущен»)."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class FakePlayer:
    def __init__(self, sessions_file: Path) -> None:
        self.sessions = ApiSessions(sessions_file)
        self.calls: list[tuple] = []
        self.tasks: list = []
        self.sentences: list = []
        self.lock = threading.Lock()

    def take_task(self, task) -> None:
        with self.lock:
            self.tasks.append(task)

    def take_sentence(self, sentence) -> None:
        with self.lock:
            self.sentences.append(sentence)

    def add_session(self, session_id: str, cwd: str) -> None:
        with self.lock:
            self.calls.append(("add", session_id, cwd))
            self.sessions.add(session_id, cwd)

    def remove_session(self, session_id: str) -> None:
        with self.lock:
            self.calls.append(("remove", session_id))
            self.sessions.remove(session_id)

    def clear_session(self, session_id: str, cwd: str) -> None:
        with self.lock:
            self.calls.append(("clear", session_id, cwd))
            self.sessions.remove(session_id)

    def select_typed_session(self, session_id: str) -> None:
        with self.lock:
            self.calls.append(("select", session_id))
            if self.sessions.has(session_id):
                self.sessions.select(session_id)

    def sessions_view(self) -> dict:
        with self.lock:
            return {"active": self.sessions.active,
                    "sessions": [{"id": s.id, "project": s.project} for s in self.sessions.sessions]}


class FakePlayerApi:
    """start() — плеер запущен и слушает port; stop() — остановлен. url — его адрес."""

    def __init__(self, root: Path, port: int | None = None) -> None:
        self.player = FakePlayer(root / "fake-sessions.json")
        self.port = free_port() if port is None else port
        self.url = f"http://127.0.0.1:{self.port}"
        self._server = ApiServer(self.player, SentenceStore(root / "fake-runtime"),
                                 on_main=lambda fn: fn())

    def start(self) -> "FakePlayerApi":
        self._server.listen("127.0.0.1", self.port)
        return self

    def stop(self) -> None:
        self._server.stop()
