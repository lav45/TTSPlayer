"""HTTP API плеера — его единственный вход (контракт плеера): хуки Claude Code, `tts-player session`,
`claude-tts speak` хука, `tts-player sink` демона, плагин OpenCode и любой клиент по сети говорят с плеером
только так. Клиент на стандартной библиотеке — tts_player.player_api.

Сервер работает в своём потоке. Запрос, который меняет плеер или читает его состояние, выполняется в
главном цикле GLib (run_on_main): поток сервера ждёт результат не дольше MAIN_LOOP_WAIT, поэтому ответ
приходит, когда плеер уже сделал своё (после POST /session add сессия в списке, после POST /speak задача
в очереди сессии). Главный цикл не ответил — 503.

Запросы:
- GET /health — 200 {"ok": true}: плеер запущен и слушает.
- GET /sessions — 200 {"active": <id или null>, "sessions": [{"id": ..., "project": ...}, ...]}.
- POST /session — {"op": "add"|"remove"|"clear"|"select", "session": ..., "cwd": ...}; cwd — у add и
  clear. add — Player.add_session, remove — remove_session, clear — clear_session, select —
  select_typed_session (при отжатой ⏩ ничего). Ответ 200 {"ok": true}.
- POST /speak — озвучить текст. Тело — JSON-объект задачи хука ({"text": ...} обязательно; id,
  timestamp, session_id, project, persona, speed, speed_method и прочие поля — как у `claude-tts speak`)
  или просто текст (не application/json). Без session_id — сессия NETWORK_SESSION. С полем cwd (и для
  NETWORK_SESSION всегда) сначала add этой сессии. Без persona голос — текущий голос плеера (voice()).
  Задача — Player.take_task. Ответ 202 {"id": ...}.
- POST /sentence?task=<id задачи демона или unknown>&name=<имя WAV демона> — тело: WAV предложения (до
  MAX_SENTENCE_BYTES). Файл ложится в store/ (SentenceStore.put, в потоке сервера), предложение —
  Player.take_sentence. Ответ 202 {"ok": true}.

Негодный запрос — 400 {"error": причина}, неизвестный путь — 404, сбой плеера или записи — 500.
Проверки доступа нет: кто достучался до порта, тот и говорит. Поэтому по умолчанию адрес — 127.0.0.1;
другой адрес открывает плеер локальной сети.
"""
import json
import logging
import secrets
import socket
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Protocol, TypeVar
from urllib.parse import parse_qs, urlsplit

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from tts_player.model import HookTask, Sentence  # noqa: E402
from tts_player.sentence_store import SentenceStore  # noqa: E402
from tts_player.settings_error import SettingsError  # noqa: E402

log = logging.getLogger("tts_player.api_server")

NETWORK_SESSION = "network"
NETWORK_CWD = "network"  # папка в списке плеера — последняя часть пути
MAX_BODY_BYTES = 1024 * 1024
MAX_SENTENCE_BYTES = 64 * 1024 * 1024
MAIN_LOOP_WAIT = 10.0
SESSION_OPS = ("add", "remove", "clear", "select")

T = TypeVar("T")


class ApiPlayer(Protocol):
    """Что сервер зовёт у плеера; всё — в главном цикле."""

    def take_task(self, task: HookTask) -> None: ...
    def take_sentence(self, sentence: Sentence) -> None: ...
    def add_session(self, session_id: str, cwd: str) -> None: ...
    def remove_session(self, session_id: str) -> None: ...
    def clear_session(self, session_id: str, cwd: str) -> None: ...
    def select_typed_session(self, session_id: str) -> None: ...
    def sessions_view(self) -> dict: ...


class MainLoopBusy(Exception):
    """Главный цикл не выполнил вызов за MAIN_LOOP_WAIT."""


def run_on_main(fn: Callable[[], T], timeout: float = MAIN_LOOP_WAIT) -> T:
    """fn в главном цикле GLib; ждать результат (исключение fn — наружу) не дольше timeout."""
    done = threading.Event()
    box: dict = {}

    def call() -> bool:
        try:
            box["value"] = fn()
        except BaseException as error:  # noqa: BLE001 — передаётся в поток сервера
            box["error"] = error
        finally:
            done.set()
        return GLib.SOURCE_REMOVE

    GLib.idle_add(call)
    if not done.wait(timeout):
        raise MainLoopBusy(f"главный цикл не ответил за {timeout:g} с")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def parse_task(fields: dict) -> HookTask:
    """Задача из полей; нет строковых id и text — ValueError; негодные timestamp и speed —
    значения по умолчанию (с предупреждением)."""
    task_id = fields.get("id")
    text = fields.get("text")
    if not isinstance(task_id, str) or not isinstance(text, str):
        raise ValueError("нет строковых id и text")
    return HookTask(task_id, _number(fields, "timestamp", 0.0), str(fields.get("session_id", "")),
                    str(fields.get("project", "")), text, str(fields.get("persona", "")),
                    _number(fields, "speed", 1.0), fields)


def _number(fields: dict, key: str, default: float) -> float:
    """Число из поля; отсутствует — default молча, не число — default с предупреждением."""
    if key not in fields:
        return default
    value = fields[key]
    if isinstance(value, bool):
        log.warning("api: %s не число, беру %s", key, default)
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        log.warning("api: %s не число, беру %s", key, default)
        return default


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _Server6(_Server):
    address_family = socket.AF_INET6


class ApiServer:
    """Сервер API: listen(host, port) запускает его (или перезапускает на новом адресе), stop()
    останавливает. voice() — поля голоса для задачи без persona; None — оставить задачу как есть
    (демон возьмёт голос из config.json). on_main — исполнитель вызовов плеера (run_on_main)."""

    def __init__(self, player: ApiPlayer, store: SentenceStore,
                 voice: Callable[[], dict | None] = lambda: None,
                 on_main: Callable[[Callable[[], object]], object] = run_on_main) -> None:
        self._player = player
        self._store = store
        self._voice = voice
        self._on_main = on_main
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None
        self._address: tuple[str, int] | None = None

    @property
    def address(self) -> tuple[str, int] | None:
        """Адрес, который слушает сервер (порт — настоящий), или None."""
        if self._server is None:
            return None
        return self._server.server_address[:2]

    def listen(self, host: str, port: int) -> None:
        """Тот же адрес — ничего не делает; иначе старый сервер остановлен, новый запущен (port 0 —
        порт выберет система: для тестов, настройки плеера 0 не допускают). Занятый порт или негодный
        адрес — SettingsError с текстом для экрана настроек."""
        if self._server is not None and self._address == (host, port):
            return
        self.stop()
        server_class = _Server6 if ":" in host else _Server
        try:
            server = server_class((host, port), self._handler_class())
        except (OSError, OverflowError) as e:
            reason = e.strerror if isinstance(e, OSError) and e.strerror else str(e)
            raise SettingsError(f"Не удалось слушать {host}:{port}: {reason}") from e
        self._server = server
        self._address = (host, port)
        self._thread = threading.Thread(target=server.serve_forever, name="api-server", daemon=True)
        self._thread.start()
        log.info("api: слушаю %s:%d", host, self.address[1])

    def stop(self) -> None:
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join()
        self._server = None
        self._thread = None
        self._address = None

    def speak(self, fields: dict) -> str:
        """POST /speak: задача — в очередь сессии (перед ней add, если нужен); вернуть её id."""
        text = fields.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("нет непустого строкового text")
        fields = dict(fields)
        session = fields.get("session_id")
        if session is None or session == "":
            session = NETWORK_SESSION
            fields.setdefault("cwd", NETWORK_CWD)
        if not isinstance(session, str):
            raise ValueError("session_id не строка")
        fields["session_id"] = session
        cwd = fields.pop("cwd", None)
        if cwd is not None:
            if not isinstance(cwd, str) or not cwd:
                raise ValueError("cwd не непустая строка")
            fields.setdefault("project", Path(cwd).name)
        if not isinstance(fields.get("id"), str) or not fields["id"]:
            fields["id"] = secrets.token_hex(8)
        timestamp = fields.get("timestamp")
        if not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool):
            fields["timestamp"] = time.time()
        if "persona" not in fields:
            voice = self._voice()
            if voice:
                fields = {**voice, **fields}
        task = parse_task(fields)

        def take() -> None:
            if cwd is not None:
                self._player.add_session(session, cwd)
            self._player.take_task(task)

        self._on_main(take)
        log.info("api: задача %s %s %d chars", task.id, session, len(text))
        return task.id

    def session(self, request: dict) -> None:
        """POST /session: запрос сессии в плеер."""
        op = request.get("op")
        if op not in SESSION_OPS:
            raise ValueError(f"op не из {', '.join(SESSION_OPS)}")
        session = request.get("session")
        if not isinstance(session, str) or not session:
            raise ValueError("нет строкового session")
        cwd = request.get("cwd")
        if op in ("add", "clear") and (not isinstance(cwd, str) or not cwd):
            raise ValueError(f"у {op} нет строкового cwd")
        log.info("api: session %s %s", op, session)
        player = self._player
        calls = {
            "add": lambda: player.add_session(session, cwd),
            "remove": lambda: player.remove_session(session),
            "clear": lambda: player.clear_session(session, cwd),
            "select": lambda: player.select_typed_session(session),
        }
        self._on_main(calls[op])

    def sessions(self) -> dict:
        """GET /sessions: список сессий и активная."""
        return self._on_main(self._player.sessions_view)

    def sentence(self, data: bytes, task_id: str, name: str) -> None:
        """POST /sentence: WAV — в store/, предложение — в плеер."""
        if not data:
            raise ValueError("пустое тело")
        sentence = self._store.put(data, task_id, name)
        self._on_main(lambda: self._player.take_sentence(sentence))

    def _handler_class(self) -> type[BaseHTTPRequestHandler]:
        api = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "tts-player"

            def do_GET(self) -> None:  # noqa: N802 — имя задаёт http.server
                path = urlsplit(self.path).path
                if path == "/health":
                    self._reply(200, {"ok": True})
                elif path == "/sessions":
                    self._run(lambda: (200, api.sessions()))
                else:
                    self._reply(404, {"error": "нет такого пути"})

            def do_POST(self) -> None:  # noqa: N802
                url = urlsplit(self.path)
                if url.path == "/speak":
                    self._run(lambda: (202, {"id": api.speak(self._json_body())}))
                elif url.path == "/session":
                    self._run(self._session)
                elif url.path == "/sentence":
                    self._run(lambda: self._sentence(parse_qs(url.query)))
                else:
                    self._reply(404, {"error": "нет такого пути"})

            def _session(self) -> tuple[int, dict]:
                api.session(self._json_body())
                return 200, {"ok": True}

            def _sentence(self, query: dict[str, list[str]]) -> tuple[int, dict]:
                task_id = query.get("task", ["unknown"])[0]
                name = query.get("name", [""])[0]
                api.sentence(self._raw(MAX_SENTENCE_BYTES), task_id, name)
                return 202, {"ok": True}

            def _run(self, handle: Callable[[], tuple[int, dict]]) -> None:
                try:
                    status, data = handle()
                except ValueError as e:
                    self._reply(400, {"error": str(e)})
                except MainLoopBusy as e:
                    log.warning("api: %s %s: %s", self.command, self.path, e)
                    self._reply(503, {"error": str(e)})
                except Exception as e:  # noqa: BLE001 — сбой плеера или записи — 500, сервер жив
                    log.exception("api: %s %s упал", self.command, self.path)
                    self._reply(500, {"error": str(e)})
                else:
                    self._reply(status, data)

            def _raw(self, limit: int) -> bytes:
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    raise ValueError("Content-Length не число") from None
                if length <= 0:
                    raise ValueError("пустое тело")
                if length > limit:
                    raise ValueError(f"тело больше {limit} байт")
                return self.rfile.read(length)

            def _json_body(self) -> dict:
                raw = self._raw(MAX_BODY_BYTES)
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    raise ValueError("тело не UTF-8") from None
                content_type = self.headers.get("Content-Type", "").split(";")[0].strip()
                if content_type != "application/json":
                    return {"text": text}
                try:
                    data = json.loads(text)
                except ValueError:
                    raise ValueError("тело не JSON") from None
                if not isinstance(data, dict):
                    raise ValueError("тело не JSON-объект")
                return data

            def _reply(self, status: int, data: dict) -> None:
                payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                log.debug("api: %s %s", self.address_string(), format % args)

        return Handler
