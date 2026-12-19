"""Тесты SentenceSplitter: деление текста сообщения на предложения для синтеза, ответ — в
главном цикле GLib."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import unittest

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from tts_player.sentence_splitter import SentenceSplitter  # noqa: E402
from tts_player.speech_text import speech_sentences  # noqa: E402


def drain() -> None:
    context = GLib.MainContext.default()
    while context.iteration(False):
        pass


class SentenceSplitterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.splitter = SentenceSplitter()
        self.addCleanup(self.splitter.stop)
        self.answers: list[tuple[str, list[str]]] = []

    def ask(self, name: str, text: str) -> None:
        self.splitter.split(text, lambda sentences: self.answers.append((name, sentences)))

    def test_answers_in_main_loop_in_order_with_speech_sentences(self) -> None:
        text = "Раз. Смотри `код` в [доке](http://x.y). Три!"
        self.ask("a", text)
        self.ask("b", "")
        self.assertEqual([], self.answers)
        drain()
        self.assertEqual([("a", speech_sentences(text)), ("b", [])], self.answers)

    def test_after_stop_no_answers(self) -> None:
        self.ask("a", "Раз.")
        self.splitter.stop()
        self.ask("b", "Два.")
        drain()
        self.assertEqual([], self.answers)


if __name__ == "__main__":
    unittest.main()
