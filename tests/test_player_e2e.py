"""Приёмка плеера через стык: tts-player sink -> inbox -> процесс tts_player -> строки stderr."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import json
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
import wave
from pathlib import Path

from gi.repository import GLib

from tests.mpris_fake import FakeBus, FakePlayer

ROOT = Path(__file__).resolve().parent.parent
SINK = (str(ROOT / "bin" / "tts-player"), "sink")
WAIT = 10.0
QUIET = 1.0
SETTLE_S = 3.0  # задача демона после забранной задачи хука: ответ или сбой счётчика
RATE = 8000
SECONDS = 0.25
PROTOCOL = ("playing ", "error ")


def make_wav(path: Path, seconds: float = SECONDS) -> Path:
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(RATE)
        f.writeframes(b"\x00\x00" * int(RATE * seconds))
    return path


class PlayerProcessCase(unittest.TestCase):
    """Процесс плеера во временном окружении: свой XDG_RUNTIME_DIR, свой XDG_CONFIG_HOME
    (настройки плеера пользователя не читаются), своя сессионная шина D-Bus (Gio.TestDBus:
    настоящие плееры пользователя не ставятся на паузу ни в одном e2e), свой HOME
    (задачи демону плеер пишет во временную .claude-tts/queue, config.json там нет — кэш
    считается актуальным).

    drop() кладёт предложение, как демон: первое предложение нового token — сначала задача
    хука в hook-queue (hook_task), id задачи демона — из файла, который плеер записал в
    .claude-tts/queue; task() делает его текущим, и sink() передаёт его приёмнику в
    CLAUDE_TTS_MESSAGE_ID, как демон; без task() id "unknown". Сессию задачи hook_task до первой
    её задачи регистрирует запросом add в control/ (register), как `tts-player-hook start`:
    задачи сессии не из списка плеер удаляет. Первая зарегистрированная сессия активна — в
    демон уходят только её задачи, поэтому тесты с задачами в демон держат одну сессию."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.runtime = self.tmp / "run"
        self.runtime.mkdir()
        self.config = self.tmp / "config"
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.inbox = self.runtime / "tts-player" / "inbox"
        self.store = self.runtime / "tts-player" / "store"
        self.wavs = self.tmp / "wavs"
        self.wavs.mkdir()
        self.lines: queue.Queue[str] = queue.Queue()
        self.proc: subprocess.Popen | None = None
        self.bus = FakeBus()
        self.addCleanup(self.bus.down)  # первым: снимается последним, после процесса плеера
        self.daemon_queue = self.home / ".claude-tts" / "queue"
        self.daemon_queue.mkdir(parents=True)
        self.hook_queue = self.runtime / "tts-player" / "hook-queue"
        self.task_ids: dict[str, str] = {}  # token предложений → id задачи демона
        # открытая сессия прошлого запуска (sessions.json, контракт (15)): без окна сессию больше
        # нечем открыть, а задачи закрытой в демон не уходят
        self.session = uuid.uuid4().hex
        self.write_sessions(self.session, [self.session])
        self.registered: set[str] = {self.session}  # сессии, для которых положен запрос add
        self.hook_id = ""  # id последней задачи хука из hook_task()
        self.extra_env: dict[str, str] = {}  # поверх окружения процесса плеера
        self.current_task: str | None = None  # id сообщения, которое «играет демон» (task())

    def env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k != "XDG_RUNTIME_DIR"}
        env["XDG_RUNTIME_DIR"] = str(self.runtime)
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

    def start_player(self, sink: str = "fakesink", *extra: str) -> None:
        self.proc = subprocess.Popen(
            self.command("--audio-sink", sink, *extra),
            cwd=ROOT, env=self.env(), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(self.terminate)
        threading.Thread(target=self.pump, args=(self.proc,), daemon=True).start()

    def terminate(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()

    def pump(self, proc: subprocess.Popen) -> None:
        for line in proc.stderr:
            self.lines.put(line.rstrip("\n"))
        proc.stderr.close()

    def sentence(self, session: str, token: str, index: int, valid: bool = True,
                 seconds: float = SECONDS) -> Path:
        path = self.wavs / f"tts_queue_{session}_{token}_s{index}.wav"
        if valid:
            make_wav(path, seconds)
        else:
            path.write_bytes(b"not a wav at all")
        return path

    def task(self, task_id: str) -> None:
        """Текущая задача демона: её id демон передаёт приёмнику в CLAUDE_TTS_MESSAGE_ID."""
        self.current_task = task_id

    def sink(self, wav: Path) -> None:
        """Предложение через приёмник, как его зовёт демон (player_command)."""
        env = self.env()
        if self.current_task is not None:
            env["CLAUDE_TTS_MESSAGE_ID"] = self.current_task
        subprocess.run([*SINK, str(wav)], env=env, check=True)

    def write_sessions(self, active: str | None, ids: list[str]) -> None:
        path = self.runtime / "tts-player" / "sessions.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"active": active,
                                    "sessions": [{"id": i, "project": "proj"} for i in ids]}))

    def register(self, session: str) -> None:
        """Запрос `session add` в control/, как его пишет CLI (.tmp, затем rename): плеер
        забирает его до задачи хука, запущен он или ещё нет."""
        control = self.runtime / "tts-player" / "control"
        control.mkdir(parents=True, exist_ok=True)
        name = f"{time.time_ns()}"
        tmp = control / f"{name}.tmp"
        tmp.write_text(json.dumps({"op": "add", "session": session, "cwd": "/w/proj"}))
        tmp.rename(control / f"{name}.json")
        self.registered.add(session)

    def hook_task(self, session: str, text: str) -> dict:
        """Задача хука в hook-queue (как claude-tts: .tmp, затем rename); возвращает задачу,
        которую плеер записал в очередь демона. Сессия не зарегистрирована — сначала register.
        Каталога ещё нет (плеер стартует) — задача пишется заново."""
        if session not in self.registered:
            self.register(session)
        hook_id = self.hook_id = uuid.uuid4().hex[:16]
        task = {"id": hook_id, "timestamp": time.time(), "session_id": session,
                "project": "/w/proj", "text": text, "persona": "p", "speed": 1.0}
        target = self.hook_queue / f"{hook_id}.json"
        deadline = time.monotonic() + WAIT
        while True:
            self.assertLess(time.monotonic(), deadline, "задача не дошла до очереди демона")
            before = set(self.daemon_queue.glob("*.json"))
            try:
                tmp = self.hook_queue / f"{hook_id}.tmp"
                tmp.write_text(json.dumps(task))
                tmp.rename(target)
            except FileNotFoundError:  # каталога ещё нет или его почистили
                time.sleep(0.02)
                continue
            while target.exists():  # плеер забрал задачу хука
                self.assertLess(time.monotonic(), deadline, "задача хука не забрана")
                time.sleep(0.02)
            # задача демона — сразу или с ответом счётчика (первое предложение), а без
            # счётчика — с его сбоем: асинхронно, после того как задача хука забрана
            settle = time.monotonic() + SETTLE_S
            while not (new := set(self.daemon_queue.glob("*.json")) - before):
                if time.monotonic() > settle:
                    break
                time.sleep(0.02)
            if new:
                [path] = new
                return json.loads(path.read_text())

    def drop(self, path: Path, key: str | None = None) -> None:
        """Предложение через приёмник с id задачи демона его сообщения; key — token
        сообщения (по умолчанию из имени WAV), новый — сначала задача хука."""
        session, token = path.name.removeprefix("tts_queue_").rsplit("_", 2)[:2]
        key = token if key is None else key
        if key not in self.task_ids:
            self.task_ids[key] = self.hook_task(session, f"text {key}")["id"]
        self.task(self.task_ids[key])
        self.sink(path)

    def put_hook_task(self, session: str) -> str:
        """Задача хука в hook-queue без ожидания задачи демона (отложенную и удалённую она не
        рождает); возвращает id задачи хука."""
        hook_id = uuid.uuid4().hex[:16]
        task = {"id": hook_id, "timestamp": time.time(), "session_id": session,
                "project": "/w/proj", "text": f"text {hook_id}", "persona": "p", "speed": 1.0}
        deadline = time.monotonic() + WAIT
        while not self.hook_queue.is_dir():
            self.assertLess(time.monotonic(), deadline, "нет очереди hook-queue")
            time.sleep(0.02)
        tmp = self.hook_queue / f"{hook_id}.tmp"
        tmp.write_text(json.dumps(task))
        tmp.rename(self.hook_queue / f"{hook_id}.json")
        return hook_id

    def next_line(self, prefix: str) -> str:
        """Ближайшая строка с префиксом; чужие строки пропускаются; таймаут — провал теста."""
        while True:
            try:
                line = self.lines.get(timeout=WAIT)
            except queue.Empty:
                self.fail(f"нет строки '{prefix}…' за {WAIT} с")
            if line.startswith(prefix):
                return line

    def wait_lock(self) -> None:
        """Плеер взял замок: старт прошёл, восстановление и inbox/ разобраны."""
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
                self.fail(f"неожиданная строка: {line}")


class PlayerE2ETest(PlayerProcessCase):
    def test_messages_play_in_order(self) -> None:
        session = self.session
        self.start_player()
        paths = [self.sentence(session, "aaaaaa", 0), self.sentence(session, "aaaaaa", 1),
                 self.sentence(session, "bbbbbb", 0)]
        for path in paths:
            self.drop(path)
        names = self.played(3)
        self.assertEqual(
            [f"_tts_queue_{session}_aaaaaa_s0.wav", f"_tts_queue_{session}_aaaaaa_s1.wav",
             f"_tts_queue_{session}_bbbbbb_s0.wav"],
            [n[n.index("_tts_queue"):] for n in names])

    def test_two_passes_of_one_task_play_as_one_message(self) -> None:
        """Приёмник с id задачи X кладёт два прохода синтеза, как у демона:
        проход 1 (aaaaaa) оборван паузой на s1, проход 2 (bbbbbb) начинает с того же s1.
        Плеер играет одним сообщением по recv_ns, s1 — один раз: поздний проход заменяет ещё
        не звучавшее (какое из двух успело начать звучать, решает время прихода файлов);
        конец сообщения — предложение следующей задачи."""
        session = self.session
        sentences = [self.sentence(session, "aaaaaa", 0, seconds=0.5),
                     self.sentence(session, "aaaaaa", 1, seconds=0.5),
                     self.sentence(session, "bbbbbb", 1, seconds=0.5),
                     self.sentence(session, "bbbbbb", 2, seconds=0.5)]
        self.start_player()
        for path in sentences:
            self.drop(path, key="aaaaaa")
        task_id = self.task_ids["aaaaaa"]
        follower = self.sentence(session, "cccccc", 0)
        self.drop(follower)
        played = [self.next_line("playing ")]
        while not played[-1].endswith(follower.name):
            played.append(self.next_line("playing "))
        names = [line[line.index("_"):] for line in played]
        self.assertEqual(4, len(names), names)
        self.assertEqual(f"_{task_id}_{sentences[0].name}", names[0])
        self.assertIn(names[1], (f"_{task_id}_{sentences[1].name}",
                                 f"_{task_id}_{sentences[2].name}"))
        self.assertEqual(f"_{task_id}_{sentences[3].name}", names[2])
        self.assert_quiet()

    def test_late_sentence_of_finished_message_is_not_played(self) -> None:
        session = self.session
        self.start_player()
        self.drop(self.sentence(session, "aaaaaa", 0))
        self.played(1)
        self.drop(self.sentence(session, "bbbbbb", 0))
        self.assertTrue(self.next_line("playing ").endswith("bbbbbb_s0.wav"))
        self.drop(self.sentence(session, "aaaaaa", 2))
        self.assert_quiet()
        self.assertIsNone(self.proc.poll())
        self.assertEqual([], [p.name for p in self.inbox.iterdir()])
        self.drop(self.sentence(session, "cccccc", 0))
        self.assertTrue(self.next_line("playing ").endswith("cccccc_s0.wav"))

    def test_backlog_of_previous_run_is_deleted(self) -> None:
        """Файлы в inbox/ до старта несут id задач прошлого запуска — чужие (контракт (13))."""
        session = self.session
        self.task("0123456789abcdef")
        self.sink(self.sentence(session, "aaaaaa", 0))
        self.start_player()
        self.assertIn("0123456789abcdef", self.next_line("чужое предложение "))
        self.assert_quiet()
        self.assertEqual(([], []), (list(self.inbox.iterdir()), list(self.store.iterdir())))

    def test_unknown_task_sentence_is_deleted(self) -> None:
        session = self.session
        self.start_player()
        self.hook_task(session, "text")
        self.sink(self.sentence(session, "aaaaaa", 0))
        self.assertIn("_unknown_", self.next_line("чужое предложение "))
        self.assert_quiet()
        self.assertEqual([], list(self.store.iterdir()))

    def test_broken_wav_reports_error_and_next_still_plays(self) -> None:
        session = self.session
        self.start_player()
        self.drop(self.sentence(session, "aaaaaa", 0, valid=False))
        error = self.next_line("error ")
        self.assertTrue(error.startswith("error ") and "aaaaaa_s0.wav: " in error, error)
        self.drop(self.sentence(session, "bbbbbb", 0))
        self.assertTrue(self.next_line("playing ").endswith("bbbbbb_s0.wav"))

    def test_sigterm_keeps_unheard_and_restart_restores_them_waiting(self) -> None:
        """Выход сохраняет сообщения в messages.json, их файлы остаются в store/; следующий
        запуск их восстанавливает (файлы не удалены как ничьи), но сам ничего не играет."""
        session = self.session
        self.start_player()
        self.drop(self.sentence(session, "aaaaaa", 0, seconds=3.0))
        self.drop(self.sentence(session, "aaaaaa", 1))
        self.drop(self.sentence(session, "bbbbbb", 0))
        self.assertTrue(self.played(1)[0].endswith("aaaaaa_s0.wav"))
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(0, self.proc.wait(timeout=WAIT))
        self.assertEqual([], list(self.inbox.iterdir()))
        kept = sorted(p.name for p in self.store.iterdir())
        self.assertEqual(3, len(kept))
        self.assertTrue((self.runtime / "tts-player" / "messages.json").exists())
        self.start_player()
        self.wait_lock()
        self.assert_quiet()
        self.assertFalse((self.runtime / "tts-player" / "messages.json").exists())
        self.assertEqual(kept, sorted(p.name for p in self.store.iterdir()))

    def test_sentence_of_task_queued_before_exit_plays_after_restart(self) -> None:
        session = self.session
        self.start_player()
        self.task_ids["aaaaaa"] = self.hook_task(session, "text aaaaaa")["id"]
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(0, self.proc.wait(timeout=WAIT))
        self.start_player()
        self.drop(self.sentence(session, "aaaaaa", 0))
        self.assertTrue(self.next_line("playing ").endswith(
            f"_{self.task_ids['aaaaaa']}_tts_queue_{session}_aaaaaa_s0.wav"))

    def test_output_error_keeps_sentence_and_reports_once(self) -> None:
        session = self.session
        self.start_player(sink="filesink")  # filesink без location не открывается — звука нет
        self.drop(self.sentence(session, "aaaaaa", 0))
        self.drop(self.sentence(session, "bbbbbb", 0))
        self.assertTrue(self.next_line("playing ").endswith("aaaaaa_s0.wav"))
        error = self.next_line("error ")
        self.assertIn("aaaaaa_s0.wav: ", error)
        self.assert_quiet(4.5)  # два повтора по 2 с — ни новой строки error, ни перехода к bbbbbb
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
        self.assertFalse(self.inbox.exists())

    def assert_tail_1(self) -> None:
        """Хвост 1 из файла: у закрытой папки второй ответ вытесняет первый (по умолчанию
        хвост 5 — оба остались бы)."""
        first = self.put_hook_task(self.session)
        self.next_line(f"task {first} {self.session} deferred")
        second = self.put_hook_task(self.session)
        self.next_line(f"task {second} {self.session} deferred")
        self.next_line(f"сообщение {self.session}/")

    def test_settings_file_option_is_read(self) -> None:
        settings = self.tmp / "prefs" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"tail": 1}))
        self.write_sessions(None, [self.session])
        self.start_player("fakesink", "--settings-file", str(settings))
        self.assert_tail_1()

    def test_settings_default_to_xdg_config_home(self) -> None:
        """Без --settings-file файл берётся из XDG_CONFIG_HOME подпроцесса."""
        settings = self.config / "tts-player" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"tail": 1}))
        self.write_sessions(None, [self.session])
        self.start_player()
        self.assert_tail_1()

    def counted(self) -> tuple[str, str]:
        """Счётчик предложений в окружении «claude-tts»: поддельный claude_code_tts под текущим
        интерпретатором делит текст по точкам. Возвращает аргументы плеера для него."""
        fake = self.tmp / "fake" / "claude_code_tts"
        fake.mkdir(parents=True)
        (fake / "__init__.py").write_text("")
        (fake / "bridge.py").write_text(
            "def split_sentences(text):\n"
            "    return [s.strip() for s in text.split('.') if s.strip()]\n")
        self.extra_env["PYTHONPATH"] = str(fake.parent)
        return "--tts-python", sys.executable

    def say(self, task_id: str, index: int) -> None:
        """Предложение index задачи демона task_id через приёмник."""
        self.task(task_id)
        self.sink(self.sentence(self.session, "aaaaaa", index))

    def test_one_sentence_answer_ends_by_count_and_other_player_resumes(self) -> None:
        """Играющий другой плеер встаёт на паузу в начале речи, первое слово — после gap_ms
        тишины; ответ из одного предложения (по счётчику) кончается сразу после него — без
        следующей задачи плеер уходит в idle, и через те же gap_ms другой плеер снова играет."""
        other = self.other_player("Playing")
        self.start_player("fakesink", *self.counted())
        self.say(self.hook_task(self.session, "Привет")["id"], 0)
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
        self.start_player()
        self.drop(self.sentence(self.session, "aaaaaa", 0))
        self.played(1)
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(0, self.proc.wait(timeout=WAIT))

    def test_sighup_exits_0_and_resumes_other_player_at_once(self) -> None:
        other = self.other_player("Playing")
        self.start_player()
        self.drop(self.sentence(self.session, "aaaaaa", 0, seconds=3.0))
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
        self.start_player()
        self.drop(self.sentence(self.session, "aaaaaa", 0, seconds=3.0))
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
        session = self.session
        self.start_player()
        self.drop(self.sentence(session, "aaaaaa", 0, seconds=3.0))
        self.played(1)
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(0, self.proc.wait(timeout=WAIT))
        self.start_player()
        self.drop(self.sentence(session, "bbbbbb", 0))
        # недоигранное aaaaaa сохранено при выходе, но само не играет: только новый ответ
        self.assertTrue(self.played(1)[0].endswith("bbbbbb_s0.wav"))

    def sessions_file(self) -> dict:
        return json.loads((self.runtime / "tts-player" / "sessions.json").read_text())

    def test_session_add_has_remove_cycle_through_player_process(self) -> None:
        self.start_player()
        self.wait_lock()
        added = self.run_bin("session", "add", "u1", "/p/TTSReader")
        self.assertEqual(0, added.returncode)
        self.assertEqual("сессия передана плееру\n", added.stdout)
        self.next_line("session add u1")
        self.assertEqual(0, self.run_bin("session", "has", "u1").returncode)
        self.assertEqual({"active": self.session,
                          "sessions": [{"id": self.session, "project": "proj"},
                                       {"id": "u1", "project": "TTSReader"}]},
                         self.sessions_file())  # новая сессия активную не перебивает
        selected = self.run_bin("session", "select", "u1")
        self.assertEqual("сессия передана плееру на выбор\n", selected.stdout)
        self.next_line("session select u1")
        self.assertEqual("u1", self.sessions_file()["active"])  # ввод текста в ней открывает её
        self.assertEqual("сессия уже активна\n", self.run_bin("session", "select", "u1").stdout)
        again = self.run_bin("session", "add", "u1", "/p/TTSReader")
        self.assertEqual(0, again.returncode)
        self.assertEqual("сессия уже в списке\n", again.stdout)
        removed = self.run_bin("session", "remove", "u1")
        self.assertEqual(0, removed.returncode)
        self.next_line("session remove u1")
        self.assertEqual(1, self.run_bin("session", "has", "u1").returncode)
        self.assertEqual({"active": None,
                          "sessions": [{"id": self.session, "project": "proj"}]},
                         self.sessions_file())

    def test_session_clear_then_new_session_is_active(self) -> None:
        self.start_player()
        self.wait_lock()
        self.assertEqual(0, self.run_bin("session", "clear", self.session, "/p/a").returncode)
        self.next_line(f"session clear {self.session}")
        self.assertIsNone(self.sessions_file()["active"])
        self.assertEqual(0, self.run_bin("session", "add", "c1", "/p/a").returncode)
        self.next_line("session add c1")
        self.assertEqual("c1", self.sessions_file()["active"])

    def test_session_add_without_player_is_executed_at_player_start(self) -> None:
        added = self.run_bin("session", "add", "u2", "/p/X")
        self.assertEqual(0, added.returncode)
        self.assertIn("плеер не запущен", added.stdout)
        self.assertEqual(1, self.run_bin("session", "has", "u2").returncode)
        self.assertEqual(1, len(list((self.runtime / "tts-player" / "control").glob("*.json"))))
        self.start_player()
        self.next_line("session add u2")
        self.assertEqual(0, self.run_bin("session", "has", "u2").returncode)
        self.assertEqual([], list((self.runtime / "tts-player" / "control").glob("*.json")))

    def test_session_survives_player_restart(self) -> None:
        self.start_player()
        self.assertEqual(0, self.run_bin("session", "add", "u1", "/p/TTSReader").returncode)
        self.next_line("session add u1")
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(0, self.proc.wait(timeout=WAIT))
        self.assertEqual(1, self.run_bin("session", "has", "u1").returncode)  # плеера нет
        self.lines = queue.Queue()
        self.start_player()
        deadline = time.monotonic() + WAIT
        while self.run_bin("session", "has", "u1").returncode != 0:
            self.assertLess(time.monotonic(), deadline, "u1 не вернулась после перезапуска")
            time.sleep(0.1)
        self.assertIn("u1", [s["id"] for s in self.sessions_file()["sessions"]])

    def test_bin_works_from_other_cwd_and_through_symlink(self) -> None:
        link = self.tmp / "tts-player-link"
        link.symlink_to(BIN)
        result = subprocess.run([str(link), "session", "has", "u1"], cwd=self.tmp, env=self.env(),
                                capture_output=True, text=True, timeout=WAIT)
        self.assertEqual(1, result.returncode)  # плеера нет: сессии в списке нет
        self.assertEqual("", result.stderr)

    def test_stop_and_play_are_not_commands(self) -> None:
        for word in ("stop", "play"):
            result = self.run_bin(word)
            self.assertEqual(2, result.returncode, word)
            self.assertIn("unrecognized arguments", result.stderr)
        self.assertFalse((self.runtime / "tts-player" / "player.lock").exists())

    def test_hook_task_goes_to_daemon_queue_and_its_files_play(self) -> None:
        """Задача хука в hook-queue → файл в очереди демона с source и новым id; предложения
        с этим id через настоящий приёмник играют."""
        session = self.session
        self.start_player()
        task = self.hook_task(session, "Привет")
        self.assertEqual(("tts-player", "Привет", session, "/w/proj", "p", 1.0),
                         (task["source"], task["text"], task["session_id"], task["project"],
                          task["persona"], task["speed"]))
        self.assertRegex(task["id"], "^[0-9a-f]{16}$")
        self.assertEqual(f"task {self.hook_id} {session} 6 chars", self.next_line("task "))
        self.assertNotEqual(self.hook_id, task["id"])
        self.task(task["id"])
        self.sink(self.sentence(session, "aaaaaa", 0))
        self.assertTrue(self.next_line("playing ").endswith(
            f"_{task['id']}_tts_queue_{session}_aaaaaa_s0.wav"))

    def test_hook_task_is_taken_and_logged(self) -> None:
        self.start_player()
        queue_dir = self.hook_queue
        deadline = time.monotonic() + WAIT
        while not queue_dir.is_dir():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        self.register("sess")
        tmp = queue_dir / "1.tmp"
        tmp.write_text(json.dumps({"id": "abc", "session_id": "sess", "text": "Привет"}))
        tmp.rename(queue_dir / "1.json")
        self.assertEqual("task abc sess 6 chars", self.next_line("task "))
        while (queue_dir / "1.json").exists():  # удаляется после записи задачи демона
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def daemon_tasks(self) -> set[Path]:
        return set(self.daemon_queue.glob("*.json"))

    def test_deferred_task_of_inactive_session_does_not_reach_daemon(self) -> None:
        self.write_sessions(self.session, [self.session, "sessb"])  # sessb закрыта
        self.start_player()
        self.wait_lock()
        self.assertEqual(self.session, self.sessions_file()["active"])
        before = self.daemon_tasks()
        hook_id = self.put_hook_task("sessb")
        self.assertEqual(f"task {hook_id} sessb deferred", self.next_line(f"task {hook_id} sessb d"))
        self.assertEqual(before, self.daemon_tasks())
        task = self.hook_task(self.session, "Привет")
        self.assertEqual(self.session, task["session_id"])
        self.assertEqual(1, len(self.daemon_tasks() - before))

    def test_task_of_session_not_in_list_is_dropped(self) -> None:
        self.write_sessions(self.session, [self.session, "sessa"])  # sessa закрыта
        self.start_player()
        self.wait_lock()
        before = self.daemon_tasks()
        hook_id = self.put_hook_task("ghost")
        self.assertEqual(f"task {hook_id} ghost dropped: not in list",
                         self.next_line(f"task {hook_id} ghost"))
        self.assertEqual(before, self.daemon_tasks())
        self.assertFalse((self.hook_queue / f"{hook_id}.json").exists())

    def test_restart_keeps_messages_per_session_and_deferred_is_not_sent(self) -> None:
        self.write_sessions(self.session, [self.session, "sessb"])  # sessb закрыта
        self.start_player()
        self.wait_lock()
        self.drop(self.sentence(self.session, "aaaaaa", 0, seconds=3.0))
        self.drop(self.sentence(self.session, "aaaaaa", 1))
        self.drop(self.sentence(self.session, "cccccc", 0))
        self.played(1)
        hook_id = self.put_hook_task("sessb")
        self.next_line(f"task {hook_id} sessb deferred")
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(0, self.proc.wait(timeout=WAIT))
        self.assertEqual([(self.session, False), (self.session, False), ("sessb", True)],
                         self.saved_messages())
        sent = self.daemon_tasks()
        self.lines = queue.Queue()
        self.start_player()
        self.wait_lock()
        self.assert_quiet()  # при старте сам ничего не играет: ни открытая, ни sessb
        self.assertEqual(sent, self.daemon_tasks())
        self.proc.send_signal(signal.SIGTERM)  # отложенное sessb восстановлено — снова в снимке
        self.assertEqual(0, self.proc.wait(timeout=WAIT))
        self.assertEqual([(self.session, False), (self.session, False), ("sessb", True)],
                         self.saved_messages())

    def saved_messages(self) -> list[tuple[str, bool]]:
        """(сессия, deferred) сообщений messages.json по порядку."""
        saved = json.loads((self.runtime / "tts-player" / "messages.json").read_text())
        return [(m["session_id"], m["deferred"]) for m in saved["messages"]]

    def test_session_remove_deletes_its_message_files(self) -> None:
        self.write_sessions(self.session, [self.session, "sessa"])  # sessa закрыта
        self.start_player()
        self.wait_lock()
        self.drop(self.sentence(self.session, "bbbbbb", 0, seconds=3.0))
        self.drop(self.sentence(self.session, "bbbbbb", 1))
        self.played(1)
        self.assertTrue(any(f"_{self.session}_" in p.name for p in self.store.iterdir()))
        self.assertEqual(0, self.run_bin("session", "remove", self.session).returncode)
        self.next_line(f"session remove {self.session}")
        deadline = time.monotonic() + WAIT
        while any(f"_{self.session}_" in p.name for p in self.store.iterdir()):
            self.assertLess(time.monotonic(), deadline, "файлы сессии остались в store/")
            time.sleep(0.05)
        self.assertEqual({"active": None, "sessions": [{"id": "sessa", "project": "proj"}]},
                         self.sessions_file())  # убранная открытая — открытой не остаётся

    def test_tray_conflicts(self) -> None:
        for extra in ("--show", "--no-gui"):
            result = subprocess.run(
                [sys.executable, "-m", "tts_player", "--tray", extra],
                cwd=ROOT, env=self.env(), capture_output=True, text=True, timeout=WAIT)
            self.assertEqual(2, result.returncode, extra)


if __name__ == "__main__":
    unittest.main()
