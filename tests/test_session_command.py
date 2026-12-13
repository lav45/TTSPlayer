"""Команда `tts-player session has|add|remove|clear|select`: клиент API плеера. Подпроцесс
bin/tts-player с TTS_PLAYER_URL на плеер-заглушку (tests/fake_player_api.py)."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.fake_player_api import FakePlayerApi, free_port

BIN = Path(__file__).resolve().parent.parent / "bin" / "tts-player"


class SessionCommandCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.api = FakePlayerApi(self.root).start()
        self.addCleanup(self.api.stop)
        self.url = self.api.url

    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "TTS_PLAYER_URL": self.url}
        return subprocess.run([str(BIN), "session", *args], env=env, capture_output=True, text=True,
                              timeout=30)

    def player_down(self) -> None:
        self.url = f"http://127.0.0.1:{free_port()}"


class SessionHasTest(SessionCommandCase):
    def test_listed(self) -> None:
        self.api.player.sessions.add("u1", "/work/proj")
        self.assertEqual((0, "", ""), self.result("has", "u1"))

    def test_not_listed(self) -> None:
        self.api.player.sessions.add("u1", "/work/proj")
        self.assertEqual((1, "", ""), self.result("has", "u2"))

    def test_player_not_running(self) -> None:
        self.player_down()
        self.assertEqual((1, "", ""), self.result("has", "u1"))

    def test_usage_errors(self) -> None:
        for args in ((), ("has",), ("foo", "u1"), ("has", "u1", "u2"), ("add", "u1")):
            with self.subTest(args=args):
                result = self.run_cli(*args)
                self.assertEqual(2, result.returncode)
                self.assertIn("usage", result.stderr)
                self.assertEqual("", result.stdout)

    def result(self, *args: str) -> tuple[int, str, str]:
        result = self.run_cli(*args)
        return result.returncode, result.stdout, result.stderr


class SessionRequestTest(SessionCommandCase):
    def test_add_is_done_when_command_returns(self) -> None:
        result = self.run_cli("add", "u1", "/p/TTSReader")
        self.assertEqual((0, "сессия в списке плеера\n", ""),
                         (result.returncode, result.stdout, result.stderr))
        self.assertEqual([("add", "u1", "/p/TTSReader")], self.api.player.calls)
        self.assertTrue(self.api.player.sessions.has("u1"))

    def test_remove_clear_select(self) -> None:
        self.api.player.sessions.add("u1", "/p/A")
        self.api.player.sessions.add("u2", "/p/B")
        self.assertEqual(0, self.run_cli("select", "u2").returncode)
        self.assertEqual(0, self.run_cli("remove", "u1").returncode)
        self.assertEqual(0, self.run_cli("clear", "u2", "/p/B").returncode)
        self.assertEqual([("select", "u2"), ("remove", "u1"), ("clear", "u2", "/p/B")],
                         self.api.player.calls)
        self.assertEqual([], self.api.player.sessions.sessions)

    def test_player_not_running(self) -> None:
        self.player_down()
        add = self.run_cli("add", "u1", "/p/X")
        self.assertEqual(1, add.returncode)
        self.assertIn("плеер не запущен — сессия не добавлена", add.stdout)
        for args, text in ((("remove", "u1"), "убирать нечего"), (("clear", "u1", "/p/X"), "убирать нечего"),
                           (("select", "u1"), "выбирать некому")):
            with self.subTest(args=args):
                result = self.run_cli(*args)
                self.assertEqual(0, result.returncode)
                self.assertIn(text, result.stdout)

    def test_player_error_is_code_1(self) -> None:
        result = self.run_cli("add", "u1", "")
        self.assertEqual(1, result.returncode)
        self.assertIn("400", result.stderr)


if __name__ == "__main__":
    unittest.main()
