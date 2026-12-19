"""Тесты TextSpeaker (контракт (10)): синтез — заглушка Synthesizer.speak по плану в фоновом
потоке TextSpeaker, звук — Playback с fakesink, главный плеер — запись hold/release или
настоящий Player с заглушкой MprisPause (D-Bus не зовётся)."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import io
import threading
import tempfile
import time
import unittest
import wave
from pathlib import Path

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from tests.fake_feed import FakeFeed  # noqa: E402
from tts_player.dictation_gate import DictationGate  # noqa: E402
from tts_player.model import SpeechVoice  # noqa: E402
from tts_player.player import Player  # noqa: E402
from tts_player.player_settings import Prefs  # noqa: E402
from tts_player.sentence_store import SentenceStore  # noqa: E402
from tts_player.sessions import Sessions  # noqa: E402
from tts_player.synthesizer import Synthesizer  # noqa: E402
from tts_player.text_speaker import TextSpeaker, TextState  # noqa: E402
from tts_player.tts_client import TtsClient, TtsError  # noqa: E402

LOOP_LIMIT_S = 10.0
VOICE = SpeechVoice("v", 1, "ru", 1.5)


def wav_bytes(seconds: float) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * int(8000 * seconds))
    return buffer.getvalue()


class FakeSynthesizer:
    """Подменяет Synthesizer: speak(text, voice) идёт по плану — шаги ["wav", индекс, секунды,
    …] (ответ — WAV этой длины), ["sleep", секунды] (ждать перед следующим ответом; долгое
    ожидание кончает released), ["error", текст] (TtsError); шаги count и done плану
    процесса прежних версий не нужны и пропускаются. calls — тексты speak по порядку, voices —
    голоса."""

    def __init__(self, plan: list) -> None:
        self._steps = [step for step in plan if step[0] not in ("count", "done")]
        self.calls: list[str] = []
        self.voices: list[SpeechVoice] = []
        self.released = threading.Event()

    def speak(self, text: str, voice: SpeechVoice) -> bytes:
        self.calls.append(text)
        self.voices.append(voice)
        while self._steps:
            step = self._steps.pop(0)
            if step[0] == "sleep":
                self.released.wait(step[1])
            elif step[0] == "wav":
                return wav_bytes(step[2])
            elif step[0] == "error":
                raise TtsError(step[1])
        raise TtsError("план синтеза кончился")


class FakePlayer:
    """Подменяет Player: запоминает hold/release; голос озвучки — VOICE."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.voice = VOICE

    def hold(self) -> None:
        self.calls.append("hold")

    def release(self) -> None:
        self.calls.append("release")

    def keep_others(self, paused: bool) -> None:
        self.calls.append(f"keep_others {paused}")


class FakePause:
    """Подменяет MprisPause: журнал вызовов; pause_playing отвечает сразу: кто-то встал."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.holding = False
        self.forgets = 0

    def pause_playing(self, done) -> None:
        self.calls.append("pause_playing")
        self.holding = True
        done(True)

    def resume(self) -> None:
        self.calls.append("resume")
        self.holding = False

    def forget(self) -> None:
        """Пропущенные: не в calls — проверки журнала других тестов не меняются."""
        self.forgets += 1
        self.holding = False

    def stop(self) -> None:
        self.calls.append("stop")


class TextSpeakerCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.text_dir = self.runtime / "tts-player" / "text"
        self.player = FakePlayer()
        self.states: list[TextState] = []
        self.plays: list[tuple[str, float, float]] = []  # файл, start_s, длина в момент запуска
        self.stops = 0  # вызовы Playback.stop

    def make(self, plan: list, player=None,
             dictation: DictationGate | None = None) -> TextSpeaker:
        self.synth = FakeSynthesizer(plan)
        self.addCleanup(self.synth.released.set)
        speaker = TextSpeaker(self.runtime, self.synth, player or self.player,
                              audio_sink="fakesink", dictation=dictation)
        self.addCleanup(speaker.shutdown)
        speaker.on_change = self.states.append
        playback = speaker._playback
        original = playback.play
        original_stop = playback.stop

        def play(path: Path, start_s: float = 0.0) -> None:
            self.plays.append((path.name, start_s, speaker.state().length_s))
            original(path, start_s)

        def stop() -> None:
            self.stops += 1
            original_stop()

        playback.play = play
        playback.stop = stop
        self.speaker = speaker
        return speaker

    def unused_synthesizer(self) -> Synthesizer:
        """Синтез сообщений настоящего главного Player: здесь сообщений нет, сервис не зовётся."""
        return Synthesizer(TtsClient("http://127.0.0.1:9"), SentenceStore(self.runtime))

    def run_until(self, predicate, limit: float = LOOP_LIMIT_S) -> None:
        context = GLib.MainContext.default()
        deadline = time.monotonic() + limit
        while not predicate():
            if time.monotonic() > deadline:
                self.fail(f"не дождался; состояние {self.speaker.state()}")
            if not context.iteration(False):
                time.sleep(0.005)

    def status(self) -> str:
        return self.speaker.state().status

    def calls(self) -> list[str]:
        """Тексты, ушедшие в синтез, по порядку."""
        return list(self.synth.calls)


class TextSpeakerPlayTest(TextSpeakerCase):
    def test_initial_state_is_empty(self) -> None:
        speaker = self.make([])
        self.assertEqual(TextState("empty", 0.0, 0.0, ""), speaker.state())

    def test_blank_text_does_not_start(self) -> None:
        speaker = self.make([["count", 0], ["done"]])
        speaker.set_text("  \n")
        speaker.toggle_play_pause()
        self.assertEqual("empty", self.status())
        self.assertEqual([], self.player.calls)
        self.assertEqual([], self.calls())

    def test_play_holds_and_plays_first_before_last_arrives(self) -> None:
        speaker = self.make([["count", 3], ["wav", 0, 0.3], ["sleep", 0.6], ["wav", 1, 0.3],
                             ["sleep", 0.6], ["wav", 2, 0.3], ["done"]])
        speaker.set_text("Раз. Два. Три.")
        self.assertEqual("stopped", self.status())
        speaker.toggle_play_pause()
        self.assertEqual("synthesizing", self.status())
        self.assertEqual(["hold"], self.player.calls)
        self.run_until(lambda: self.status() == "stopped")
        self.assertEqual(["0.wav", "1.wav", "2.wav"], [name for name, _, _ in self.plays])
        self.assertAlmostEqual(0.3, self.plays[0][2])
        lengths = sorted({round(s.length_s, 3) for s in self.states})
        self.assertEqual([0.0, 0.3, 0.6, 0.9], lengths)
        self.assertIn("playing", [s.status for s in self.states])
        state = speaker.state()
        self.assertEqual(("stopped", 0.0, True, ""),
                         (state.status, state.position_s, speaker._complete, state.error))
        self.assertAlmostEqual(0.9, state.length_s)
        self.assertEqual(["hold", "release"], self.player.calls)
        self.assertEqual(["Раз.", "Два.", "Три."], self.calls())
        self.assertEqual([VOICE] * 3, self.synth.voices)  # голос главного плеера (настройки)

    def test_replay_after_end_without_new_process(self) -> None:
        speaker = self.make([["count", 1], ["wav", 0, 0.2], ["done"]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "stopped")
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.assertEqual("playing", self.status())
        self.run_until(lambda: self.status() == "stopped")
        self.assertEqual(["Раз."], self.calls())
        self.assertEqual(["0.wav", "0.wav"], [name for name, _, _ in self.plays])
        self.assertEqual(["hold", "release", "hold", "release"], self.player.calls)

    def test_pause_releases_keeps_others_and_resume_continues_from_position(self) -> None:
        """⏸ — главный плеер отпущен, но другие остаются на паузе: keep_others(True) раньше
        release; ▶ — hold раньше keep_others(False): для других озвучка не замолкает."""
        speaker = self.make([["count", 1], ["wav", 0, 1.0], ["done"]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker.state().position_s > 0.2)
        speaker.toggle_play_pause()
        state = speaker.state()
        self.assertEqual("paused", state.status)
        self.assertEqual(["hold", "keep_others True", "release"], self.player.calls)
        speaker.toggle_play_pause()
        self.assertEqual("playing", self.status())
        self.assertEqual(["hold", "keep_others True", "release", "hold", "keep_others False"],
                         self.player.calls)
        self.assertAlmostEqual(state.position_s, self.plays[-1][1], places=2)
        self.run_until(lambda: self.status() == "stopped")
        self.assertEqual(["hold", "keep_others True", "release", "hold", "keep_others False",
                          "release"], self.player.calls)

    def test_edit_while_paused_stops_keeping_others(self) -> None:
        speaker = self.make([["count", 1], ["wav", 0, 1.0], ["done"]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker.state().position_s > 0.2)
        speaker.toggle_play_pause()
        speaker.set_text("Два.")
        self.assertEqual("stopped", self.status())
        self.assertEqual(["hold", "keep_others True", "release", "keep_others False"],
                         self.player.calls)

    def test_clear_while_paused_stops_keeping_others(self) -> None:
        speaker = self.make([["count", 1], ["wav", 0, 1.0], ["done"]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker.state().position_s > 0.2)
        speaker.toggle_play_pause()
        speaker.set_text("")
        self.assertEqual("empty", self.status())
        self.assertEqual(["hold", "keep_others True", "release", "keep_others False"],
                         self.player.calls)

    def test_pause_during_synthesis_keeps_synthesizing(self) -> None:
        speaker = self.make([["count", 1], ["sleep", 0.3], ["wav", 0, 0.2, 0, 4], ["done"]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        speaker.toggle_play_pause()
        self.assertEqual("paused", self.status())
        self.run_until(lambda: speaker._complete)
        self.assertEqual(TextState("paused", 0.0, 0.2, "", (0, 4)), speaker.state())
        self.assertEqual([], self.plays)
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "stopped")
        self.assertEqual(["0.wav"], [name for name, _, _ in self.plays])

    def test_seek_within_synthesized(self) -> None:
        speaker = self.make([["count", 2], ["wav", 0, 0.5], ["wav", 1, 0.5], ["done"]])
        speaker.set_text("Раз. Два.")
        speaker.toggle_play_pause()
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker._complete)
        speaker.seek(5.0)
        self.assertAlmostEqual(1.0, speaker.state().position_s)
        speaker.seek(0.7)
        self.assertAlmostEqual(0.7, speaker.state().position_s)
        speaker.toggle_play_pause()
        name, start_s, _ = self.plays[-1]
        self.assertEqual("1.wav", name)
        self.assertAlmostEqual(0.2, start_s)
        self.run_until(lambda: self.status() == "stopped")

    def test_play_at_end_starts_from_beginning(self) -> None:
        speaker = self.make([["count", 1], ["wav", 0, 0.3], ["done"]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker._complete)
        speaker.seek(0.3)
        speaker.toggle_play_pause()
        self.assertEqual(("0.wav", 0.0), self.plays[-1][:2])
        self.run_until(lambda: self.status() == "stopped")


class TextSpeakerCancelTest(TextSpeakerCase):
    def test_set_text_during_synthesis_drops_it_and_removes_dir(self) -> None:
        speaker = self.make([["sleep", 30]])
        speaker.set_text("Раз. Два.")
        speaker.toggle_play_pause()
        self.run_until(lambda: len(self.calls()) == 1)
        self.assertTrue((self.text_dir / "1").is_dir())
        speaker.set_text("Другой.")
        self.assertFalse((self.text_dir / "1").exists())
        self.assertEqual(TextState("stopped", 0.0, 0.0, ""), speaker.state())
        self.assertEqual(["hold", "release"], self.player.calls)
        self.synth._steps = [["wav", 0, 0.2]]
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "stopped")
        self.assertEqual(["Раз.", "Другой."], self.calls())
        self.assertEqual(["0.wav"], [name for name, _, _ in self.plays])
        self.synth.released.set()  # отменённый синтез досказал — его ответ никуда не идёт
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            GLib.MainContext.default().iteration(False)
        self.assertEqual(("stopped", ["Раз.", "Другой."]), (self.status(), self.calls()))
        self.assertFalse((self.text_dir / "1").exists())

    def test_set_text_after_end_removes_dir(self) -> None:
        speaker = self.make([["count", 1], ["wav", 0, 0.2], ["done"]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "stopped")
        speaker.set_text("Два.")
        self.assertFalse((self.text_dir / "1").exists())
        self.assertEqual(TextState("stopped", 0.0, 0.0, ""), speaker.state())
        speaker.set_text("")
        self.assertEqual("empty", self.status())

    def test_set_text_does_not_wait_for_request_in_flight(self) -> None:
        speaker = self.make([["sleep", 60]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: len(self.calls()) == 1)
        started = time.monotonic()
        speaker.set_text("Два.")
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual("stopped", self.status())

    def test_lines_are_split_into_sentences_and_blank_lines_skipped(self) -> None:
        speaker = self.make([["wav", 0, 0.1], ["wav", 1, 0.1], ["wav", 2, 0.1]])
        speaker.set_text("Раз. Два\n\nТри")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "stopped")
        self.assertEqual(["Раз.", "Два", "Три"], self.calls())

    def test_shutdown_drops_synthesis_removes_dir_and_releases(self) -> None:
        speaker = self.make([["sleep", 30]])
        speaker.set_text("Раз. Два.")
        speaker.toggle_play_pause()
        self.run_until(lambda: len(self.calls()) == 1)
        speaker.shutdown()
        self.assertFalse((self.text_dir / "1").exists())
        self.assertEqual(["hold", "release"], self.player.calls)

    def test_shutdown_while_stopped_releases(self) -> None:
        speaker = self.make([])
        speaker.shutdown()
        self.assertEqual(["release"], self.player.calls)

    def test_cleanup_leftovers_keeps_store(self) -> None:
        speaker = self.make([])
        (self.text_dir / "3").mkdir(parents=True)
        (self.text_dir / "3" / "0.wav").write_bytes(b"x")
        (self.text_dir / "4.part").write_bytes(b"x")
        store = self.runtime / "tts-player" / "store"
        store.mkdir()
        (store / "a.wav").write_bytes(b"x")
        speaker.cleanup_leftovers()
        self.assertEqual([], list(self.text_dir.iterdir()))
        self.assertTrue((store / "a.wav").exists())

    def test_cleanup_leftovers_without_text_dir(self) -> None:
        self.make([]).cleanup_leftovers()
        self.assertFalse(self.text_dir.exists())


class TextSpeakerErrorTest(TextSpeakerCase):
    def test_error_after_ready_sentence_plays_it(self) -> None:
        speaker = self.make([["wav", 0, 0.3], ["error", "сервис ответил 500"]])
        speaker.set_text("Раз. Два.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "error")
        state = speaker.state()
        self.assertEqual("предложение 1: сервис ответил 500", state.error)
        self.assertFalse(speaker._complete)
        self.assertAlmostEqual(0.3, state.length_s)
        self.assertEqual(["0.wav"], [name for name, _, _ in self.plays])
        self.assertEqual(["hold", "release"], self.player.calls)

    def test_ready_sentence_replays_after_error_without_new_synthesis(self) -> None:
        speaker = self.make([["wav", 0, 0.2], ["error", "сбой синтеза"]])
        speaker.set_text("Раз. Два.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "error")
        speaker.toggle_play_pause()
        self.assertEqual("playing", self.status())
        self.run_until(lambda: self.status() == "error")
        self.assertEqual(["0.wav", "0.wav"], [name for name, _, _ in self.plays])
        self.assertEqual(["Раз.", "Два."], self.calls())

    def test_play_after_error_without_sound_synthesizes_again(self) -> None:
        speaker = self.make([["error", "нет связи с сервисом"]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "error")
        self.assertTrue((self.text_dir / "1").exists())
        speaker.toggle_play_pause()
        self.assertEqual(TextState("synthesizing", 0.0, 0.0, ""), speaker.state())
        self.assertFalse((self.text_dir / "1").exists())
        self.run_until(lambda: self.status() == "error")
        self.assertEqual(["Раз.", "Раз."], self.calls())

    def test_unexpected_error_is_logged_and_ends_in_error(self) -> None:
        """Ошибка, которой синтез не ждёт (не TtsError), не оставляет текст в «synthesizing»:
        строка в журнале, статус error с причиной."""
        speaker = self.make([])

        def broken(text: str, voice: SpeechVoice) -> bytes:
            raise RuntimeError("сломался разбор")

        self.synth.speak = broken
        speaker.set_text("Раз.")
        with self.assertLogs("tts_player.text_speaker", "ERROR"):
            speaker.toggle_play_pause()
            self.run_until(lambda: self.status() == "error", limit=2.0)
        self.assertEqual("предложение 0: сломался разбор", speaker.state().error)

    def test_not_a_wav_is_error(self) -> None:
        speaker = self.make([])
        self.synth.speak = lambda text, voice: b"RIFF\x00\x00\x00\x00WAVE"
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "error")
        self.assertIn("предложение 0", speaker.state().error)


class TextSpeakerDictationTest(TextSpeakerCase):
    """Ворота диктовки: закрылись при звуке — пауза, как ⏸, на начале прерванного предложения,
    открытие её не снимает; ▶ за закрытыми воротами ждёт открытия."""

    def setUp(self) -> None:
        super().setUp()
        self.gate = DictationGate()

    def play_second_sentence(self) -> TextSpeaker:
        """Звучит второе предложение (начало — 0.3 с), уже не с его начала."""
        speaker = self.make([["count", 2], ["wav", 0, 0.3, 0, 4], ["wav", 1, 1.0, 5, 9],
                             ["done"]], dictation=self.gate)
        speaker.set_text("Раз. Два.")
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker.state().position_s > 0.5)
        self.assertEqual("1.wav", self.plays[-1][0])
        return speaker

    def test_closing_pauses_at_sentence_start(self) -> None:
        """Диктовка при звуке — пауза, как ⏸, на начале прерванного предложения."""
        speaker = self.play_second_sentence()
        plays, stops = len(self.plays), self.stops
        self.gate.set_dictating(True)
        self.assertEqual(stops + 1, self.stops)
        self.assertEqual(plays, len(self.plays))
        state = speaker.state()
        self.assertEqual("paused", state.status)
        self.assertAlmostEqual(0.3, state.position_s)

    def test_opening_keeps_pause_play_resumes_interrupted_sentence(self) -> None:
        speaker = self.play_second_sentence()
        self.gate.set_dictating(True)
        plays = len(self.plays)
        self.gate.set_dictating(False)
        self.assertEqual(plays, len(self.plays))
        self.assertEqual("paused", self.status())
        speaker.toggle_play_pause()
        self.assertEqual(("1.wav", 0.0), self.plays[-1][:2])
        self.run_until(lambda: self.status() == "stopped")

    def test_first_sentence_waits_for_gate(self) -> None:
        self.gate.set_dictating(True)
        speaker = self.make([["count", 1], ["wav", 0, 0.2, 0, 4], ["done"]],
                            dictation=self.gate)
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.assertEqual("synthesizing", self.status())
        self.run_until(lambda: speaker._complete)
        self.assertEqual([], self.plays)
        self.assertEqual(TextState("playing", 0.0, 0.2, "", (0, 4)), speaker.state())
        self.assertEqual(["hold"], self.player.calls)
        self.gate.set_dictating(False)
        self.assertEqual([("0.wav", 0.0)], [play[:2] for play in self.plays])
        self.run_until(lambda: self.status() == "stopped")

    def test_synthesis_error_while_closed_keeps_waiting_sentence(self) -> None:
        self.gate.set_dictating(True)
        speaker = self.make([["count", 2], ["wav", 0, 0.2], ["error", "сбой"]],
                            dictation=self.gate)
        speaker.set_text("Раз. Два.")
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker._synth_failed)
        self.assertEqual("playing", self.status())
        self.gate.set_dictating(False)
        self.assertEqual([("0.wav", 0.0)], [play[:2] for play in self.plays])
        self.run_until(lambda: self.status() == "error")
        self.assertEqual("предложение 1: сбой", speaker.state().error)

    def test_play_while_closed_waits_for_opening(self) -> None:
        speaker = self.play_second_sentence()
        self.gate.set_dictating(True)
        plays = len(self.plays)
        speaker.toggle_play_pause()
        self.assertEqual("playing", self.status())
        self.assertEqual(plays, len(self.plays))
        self.gate.set_dictating(False)
        self.assertEqual(("1.wav", 0.0), self.plays[-1][:2])
        self.run_until(lambda: self.status() == "stopped")

    def test_seek_while_closed_stays_paused(self) -> None:
        speaker = self.play_second_sentence()
        self.gate.set_dictating(True)
        plays = len(self.plays)
        speaker.seek(0.1)
        self.assertEqual(TextState("paused", 0.1, 1.3, "", (0, 4)), speaker.state())
        self.gate.set_dictating(False)
        self.assertEqual(plays, len(self.plays))
        self.assertEqual("paused", self.status())

    def test_gate_after_shutdown_does_nothing(self) -> None:
        speaker = self.play_second_sentence()
        speaker.shutdown()
        states, plays, stops = len(self.states), len(self.plays), self.stops
        self.gate.set_dictating(True)
        self.gate.set_dictating(False)
        self.assertEqual((states, plays, stops), (len(self.states), len(self.plays), self.stops))


class TextSpeakerPauseTest(TextSpeakerCase):
    """Пауза других плееров на свой текст — через главный Player в удержании и общий
    MprisPause; тишины до речи (gap_ms) у своего текста нет: его звук идёт своим Playback."""

    def setUp(self) -> None:
        super().setUp()
        self.pause = FakePause()
        self.main = Player(self.runtime, "fakesink", pause=self.pause,
                           sessions=Sessions(self.runtime / "sessions.json"), feed=FakeFeed,
                           store=SentenceStore(self.runtime),
                           synthesizer=self.unused_synthesizer())
        self.main_down = False  # выход главного проверяет сам тест
        self.addCleanup(lambda: self.main_down or self.main.shutdown())

    def test_play_pauses_others_once_and_sounds_without_gap(self) -> None:
        speaker = self.make([["count", 1], ["wav", 0, 0.2], ["done"]], player=self.main)
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.run_until(lambda: self.plays, limit=Prefs().gap_ms / 1000 - 0.5)
        self.run_until(lambda: self.status() == "stopped")
        self.assertEqual(["pause_playing"], self.pause.calls)  # продолжение — через gap_ms тишины

    def test_pause_does_not_resume_at_once(self) -> None:
        speaker = self.make([["count", 1], ["wav", 0, 1.0], ["done"]], player=self.main)
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "playing")
        speaker.toggle_play_pause()
        self.assertEqual(["pause_playing"], self.pause.calls)

    def test_shutdown_resumes_others(self) -> None:
        speaker = self.make([["count", 1], ["sleep", 30]], player=self.main)
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        speaker.shutdown()
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.main_down = True
        self.main.shutdown()
        self.assertEqual(["pause_playing", "resume", "stop"], self.pause.calls)
        self.assertEqual("idle", self.main.state().status)


class TextSpeakerSharedDictationTest(TextSpeakerCase):
    """Одни ворота диктовки на главный Player и свой текст, как в процессе: закрылись,
    пока звучит свой текст, — он на паузе на начале предложения, как по ⏸, другие плееры
    стоят; открылись — пауза остаётся, другие стоят."""

    def setUp(self) -> None:
        super().setUp()
        self.pause = FakePause()
        self.gate = DictationGate()
        self.main = Player(self.runtime, "fakesink", pause=self.pause,
                           sessions=Sessions(self.runtime / "sessions.json"), feed=FakeFeed,
                           store=SentenceStore(self.runtime),
                           synthesizer=self.unused_synthesizer(),
                           dictation=self.gate)
        self.addCleanup(self.main.shutdown)

    def test_dictation_pauses_own_text_others_stay_paused(self) -> None:
        speaker = self.make([["count", 2], ["wav", 0, 0.3], ["wav", 1, 1.0], ["done"]],
                            player=self.main, dictation=self.gate)
        speaker.set_text("Раз. Два.")
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker.state().position_s > 0.5)
        self.assertEqual("1.wav", self.plays[-1][0])
        plays = len(self.plays)
        self.gate.set_dictating(True)
        state = speaker.state()
        self.assertEqual(("paused", plays), (state.status, len(self.plays)))
        self.assertAlmostEqual(0.3, state.position_s)
        # вторая — от начала диктовки: на паузу и тех, кто заиграл, пока звучал свой текст
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)
        self.gate.set_dictating(False)
        self.assertEqual(("paused", plays), (self.status(), len(self.plays)))
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)

    def test_dictation_while_own_text_paused_pauses_others_playing_again(self) -> None:
        """Свой текст на паузе держит других; музыку включили руками — диктовка ставит на паузу
        и её, как на экране сессий."""
        speaker = self.make([["count", 1], ["wav", 0, 1.0], ["done"]],
                            player=self.main, dictation=self.gate)
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "playing")
        speaker.toggle_play_pause()
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.gate.set_dictating(True)
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)
        self.gate.set_dictating(False)
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)


if __name__ == "__main__":
    unittest.main()


class TextSpeakerMarksTest(TextSpeakerCase):
    """Звучащее предложение: его место в тексте под позицией."""

    def paused_at(self, position_s: float) -> TextState:
        # «Раз два.» — первые 0.7 с, «Три.» — следующие 1.0 с
        speaker = self.make([["count", 2], ["wav", 0, 0.7, 0, 8], ["wav", 1, 1.0, 9, 13],
                             ["done"]])
        speaker.set_text("Раз два. Три.")
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker._complete)
        speaker.toggle_play_pause()
        speaker.seek(position_s)
        return speaker.state()

    def test_first_sentence(self) -> None:
        self.assertEqual((0, 8), self.paused_at(0.2).sentence)
        self.assertEqual((0, 8), self.paused_at(0.6).sentence)

    def test_second_sentence(self) -> None:
        self.assertEqual((9, 13), self.paused_at(1.0).sentence)

    def test_no_sentence_when_stopped_or_empty(self) -> None:
        speaker = self.make([["count", 1], ["wav", 0, 0.1, 0, 4], ["done"]])
        self.assertIsNone(speaker.state().sentence)
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "stopped")
        self.assertIsNone(speaker.state().sentence)
