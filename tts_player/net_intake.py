"""Приём сообщений для озвучки по сети: HTTP-сервер на адресе и порту из настроек плеера.

Сеть — ещё один писатель тех же почтовых ящиков, что и хуки: задача ложится в hook-queue/
(контракт (11)), запрос сессии — в control/ (контракт (14)); дальше всё делает плеер, как с
задачей хука. Сервер работает в своём потоке и только пишет файлы (атомарно, через
atomic_json), поэтому с циклом GLib не пересекается.

Запросы:
- GET /health — 200 {"ok": true}: плеер запущен и слушает.
- POST /speak — озвучить текст. Тело — JSON-объект задачи хука ({"text": ...} обязательно;
  session_id, project, persona, speed, speed_method и прочие поля — как у `claude-tts speak`)
  или просто текст (не application/json). Без session_id — сессия NETWORK_SESSION. С полем
  cwd (и для NETWORK_SESSION всегда) перед задачей пишется `session add`: сессия появится в
  списке раньше, чем плеер возьмёт задачу. Без persona голос — текущий голос плеера
  (DaemonSettings.active_voice). Ответ 202 {"id": ...}.
- POST /session — запрос `tts-player session` как есть: {"op": "add"|"remove"|"clear"|"select",
  "session": ..., "cwd": ...}; разбирает плеер (ControlRequests). Ответ 202.

Проверки доступа нет: кто достучался до порта, тот и говорит. Поэтому по умолчанию адрес —
127.0.0.1; другой адрес открывает плеер локальной сети.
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

from tts_player.atomic_json import write_json
from tts_player.settings_error import SettingsError

log = logging.getLogger("tts_player.net_intake")

NETWORK_SESSION = "network"
NETWORK_CWD = "network"  # папка в списке плеера — последняя часть пути
MAX_BODY_BYTES = 1024 * 1024
CONTROL_OPS = ("add", "remove", "clear", "select")


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _Server6(_Server):
    address_family = socket.AF_INET6


class NetIntake:
    """Сервер приёма: listen(host, port) запускает его (или перезапускает на новом адресе),
    port 0 — не слушать; stop() останавливает. voice() — поля голоса для задачи без persona;
    None — оставить задачу как есть (демон возьмёт голос из config.json)."""

    def __init__(self, hook_queue_dir: Path, control_dir: Path,
                 voice: Callable[[], dict | None] = lambda: None) -> None:
        self._hook_queue = Path(hook_queue_dir)
        self._control = Path(control_dir)
        self._voice = voice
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
        """Тот же адрес — ничего не делает; иначе старый сервер остановлен, новый запущен.
        Занятый порт или негодный адрес — SettingsError с текстом для экрана настроек."""
        if self._server is not None and self._address == (host, port):
            return
        self.stop()
        if port == 0:
            log.info("сеть: приём выключен (порт 0)")
            return
        server_class = _Server6 if ":" in host else _Server
        try:
            server = server_class((host, port), self._handler_class())
        except (OSError, OverflowError) as e:
            reason = e.strerror if isinstance(e, OSError) and e.strerror else str(e)
            raise SettingsError(f"Не удалось слушать {host}:{port}: {reason}") from e
        self._server = server
        self._address = (host, port)
        self._thread = threading.Thread(target=server.serve_forever, name="net-intake",
                                        daemon=True)
        self._thread.start()
        log.info("сеть: слушаю %s:%d", host, port)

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

    def speak(self, task: dict) -> str:
        """Задача в hook-queue/ (перед ней — session add, если нужен); вернуть её id.
        Негодная задача — ValueError с причиной."""
        text = task.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("нет непустого строкового text")
        task = dict(task)
        session = task.get("session_id")
        if session is None or session == "":
            session = NETWORK_SESSION
            task.setdefault("cwd", NETWORK_CWD)
        if not isinstance(session, str):
            raise ValueError("session_id не строка")
        task["session_id"] = session
        cwd = task.pop("cwd", None)
        if cwd is not None:
            if not isinstance(cwd, str):
                raise ValueError("cwd не строка")
            self.control({"op": "add", "session": session, "cwd": cwd})
            task.setdefault("project", Path(cwd).name)
        if not isinstance(task.get("id"), str) or not task["id"]:
            task["id"] = secrets.token_hex(8)
        if not isinstance(task.get("timestamp"), (int, float)) or isinstance(task.get("timestamp"), bool):
            task["timestamp"] = time.time()
        if "persona" not in task:
            voice = self._voice()
            if voice:
                task = {**voice, **task}
        self._hook_queue.mkdir(parents=True, exist_ok=True)
        # имя — как у плагина OpenCode и claude-tts: секунды с микросекундами, порядок по времени
        write_json(self._hook_queue / f"{time.time():.6f}_{secrets.token_hex(4)}.json", task)
        log.info("сеть: задача %s %s %d chars", task["id"], session, len(text))
        return task["id"]

    def control(self, request: dict) -> None:
        """Запрос сессии в control/ под именем, как у `tts-player session` (session_command)."""
        if request.get("op") not in CONTROL_OPS:
            raise ValueError(f"op не из {', '.join(CONTROL_OPS)}")
        if not isinstance(request.get("session"), str) or not request["session"]:
            raise ValueError("нет строкового session")
        self._control.mkdir(parents=True, exist_ok=True)
        write_json(self._control / f"{time.time_ns()}.json", request)
        log.info("сеть: session %s %s", request["op"], request["session"])

    def _handler_class(self) -> type[BaseHTTPRequestHandler]:
        intake = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "tts-player"

            def do_GET(self) -> None:  # noqa: N802 — имя задаёт http.server
                if self.path.split("?")[0] == "/health":
                    self._reply(200, {"ok": True})
                else:
                    self._reply(404, {"error": "нет такого пути"})

            def do_POST(self) -> None:  # noqa: N802
                path = self.path.split("?")[0]
                if path not in ("/speak", "/session"):
                    self._reply(404, {"error": "нет такого пути"})
                    return
                try:
                    body = self._body()
                    if path == "/speak":
                        task_id = intake.speak(body)
                        self._reply(202, {"id": task_id})
                    else:
                        intake.control(body)
                        self._reply(202, {"ok": True})
                except ValueError as e:
                    self._reply(400, {"error": str(e)})
                except OSError as e:
                    log.warning("сеть: запись запроса не удалась: %s", e)
                    self._reply(500, {"error": str(e)})

            def _body(self) -> dict:
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    raise ValueError("Content-Length не число") from None
                if length <= 0:
                    raise ValueError("пустое тело")
                if length > MAX_BODY_BYTES:
                    raise ValueError(f"тело больше {MAX_BODY_BYTES} байт")
                raw = self.rfile.read(length)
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
                log.debug("сеть: %s %s", self.address_string(), format % args)

        return Handler
