"""Тесты Player: задачи хука в демон и переозвучка (заглушки DaemonQueue и DaemonSettings),
воспроизведение по курсору, кнопки, снимок состояния, выход процесса, повтор при отказе вывода
звука, пауза других плееров на время речи (заглушка MprisPause; сквозной — с настоящим на
Gio.TestDBus), молчание за воротами диктовки (настоящий DictationGate)."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import json
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path
from typing import Callable
from unittest import mock

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from tts_player.daemon_settings import ActiveVoice  # noqa: E402
from tts_player.dictation_gate import DictationGate  # noqa: E402
from tts_player.inbox import NAME_PATTERN  # noqa: E402
from tts_player.model import HookTask, Message, Sentence  # noqa: E402
from tts_player.settings_error import SettingsError  # noqa: E402
from tts_player.mpris_pause import MprisPause  # noqa: E402
from tts_player.player import Player, PlayerState  # noqa: E402
from tts_player.player_settings import Prefs  # noqa: E402
from tts_player.sentence_counter import SentenceCounter  # noqa: E402
from tts_player.sessions import Session, Sessions  # noqa: E402
from tests.mpris_fake import FakeBus, FakePlayer  # noqa: E402

# <recv_ns>_<id задачи демона>_<имя WAV демона>; id задачи = token
A0 = "1000000000000000001_aa_tts_queue_S_aa_s0.wav"
A1 = "1000000000000000002_aa_tts_queue_S_aa_s1.wav"
B0 = "1000000000000000003_bb_tts_queue_S_bb_s0.wav"
C0 = "1000000000000000005_cc_tts_queue_S_cc_s0.wav"
RATE = 1000
SECONDS = 0.5
# колбэки таймеров паузы других плееров: тишина до речи и после неё
GAP = "_gap_over"
RESUME = "_resume_others"


def write_wav(path: Path, seconds: float) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(b"\0\0" * int(seconds * RATE))


class FakePlayback:
    """Подменяет Playback: запоминает play(), колбэки зовёт тест."""

    def __init__(self, audio_sink: str | None = None, output: object = None) -> None:
        self.on_finished: Callable[[Path], None] = lambda path: None
        self.on_error: Callable[[Path, str, bool], None] = lambda path, text, output_failed: None
        self.on_started: Callable[[Path], None] = lambda path: None
        self.played: list[str] = []
        self.starts: list[tuple[str, float]] = []
        self.at: float | None = None  # что вернёт position()
        self.playing: Path | None = None
        self.stops = 0

    def play(self, path: Path, start_s: float = 0.0) -> None:
        self.played.append(path.name)
        self.starts.append((path.name, start_s))
        self.playing = path

    def position(self) -> float | None:
        return self.at if self.playing is not None else None

    def stop(self) -> None:
        self.playing = None
        self.stops += 1

    def started(self) -> None:
        """Конвейер дошёл до PLAYING: звук пошёл."""
        self.on_started(self.playing)

    def finish(self) -> None:
        """EOS играющего файла: как настоящий Playback — сначала stop, потом колбэк."""
        path, self.playing = self.playing, None
        self.on_finished(path)

    def fail(self, text: str, output_failed: bool) -> None:
        """Ошибка играющего файла: как настоящий Playback — сначала stop, потом колбэк."""
        path, self.playing = self.playing, None
        self.on_error(path, text, output_failed)


class FakePause:
    """Подменяет MprisPause: журнал вызовов; ответ на pause_playing даёт тест (answer)."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.holding = False
        self._done: list[Callable[[bool], None]] = []

    def pause_playing(self, done: Callable[[bool], None]) -> None:
        self.calls.append("pause_playing")
        self._done.append(done)

    def answer(self, paused: bool) -> None:
        """Ответ на самый ранний pause_playing: paused — кто-то встал на паузу и запомнен."""
        self.holding = self.holding or paused
        self._done.pop(0)(paused)

    def resume(self) -> None:
        self.calls.append("resume")
        self.holding = False

    def stop(self) -> None:
        self.calls.append("stop")


class FakeDaemonQueue:
    """Подменяет DaemonQueue: запоминает поля задач; id — по очереди из ids, кончились — None
    (сбой записи)."""

    def __init__(self) -> None:
        self.ids: list[str] = []
        self.puts: list[dict] = []

    def put(self, fields: dict) -> str | None:
        self.puts.append(fields)
        return self.ids.pop(0) if self.ids else None


class FakeSettings:
    """Подменяет DaemonSettings: текущая персона p со скоростью 1.0; error — сбой config.json."""

    def __init__(self) -> None:
        self.persona = "p"
        self.speed = 1.0
        self.error: SettingsError | None = None
        self.reads = 0

    def active_voice(self) -> ActiveVoice:
        self.reads += 1
        if self.error is not None:
            raise self.error
        return ActiveVoice(self.persona, self.speed, {
            "persona": self.persona, "speed": self.speed, "speed_method": "tempo",
            "voice_sherpa": f"voice-{self.persona}"})


class FakeCounter:
    """Подменяет SentenceCounter: запоминает запросы, отвечает тест (answer); не ответил —
    как недоступный счётчик; break_down() — сбой (available False, on_broken)."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, Callable[[int, list[int]], None]]] = []
        self.stopped = False
        self.available = True
        self.on_broken: Callable[[], None] = lambda: None

    def count(self, text: str, on_count: Callable[[int, list[int]], None]) -> None:
        self.requests.append((text, on_count))

    def answer(self, count: int, request: int = 0, starts: list[int] | None = None) -> None:
        """starts по умолчанию — 0, 1, …: позиции, которых нет в тексте, тестам без деления
        по предложениям не нужны."""
        self.requests[request][1](count, list(range(count)) if starts is None else starts)

    def break_down(self) -> None:
        self.available = False
        self.on_broken()

    def stop(self) -> None:
        self.stopped = True


class PlayerCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runtime = Path(tmp.name)
        self.inbox_dir = self.runtime / "tts-player" / "inbox"
        self.store_dir = self.runtime / "tts-player" / "store"
        self.inbox_dir.mkdir(parents=True)
        patcher = mock.patch("tts_player.player.Playback", FakePlayback)
        patcher.start()
        self.addCleanup(patcher.stop)
        glib = mock.patch("tts_player.player.GLib")
        self.glib = glib.start()
        self.addCleanup(glib.stop)
        self.glib.timeout_add_seconds.return_value = 42
        self.daemon = FakeDaemonQueue()
        self.settings = FakeSettings()
        self.player = Player(self.runtime, None, sessions=Sessions(self.runtime / "sessions.json"),
                             daemon_queue=self.daemon, daemon_settings=self.settings)
        self.player.add_session("S", "/w/proj")  # сессия задач хука тестов, открыта
        self.player.select_session("S")
        self.playback: FakePlayback = self.player._playback
        self.states: list[PlayerState] = []
        self.player.on_change = self.states.append

    def announce(self, task_id: str, session: str = "S", player: Player | None = None) -> None:
        """Задача хука пришла и ушла в демон с id task_id (текущая персона p, скорость 1.0)."""
        player = self.player if player is None else player
        self.daemon.ids.append(task_id)
        player._on_hook_task(HookTask(f"hook-{task_id}", 1.0, session, "proj", f"text {task_id}",
                                      "p", 1.0, {"id": f"hook-{task_id}",
                                                 "text": f"text {task_id}"}))

    def announce_names(self, names: tuple[str, ...]) -> None:
        """Задачи хука для предложений names, каждая — до первого своего предложения."""
        for name in names:
            match = NAME_PATTERN.match(name)
            if not any(match["task_id"] in m.task_ids for m in self.player._queue.messages):
                self.announce(match["task_id"], match["session_id"])

    def start_with(self, *names: str) -> None:
        """Задачи хука, затем их предложения в inbox/ до старта: настоящие WAV по SECONDS."""
        self.announce_names(names)
        for name in names:
            write_wav(self.inbox_dir / name, SECONDS)
        self.player.start()

    def play_at(self, index: int) -> None:
        """Пользователь выбирает сообщение с индексом index и слушает его с начала: клик по
        строке покидает текущее; во время звука выбранное играет само, иначе — по play/pause."""
        self.player.play_message(self.player._queue.messages[index])
        if self.state().status != "playing":
            self.player.toggle_play_pause()

    def arrive(self, name: str, seconds: float = SECONDS) -> None:
        """Предложение, забранное inbox/ после старта; задача хука для него — заранее."""
        self.announce_names((name,))
        path = self.store_dir / name
        write_wav(path, seconds)
        match = NAME_PATTERN.match(name)
        self.player._on_sentence(Sentence(int(match["recv_ns"]), match["task_id"],
                                          match["session_id"], match["token"],
                                          int(match["index"]), path))

    def path(self, name: str) -> Path:
        return self.store_dir / name

    def finish(self) -> None:
        """Играющий файл доиграл."""
        self.playback.finish()

    def retry(self) -> None:
        """Срабатывание таймера повтора, поставленного последним."""
        seconds, callback, *data = self.glib.timeout_add_seconds.call_args.args
        self.assertEqual(2, seconds)
        callback(*data)

    def end_by_count(self, task_id: str = "aa") -> None:
        """Счётчик ответил: у текста сообщения задачи task_id столько предложений, сколько их
        уже пришло, — сообщение завершено (MessageQueue.is_complete по числу)."""
        message = next(m for queue in self.player._queues.values() for m in queue.messages
                       if task_id in m.task_ids)
        count = len({s.index for s in message.sentences})
        self.player._on_count(message, count, list(range(count)))

    def state(self) -> PlayerState:
        return self.player.state()

    def saved_file(self) -> Path:
        return self.runtime / "tts-player" / "messages.json"

    def restart(self) -> None:
        """Новый процесс плеера в том же $XDG_RUNTIME_DIR (после shutdown прежнего); сессии
        прошлого запуска — из sessions.json, как в __main__."""
        sessions = Sessions(self.runtime / "sessions.json")
        sessions.load()
        self.player = Player(self.runtime, None, sessions=sessions,
                             daemon_queue=self.daemon, daemon_settings=self.settings)
        self.playback = self.player._playback
        self.player.on_change = self.states.append
        self.player.start()

    def play_first(self, tail: int | None = None) -> None:
        """Клик по первому сообщению и play/pause: сам плеер после старта ничего не начинает,
        а play/pause без текущего играет последнее.
        tail — после клика: с фокусом очередь не режется, по нему — только хвост начатых."""
        self.player.play_message(self.state().messages[0])
        if tail is not None:
            self.player.apply_prefs(Prefs(tail=tail))
        self.player.toggle_play_pause()

    def task(self) -> str | None:
        """id задачи демона текущего сообщения (последней, если их несколько)."""
        current = self.state().current
        return None if current is None else self.task_of(current)

    def task_of(self, message: Message) -> str | None:
        return self.player._queue.task_of(message)


class PlayerOutputAndExitTest(PlayerCase):
    """Длина сообщений, отказ вывода, выход процесса и восстановление."""

    def test_state_lengths_match_queue_length_per_message(self) -> None:
        self.start_with(A0, A1, B0)
        state = self.state()
        self.assertEqual(len(state.messages), len(state.lengths))
        self.assertEqual([self.player._queue.length(m) for m in state.messages], state.lengths)
        self.assertAlmostEqual(1.0, state.lengths[0])

    def test_store_is_taken_from_inbox(self) -> None:
        self.assertEqual(self.store_dir, self.player._inbox.store)

    def test_shutdown_saves_messages_and_restart_waits_then_plays_unheard(self) -> None:
        """Перезапуск: сообщения восстановлены, сам плеер ничего не играет (idle, текущего
        нет); щелчок по первому и play — непрослушанные играют по порядку."""
        self.start_with(A0, A1, B0)
        self.assertEqual([A0], self.playback.played)
        self.playback.at = 0.3
        self.player.shutdown()
        self.assertEqual([], list(self.inbox_dir.iterdir()))
        self.assertEqual(sorted([A0, A1, B0]), sorted(p.name for p in self.store_dir.iterdir()))
        self.restart()
        self.assertFalse(self.saved_file().exists())
        self.assertEqual(["aa", "bb"], [self.task_of(m) for m in self.state().messages])
        self.assertEqual(["text aa", "text bb"], [m.text for m in self.state().messages])
        self.assertEqual(("idle", None, []),
                         (self.state().status, self.state().current, self.playback.starts))
        self.play_first()
        self.assertEqual([(A0, 0.0)], self.playback.starts)
        self.finish()
        self.finish()
        self.assertEqual([A0, A1, B0], self.playback.played)
        self.assertEqual(1, len(self.daemon.puts) - 1)  # переозвучки нет: кэш актуален

    def test_sentence_in_inbox_of_task_sent_before_exit_plays_after_restart(self) -> None:
        """Задача ушла в демон до выхода, её предложение легло в inbox/ без плеера: после
        старта это новый ответ — играет само."""
        self.player.start()
        self.announce("aa")
        self.player.shutdown()
        write_wav(self.inbox_dir / A0, SECONDS)
        self.restart()
        self.assertEqual(("playing", "aa"), (self.state().status, self.task()))
        self.assertEqual([A0], self.playback.played)

    def test_restart_resumes_current_from_unfinished_sentence(self) -> None:
        """Как прежний возврат store/ → inbox/: доигранные до позиции предложения текущего
        удаляются при выходе, следующий запуск играет с недоигранного."""
        self.start_with(A0, A1, B0)
        self.finish()
        self.playback.at = 0.2  # играет A1: позиция 0,7 в сообщении aa
        self.player.shutdown()
        self.assertEqual(sorted([A1, B0]), sorted(p.name for p in self.store_dir.iterdir()))
        self.restart()
        self.assertEqual([], self.playback.starts)
        self.play_first()
        self.assertEqual([(A1, 0.0)], self.playback.starts)
        self.finish()
        self.assertEqual(B0, self.playback.played[-1])

    def test_new_message_after_clear_and_restart_plays_all_sentences(self) -> None:
        """Очистка, выход, старт: новые задачи идут после доставленных до очистки — новое
        сообщение растёт, а не завершено с первого предложения."""
        self.start_with(A0, B0)
        self.arrive(C0)
        self.player.clear("S")
        self.player.shutdown()
        self.restart()
        self.arrive("1000000000000000006_ee_tts_queue_S_ee_s0.wav")
        message = self.state().current
        self.assertFalse(self.player._queue.is_complete(message))
        self.finish()
        self.assertFalse(message.heard)
        self.arrive("1000000000000000007_ee_tts_queue_S_ee_s1.wav")
        self.assertEqual("1000000000000000007_ee_tts_queue_S_ee_s1.wav", self.playback.played[-1])
        self.assertEqual(4, len(self.daemon.puts))  # aa, bb, cc, ee — без повторной задачи

    def test_heard_message_is_saved_without_files(self) -> None:
        self.start_with(A0, B0)
        self.finish()
        self.player.shutdown()
        self.assertEqual([B0], [p.name for p in self.store_dir.iterdir()])
        self.restart()
        heard, unheard = self.state().messages
        self.assertEqual((True, [], "text aa"), (heard.heard, heard.sentences, heard.text))
        self.assertEqual([self.path(B0)], [s.path for s in unheard.sentences])

    def test_sentence_of_task_queued_before_exit_plays_after_restart(self) -> None:
        self.player.start()
        self.announce("aa")
        self.player.shutdown()
        self.restart()
        self.arrive(A0)
        self.assertEqual([A0], self.playback.played)

    def test_joined_file_of_older_saved_messages_is_deleted_at_start(self) -> None:
        """messages.json до отказа от склейки демона: ключ audio не читается, его файл в store/
        ничей — удаляется на старте, предложения остаются у восстановленного сообщения."""
        self.start_with(A0, A1)
        self.player.shutdown()
        data = json.loads(self.saved_file().read_text())
        data["messages"][0].update({"audio": "tts-1.wav", "created_at": 7.0, "duration_s": 1.0})
        self.saved_file().write_text(json.dumps(data))
        write_wav(self.store_dir / "tts-1.wav", 1.0)
        with self.assertLogs("tts_player.inbox", "WARNING"):
            self.restart()
        self.assertEqual(sorted([A0, A1]), sorted(p.name for p in self.store_dir.iterdir()))
        [message] = self.state().messages
        self.assertEqual([self.path(A0), self.path(A1)], [s.path for s in message.sentences])

    def test_store_leftovers_not_in_saved_messages_are_deleted_at_start(self) -> None:
        self.store_dir.mkdir(parents=True)
        write_wav(self.store_dir / B0, SECONDS)
        with self.assertLogs("tts_player.inbox", "WARNING"):
            self.player.start()
        self.assertEqual([], list(self.store_dir.iterdir()))

    def test_file_error_skips_to_next(self) -> None:
        self.start_with(A0, B0)
        with self.assertLogs("tts_player", "INFO") as logs:
            self.playback.fail("broken", False)
        self.assertEqual([A0, B0], self.playback.played)
        self.assertIn(f"error {A0}: broken", logs.output[0])
        self.glib.timeout_add_seconds.assert_not_called()

    def test_broken_first_sentence_is_tried_not_skipped(self) -> None:
        self.announce("aa")
        (self.inbox_dir / A0).write_bytes(b"not a wav")
        write_wav(self.inbox_dir / A1, SECONDS)
        with self.assertLogs("tts_player.queue", "WARNING"):  # длительность не-WAV не читается
            self.player.start()
        self.assertEqual([(A0, 0.0)], self.playback.starts)
        self.playback.fail("broken", False)
        self.assertEqual([(A0, 0.0), (A1, 0.0)], self.playback.starts)

    def test_output_error_retries_same_sentence_and_reports_once(self) -> None:
        self.start_with(A0, B0)
        with self.assertLogs("tts_player", "INFO") as logs:
            self.playback.fail("no output", True)
            self.assertTrue(self.state().output_down)
            self.assertEqual([A0], self.playback.played)
            self.retry()
            self.assertEqual([A0, A0], self.playback.played)
            self.playback.fail("no output", True)
            self.retry()
            self.assertEqual([A0, A0, A0], self.playback.played)
            self.finish()
        self.assertEqual([A0, A0, A0, B0], self.playback.played)
        self.assertFalse(self.state().output_down)
        errors = [line for line in logs.output if "error " in line]
        self.assertEqual(1, len(errors), logs.output)
        self.assertIn(f"error {A0}: no output", errors[0])
        playing = [line for line in logs.output if "playing " in line]
        self.assertEqual(1, len(playing), logs.output)  # повтор строки playing не пишет

    def test_new_outage_is_reported_again(self) -> None:
        self.start_with(A0, B0)
        with self.assertLogs("tts_player", "INFO") as logs:
            self.playback.fail("no output", True)
            self.retry()
            self.finish()
            self.playback.fail("no output", True)
        errors = [line for line in logs.output if "error " in line]
        self.assertEqual(2, len(errors), logs.output)

    def test_new_sentence_during_outage_does_not_jump_in(self) -> None:
        self.start_with(A0)
        self.playback.fail("no output", True)
        self.announce("bb")
        write_wav(self.inbox_dir / B0, SECONDS)
        deadline = time.monotonic() + 5
        while not self.path(B0).exists() and time.monotonic() < deadline:
            GLib.MainContext.default().iteration(False)
        self.assertTrue(self.path(B0).exists())
        self.assertEqual([A0], self.playback.played)

    def test_shutdown_cancels_pending_retry(self) -> None:
        self.start_with(A0)
        self.playback.fail("no output", True)
        self.player.shutdown()
        self.glib.source_remove.assert_called_once_with(42)
        self.assertEqual([], list(self.inbox_dir.iterdir()))

    def test_successful_retry_clears_outage_and_position_moves(self) -> None:
        self.start_with(A0, A1)
        self.playback.fail("no output", True)
        self.retry()
        self.playback.at = 0.3
        self.assertTrue(self.state().output_down)  # позиция — ещё не звук
        count = len(self.states)
        self.playback.started()
        self.assertEqual(count + 1, len(self.states))
        state = self.states[-1]
        self.assertFalse(state.output_down)
        self.assertAlmostEqual(0.3, state.position_s)
        self.player.toggle_play_pause()
        self.assertAlmostEqual(0.3, self.state().position_s)
        self.player.toggle_play_pause()
        self.assertEqual(A0, self.playback.starts[-1][0])
        self.assertAlmostEqual(0.3, self.playback.starts[-1][1])

    def test_outage_after_recovery_is_reported_again_without_state_calls(self) -> None:
        self.player.on_change = lambda state: None  # --no-gui: state() никто не зовёт
        self.start_with(A0, A1)
        with self.assertLogs("tts_player", "INFO") as logs:
            self.playback.fail("no output", True)
            self.retry()
            self.playback.started()
            self.playback.at = 0.3
            self.playback.fail("no output", True)
        errors = [line for line in logs.output if "error " in line]
        self.assertEqual(2, len(errors), logs.output)

    def test_retry_from_offset_is_not_progress(self) -> None:
        self.start_with(A0, A1)
        self.player.seek(0.2)
        self.playback.fail("no output", True)
        self.retry()
        self.playback.at = 0.2  # Playback до seek отдаёт позицию старта
        self.assertTrue(self.state().output_down)
        with self.assertNoLogs("tts_player", "INFO"):  # тот же отказ — без новой строки error
            self.playback.fail("no output", True)
        self.assertTrue(self.state().output_down)

    def test_other_message_during_outage_plays_and_recovers(self) -> None:
        self.start_with(A0, B0)
        self.playback.fail("no output", True)
        self.play_at(1)
        self.glib.source_remove.assert_called_once_with(42)
        self.assertEqual((B0, 0.0), self.playback.starts[-1])
        self.playback.started()
        self.playback.at = 0.1
        state = self.state()
        self.assertEqual((False, "bb"), (state.output_down, self.task_of(state.current)))
        self.assertAlmostEqual(0.1, state.position_s)

    def test_pause_during_outage_cancels_retry_and_resume_plays_same_place(self) -> None:
        self.start_with(A0, A1)
        self.finish()
        self.playback.fail("no output", True)
        self.player.toggle_play_pause()
        self.glib.source_remove.assert_called_once_with(42)
        state = self.state()
        self.assertEqual("paused", state.status)
        self.assertAlmostEqual(0.5, state.position_s)
        self.player.toggle_play_pause()
        self.assertEqual((A1, 0.0), self.playback.starts[-1])

    def test_seek_during_outage_plays_target(self) -> None:
        self.start_with(A0, A1)
        self.playback.fail("no output", True)
        self.player.seek(0.7)
        self.glib.source_remove.assert_called_once_with(42)
        name, start = self.playback.starts[-1]
        self.assertEqual(A1, name)
        self.assertAlmostEqual(0.2, start)
        self.playback.started()
        self.playback.at = 0.4
        state = self.state()
        self.assertFalse(state.output_down)
        self.assertAlmostEqual(0.9, state.position_s)

    def test_change_callback_exception_is_logged_and_state_stays_consistent(self) -> None:
        self.start_with(A0, B0)

        def broken(state: PlayerState) -> None:
            raise RuntimeError("window broke")

        self.player.on_change = broken
        with self.assertLogs("tts_player.player", "ERROR") as logs:
            self.play_at(1)
        self.assertIn("window broke", logs.output[0] + "".join(
            str(r.exc_info[1]) for r in logs.records if r.exc_info))
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertEqual((B0, 0.0), self.playback.starts[-1])


class PlayerCursorTest(PlayerCase):
    """Автопереход и снимок состояния."""

    def test_idle_without_messages(self) -> None:
        self.player.start()
        state = self.state()
        self.assertEqual("idle", state.status)
        self.assertIsNone(state.current)
        self.assertEqual((0.0, 0.0, [], False),
                         (state.position_s, state.length_s, state.messages, state.output_down))

    def test_state_while_playing(self) -> None:
        self.start_with(A0, A1, B0)
        self.finish()
        self.playback.at = 0.2
        state = self.state()
        self.assertEqual(("playing", "aa"), (state.status, self.task_of(state.current)))
        self.assertAlmostEqual(0.7, state.position_s)
        self.assertAlmostEqual(1.0, state.length_s)
        self.assertEqual(["aa", "bb"], [self.task_of(m) for m in state.messages])

    def test_sentences_of_message_play_in_order_then_next_message(self) -> None:
        self.start_with(A0, A1, B0)
        self.finish()
        self.finish()
        self.assertEqual([A0, A1, B0], self.playback.played)
        self.assertTrue(self.state().messages[0].heard)

    def test_last_message_waits_for_more_sentences(self) -> None:
        self.start_with(A0)
        self.finish()
        state = self.state()
        self.assertEqual(("playing", "aa"), (state.status, self.task_of(state.current)))
        self.assertAlmostEqual(0.5, state.position_s)
        self.arrive(A1)
        self.assertEqual([(A0, 0.0), (A1, 0.0)], self.playback.starts)
        self.assertAlmostEqual(0.5, self.state().position_s)

    def test_new_token_finishes_waiting_message(self) -> None:
        self.start_with(A0)
        self.finish()
        self.arrive(B0)
        self.assertEqual([A0, B0], self.playback.played)
        self.assertTrue(self.state().messages[0].heard)

    def test_end_of_last_clears_current_and_new_message_plays(self) -> None:
        """Доиграно последнее — как ⏹: текущего нет, idle, позиция 0; новое играет само."""
        self.start_with(A0)
        self.finish()
        self.end_by_count()
        state = self.state()
        self.assertEqual(("idle", None, 0.0, 0.0),
                         (state.status, state.current, state.position_s, state.length_s))
        self.assertTrue(state.messages[0].heard)
        self.arrive(B0)
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertEqual([A0, B0], self.playback.played)

    def unknown(self, name: str) -> None:
        """Предложение без id задачи (обёртка не нашла current_message), без задачи хука."""
        path = self.store_dir / name
        write_wav(path, SECONDS)
        match = NAME_PATTERN.match(name)
        self.player._on_sentence(Sentence(int(match["recv_ns"]), match["task_id"] or "unknown",
                                          match["session_id"], match["token"],
                                          int(match["index"]), path))

    def test_unknown_sentence_of_known_pass_joins_its_message(self) -> None:
        """playback.json потерял current_message посреди прохода: остальные предложения пришли
        с id unknown, но метка прохода (aa) та же — они идут в сообщение этого прохода."""
        self.start_with(A0)
        self.play_first()
        later = "1000000000000000002_unknown_tts_queue_S_aa_s1.wav"
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.unknown(later)
        self.assertIn("предложение без id задачи отнесено к задаче aa по проходу aa: " + later,
                      [r.getMessage() for r in logs.records])
        self.finish()
        self.assertEqual((later, 0.0), self.playback.starts[-1])
        self.assertEqual([A0, later], [s.path.name for s in self.state().current.sentences])

    def test_unknown_sentence_of_unknown_pass_is_still_foreign(self) -> None:
        self.start_with(A0)
        self.play_first()
        stray = "1000000000000000002_unknown_tts_queue_S_bc_s1.wav"
        self.unknown(stray)
        self.assertFalse(self.path(stray).exists())
        self.assertEqual([A0], [s.path.name for s in self.state().current.sentences])
    def test_later_pass_duplicate_replaces_unplayed_sentence(self) -> None:
        """Пауза демона: проход оборван на s1, новый проход (token ab) начат с s1 — пока играет
        s0, его s1 заменяет прежнее, повтора нет."""
        self.start_with(A0, A1)
        self.play_first()
        later = "1000000000000000009_aa_tts_queue_S_ab_s1.wav"
        self.arrive(later)
        self.finish()
        self.assertEqual((later, 0.0), self.playback.starts[-1])
        self.assertFalse(self.path(A1).exists())

    def test_later_pass_duplicate_of_playing_sentence_is_dropped(self) -> None:
        self.start_with(A0, A1)
        self.play_first()
        self.finish()  # играет A1
        later = "1000000000000000009_aa_tts_queue_S_ab_s1.wav"
        self.arrive(later)
        self.assertEqual((A1, 0.0), self.playback.starts[-1])
        self.assertEqual([A0, A1], [s.path.name for s in self.state().current.sentences])

    def test_tail_keeps_five_started_messages(self) -> None:
        """Сообщения приходят, пока играет первое (фокус): копятся; выбор каждого по очереди вытесняет
        самое старое начатое сверх хвоста."""
        names = [f"100000000000000000{i}_{t}_tts_queue_S_{t}_s0.wav"
                 for i, t in enumerate(["a1", "a2", "a3", "a4", "a5", "a6"], start=1)]
        self.start_with(names[0])
        for name in names[1:]:
            self.arrive(name)
        self.assertEqual(6, len(self.state().messages))
        for message in list(self.state().messages)[1:]:
            self.player.play_message(message)
            self.player.toggle_play_pause()
        self.assertEqual(["a2", "a3", "a4", "a5", "a6"], [self.task_of(m) for m in self.state().messages])
        self.assertFalse(self.path(names[0]).exists())

    def test_skipped_unheard_above_current_are_trimmed_to_tail(self) -> None:
        """Играет дорожка далеко внизу: сверху остаются tail последних, непрослушанные тоже."""
        names = [f"100000000000000000{i}_{t}_tts_queue_S_{t}_s0.wav"
                 for i, t in enumerate(["a1", "a2", "a3", "a4", "a5", "a6"], start=1)]
        self.start_with(names[0])
        self.player.apply_prefs(Prefs(tail=2))
        for name in names[1:]:
            self.arrive(name)
        self.assertEqual(6, len(self.state().messages))
        self.player.play_message(self.state().messages[4])
        self.assertEqual(["a3", "a4", "a5", "a6"], [self.task_of(m) for m in self.state().messages])
        self.assertFalse(self.path(names[1]).exists())
        self.assertEqual(("playing", "a5"), (self.state().status, self.task()))

    def test_on_change_after_file_change_and_new_sentence(self) -> None:
        self.start_with(A0, A1)
        self.announce("bb")
        count = len(self.states)
        self.assertGreater(count, 0)
        self.finish()
        self.assertEqual(count + 1, len(self.states))
        self.arrive(B0)
        self.assertEqual(count + 2, len(self.states))
        self.assertEqual(["aa", "bb"], [self.task_of(m) for m in self.states[-1].messages])


class PlayerButtonsTest(PlayerCase):
    def test_play_pause_keeps_position_and_resumes_from_it(self) -> None:
        self.start_with(A0, A1, B0)
        self.finish()
        self.playback.at = 0.2
        self.player.toggle_play_pause()
        self.assertIsNone(self.playback.playing)
        self.playback.at = 0.4
        state = self.state()
        self.assertEqual("paused", state.status)
        self.assertAlmostEqual(0.7, state.position_s)
        self.player.toggle_play_pause()
        self.assertEqual("playing", self.state().status)
        self.assertEqual(A1, self.playback.starts[-1][0])
        self.assertAlmostEqual(0.2, self.playback.starts[-1][1])

    def test_paused_player_does_not_move_on(self) -> None:
        self.start_with(A0)
        self.finish()
        self.player.toggle_play_pause()
        self.arrive(B0)
        self.assertEqual(("paused", "aa"), (self.state().status, self.task()))
        self.assertEqual([A0], self.playback.played)

    def test_play_other_message_starts_it_from_beginning_and_marks_left_heard(self) -> None:
        self.start_with(A0, A1, B0)
        self.playback.at = 0.3
        self.play_at(1)
        state = self.state()
        self.assertEqual(("playing", "bb", 0.0), (state.status, self.task_of(state.current),
                                                  self.player._position))
        self.assertEqual((B0, 0.0), self.playback.starts[-1])
        self.assertTrue(state.messages[0].heard)

    def test_leaving_incomplete_message_keeps_it_unheard_and_sentences_arrive(self) -> None:
        self.start_with(A0, B0)
        self.play_at(1)
        self.assertEqual("bb", self.task())
        self.play_at(0)
        bb = self.state().messages[1]
        self.assertFalse(bb.heard)
        self.assertTrue(self.state().messages[0].heard)
        self.assertTrue(self.path(B0).exists())
        self.arrive("1000000000000000006_bb_tts_queue_S_bb_s1.wav")
        bb = self.state().messages[1]
        self.assertEqual(2, len(bb.sentences))
        self.assertFalse(bb.heard)
        self.assertTrue(all(s.path.exists() for s in bb.sentences))

    def click_second_message(self, before: str) -> None:
        """Клик по второму сообщению из статуса before (не playing): сразу играет с начала."""
        self.assertEqual(before, self.state().status)
        self.player.play_message(self.player._queue.messages[1])
        bb = self.state().messages[1]
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertEqual((B0, 0.0), self.playback.starts[-1])
        self.assertTrue(self.player._queue.is_started(bb))

    def test_play_message_while_playing_plays_it_from_beginning(self) -> None:
        self.start_with(A0, A1, B0)
        self.assertEqual("playing", self.state().status)
        self.player.play_message(self.player._queue.messages[1])
        bb = self.state().messages[1]
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertEqual((B0, 0.0), self.playback.starts[-1])
        self.assertTrue(self.player._queue.is_started(bb))

    def test_play_message_while_paused_plays_it(self) -> None:
        self.start_with(A0, A1, B0)
        self.player.toggle_play_pause()
        self.click_second_message("paused")

    def test_play_message_heard_plays_it_from_beginning(self) -> None:
        self.start_with(A0, B0)
        self.play_at(1)
        self.assertTrue(self.state().messages[0].heard)
        self.player.toggle_play_pause()
        self.playback.at = 0.3
        self.player.play_message(self.player._queue.messages[0])
        self.assertEqual(("playing", "aa"), (self.state().status, self.task()))
        self.assertEqual((A0, 0.0), self.playback.starts[-1])
        # повтор не снимает отметку «прослушано»
        self.assertTrue(self.state().messages[0].heard)

    def test_play_message_marks_left_complete_heard_and_growing_not(self) -> None:
        self.start_with(A0, A1, B0)
        self.player.play_message(self.player._queue.messages[1])
        self.assertTrue(self.state().messages[0].heard)
        self.player.play_message(self.player._queue.messages[0])
        self.assertFalse(self.state().messages[1].heard)

    def assert_click_on_current_changes_nothing(self) -> None:
        current = self.player._queue.messages[0]
        before = (self.state().status, self.player._position, list(self.playback.starts),
                  self.state().messages[0].heard, len(self.states))
        self.player.play_message(current)
        after = (self.state().status, self.player._position, list(self.playback.starts),
                 self.state().messages[0].heard, len(self.states))
        self.assertEqual(before, after)
        self.assertFalse(self.state().messages[0].heard)

    def test_play_message_current_changes_nothing(self) -> None:
        # A завершено (за ним есть B): _leave(current) пометила бы его прослушанным
        self.start_with(A0, B0)
        self.playback.at = 0.3
        self.assert_click_on_current_changes_nothing()

    def test_play_message_current_while_paused_resumes_it(self) -> None:
        self.start_with(A0, B0)
        self.playback.at = 0.3
        self.player.toggle_play_pause()
        self.player.play_message(self.player._queue.messages[0])
        self.assertEqual(("playing", "aa"), (self.state().status, self.task()))
        self.assertEqual((A0, 0.3), self.playback.starts[-1])

    def test_play_message_current_during_outage_keeps_retry(self) -> None:
        self.start_with(A0, B0)
        self.playback.fail("no output", True)
        self.player.play_message(self.player._queue.messages[0])
        self.glib.source_remove.assert_not_called()

    def test_play_message_not_in_queue_changes_nothing(self) -> None:
        self.start_with(A0, B0)
        stale = self.player._queue.messages[1]
        self.player.clear("S")
        self.arrive(C0)
        starts = list(self.playback.starts)
        token = self.task()
        self.player.play_message(stale)
        self.assertEqual(starts, self.playback.starts)
        self.assertEqual(token, self.task())

    def test_play_message_ended_last_plays_it_again(self) -> None:
        self.start_with(A0)
        self.finish()
        self.end_by_count()
        self.assertEqual(("idle", None), (self.state().status, self.task()))
        self.player.play_message(self.player._queue.messages[0])
        self.assertEqual(("playing", "aa"), (self.state().status, self.task()))
        self.assertEqual((A0, 0.0), self.playback.starts[-1])

    def test_play_message_other_during_outage_cancels_retry(self) -> None:
        self.start_with(A0, B0)
        self.playback.fail("no output", True)
        self.assertTrue(self.state().output_down)
        self.player.play_message(self.player._queue.messages[1])
        self.glib.source_remove.assert_called_once_with(42)
        self.assertEqual(("playing", "bb", False),
                         (self.state().status, self.task(), self.state().output_down))

    def test_play_earlier_message_starts_it_from_beginning_and_marks_left_heard(self) -> None:
        self.start_with(A0, B0, C0)
        self.play_at(1)
        self.playback.at = 0.3
        self.play_at(0)
        state = self.state()
        self.assertEqual(("playing", "aa"), (state.status, self.task_of(state.current)))
        self.assertEqual((A0, 0.0), self.playback.starts[-1])
        self.assertTrue(state.messages[1].heard)

    def test_seek_plays_sentence_at_offset(self) -> None:
        self.start_with(A0, A1, B0)
        self.player.seek(0.7)
        name, start = self.playback.starts[-1]
        self.assertEqual(A1, name)
        self.assertAlmostEqual(0.2, start)
        self.playback.at = start
        self.assertAlmostEqual(0.7, self.state().position_s)
        self.finish()
        self.assertEqual(B0, self.playback.played[-1])

    def test_seek_on_pause_stays_paused_and_resume_starts_there(self) -> None:
        self.start_with(A0, A1, B0)
        self.player.toggle_play_pause()
        played = list(self.playback.played)
        self.player.seek(0.7)
        state = self.state()
        self.assertEqual("paused", state.status)
        self.assertAlmostEqual(0.7, state.position_s)
        self.assertEqual(played, self.playback.played)
        self.player.toggle_play_pause()
        name, start = self.playback.starts[-1]
        self.assertEqual(A1, name)
        self.assertAlmostEqual(0.2, start)

    def test_seek_clamps_to_message(self) -> None:
        self.start_with(A0, A1)
        self.player.toggle_play_pause()
        self.player.seek(99)
        self.assertAlmostEqual(1.0, self.state().position_s)
        self.player.seek(-1)
        self.assertEqual(0.0, self.state().position_s)

    def test_clear_empties_store_and_next_sentence_plays(self) -> None:
        self.start_with(A0, A1, B0)
        self.player.clear("S")
        state = self.state()
        self.assertEqual(("idle", None, []), (state.status, state.current, state.messages))
        self.assertIsNone(self.playback.playing)
        self.assertEqual([], list(self.store_dir.iterdir()))
        self.arrive(C0)
        self.assertEqual(("playing", "cc"), (self.state().status, self.task()))
        self.assertEqual(C0, self.playback.played[-1])

    def test_on_change_after_each_command(self) -> None:
        self.start_with(A0, A1, B0)
        commands = [self.player.toggle_play_pause, self.player.toggle_play_pause,
                    lambda: self.player.play_message(self.player._queue.messages[1]),
                    lambda: self.player.seek(0.2), lambda: self.player.clear("S")]
        for command in commands:
            count = len(self.states)
            command()
            self.assertEqual(count + 1, len(self.states), command)
            self.assertEqual(self.state(), self.states[-1])


class PlayerPrefsTest(PlayerCase):
    """Настройки плеера (контракт (6)): хвост; команда play/pause."""

    def tasks(self) -> list[str]:
        return [self.task_of(m) for m in self.state().messages]

    def manual(self) -> None:
        """Плеер сам ничего не начинает — так он ведёт себя, пока звучит свой текст (hold);
        задачи хука при этом уходят в демон, как без удержания."""
        self.player._starts_by_itself = lambda: False

    def test_tail_is_5_by_default(self) -> None:
        self.assertEqual(5, self.player._queue.tail)

    def test_apply_prefs_without_dictation_gate_is_fine(self) -> None:
        self.player.apply_prefs(Prefs(dictation_gap_ms=500))

    def test_apply_prefs_sets_tail_and_notifies(self) -> None:
        self.player.start()
        count = len(self.states)
        self.player.apply_prefs(Prefs(tail=2))
        self.assertEqual(2, self.player._queue.tail)
        self.assertEqual(count + 1, len(self.states))

    def test_play_pause_when_playing_pauses_at_position(self) -> None:
        self.start_with(A0, B0)
        self.playback.at = 0.2
        self.player.toggle_play_pause()
        state = self.state()
        self.assertEqual("paused", state.status)
        self.assertAlmostEqual(0.2, state.position_s)
        self.assertIsNone(self.playback.playing)

    def test_play_pause_when_paused_resumes_from_position(self) -> None:
        self.start_with(A0, B0)
        self.playback.at = 0.2
        self.player.toggle_play_pause()
        self.player.toggle_play_pause()
        self.assertEqual("playing", self.state().status)
        name, start = self.playback.starts[-1]
        self.assertEqual(A0, name)
        self.assertAlmostEqual(0.2, start)

    def test_play_pause_when_stopped_plays_current_from_cursor(self) -> None:
        self.manual()
        self.start_with(A0, B0)
        self.play_first()
        self.finish()
        self.assertEqual(("stopped", "bb"), (self.state().status, self.task()))
        self.player.seek(0.3)
        self.player.toggle_play_pause()
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        name, start = self.playback.starts[-1]
        self.assertEqual(B0, name)
        self.assertAlmostEqual(0.3, start)

    def test_play_pause_after_end_of_last_plays_it_from_start(self) -> None:
        self.start_with(A0, A1)
        self.finish()
        self.finish()
        self.end_by_count()
        self.assertEqual(("idle", None), (self.state().status, self.task()))
        self.player.toggle_play_pause()
        self.assertEqual("playing", self.state().status)
        self.assertEqual((A0, 0.0), self.playback.starts[-1])

    def test_play_pause_without_current_plays_last_message(self) -> None:
        self.manual()
        self.start_with(A0, B0)
        self.player.toggle_play_pause()
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertEqual([(B0, 0.0)], self.playback.starts)

    def test_play_pause_without_current_plays_last_even_if_heard(self) -> None:
        """Последнее прослушано, раньше есть непрослушанное: играет всё равно последнее."""
        self.manual()
        self.start_with(A0, B0)
        self.player._queue.mark_heard(self.state().messages[-1])
        self.player.toggle_play_pause()
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertEqual([(B0, 0.0)], self.playback.starts)

    def test_play_pause_without_messages_does_nothing(self) -> None:
        self.player.start()
        self.player.toggle_play_pause()
        self.assertEqual(("idle", None), (self.state().status, self.state().current))
        self.assertEqual([], self.playback.starts)

    def test_manual_end_of_message_stops_on_following_at_start(self) -> None:
        self.manual()
        self.start_with(A0, B0)
        self.play_first()
        self.finish()
        state = self.state()
        self.assertEqual(("stopped", "bb", 0.0), (state.status, self.task(), state.position_s))
        self.assertTrue(state.messages[0].heard)
        self.assertEqual([A0], self.playback.played)
        self.assertIsNone(self.playback.playing)
        self.player.toggle_play_pause()
        self.assertEqual((B0, 0.0), self.playback.starts[-1])

    def test_manual_end_of_last_message_clears_current(self) -> None:
        """Плеер сам не начинает, доиграно последнее — тоже как ⏹: текущего нет, idle."""
        self.manual()
        self.start_with(A0, A1)
        self.player.toggle_play_pause()
        self.finish()
        self.finish()
        self.end_by_count()
        state = self.state()
        self.assertEqual(("idle", None, 0.0), (state.status, state.current, state.position_s))
        self.assertTrue(state.messages[0].heard)
        self.assertEqual([A0, A1], self.playback.played)

    def end_last_manually(self) -> None:
        """Плеер сам не начинает, доиграно последнее сообщение aa: текущего нет, idle."""
        self.manual()
        self.start_with(A0, A1)
        self.player.toggle_play_pause()
        self.finish()
        self.finish()
        self.end_by_count()

    def test_play_pause_after_last_ended_plays_message_arrived_since(self) -> None:
        self.end_last_manually()
        self.arrive(B0)
        self.assertEqual(("idle", None), (self.state().status, self.task()))
        self.player.toggle_play_pause()
        state = self.state()
        self.assertEqual(("playing", "bb", 0.0), (state.status, self.task(), state.position_s))
        self.assertEqual((B0, 0.0), self.playback.starts[-1])

    def test_play_pause_after_last_ended_without_new_replays_it(self) -> None:
        self.end_last_manually()
        self.player.toggle_play_pause()
        self.assertEqual(("playing", "aa"), (self.state().status, self.task()))
        self.assertEqual((A0, 0.0), self.playback.starts[-1])

    def test_play_pause_in_idle_after_end_plays_message_arrived_since(self) -> None:
        """Сам перестал начинать после конца (idle): новое не играет само, play/pause — играет."""
        self.start_with(A0, A1)
        self.finish()
        self.finish()
        self.end_by_count()
        self.manual()
        self.arrive(B0)
        self.assertEqual(("idle", None), (self.state().status, self.task()))
        self.player.toggle_play_pause()
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertEqual((B0, 0.0), self.playback.starts[-1])

    def test_click_in_idle_without_current_plays_it(self) -> None:
        self.manual()
        self.start_with()
        self.arrive(A0)
        self.arrive(B0)
        self.assertEqual("idle", self.state().status)
        self.assertIsNone(self.state().current)
        self.player.play_message(self.player._queue.messages[1])
        bb = self.state().messages[1]
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertEqual([(B0, 0.0)], self.playback.starts)
        self.assertTrue(self.player._queue.is_started(bb))

    def test_click_in_idle_after_end_of_last_plays_other(self) -> None:
        self.start_with(A0, A1)
        self.finish()
        self.finish()
        self.end_by_count()
        self.manual()
        self.arrive(B0)
        self.assertEqual(("idle", None), (self.state().status, self.task()))
        self.player.play_message(self.player._queue.messages[1])
        bb = self.state().messages[1]
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertEqual((B0, 0.0), self.playback.starts[-1])
        self.assertTrue(self.player._queue.is_started(bb))
        # доигранное aa прослушано
        self.assertTrue(self.state().messages[0].heard)
        self.player.play_message(self.player._queue.messages[0])
        self.assertEqual(("playing", "aa"), (self.state().status, self.task()))
        self.assertEqual((A0, 0.0), self.playback.starts[-1])

    def stop_on_bb_manually(self, tail: int = 5) -> None:
        """Плеер сам не начинает, доиграно aa: текущее — bb, не начатое (stopped на 0)."""
        self.manual()
        self.start_with(A0, B0, C0)
        self.play_first(tail)
        self.finish()
        self.assertEqual(("stopped", "bb"), (self.state().status, self.task()))

    def heard(self) -> dict[str, bool]:
        return {self.task_of(m): m.heard for m in self.state().messages}

    def test_leaving_unplayed_current_forward_keeps_it_unheard_and_out_of_tail(self) -> None:
        self.stop_on_bb_manually(tail=1)
        bb = self.state().current
        self.play_at(2)
        self.assertEqual(("playing", "cc"), (self.state().status, self.task()))
        self.assertEqual({"bb": False, "cc": False}, self.heard())
        self.assertFalse(self.player._queue.is_started(bb))

    def test_leaving_unplayed_current_backward_keeps_it_unheard(self) -> None:
        self.stop_on_bb_manually()
        bb = self.state().current
        self.play_at(0)
        self.assertEqual(("playing", "aa"), (self.state().status, self.task()))
        self.assertFalse(bb.heard)
        self.assertFalse(self.player._queue.is_started(bb))

    def test_click_from_unplayed_current_keeps_it_unheard(self) -> None:
        self.stop_on_bb_manually()
        bb = self.state().current
        self.player.play_message(self.state().messages[2])
        self.assertEqual(("playing", "cc"), (self.state().status, self.task()))
        self.assertFalse(bb.heard)
        self.assertFalse(self.player._queue.is_started(bb))

    def test_manual_new_message_in_idle_only_appears_in_list(self) -> None:
        self.manual()
        self.player.start()
        self.arrive(A0)
        state = self.state()
        self.assertEqual(("idle", None), (state.status, state.current))
        self.assertEqual(["aa"], self.tasks())
        self.assertEqual([], self.playback.played)

    def test_manual_play_of_following_enters_tail(self) -> None:
        self.manual()
        self.start_with(A0, B0)
        self.play_first(tail=1)
        self.finish()
        self.assertEqual(["aa", "bb"], self.tasks())
        self.player.toggle_play_pause()
        self.assertEqual(["bb"], self.tasks())

    def test_play_pause_in_silence_plays_last_message(self) -> None:
        self.manual()
        self.start_with(A0, B0, C0)
        self.player.toggle_play_pause()
        self.assertEqual(("playing", "cc"), (self.state().status, self.task()))
        self.assertEqual([(C0, 0.0)], self.playback.starts)

    def test_paused_new_answer_waits(self) -> None:
        self.start_with(A0)
        self.player.toggle_play_pause()
        self.arrive(B0)
        self.assertEqual(("paused", "aa"), (self.state().status, self.task()))
        self.assertEqual(1, len(self.playback.starts))

    def test_on_change_after_play_pause(self) -> None:
        self.start_with(A0, B0)
        for _ in range(3):
            count = len(self.states)
            self.player.toggle_play_pause()
            self.assertEqual(count + 1, len(self.states))
            self.assertEqual(self.state(), self.states[-1])



class PlayerPauseOthersTest(PlayerCase):
    """Пауза других плееров (контракт (9')): начало речи — pause_playing, звук ждёт ответа;
    кто-то встал — звук через gap_ms, ничего не встало — сразу; озвучка кончилась или
    остановлена (⏹, конец очереди) — resume через те же gap_ms, речь снова до них — таймер
    снят, новой паузы нет. Пауза пользователя (⏸ сообщения, keep_others своего текста) —
    тоже речь для других: они стоят, таймера продолжения нет, ▶ звучит без новой паузы и
    тишины. Таймеры — мок GLib, различаются колбэком: GAP — тишина до речи, RESUME — после."""

    def setUp(self) -> None:
        super().setUp()
        self.pause = FakePause()
        ids = iter(range(100, 1000))
        self.glib.timeout_add.side_effect = lambda ms, callback, *data: next(ids)
        self.player = Player(self.runtime, None, pause=self.pause,
                             sessions=Sessions(self.runtime / "sessions.json"),
                             daemon_queue=self.daemon, daemon_settings=self.settings)
        self.player.add_session("S", "/w/proj")
        self.player.select_session("S")
        self.playback = self.player._playback
        self.player.on_change = self.states.append

    def timers(self, kind: str) -> list[tuple[int, Callable[[], bool]]]:
        """Таймеры kind (GAP или RESUME): (id, колбэк), в порядке постановки."""
        calls = self.glib.timeout_add.call_args_list
        return [(index + 100, c.args[1]) for index, c in enumerate(calls)
                if c.args[1].__name__ == kind]

    def delays(self) -> list[tuple[str, int]]:
        """(kind, мс) каждого поставленного таймера, в порядке постановки."""
        return [(c.args[1].__name__, c.args[0]) for c in self.glib.timeout_add.call_args_list]

    def removed(self) -> list[int]:
        return [c.args[0] for c in self.glib.source_remove.call_args_list]

    def fire(self, kind: str) -> None:
        """Срабатывание последнего таймера kind."""
        timer_id, callback = self.timers(kind)[-1]
        self.assertNotIn(timer_id, self.removed(), "таймер уже снят")
        self.assertEqual(self.glib.SOURCE_REMOVE, callback())

    def speak_after_gap(self, *names: str) -> None:
        """Старт с предложениями names: кто-то встал на паузу, тишина прошла, звук пошёл."""
        self.start_with(*names)
        self.pause.answer(True)
        self.fire(GAP)

    def test_gap_before_and_after_speech_is_3000_ms_by_default(self) -> None:
        self.speak_after_gap(A0)
        self.finish()
        self.end_by_count()
        self.assertEqual([(GAP, 3000), (RESUME, 3000)], self.delays())

    def test_gap_ms_from_prefs_before_and_after_speech(self) -> None:
        self.player.apply_prefs(Prefs(gap_ms=1200))
        self.speak_after_gap(A0)
        self.finish()
        self.end_by_count()
        self.assertEqual([(GAP, 1200), (RESUME, 1200)], self.delays())

    def test_new_gap_ms_leaves_running_timer(self) -> None:
        self.start_with(A0)
        self.pause.answer(True)
        self.player.apply_prefs(Prefs(gap_ms=800))
        self.assertEqual([], self.removed())
        self.fire(GAP)
        self.player.stop()
        self.assertEqual([(GAP, 3000), (RESUME, 800)], self.delays())

    def test_start_of_speech_pauses_once_and_sound_waits_for_answer(self) -> None:
        self.start_with(A0, A1)
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.assertEqual([], self.playback.played)

    def test_paused_someone_sound_after_gap_from_message_position(self) -> None:
        self.start_with(A0, A1)
        self.pause.answer(True)
        self.assertEqual([], self.playback.played)
        self.assertEqual(1, len(self.timers(GAP)))
        self.fire(GAP)
        self.assertEqual([(A0, 0.0)], self.playback.starts)
        self.finish()
        self.assertEqual([A0, A1], self.playback.played)
        self.assertEqual(["pause_playing"], self.pause.calls)

    def test_nobody_paused_sound_at_once(self) -> None:
        self.start_with(A0, A1)
        self.pause.answer(False)
        self.assertEqual([(A0, 0.0)], self.playback.starts)
        self.assertEqual([], self.timers(GAP))

    def test_state_during_gap_is_playing_at_message_start(self) -> None:
        self.start_with(A0, A1)
        self.pause.answer(True)
        self.playback.at = 0.4  # не звучит: позиция — курсор
        state = self.state()
        self.assertEqual(("playing", "aa", 0.0), (state.status, self.task(), state.position_s))
        self.assertEqual(self.states[-1], state)

    def test_user_pause_during_gap_no_sound_others_stay_paused_until_stop(self) -> None:
        self.start_with(A0, A1)
        self.pause.answer(True)
        self.player.toggle_play_pause()
        self.assertEqual("paused", self.state().status)
        self.fire(GAP)
        self.assertEqual([], self.playback.played)
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.assertEqual([], self.timers(RESUME))
        self.player.stop()
        self.fire(RESUME)
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    def test_row_click_and_play_during_gap_sounds_after_same_gap(self) -> None:
        self.start_with(A0, B0)
        self.pause.answer(True)
        self.play_at(1)
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertEqual([], self.playback.played)
        self.assertEqual(1, len(self.timers(GAP)))
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.fire(GAP)
        self.assertEqual([(B0, 0.0)], self.playback.starts)
        self.assertEqual(["pause_playing"], self.pause.calls)

    def test_user_pause_and_play_during_gap_keeps_same_gap_without_new_pause(self) -> None:
        """⏸ и ▶ в тишине до речи: другие всё это время стоят — новой паузы нет, звук по
        прежнему отсчёту."""
        self.start_with(A0, A1)
        self.pause.answer(True)
        self.player.toggle_play_pause()
        self.assertEqual([], self.timers(RESUME))
        self.player.toggle_play_pause()
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.assertEqual([], self.playback.played)
        self.assertEqual(1, len(self.timers(GAP)))
        self.fire(GAP)
        self.assertEqual([(A0, 0.0)], self.playback.starts)
        self.player.shutdown()
        self.assertEqual([], self.removed())  # снимать нечего: единственный отсчёт кончился

    def test_seek_during_gap_sounds_from_new_position_after_gap(self) -> None:
        self.start_with(A0, A1)
        self.pause.answer(True)
        self.player.seek(0.7)
        self.assertEqual([], self.playback.played)
        self.assertAlmostEqual(0.7, self.state().position_s)
        self.fire(GAP)
        self.assertEqual(A1, self.playback.starts[-1][0])
        self.assertAlmostEqual(0.2, self.playback.starts[-1][1])

    def test_user_pause_keeps_others_paused_and_play_continues_without_new_pause(self) -> None:
        self.speak_after_gap(A0, A1)
        self.player.toggle_play_pause()
        self.assertEqual("paused", self.state().status)
        self.assertEqual([], self.timers(RESUME))
        self.player.toggle_play_pause()
        self.assertEqual("playing", self.state().status)
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.assertEqual([(GAP, 3000)], self.delays())  # ни продолжения, ни новой тишины
        self.assertEqual([A0, A0], self.playback.played)

    def test_user_pause_then_stop_resumes_after_gap(self) -> None:
        self.speak_after_gap(A0, A1)
        self.player.toggle_play_pause()
        self.player.stop()
        self.assertEqual("idle", self.state().status)
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.fire(RESUME)
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    def test_stop_then_speech_again_within_gap_cancels_resume_timer(self) -> None:
        self.speak_after_gap(A0, A1)
        self.player.stop()
        self.assertEqual(1, len(self.timers(RESUME)))
        self.player.play_message(self.player._queue.messages[0])
        self.assertIn(self.timers(RESUME)[0][0], self.removed())
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.assertEqual([A0, A0], self.playback.played)

    def test_unchecked_before_speech_does_not_pause_and_sounds_at_once(self) -> None:
        self.player.apply_prefs(Prefs(pause_others=False))
        self.start_with(A0, A1)
        self.assertEqual([], self.pause.calls)
        self.assertEqual([(A0, 0.0)], self.playback.starts)
        self.assertEqual([], self.timers(GAP))

    def test_unchecked_during_speech_resumes_at_once_without_5s_timer(self) -> None:
        self.speak_after_gap(A0, A1)
        self.player.apply_prefs(Prefs(pause_others=False))
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)
        self.player.stop()
        self.assertEqual([], self.timers(RESUME))
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    def test_unchecked_during_5s_after_speech_resumes_once_and_removes_timer(self) -> None:
        self.speak_after_gap(A0, A1)
        self.player.stop()
        timer_id = self.timers(RESUME)[0][0]
        self.player.apply_prefs(Prefs(pause_others=False))
        self.assertIn(timer_id, self.removed())
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)
        self.player.apply_prefs(Prefs(pause_others=False))
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    def test_unchecked_during_gap_sounds_at_once_and_resumes(self) -> None:
        self.start_with(A0, A1)
        self.pause.answer(True)
        gap_id = self.timers(GAP)[0][0]
        self.assertEqual([], self.playback.played)
        self.player.apply_prefs(Prefs(pause_others=False))
        self.assertIn(gap_id, self.removed())
        self.assertEqual([(A0, 0.0)], self.playback.starts)
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    def test_unchecked_while_answer_pending_resumes_on_answer_without_gap(self) -> None:
        self.start_with(A0, A1)
        self.player.apply_prefs(Prefs(pause_others=False))
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.assertEqual([], self.playback.played)
        self.pause.answer(True)
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)
        self.assertEqual([], self.timers(GAP))
        self.assertEqual([(A0, 0.0)], self.playback.starts)

    def test_unchecked_while_answer_pending_and_speech_stopped_resumes_on_answer(self) -> None:
        self.start_with(A0, A1)
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.player.toggle_play_pause()
        self.player.apply_prefs(Prefs(pause_others=False))
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.pause.answer(True)
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)
        self.assertEqual([], self.timers(RESUME))
        self.assertEqual([], self.timers(GAP))

    def test_checked_during_speech_pauses_from_next_speech_start(self) -> None:
        self.player.apply_prefs(Prefs(pause_others=False))
        self.start_with(A0, A1)
        self.assertEqual([(A0, 0.0)], self.playback.starts)
        self.player.apply_prefs(Prefs(pause_others=True))
        self.assertEqual([], self.pause.calls)
        self.player.stop()
        self.assertEqual([], self.pause.calls)
        self.assertEqual([], self.timers(RESUME))
        self.player.play_message(self.player._queue.messages[0])
        self.assertEqual(["pause_playing"], self.pause.calls)

    def test_unchecked_during_hold_with_answer_pending_resumes_on_answer(self) -> None:
        self.player.start()
        self.player.hold()
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.player.apply_prefs(Prefs(pause_others=False))
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.pause.answer(True)
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)
        self.assertEqual([], self.timers(GAP))
        self.assertEqual([], self.timers(RESUME))

    def test_shutdown_after_unchecked_resumes_again_and_stops(self) -> None:
        self.speak_after_gap(A0, A1)
        self.player.apply_prefs(Prefs(pause_others=False))
        self.player.shutdown()
        self.assertEqual(["pause_playing", "resume", "resume", "stop"], self.pause.calls)

    def test_on_off_on_before_answer_gives_normal_gap(self) -> None:
        self.start_with(A0, A1)
        self.player.apply_prefs(Prefs(pause_others=False))
        self.player.apply_prefs(Prefs(pause_others=True))
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.pause.answer(True)
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.assertEqual(1, len(self.timers(GAP)))
        self.assertEqual([], self.playback.played)
        self.fire(GAP)
        self.assertEqual([(A0, 0.0)], self.playback.starts)

    def test_same_value_changes_nothing(self) -> None:
        self.speak_after_gap(A0, A1)
        self.player.apply_prefs(Prefs(pause_others=True))
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.assertEqual([], self.removed())

    def test_end_of_last_message_resumes_after_5s(self) -> None:
        self.speak_after_gap(A0)
        self.finish()
        self.end_by_count()
        self.assertEqual("idle", self.state().status)
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.fire(RESUME)
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    def test_new_answer_within_5s_sounds_at_once_without_new_pause(self) -> None:
        self.speak_after_gap(A0)
        self.finish()
        self.end_by_count()
        self.arrive(B0)
        self.assertEqual([A0, B0], self.playback.played)
        self.assertIn(self.timers(RESUME)[0][0], self.removed())
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.assertEqual(1, len(self.timers(GAP)))

    def test_stop_button_resumes_after_5s(self) -> None:
        self.speak_after_gap(A0, B0)
        self.player.stop()
        self.fire(RESUME)
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    def test_row_click_while_speaking_sounds_at_once_others_stay_paused(self) -> None:
        self.speak_after_gap(A0, B0)
        self.player.play_message(self.player._queue.messages[1])
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertEqual((B0, 0.0), self.playback.starts[-1])
        self.assertEqual([], self.timers(RESUME))
        self.assertEqual(["pause_playing"], self.pause.calls)

    def test_row_click_while_user_paused_sounds_at_once_without_new_pause(self) -> None:
        self.speak_after_gap(A0, B0)
        self.player.toggle_play_pause()
        self.player.play_message(self.player._queue.messages[1])
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertEqual((B0, 0.0), self.playback.starts[-1])
        self.assertEqual([], self.timers(RESUME))
        self.assertEqual(["pause_playing"], self.pause.calls)

    def test_row_click_within_5s_after_stop_sounds_at_once_without_new_pause(self) -> None:
        self.speak_after_gap(A0, B0)
        self.player.stop()
        self.player.play_message(self.player._queue.messages[1])
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertEqual((B0, 0.0), self.playback.starts[-1])
        self.assertIn(self.timers(RESUME)[0][0], self.removed())
        self.assertEqual(["pause_playing"], self.pause.calls)

    def test_speech_after_resume_pauses_again(self) -> None:
        self.speak_after_gap(A0, A1)
        self.player.stop()
        self.fire(RESUME)
        self.player.play_message(self.player._queue.messages[0])
        self.assertEqual(["pause_playing", "resume", "pause_playing"], self.pause.calls)

    def test_nothing_held_no_resume_timer(self) -> None:
        self.start_with(A0, A1)
        self.pause.answer(False)
        self.player.stop()
        self.assertEqual([], self.timers(RESUME))

    def test_waiting_for_sentence_of_growing_message_keeps_others_paused(self) -> None:
        self.speak_after_gap(A0)
        self.finish()
        self.assertEqual("playing", self.state().status)
        self.assertEqual([], self.timers(RESUME))
        self.arrive(A1)
        self.assertEqual([A0, A1], self.playback.played)
        self.assertEqual(["pause_playing"], self.pause.calls)

    def test_speech_stops_before_answer_then_answer_starts_resume_timer(self) -> None:
        self.start_with(A0, A1)
        self.player.stop()
        self.assertEqual([], self.timers(RESUME))
        self.pause.answer(True)
        self.assertEqual([], self.timers(GAP))
        self.fire(RESUME)
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    def test_speech_restarts_before_answer_no_second_pause(self) -> None:
        self.start_with(A0, A1)
        self.player.toggle_play_pause()
        self.player.toggle_play_pause()
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.assertEqual([], self.playback.played)
        self.pause.answer(False)
        self.assertEqual([A0], self.playback.played)
        self.assertEqual([], self.timers(RESUME))

    # Удержание (контракт (10)): свой текст ставит других на паузу тем же путём, без тишины до речи.

    def test_hold_while_playing_does_not_pause_again(self) -> None:
        self.speak_after_gap(A0, B0)
        self.player.hold()
        self.assertEqual("paused", self.state().status)
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.assertEqual([], self.timers(RESUME))
        self.player.release()
        self.fire(RESUME)
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    def test_hold_when_idle_pauses_once_without_gap(self) -> None:
        self.player.start()
        self.player.hold()
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.pause.answer(True)
        self.assertEqual([], self.timers(GAP))
        self.player.release()
        self.fire(RESUME)
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    # Пауза своего текста (keep_others): TextSpeaker отпускает плеер, но другие стоят.

    def test_keep_others_keeps_others_paused_after_release(self) -> None:
        self.player.start()
        self.player.hold()
        self.pause.answer(True)
        self.player.keep_others(True)  # свой текст на ⏸: TextSpeaker — до release
        self.player.release()
        self.assertEqual([], self.timers(RESUME))
        self.player.hold()  # ▶ своего текста: hold, затем keep_others(False)
        self.player.keep_others(False)
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.player.release()  # текст доиграл
        self.fire(RESUME)
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    def test_keep_others_off_while_released_resumes_after_gap(self) -> None:
        self.player.start()
        self.player.hold()
        self.pause.answer(True)
        self.player.keep_others(True)
        self.player.release()
        self.player.keep_others(False)  # текст на паузе изменили или стёрли
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.fire(RESUME)
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    def test_keep_others_with_nobody_held_no_second_pause(self) -> None:
        """Никто не встал (pause.holding пуст): ⏸ своего текста не ставит других на паузу
        заново — после ответа пользователь мог сам включить музыку."""
        self.player.start()
        self.player.hold()
        self.pause.answer(False)
        self.player.keep_others(True)
        self.player.release()
        self.player.hold()
        self.player.keep_others(False)
        self.assertEqual(["pause_playing"], self.pause.calls)

    def test_keep_others_cleared_when_player_plays_then_stop_resumes_after_gap(self) -> None:
        self.player.start()
        self.player.hold()
        self.pause.answer(True)
        self.player.keep_others(True)
        self.player.release()
        self.arrive(A0)  # свой текст на паузе, плеер сам начал ответ
        self.assertEqual("playing", self.state().status)
        self.assertEqual([], self.timers(GAP))  # другие уже стоят: тишины до речи нет
        self.assertEqual([A0], self.playback.played)
        self.player.stop()
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.fire(RESUME)
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    def test_open_text_pause_is_not_user_pause_others_resume_after_gap(self) -> None:
        self.speak_after_gap(A0, A1)
        self.player.open_text()
        self.assertEqual("paused", self.state().status)
        self.fire(RESUME)
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    def test_open_text_after_user_pause_resumes_others_after_gap(self) -> None:
        self.speak_after_gap(A0, A1)
        self.player.toggle_play_pause()
        self.assertEqual([], self.timers(RESUME))
        self.player.open_text()
        self.fire(RESUME)
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    def test_shutdown_resumes_at_once_and_stops(self) -> None:
        self.speak_after_gap(A0)
        self.player.shutdown()
        self.assertEqual(["pause_playing", "resume", "stop"], self.pause.calls)
        self.assertEqual([], self.timers(RESUME))

    def test_shutdown_removes_resume_timer(self) -> None:
        self.speak_after_gap(A0, A1)
        self.player.stop()
        self.player.shutdown()
        self.assertIn(self.timers(RESUME)[0][0], self.removed())
        self.assertEqual(["pause_playing", "resume", "stop"], self.pause.calls)

    def test_shutdown_removes_gap_timer(self) -> None:
        self.start_with(A0)
        self.pause.answer(True)
        self.player.shutdown()
        self.assertIn(self.timers(GAP)[0][0], self.removed())
        self.assertEqual([], self.playback.played)

    def test_without_pause_sound_at_once(self) -> None:
        self.player = Player(self.runtime, None, sessions=Sessions(self.runtime / "s2.json"),
                             daemon_queue=self.daemon, daemon_settings=self.settings)
        self.player.add_session("S", "/w/proj")
        self.player.select_session("S")
        self.playback = self.player._playback
        self.start_with(A0)
        self.assertEqual([A0], self.playback.played)
        self.player.toggle_play_pause()
        self.player.shutdown()
        self.glib.timeout_add.assert_not_called()


class PlayerMprisTest(PlayerCase):
    """Сквозной: настоящий MprisPause и поддельный плеер на Gio.TestDBus; таймеры плеера —
    мок GLib, шина — настоящий цикл GLib."""

    def setUp(self) -> None:
        super().setUp()
        self.bus = FakeBus()
        self.addCleanup(self.bus.down)
        self.other = FakePlayer(self.bus, "video", "Playing")
        pause = MprisPause(self.bus.connect())
        self.player = Player(self.runtime, None, pause=pause,
                             sessions=Sessions(self.runtime / "sessions.json"),
                             daemon_queue=self.daemon, daemon_settings=self.settings)
        self.addCleanup(self.player.shutdown)
        self.player.add_session("S", "/w/proj")
        self.player.select_session("S")
        self.playback = self.player._playback

    def spin_until(self, predicate: Callable[[], bool]) -> None:
        context = GLib.MainContext.default()
        deadline = time.monotonic() + 5.0
        while not predicate():
            self.assertLess(time.monotonic(), deadline, "не дождался")
            if not context.iteration(False):
                time.sleep(0.005)

    def fire_last(self, kind: str) -> None:
        call = [c for c in self.glib.timeout_add.call_args_list
                if c.args[1].__name__ == kind][-1]
        call.args[1]()

    def test_other_paused_at_start_and_playing_again_after_gap(self) -> None:
        self.start_with(A0)
        self.spin_until(lambda: self.other.status == "Paused")
        self.spin_until(lambda: self.glib.timeout_add.called)
        self.assertEqual([], self.playback.played)
        self.fire_last(GAP)
        self.assertEqual([A0], self.playback.played)
        self.finish()
        self.end_by_count()
        self.assertEqual("idle", self.state().status)
        self.fire_last(RESUME)
        self.spin_until(lambda: self.other.status == "Playing")
        self.assertEqual(["Pause", "Play"], self.other.calls)


class PlayerHoldTest(PlayerCase):
    """Удержание (контракт (10)): пока звучит свой текст, главный плеер на паузе и сам
    ничего не начинает; release статус не меняет."""

    def test_hold_while_playing_pauses_at_position(self) -> None:
        self.start_with(A0, B0)
        self.playback.at = 0.2
        self.player.hold()
        state = self.state()
        self.assertEqual("paused", state.status)
        self.assertAlmostEqual(0.2, state.position_s)
        self.assertIsNone(self.playback.playing)
        self.assertEqual(self.states[-1], state)

    def test_hold_when_idle_keeps_status(self) -> None:
        self.player.start()
        self.player.hold()
        self.assertEqual("idle", self.state().status)

    def test_new_message_in_idle_does_not_start_while_held(self) -> None:
        self.player.start()
        self.player.hold()
        self.arrive(A0)
        self.assertEqual("idle", self.state().status)
        self.assertEqual([], self.playback.played)

    def test_message_end_does_not_advance_while_held(self) -> None:
        self.start_with(A0, B0)
        self.player.hold()
        self.player.toggle_play_pause()  # пользователь сам продолжил главный
        self.end_by_count()
        self.finish()
        state = self.state()
        self.assertEqual(("stopped", "bb"), (state.status, self.task()))
        self.assertEqual(0.0, state.position_s)
        self.assertEqual([A0, A0], self.playback.played[:2])
        self.assertNotIn(B0, self.playback.played)

    def test_release_keeps_paused(self) -> None:
        self.start_with(A0, B0)
        self.player.hold()
        count = len(self.states)
        self.player.release()
        self.assertEqual("paused", self.state().status)
        self.assertEqual(count + 1, len(self.states))
        self.assertEqual([A0], self.playback.played)

    def test_new_message_after_release_starts_in_idle(self) -> None:
        self.player.start()
        self.player.hold()
        self.player.release()
        self.arrive(A0)
        self.assertEqual("playing", self.state().status)

    def test_user_commands_work_while_held(self) -> None:
        self.start_with(A0, B0)
        self.player.hold()
        self.player.toggle_play_pause()
        self.assertEqual("playing", self.state().status)


class PlayerTextScreenTest(PlayerCase):
    """Экран своего текста (open_text/close_text) — как переход в другую сессию: главный
    плеер на паузе и сам ничего не начинает, даже когда свой текст молчит; возврат — та же
    активная сессия на той же позиции, статус не меняется."""

    def test_open_while_playing_pauses_at_position(self) -> None:
        self.start_with(A0, B0)
        self.playback.at = 0.2
        self.player.open_text()
        state = self.state()
        self.assertEqual("paused", state.status)
        self.assertAlmostEqual(0.2, state.position_s)
        self.assertIsNone(self.playback.playing)
        self.assertEqual(self.states[-1], state)

    def test_new_message_does_not_start_while_open_and_text_silent(self) -> None:
        self.player.start()
        self.player.open_text()
        self.arrive(A0)
        self.assertEqual("idle", self.state().status)
        self.assertEqual([], self.playback.played)

    def test_release_of_own_text_does_not_start_while_open(self) -> None:
        self.player.start()
        self.player.open_text()
        self.player.hold()
        self.player.release()
        self.arrive(A0)
        self.assertEqual("idle", self.state().status)

    def test_close_keeps_active_session_and_position(self) -> None:
        self.start_with(A0, B0)
        self.playback.at = 0.2
        active = self.state().active
        self.player.open_text()
        self.player.close_text()
        state = self.state()
        self.assertIsNotNone(active)
        self.assertEqual(active, state.active)
        self.assertEqual("paused", state.status)
        self.assertAlmostEqual(0.2, state.position_s)

    def test_new_message_after_close_starts_in_idle(self) -> None:
        self.player.start()
        self.player.open_text()
        self.player.close_text()
        self.arrive(A0)
        self.assertEqual("playing", self.state().status)


class PlayerDictationTest(PlayerCase):
    """Ворота диктовки (DictationGate, gap_ms=0: открываются сразу с концом диктовки): пока
    закрыты, звук плеера молчит, статус playing; открылись — с начала прерванного
    предложения. Новый звук за закрытыми воротами не начинается."""

    def setUp(self) -> None:
        super().setUp()
        self.gate = DictationGate(gap_ms=0)
        self.pause = FakePause()
        ids = iter(range(100, 1000))
        self.glib.timeout_add.side_effect = lambda ms, callback, *data: next(ids)
        self.player = Player(self.runtime, None, pause=self.pause,
                             sessions=Sessions(self.runtime / "sessions.json"),
                             daemon_queue=self.daemon, daemon_settings=self.settings,
                             dictation=self.gate)
        self.player.add_session("S", "/w/proj")
        self.player.select_session("S")
        self.playback = self.player._playback
        self.player.on_change = self.states.append

    def dictate(self) -> None:
        """Диктовка началась. Плеер уже звучал для других — её pause_playing (играющих на паузу)
        отвечен: никто не играл; иначе ответ на паузу начала речи даёт тест."""
        pending, spoke = len(self.pause._done), self.player._spoke
        self.gate.set_dictating(True)
        if len(self.pause._done) > pending and spoke:
            self.pause.answer(False)

    def test_apply_prefs_sets_gate_gap_ms(self) -> None:
        self.player.apply_prefs(Prefs(dictation_gap_ms=4500))
        self.assertEqual(4500, self.gate.gap_ms)

    def test_apply_prefs_gap_ms_does_not_touch_gate(self) -> None:
        self.player.apply_prefs(Prefs(gap_ms=1200))
        self.assertEqual(Prefs().dictation_gap_ms, self.gate.gap_ms)

    def sounding_second_sentence(self) -> None:
        """Ответ A0 A1 звучит без паузы других (никто не встал): A1 с 0.5 с, в нём 0.2 с."""
        self.start_with(A0, A1)
        self.pause.answer(False)
        self.finish()
        self.assertEqual([(A0, 0.0), (A1, 0.0)], self.playback.starts)
        self.playback.at = 0.2

    def test_close_while_sounding_stops_at_sentence_start_still_playing(self) -> None:
        self.sounding_second_sentence()
        stops = self.playback.stops
        self.dictate()
        state = self.state()
        self.assertGreater(self.playback.stops, stops)
        self.assertIsNone(self.playback.playing)
        self.assertEqual("playing", state.status)
        self.assertAlmostEqual(0.5, state.position_s)
        self.assertEqual(self.states[-1], state)

    def test_open_plays_interrupted_sentence_from_its_start(self) -> None:
        self.sounding_second_sentence()
        self.dictate()
        self.gate.set_dictating(False)
        self.assertEqual([(A0, 0.0), (A1, 0.0), (A1, 0.0)], self.playback.starts)
        self.assertEqual("playing", self.state().status)

    def test_pause_while_closed_stays_paused_after_open_then_play_from_sentence(self) -> None:
        self.sounding_second_sentence()
        self.dictate()
        self.player.toggle_play_pause()
        self.assertEqual("paused", self.state().status)
        self.assertAlmostEqual(0.5, self.state().position_s)
        self.gate.set_dictating(False)
        self.assertEqual("paused", self.state().status)
        self.assertEqual(2, len(self.playback.starts))
        self.player.toggle_play_pause()  # ▶ — пауза пользователя держала других: новой паузы нет,
        # вторая pause_playing — от начала диктовки
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)
        self.assertEqual([(A1, 0.0)], self.playback.starts[2:])

    def test_seek_while_closed_plays_from_new_position_after_open(self) -> None:
        self.sounding_second_sentence()
        self.dictate()
        self.player.seek(0.3)
        self.assertEqual(("playing", 2), (self.state().status, len(self.playback.starts)))
        self.assertAlmostEqual(0.3, self.state().position_s)
        self.gate.set_dictating(False)
        name, start = self.playback.starts[-1]
        self.assertEqual((3, A0), (len(self.playback.starts), name))
        self.assertAlmostEqual(0.3, start)

    def test_hold_while_closed_pauses_at_sentence_start_and_open_stays_silent(self) -> None:
        self.sounding_second_sentence()
        self.dictate()
        self.player.hold()
        self.assertEqual("paused", self.state().status)
        self.assertAlmostEqual(0.5, self.state().position_s)
        self.gate.set_dictating(False)
        self.assertEqual("paused", self.state().status)
        self.assertEqual(2, len(self.playback.starts))

    def test_play_while_still_closed_waits_for_open(self) -> None:
        self.sounding_second_sentence()
        self.dictate()
        self.player.toggle_play_pause()
        self.player.toggle_play_pause()
        # за закрытыми воротами для других плеер звучит: ⏸ и ▶ новой паузы не ставят (вторая —
        # от начала диктовки)
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)
        self.assertEqual("playing", self.state().status)
        self.assertEqual(2, len(self.playback.starts))
        self.gate.set_dictating(False)
        self.assertEqual([(A1, 0.0)], self.playback.starts[2:])

    def test_new_message_starting_by_itself_waits_for_open(self) -> None:
        self.player.start()
        self.dictate()
        self.arrive(A0)
        self.pause.answer(False)
        self.assertEqual(("playing", "aa"), (self.state().status, self.task()))
        self.assertEqual([], self.playback.played)
        self.gate.set_dictating(False)
        self.assertEqual([(A0, 0.0)], self.playback.starts)

    def test_click_other_row_while_closed_plays_after_open(self) -> None:
        self.start_with(A0, B0)
        self.pause.answer(False)
        self.dictate()
        self.player.play_message(self.state().messages[1])
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertEqual([A0], self.playback.played)
        self.gate.set_dictating(False)
        self.assertEqual([(A0, 0.0), (B0, 0.0)], self.playback.starts)

    def test_next_sentence_of_growing_message_waits_for_open(self) -> None:
        self.player.start()
        self.arrive(A0)
        self.pause.answer(False)
        self.finish()  # ждём следующее предложение: playing без звука
        self.dictate()
        self.arrive(A1)
        self.assertEqual([A0], self.playback.played)
        self.gate.set_dictating(False)
        self.assertEqual([(A0, 0.0), (A1, 0.0)], self.playback.starts)

    def test_others_stay_paused_while_closed(self) -> None:
        self.start_with(A0, A1)
        self.pause.answer(True)
        self.player._gap_over()
        self.assertEqual([A0], self.playback.played)
        self.dictate()
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)
        self.assertNotIn("_resume_others",
                         [c.args[1].__name__ for c in self.glib.timeout_add.call_args_list])
        self.gate.set_dictating(False)
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)
        self.assertEqual([A0, A0], self.playback.played)

    def resume_timers(self) -> list[Callable[[], bool]]:
        """Колбэки таймеров продолжения других (RESUME), в порядке постановки."""
        return [c.args[1] for c in self.glib.timeout_add.call_args_list
                if c.args[1].__name__ == RESUME]

    def test_dictation_in_idle_pauses_others_and_resume_after_gap_when_open(self) -> None:
        self.player.start()
        self.dictate()
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.pause.answer(True)
        self.assertEqual([], self.glib.timeout_add.call_args_list)  # ни тишины до речи, ни продолжения
        self.gate.set_dictating(False)
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.assertEqual([(RESUME, 3000)], [(c.args[1].__name__, c.args[0])
                                            for c in self.glib.timeout_add.call_args_list])
        self.resume_timers()[-1]()
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    def test_dictation_in_paused_by_text_screen_pauses_others(self) -> None:
        self.sounding_second_sentence()
        self.player.open_text()
        self.assertEqual("paused", self.state().status)
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.dictate()
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)

    def test_dictation_in_user_pause_pauses_playing_others_and_no_resume(self) -> None:
        self.start_with(A0, A1)
        self.pause.answer(True)
        self.player._gap_over()
        self.player.toggle_play_pause()
        self.gate.set_dictating(True)  # пауза пользователя, музыку включили руками — и её на паузу
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)
        self.pause.answer(True)
        self.gate.set_dictating(False)
        self.assertEqual([], self.resume_timers())

    def test_dictation_during_speech_resume_after_speech_ends(self) -> None:
        self.start_with(A0, A1)
        self.pause.answer(True)
        self.player._gap_over()
        self.dictate()
        self.gate.set_dictating(False)
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)
        self.assertEqual([A0, A0], self.playback.played)
        self.assertEqual([], self.resume_timers())
        self.finish()
        self.assertEqual([A0, A0, A1], self.playback.played)
        self.end_by_count()
        self.finish()
        self.assertEqual("idle", self.state().status)
        self.assertEqual(1, len(self.resume_timers()))
        self.resume_timers()[-1]()
        self.assertEqual(["pause_playing", "pause_playing", "resume"], self.pause.calls)

    def test_pause_during_dictation_others_stay_paused_until_stop(self) -> None:
        self.start_with(A0, A1)
        self.pause.answer(True)
        self.player._gap_over()
        self.dictate()
        self.player.toggle_play_pause()
        self.assertEqual("paused", self.state().status)
        self.assertEqual([], self.resume_timers())
        self.gate.set_dictating(False)
        self.assertEqual([], self.resume_timers())
        self.player.stop()
        self.assertEqual(1, len(self.resume_timers()))
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)
        self.resume_timers()[-1]()
        self.assertEqual(["pause_playing", "pause_playing", "resume"], self.pause.calls)

    def test_new_message_during_dictation_sounds_after_open_others_wait_for_its_end(self) -> None:
        """Озвучка, начатая за воротами, — та же речь для других: второй паузы и тишины до
        речи нет, звук с открытием ворот, другие ждут конца озвучки."""
        self.player.start()
        self.dictate()
        self.pause.answer(True)
        self.arrive(A0)
        self.assertEqual([], self.playback.played)
        self.gate.set_dictating(False)
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.assertEqual([(A0, 0.0)], self.playback.starts)
        self.assertEqual([], self.glib.timeout_add.call_args_list)
        self.end_by_count()
        self.finish()
        self.assertEqual(1, len(self.resume_timers()))

    def test_gate_quiet_period_keeps_others_paused_then_resume_after_gap(self) -> None:
        """Тишина ворот после отпускания (gap_ms ворот > 0) для других — ещё речь: таймер
        продолжения ставится только по открытию ворот, продолжение — ещё через gap_ms плеера."""
        patcher = mock.patch("tts_player.dictation_gate.GLib")
        gate_glib = patcher.start()
        self.addCleanup(patcher.stop)
        gate_glib.timeout_add.return_value = 7
        self.gate.gap_ms = 2000
        self.player.start()
        self.dictate()
        self.pause.answer(True)
        self.gate.set_dictating(False)
        self.assertTrue(self.gate.closed())
        self.assertEqual([], self.resume_timers())
        ms, gate_over = gate_glib.timeout_add.call_args.args
        self.assertEqual(2000, ms)
        gate_over()
        self.assertFalse(self.gate.closed())
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.assertEqual(1, len(self.resume_timers()))
        self.resume_timers()[-1]()
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    def test_pause_others_unchecked_during_dictation_releases_at_once(self) -> None:
        self.player.start()
        self.dictate()
        self.pause.answer(True)
        self.player.apply_prefs(Prefs(pause_others=False))
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)
        self.gate.set_dictating(False)
        self.assertEqual([], self.resume_timers())
        self.assertEqual(["pause_playing", "resume"], self.pause.calls)

    def test_pause_others_off_dictation_does_not_pause_others(self) -> None:
        self.player.apply_prefs(Prefs(pause_others=False))
        self.player.start()
        self.dictate()
        self.gate.set_dictating(False)
        self.assertEqual([], self.pause.calls)

    def test_close_during_output_retry_cancels_retry_and_replays_sentence_after_open(self) -> None:
        self.sounding_second_sentence()
        self.playback.fail("no output", True)
        self.dictate()
        self.glib.source_remove.assert_any_call(42)
        self.assertAlmostEqual(0.5, self.state().position_s)
        self.gate.set_dictating(False)
        self.assertEqual([(A1, 0.0)], self.playback.starts[2:])

    def test_after_shutdown_gate_change_does_nothing(self) -> None:
        self.sounding_second_sentence()
        self.player.shutdown()
        stops, count = self.playback.stops, len(self.states)
        self.dictate()
        self.gate.set_dictating(False)
        self.assertEqual((stops, count, 2), (self.playback.stops, len(self.states),
                                             len(self.playback.starts)))


class PlayerStopTest(PlayerCase):
    """Кнопка ⏹ (Player.stop): звук стоп, текущего нет, idle; сам играет ответ
    новее остановленного, а остановленный — нет, пока не начата дорожка."""
    B1 = "1000000000000000006_bb_tts_queue_S_bb_s1.wav"

    def test_stop_while_playing_halts_and_drops_cursor(self) -> None:
        self.start_with(A0)
        self.player.stop()
        state = self.states[-1]
        self.assertEqual(("idle", None, 0.0), (state.status, state.current, state.position_s))
        self.assertIsNone(self.playback.playing)

    def test_stop_without_current_changes_nothing(self) -> None:
        self.player.start()
        count = len(self.states)
        self.player.stop()
        self.assertEqual(count, len(self.states))

    def test_stop_marks_started_complete_message_heard(self) -> None:
        self.start_with(A0)
        self.end_by_count()
        self.player.stop()
        self.assertTrue(self.state().messages[0].heard)

    def test_stop_keeps_growing_message_unheard(self) -> None:
        self.start_with(A0)
        self.player.stop()
        self.assertFalse(self.state().messages[0].heard)

    def test_after_stop_on_pause_new_answer_plays_by_itself(self) -> None:
        self.start_with(A0)
        self.end_by_count()
        self.player.toggle_play_pause()
        self.player.stop()
        self.arrive(B0)
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))

    def test_stopped_growing_message_does_not_restart_on_its_next_sentence(self) -> None:
        self.start_with(A0)
        self.player.stop()
        self.arrive(A1)
        state = self.state()
        self.assertEqual(("idle", None), (state.status, state.current))
        self.assertEqual([A0], self.playback.played)
        self.assertEqual(2, len(state.messages[0].sentences))
        self.arrive(C0)
        self.assertEqual(("playing", "cc"), (self.state().status, self.task()))

    def test_newer_growing_message_starts_on_its_next_sentence(self) -> None:
        self.start_with(A0, B0)
        self.player.stop()
        self.arrive(self.B1)
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertEqual([A0, B0], self.playback.played)

    def test_play_after_stop_starts_last_and_it_keeps_growing(self) -> None:
        self.start_with(A0)
        self.player.stop()
        self.player.toggle_play_pause()
        self.assertEqual(("playing", "aa"), (self.state().status, self.task()))
        self.finish()
        self.arrive(A1)
        self.assertEqual([A0, A0, A1], self.playback.played)

    def test_stop_while_own_text_holds_starts_nothing_until_release(self) -> None:
        self.start_with(A0, B0)
        self.player.hold()
        self.player.stop()
        self.arrive(self.B1)
        self.assertEqual(("idle", None), (self.state().status, self.state().current))
        self.player.release()
        self.assertEqual("idle", self.state().status)
        self.arrive(C0)
        self.assertEqual(("playing", "cc"), (self.state().status, self.task()))

    def test_stop_trims_queue_to_tail(self) -> None:
        self.start_with(A0, B0, C0)
        self.end_by_count("cc")
        self.player.toggle_play_pause()
        self.player.apply_prefs(Prefs(tail=1))
        self.assertEqual(3, len(self.state().messages))
        self.player.stop()
        self.assertEqual(["cc"], [self.task_of(m) for m in self.state().messages])


class PlayerHookTasksTest(PlayerCase):
    """Задача хука → задача демону и сообщение с текстом (контракты (12), (13))."""

    def hook_task(self, hook_id: str = "h1", text: str = "четыре") -> HookTask:
        fields = {"id": hook_id, "timestamp": 5.0, "session_id": "S", "project": "/w/proj",
                  "text": text, "persona": "p", "speed": 1.0, "speed_method": "tempo",
                  "voice_sherpa": "v"}
        return HookTask(hook_id, 5.0, "S", "/w/proj", text, "p", 1.0, fields)

    def manual(self) -> None:
        """Как PlayerPrefsTest.manual: плеер сам ничего не начинает."""
        self.player._starts_by_itself = lambda: False

    def test_hook_task_goes_to_daemon_as_is_and_message_appears_with_text(self) -> None:
        task = self.hook_task()
        self.daemon.ids.append("aa")
        self.player._on_hook_task(task)
        self.assertEqual([task.fields], self.daemon.puts)
        state = self.states[-1]
        [message] = state.messages
        self.assertEqual(("S", "/w/proj", "четыре", "p", 1.0, {"aa"}, [], 5.0, True),
                         (message.session_id, message.project, message.text, message.persona,
                          message.speed, message.task_ids, message.sentences,
                          message.received_at, message.sent))
        self.assertEqual(([0.0], "idle"), (state.lengths, state.status))

    def test_message_without_sentences_can_be_clicked(self) -> None:
        self.manual()
        self.announce("aa")
        message = self.state().messages[0]
        self.player.play_message(message)
        self.assertEqual(("playing", message), (self.state().status, self.state().current))

    def test_play_of_message_without_sentences_waits_for_them(self) -> None:
        self.player.start()
        self.manual()
        self.announce("aa")
        self.player.toggle_play_pause()
        self.assertEqual(("playing", 0.0, []),
                         (self.state().status, self.state().length_s, self.playback.played))
        self.arrive(A0)
        self.assertEqual([A0], self.playback.played)

    def test_logs_task_line(self) -> None:
        self.daemon.ids.append("aa")
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.player._on_hook_task(self.hook_task("t1", "четыре"))
        self.assertIn("task t1 S 6 chars", [r.getMessage() for r in logs.records])

    def test_put_failure_marks_message_not_sent_with_hook_id_and_text(self) -> None:
        text = "x" * 79 + "yz"
        with self.assertLogs("tts_player.player", "WARNING") as logs:
            self.player._on_hook_task(self.hook_task("h9", text))
        [message] = self.state().messages
        self.assertEqual((False, set()), (message.sent, message.task_ids))
        self.assertIn("h9", logs.output[0])
        self.assertIn("x" * 79 + "y", logs.output[0])
        self.assertNotIn("yz", logs.output[0])

    def test_sentences_with_task_id_join_message_and_play(self) -> None:
        self.player.start()
        self.announce("aa")
        self.assertEqual([], self.playback.played)
        self.arrive(A0)
        self.assertEqual([A0], self.playback.played)
        self.assertEqual([self.path(A0)], [s.path for s in self.state().messages[0].sentences])

    def test_unknown_and_foreign_task_sentences_are_deleted(self) -> None:
        self.player.start()
        unknown = "1000000000000000001_unknown_tts_queue_S_aa_s0.wav"
        foreign = "1000000000000000002_beef_tts_queue_S_aa_s0.wav"
        for name in (unknown, foreign):
            path = self.store_dir / name
            write_wav(path, SECONDS)
            match = NAME_PATTERN.match(name)
            with self.assertLogs("tts_player.queue", "WARNING"):
                self.player._on_sentence(Sentence(int(match["recv_ns"]), match["task_id"], "S",
                                                  "aa", 0, path))
            self.assertFalse(path.exists())
        self.assertEqual(([], []), (self.state().messages, self.playback.played))

    def test_start_takes_existing_hook_tasks_into_daemon(self) -> None:
        queue_dir = self.runtime / "hook-queue"
        queue_dir.mkdir()
        (queue_dir / "1.json").write_text('{"id": "z", "session_id": "S", "text": "xy"}')
        sessions = Sessions(self.runtime / "sessions.json")
        sessions.load()  # S из setUp
        player = Player(self.runtime, None, hook_tasks_dir=queue_dir,
                        sessions=sessions,
                        daemon_queue=self.daemon, daemon_settings=self.settings)
        self.daemon.ids.append("aa")
        player.start()
        player.shutdown()
        self.assertEqual([{"id": "z", "session_id": "S", "text": "xy"}], self.daemon.puts)
        self.assertEqual([], list(queue_dir.iterdir()))

    def test_add_and_remove_session_change_sessions_json_and_log(self) -> None:
        path = self.runtime / "sessions.json"
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.player.add_session("u1", "/p/TTSReader")
        self.assertIn("session add u1", "\n".join(logs.output))
        data = json.loads(path.read_text())
        self.assertEqual(("u1", [{"id": "S", "project": "proj"},
                                {"id": "u1", "project": "TTSReader"}]),
                         (data["active"], data["sessions"]))
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.player.remove_session("u1")
        self.assertIn("session remove u1", "\n".join(logs.output))
        self.assertEqual([{"id": "S", "project": "proj"}],
                         json.loads(path.read_text())["sessions"])

    def test_start_takes_control_before_hook_tasks(self) -> None:
        control_dir = self.runtime / "tts-player" / "control"
        control_dir.mkdir(parents=True)
        (control_dir / "1.json").write_text('{"op": "add", "session": "u1", "cwd": "/p/X"}')
        queue_dir = self.runtime / "hook-queue"
        queue_dir.mkdir()
        (queue_dir / "1.json").write_text('{"id": "z", "session_id": "u1", "text": "xy"}')
        player = Player(self.runtime, None, hook_tasks_dir=queue_dir,
                        sessions=Sessions(self.runtime / "sessions2.json"),
                        control_dir=control_dir,
                        daemon_queue=self.daemon, daemon_settings=self.settings)
        self.addCleanup(player.shutdown)
        with self.assertLogs("tts_player.player", "INFO") as logs:
            player.start()
        self.assertNotIn("dropped", "\n".join(logs.output))
        self.assertEqual(["xy"], [m.text for m in player._queues["u1"].messages])
        self.assertEqual([], list(control_dir.iterdir()))

    def test_duplicate_add_and_unknown_remove_are_not_logged(self) -> None:
        self.player.add_session("u1", "/p/X")
        with self.assertNoLogs("tts_player.player", "INFO"):
            self.player.add_session("u1", "/p/X")
            self.player.remove_session("nope")

    def test_shutdown_stops_control_monitor(self) -> None:
        control_dir = self.runtime / "tts-player" / "control"
        player = Player(self.runtime, None,
                        sessions=Sessions(self.runtime / "sessions2.json"),
                        control_dir=control_dir,
                        daemon_queue=self.daemon, daemon_settings=self.settings)
        player.start()
        (control_dir / "1.json").write_text('{"op": "add", "session": "u1", "cwd": "/p/X"}')
        self.spin_real(lambda: not (control_dir / "1.json").exists())
        self.assertFalse((control_dir / "1.json").exists())
        player.shutdown()
        (control_dir / "2.json").write_text('{"op": "add", "session": "u2", "cwd": "/p/X"}')
        self.spin_real(None)
        self.assertTrue((control_dir / "2.json").exists())

    @staticmethod
    def spin_real(until) -> None:
        """Настоящий цикл GLib (в тестах плеера player.GLib подменён): до until или 300 мс."""
        loop = GLib.MainLoop()
        GLib.timeout_add(5000 if until else 300, loop.quit)
        if until:
            def check():
                if until():
                    loop.quit()
                    return False
                return True
            GLib.timeout_add(20, check)
        loop.run()


class PlayerRevoiceTest(PlayerCase):
    """Начало проигрывания сообщения с устаревшим кэшем или без звука — переозвучка (12)."""

    NEW0 = "1000000000000000010_ee_tts_queue_S_ff_s0.wav"

    def heard_a(self) -> Message:
        """A0+A1 доиграны, счётчик ответил: сообщение aa прослушано, плеер idle."""
        self.start_with(A0, A1)
        self.finish()
        self.finish()
        self.end_by_count()
        self.assertEqual("idle", self.state().status)
        return self.state().messages[0]

    def revoice_fields(self, persona: str, speed: float, task: str = "aa") -> dict:
        return {"persona": persona, "speed": speed, "speed_method": "tempo",
                "voice_sherpa": f"voice-{persona}", "text": f"text {task}", "session_id": "S",
                "project": "proj"}

    def test_fresh_cache_plays_without_new_task(self) -> None:
        self.heard_a()
        self.player.toggle_play_pause()
        self.assertEqual(1, len(self.daemon.puts))
        self.assertEqual((A0, 0.0), self.playback.starts[-1])

    def test_stale_persona_revoices_with_current_persona(self) -> None:
        message = self.heard_a()
        self.settings.persona = "q"
        self.daemon.ids.append("ee")
        self.player.toggle_play_pause()
        self.assertEqual(self.revoice_fields("q", 1.0), self.daemon.puts[-1])
        self.assertFalse(any(self.path(name).exists() for name in (A0, A1)))
        self.assertEqual(({"aa", "ee"}, "q", 1.0, [], False),
                         (message.task_ids, message.persona, message.speed, message.sentences,
                          message.heard))
        self.assertEqual(("playing", 0.0), (self.state().status, self.state().position_s))
        played = list(self.playback.played)
        self.arrive(self.NEW0)
        self.assertEqual(played + [self.NEW0], self.playback.played)

    def test_stale_speed_revoices(self) -> None:
        self.heard_a()
        self.settings.speed = 1.5
        self.daemon.ids.append("ee")
        self.player.toggle_play_pause()
        self.assertEqual(self.revoice_fields("p", 1.5), self.daemon.puts[-1])

    def test_message_in_flight_is_not_revoiced(self) -> None:
        """Задача сообщения ещё синтезируется: оно играет, как растёт, без новой задачи."""
        self.start_with(A0)
        self.announce("bb")  # у второго сообщения нет предложений: «aa» ещё не завершено
        self.player.toggle_play_pause()
        self.player.play_message(self.player._queue.messages[1])
        self.settings.persona = "q"
        puts = len(self.daemon.puts)
        self.player.play_message(self.player._queue.messages[0])
        self.assertEqual(puts, len(self.daemon.puts))
        self.assertEqual(0, self.settings.reads)
        self.assertEqual((A0, 0.0), self.playback.starts[-1])

    def test_click_while_paused_revoices(self) -> None:
        self.start_with(A0, B0)
        self.finish()
        self.finish()
        self.player.toggle_play_pause()
        self.assertEqual("paused", self.state().status)
        self.settings.persona = "q"
        self.daemon.ids.append("ee")
        self.player.play_message(self.state().messages[0])
        self.assertEqual(self.revoice_fields("q", 1.0), self.daemon.puts[-1])

    def test_click_while_playing_revoices_at_once(self) -> None:
        self.start_with(A0, B0)
        self.finish()
        self.finish()
        self.assertEqual("playing", self.state().status)
        self.settings.persona = "q"
        self.daemon.ids.append("ee")
        self.player.play_message(self.state().messages[0])
        self.assertEqual(self.revoice_fields("q", 1.0), self.daemon.puts[-1])
        self.assertEqual("playing", self.state().status)

    def test_auto_transition_revoices_stale_next(self) -> None:
        self.start_with(A0, B0)
        self.finish()
        self.finish()
        self.settings.persona = "q"
        self.daemon.ids.append("ee")
        self.player.play_message(self.state().messages[0])
        self.player.toggle_play_pause()
        self.arrive(self.NEW0)
        self.end_by_count("ee")
        self.daemon.ids.append("ff")
        self.finish()
        self.assertEqual(self.revoice_fields("q", 1.0, "bb"), self.daemon.puts[-1])
        self.assertEqual(("playing", "ff"), (self.state().status, self.task()))

    def test_silent_message_is_skipped_by_auto_transition_and_voiced_on_user_play(self) -> None:
        """Задача A не дала звука, первое предложение B пришло в idle: играет само B, автозапуск
        через A не идёт и в демон её заново не ставит (A не прослушано); play пользователя на A
        переозвучивает."""
        self.player.start()
        self.announce("aa")
        self.announce("bb")
        self.daemon.ids.append("ee")
        self.arrive(B0)
        a, b = self.state().messages
        self.assertEqual((["text aa", "text bb"], b, [B0], False),
                         ([p["text"] for p in self.daemon.puts], self.state().current,
                          self.playback.played, a.heard))
        self.play_at(0)
        self.assertEqual(self.revoice_fields("p", 1.0), self.daemon.puts[-1])
        self.assertEqual((a, "ee", False), (self.state().current, self.task(), a.heard))

    def test_silent_next_message_is_skipped_at_auto_transition(self) -> None:
        self.start_with(A0)
        self.announce("bb")
        self.announce("cc")
        self.arrive(C0)
        self.finish()
        self.assertEqual([A0, C0], self.playback.played)
        self.assertEqual(3, len(self.daemon.puts))
        self.assertTrue(self.state().messages[1].heard)

    def test_not_sent_message_is_voiced_on_play(self) -> None:
        self.player.start()
        self.player._starts_by_itself = lambda: False
        with self.assertLogs("tts_player.player", "WARNING"):
            self.player._on_hook_task(HookTask("h1", 1.0, "S", "proj", "text aa", "p", 1.0,
                                               {"id": "h1", "text": "text aa"}))
        self.daemon.ids.append("ee")
        self.player.toggle_play_pause()
        self.assertEqual(self.revoice_fields("p", 1.0), self.daemon.puts[-1])
        message = self.state().current
        self.assertEqual(({"ee"}, True, "playing"),
                         (message.task_ids, message.sent, self.state().status))
        self.arrive(self.NEW0)
        self.assertEqual([self.NEW0], self.playback.played)

    def test_revoice_failure_skips_message_with_warning(self) -> None:
        self.heard_a()
        self.settings.persona = "q"
        with self.assertLogs("tts_player.player", "WARNING") as logs:
            self.player.toggle_play_pause()
        self.assertIn("text aa", logs.output[-1])
        message = self.state().messages[0]
        self.assertEqual((False, True, "idle", None),
                         (message.sent, message.heard, self.state().status,
                          self.state().current))

    def test_config_failure_keeps_cache_with_warning(self) -> None:
        self.heard_a()
        self.settings.error = SettingsError("config.json не JSON")
        with self.assertLogs("tts_player.player", "WARNING") as logs:
            self.player.toggle_play_pause()
        self.assertIn("config.json не JSON", logs.output[0])
        self.assertEqual(1, len(self.daemon.puts))
        self.assertEqual((A0, 0.0), self.playback.starts[-1])


class PlayerSessionsTest(PlayerCase):
    """Очереди по сессиям (вход плеера «сессии»): в демон — только задачи активной при молчащем
    своём тексте, остальное — отложенный текст в хвост своей сессии; переключение, очистка,
    завершение, перезапуск. Активна S (setUp), B — в списке."""

    B1 = "1000000000000000011_b1_tts_queue_B_b1_s0.wav"
    B2 = "1000000000000000012_b2_tts_queue_B_b2_s0.wav"
    C1 = "1000000000000000021_c1_tts_queue_C_c1_s0.wav"

    def setUp(self) -> None:
        super().setUp()
        self.player.add_session("B", "/w/other")
        self.player.select_session("S")  # новая B открылась сама: активной снова S

    def hook(self, task_id: str, session: str, player: Player | None = None) -> None:
        """Задача хука; id задачи демона не запасён: в демон она уйти не должна."""
        player = self.player if player is None else player
        player._on_hook_task(HookTask(f"hook-{task_id}", 1.0, session, "proj",
                                      f"text {task_id}", "p", 1.0,
                                      {"id": f"hook-{task_id}", "text": f"text {task_id}"}))

    def deliver(self, name: str) -> Path:
        """Предложение, забранное inbox/, без задачи хука (в отличие от arrive)."""
        path = self.store_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        write_wav(path, SECONDS)
        match = NAME_PATTERN.match(name)
        self.player._on_sentence(Sentence(int(match["recv_ns"]), match["task_id"],
                                          match["session_id"], match["token"],
                                          int(match["index"]), path))
        return path

    def messages(self, session: str) -> list[Message]:
        return self.player._queues[session].messages

    def voiced(self, task: str, session: str) -> dict:
        """Поля задачи демону для отложенного: текущий голос (p, 1.0) и текст сообщения."""
        return {"persona": "p", "speed": 1.0, "speed_method": "tempo", "voice_sherpa": "voice-p",
                "text": f"text {task}", "session_id": session, "project": "proj"}

    def b_playing(self) -> Path:
        """B выбрана, её отложенное b1 озвучено по play/pause и играет; файл предложения."""
        self.hook("b1", "B")
        self.player.select_session("B")
        self.daemon.ids.append("b1")
        self.player.toggle_play_pause()
        return self.deliver(self.B1)

    def test_task_of_active_goes_to_daemon_and_list(self) -> None:
        self.announce("aa")
        self.assertEqual(1, len(self.daemon.puts))
        [message] = self.state().messages
        self.assertEqual(({"aa"}, False), (message.task_ids, message.deferred))

    def test_task_of_inactive_is_deferred_and_not_sent(self) -> None:
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.hook("b1", "B")
        self.assertEqual([], self.daemon.puts)
        [message] = self.messages("B")
        self.assertEqual((True, False, "text b1"), (message.deferred, message.sent, message.text))
        self.assertEqual([], self.state().messages)
        self.assertIn("task hook-b1 B deferred", [r.getMessage() for r in logs.records])

    def test_task_of_unlisted_session_is_dropped(self) -> None:
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.hook("x1", "X")
        self.assertEqual([], self.daemon.puts)
        self.assertEqual(([], []), (self.messages("S"), self.messages("B")))
        self.assertNotIn("X", self.player._queues)
        self.assertEqual(["task hook-x1 X dropped: not in list"],
                         [r.getMessage() for r in logs.records])

    def test_task_of_active_while_held_is_deferred(self) -> None:
        self.player.hold()
        self.hook("s1", "S")
        self.assertEqual([], self.daemon.puts)
        [message] = self.state().messages
        self.assertTrue(message.deferred)

    def test_control_add_lying_before_task_is_taken_first(self) -> None:
        control_dir = self.runtime / "tts-player" / "control"
        control_dir.mkdir(parents=True)
        (control_dir / "1.json").write_text('{"op": "add", "session": "C", "cwd": "/p/X"}')
        player = Player(self.runtime, None,
                        sessions=Sessions(self.runtime / "sessions2.json"),
                        control_dir=control_dir,
                        daemon_queue=self.daemon, daemon_settings=self.settings)
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.hook("c1", "C", player)
        self.assertNotIn("dropped", "\n".join(logs.output))
        self.assertEqual(["text c1"], [m.text for m in player._queues["C"].messages])
        self.assertEqual([], list(control_dir.iterdir()))

    def test_select_stops_without_focus_then_play_voices_last_deferred(self) -> None:
        self.player.start()
        self.arrive(A0)
        self.hook("b1", "B")
        self.hook("b2", "B")
        b1, b2 = self.messages("B")
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.player.select_session("B")
        self.assertIn("session select B", [r.getMessage() for r in logs.records])
        state = self.state()
        self.assertEqual((None, "B", None, "idle", 0.0, [b1, b2]),
                         (self.playback.playing, state.active, state.current, state.status,
                          state.position_s, state.messages))
        self.assertFalse(self.player._queue.is_started(b1))
        self.assertEqual("B", json.loads((self.runtime / "sessions.json").read_text())["active"])
        self.daemon.ids.append("b2")
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.player.toggle_play_pause()
        self.assertIn("voice deferred B: p 1.0", [r.getMessage() for r in logs.records])
        self.assertEqual(self.voiced("b2", "B"), self.daemon.puts[-1])
        self.assertEqual(({"b2"}, False, True, "playing", True),
                         (b2.task_ids, b2.deferred, b2.sent, self.state().status, b1.deferred))
        self.deliver(self.B2)
        self.assertEqual([A0, self.B2], self.playback.played)

    def play_last_deferred_to_end(self) -> tuple[Message, Message]:
        """B копила ответы закрытой (b1, b2 отложены); папка открыта, клик по последнему b2,
        b2 озвучено и доиграло до конца (конец — по ответу счётчика)."""
        self.player.start()
        self.hook("b1", "B")
        self.hook("b2", "B")
        self.player.select_session("B")
        b1, b2 = self.messages("B")
        self.daemon.ids.append("b2")
        self.player.play_message(b2)
        self.deliver(self.B2)
        self.finish()
        self.end_by_count("b2")
        return b1, b2

    def test_end_of_last_waits_and_does_not_go_back_to_earlier_unheard(self) -> None:
        b1, b2 = self.play_last_deferred_to_end()
        state = self.state()
        self.assertEqual(("idle", None, True), (state.status, state.current, b2.heard))
        self.assertEqual([self.B2], self.playback.played)
        self.assertEqual([self.voiced("b2", "B")], self.daemon.puts)
        self.assertEqual((False, True), (b1.heard, b1.deferred))

    def test_new_message_after_end_plays_itself_not_earlier_unheard(self) -> None:
        b1, _ = self.play_last_deferred_to_end()
        self.daemon.ids.append("b3")
        self.hook("b3", "B")
        b3 = self.messages("B")[2]
        self.deliver("1000000000000000013_b3_tts_queue_B_b3_s0.wav")
        self.assertEqual(("playing", b3), (self.state().status, self.state().current))
        self.assertEqual("1000000000000000013_b3_tts_queue_B_b3_s0.wav", self.playback.played[-1])
        self.assertEqual((False, True), (b1.heard, b1.deferred))

    def test_auto_transition_to_deferred_sends_it_and_waits(self) -> None:
        self.player.start()
        self.arrive(A0)
        self.player.hold()
        self.hook("ab", "S")
        self.player.release()
        self.player.toggle_play_pause()
        self.finish()
        deferred = self.state().messages[1]
        self.daemon.ids.append("ab")
        self.end_by_count()
        self.assertEqual(self.voiced("ab", "S"), self.daemon.puts[-1])
        self.assertEqual((deferred, "playing", False, False),
                         (self.state().current, self.state().status, deferred.heard,
                          deferred.deferred))
        self.deliver("1000000000000000031_ab_tts_queue_S_ab_s0.wav")
        self.assertEqual("1000000000000000031_ab_tts_queue_S_ab_s0.wav",
                         self.playback.played[-1])

    def test_select_active_or_unknown_changes_nothing(self) -> None:
        self.start_with(A0)
        before = self.state()
        stops = self.playback.stops
        with self.assertNoLogs("tts_player.player", "INFO"):
            self.player.select_session("S")
            self.player.select_session("X")
        self.assertEqual(before, self.state())
        self.assertEqual((stops, self.path(A0)), (self.playback.stops, self.playback.playing))

    def test_close_session_stops_and_leaves_no_active(self) -> None:
        self.start_with(A0)
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.player.close_session()
        self.assertIn("session close S", [r.getMessage() for r in logs.records])
        state = self.state()
        self.assertEqual((None, None, None, "idle", []),
                         (self.playback.playing, state.active, state.current, state.status,
                          state.messages))
        self.assertIsNone(json.loads((self.runtime / "sessions.json").read_text())["active"])
        self.assertEqual(1, len(self.messages("S")))
        self.assertTrue(self.path(A0).exists())

    def test_all_closed_nothing_plays_by_itself(self) -> None:
        """Все папки закрыты: новый ответ откладывается, позднее предложение уже отправленной
        задачи не играет."""
        self.start_with(A0)
        self.player.close_session()
        puts = len(self.daemon.puts)
        self.hook("s2", "S")
        self.arrive(A1)
        self.assertEqual((None, "idle", puts), (self.playback.playing, self.state().status,
                                                len(self.daemon.puts)))
        self.assertTrue(self.messages("S")[-1].deferred)

    def test_close_session_without_active_changes_nothing(self) -> None:
        self.player.close_session()
        before = self.state()
        with self.assertNoLogs("tts_player.player", "INFO"):
            self.player.close_session()
        self.assertEqual(before, self.state())

    def test_tail_is_per_session(self) -> None:
        self.player.apply_prefs(Prefs(tail=1))
        self.start_with(A0)
        a = self.state().current
        self.b_playing()
        self.player.select_session("S")
        self.assertEqual([a], self.state().messages)
        self.assertTrue(self.player._queue.is_started(a))
        self.assertTrue(self.path(A0).exists())

    def test_late_sentence_of_left_session_joins_its_message_and_does_not_play(self) -> None:
        self.start_with(A0)
        self.player.select_session("B")
        self.deliver(A1)
        self.assertEqual([A0], self.playback.played)
        [a] = self.messages("S")
        self.assertEqual([A0, A1], [s.path.name for s in a.sentences])
        self.assertEqual(("idle", None), (self.state().status, self.state().current))

    def test_sentence_of_other_session_ends_waiting_current_by_common_order(self) -> None:
        """aa поставлена раньше b1: предложение b1 (сессия B) завершает ожидающее aa."""
        self.player.start()
        self.announce("aa")
        self.player.select_session("B")
        self.hook("b1", "B")
        self.daemon.ids.append("b1")
        self.player.toggle_play_pause()
        self.player.select_session("S")
        self.player.toggle_play_pause()
        self.deliver(A0)
        self.finish()
        self.assertEqual("playing", self.state().status)
        self.deliver(self.B1)
        aa = self.messages("S")[0]
        self.assertEqual(("idle", None, True, [A0]),
                         (self.state().status, self.state().current, aa.heard,
                          self.playback.played))

    def test_deferred_with_unreadable_config_warns_not_voiced_and_is_skipped(self) -> None:
        self.hook("b1", "B")
        self.player.select_session("B")
        self.settings.error = SettingsError("config.json не JSON")
        with self.assertLogs("tts_player.player", "WARNING") as logs:
            self.player.toggle_play_pause()
        [line] = [r.getMessage() for r in logs.records]
        self.assertIn("отложенное сообщение B не озвучено", line)
        self.assertIn("config.json не JSON", line)
        self.assertNotIn("кэш считается актуальным", line)
        [b1] = self.messages("B")
        self.assertEqual(([], True, True), (self.daemon.puts, b1.heard, b1.deferred))

    def test_select_clears_output_failure(self) -> None:
        self.start_with(A0)
        self.playback.fail("no output", True)
        self.assertTrue(self.state().output_down)
        self.player.select_session("B")
        self.assertFalse(self.state().output_down)
        self.glib.source_remove.assert_called_with(42)

    def test_remove_session_before_start_does_not_raise(self) -> None:
        sessions = Sessions(self.runtime / "sessions.json")
        sessions.load()  # S и B из setUp
        player = Player(self.runtime, None, sessions=sessions,
                        daemon_queue=self.daemon, daemon_settings=self.settings)
        player.remove_session("B")
        player._on_hook_task(HookTask("h1", 1.0, "S", "proj", "x", "p", 1.0, {"id": "h1"}))
        self.assertEqual((["S"], ["x"]), ([s.id for s in player.state().sessions],
                                          [m.text for m in player.state().messages]))

    def test_clear_removes_only_active_session(self) -> None:
        b_file = self.b_playing()
        self.player.select_session("S")
        self.arrive(A0)
        self.player.clear("S")
        self.assertEqual(([], False, "S"),
                         (self.state().messages, self.path(A0).exists(), self.state().active))
        self.assertEqual(["text b1"], [m.text for m in self.messages("B")])
        self.assertTrue(b_file.exists())

    def test_remove_inactive_deletes_its_files_and_active_plays_on(self) -> None:
        b_file = self.b_playing()
        self.player.select_session("S")
        self.arrive(A0)
        self.player.remove_session("B")
        self.assertFalse(b_file.exists())
        self.assertNotIn("B", self.player._queues)
        self.assertEqual(("playing", "S", self.path(A0)),
                         (self.state().status, self.state().active, self.playback.playing))

    def test_remove_active_stops_and_late_sentences_are_foreign(self) -> None:
        self.start_with(A0)
        self.player.remove_session("S")
        state = self.state()
        self.assertEqual((None, None, "idle", [], False),
                         (self.playback.playing, state.active, state.status, state.messages,
                          self.path(A0).exists()))
        self.assertEqual(None, state.current)
        with self.assertLogs("tts_player.queue", "WARNING"):
            late = self.deliver(A1)
        self.assertFalse(late.exists())

    def test_state_lists_sessions_and_active(self) -> None:
        state = self.state()
        self.assertEqual(([Session("S", "proj"), Session("B", "other")], "S"),
                         (state.sessions, state.active))

    def test_added_session_becomes_active_and_previous_closes(self) -> None:
        self.start_with(A0)
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.player.add_session("C", "/w/c")
        state = self.state()
        self.assertEqual(("C", "idle", None, None, []),
                         (state.active, state.status, state.current, self.playback.playing,
                          state.messages))
        self.assertEqual(["session add C"], [m.split(":", 2)[2] for m in logs.output])
        self.assertEqual(1, len(self.messages("S")))  # прежняя только закрыта
        self.assertEqual("C", json.loads((self.runtime / "sessions.json").read_text())["active"])

    def test_new_session_answers_play_in_it(self) -> None:
        self.player.add_session("C", "/w/c")
        puts = len(self.daemon.puts)
        self.hook("c1", "C")
        self.assertEqual(puts + 1, len(self.daemon.puts))  # не отложено: C активна

    def test_clear_then_add_makes_new_session_active(self) -> None:
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.player.clear_session("S", "/w/proj")
            self.player.add_session("C", "/w/other-cwd")
        self.assertEqual("C", self.state().active)
        self.assertEqual(["session clear S", "session add C"],
                         [m.split(":", 2)[2] for m in logs.output])

    def test_remove_active_leaves_no_active(self) -> None:
        self.player.remove_session("S")
        self.assertIsNone(self.state().active)

    def test_clear_unknown_session_does_nothing_and_logs_nothing(self) -> None:
        with self.assertNoLogs("tts_player.player", "INFO"):
            self.player.clear_session("nope", "/w/proj")
        self.assertEqual("S", self.state().active)

    def test_clear_messages_of_closed_session_keeps_active_playing(self) -> None:
        b_file = self.b_playing()
        self.player.select_session("S")
        self.arrive(A0)
        self.player.clear("B")
        self.assertEqual([], self.messages("B"))
        self.assertFalse(b_file.exists())
        self.assertEqual(("playing", "S", self.path(A0)),
                         (self.state().status, self.state().active, self.playback.playing))

    def test_state_marks_sessions_with_messages(self) -> None:
        self.b_playing()
        self.player.select_session("S")
        self.assertEqual(frozenset({"B"}), self.state().filled)
        self.player.clear("B")
        self.assertEqual(frozenset(), self.state().filled)

    def test_first_session_in_empty_list_becomes_active(self) -> None:
        self.player.remove_session("S")
        self.player.remove_session("B")
        self.player.add_session("D", "/w/d")
        self.assertEqual("D", self.state().active)

    def test_restart_restores_messages_by_session_and_drops_unlisted(self) -> None:
        self.player.add_session("C", "/w/c")
        self.player.select_session("C")
        self.announce("c1", "C")
        c_file = self.deliver(self.C1)
        self.player.select_session("S")
        self.player.start()
        self.arrive(A0)
        self.hook("b1", "B")
        self.player.shutdown()
        self.assertTrue(c_file.exists())
        sessions = Sessions(self.runtime / "sessions.json")
        sessions.load()
        sessions.remove("C")
        with self.assertLogs("tts_player", "INFO"):
            self.restart()
        self.assertEqual(["text aa"], [m.text for m in self.messages("S")])
        [b1] = self.messages("B")
        self.assertEqual(("text b1", True, False), (b1.text, b1.deferred, b1.sent))
        self.assertNotIn("C", self.player._queues)
        self.assertFalse(c_file.exists())
        self.assertTrue(self.path(A0).exists())
        self.assertEqual(("idle", []), (self.state().status, self.playback.played))

    @staticmethod
    def s_name(index: int, task: str) -> str:
        """Предложение задачи task сессии S, пришедшее после A0…C0."""
        return f"10000000000000001{index:02d}_{task}_tts_queue_S_{task}_s0.wav"

    def paused_with(self, *tasks: str) -> list[Path]:
        """S открыта, aa на паузе (фокус); пока стоит, приходят ответы tasks со звуком."""
        self.start_with(A0)
        self.player.toggle_play_pause()
        names = [self.s_name(i, task) for i, task in enumerate(tasks, start=1)]
        for name in names:
            self.arrive(name)
        return [self.path(name) for name in names]

    def texts(self, session: str) -> list[str]:
        return [m.text for m in self.messages(session)]

    def end_current(self) -> None:
        """Счётчик ответил: текущее, доигранное до конца полученного, кончается."""
        self.end_by_count(self.task())

    def finished_aa(self, tail: int) -> None:
        """S открыта, tail задан, aa доиграно: idle, текущего нет."""
        self.player.apply_prefs(Prefs(tail=tail))
        self.start_with(A0)
        self.finish()
        self.end_current()
        self.assertEqual(("idle", None), (self.state().status, self.task()))

    def test_closed_session_keeps_last_tail_answers(self) -> None:
        """Закрытая B, tail 2, 4 ответа: остаются 2 последних; у озвученного старого удалены
        файл и текст, у отложенного — текст."""
        self.player.apply_prefs(Prefs(tail=2))
        self.player.start()
        b_file = self.b_playing()
        self.player.close_session()
        self.hook("b2", "B")
        self.assertEqual(["text b1", "text b2"], self.texts("B"))
        self.hook("b3", "B")
        self.hook("b4", "B")
        self.assertEqual(["text b3", "text b4"], self.texts("B"))
        self.assertFalse(b_file.exists())

    def test_open_session_accumulates_with_focus_and_idle_trims_to_tail(self) -> None:
        """На паузе ответы сверх tail копятся; заиграл последний — позади него остаётся tail;
        доиграли — idle без текущего, очередь режется до tail; новый ответ в idle режет
        дальше."""
        self.player.apply_prefs(Prefs(tail=2))
        s1, s2, s3 = self.paused_with("e1", "e2", "e3")
        self.assertEqual(["text aa", "text e1", "text e2", "text e3"], self.texts("S"))
        self.assertTrue(all(p.exists() for p in (self.path(A0), s1, s2, s3)))
        last = self.messages("S")[-1]
        self.player.play_message(last)
        self.finish()
        self.assertEqual(("playing", ["text e1", "text e2", "text e3"]),
                         (self.state().status, self.texts("S")))
        self.end_current()
        self.assertEqual(("idle", None, True), (self.state().status, self.state().current,
                                                last.heard))
        self.assertEqual(["text e2", "text e3"], self.texts("S"))
        self.assertEqual([False, False, True, True],
                         [p.exists() for p in (self.path(A0), s1, s2, s3)])
        self.arrive(self.s_name(4, "e4"))
        self.assertEqual(["text e2", "text e3", "text e4"], self.texts("S"))
        self.finish()
        self.end_current()
        self.assertEqual(("idle", None), (self.state().status, self.task()))
        self.assertEqual(["text e3", "text e4"], self.texts("S"))

    def test_tail_one_new_answer_after_finished_current_plays(self) -> None:
        """tail 1: доигранное aa и новый ответ, ушедший в синтез, — фокус: оба остаются,
        новый играет."""
        self.finished_aa(tail=1)
        self.announce("bb")
        self.assertEqual(["text aa", "text bb"], self.texts("S"))
        self.arrive(B0)
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertEqual([A0, B0], self.playback.played)
        self.finish()
        self.end_current()
        self.assertEqual(["text bb"], self.texts("S"))

    def test_deferred_answer_after_end_of_last_trims_ended(self) -> None:
        """tail 1, звучит свой текст: ответ отложен (фокуса нет), доигранное aa уже не текущее
        — режется, остаётся только ответ."""
        self.finished_aa(tail=1)
        self.player.hold()
        self.hook("ab", "S")
        self.assertEqual(["text ab"], self.texts("S"))
        self.assertIsNone(self.state().current)

    def test_two_answers_before_first_sentence_both_play_in_order(self) -> None:
        """tail 2, текущее доиграно, два ответа подряд до первого предложения: остаются оба и
        играют по порядку."""
        self.finished_aa(tail=2)
        self.announce("e1")
        self.announce("e2")
        self.assertEqual(["text aa", "text e1", "text e2"], self.texts("S"))
        e1, e2 = self.s_name(1, "e1"), self.s_name(2, "e2")
        self.arrive(e1)
        self.arrive(e2)
        self.finish()
        self.assertEqual([A0, e1, e2], self.playback.played)

    def test_burst_of_answers_in_idle_open_session_is_kept_then_trimmed(self) -> None:
        """tail 2, три ответа подряд в открытой сессии без текущего: ушедшие в синтез и ждущие
        автоперехода — фокус, остаются все и играют по порядку; прослушаны, idle — до tail."""
        self.player.apply_prefs(Prefs(tail=2))
        self.player.start()
        for task in ("e1", "e2", "e3"):
            self.announce(task)
        self.assertEqual(["text e1", "text e2", "text e3"], self.texts("S"))
        names = [self.s_name(i, task) for i, task in enumerate(("e1", "e2", "e3"), start=1)]
        for name in names:
            self.arrive(name)
        self.finish()
        self.finish()
        self.finish()
        self.end_current()
        self.assertEqual(names, self.playback.played)
        self.assertEqual(("idle", None), (self.state().status, self.task()))
        self.assertEqual(["text e2", "text e3"], self.texts("S"))

    def test_switching_folders_trims_left_and_opened_queues(self) -> None:
        """Ушли из S на паузе — она закрыта, без фокуса: режется. Открытая B (накопленное
        сверх tail) режется при открытии."""
        self.player.apply_prefs(Prefs(tail=2))
        files = self.paused_with("e1", "e2")
        queue_b = self.player._queues["B"]
        for task in ("b1", "b2", "b3"):
            queue_b.append(Message("B", text=f"text {task}", sent=False, deferred=True))
        self.player.select_session("B")
        self.assertEqual(["text e1", "text e2"], self.texts("S"))
        self.assertFalse(self.path(A0).exists())
        self.assertTrue(all(p.exists() for p in files))
        self.assertEqual(["text b2", "text b3"], self.texts("B"))

    def test_closing_paused_folder_trims_its_queue(self) -> None:
        self.player.apply_prefs(Prefs(tail=2))
        s1, s2, s3 = self.paused_with("e1", "e2", "e3")
        self.player.close_session()
        self.assertEqual(["text e2", "text e3"], self.texts("S"))
        self.assertEqual([False, False, True, True],
                         [p.exists() for p in (self.path(A0), s1, s2, s3)])

    def test_start_trims_restored_queues_to_tail(self) -> None:
        """messages.json: у закрытой S 7 сообщений при tail 5 — после старта 5 последних."""
        tasks = [f"e{i}" for i in range(1, 7)]
        self.paused_with(*tasks)
        self.assertEqual(7, len(self.messages("S")))
        self.player.shutdown()
        sessions = Sessions(self.runtime / "sessions.json")
        sessions.load()
        sessions.deselect()
        self.restart()
        self.assertEqual([f"text {task}" for task in tasks[1:]], self.texts("S"))

    def test_start_restores_open_session_waiting_then_new_answer_plays(self) -> None:
        """Открытая S восстановлена с 7 непрослушанными при tail 5, последнее — растущее
        (конец не пришёл): ушло в демон в прошлом запуске, фокуса не даёт. Сама ничего не играет —
        idle без фокуса, режется до 5; новый ответ играет сам."""
        tasks = [f"e{i}" for i in range(1, 7)]
        self.paused_with(*tasks)
        self.player.shutdown()
        self.restart()
        state = self.state()
        self.assertEqual(("S", "idle", None, []),
                         (state.active, state.status, state.current, self.playback.starts))
        self.assertEqual([f"text {task}" for task in tasks[1:]], self.texts("S"))
        self.arrive(self.s_name(7, "e7"))
        self.assertEqual(("playing", "e7"), (self.state().status, self.task()))
        self.assertEqual([self.s_name(7, "e7")], self.playback.played)

    def test_smaller_tail_trims_unfocused_queues_at_once(self) -> None:
        """tail 5 → 2: закрытая B режется сразу, S на паузе (фокус) — нет."""
        self.paused_with("e1", "e2", "e3")
        for task in ("b1", "b2", "b3"):
            self.hook(task, "B")
        self.player.apply_prefs(Prefs(tail=2))
        self.assertEqual(["text b2", "text b3"], self.texts("B"))
        self.assertEqual(4, len(self.messages("S")))


A2 = "1000000000000000006_aa_tts_queue_S_aa_s2.wav"


class PlayerSentenceCountTest(PlayerCase):
    """Конец сообщения, отданного демону разом, по числу предложений (SentenceCounter):
    сообщение завершено, когда у его задачи пришли все индексы 0…n−1, — без предложения
    следующей задачи. Разом текст уходит, когда деления к задаче хука нет: здесь счётчик
    к ней не готов (available False), а ответ приходит позже, как у дорожки, начатой до
    ответа счётчика."""

    def setUp(self) -> None:
        super().setUp()
        self.counter = FakeCounter()
        self.counter.available = False
        self.player = self.make_player(Sessions(self.runtime / "sessions.json"))
        self.player.add_session("S", "/w/proj")
        self.player.select_session("S")
        self.player.start()

    def make_player(self, sessions: Sessions) -> Player:
        player = Player(self.runtime, None, sessions=sessions,
                        daemon_queue=self.daemon, daemon_settings=self.settings,
                        sentence_counter=self.counter)
        self.playback = player._playback
        player.on_change = self.states.append
        return player

    def test_hook_task_asks_count_of_its_text_once(self) -> None:
        self.announce("aa")
        self.assertEqual(["text aa"], [text for text, _ in self.counter.requests])
        self.counter.answer(2)
        self.assertEqual(2, self.state().messages[0].sentence_count)

    def test_lone_surrogate_in_text_is_still_sent_to_daemon(self) -> None:
        """json.loads задачи хука пропускает одиночный суррогат ("\\ud83d"): счётчик его
        принимает, а сбой счёта задачу демону не задерживает никогда — ждавший деления ответ
        уходит разом."""
        self.counter = SentenceCounter(Path(sys.executable), self.runtime / "no-worker.py")
        self.addCleanup(self.counter.stop)
        self.player = self.make_player(Sessions(self.runtime / "sessions.json"))
        self.player.add_session("S", "/w/proj")
        self.player.select_session("S")
        self.daemon.ids.append("aa")
        text = json.loads('"Привет \\ud83d."')
        with self.assertLogs("tts_player.sentence_counter", "WARNING"):
            self.player._on_hook_task(HookTask("hook-aa", 1.0, "S", "proj", text, "p", 1.0,
                                               {"id": "hook-aa", "text": text}))
            context = GLib.MainContext.default()
            deadline = time.monotonic() + 10
            while not self.daemon.puts and time.monotonic() < deadline:
                context.iteration(False)
        [message] = self.state().messages
        self.assertEqual(({"aa"}, True), (message.task_ids, message.sent))
        self.assertEqual([text], [put["text"] for put in self.daemon.puts])

    def test_single_sentence_ends_right_after_it(self) -> None:
        """Число пришло раньше предложения: сообщение из одного предложения кончается сразу
        после него — «растущим», ждущим предложения, оно не остаётся."""
        self.announce("aa")
        self.counter.answer(1)
        self.arrive(A0)
        self.assertEqual([A0], self.playback.played)
        self.finish()
        state = self.state()
        self.assertEqual(("idle", None), (state.status, state.current))
        self.assertTrue(state.messages[0].heard)

    def test_long_message_ends_at_last_index(self) -> None:
        self.announce("aa")
        self.counter.answer(3)
        for name in (A0, A1, A2):
            self.arrive(name)
        for _ in range(3):
            self.finish()
        self.assertEqual([A0, A1, A2], self.playback.played)
        self.assertEqual(("idle", None), (self.state().status, self.state().current))
        self.assertTrue(self.state().messages[0].heard)

    def test_count_after_last_sentence_ends_waiting_message(self) -> None:
        """Ответ счётчика асинхронный: пришёл, когда сообщение уже доиграно и ждёт, — конец."""
        self.announce("aa")
        self.arrive(A0)
        self.finish()
        self.assertEqual("playing", self.state().status)
        self.counter.answer(1)
        self.assertEqual(("idle", None), (self.state().status, self.state().current))
        self.assertTrue(self.state().messages[0].heard)

    def test_count_of_unfinished_message_keeps_waiting(self) -> None:
        self.announce("aa")
        self.arrive(A0)
        self.finish()
        self.counter.answer(2)
        self.assertEqual("playing", self.state().status)
        self.arrive(A1)
        self.finish()
        self.assertEqual("idle", self.state().status)

    def test_unavailable_counter_keeps_old_signals(self) -> None:
        """Счётчик не ответил: доигранное сообщение ждёт, конец — по предложению поздней
        задачи."""
        self.announce("aa")
        self.arrive(A0)
        self.finish()
        self.assertEqual("playing", self.state().status)
        self.arrive(B0)
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertTrue(self.state().messages[0].heard)
        self.assertEqual([A0, B0], self.playback.played)

    def test_shutdown_stops_counter_and_keeps_count(self) -> None:
        self.announce("aa")
        self.counter.answer(3)
        self.player.shutdown()
        self.assertTrue(self.counter.stopped)
        self.assertEqual([3], [m["sentence_count"]
                               for m in json.loads(self.saved_file().read_text())["messages"]])

    def test_restored_message_without_count_asks_counter(self) -> None:
        """Сообщения прошлого запуска с числом не пересчитываются; без числа (счётчик был
        недоступен) — спрашиваются при старте."""
        self.announce("aa")
        self.announce("bb")
        self.counter.answer(1)
        self.player.shutdown()
        self.counter = FakeCounter()
        sessions = Sessions(self.runtime / "sessions.json")
        sessions.load()
        self.player = self.make_player(sessions)
        self.player.start()
        self.assertEqual(["text bb"], [text for text, _ in self.counter.requests])
        self.counter.answer(2)
        self.assertEqual([1, 2], [m.sentence_count for m in self.state().messages])



TEXT3 = "Раз. Два. Три."
STARTS3 = [0, 5, 10]
TEXT4 = "Раз. Два. Три. Четыре."
STARTS4 = [0, 5, 10, 15]


class CountingDaemonQueue(FakeDaemonQueue):
    """id задач — по порядку записи (1f, 2f, …); failing — следующие записи не удаются."""

    def __init__(self) -> None:
        super().__init__()
        self.failing = 0

    def put(self, fields: dict) -> str | None:
        self.puts.append(fields)
        if self.failing:
            self.failing -= 1
            return None
        return f"{len(self.puts):x}f"


class PlayerByPiecesTest(PlayerCase):
    """Текст — демону по одному предложению (деление — счётчик): текущему — следующее, как
    только демон озвучил предыдущее; новому ответу — только первое; ушёл с дорожки — её
    предложения больше не отдаются, вернулся — с первого неотданного."""

    def setUp(self) -> None:
        super().setUp()
        self.daemon = CountingDaemonQueue()
        self.counter = FakeCounter()
        self.player = self.make_player(Sessions(self.runtime / "sessions.json"))
        self.player.add_session("S", "/w/proj")
        self.player.select_session("S")
        self.player.start()
        self.recv = 0

    def make_player(self, sessions: Sessions) -> Player:
        player = Player(self.runtime, None, sessions=sessions, daemon_queue=self.daemon,
                        daemon_settings=self.settings, sentence_counter=self.counter)
        self.playback = player._playback
        player.on_change = self.states.append
        return player

    def hook(self, hook_id: str, text: str = TEXT3, starts: list[int] | None = None) -> Message:
        """Ответ hook_id пришёл, и счётчик его поделил (по умолчанию — на три предложения)."""
        starts = STARTS3 if starts is None else starts
        self.player._on_hook_task(HookTask(hook_id, 1.0, "S", "proj", text, "p", 1.0,
                                           {"id": hook_id, "text": text}))
        message = self.state().messages[-1]
        self.counter.answer(len(starts), len(self.counter.requests) - 1, starts)
        return message

    def deliver(self, message: Message, index: int) -> str:
        """Демон озвучил предложение index сообщения message: файл его задачи пришёл."""
        task_id = next(t for t, i in message.pieces.items() if i == index)
        self.recv += 1
        path = self.store_dir / f"{1000000000000000000 + self.recv}_{task_id}_tts_queue_S_{task_id}_s0.wav"
        write_wav(path, SECONDS)
        self.player._on_sentence(Sentence(1000000000000000000 + self.recv, task_id, "S",
                                          task_id, 0, path))
        return path.name

    def texts(self) -> list[str]:
        return [put["text"] for put in self.daemon.puts]

    def test_new_answer_gets_first_sentence_only_and_plays_by_itself(self) -> None:
        with self.assertLogs("tts_player.player", "INFO") as logs:
            a = self.hook("ha")
        self.assertEqual(["Раз. "], self.texts())
        self.assertEqual({"id": "ha", "text": "Раз. "}, self.daemon.puts[0])  # поля задачи хука
        self.assertIn("piece S 1/3 1f", [r.getMessage() for r in logs.records])
        a0 = self.deliver(a, 0)
        self.assertEqual((a, "playing", [a0]), (self.state().current, self.state().status,
                                                 self.playback.played))
        self.assertEqual(["Раз. ", "Два. "], self.texts())  # следующее — сразу, одно
        a1 = self.deliver(a, 1)
        self.assertEqual(["Раз. ", "Два. ", "Три."], self.texts())
        a2 = self.deliver(a, 2)
        for _ in range(3):
            self.finish()
        self.assertEqual([a0, a1, a2], self.playback.played)
        self.assertEqual(("idle", True), (self.state().status, a.heard))
        self.assertEqual([0, 1, 2], sorted(a.pieces.values()))

    def test_answer_arriving_while_other_plays_gets_only_its_first_sentence(self) -> None:
        a = self.hook("ha")
        self.deliver(a, 0)
        b = self.hook("hb", "Один. Два.", [0, 6])
        self.assertEqual(["Раз. ", "Два. ", "Один. "], self.texts())
        self.deliver(a, 1)
        self.deliver(b, 0)  # первое b — заранее, b не играет и дальше не отдаётся
        self.deliver(a, 2)
        self.assertEqual(["Раз. ", "Два. ", "Один. ", "Три."], self.texts())
        for _ in range(3):
            self.finish()
        self.assertEqual((b, "playing"), (self.state().current, self.state().status))
        self.assertEqual(["Раз. ", "Два. ", "Один. ", "Три.", "Два."], self.texts())

    def test_click_other_stops_feeding_left_and_return_continues_from_first_unsent(self) -> None:
        a = self.hook("ha", TEXT4, STARTS4)
        a0 = self.deliver(a, 0)
        b = self.hook("hb", "Один. Два.", [0, 6])
        a1 = self.deliver(a, 1)
        b0 = self.deliver(b, 0)
        self.assertEqual(["Раз. ", "Два. ", "Один. ", "Три. "], self.texts())  # «Три.» в работе
        self.player.play_message(b)
        self.assertEqual((b, b0), (self.state().current, self.playback.played[-1]))
        self.assertEqual("Два.", self.texts()[-1])
        a2 = self.deliver(a, 2)  # демон договорил одно: оно у a, а «Четыре.» не отдаётся
        self.assertEqual(5, len(self.texts()))
        self.assertEqual(([a0, a1, a2], False), ([s.path.name for s in a.sentences], a.heard))
        self.player.play_message(a)
        self.assertEqual((a, a0), (self.state().current, self.playback.played[-1]))
        self.assertEqual("Четыре.", self.texts()[-1])
        self.assertEqual([0, 1, 2, 3], sorted(a.pieces.values()))

    def test_left_track_gets_nothing_while_other_is_listened(self) -> None:
        """Ушёл с дорожки до прихода её первого предложения: оно приходит, а остальные ждут."""
        a = self.hook("ha")
        b = self.hook("hb", "Один.", [0])
        self.player.play_message(b)
        self.deliver(a, 0)
        self.deliver(b, 0)
        self.assertEqual(["Раз. ", "Один."], self.texts())
        self.assertEqual((b, [0]), (self.state().current, list(a.pieces.values())))

    def test_paused_current_is_still_fed(self) -> None:
        a = self.hook("ha")
        self.deliver(a, 0)
        self.player.toggle_play_pause()
        self.assertEqual("paused", self.state().status)
        self.deliver(a, 1)
        self.assertEqual(["Раз. ", "Два. ", "Три."], self.texts())

    def test_stopped_track_is_not_fed(self) -> None:
        a = self.hook("ha")
        self.deliver(a, 0)
        self.player.stop()
        self.deliver(a, 1)
        self.assertEqual(["Раз. ", "Два. "], self.texts())

    def test_restart_keeps_what_was_sent_and_continues_from_first_unsent(self) -> None:
        a = self.hook("ha")
        self.deliver(a, 0)
        self.player.stop()
        self.deliver(a, 1)
        self.player.shutdown()
        self.counter = FakeCounter()
        sessions = Sessions(self.runtime / "sessions.json")
        sessions.load()
        self.player = self.make_player(sessions)
        self.player.start()
        self.assertEqual([], self.counter.requests)  # деление сохранено
        a = self.player._queue.messages[-1]
        self.assertEqual(({"1f": 0, "2f": 1}, STARTS3), (a.pieces, a.starts))
        self.player.play_message(a)
        self.assertEqual("Три.", self.texts()[-1])

    def test_heard_before_restart_gets_first_sentence_ahead_and_plays_next(self) -> None:
        """Прослушанные до перезапуска остались без звука: пока играет первая, демону — первое
        предложение второй, и автопереход её играет, а не пропускает."""
        a = self.hook("ha", "Один.", [0])
        b = self.hook("hb", "Б.", [0])
        c = self.hook("hc", "Ц.", [0])
        for message in (a, b, c):
            self.deliver(message, 0)
            self.finish()
        self.assertEqual([True, True, True], [m.heard for m in (a, b, c)])
        self.player.shutdown()
        sessions = Sessions(self.runtime / "sessions.json")
        sessions.load()
        self.player = self.make_player(sessions)
        self.player.start()
        a, b, c = self.player._queue.messages[-3:]
        self.player.play_message(c)
        self.player.play_message(a)
        self.assertEqual(["Ц.", "Один.", "Б."], self.texts()[-3:])
        self.deliver(a, 0)
        b0 = self.deliver(b, 0)
        self.finish()
        self.assertEqual((b, "playing", b0), (self.state().current, self.state().status,
                                              self.playback.played[-1]))

    def test_changed_voice_drops_sent_sentences_and_starts_over(self) -> None:
        a = self.hook("ha")
        self.deliver(a, 0)
        self.player.stop()
        self.deliver(a, 1)
        self.settings.persona = "q"
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.player.play_message(a)
        self.assertTrue(any(r.getMessage().startswith("revoice S") for r in logs.records))
        self.assertEqual(("Раз. ", "q", {"3f": 0}, []),
                         (self.texts()[-1], a.persona, a.pieces, a.sentences))
        self.assertEqual("playing", self.state().status)

    def test_deferred_next_gets_first_sentence_but_does_not_start_after_stop(self) -> None:
        a = self.hook("ha", "Один.", [0])
        self.deliver(a, 0)
        self.player.hold()
        d = self.hook("hd")  # звучал свой текст: отложено
        self.assertEqual(["Один."], self.texts())
        self.player.release()  # на паузе и ведёт сам: следующему отложенному — первое
        self.assertEqual(["Один.", "Раз. "], self.texts())
        self.assertTrue(d.deferred)
        self.player.stop()
        self.deliver(d, 0)
        self.assertEqual(("idle", None, True), (self.state().status, self.state().current,
                                                d.deferred))

    def test_held_defers_new_answers_but_feeds_current(self) -> None:
        a = self.hook("ha")
        self.deliver(a, 0)
        self.player.hold()
        b = self.hook("hb")
        self.deliver(a, 1)
        self.assertEqual((True, {}), (b.deferred, b.pieces))
        self.assertEqual(["Раз. ", "Два. ", "Три."], self.texts())

    def test_failed_write_skips_sentence_without_retry(self) -> None:
        a = self.hook("ha")
        self.daemon.failing = 1
        with self.assertLogs("tts_player.player", "WARNING") as logs:
            a0 = self.deliver(a, 0)
        self.assertEqual(1, sum("не отдано в демон" in line for line in logs.output))
        self.assertEqual(({1}, ["Раз. ", "Два. "]), (a.skipped, self.texts()))
        self.player.toggle_play_pause()
        self.player.toggle_play_pause()
        self.assertEqual(["Раз. ", "Два. ", "Три."], self.texts())  # дальше без него, повтора нет
        self.finish()
        a2 = self.deliver(a, 2)
        self.finish()
        self.assertEqual((a0, a2, "idle", True), (self.playback.played[0], self.playback.played[-1],
                                                  self.state().status, a.heard))

    def test_sentence_lost_by_daemon_is_not_resent(self) -> None:
        """Демон взял позднюю задачу, а файла предложения нет (сбой синтеза): оно готово без
        звука, повтора нет."""
        a = self.hook("ha", "Один. Два.", [0, 6])
        a0 = self.deliver(a, 0)
        b = self.hook("hb", "Б.", [0])
        b0 = self.deliver(b, 0)  # «Два.» взято раньше «Б.», но не пришло
        self.finish()
        self.assertEqual(["Один. ", "Два.", "Б."], self.texts())
        self.assertTrue(a.heard)
        self.assertEqual((b, [a0, b0]), (self.state().current, self.playback.played))

    def test_counter_failure_sends_waiting_answer_whole(self) -> None:
        self.player._on_hook_task(HookTask("ha", 1.0, "S", "proj", TEXT3, "p", 1.0,
                                           {"id": "ha", "text": TEXT3}))
        a = self.state().messages[-1]
        self.assertEqual([], self.texts())
        self.counter.break_down()
        self.assertEqual(([TEXT3], {"1f"}, {}), (self.texts(), a.task_ids, a.pieces))
        self.player._on_hook_task(HookTask("hb", 1.0, "S", "proj", "x", "p", 1.0,
                                           {"id": "hb", "text": "x"}))
        self.assertEqual("x", self.texts()[-1])  # дальше — разом сразу

    def test_click_before_split_sends_text_whole(self) -> None:
        self.player._on_hook_task(HookTask("ha", 1.0, "S", "proj", TEXT3, "p", 1.0,
                                           {"id": "ha", "text": TEXT3}))
        a = self.state().messages[-1]
        self.player.play_message(a)
        self.assertEqual([TEXT3], self.texts())
        self.counter.answer(3, 0, STARTS3)
        self.assertEqual([TEXT3], self.texts())  # разом отданное по предложениям не дублируется


if __name__ == "__main__":
    unittest.main()
