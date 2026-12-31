"""Тесты Player: сообщения серверов (заглушка ServerFeed: FakeFeed) в синтез и переозвучка (заглушка
Synthesizer, голос — apply_prefs),
воспроизведение по курсору, кнопки, снимок состояния, выход процесса, повтор при отказе вывода
звука, пауза других плееров на время речи (заглушка MprisPause; сквозной — с настоящим на
Gio.TestDBus), молчание за воротами диктовки (настоящий DictationGate)."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import json
import tempfile
import time
import unittest
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from dataclasses import replace
from typing import Callable
from unittest import mock

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from tts_player.dictation_gate import DictationGate  # noqa: E402
from tts_player.sentence_store import NAME_PATTERN, SentenceStore  # noqa: E402
from tts_player.model import Message, Sentence, SpeechVoice  # noqa: E402
from tts_player.mpris_pause import MprisPause  # noqa: E402
from tts_player.player import SERVER_RETENTION_DAYS, Player, PlayerState  # noqa: E402
from tts_player.player_settings import Prefs  # noqa: E402
from tts_player.server_api import MessageInfo, SessionInfo  # noqa: E402
from tts_player.view import TrackWindow, track_bar  # noqa: E402
from tts_player.sessions import Session, SessionKey, Sessions  # noqa: E402
from tts_player.speech_text import speech_sentences  # noqa: E402
from tests.fake_feed import FakeFeed  # noqa: E402
from tests.mpris_fake import FakeBus, FakePlayer  # noqa: E402

# <recv_ns>_<id задачи синтеза>_<имя WAV>; id задачи = token
A0 = "1000000000000000001_aa_tts_queue_S_aa_s0.wav"
A1 = "1000000000000000002_aa_tts_queue_S_aa_s1.wav"
B0 = "1000000000000000003_bb_tts_queue_S_bb_s0.wav"
C0 = "1000000000000000005_cc_tts_queue_S_cc_s0.wav"
RATE = 1000
SECONDS = 0.5
# колбэки таймеров паузы других плееров: тишина до речи и после неё
GAP = "_gap_over"
RESUME = "_resume_others"
SERVER = "http://127.0.0.1:8737"
OTHER = "http://10.0.0.2:8737"
# Время сообщений сервера — час назад от запуска: фиксированная дата через audio_cache_days (7) делала их просроченными.
_AT = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
AT = _AT.isoformat()
AT_S = _AT.timestamp()  # AT в секундах


def key(session: str, server: str = SERVER) -> SessionKey:
    return SessionKey(server, session)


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
        self.forgets = 0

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

    def forget(self) -> None:
        """Отдельный счётчик, не в calls: проверки calls в других тестах не меняются."""
        self.forgets += 1
        self.holding = False

    def stop(self) -> None:
        self.calls.append("stop")


class FakeSynthesizer:
    """Подменяет Synthesizer: запоминает задачи (предложения, голос, сессия); id — по очереди из
    ids, кончились — свои по порядку. Предложения и сбои присылает тест (arrive,
    synthesis_failed)."""

    def __init__(self) -> None:
        self.ids: list[str] = []
        self.puts: list[dict] = []
        self.stopped = False
        self.on_sentence: Callable[[Sentence], None] = lambda sentence: None
        self.on_failed: Callable[[str, int, str], None] = lambda task_id, index, reason: None

    def put(self, sentences: list[str], voice: SpeechVoice, session_id: str) -> str:
        self.puts.append({"sentences": sentences, "voice": voice, "session_id": session_id})
        return self.ids.pop(0) if self.ids else f"{len(self.puts):x}f"

    def stop(self) -> None:
        self.stopped = True


VOICE = Prefs().speech_voice  # голос настроек по умолчанию


class FakeSplitter:
    """Подменяет SentenceSplitter: запоминает запросы, отвечает тест (answer); не ответил —
    деления нет."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, Callable[[list[str]], None]]] = []
        self.answered: set[int] = set()
        self.stopped = False

    def split(self, text: str, on_split: Callable[[list[str]], None]) -> None:
        self.requests.append((text, on_split))

    def answer(self, count: int, request: int = 0, speech: list[str] | None = None) -> None:
        """speech по умолчанию — count предложений «s0.», «s1.», …: тестам без деления по
        предложениям текст предложений не нужен."""
        sentences = [f"s{i}." for i in range(count)] if speech is None else speech
        self.answered.add(request)
        self.requests[request][1](sentences)

    def answer_pending(self) -> None:
        """Каждому запросу без ответа — деление, которое дал бы SentenceSplitter."""
        for index, (text, _) in enumerate(list(self.requests)):
            if index not in self.answered:
                self.answer(0, index, speech_sentences(text))

    def stop(self) -> None:
        self.stopped = True


class PlayerCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runtime = Path(tmp.name)
        self.store_dir = self.runtime / "tts-player" / "store"
        patcher = mock.patch("tts_player.player.Playback", FakePlayback)
        patcher.start()
        self.addCleanup(patcher.stop)
        glib = mock.patch("tts_player.player.GLib")
        self.glib = glib.start()
        self.addCleanup(glib.stop)
        saver_glib = mock.patch("tts_player.throttled_write.GLib")  # таймер записи messages.json на ходу
        self.saver_glib = saver_glib.start()
        self.addCleanup(saver_glib.stop)
        self.glib.timeout_add_seconds.return_value = 42
        self.synth = FakeSynthesizer()
        self.prefs = Prefs()
        self.number_seq = iter(range(1, 1_000_000))  # номера сообщений сервера по порядку
        self.player = self.new_player(Sessions(self.runtime / "sessions.json"))
        self.open_session("S")  # сессия сообщений тестов, открыта сама (⏩)
        self.player.select_session(key("S"))
        self.playback: FakePlayback = self.player._playback
        self.states: list[PlayerState] = []
        self.player.on_change = self.states.append

    def new_player(self, sessions: Sessions, **options) -> Player:
        """Player с заглушкой источника серверов (self.feed — его источник) и синтеза (если не
        задан свой)."""
        options.setdefault("synthesizer", self.synth)
        player = Player(self.runtime, None, sessions=sessions, store=SentenceStore(self.runtime), feed=FakeFeed,
                        **options)
        self.feed: FakeFeed = player._source
        return player

    def open_session(self, session: str, cwd: str | None = "/w/proj", server: str = SERVER,
                     player: Player | None = None) -> None:
        """session.opened сервера."""
        player = self.player if player is None else player
        player.session_opened(server, SessionInfo(session, cwd, "claude-code", AT))

    def created(self, task_id: str, session: str = "S", player: Player | None = None,
                server: str = SERVER, text: str | None = None) -> Message:
        """message.created сервера с текстом text (по умолчанию «text <task_id>») на сервере — его
        отдаст fetch_text; возвращает сообщение ядра."""
        player = self.player if player is None else player
        number = next(self.number_seq)
        self.feed.texts[(server, session, number)] = f"text {task_id}" if text is None else text
        player.message_created(server, session, MessageInfo(number, "reply", AT))
        return next(m for m in player._queues[key(session, server)].messages if m.number == number)

    def said(self, text: str, session: str = "S", player: Player | None = None) -> Message:
        """Сообщение сервера с текстом text; его текст скачан (если плееру он уже нужен)."""
        message = self.created("", session, player, text=text)
        self.feed.deliver()
        return message

    def use_voice(self, **changes) -> None:
        """Голос настроек сменился (экран настроек: apply_prefs)."""
        self.prefs = replace(self.prefs, **changes)
        self.player.apply_prefs(self.prefs)

    def put_of(self, task: str, voice: SpeechVoice = VOICE, session: str = "S") -> dict:
        """Задача синтеза всего текста «text <task>» задачи хука task (announce): его
        предложения — деление сообщения, если оно уже пришло (end_by_count)."""
        message = next((m for queue in self.player._queues.values() for m in queue.messages
                        if task in m.task_ids), None)
        speech = None if message is None else message.speech
        sentences = [f"text {task}"] if speech is None else speech
        return {"sentences": sentences, "voice": voice, "session_id": session}

    def announce(self, task_id: str, session: str = "S", player: Player | None = None) -> None:
        """Сообщение пришло с сервера, его текст скачан и ушёл в синтез с id task_id (голос
        настроек)."""
        self.synth.ids.append(task_id)
        self.created(task_id, session, player)
        self.feed.deliver()

    def announce_names(self, names: tuple[str, ...]) -> None:
        """Задачи хука для предложений names, каждая — до первого своего предложения."""
        for name in names:
            match = NAME_PATTERN.match(name)
            if not any(match["task_id"] in m.task_ids for m in self.player._queue.messages):
                self.announce(match["task_id"], match["session_id"])

    def start_with(self, *names: str) -> None:
        """Задачи хука, старт, затем их предложения по порядку: настоящие WAV по SECONDS."""
        self.announce_names(names)
        self.player.start()
        for name in names:
            self.arrive(name)

    def play_at(self, index: int) -> None:
        """Пользователь выбирает сообщение с индексом index и слушает его с начала: клик по
        строке покидает текущее; во время звука выбранное играет само, иначе — по play/pause."""
        self.player.play_message(self.player._queue.messages[index])
        if self.state().status != "playing":
            self.player.toggle_play_pause()

    def arrive(self, name: str, seconds: float = SECONDS, data: bytes | None = None) -> None:
        """Предложение синтезировано и легло в store/; задача хука для него — заранее. data —
        содержимое файла вместо WAV."""
        self.announce_names((name,))
        path = self.store_dir / name
        if data is None:
            write_wav(path, seconds)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        match = NAME_PATTERN.match(name)
        self.player.take_sentence(Sentence(int(match["recv_ns"]), match["task_id"],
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
        """Деление пришло: у текста сообщения задачи task_id столько предложений, сколько их
        уже пришло, — сообщение завершено (MessageQueue.is_complete по числу)."""
        message = next(m for queue in self.player._queues.values() for m in queue.messages
                       if task_id in m.task_ids)
        count = len({s.index for s in message.sentences})
        self.player._on_split(message, [f"s{i}." for i in range(count)])

    def state(self) -> PlayerState:
        return self.player.state()

    def saved_file(self) -> Path:
        return self.runtime / "tts-player" / "messages.json"

    def restart(self) -> None:
        """Новый процесс плеера в том же $XDG_RUNTIME_DIR (после shutdown прежнего); сессии
        прошлого запуска — из sessions.json, как в __main__."""
        sessions = Sessions(self.runtime / "sessions.json")
        sessions.load()
        texts = self.feed.texts
        self.player = self.new_player(sessions)
        self.feed.texts = texts  # тот же сервер
        self.player.apply_prefs(self.prefs)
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
        """id задачи синтеза текущего сообщения (последней, если их несколько)."""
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

    def test_store_is_runtime_store(self) -> None:
        self.assertEqual(self.store_dir, self.player._store.store)

    def test_shutdown_saves_messages_and_restart_waits_then_plays_unheard(self) -> None:
        """Перезапуск: сообщения восстановлены, сам плеер ничего не играет (idle, текущего
        нет); щелчок по первому и play — непрослушанные играют по порядку."""
        self.start_with(A0, A1, B0)
        self.assertEqual([A0], self.playback.played)
        self.playback.at = 0.3
        self.player.shutdown()
        self.assertEqual(sorted([A0, A1, B0]), sorted(p.name for p in self.store_dir.iterdir()))
        self.restart()
        self.assertEqual(["aa", "bb"], [self.task_of(m) for m in self.state().messages])
        self.assertEqual(["text aa", "text bb"], [m.text for m in self.state().messages])
        self.assertEqual(("idle", None, []),
                         (self.state().status, self.state().current, self.playback.starts))
        self.play_first()
        self.assertEqual([(A0, 0.0)], self.playback.starts)
        self.finish()
        self.finish()
        self.assertEqual([A0, A1, B0], self.playback.played)
        self.assertEqual(1, len(self.synth.puts) - 1)  # переозвучки нет: кэш актуален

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


    def test_heard_message_is_not_saved_and_its_files_are_deleted(self) -> None:
        self.start_with(A0, B0)
        self.finish()
        self.player.shutdown()
        self.assertEqual([B0], [p.name for p in self.store_dir.iterdir()])
        self.restart()
        [unheard] = self.state().messages
        self.assertEqual([self.path(B0)], [s.path for s in unheard.sentences])

    def test_whole_text_in_synthesis_at_exit_is_sent_again_on_play_after_restart(self) -> None:
        """Плеер вышел, пока текст синтезировался разом: синтез прошлого запуска его уже не
        пришлёт (очередь Synthesizer — в процессе), поэтому после перезапуска сообщение не ждёт
        его предложений — play отдаёт текст в синтез заново, и оно звучит."""
        self.player.start()
        self.announce("aa")
        self.player.shutdown()
        self.restart()
        self.synth.ids.append("ee")
        self.player.play_message(self.state().messages[0])
        self.assertEqual((2, ["text aa"], "ee"),
                         (len(self.synth.puts), self.synth.puts[-1]["sentences"], self.task()))
        self.arrive("1000000000000000009_ee_tts_queue_S_ee_s0.wav")
        self.assertEqual(["1000000000000000009_ee_tts_queue_S_ee_s0.wav"], self.playback.played)

    def test_joined_file_of_older_saved_messages_is_deleted_at_start(self) -> None:
        """messages.json до отказа от склейки демона: ключ audio не читается, его файл в store/
        ничей — удаляется на старте, предложения остаются у восстановленного сообщения."""
        self.start_with(A0, A1)
        self.player.shutdown()
        data = json.loads(self.saved_file().read_text())
        data["messages"][0].update({"audio": "tts-1.wav", "created_at": 7.0, "duration_s": 1.0})
        self.saved_file().write_text(json.dumps(data))
        write_wav(self.store_dir / "tts-1.wav", 1.0)
        with self.assertLogs("tts_player.sentence_store", "WARNING"):
            self.restart()
        self.assertEqual(sorted([A0, A1]), sorted(p.name for p in self.store_dir.iterdir()))
        [message] = self.state().messages
        self.assertEqual([self.path(A0), self.path(A1)], [s.path for s in message.sentences])

    def test_store_leftovers_not_in_saved_messages_are_deleted_at_start(self) -> None:
        self.store_dir.mkdir(parents=True)
        write_wav(self.store_dir / B0, SECONDS)
        with self.assertLogs("tts_player.sentence_store", "WARNING"):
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
        self.player.start()
        with self.assertLogs("tts_player.queue", "WARNING"):  # длительность не-WAV не читается
            self.arrive(A0, data=b"not a wav")
        self.arrive(A1)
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
        self.arrive(B0)
        self.assertEqual([A0], self.playback.played)

    def test_shutdown_cancels_pending_retry(self) -> None:
        self.start_with(A0)
        self.playback.fail("no output", True)
        self.player.shutdown()
        self.glib.source_remove.assert_called_once_with(42)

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
        self.player.remove_session(key("S"))
        self.open_session("S", "/w/proj")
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


    def test_on_change_after_each_command(self) -> None:
        self.start_with(A0, A1, B0)
        commands = [self.player.toggle_play_pause, self.player.toggle_play_pause,
                    lambda: self.player.play_message(self.player._queue.messages[1]),
                    lambda: self.player.seek(0.2), lambda: self.player.remove_session(key("S"))]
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
        self.player = self.new_player(pause=self.pause,
                             sessions=Sessions(self.runtime / "sessions.json"),
                             synthesizer=self.synth)
        self.open_session("S", "/w/proj")
        self.player.select_session(key("S"))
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
        self.player = self.new_player(sessions=Sessions(self.runtime / "s2.json"),
                             synthesizer=self.synth)
        self.open_session("S", "/w/proj")
        self.player.select_session(key("S"))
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
        self.player = self.new_player(pause=pause,
                             sessions=Sessions(self.runtime / "sessions.json"),
                             synthesizer=self.synth)
        self.addCleanup(self.player.shutdown)
        self.open_session("S", "/w/proj")
        self.player.select_session(key("S"))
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
    """Ворота диктовки (DictationGate: открываются сразу с концом диктовки). Закрылись при
    playing — пауза пользователя, как ⏸, на начале прерванного предложения; открытие её не
    снимает, продолжает ▶. Новый звук за закрытыми воротами не начинается, ждёт открытия."""

    def setUp(self) -> None:
        super().setUp()
        self.gate = DictationGate()
        self.pause = FakePause()
        ids = iter(range(100, 1000))
        self.glib.timeout_add.side_effect = lambda ms, callback, *data: next(ids)
        self.player = self.new_player(pause=self.pause,
                             sessions=Sessions(self.runtime / "sessions.json"),
                             synthesizer=self.synth,
                             dictation=self.gate)
        self.open_session("S", "/w/proj")
        self.player.select_session(key("S"))
        self.playback = self.player._playback
        self.player.on_change = self.states.append

    def dictate(self) -> None:
        """Диктовка началась. Плеер уже звучал для других — её pause_playing (играющих на паузу)
        отвечен: никто не играл; иначе ответ на паузу начала речи даёт тест."""
        pending, spoke = len(self.pause._done), self.player._spoke
        self.gate.set_dictating(True)
        if len(self.pause._done) > pending and spoke:
            self.pause.answer(False)

    def sounding_second_sentence(self) -> None:
        """Ответ A0 A1 звучит без паузы других (никто не встал): A1 с 0.5 с, в нём 0.2 с."""
        self.start_with(A0, A1)
        self.pause.answer(False)
        self.finish()
        self.assertEqual([(A0, 0.0), (A1, 0.0)], self.playback.starts)
        self.playback.at = 0.2

    def test_close_while_sounding_pauses_at_sentence_start(self) -> None:
        """Диктовка при звуке — пауза пользователя, как ⏸, на начале прерванного предложения."""
        self.sounding_second_sentence()
        stops = self.playback.stops
        self.dictate()
        state = self.state()
        self.assertGreater(self.playback.stops, stops)
        self.assertIsNone(self.playback.playing)
        self.assertEqual("paused", state.status)
        self.assertAlmostEqual(0.5, state.position_s)
        self.assertEqual(self.states[-1], state)

    def test_open_keeps_pause_play_resumes_interrupted_sentence(self) -> None:
        self.sounding_second_sentence()
        self.dictate()
        self.gate.set_dictating(False)
        self.assertEqual("paused", self.state().status)
        self.assertEqual(2, len(self.playback.starts))
        self.player.toggle_play_pause()  # ▶ — пауза пользователя держала других: новой паузы нет,
        # вторая pause_playing — от начала диктовки
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)
        self.assertEqual([(A1, 0.0)], self.playback.starts[2:])
        self.assertEqual("playing", self.state().status)

    def test_seek_while_closed_stays_paused_play_from_new_position(self) -> None:
        self.sounding_second_sentence()
        self.dictate()
        self.player.seek(0.3)
        self.assertEqual(("paused", 2), (self.state().status, len(self.playback.starts)))
        self.assertAlmostEqual(0.3, self.state().position_s)
        self.gate.set_dictating(False)
        self.assertEqual(2, len(self.playback.starts))
        self.player.toggle_play_pause()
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
        # за закрытыми воротами для других плеер звучит: ▶ новой паузы не ставит (вторая —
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

    def test_waiting_for_next_sentence_pauses_and_stays_paused(self) -> None:
        self.player.start()
        self.arrive(A0)
        self.pause.answer(False)
        self.finish()  # ждём следующее предложение: playing без звука
        self.dictate()
        self.assertEqual("paused", self.state().status)
        self.arrive(A1)
        self.gate.set_dictating(False)
        self.assertEqual([A0], self.playback.played)
        self.assertEqual("paused", self.state().status)

    def test_others_stay_paused_while_closed_and_after(self) -> None:
        self.start_with(A0, A1)
        self.pause.answer(True)
        self.player._gap_over()
        self.assertEqual([A0], self.playback.played)
        self.dictate()
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)
        self.gate.set_dictating(False)
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)
        self.assertEqual([A0], self.playback.played)
        self.assertEqual([], self.resume_timers())

    def resume_timers(self) -> list[Callable[[], bool]]:
        """Колбэки таймеров продолжения других (RESUME), в порядке постановки."""
        return [c.args[1] for c in self.glib.timeout_add.call_args_list
                if c.args[1].__name__ == RESUME]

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

    def test_dictation_during_speech_others_stay_paused_after_stop(self) -> None:
        """Музыка, стоявшая ради речи, по диктовке забыта: ⏹ озвучки её не продолжает."""
        self.start_with(A0, A1)
        self.pause.answer(True)
        self.player._gap_over()
        self.dictate()
        self.assertEqual("paused", self.state().status)
        self.gate.set_dictating(False)
        self.player.stop()
        self.assertEqual([], self.resume_timers())
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)

    def test_new_message_during_dictation_sounds_after_open_others_stay_paused(self) -> None:
        """Озвучка, начатая за воротами, — та же речь для других: второй паузы и тишины до
        речи нет, звук с открытием ворот; вставшие по диктовке забыты — после конца озвучки
        продолжать некого."""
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
        self.assertEqual([], self.resume_timers())

    def test_dictation_in_idle_forgets_paused_others(self) -> None:
        """Музыка и видео, вставшие на паузу по диктовке, остаются стоять: после ответа
        pause_playing плеер забывает их (forget), продолжения нет."""
        self.player.start()
        self.dictate()
        self.assertEqual(0, self.pause.forgets)
        self.pause.answer(True)
        self.assertEqual(1, self.pause.forgets)
        self.gate.set_dictating(False)
        for timer in self.resume_timers():
            timer()
        self.assertEqual(["pause_playing"], self.pause.calls)

    def test_dictation_during_speech_forgets_others_paused_by_speech(self) -> None:
        self.start_with(A0, A1)
        self.pause.answer(True)
        self.player._gap_over()
        self.dictate()
        self.assertEqual(1, self.pause.forgets)

    def test_dictation_while_speech_pause_pending_forgets_after_its_answer(self) -> None:
        self.start_with(A0, A1)  # pause_playing начала речи ещё без ответа
        self.gate.set_dictating(True)
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.assertEqual(0, self.pause.forgets)
        self.pause.answer(True)
        self.assertEqual(1, self.pause.forgets)

    def test_pause_others_off_dictation_forgets_nothing(self) -> None:
        self.player.apply_prefs(Prefs(pause_others=False))
        self.player.start()
        self.dictate()
        self.assertEqual(0, self.pause.forgets)

    def test_pause_others_unchecked_after_dictation_resumes_nobody(self) -> None:
        self.player.start()
        self.dictate()
        self.pause.answer(True)
        self.player.apply_prefs(Prefs(pause_others=False))
        self.gate.set_dictating(False)
        self.assertEqual([], self.resume_timers())
        self.assertEqual(["pause_playing"], self.pause.calls)

    def test_pause_others_off_dictation_does_not_pause_others(self) -> None:
        self.player.apply_prefs(Prefs(pause_others=False))
        self.player.start()
        self.dictate()
        self.gate.set_dictating(False)
        self.assertEqual([], self.pause.calls)

    def test_close_during_output_retry_cancels_retry_and_pauses(self) -> None:
        self.sounding_second_sentence()
        self.playback.fail("no output", True)
        self.dictate()
        self.glib.source_remove.assert_any_call(42)
        self.assertEqual("paused", self.state().status)
        self.assertAlmostEqual(0.5, self.state().position_s)
        self.gate.set_dictating(False)
        self.assertEqual(2, len(self.playback.starts))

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


class PlayerMessagesTest(PlayerCase):
    """Сообщение сервера → текст → задача синтеза; сессии в sessions.json."""

    def manual(self) -> None:
        """Как PlayerPrefsTest.manual: плеер сам ничего не начинает."""
        self.player._starts_by_itself = lambda: False

    def test_message_goes_to_synthesis_with_voice_of_settings_and_appears(self) -> None:
        self.synth.ids.append("aa")
        message = self.created("aa")
        self.feed.deliver()
        self.assertEqual([{"sentences": ["text aa"], "voice": VOICE, "session_id": "S"}],
                         self.synth.puts)
        state = self.states[-1]
        self.assertEqual([message], state.messages)
        self.assertEqual((SERVER, "S", 1, "proj", "text aa", VOICE, {"aa"}, [], AT_S, True),
                         (message.server, message.session_id, message.number, message.project,
                          message.text, message.voice, message.task_ids, message.sentences,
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

    def test_logs_message_line(self) -> None:
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.created("aa")
        self.assertIn(f"message S 1 {SERVER}", [r.getMessage() for r in logs.records])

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
                self.player.take_sentence(Sentence(int(match["recv_ns"]), match["task_id"], "S",
                                                  "aa", 0, path))
            self.assertFalse(path.exists())
        self.assertEqual(([], []), (self.state().messages, self.playback.played))

    def test_open_and_remove_session_change_sessions_json_and_log(self) -> None:
        path = self.runtime / "sessions.json"
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.open_session("u1", "/p/TTSReader")
        self.assertIn(f"session add u1 {SERVER}", "\n".join(logs.output))
        data = json.loads(path.read_text())
        self.assertEqual(({"server": SERVER, "id": "S"},
                          [{"server": SERVER, "id": "S", "project": "proj"},
                           {"server": SERVER, "id": "u1", "project": "TTSReader"}]),
                         (data["active"], data["sessions"]))
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.player.remove_session(key("u1"))
        self.assertIn(f"session remove u1 {SERVER}", "\n".join(logs.output))
        self.assertEqual([{"server": SERVER, "id": "S", "project": "proj"}],
                         json.loads(path.read_text())["sessions"])

    def test_duplicate_open_and_unknown_remove_are_not_logged(self) -> None:
        self.open_session("u1", "/p/X")
        with self.assertNoLogs("tts_player.player", "INFO"):
            self.open_session("u1", "/p/X")
            self.player.remove_session(key("nope"))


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

    Q = replace(VOICE, voice="q")

    def test_fresh_cache_plays_without_new_task(self) -> None:
        self.heard_a()
        self.player.toggle_play_pause()
        self.assertEqual(1, len(self.synth.puts))
        self.assertEqual((A0, 0.0), self.playback.starts[-1])

    def test_stale_persona_revoices_with_current_persona(self) -> None:
        message = self.heard_a()
        self.use_voice(voice="q")
        self.synth.ids.append("ee")
        self.player.toggle_play_pause()
        self.assertEqual(self.put_of("aa", self.Q), self.synth.puts[-1])
        self.assertFalse(any(self.path(name).exists() for name in (A0, A1)))
        self.assertEqual(({"aa", "ee"}, self.Q, [], False),
                         (message.task_ids, message.voice, message.sentences, message.heard))
        self.assertEqual(("playing", 0.0), (self.state().status, self.state().position_s))
        played = list(self.playback.played)
        self.arrive(self.NEW0)
        self.assertEqual(played + [self.NEW0], self.playback.played)

    def test_stale_speed_revoices(self) -> None:
        self.heard_a()
        self.use_voice(speed=1.5)
        self.synth.ids.append("ee")
        self.player.toggle_play_pause()
        self.assertEqual(self.put_of("aa", replace(VOICE, speed=1.5)), self.synth.puts[-1])

    def test_stale_speaker_or_lang_revoices(self) -> None:
        for change in ({"speaker": 4}, {"lang": "en"}):
            with self.subTest(change=change):
                self.setUp()
                self.heard_a()
                self.use_voice(**change)
                self.player.toggle_play_pause()
                self.assertEqual(self.put_of("aa", replace(VOICE, **change)),
                                 self.synth.puts[-1])

    def test_message_in_flight_is_not_revoiced(self) -> None:
        """Задача сообщения ещё синтезируется: оно играет, как растёт, без новой задачи."""
        self.start_with(A0)
        self.announce("bb")  # у второго сообщения нет предложений: «aa» ещё не завершено
        self.player.toggle_play_pause()
        self.player.play_message(self.player._queue.messages[1])
        self.use_voice(voice="q")
        puts = len(self.synth.puts)
        self.player.play_message(self.player._queue.messages[0])
        self.assertEqual(puts, len(self.synth.puts))
        self.assertEqual((A0, 0.0), self.playback.starts[-1])

    def test_click_while_paused_revoices(self) -> None:
        self.start_with(A0, B0)
        self.finish()
        self.finish()
        self.player.toggle_play_pause()
        self.assertEqual("paused", self.state().status)
        self.use_voice(voice="q")
        self.synth.ids.append("ee")
        self.player.play_message(self.state().messages[0])
        self.assertEqual(self.put_of("aa", self.Q), self.synth.puts[-1])

    def test_click_while_playing_revoices_at_once(self) -> None:
        self.start_with(A0, B0)
        self.finish()
        self.finish()
        self.assertEqual("playing", self.state().status)
        self.use_voice(voice="q")
        self.synth.ids.append("ee")
        self.player.play_message(self.state().messages[0])
        self.assertEqual(self.put_of("aa", self.Q), self.synth.puts[-1])
        self.assertEqual("playing", self.state().status)

    def test_auto_transition_revoices_stale_next(self) -> None:
        self.start_with(A0, B0)
        self.finish()
        self.finish()
        self.use_voice(voice="q")
        self.synth.ids.append("ee")
        self.player.play_message(self.state().messages[0])
        self.player.toggle_play_pause()
        self.arrive(self.NEW0)
        self.end_by_count("ee")
        self.synth.ids.append("ff")
        self.finish()
        self.assertEqual(self.put_of("bb", self.Q), self.synth.puts[-1])
        self.assertEqual(("playing", "ff"), (self.state().status, self.task()))

    def test_silent_message_is_skipped_by_auto_transition_and_voiced_on_user_play(self) -> None:
        """Задача A не дала звука, первое предложение B пришло в idle: играет само B, автозапуск
        через A не идёт и в демон её заново не ставит (A не прослушано); play пользователя на A
        переозвучивает."""
        self.player.start()
        self.announce("aa")
        self.announce("bb")
        self.synth.ids.append("ee")
        self.arrive(B0)
        a, b = self.state().messages
        self.assertEqual((["text aa", "text bb"], b, [B0], False),
                         ([p["sentences"][0] for p in self.synth.puts], self.state().current,
                          self.playback.played, a.heard))
        self.play_at(0)
        self.assertEqual(self.put_of("aa"), self.synth.puts[-1])
        self.assertEqual((a, "ee", False), (self.state().current, self.task(), a.heard))

    def test_silent_next_message_is_skipped_at_auto_transition(self) -> None:
        self.start_with(A0)
        self.announce("bb")
        self.announce("cc")
        self.arrive(C0)
        self.finish()
        self.assertEqual([A0, C0], self.playback.played)
        self.assertEqual(3, len(self.synth.puts))
        self.assertTrue(self.state().messages[1].heard)

class PlayerSessionsTest(PlayerCase):
    """Очереди по сессиям (вход плеера «сессии»): в демон — только задачи активной при молчащем
    своём тексте, остальное — отложенный текст в хвост своей сессии; переключение, очистка,
    завершение, перезапуск. Активна S (setUp), B — в списке."""

    B1 = "1000000000000000011_b1_tts_queue_B_b1_s0.wav"
    B2 = "1000000000000000012_b2_tts_queue_B_b2_s0.wav"
    C1 = "1000000000000000021_c1_tts_queue_C_c1_s0.wav"

    def setUp(self) -> None:
        super().setUp()
        self.open_session("B", "/w/other")
        self.player.select_session(key("S"))  # новая B открылась сама: активной снова S

    def hook(self, task_id: str, session: str, player: Player | None = None) -> Message:
        """Сообщение сервера; id задачи синтеза не запасён: в синтез оно уйти не должно."""
        message = self.created(task_id, session, player)
        self.feed.deliver()
        return message

    def deliver(self, name: str) -> Path:
        """Предложение, пришедшее через API, без задачи хука (в отличие от arrive)."""
        path = self.store_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        write_wav(path, SECONDS)
        match = NAME_PATTERN.match(name)
        self.player.take_sentence(Sentence(int(match["recv_ns"]), match["task_id"],
                                          match["session_id"], match["token"],
                                          int(match["index"]), path))
        return path

    def messages(self, session: str) -> list[Message]:
        return self.player._queues[key(session)].messages

    def voiced(self, task: str, session: str) -> dict:
        """Задача синтеза отложенного, поставленная до деления: голос настроек и текст."""
        return {"sentences": [f"text {task}"], "voice": VOICE, "session_id": session}

    def b_playing(self) -> Path:
        """B выбрана, её отложенное b1 озвучено по play/pause и играет; файл предложения."""
        self.hook("b1", "B")
        self.player.select_session(key("B"))
        self.synth.ids.append("b1")
        self.player.toggle_play_pause()
        self.feed.deliver()
        return self.deliver(self.B1)

    def test_task_of_active_goes_to_daemon_and_list(self) -> None:
        self.announce("aa")
        self.assertEqual(1, len(self.synth.puts))
        [message] = self.state().messages
        self.assertEqual(({"aa"}, False), (message.task_ids, message.deferred))

    def test_task_of_inactive_is_deferred_and_not_sent(self) -> None:
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.hook("b1", "B")
        self.assertEqual([], self.synth.puts)
        [message] = self.messages("B")
        self.assertEqual((True, False, None), (message.deferred, message.sent, message.text))
        self.assertEqual([], self.state().messages)
        self.assertIn(f"message B 1 {SERVER} deferred", [r.getMessage() for r in logs.records])

    def test_task_of_active_while_held_is_deferred(self) -> None:
        self.player.hold()
        self.hook("s1", "S")
        self.assertEqual([], self.synth.puts)
        [message] = self.state().messages
        self.assertTrue(message.deferred)

    def test_select_stops_without_focus_then_play_voices_last_deferred(self) -> None:
        self.player.start()
        self.arrive(A0)
        self.hook("b1", "B")
        self.hook("b2", "B")
        b1, b2 = self.messages("B")
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.player.select_session(key("B"))
        self.assertIn(f"session select B {SERVER}", [r.getMessage() for r in logs.records])
        state = self.state()
        self.assertEqual((None, key("B"), None, "idle", 0.0, [b1, b2]),
                         (self.playback.playing, state.active, state.current, state.status,
                          state.position_s, state.messages))
        self.assertFalse(self.player._queue.is_started(b1))
        self.assertEqual({"server": SERVER, "id": "B"}, json.loads((self.runtime / "sessions.json").read_text())["active"])
        self.synth.ids.append("b2")
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.player.toggle_play_pause()
        self.assertIn(f"voice deferred B: {VOICE}", [r.getMessage() for r in logs.records])
        self.feed.deliver()
        self.assertEqual(self.voiced("b2", "B"), self.synth.puts[-1])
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
        self.player.select_session(key("B"))
        b1, b2 = self.messages("B")
        self.synth.ids.append("b2")
        self.player.play_message(b2)
        self.feed.deliver()
        self.deliver(self.B2)
        self.finish()
        self.end_by_count("b2")
        return b1, b2

    def test_end_of_last_waits_and_does_not_go_back_to_earlier_unheard(self) -> None:
        b1, b2 = self.play_last_deferred_to_end()
        state = self.state()
        self.assertEqual(("idle", None, True), (state.status, state.current, b2.heard))
        self.assertEqual([self.B2], self.playback.played)
        self.assertEqual([self.voiced("b2", "B")], self.synth.puts)
        self.assertEqual((False, True), (b1.heard, b1.deferred))

    def test_new_message_after_end_plays_itself_not_earlier_unheard(self) -> None:
        b1, _ = self.play_last_deferred_to_end()
        self.synth.ids.append("b3")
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
        self.feed.deliver()  # текст следующего отложенного скачан заранее
        self.finish()
        deferred = self.state().messages[1]
        self.synth.ids.append("ab")
        self.end_by_count()
        self.assertEqual(self.voiced("ab", "S"), self.synth.puts[-1])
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
            self.player.select_session(key("S"))
            self.player.select_session(key("X"))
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
        puts = len(self.synth.puts)
        self.hook("s2", "S")
        self.arrive(A1)
        self.assertEqual((None, "idle", puts), (self.playback.playing, self.state().status,
                                                len(self.synth.puts)))
        self.assertTrue(self.messages("S")[-1].deferred)

    def test_move_session_reorders_list_and_keeps_active_and_sound(self) -> None:
        self.start_with(A0)
        playing = self.playback.playing
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.player.move_session(key("B"), 0)
        self.assertIn("session move B 0", [r.getMessage() for r in logs.records])
        state = self.state()
        self.assertEqual((["B", "S"], key("S"), playing),
                         ([s.id for s in state.sessions], state.active, self.playback.playing))
        saved = json.loads((self.runtime / "sessions.json").read_text())["sessions"]
        self.assertEqual(["B", "S"], [s["id"] for s in saved])

    def test_move_session_to_same_place_changes_nothing(self) -> None:
        with self.assertNoLogs("tts_player.player", "INFO"):
            self.player.move_session(key("S"), 0)
        self.assertEqual(["S", "B"], [s.id for s in self.state().sessions])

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
        self.player.select_session(key("S"))
        self.assertEqual([a], self.state().messages)
        self.assertTrue(self.player._queue.is_started(a))
        self.assertTrue(self.path(A0).exists())

    def test_late_sentence_of_left_session_joins_its_message_and_does_not_play(self) -> None:
        self.start_with(A0)
        self.player.select_session(key("B"))
        self.deliver(A1)
        self.assertEqual([A0], self.playback.played)
        [a] = self.messages("S")
        self.assertEqual([A0, A1], [s.path.name for s in a.sentences])
        self.assertEqual(("idle", None), (self.state().status, self.state().current))

    def test_sentence_of_other_session_ends_waiting_current_by_common_order(self) -> None:
        """aa поставлена раньше b1: предложение b1 (сессия B) завершает ожидающее aa."""
        self.player.start()
        self.announce("aa")
        self.player.select_session(key("B"))
        self.synth.ids.append("b1")
        self.hook("b1", "B")
        self.player.toggle_play_pause()
        self.player.select_session(key("S"))
        self.player.toggle_play_pause()
        self.deliver(A0)
        self.finish()
        self.assertEqual("playing", self.state().status)
        self.deliver(self.B1)
        aa = self.messages("S")[0]
        self.assertEqual(("idle", None, True, [A0]),
                         (self.state().status, self.state().current, aa.heard,
                          self.playback.played))

    def test_select_clears_output_failure(self) -> None:
        self.start_with(A0)
        self.playback.fail("no output", True)
        self.assertTrue(self.state().output_down)
        self.player.select_session(key("B"))
        self.assertFalse(self.state().output_down)
        self.glib.source_remove.assert_called_with(42)

    def test_remove_session_before_start_does_not_raise(self) -> None:
        sessions = Sessions(self.runtime / "sessions.json")
        sessions.load()  # S и B из setUp
        player = self.new_player(sessions=sessions,
                        synthesizer=self.synth)
        player.remove_session(key("B"))
        self.said("x", player=player)
        self.assertEqual((["S"], 1), ([s.id for s in player.state().sessions],
                                      len(player.state().messages)))


    def test_remove_inactive_deletes_its_files_and_active_plays_on(self) -> None:
        b_file = self.b_playing()
        self.player.select_session(key("S"))
        self.arrive(A0)
        self.player.remove_session(key("B"))
        self.assertFalse(b_file.exists())
        self.assertNotIn(key("B"), self.player._queues)
        self.assertEqual(("playing", key("S"), self.path(A0)),
                         (self.state().status, self.state().active, self.playback.playing))

    def test_remove_active_stops_and_late_sentences_are_foreign(self) -> None:
        self.start_with(A0)
        self.player.remove_session(key("S"))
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
        self.assertEqual(([Session(SERVER, "S", "proj"), Session(SERVER, "B", "other")], key("S")),
                         (state.sessions, state.active))

    def test_added_session_does_not_interrupt_active(self) -> None:
        """Новая сессия при активной только встаёт в список: звучащая играет дальше."""
        self.start_with(A0)
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.open_session("C", "/w/c")
        state = self.state()
        self.assertEqual((key("S"), "playing", self.path(A0)),
                         (state.active, state.status, self.playback.playing))
        self.assertEqual([f"session add C {SERVER}"], [m.split(":", 2)[2] for m in logs.output])
        self.assertIn(Session(SERVER, "C", "c"), state.sessions)
        self.assertEqual({"server": SERVER, "id": "S"}, json.loads((self.runtime / "sessions.json").read_text())["active"])

    def test_added_session_active_when_none_is(self) -> None:
        self.player.close_session()
        self.open_session("C", "/w/c")
        puts = len(self.synth.puts)
        self.hook("c1", "C")
        self.assertEqual(key("C"), self.state().active)
        self.assertEqual(puts + 1, len(self.synth.puts))  # не отложено: C активна

    def test_typed_session_becomes_active_and_previous_closes(self) -> None:
        """session select (ввод текста в сессии) — как клик по папке: звук стоп, фокуса нет."""
        self.start_with(A0)
        self.open_session("C", "/w/c")
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.player.select_session(key("C"))
        state = self.state()
        self.assertEqual((key("C"), "idle", None, None, []),
                         (state.active, state.status, state.current, self.playback.playing,
                          state.messages))
        self.assertEqual([f"session select C {SERVER}"], [m.split(":", 2)[2] for m in logs.output])
        self.assertEqual(1, len(self.messages("S")))  # прежняя только закрыта
        puts = len(self.synth.puts)
        self.hook("c1", "C")
        self.assertEqual(puts + 1, len(self.synth.puts))  # ответы играют уже в C

    def test_autoplay_off_new_session_stays_closed_and_its_answer_deferred(self) -> None:
        """Отжатая ⏩: новая сессия — закрытая папка даже без открытой; её ответ отложен."""
        self.player.apply_prefs(Prefs(autoplay=False))
        self.player.close_session()
        self.open_session("C", "/w/c")
        puts = len(self.synth.puts)
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.hook("c1", "C")
        self.assertIsNone(self.state().active)
        self.assertEqual(puts, len(self.synth.puts))
        self.assertTrue(any("deferred" in line for line in logs.output))
        self.assertFalse(self.state().autoplay)

    def test_autoplay_off_typed_session_is_not_selected(self) -> None:
        self.player.apply_prefs(Prefs(autoplay=False))
        self.start_with(A0)
        self.open_session("C", "/w/c")
        with self.assertNoLogs("tts_player.player", "INFO"):
            self.player.select_typed_session(key("C"))
        self.assertEqual((key("S"), "playing", self.path(A0)),
                         (self.state().active, self.state().status, self.playback.playing))

    def test_autoplay_on_typed_session_is_selected(self) -> None:
        self.open_session("C", "/w/c")
        self.player.select_typed_session(key("C"))
        self.assertEqual(key("C"), self.state().active)

    def test_autoplay_off_clicked_session_plays_new_answers(self) -> None:
        """Отжатая ⏩ не мешает открытой кликом папке: её ответы уходят демону сразу."""
        self.player.apply_prefs(Prefs(autoplay=False))
        self.open_session("C", "/w/c")
        self.player.select_session(key("C"))
        puts = len(self.synth.puts)
        self.hook("c1", "C")
        self.assertEqual((key("C"), puts + 1), (self.state().active, len(self.synth.puts)))

    def test_closed_then_opened_makes_new_session_active(self) -> None:
        """/clear: сервер закрывает сессию и открывает новую в той же папке."""
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.player.session_closed(SERVER, "S")
            self.open_session("C", "/w/other-cwd")
        self.assertEqual(key("C"), self.state().active)
        self.assertEqual([f"session closed S {SERVER}", f"session add C {SERVER}"],
                         [m.split(":", 2)[2] for m in logs.output])

    def test_remove_active_leaves_no_active(self) -> None:
        self.player.remove_session(key("S"))
        self.assertIsNone(self.state().active)

    def test_closing_unknown_session_does_nothing_and_logs_nothing(self) -> None:
        with self.assertNoLogs("tts_player.player", "INFO"):
            self.player.session_closed(SERVER, "nope")
        self.assertEqual(key("S"), self.state().active)



    def test_first_session_in_empty_list_becomes_active(self) -> None:
        self.player.remove_session(key("S"))
        self.player.remove_session(key("B"))
        self.open_session("D", "/w/d")
        self.assertEqual(key("D"), self.state().active)

    def test_restart_restores_messages_by_session_and_drops_unlisted(self) -> None:
        self.open_session("C", "/w/c")
        self.player.select_session(key("C"))
        self.announce("c1", "C")
        c_file = self.deliver(self.C1)
        self.player.select_session(key("S"))
        self.player.start()
        self.arrive(A0)
        self.hook("b1", "B")
        self.player.shutdown()
        self.assertTrue(c_file.exists())
        sessions = Sessions(self.runtime / "sessions.json")
        sessions.load()
        sessions.remove(key("C"))
        with self.assertLogs("tts_player", "INFO"):
            self.restart()
        self.assertEqual(["text aa"], [m.text for m in self.messages("S")])
        [b1] = self.messages("B")
        self.assertEqual((None, True, False), (b1.text, b1.deferred, b1.sent))
        self.assertNotIn(key("C"), self.player._queues)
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
        """Тексты сообщений сессии на сервере (у ядра текст может быть ещё не скачан)."""
        return [self.feed.texts[(m.server, m.session_id, m.number)] for m in self.messages(session)]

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
        queue_b = self.player._queues[key("B")]
        for task in ("b1", "b2", "b3"):
            number = next(self.number_seq)
            self.feed.texts[(SERVER, "B", number)] = f"text {task}"
            queue_b.insert(Message(SERVER, "B", number, text=f"text {task}", sent=False,
                                   deferred=True))
        self.player.select_session(key("B"))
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
        self.assertEqual((key("S"), "idle", None, []),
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


class PlayerSentenceSplitTest(PlayerCase):
    """Конец сообщения, отданного в синтез разом (деления ещё нет — здесь делителя нет), по
    числу его предложений: сообщение завершено, когда у его задачи пришли (или сорвались) все
    индексы 0…n−1, — без предложения следующей задачи. Деление приходит позже (_on_split), как
    у дорожки, начатой до ответа делителя."""

    def setUp(self) -> None:
        super().setUp()
        self.player.start()

    def split(self, task_id: str, count: int) -> None:
        message = next(m for m in self.player._queue.messages if task_id in m.task_ids)
        self.player._on_split(message, [f"s{i}." for i in range(count)])

    def test_whole_text_goes_to_synthesis_as_its_speech_sentences(self) -> None:
        text = "Раз. Смотри `код` в [доке](http://x.y). Три!"
        self.synth.ids.append("aa")
        self.said(text)
        self.assertEqual([{"sentences": speech_sentences(text), "voice": VOICE,
                           "session_id": "S"}], self.synth.puts)
        self.assertEqual(VOICE, self.state().messages[0].voice)

    def test_voice_of_settings_goes_to_synthesis(self) -> None:
        self.use_voice(voice="other", speaker=1, lang="en", speed=2.0)
        self.announce("aa")
        self.assertEqual(SpeechVoice("other", 1, "en", 2.0), self.synth.puts[-1]["voice"])

    def test_nothing_to_speak_is_not_sent_and_does_not_wait(self) -> None:
        text = "```\nprint(1)\n```"
        self.assertEqual([], speech_sentences(text))
        self.said(text)
        self.player.play_message(self.state().messages[0])
        self.assertEqual([], self.synth.puts)
        self.assertEqual(("idle", True), (self.state().status, self.state().messages[0].heard))

    def test_single_sentence_ends_right_after_it(self) -> None:
        """Число пришло раньше предложения: сообщение из одного предложения кончается сразу
        после него — «растущим», ждущим предложения, оно не остаётся."""
        self.announce("aa")
        self.split("aa", 1)
        self.arrive(A0)
        self.assertEqual([A0], self.playback.played)
        self.finish()
        state = self.state()
        self.assertEqual(("idle", None), (state.status, state.current))
        self.assertTrue(state.messages[0].heard)

    def test_long_message_ends_at_last_index(self) -> None:
        self.announce("aa")
        self.split("aa", 3)
        for name in (A0, A1, A2):
            self.arrive(name)
        for _ in range(3):
            self.finish()
        self.assertEqual([A0, A1, A2], self.playback.played)
        self.assertEqual(("idle", None), (self.state().status, self.state().current))
        self.assertTrue(self.state().messages[0].heard)

    def test_split_after_last_sentence_ends_waiting_message(self) -> None:
        """Ответ делителя асинхронный: пришёл, когда сообщение уже доиграно и ждёт, — конец."""
        self.announce("aa")
        self.arrive(A0)
        self.finish()
        self.assertEqual("playing", self.state().status)
        self.split("aa", 1)
        self.assertEqual(("idle", None), (self.state().status, self.state().current))
        self.assertTrue(self.state().messages[0].heard)

    def test_split_of_unfinished_message_keeps_waiting(self) -> None:
        self.announce("aa")
        self.arrive(A0)
        self.finish()
        self.split("aa", 2)
        self.assertEqual("playing", self.state().status)
        self.arrive(A1)
        self.finish()
        self.assertEqual("idle", self.state().status)

    def test_without_split_end_comes_with_sentence_of_later_task(self) -> None:
        """Деления нет: доигранное сообщение ждёт, конец — по предложению поздней задачи."""
        self.announce("aa")
        self.arrive(A0)
        self.finish()
        self.assertEqual("playing", self.state().status)
        self.arrive(B0)
        self.assertEqual(("playing", "bb"), (self.state().status, self.task()))
        self.assertTrue(self.state().messages[0].heard)
        self.assertEqual([A0, B0], self.playback.played)

    def test_failed_sentence_ends_message_unheard_with_error(self) -> None:
        """Сервис не синтезировал предложение 1: оно не звучит, сообщение кончается, но не
        прослушано; в снимке — строка ошибки."""
        self.announce("aa")
        self.split("aa", 2)
        self.arrive(A0)
        self.player._on_synthesis_failed("aa", 1, "сервис ответил 500")
        self.assertEqual("сервис ответил 500", self.state().error)
        self.finish()
        message = self.state().messages[0]
        self.assertEqual(("idle", False, {1}), (self.state().status, message.heard,
                                                message.failed))
        self.assertEqual([A0], self.playback.played)

    def test_leaving_message_with_failed_sentence_keeps_it_unheard(self) -> None:
        """Клик по другой строке: начатое и завершённое со сбоем синтеза — не прослушано, как
        и в конце сообщения."""
        self.announce("aa")
        self.split("aa", 2)
        self.arrive(A0)
        self.player._on_synthesis_failed("aa", 1, "нет связи")
        self.announce("bb")
        self.player.play_message(self.state().messages[1])
        self.assertFalse(self.state().messages[0].heard)

    def test_failed_message_is_voiced_again_on_play(self) -> None:
        self.announce("aa")
        self.split("aa", 2)
        self.arrive(A0)
        self.player._on_synthesis_failed("aa", 1, "нет связи")
        self.finish()
        self.synth.ids.append("ee")
        self.player.play_message(self.state().messages[0])
        message = self.state().messages[0]
        self.assertEqual((self.put_of("aa"), set(), []),
                         (self.synth.puts[-1], message.failed, message.sentences))
        self.assertEqual(("playing", "ee"), (self.state().status, self.task()))

    def test_error_line_goes_with_next_synthesized_sentence(self) -> None:
        self.announce("aa")
        self.player._on_synthesis_failed("aa", 0, "нет связи")
        self.arrive(B0)
        self.assertEqual("", self.state().error)


TEXT3 = "Раз. Два. Три."
SPEECH3 = ["Раз.", "Два.", "Три."]
TEXT4 = "Раз. Два. Три. Четыре."
SPEECH4 = ["Раз.", "Два.", "Три.", "Четыре."]


class PlayerByPiecesTest(PlayerCase):
    """Текст — в синтез по одному предложению (деление — SentenceSplitter): текущему —
    следующее, как только синтез озвучил предыдущее; новому ответу — только первое; ушёл с
    дорожки — её предложения больше не отдаются, вернулся — с первого неотданного."""

    def setUp(self) -> None:
        super().setUp()
        self.splitter = FakeSplitter()
        self.player = self.make_player(Sessions(self.runtime / "sessions.json"))
        self.open_session("S", "/w/proj")
        self.player.select_session(key("S"))
        self.player.start()
        self.recv = 0

    def make_player(self, sessions: Sessions) -> Player:
        player = self.new_player(sessions=sessions, synthesizer=self.synth,
                        splitter=self.splitter)
        self.playback = player._playback
        player.on_change = self.states.append
        return player

    def restart_split(self) -> None:
        """Новый процесс плеера: деление восстановленных запрашивается заново — ответ тем же
        делением, что дал бы SentenceSplitter."""
        self.splitter = FakeSplitter()
        sessions = Sessions(self.runtime / "sessions.json")
        sessions.load()
        self.player = self.make_player(sessions)
        self.player.start()
        self.splitter.answer_pending()

    def hook(self, hook_id: str, text: str = TEXT3) -> Message:
        """Ответ hook_id пришёл с сервера; текст, если он уже нужен плееру, скачан и поделён
        (settle)."""
        message = self.said(text)
        self.settle()
        return message

    def settle(self) -> None:
        """Источник отдал запрошенные тексты, делитель поделил их (speech_sentences)."""
        self.feed.deliver()
        self.splitter.answer_pending()

    def deliver(self, message: Message, index: int) -> str:
        """Синтез озвучил предложение index сообщения message: файл его задачи пришёл."""
        task_id = self.piece_task(message, index)
        self.recv += 1
        path = self.store_dir / f"{1000000000000000000 + self.recv}_{task_id}_tts_queue_S_{task_id}_s0.wav"
        write_wav(path, SECONDS)
        self.player.take_sentence(Sentence(1000000000000000000 + self.recv, task_id, "S",
                                           task_id, 0, path))
        return path.name

    @staticmethod
    def piece_task(message: Message, index: int) -> str:
        return next(t for t, i in message.pieces.items() if i == index)

    def texts(self) -> list[str]:
        return [" ".join(put["sentences"]) for put in self.synth.puts]

    def test_hook_task_asks_split_of_its_text_once(self) -> None:
        self.said(TEXT3)
        self.assertEqual([TEXT3], [text for text, _ in self.splitter.requests])
        self.assertEqual([], self.synth.puts)  # первое предложение — с делением

    def test_new_answer_gets_first_sentence_only_and_plays_by_itself(self) -> None:
        with self.assertLogs("tts_player.player", "INFO") as logs:
            a = self.hook("ha")
        self.assertEqual(["Раз."], self.texts())
        self.assertEqual({"sentences": ["Раз."], "voice": VOICE, "session_id": "S"},
                         self.synth.puts[0])
        self.assertIn("piece S 1/3 1f", [r.getMessage() for r in logs.records])
        a0 = self.deliver(a, 0)
        self.assertEqual((a, "playing", [a0]), (self.state().current, self.state().status,
                                                 self.playback.played))
        self.assertEqual(["Раз.", "Два."], self.texts())  # следующее — сразу, одно
        a1 = self.deliver(a, 1)
        self.assertEqual(["Раз.", "Два.", "Три."], self.texts())
        a2 = self.deliver(a, 2)
        for _ in range(3):
            self.finish()
        self.assertEqual([a0, a1, a2], self.playback.played)
        self.assertEqual(("idle", True), (self.state().status, a.heard))
        self.assertEqual([0, 1, 2], sorted(a.pieces.values()))

    def test_answer_arriving_while_other_plays_gets_only_its_first_sentence(self) -> None:
        a = self.hook("ha")
        self.deliver(a, 0)
        b = self.hook("hb", "Один. Два.")
        self.assertEqual(["Раз.", "Два.", "Один."], self.texts())
        self.deliver(a, 1)
        self.deliver(b, 0)  # первое b — заранее, b не играет и дальше не отдаётся
        self.deliver(a, 2)
        self.assertEqual(["Раз.", "Два.", "Один.", "Три."], self.texts())
        for _ in range(3):
            self.finish()
        self.assertEqual((b, "playing"), (self.state().current, self.state().status))
        self.assertEqual(["Раз.", "Два.", "Один.", "Три.", "Два."], self.texts())

    def test_click_other_stops_feeding_left_and_return_continues_from_first_unsent(self) -> None:
        a = self.hook("ha", TEXT4)
        a0 = self.deliver(a, 0)
        b = self.hook("hb", "Один. Два.")
        a1 = self.deliver(a, 1)
        b0 = self.deliver(b, 0)
        self.assertEqual(["Раз.", "Два.", "Один.", "Три."], self.texts())  # «Три.» в работе
        self.player.play_message(b)
        self.assertEqual((b, b0), (self.state().current, self.playback.played[-1]))
        self.assertEqual("Два.", self.texts()[-1])
        a2 = self.deliver(a, 2)  # синтез договорил одно: оно у a, а «Четыре.» не отдаётся
        self.assertEqual(5, len(self.texts()))
        self.assertEqual(([a0, a1, a2], False), ([s.path.name for s in a.sentences], a.heard))
        self.player.play_message(a)
        self.assertEqual((a, a0), (self.state().current, self.playback.played[-1]))
        self.assertEqual("Четыре.", self.texts()[-1])
        self.assertEqual([0, 1, 2, 3], sorted(a.pieces.values()))

    def test_left_track_gets_nothing_while_other_is_listened(self) -> None:
        """Ушёл с дорожки до прихода её первого предложения: оно приходит, а остальные ждут."""
        a = self.hook("ha")
        b = self.hook("hb", "Один.")
        self.player.play_message(b)
        self.deliver(a, 0)
        self.deliver(b, 0)
        self.assertEqual(["Раз.", "Один."], self.texts())
        self.assertEqual((b, [0]), (self.state().current, list(a.pieces.values())))

    def test_paused_current_is_still_fed(self) -> None:
        a = self.hook("ha")
        self.deliver(a, 0)
        self.player.toggle_play_pause()
        self.assertEqual("paused", self.state().status)
        self.deliver(a, 1)
        self.assertEqual(["Раз.", "Два.", "Три."], self.texts())

    def test_stopped_track_is_not_fed(self) -> None:
        a = self.hook("ha")
        self.deliver(a, 0)
        self.player.stop()
        self.deliver(a, 1)
        self.assertEqual(["Раз.", "Два."], self.texts())

    def test_restart_keeps_what_was_sent_and_continues_from_first_unsent(self) -> None:
        a = self.hook("ha")
        self.deliver(a, 0)
        self.player.stop()
        self.deliver(a, 1)
        self.player.shutdown()
        self.restart_split()
        self.assertEqual([TEXT3], [text for text, _ in self.splitter.requests])
        a = self.player._queue.messages[-1]
        self.assertEqual(({"1f": 0, "2f": 1}, SPEECH3), (a.pieces, a.speech))
        self.player.play_message(a)
        self.assertEqual("Три.", self.texts()[-1])

    def test_sentence_in_synthesis_at_exit_is_sent_again_after_restart_and_plays(self) -> None:
        """Плеер вышел, пока синтезировалось «Два.»: синтез прошлого запуска его уже не пришлёт,
        поэтому после перезапуска оно не числится в работе — отдаётся снова и звучит."""
        a = self.hook("ha")
        a0 = self.deliver(a, 0)
        self.assertEqual(["Раз.", "Два."], self.texts())
        self.player.shutdown()
        self.restart_split()
        a = self.player._queue.messages[-1]
        self.assertEqual({"1f": 0}, a.pieces)
        self.player.play_message(a)
        self.assertEqual(["Раз.", "Два.", "Два."], self.texts())
        a1 = self.deliver(a, 1)
        self.finish()
        self.assertEqual([a0, a1], self.playback.played[-2:])

    def test_changed_voice_drops_sent_sentences_and_starts_over(self) -> None:
        a = self.hook("ha")
        self.deliver(a, 0)
        self.player.stop()
        self.deliver(a, 1)
        self.use_voice(voice="q")
        with self.assertLogs("tts_player.player", "INFO") as logs:
            self.player.play_message(a)
        self.assertTrue(any(r.getMessage().startswith("revoice S") for r in logs.records))
        self.assertEqual(("Раз.", "q", {"3f": 0}, []),
                         (self.texts()[-1], a.voice.voice, a.pieces, a.sentences))
        self.assertEqual("playing", self.state().status)

    def test_changed_speed_drops_sent_sentences_and_starts_over(self) -> None:
        a = self.hook("ha")
        self.deliver(a, 0)
        self.player.stop()
        self.use_voice(speed=2.5)
        self.player.play_message(a)
        self.assertEqual(("Раз.", 2.5, []), (self.texts()[-1], a.voice.speed, a.sentences))

    def test_deferred_next_gets_first_sentence_but_does_not_start_after_stop(self) -> None:
        a = self.hook("ha", "Один.")
        self.deliver(a, 0)
        self.player.hold()
        d = self.hook("hd")  # звучал свой текст: отложено
        self.assertEqual(["Один."], self.texts())
        self.player.release()  # на паузе и ведёт сам: следующему отложенному — текст и первое
        self.settle()
        self.assertEqual(["Один.", "Раз."], self.texts())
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
        self.assertEqual(["Раз.", "Два.", "Три."], self.texts())

    def test_failed_sentence_does_not_sound_and_leaves_message_unheard(self) -> None:
        """Сервис не синтезировал «Два.»: дальше — «Три.», строка ошибки в снимке, звучат
        только готовые, и дозвучавшее сообщение не прослушано."""
        a = self.hook("ha")
        a0 = self.deliver(a, 0)
        self.player._on_synthesis_failed(self.piece_task(a, 1), 0, "сервис ответил 500")
        self.assertEqual(({1}, ["Раз.", "Два.", "Три."], "сервис ответил 500"),
                         (a.failed, self.texts(), self.state().error))
        self.finish()
        self.assertEqual("playing", self.state().status)  # ждёт «Три.»
        a2 = self.deliver(a, 2)
        self.finish()
        self.assertEqual(([a0, a2], "idle", False),
                         (self.playback.played, self.state().status, a.heard))

    def test_leaving_track_with_failed_sentence_keeps_it_unheard(self) -> None:
        a = self.hook("ha", "Один. Два.")
        self.deliver(a, 0)
        self.player._on_synthesis_failed(self.piece_task(a, 1), 0, "нет связи")
        b = self.hook("hb", "Б.")
        self.player.play_message(b)
        self.assertEqual((True, False), (self.player._queue.is_complete(a), a.heard))

    def test_failed_message_is_voiced_again_from_first_sentence_on_play(self) -> None:
        a = self.hook("ha", "Один.")
        self.player._on_synthesis_failed(self.piece_task(a, 0), 0, "нет связи")
        self.player.play_message(a)
        self.assertEqual((["Один.", "Один."], set()), (self.texts(), a.failed))

    def test_sentence_lost_by_synthesis_is_not_resent(self) -> None:
        """Синтез взял позднюю задачу, а файла предложения нет: оно готово без звука, повтора
        нет."""
        a = self.hook("ha", "Один. Два.")
        a0 = self.deliver(a, 0)
        b = self.hook("hb", "Б.")
        b0 = self.deliver(b, 0)  # «Два.» взято раньше «Б.», но не пришло
        self.finish()
        self.assertEqual(["Один.", "Два.", "Б."], self.texts())
        self.assertTrue(a.heard)
        self.assertEqual((b, [a0, b0]), (self.state().current, self.playback.played))

    def test_click_before_split_sends_text_whole(self) -> None:
        self.said(TEXT3)
        a = self.state().messages[-1]
        self.player.play_message(a)
        self.assertEqual([TEXT3], self.texts())
        self.splitter.answer(0, 0, SPEECH3)
        self.assertEqual([TEXT3], self.texts())  # разом отданное по предложениям не дублируется

    def test_whole_text_cut_by_exit_is_sent_again_on_play_after_restart(self) -> None:
        """Текст разом, от которого до выхода пришло только первое предложение: после
        перезапуска деление показывает, что он не договорён, — play отдаёт его заново, а
        пришедшее не играется как целое."""
        self.said(TEXT3)
        a = self.state().messages[-1]
        self.player.play_message(a)
        self.player.stop()
        path = self.store_dir / "1000000000000000001_1f_tts_queue_S_1f_s0.wav"
        write_wav(path, SECONDS)
        self.player.take_sentence(Sentence(1000000000000000001, "1f", "S", "1f", 0, path))
        self.player.shutdown()
        self.restart_split()
        a = self.player._queue.messages[-1]
        self.assertEqual(([], False), (a.sentences, path.exists()))
        self.player.play_message(a)
        self.assertEqual([TEXT3, TEXT3], self.texts())

    def test_shutdown_stops_splitter_and_synthesizer(self) -> None:
        self.player.shutdown()
        self.assertEqual((True, True), (self.splitter.stopped, self.synth.stopped))


class PlayerFeedTest(PlayerCase):
    """Ядро — FeedPort источника серверов (К7): сессии и сообщения без текста, текст — при начале
    проигрывания, прослушанное помнится номером, кэш по срокам."""

    def setUp(self) -> None:
        super().setUp()
        self.player.start()

    def message(self, number: int, session: str = "S", server: str = SERVER) -> Message:
        return next(m for m in self.player._queues[key(session, server)].messages if m.number == number)

    def numbers(self, session: str = "S") -> list[int]:
        return [m.number for m in self.player._queues[key(session)].messages]

    def listed(self, numbers, session: str = "S", done: bool = False) -> None:
        self.player.messages_listed(SERVER, session, [MessageInfo(n, "reply", AT) for n in numbers], done)

    def test_session_opened_is_listed_by_cwd_folder(self) -> None:
        self.open_session("X", "/home/u/Programs/TTSReader/", server=OTHER)
        self.assertIn(Session(OTHER, "X", "TTSReader"), self.state().sessions)

    def test_session_closed_is_removed_here(self) -> None:
        self.announce("aa")
        self.player.session_closed(SERVER, "S")
        self.assertEqual(([], None, []), (self.state().sessions, self.state().active, self.state().messages))

    def test_session_selected_switches_like_typing(self) -> None:
        self.open_session("B")
        self.player.session_selected(SERVER, "B")
        self.assertEqual(key("B"), self.state().active)
        self.player.apply_prefs(Prefs(autoplay=False))
        self.player.session_selected(SERVER, "S")
        self.assertEqual(key("B"), self.state().active)

    def test_created_message_of_active_session_has_no_text_until_fetched(self) -> None:
        message = self.created("aa")
        self.assertEqual((None, [], [(SERVER, "S", message.number)]),
                         (message.text, self.synth.puts, self.feed.fetched))
        self.assertEqual((AT_S, "proj"), (message.received_at, message.project))
        self.synth.ids.append("aa")
        self.feed.deliver()
        self.assertEqual("text aa", message.text)
        self.assertEqual([self.put_of("aa")], self.synth.puts)

    def test_message_of_closed_folder_is_deferred_and_text_fetched_when_played(self) -> None:
        self.open_session("B")
        message = self.created("b1", "B")
        self.assertEqual((True, None, []), (message.deferred, message.text, self.feed.fetched))
        self.player.select_session(key("B"))
        self.player.toggle_play_pause()
        self.assertEqual([(SERVER, "B", message.number)], self.feed.fetched)
        self.assertEqual(("playing", []), (self.state().status, self.synth.puts))
        self.feed.deliver()
        self.assertEqual([{"sentences": ["text b1"], "voice": VOICE, "session_id": "B"}], self.synth.puts)
        self.assertEqual(("playing", message), (self.state().status, self.state().current))

    def test_next_deferred_message_text_is_fetched_ahead(self) -> None:
        self.player.hold()
        first, second = self.created("aa"), self.created("bb")
        self.player.release()
        self.player.play_message(first)
        self.assertEqual([(SERVER, "S", first.number), (SERVER, "S", second.number)], self.feed.fetched)

    def test_no_text_marks_message_and_queue_moves_on(self) -> None:
        self.player.hold()
        first, second = self.created("aa"), self.created("bb")
        self.feed.texts[(SERVER, "S", first.number)] = None  # нет на сервере или нет связи
        self.player.release()
        self.player.play_message(first)
        self.synth.ids.append("bb")
        self.feed.deliver()
        self.assertEqual((True, False), (first.no_text, first.heard))
        self.assertEqual(("playing", second), (self.state().status, self.state().current))
        self.assertEqual([self.put_of("bb")], self.synth.puts)

    def test_message_waiting_for_text_is_not_skipped_by_auto_transition(self) -> None:
        self.start_with(A0)
        message = self.created("bb")
        self.end_by_count()
        self.finish()
        self.assertEqual(("playing", message, False), (self.state().status, self.state().current, message.heard))
        self.synth.ids.append("bb")
        self.feed.deliver()
        self.assertEqual(self.put_of("bb"), self.synth.puts[-1])

    def test_heard_message_is_remembered_and_does_not_come_back(self) -> None:
        self.start_with(A0)
        message = self.message(1)
        self.end_by_count()
        self.finish()
        self.assertTrue(message.heard)
        self.player.server_reset(SERVER, False)
        self.open_session("S")
        self.player.message_created(SERVER, "S", MessageInfo(1, "reply", AT))
        self.assertEqual([], self.numbers())  # новым не возвращается
        self.listed([1, 2])
        self.assertEqual([1, 2], self.numbers())  # страница — история: прослушанное бледным
        self.assertEqual((True, False), (self.message(1).heard, self.message(2).heard))

    def test_title_of_created_and_listed_message_is_kept_without_text(self) -> None:
        """Заголовок сервера — в сообщении сразу, текст ещё не скачан."""
        self.player.start()
        self.open_session("S")
        self.player.message_created(SERVER, "S", MessageInfo(5, "reply", AT, "Новое…"))
        self.player.messages_listed(SERVER, "S", [MessageInfo(3, "reply", AT, "Старое")], False)
        titles = {m.number: (m.title, m.text) for m in self.player._queues[key("S", SERVER)].messages}
        self.assertEqual({3: ("Старое", None), 5: ("Новое…", None)}, titles)

    def heard_first(self) -> None:
        """Сообщение 1 дослушано: его номер запомнен."""
        self.start_with(A0)
        self.end_by_count()
        self.finish()
        self.assertTrue(self.message(1).heard)

    def test_new_epoch_of_server_forgets_its_heard_numbers(self) -> None:
        """Хранилище сервера пересоздано: номера начались заново, прежний номер 1 — новое сообщение."""
        self.heard_first()
        self.player.server_reset(SERVER, True)
        self.open_session("S")
        self.player.message_created(SERVER, "S", MessageInfo(1, "reply", AT))
        self.assertEqual([1], self.numbers())

    def heard_days_ago(self, days: int) -> None:
        """Сообщение 1 дослушано days дней назад (текст хранится prefs.text_cache_days), плеер перезапущен."""
        with mock.patch("tts_player.player.time.time", return_value=time.time() - days * 86400):
            self.heard_first()
        self.player.shutdown()
        self.restart()

    def test_heard_numbers_older_than_server_retention_are_dropped_at_start(self) -> None:
        self.heard_days_ago(SERVER_RETENTION_DAYS + 1)
        self.player.message_created(SERVER, "S", MessageInfo(1, "reply", AT))
        self.assertEqual([1], self.numbers())

    def test_heard_numbers_outlive_short_text_cache_while_server_keeps_messages(self) -> None:
        """Текст хранится день, сервер — месяц: прослушанное позавчера страницей не возвращается."""
        self.prefs = Prefs(text_cache_days=1)
        self.player.apply_prefs(self.prefs)
        self.heard_days_ago(2)
        self.listed([1])
        self.assertTrue(self.message(1).heard)

    def test_heard_number_survives_kill_without_shutdown(self) -> None:
        """Плеер убит без shutdown (kill -9, сбой питания): прослушанное не возвращается новым."""
        self.heard_first()
        self.restart()
        self.player.message_created(SERVER, "S", MessageInfo(1, "reply", AT))
        self.assertNotIn(1, self.numbers())
        self.listed([1])
        self.assertTrue(self.message(1).heard)

    def test_unheard_messages_survive_kill_after_hearing(self) -> None:
        self.start_with(A0)
        self.announce("bb")
        self.end_by_count()
        self.finish()  # aa прослушано, bb ждёт звука
        self.restart()
        self.assertEqual([2], self.numbers())

    def test_names_of_sessions_removed_here_survive_kill_without_shutdown(self) -> None:
        self.player.remove_session(key("S"))
        self.restart()
        self.player.message_created(SERVER, "S", MessageInfo(7, "reply", AT))
        self.assertIn(Session(SERVER, "S", "proj"), self.state().sessions)

    def test_heard_numbers_keep_their_time_across_restart(self) -> None:
        self.heard_first()
        heard_at = self.player._heard[SERVER][1]
        self.player.shutdown()
        self.restart()
        self.assertEqual({SERVER: {1: heard_at}}, self.player._heard)

    def test_text_of_message_in_synthesis_stays_in_cache(self) -> None:
        """Текст озвучиваемого сверх срока не убирается: его деление ещё отдаёт предложения."""
        self.player.hold()
        old = self.created("aa")
        self.player.release()
        old.text = "text aa"
        old.received_at = time.time() - 40 * 86400
        self.player.play_message(old)  # отложенное: текст уходит в синтез разом
        self.player.stop()
        self.assertTrue(self.player._queue.in_flight(old))
        self.player.apply_prefs(Prefs())
        self.assertEqual("text aa", old.text)

    def test_closing_folder_drops_paged_history_to_tail(self) -> None:
        self.listed(range(10, 20))
        self.assertEqual(10, len(self.numbers()))
        self.player.close_session()
        self.assertEqual([15, 16, 17, 18, 19], self.numbers())

    def test_reopened_folder_lists_newest_page_again(self) -> None:
        """Срезанное при закрытии вернётся листанием: источник забывает листание сессии, открытие снова
        просит самую новую страницу."""
        self.open_session("B")
        self.player.select_session(key("B"))
        self.assertEqual([(SERVER, "S")], self.feed.forgotten)
        self.player.select_session(key("S"))
        self.assertEqual([(SERVER, "S"), (SERVER, "B"), (SERVER, "S")], self.feed.older_calls)

    def test_session_closed_by_server_and_opened_again_lists_newest_page_again(self) -> None:
        """session.closed сервера убирает сессию с её историей; session.opened снова — и открытая сессия снова просит
        самую новую страницу: история возвращается без прокрутки."""
        self.player.session_closed(SERVER, "S")
        self.open_session("S")
        self.assertEqual([(SERVER, "S")] * 2, self.feed.older_calls)

    def test_names_of_sessions_removed_here_survive_restart(self) -> None:
        self.player.remove_session(key("S"))
        self.player.shutdown()
        self.restart()
        self.player.message_created(SERVER, "S", MessageInfo(7, "reply", AT))
        self.assertIn(Session(SERVER, "S", "proj"), self.state().sessions)

    def test_names_of_sessions_removed_long_ago_are_dropped(self) -> None:
        self.player.remove_session(key("S"))
        name, removed_at = self.player._names[key("S")]
        self.player._names[key("S")] = (name, removed_at - (SERVER_RETENTION_DAYS + 1) * 86400)
        self.player.shutdown()
        self.restart()
        self.player.message_created(SERVER, "S", MessageInfo(7, "reply", AT))
        self.assertIn(Session(SERVER, "S", ""), self.state().sessions)

    def test_session_reopened_by_message_keeps_its_folder_name(self) -> None:
        self.player.remove_session(key("S"))
        self.player.message_created(SERVER, "S", MessageInfo(7, "reply", AT))
        self.assertIn(Session(SERVER, "S", "proj"), self.state().sessions)

    def test_unnamed_session_takes_folder_from_later_session_opened(self) -> None:
        self.player.message_created(SERVER, "N", MessageInfo(7, "reply", AT))
        self.assertIn(Session(SERVER, "N", ""), self.state().sessions)
        self.open_session("N", "/w/named")
        self.assertIn(Session(SERVER, "N", "named"), self.state().sessions)
        self.assertEqual("named", self.message(7, "N").project)

    def test_heard_message_is_not_saved_and_stays_heard_after_restart(self) -> None:
        self.start_with(A0)
        self.announce("bb")
        self.end_by_count()
        self.finish()  # aa прослушано, bb ждёт звука
        self.player.shutdown()
        self.restart()
        self.assertEqual([2], self.numbers())
        self.player.message_created(SERVER, "S", MessageInfo(1, "reply", AT))
        self.listed([1, 2, 3])
        self.assertEqual([1, 2, 3], self.numbers())
        self.assertEqual([True, False, False], [self.message(n).heard for n in (1, 2, 3)])

    def test_opening_session_shows_newest_page_and_older_pages_go_before(self) -> None:
        self.assertEqual([(SERVER, "S")], self.feed.older_calls)
        self.created("aa")
        self.listed([10, 11, 12, 13, 14, 15, 16])
        self.listed([3, 4, 5, 6, 7, 8, 9])
        self.assertEqual([1] + list(range(3, 17)), self.numbers())  # по номерам, все сверх tail 5
        self.assertTrue(all(self.message(n).deferred for n in range(3, 17)))
        self.player.older()
        self.assertEqual([(SERVER, "S")] * 2, self.feed.older_calls)

    def test_state_says_whether_older_pages_remain_and_window_tail(self) -> None:
        self.assertEqual((True, 5), (self.state().older, self.state().tail))
        self.listed([1, 2], done=True)
        self.assertFalse(self.state().older)
        self.player.close_session()
        self.player.select_session(key("S"))  # открыта снова — листание сначала
        self.assertTrue(self.state().older)

    def test_message_of_session_closed_here_opens_it_again(self) -> None:
        self.player.remove_session(key("S"))
        self.player.message_created(SERVER, "S", MessageInfo(7, "reply", AT))
        self.assertIn(Session(SERVER, "S", "proj"), self.state().sessions)
        self.assertEqual([7], self.numbers())

    def test_sessions_of_server_gone_from_settings_are_dropped_at_start(self) -> None:
        """Сервер убран из настроек, пока плеер не работал: его сессии не висят в списке."""
        self.open_session("X", server=OTHER)
        self.player.shutdown()
        self.restart()
        self.assertEqual([key("S")], [s.key for s in self.state().sessions])

    def test_online_while_stream_of_every_server_is_open(self) -> None:
        self.player.apply_prefs(Prefs(servers=(SERVER, OTHER)))
        self.assertFalse(self.state().online)
        self.player.server_online(SERVER, True)
        self.assertFalse(self.state().online, "второй сервер ещё не подключён")
        self.player.server_online(OTHER, True)
        self.assertTrue(self.state().online)
        self.player.server_online(OTHER, False)
        self.assertFalse(self.state().online)

    def test_server_reset_forgets_sessions_of_that_server_only(self) -> None:
        self.open_session("X", server=OTHER)
        self.announce("aa")
        self.player.server_reset(SERVER, False)
        self.assertEqual(([Session(OTHER, "X", "proj")], None),
                         (self.state().sessions, self.state().active))
        self.assertNotIn(key("S"), self.player._queues)

    def test_cached_audio_plays_without_text(self) -> None:
        """Без связи: текст ушёл из кэша, озвучка есть — играет, текст не спрашивается."""
        self.start_with(A0)
        self.end_by_count()
        self.finish()
        message = self.message(1)
        self.player._queue.forget_text(message)
        fetched = list(self.feed.fetched)
        self.play_at(0)
        self.assertEqual((fetched, A0), (self.feed.fetched, self.playback.played[-1]))

    def test_text_cache_by_count_and_audio_cache_by_days(self) -> None:
        self.start_with(A0, B0)
        self.end_by_count("aa")
        self.end_by_count("bb")
        self.player.stop()
        first, second = self.state().messages
        first.received_at = time.time() - 8 * 86400
        self.player.apply_prefs(Prefs(text_cache_count=1, audio_cache_days=7))
        self.assertEqual((None, "text bb"), (first.text, second.text))
        self.assertEqual(([], True), (first.sentences, first.deferred))
        self.assertFalse(self.path(A0).exists())
        self.assertTrue(self.path(B0).exists())

    def test_text_and_audio_of_next_message_stay_in_cache(self) -> None:
        """Следующее за текущим не теряет скачанное заранее, даже сверх срока кэша: иначе плеер
        скачивал бы его снова и снова."""
        self.player.hold()
        a, b, c = self.created("aa"), self.created("bb"), self.created("cc")
        self.player.release()
        self.player.play_message(a)
        self.feed.deliver()
        c.text = "text cc"
        fetched = len(self.feed.fetched)
        self.player.apply_prefs(Prefs(text_cache_count=1))
        self.assertEqual(("text bb", fetched), (b.text, len(self.feed.fetched)))

    def test_apply_prefs_hands_servers_to_feed(self) -> None:
        self.player.apply_prefs(Prefs(servers=(OTHER,)))
        self.assertEqual([OTHER], self.feed.servers[-1])

    def test_shutdown_stops_feed_and_cursors_are_next_to_messages(self) -> None:
        self.player.shutdown()
        self.assertTrue(self.feed.stopped)
        self.assertEqual(self.saved_file().parent / "cursors.json", self.feed.cursor_file)


if __name__ == "__main__":
    unittest.main()


class PlayerTrackBarTest(PlayerCase):
    """Колонка ▲ точки ▼ (view.track_bar) на настоящем ядре: сообщения приходят как от сервера
    (FeedPort: страница при открытии, message_created), стрелки — по снимку player.state()."""
    TAIL = 3

    def setUp(self) -> None:
        super().setUp()
        self.player.start()
        self.player.apply_prefs(Prefs(tail=self.TAIL))
        self.track = TrackWindow()
        self.open_session("S")
        self.player.select_session(key("S"))

    def bar(self) -> tuple[bool, bool, int]:
        bar = track_bar(self.state(), self.track)
        return bar.up, bar.down, len(bar.dots)

    def arrive(self, number: int) -> None:
        self.player.message_created(SERVER, "S", MessageInfo(number, "reply", AT, f"m{number}"))

    def test_arrows_follow_number_of_messages_arrived(self) -> None:
        self.player.messages_listed(SERVER, "S", [], True)  # сессия на сервере пуста
        self.assertEqual((False, False, 0), self.bar())
        for number in range(1, self.TAIL + 1):
            self.arrive(number)
            self.assertEqual((False, False, number), self.bar(), number)
        self.arrive(self.TAIL + 1)  # больше окна: ▲ сдвигает к первому
        self.assertEqual((True, False, self.TAIL + 1), self.bar())
        self.assertFalse(self.track.up())
        self.assertEqual((False, True), self.bar()[:2])

    def test_heard_history_is_paged_back_with_up(self) -> None:
        """Как у пользователя: всё старое прослушано, в очереди — хвост, на сервере — ещё страницы.
        ▲ доступна, у края просит страницу, пришедшие прослушанные встают в окно бледными."""
        self.player._heard[SERVER] = {n: time.time() for n in range(1, 21)}
        self.player.messages_listed(SERVER, "S", [MessageInfo(n, "reply", AT) for n in range(11, 21)], False)
        self.assertEqual((True, False), self.bar()[:2])
        while not self.track.up():
            self.bar()
        self.player.older()
        self.assertEqual((SERVER, "S"), self.feed.older_calls[-1])
        self.player.messages_listed(SERVER, "S", [MessageInfo(n, "reply", AT) for n in range(1, 11)], True)
        shown = track_bar(self.state(), self.track)
        top = [m.number for m in self.state().messages][self.track.frame(self.state()).start]
        self.assertEqual((10, True), (top, shown.up))  # страница пришла — окно на одно старше
        self.assertTrue(all(m.heard for m in self.state().messages))
        self.assertEqual("idle", self.state().status)  # прослушанное само не играет

    def test_page_on_open_with_more_than_tail_enables_up(self) -> None:
        self.player.messages_listed(SERVER, "S", [MessageInfo(n, "reply", AT) for n in range(1, 11)], False)
        self.assertEqual((True, False), self.bar()[:2])

    def test_page_on_open_with_whole_short_session_disables_arrows(self) -> None:
        self.player.messages_listed(SERVER, "S", [MessageInfo(n, "reply", AT) for n in (1, 2)], True)
        self.assertEqual((False, False, 2), self.bar())
