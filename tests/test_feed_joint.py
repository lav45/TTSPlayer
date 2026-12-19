import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import tempfile
import time
import wave
import unittest
import uuid
from collections.abc import Callable
from pathlib import Path
from unittest import mock

from gi.repository import GLib

from tests.server_joint import (SERVER_URL, SKIP_REASON, WATCHDOG, add_message, close_session, delete_session,
                                open_session, wait_for_server)
from tts_player.model import Sentence, SpeechVoice
from tts_player.player import Player
from tts_player.player_settings import Prefs
from tts_player.sentence_store import SentenceStore
from tts_player.server_api import ServerApi
from tts_player.server_feed import ServerFeed
from tts_player.sessions import SessionKey, Sessions
from tts_player.speech_text import speech_sentences

MESSAGE_COUNT = 12
RATE = 1000  # частота WAV предложения, Гц
RECV_NS = 1_000_000_000_000_000_000  # время приёма предложения: 19 цифр в имени файла
PUMP_PAUSE = 0.01  # между проходами главного цикла GLib, с


class StubPlayback:
    """Подменяет Playback: звука нет, плеер только запоминает, что играть."""

    def __init__(self, audio_sink: str | None = None, output: object = None) -> None:
        self.played: list[Path] = []

    def play(self, path: Path, start_s: float = 0.0) -> None:
        self.played.append(path)

    def position(self) -> float | None:
        return None

    def stop(self) -> None:
        pass


class StubSynthesizer:
    """Подменяет Synthesizer (TtsClient): запоминает предложения, отданные в синтез."""

    def __init__(self) -> None:
        self.puts: list[list[str]] = []

    def put(self, sentences: list[str], voice: SpeechVoice, session_id: str) -> str:
        self.puts.append(sentences)
        return f"{len(self.puts):x}"

    def stop(self) -> None:
        pass


class StubSplitter:
    """Подменяет SentenceSplitter: делит текст так же (speech_sentences), но в цикле GLib и без процесса."""

    def split(self, text: str, on_split: Callable[[list[str]], None]) -> None:
        GLib.idle_add(lambda: on_split(speech_sentences(text)) and False)

    def stop(self) -> None:
        pass


@unittest.skipUnless(SERVER_URL, SKIP_REASON)
class FeedJointTest(unittest.TestCase):
    """К7 через стык: ядро плеера с настоящим ServerFeed против сервера в compose. Синтез — заглушка."""

    @classmethod
    def setUpClass(cls) -> None:
        wait_for_server()

    def setUp(self) -> None:
        self.session_id = f"feed-joint-{uuid.uuid4().hex}"
        self.key = SessionKey(SERVER_URL, self.session_id)
        self.addCleanup(delete_session, self.session_id)
        open_session(self.session_id)
        self.texts = {}
        for index in range(MESSAGE_COUNT):
            text = f"сообщение {index}."
            self.texts[add_message(self.session_id, text)] = text
        self.numbers = sorted(self.texts)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runtime = Path(tmp.name)
        patcher = mock.patch("tts_player.player.Playback", StubPlayback)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.synth = StubSynthesizer()
        self.player = self.start_player()
        self.addCleanup(lambda: self.player.shutdown())  # тот, что идёт к концу теста, — после перезапусков другой

    def start_player(self) -> Player:
        """Процесс плеера в $XDG_RUNTIME_DIR теста: сессии и курсоры прошлого запуска — из его файлов; настройки с
        сервером стыка — до start, как в __main__ (сессии серверов не из настроек start убирает)."""
        sessions = Sessions(self.runtime / "sessions.json")
        sessions.load()
        player = Player(self.runtime, None, store=SentenceStore(self.runtime), synthesizer=self.synth,
                        sessions=sessions, splitter=StubSplitter(),
                        feed=lambda port, cursor_file: ServerFeed([SERVER_URL], port, cursor_file))
        player.apply_prefs(Prefs(servers=(SERVER_URL,)))
        player.start()
        return player

    def pump_until(self, done: Callable[[], bool], what: str) -> None:
        """Главный цикл GLib идёт, пока done не станет истиной; сторожевой таймер — сбой с what."""
        context = GLib.MainContext.default()
        deadline = time.monotonic() + WATCHDOG
        while not done():
            self.assertLess(time.monotonic(), deadline, f"не дождались: {what}")
            while context.iteration(False):
                pass
            time.sleep(PUMP_PAUSE)

    def numbers_in_core(self) -> list[int]:
        state = self.player.state()
        return [message.number for message in state.messages] if state.active == self.key else []

    def load_history(self) -> None:
        """Сессия в ядре с самой новой страницей сообщений; прокрутка вверх — страница старее, все 12."""
        self.pump_until(self.numbers_in_core, "сессия и новая страница сообщений в ядре")
        self.player.older()
        self.pump_until(lambda: self.numbers_in_core() == self.numbers, "все сообщения сессии в ядре")

    def hear_first(self) -> int:
        """Первое сообщение проиграно и доиграно до конца (синтез — заглушка: предложение приходит файлом); его
        номер."""
        first = self.player.state().messages[0]
        self.player.play_message(first)
        self.pump_until(lambda: self.synth.puts, "текст первого сообщения в синтезе")
        task_id = f"{len(self.synth.puts):x}"
        name = f"{RECV_NS}_{task_id}_tts_queue_{self.session_id}_{task_id}_s0.wav"
        path = self.runtime / "tts-player" / "store" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(RATE)
            wav.writeframes(b"\0\0" * RATE)
        self.player.take_sentence(Sentence(RECV_NS, task_id, self.session_id, task_id, 0, path))
        self.player._playback.on_finished(path)
        return first.number

    def test_heard_message_is_removed_here_and_does_not_return_after_restart_but_stays_on_server(self) -> None:
        self.load_history()
        heard = self.hear_first()
        self.assertTrue(next(m for m in self.player.state().messages if m.number == heard).heard)

        self.player.shutdown()
        with mock.patch.object(Player, "messages_listed", autospec=True, side_effect=Player.messages_listed) as listed:
            self.player = self.start_player()
            self.pump_until(lambda: listed.call_count, "новая страница после перезапуска")
            self.player.older()
            self.pump_until(lambda: heard in self.listed_numbers(listed), "страница со прослушанным после перезапуска")
        self.assertNotIn(heard, self.numbers_in_core())
        self.assertEqual(self.texts[heard], ServerApi(SERVER_URL).message(self.session_id, heard).text)

    @staticmethod
    def listed_numbers(listed: mock.MagicMock) -> set[int]:
        """Номера сообщений, которые сервер отдал ядру страницами (Player.messages_listed)."""
        return {item.id for call in listed.call_args_list for item in call.args[3]}

    def test_closed_session_leaves_the_core_and_returns_with_its_history_when_opened_again(self) -> None:
        self.load_history()

        close_session(self.session_id)

        self.pump_until(lambda: self.key not in [s.key for s in self.player.state().sessions], "сессия ушла из ядра")
        open_session(self.session_id)
        self.pump_until(lambda: self.key in [s.key for s in self.player.state().sessions], "сессия вернулась в ядро")
        self.load_history()

    def test_session_and_messages_arrive_without_text_and_text_comes_when_played(self) -> None:
        self.load_history()
        state = self.player.state()
        self.assertEqual([None] * MESSAGE_COUNT, [message.text for message in state.messages])

        self.player.play_message(state.messages[0])

        self.pump_until(lambda: self.player.state().messages[0].text is not None, "текст первого сообщения")
        first = self.player.state().messages[0]
        self.assertEqual(self.texts[first.number], first.text)
        self.assertIn([self.texts[first.number]], self.synth.puts)


if __name__ == "__main__":
    unittest.main()
