"""Приёмка процесса плеера: сессии и сообщения — с заглушки сервера сообщений (FakeMessageServer: К3 и
К6) по servers настроек; синтез — заглушка TTS сервиса К5 (FakeTtsService) по tts_url настроек: отвечает
WAV или держит запросы; проверка — строки stderr плеера."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import http.server
import io
import json
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import uuid
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gi.repository import GLib

from tests.mpris_fake import FakeBus, FakePlayer

ROOT = Path(__file__).resolve().parent.parent
WAIT = 10.0
QUIET = 1.0
RATE = 8000
SECONDS = 0.25
PROTOCOL = ("playing ", "error ")
# Время сообщений сервера — час назад от запуска: фиксированная дата устаревала по срокам кэша.
AT = (datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)).isoformat()
BROKEN = "Битый."  # на это предложение заглушка TTS отвечает WAV с испорченными данными
# строка журнала плеера о задаче синтеза: «piece <сессия> i/n <id>» или «whole <сессия> n <id>»
SYNTHESIS_LINE = re.compile(r"^(?:piece|whole) (?P<session>\S+) \S+ (?P<task>[0-9a-f]+)$")


def wav_bytes(seconds: float = SECONDS) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(RATE)
        f.writeframes(b"\x00\x00" * int(RATE * seconds))
    return buffer.getvalue()


class FakeTtsService:
    """Заглушка TTS сервиса К5 на http.server в процессе теста: GET /voices — supertonic-3;
    POST /synthesize запоминается (requests) и сразу отвечает WAV длиной seconds (на BROKEN —
    заголовок WAV и мусор вместо данных); answering False — держит запрос до stop, синтез
    плеера стоит."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.answering = True
        self.seconds = SECONDS  # длина WAV ответа
        self.released = threading.Event()
        service = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self.reply(200, json.dumps([{"id": "supertonic-3", "speakers": 10,
                                             "langs": ["ru", "en"]}]).encode(), "application/json")

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", 0))
                service.requests.append(json.loads(self.rfile.read(length)))
                if not service.answering:
                    service.released.wait(WAIT * 6)  # плеер к этому времени уже вышел
                    return
                if service.requests[-1]["text"] == BROKEN:
                    self.reply(200, b"RIFF\x24\x00\x00\x00WAVE" + b"not a wav at all", "audio/wav")
                    return
                self.reply(200, wav_bytes(service.seconds), "audio/wav")

            def reply(self, status: int, body: bytes, kind: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def stop(self) -> None:
        self.released.set()
        self.server.shutdown()
        self.server.server_close()


class FakeMessageServer:
    """Заглушка сервера сообщений на http.server в процессе теста: открытые сессии (GET /sessions),
    поток событий К3 (GET /events: без Last-Event-ID — состояние и блок с одним id, с ним — события
    после него, затем новые по мере появления) и К6 (страницы сообщений и сообщение с текстом).
    Номер сообщения — номер его события message.created, как у настоящего сервера."""
    EPOCH = "e2e"

    def __init__(self) -> None:
        self.changed = threading.Condition()
        self.open_sessions: dict[str, dict] = {}
        self.messages: dict[str, list[dict]] = {}  # session_id → по возрастанию id
        self.events: list[tuple[int, str, dict]] = []
        self.last = 0
        self.streams = 0  # сколько раз подключались к /events
        self.paths: list[str] = []
        self.stopping = False
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:  # noqa: N802
                url = urllib.parse.urlsplit(self.path)
                server.paths.append(url.path)
                parts = url.path.strip("/").split("/")
                if parts == ["events"]:
                    self.stream(self.headers.get("Last-Event-ID"))
                elif parts == ["sessions"]:
                    with server.changed:
                        self.reply(200, list(server.open_sessions.values()))
                elif len(parts) == 3 and parts[0] == "sessions" and parts[2] == "messages":
                    self.reply(*server.page(parts[1], urllib.parse.parse_qs(url.query)))
                elif len(parts) == 4 and parts[0] == "sessions" and parts[2] == "messages":
                    self.reply(*server.message(parts[1], int(parts[3])))
                else:
                    self.reply(404, {"error": "нет"})

            def reply(self, status: int, body) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def stream(self, last_event_id: str | None) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                with server.changed:
                    server.streams += 1
                    server.changed.notify_all()
                    if last_event_id is None:
                        chunk = "".join(block(None, "session.opened", info)
                                        for info in server.open_sessions.values())
                        chunk += f"id: {server.EPOCH}:{server.last}\n\n"
                        sent = server.last
                    else:
                        chunk, sent = "", int(last_event_id.rsplit(":", 1)[1])
                try:
                    self.wfile.write(chunk.encode())
                    self.wfile.flush()
                    while True:
                        with server.changed:
                            server.changed.wait_for(lambda: server.stopping or server.last > sent, 0.5)
                            if server.stopping:
                                return
                            fresh = [e for e in server.events if e[0] > sent]
                        if fresh:
                            sent = fresh[-1][0]
                        text = "".join(block(f"{server.EPOCH}:{n}", name, data) for n, name, data in fresh)
                        self.wfile.write((text or ": ping\n\n").encode())
                        self.wfile.flush()
                except OSError:
                    return

            def log_message(self, *args) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def stop(self) -> None:
        with self.changed:
            self.stopping = True
            self.changed.notify_all()
        self.server.shutdown()
        self.server.server_close()

    def event(self, name: str, data: dict) -> int:
        with self.changed:
            self.last += 1
            self.events.append((self.last, name, data))
            self.changed.notify_all()
            return self.last

    def open(self, session_id: str, cwd: str = "/w/proj") -> None:
        info = {"session_id": session_id, "cwd": cwd, "harness": "claude-code", "at": AT}
        with self.changed:
            self.open_sessions[session_id] = info
            self.messages.setdefault(session_id, [])
        self.event("session.opened", info)

    def close(self, session_id: str) -> None:
        with self.changed:
            del self.open_sessions[session_id]
        self.event("session.closed", {"session_id": session_id})

    def select(self, session_id: str) -> None:
        self.event("session.selected", {"session_id": session_id})

    def say(self, session_id: str, text: str) -> int:
        """Сообщение с текстом: message.created; его номер."""
        with self.changed:
            number = self.last + 1
            self.messages[session_id].append({"id": number, "session_id": session_id, "kind": "reply",
                                              "text": text, "at": AT})
        self.event("message.created", {"id": number, "session_id": session_id, "kind": "reply", "at": AT})
        return number

    def page(self, session_id: str, query: dict) -> tuple[int, dict]:
        """Самые новые limit (по умолчанию 10) или старее iterator=-<id>; data по возрастанию."""
        with self.changed:
            if session_id not in self.messages:
                return 404, {"error": "нет сессии"}
            limit = int(query.get("limit", ["10"])[0])
            iterator = query.get("iterator", [None])[0]
            items = self.messages[session_id]
            if iterator is not None:
                items = [m for m in items if m["id"] < -int(iterator)]
            data = [{"id": m["id"], "kind": m["kind"], "at": m["at"]} for m in items[-limit:]]
            done = len(items) <= limit
        first = data[0]["id"] if data else None
        return 200, {"data": data, "iterator": None if not data else str(data[-1]["id"]),
                     "prevIterator": None if first is None else f"-{first}", "done": done}

    def message(self, session_id: str, number: int) -> tuple[int, dict]:
        with self.changed:
            found = next((m for m in self.messages.get(session_id, []) if m["id"] == number), None)
        return (404, {"error": "нет сообщения"}) if found is None else (200, found)

    def wait_streams(self, count: int) -> None:
        with self.changed:
            if not self.changed.wait_for(lambda: self.streams >= count, WAIT):
                raise AssertionError("плеер не подключился к потоку событий")


def block(event_id: str | None, name: str, data: dict) -> str:
    head = "" if event_id is None else f"id: {event_id}\n"
    return f"{head}event: {name}\ndata: {json.dumps(data)}\n\n"


class PlayerProcessCase(unittest.TestCase):
    """Процесс плеера во временном окружении: свой XDG_RUNTIME_DIR, свой XDG_CONFIG_HOME
    (настройки плеера пользователя не читаются), своя сессионная шина D-Bus (Gio.TestDBus:
    настоящие плееры пользователя не ставятся на паузу ни в одном e2e), свой HOME (config.json
    claude-tts там нет — голос по умолчанию), заглушка сервера сообщений (servers в settings.json)
    с открытой сессией self.session и заглушка TTS сервиса (tts_url). start_player ждёт, когда
    плеер подключится к потоку событий сервера."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.runtime = self.tmp / "run"
        self.runtime.mkdir()
        self.config = self.tmp / "config"
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state = self.tmp / "state" / "tts-player"  # XDG_STATE_HOME: сессии, сообщения, курсоры
        self.store = self.tmp / "cache" / "tts-player" / "store"  # XDG_CACHE_HOME: озвучка
        self.lines: queue.Queue[str] = queue.Queue()
        self.log: list[str] = []  # все строки stderr плеера, и прочитанные next_line
        self.proc: subprocess.Popen | None = None
        self.bus = FakeBus()
        self.addCleanup(self.bus.down)  # первым: снимается последним, после процесса плеера
        self.tts = FakeTtsService()
        self.addCleanup(self.tts.stop)
        self.server = FakeMessageServer()
        self.addCleanup(self.server.stop)
        self.session = uuid.uuid4().hex
        self.server.open(self.session)
        self.write_settings()
        self.extra_env: dict[str, str] = {}  # поверх окружения процесса плеера

    def env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k != "XDG_RUNTIME_DIR"}
        env["XDG_RUNTIME_DIR"] = str(self.runtime)
        env["XDG_STATE_HOME"] = str(self.state.parent)
        env["XDG_CACHE_HOME"] = str(self.store.parent.parent)
        env["XDG_CONFIG_HOME"] = str(self.config)
        env["HOME"] = str(self.home)
        env["DBUS_SESSION_BUS_ADDRESS"] = self.bus.address
        env.update(self.extra_env)
        return env

    def other_player(self, status: str) -> FakePlayer:
        """Поддельный MPRIS-плеер на шине процесса плеера; отвечает из своего потока с циклом
        GLib, пока тест ждёт строки stderr."""
        context = GLib.MainContext.new()
        loop = GLib.MainLoop.new(context, False)
        players: list[FakePlayer] = []
        ready = threading.Event()

        def serve() -> None:
            context.push_thread_default()
            players.append(FakePlayer(self.bus, "video", status))
            ready.set()
            loop.run()
            context.pop_thread_default()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        ready.wait(WAIT)
        self.addCleanup(thread.join, WAIT)
        self.addCleanup(lambda: context.invoke_full(GLib.PRIORITY_DEFAULT, loop.quit))
        return players[0]

    def wait_status(self, player: FakePlayer, status: str) -> None:
        """Ждёт статус поддельного плеера; таймаут — провал теста."""
        deadline = time.monotonic() + WAIT
        while player.status != status:
            self.assertLess(time.monotonic(), deadline, f"плеер не {status}: {player.calls}")
            time.sleep(0.05)

    @staticmethod
    def command(*args: str) -> list[str]:
        """Процесс плеера без окна и трея: e2e не открывают ничего на экране пользователя."""
        return [sys.executable, "-m", "tts_player", "--no-gui", *args]

    def write_settings(self, path: Path | None = None, **prefs) -> None:
        """settings.json плеера: адреса заглушек сервера сообщений и TTS сервиса и prefs."""
        path = self.config / "tts-player" / "settings.json" if path is None else path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"servers": [self.server.url], "tts_url": self.tts.url, **prefs}))

    def start_player(self, sink: str = "fakesink", *extra: str) -> None:
        streams = self.server.streams
        self.proc = subprocess.Popen(
            self.command("--audio-sink", sink, *extra),
            cwd=ROOT, env=self.env(), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(self.terminate)
        threading.Thread(target=self.pump, args=(self.proc,), daemon=True).start()
        self.server.wait_streams(streams + 1)

    def start_listening(self, sink: str = "fakesink") -> None:
        """Первый запуск: сессия self.session пришла с сервера и открылась сама (⏩), её новая
        страница получена (пустая) — новые сообщения придут событиями."""
        self.start_player(sink)
        self.next_line(f"session add {self.session} ")
        self.next_line(f"listed {self.session} 0 of 0 ")

    def restart(self) -> None:
        """SIGTERM, выход 0 и новый запуск в том же окружении."""
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(0, self.proc.wait(timeout=WAIT))
        self.lines = queue.Queue()
        self.start_player()

    def terminate(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()

    def pump(self, proc: subprocess.Popen) -> None:
        for line in proc.stderr:
            self.log.append(line.rstrip("\n"))
            self.lines.put(line.rstrip("\n"))
        proc.stderr.close()

    def say(self, text: str, session: str | None = None) -> int:
        """Сообщение сервера; плеер получил его (строка «message»). Его номер."""
        session = self.session if session is None else session
        number = self.server.say(session, text)
        self.next_line(f"message {session} {number} ")
        return number

    def synthesis_tasks(self, session: str | None = None) -> list[str]:
        """id задач синтеза из журнала плеера по порядку (сессии session; None — любой)."""
        found = (SYNTHESIS_LINE.match(line) for line in list(self.log))
        return [m["task"] for m in found if m and session in (None, m["session"])]

    def next_line(self, prefix: str) -> str:
        """Ближайшая строка с префиксом; чужие строки пропускаются; таймаут — провал теста."""
        while True:
            try:
                line = self.lines.get(timeout=WAIT)
            except queue.Empty:
                self.fail(f"нет строки '{prefix}…' за {WAIT} с\nжурнал плеера:\n" + "\n".join(self.log[-40:]))
            if line.startswith(prefix):
                return line

    def wait_lock(self) -> None:
        """Плеер взял замок."""
        lock = self.runtime / "tts-player" / "player.lock"
        deadline = time.monotonic() + WAIT
        while not (lock.exists() and lock.read_text().strip()):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def played(self, count: int) -> list[str]:
        return [self.next_line("playing ").removeprefix("playing ") for _ in range(count)]

    def assert_quiet(self, seconds: float = QUIET) -> None:
        """За seconds ни одной строки протокола (PROTOCOL); диагностика INFO/WARNING не в счёт."""
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            try:
                line = self.lines.get(timeout=left)
            except queue.Empty:
                return
            if line.startswith(PROTOCOL):
                self.fail(f"неожиданная строка: {line}\nжурнал плеера:\n" + "\n".join(self.log[-40:]))

    def sessions_file(self) -> dict:
        return json.loads((self.state / "sessions.json").read_text())

    def saved_messages(self) -> list[tuple[str, int, bool]]:
        """(сессия, номер, deferred) сообщений messages.json по порядку."""
        saved = json.loads((self.state / "messages.json").read_text())
        return [(m["session_id"], m["number"], m["deferred"]) for m in saved["messages"]]


class PlayerE2ETest(PlayerProcessCase):
    def test_messages_play_in_order_by_sentence_with_text_fetched_by_number(self) -> None:
        """Новое сообщение открытой сессии: текст — GET сообщения по номеру, синтез — по одному
        предложению голосом настроек, звучит само; следующее — после него."""
        self.start_listening()
        first = self.say("Привет. Пока.")
        second = self.say("Ещё.")
        names = self.played(3)
        # задачи синтеза идут в TTS сервис по порядку строк журнала: id задачи → текст предложения
        texts = dict(zip(self.synthesis_tasks(self.session), [r["text"] for r in self.tts.requests]))
        self.assertEqual(["Привет.", "Пока.", "Ещё."],
                         [texts[name.split("_")[1]] for name in names])
        self.assertEqual({"voice": "supertonic-3", "speaker": 3, "speed": 1.7, "lang": "ru"},
                         {k: v for k, v in self.tts.requests[0].items() if k != "text"})
        for number in (first, second):
            self.assertIn(f"/sessions/{self.session}/messages/{number}", self.server.paths)
        self.next_line(f"ended {self.session} ")

    def test_broken_wav_reports_error_and_next_still_plays(self) -> None:
        self.start_listening()
        self.say(BROKEN)
        error = self.next_line("error ")
        self.assertIn("_s0.wav: ", error)
        self.say("Дальше.")
        self.assertTrue(self.next_line("playing ").endswith("_s0.wav"))

    def test_heard_message_does_not_come_back_after_reboot(self) -> None:
        """Дослушанное убрано из кэша и помнится номером в постоянной папке: после перезагрузки (новый
        XDG_RUNTIME_DIR) страница сервера при открытии сессии возвращает его прослушанным: в списке, но не
        играет; курсоры — там же."""
        self.start_listening()
        self.say("Раз.")
        self.next_line(f"ended {self.session} ")
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(0, self.proc.wait(timeout=WAIT))
        self.assertTrue((self.state / "cursors.json").exists())
        self.runtime = self.tmp / "run-after-reboot"
        self.runtime.mkdir()
        self.lines = queue.Queue()
        self.start_player()
        self.assertEqual(f"listed {self.session} 1 of 1 {self.server.url}", self.next_line("listed "))
        self.assert_quiet()
        self.assertEqual(1, self.server.paths.count("/sessions"))  # курсор пережил перезагрузку

    def test_sigterm_keeps_unheard_and_restart_restores_them_waiting(self) -> None:
        """Выход сохраняет недослушанное в messages.json, его файлы остаются в store/; следующий
        запуск его восстанавливает (файлы не удалены как ничьи), но сам ничего не играет."""
        self.tts.seconds = 3.0
        self.start_listening()
        first = self.say("Долго.")
        self.played(1)
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(0, self.proc.wait(timeout=WAIT))
        kept = sorted(p.name for p in self.store.iterdir())
        self.assertEqual(1, len(kept))
        self.assertEqual([(self.session, first, False)], self.saved_messages())
        self.lines = queue.Queue()
        self.start_player()
        self.wait_lock()
        self.assert_quiet()
        self.assertEqual([(self.session, first, False)], self.saved_messages())  # файл остаётся до записи
        self.assertEqual(kept, sorted(p.name for p in self.store.iterdir()))

    def test_sentence_in_synthesis_at_exit_is_sent_again_after_restart_and_plays(self) -> None:
        """Синтез прошлого запуска (очередь в процессе плеера) не договорил предложение: новый
        запуск отдаёт его снова новой задачей, и её предложение играет."""
        self.tts.answering = False
        self.start_listening()
        self.say("Раз.")
        before = self.synthesis_tasks(self.session)
        self.next_line(f"piece {self.session} 1/1 ")
        self.tts.answering = True
        self.restart()
        line = SYNTHESIS_LINE.match(self.next_line(f"piece {self.session} 1/1 "))
        self.assertNotIn(line["task"], before)
        self.assertTrue(self.next_line("playing ").endswith(
            f"_{line['task']}_tts_queue_{self.session}_{line['task']}_s0.wav"))

    def test_output_error_keeps_sentence_and_reports_once(self) -> None:
        self.start_listening("filesink")  # filesink без location не открывается — звука нет
        self.say("Раз.")
        self.assertTrue(self.next_line("playing ").endswith("_s0.wav"))
        error = self.next_line("error ")
        self.assertIn("_s0.wav: ", error)
        self.say("Два.")
        self.assert_quiet(4.5)  # два повтора по 2 с — ни новой строки error, ни перехода дальше
        self.assertIsNone(self.proc.poll())
        self.assertEqual(2, len(list(self.store.iterdir())))

    def test_without_runtime_dir_exits_1_with_message(self) -> None:
        env = {k: v for k, v in self.env().items() if k != "XDG_RUNTIME_DIR"}
        result = subprocess.run(
            self.command("--audio-sink", "fakesink"),
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=WAIT)
        self.assertEqual(1, result.returncode)
        self.assertIn("XDG_RUNTIME_DIR", result.stderr)

    def test_gui_without_display_exits_1_with_message(self) -> None:
        """Без --no-gui и без графической сессии: окно открыть негде — выход 1."""
        env = {k: v for k, v in self.env().items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
        result = subprocess.run(
            [sys.executable, "-m", "tts_player", "--audio-sink", "fakesink"],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=WAIT)
        self.assertEqual(1, result.returncode)
        self.assertIn("графическ", result.stderr)
        self.assertFalse(self.store.exists())

    def assert_tail_1(self) -> None:
        """Хвост 1 из файла: у закрытой папки (⏩ отжата) второй ответ вытесняет первый (по
        умолчанию хвост 5 — оба остались бы)."""
        self.next_line(f"session add {self.session} ")
        first = self.server.say(self.session, "Раз.")
        self.next_line(f"message {self.session} {first} {self.server.url} deferred")
        second = self.server.say(self.session, "Два.")
        self.next_line(f"message {self.session} {second} {self.server.url} deferred")
        self.next_line(f"сообщение {self.session}/")

    def test_settings_file_option_is_read(self) -> None:
        settings = self.tmp / "prefs" / "settings.json"
        self.write_settings(settings, tail=1, autoplay=False)
        self.start_player("fakesink", "--settings-file", str(settings))
        self.assert_tail_1()

    def test_settings_default_to_xdg_config_home(self) -> None:
        """Без --settings-file файл берётся из XDG_CONFIG_HOME подпроцесса."""
        self.write_settings(tail=1, autoplay=False)
        self.start_player()
        self.assert_tail_1()

    def test_one_sentence_answer_ends_by_count_and_other_player_resumes(self) -> None:
        """Играющий другой плеер встаёт на паузу в начале речи, первое слово — после gap_ms
        тишины; ответ из одного предложения (по счётчику) кончается сразу после него — без
        следующей задачи плеер уходит в idle, и через те же gap_ms другой плеер снова играет."""
        other = self.other_player("Playing")
        self.start_listening()
        self.say("Привет")
        self.wait_status(other, "Paused")
        paused_at = time.monotonic()
        self.played(1)
        self.assertGreaterEqual(time.monotonic() - paused_at, 2.5)
        self.next_line("ended ")
        ended_at = time.monotonic()
        self.wait_status(other, "Playing")
        self.assertGreaterEqual(time.monotonic() - ended_at, 2.5)
        self.assertEqual(["Pause", "Play"], other.calls)

    def test_sigterm_exits_0(self) -> None:
        self.start_listening()
        self.say("Раз.")
        self.played(1)
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(0, self.proc.wait(timeout=WAIT))

    def test_sighup_exits_0_and_resumes_other_player_at_once(self) -> None:
        other = self.other_player("Playing")
        self.tts.seconds = 3.0
        self.start_listening()
        self.say("Долго.")
        self.wait_status(other, "Paused")
        self.proc.send_signal(signal.SIGHUP)
        self.assertEqual(0, self.proc.wait(timeout=WAIT))
        self.wait_status(other, "Playing")
        self.assertEqual(["Pause", "Play"], other.calls)


BIN = ROOT / "bin" / "tts-player"


class SingleInstanceTest(PlayerProcessCase):
    def run_bin(self, *args: str, cwd: Path = ROOT) -> subprocess.CompletedProcess:
        return subprocess.run([str(BIN), *args], cwd=cwd, env=self.env(),
                              capture_output=True, text=True, timeout=WAIT)

    def test_second_start_exits_0_with_pid_and_keeps_store(self) -> None:
        self.tts.seconds = 3.0
        self.start_listening()
        self.say("Долго.")
        self.played(1)
        kept = sorted(p.name for p in self.store.iterdir())
        self.assertTrue(kept)
        result = subprocess.run(
            self.command("--audio-sink", "fakesink"),
            cwd=ROOT, env=self.env(), capture_output=True, text=True, timeout=WAIT)
        self.assertEqual(0, result.returncode)
        self.assertIn(f"tts-player уже запущен (PID {self.proc.pid})", result.stderr)
        self.assertEqual(kept, sorted(p.name for p in self.store.iterdir()))

    def test_lock_is_free_after_exit_and_new_start_passes(self) -> None:
        self.tts.seconds = 3.0
        self.start_listening()
        self.say("Долго.")
        self.played(1)
        self.tts.seconds = SECONDS
        self.restart()
        self.say("Новое.")
        # недоигранное сохранено при выходе, но само не играет: только новый ответ
        task = SYNTHESIS_LINE.match(self.next_line(f"piece {self.session} "))["task"]
        self.assertTrue(self.played(1)[0].endswith(f"_{task}_s0.wav"))

    def test_session_events_change_sessions_json(self) -> None:
        """session.opened — сессия в списке (имя — папка cwd), активную не перебивает;
        session.selected — она активна; session.closed — убрана у себя."""
        self.start_listening()
        self.server.open("u1", "/p/TTSReader")
        self.next_line(f"session add u1 {self.server.url}")
        url = self.server.url
        self.assertEqual({"active": {"server": url, "id": self.session},
                          "sessions": [{"server": url, "id": self.session, "project": "proj"},
                                       {"server": url, "id": "u1", "project": "TTSReader"}]},
                         self.sessions_file())
        self.server.select("u1")
        self.next_line(f"session select u1 {url}")
        self.assertEqual({"server": url, "id": "u1"}, self.sessions_file()["active"])
        self.server.close("u1")
        self.next_line(f"session closed u1 {url}")
        self.assertEqual({"active": None,
                          "sessions": [{"server": url, "id": self.session, "project": "proj"}]},
                         self.sessions_file())

    def test_session_survives_player_restart_without_asking_server_again(self) -> None:
        self.start_listening()
        self.server.open("u1", "/p/TTSReader")
        self.next_line("session add u1 ")
        self.restart()
        self.wait_lock()
        self.assertEqual(1, self.server.paths.count("/sessions"))  # курсор есть — только поток
        self.assertIn("u1", [s["id"] for s in self.sessions_file()["sessions"]])

    def test_session_closed_deletes_its_message_files(self) -> None:
        self.tts.seconds = 3.0
        self.start_listening()
        self.say("Долго.")
        self.played(1)
        self.assertTrue(any(f"_{self.session}_" in p.name for p in self.store.iterdir()))
        self.server.close(self.session)
        self.next_line(f"session closed {self.session} ")
        deadline = time.monotonic() + WAIT
        while any(f"_{self.session}_" in p.name for p in self.store.iterdir()):
            self.assertLess(time.monotonic(), deadline, "файлы сессии остались в store/")
            time.sleep(0.05)
        self.assertEqual({"active": None, "sessions": []}, self.sessions_file())

    def test_message_of_closed_folder_is_deferred_and_restart_does_not_send_it(self) -> None:
        self.start_listening()
        self.server.open("sessb")
        self.next_line("session add sessb ")
        number = self.server.say("sessb", "Потом.")
        self.next_line(f"message sessb {number} {self.server.url} deferred")
        self.assert_quiet()
        self.assertEqual([], self.tts.requests)
        self.restart()
        self.wait_lock()
        self.assert_quiet()  # при старте сам ничего не играет: ни открытая, ни sessb
        self.assertEqual([], self.tts.requests)
        self.proc.send_signal(signal.SIGTERM)  # отложенное sessb восстановлено — снова в снимке
        self.assertEqual(0, self.proc.wait(timeout=WAIT))
        self.assertEqual([("sessb", number, True)], self.saved_messages())

    def test_bin_works_from_other_cwd_and_through_symlink(self) -> None:
        link = self.tmp / "tts-player-link"
        link.symlink_to(BIN)
        result = subprocess.run([str(link), "--tray", "--show"], cwd=self.tmp, env=self.env(),
                                capture_output=True, text=True, timeout=WAIT)
        self.assertEqual(2, result.returncode)  # разобраны аргументы самого плеера
        self.assertIn("--tray не сочетается", result.stderr)

    def test_stop_and_play_are_not_commands(self) -> None:
        for word in ("stop", "play"):
            result = self.run_bin(word)
            self.assertEqual(2, result.returncode, word)
            self.assertIn("unrecognized arguments", result.stderr)
        self.assertFalse((self.runtime / "tts-player" / "player.lock").exists())

    def test_tray_conflicts(self) -> None:
        for extra in ("--show", "--no-gui"):
            result = subprocess.run(
                [sys.executable, "-m", "tts_player", "--tray", extra],
                cwd=ROOT, env=self.env(), capture_output=True, text=True, timeout=WAIT)
            self.assertEqual(2, result.returncode, extra)


if __name__ == "__main__":
    unittest.main()
