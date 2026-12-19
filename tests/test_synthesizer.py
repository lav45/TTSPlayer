"""Тесты Synthesizer: синтез сообщений через TTS сервис в фоне (заглушка TtsClient), WAV — в
настоящий SentenceStore во временном каталоге, ответы — в главный цикл GLib."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import tempfile
import threading
import time
import unittest
from pathlib import Path

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from tts_player.model import SpeechVoice  # noqa: E402
from tts_player.sentence_store import SentenceStore  # noqa: E402
from tts_player.synthesizer import Synthesizer, pick_voice  # noqa: E402
from tts_player.tts_client import TtsError, Voice  # noqa: E402

LOOP_LIMIT_S = 5.0
VOICE = SpeechVoice("supertonic-3", 3, "ru", 1.7)


def wav(text: str) -> bytes:
    """Ответ заглушки: заголовок WAV и текст — по нему тест узнаёт предложение в файле."""
    return b"RIFF\x00\x00\x00\x00WAVE" + text.encode()


class FakeClient:
    """Подменяет TtsClient: голоса — voices; synthesize отвечает wav(text) или бросает
    failures[text]; gate — пока не открыт, synthesize ждёт (тест держит синтез)."""

    def __init__(self) -> None:
        self.voice_list = [Voice("supertonic-3", 10, ["ru", "en"])]
        self.failures: dict[str, Exception] = {}
        self.calls: list[tuple] = []
        self.voice_requests = 0
        self.gate = threading.Event()
        self.gate.set()

    def voices(self) -> list[Voice]:
        self.voice_requests += 1
        return self.voice_list

    def synthesize(self, text: str, voice: str, speaker: int, speed: float, lang: str) -> bytes:
        self.gate.wait(LOOP_LIMIT_S)
        self.calls.append((text, voice, speaker, speed, lang))
        if text in self.failures:
            raise self.failures[text]
        return wav(text)


class SynthesizerCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SentenceStore(Path(tmp.name))
        self.client = FakeClient()
        ids = iter(["aa", "bb", "cc", "dd"])
        self.synth = Synthesizer(self.client, self.store, new_id=lambda: next(ids))
        self.addCleanup(self.synth.stop)
        self.sentences = []
        self.failures = []
        self.synth.on_sentence = self.sentences.append
        self.synth.on_failed = lambda *failure: self.failures.append(failure)

    def run_until(self, predicate) -> None:
        context = GLib.MainContext.default()
        deadline = time.monotonic() + LOOP_LIMIT_S
        while not predicate():
            if time.monotonic() > deadline:
                self.fail("не дождался")
            if not context.iteration(False):
                time.sleep(0.005)


class SynthesizerTest(SynthesizerCase):
    def test_sentences_of_task_arrive_in_order_as_store_files(self) -> None:
        task = self.synth.put(["Раз.", "Два."], VOICE, "S")
        self.assertEqual("aa", task)
        self.run_until(lambda: len(self.sentences) == 2)
        self.assertEqual([("aa", "S", "aa", 0), ("aa", "S", "aa", 1)],
                         [(s.task_id, s.session_id, s.token, s.index) for s in self.sentences])
        self.assertEqual([wav("Раз."), wav("Два.")], [s.path.read_bytes() for s in self.sentences])
        self.assertEqual(self.store.store, self.sentences[0].path.parent)
        self.assertEqual([("Раз.", "supertonic-3", 3, 1.7, "ru"), ("Два.", "supertonic-3", 3, 1.7, "ru")],
                         self.client.calls)


    def test_failed_sentence_is_reported_and_next_one_synthesized(self) -> None:
        self.client.failures["Раз."] = TtsError("сервис ответил 500")
        with self.assertLogs("tts_player.synthesizer", "WARNING"):
            self.synth.put(["Раз.", "Два."], VOICE, "S")
            self.run_until(lambda: self.sentences)
        self.assertEqual([("aa", 0, "сервис ответил 500")], self.failures)
        self.assertEqual([1], [s.index for s in self.sentences])

    def test_tasks_are_synthesized_one_by_one_in_order_of_put(self) -> None:
        self.client.gate.clear()
        self.synth.put(["Раз."], VOICE, "S")
        self.synth.put(["Два."], VOICE, "T")
        self.client.gate.set()
        self.run_until(lambda: len(self.sentences) == 2)
        self.assertEqual([("aa", "S"), ("bb", "T")],
                         [(s.task_id, s.session_id) for s in self.sentences])

    def test_after_stop_nothing_arrives(self) -> None:
        self.client.gate.clear()
        self.synth.put(["Раз."], VOICE, "S")
        self.synth.stop()
        self.client.gate.set()
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            GLib.MainContext.default().iteration(False)
        self.assertEqual(([], []), (self.sentences, self.failures))

    def test_speak_falls_back_to_first_voice_when_chosen_is_missing(self) -> None:
        self.client.voice_list = [Voice("other", 2, ["en"])]
        self.synth.speak("Раз.", VOICE)
        self.assertEqual([("Раз.", "other", 0, 1.7, "en")], self.client.calls)

    def test_unexpected_error_is_reported_and_queue_goes_on(self) -> None:
        """Ошибка, которой синтез не ждёт (не TtsError), не роняет поток: предложение сорвалось,
        следующая задача синтезируется."""
        self.client.failures["Раз."] = RuntimeError("сломался разбор")
        with self.assertLogs("tts_player.synthesizer", "ERROR"):
            self.synth.put(["Раз."], VOICE, "S")
            self.synth.put(["Два."], VOICE, "S")
            self.run_until(lambda: self.sentences)
        self.assertEqual([("aa", 0, "сломался разбор")], self.failures)
        self.assertEqual(["bb"], [s.task_id for s in self.sentences])

    def test_voice_list_is_asked_once_for_many_sentences(self) -> None:
        self.synth.put(["Раз.", "Два.", "Три."], VOICE, "S")
        self.run_until(lambda: len(self.sentences) == 3)
        self.assertEqual(1, self.client.voice_requests)

    def test_voice_list_is_asked_again_after_service_error(self) -> None:
        self.synth.speak("Раз.", VOICE)
        self.client.failures["Два."] = TtsError("404 голоса нет")
        with self.assertRaises(TtsError):
            self.synth.speak("Два.", VOICE)
        self.synth.speak("Три.", VOICE)
        self.assertEqual(2, self.client.voice_requests)

    def test_voice_missing_from_service_asks_list_once_for_many_sentences(self) -> None:
        """Голоса настроек в сервисе нет: звучит первый доступный, а список спрашивается один
        раз, а не на каждое предложение."""
        self.client.voice_list = [Voice("other", 2, ["en"])]
        for text in ("Раз.", "Два.", "Три."):
            self.synth.speak(text, VOICE)
        self.assertEqual((1, "other"), (self.client.voice_requests, self.client.calls[-1][1]))

    def test_voice_missing_from_cached_list_asks_again(self) -> None:
        """Голос настроек появился в сервисе позже (скачан): список спрашивается заново."""
        self.synth.speak("Раз.", VOICE)
        self.client.voice_list = [*self.client.voice_list, Voice("new", 2, ["ru"])]
        self.synth.speak("Два.", SpeechVoice("new", 1, "ru", 1.0))
        self.assertEqual((2, ("Два.", "new", 1, 1.0, "ru")),
                         (self.client.voice_requests, self.client.calls[-1]))


class PickVoiceTest(unittest.TestCase):
    def test_chosen_voice_present_is_kept(self) -> None:
        voices = [Voice("a", 2, ["en"]), Voice("supertonic-3", 10, ["ru", "en"])]
        self.assertEqual(VOICE, pick_voice(voices, VOICE))

    def test_missing_voice_gives_first_with_its_speaker_and_lang_when_chosen_do_not_fit(self) -> None:
        self.assertEqual(SpeechVoice("a", 0, "en", 1.7), pick_voice([Voice("a", 2, ["en"])], VOICE))

    def test_missing_voice_keeps_speaker_and_lang_that_fit(self) -> None:
        self.assertEqual(SpeechVoice("a", 3, "ru", 1.7),
                         pick_voice([Voice("a", 4, ["en", "ru"])], VOICE))

    def test_no_voices_is_tts_error(self) -> None:
        with self.assertRaises(TtsError):
            pick_voice([], VOICE)


if __name__ == "__main__":
    unittest.main()
