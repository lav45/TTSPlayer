"""Кнопка гарнитуры в настоящем процессе плеера с окном: поддельный csd-media-keys на шине плеера
шлёт MediaPlayerKeyPressed, окно на дисплее broadwayd, сервер сообщений и TTS сервис — заглушки e2e."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import sys
import threading
import unittest

from gi.repository import GLib

from tests.test_media_keys import FakeDaemon
from tests.test_player_e2e import WAIT, PlayerProcessCase
from tests.test_window_gui import BROADWAYD, broadway_env, start_broadwayd
from tts_player.media_keys import APPLICATION

SENTENCE_S = 2.0  # длина предложения: нажатие успевает прийти, пока первое звучит


@unittest.skipUnless(BROADWAYD, "нет broadwayd (пакет libgtk-3-bin): окно плеера открыть негде")
class HeadsetButtonTest(PlayerProcessCase):
    def setUp(self) -> None:
        super().setUp()
        self.runtime.chmod(0o700)
        self.extra_env = broadway_env({}, self.runtime)
        start_broadwayd(self, self.env())
        self.daemon = self.media_keys_daemon()
        self.tts.seconds = SENTENCE_S

    @staticmethod
    def command(*args: str) -> list[str]:
        """С окном и треем: медиакнопки захватывает окно."""
        return [sys.executable, "-m", "tts_player", "--tray", *args]

    def media_keys_daemon(self) -> FakeDaemon:
        """csd-media-keys на шине плеера; отвечает из своего потока с циклом GLib."""
        context = GLib.MainContext.new()
        loop = GLib.MainLoop.new(context, False)
        daemons: list[FakeDaemon] = []
        ready = threading.Event()

        def serve() -> None:
            context.push_thread_default()
            daemons.append(FakeDaemon(self.bus))
            ready.set()
            loop.run()
            context.pop_thread_default()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        ready.wait(WAIT)
        self.addCleanup(thread.join, WAIT)
        self.addCleanup(lambda: context.invoke_full(GLib.PRIORITY_DEFAULT, loop.quit))
        return daemons[0]

    def test_headset_play_pauses_speech_and_resumes_it(self) -> None:
        self.start_listening()
        self.say("Раз. Два.")
        self.played(1)
        self.next_line("медиакнопки: GrabMediaPlayerKeys")
        self.daemon.press(APPLICATION, "Play")
        self.next_line("медиакнопка Play")
        self.assert_quiet(SENTENCE_S + 1)  # на паузе второе предложение не звучит
        self.daemon.press(APPLICATION, "Play")
        self.played(1)


    def test_new_message_does_not_end_headset_pause(self) -> None:
        self.start_listening()
        self.say("Раз. Два.")
        self.played(1)
        self.next_line("медиакнопки: GrabMediaPlayerKeys")
        self.daemon.press(APPLICATION, "Pause")
        self.next_line("медиакнопка Pause")
        self.say("Три.")
        self.assert_quiet(SENTENCE_S + 1)

    def test_headset_works_on_next_answer_after_queue_end(self) -> None:
        self.tts.seconds = 0.3
        self.start_listening()
        self.say("Раз.")
        self.played(1)
        self.next_line(f"ended {self.session} ")
        self.next_line("медиакнопки: ReleaseMediaPlayerKeys")
        self.tts.seconds = SENTENCE_S
        self.say("Два. Три.")
        self.played(1)
        self.next_line("медиакнопки: GrabMediaPlayerKeys")
        self.daemon.press(APPLICATION, "Play")
        self.next_line("медиакнопка Play")
        self.assert_quiet(SENTENCE_S + 1)


if __name__ == "__main__":
    unittest.main()
