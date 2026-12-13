"""Тесты приёмника `tts-player sink`: предложение уходит в плеер через API (POST /sentence), звук не
играет. Плеер — заглушка tests/fake_player_api.py."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.fake_player_api import FakePlayerApi, free_port
from tts_player import sink_command

BIN = Path(__file__).resolve().parent.parent / "bin" / "tts-player"
WAV_BYTES = b"RIFF\x00\x01fake-wav-\xff\xfe\x00bytes"


class SinkCommandTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "src"
        self.src.mkdir()
        self.api = FakePlayerApi(self.root).start()
        self.addCleanup(self.api.stop)
        self.url = self.api.url
        # syslog — заглушка: настоящий журнал не трогаем
        patcher = mock.patch.object(sink_command, "syslog")
        self.syslog = patcher.start()
        self.addCleanup(patcher.stop)

    def make_wav(self, name="tts_queue_S_ab_s0.wav", data=WAV_BYTES):
        path = self.src / name
        path.write_bytes(data)
        return path

    def run_sink(self, *args, task_id=None):
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_TTS_MESSAGE_ID"}
        env["TTS_PLAYER_URL"] = self.url
        if task_id is not None:
            env["CLAUDE_TTS_MESSAGE_ID"] = task_id
        with mock.patch.dict(os.environ, env, clear=True):
            return sink_command.main([str(a) for a in args])

    def taken(self):
        return self.api.player.sentences

    def assert_logged(self):
        """Сообщение сбоя ушло в syslog под меткой tts-player-sink."""
        self.syslog.openlog.assert_called_with("tts-player-sink")
        self.assertTrue(self.syslog.syslog.called)

    def test_sends_wav_to_player(self):
        self.assertEqual(0, self.run_sink(self.make_wav()))
        [sentence] = self.taken()
        self.assertRegex(sentence.path.name, r"^\d{19}_unknown_tts_queue_S_ab_s0\.wav$")
        self.assertEqual(WAV_BYTES, sentence.path.read_bytes())
        self.assertFalse(self.syslog.syslog.called)

    def test_task_id_from_environment(self):
        self.assertEqual(0, self.run_sink(self.make_wav(), task_id="a1b2c3d4e5f60718"))
        self.assertEqual("a1b2c3d4e5f60718", self.taken()[0].task_id)

    def test_unknown_when_id_has_bad_characters(self):
        for bad in ("../evil", "ABC123", "a b", "", "g1", "a" * 65):
            with self.subTest(bad=bad):
                self.assertEqual(0, self.run_sink(self.make_wav(), task_id=bad))
                self.assertEqual("unknown", self.taken()[-1].task_id)

    def test_options_before_file_are_ignored(self):
        """afplay -r <скорость>: так демон зовёт проигрыватель на macOS."""
        self.assertEqual(0, self.run_sink("-r", "1.5", self.make_wav()))
        self.assertEqual(1, len(self.taken()))

    def test_order_of_calls_is_order_of_receipt(self):
        for index in (2, 0, 1):
            self.assertEqual(0, self.run_sink(self.make_wav(f"tts_queue_S_ab_s{index}.wav")))
        self.assertEqual([2, 0, 1], [s.index for s in self.taken()])
        self.assertEqual(sorted(s.recv_ns for s in self.taken()), [s.recv_ns for s in self.taken()])

    def test_announcements_are_skipped(self):
        for name in ("tts_announce.wav", "tts_daemon_announce.wav"):
            self.assertEqual(0, self.run_sink(self.make_wav(name)))
        self.assertEqual([], self.taken())

    def test_missing_source_fails(self):
        self.assertEqual(1, self.run_sink(self.src / "nope.wav"))
        self.assert_logged()

    def test_player_not_running_fails(self):
        self.url = f"http://127.0.0.1:{free_port()}"
        self.assertEqual(1, self.run_sink(self.make_wav()))
        self.assert_logged()

    def test_name_player_refuses_fails(self):
        self.assertEqual(1, self.run_sink(self.make_wav("x.wav")))
        self.assertEqual([], self.taken())
        self.assert_logged()

    def test_no_arguments_fails(self):
        self.assertEqual(1, self.run_sink())
        self.assert_logged()

    def test_source_wav_stays_in_place(self):
        wav = self.make_wav()
        self.run_sink(wav)
        self.assertEqual(wav.read_bytes(), WAV_BYTES)

    def test_bin_dispatches_sink(self):
        """bin/tts-player sink — тот же приёмник, как его зовёт демон (player_command)."""
        env = {**os.environ, "TTS_PLAYER_URL": self.url, "CLAUDE_TTS_MESSAGE_ID": "abc"}
        result = subprocess.run([str(BIN), "sink", str(self.make_wav())], env=env,
                                capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(["abc"], [s.task_id for s in self.taken()])


if __name__ == "__main__":
    unittest.main()
