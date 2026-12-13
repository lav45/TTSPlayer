"""Тесты NetIntake: приём сообщений по сети в hook-queue/ и control/."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import json
import socket
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from tts_player.net_intake import NETWORK_SESSION, NetIntake
from tts_player.settings_error import SettingsError

VOICE = {"persona": "nova", "speed": 1.5, "speed_method": "playback"}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class NetIntakeTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.queue = root / "hook-queue"
        self.control = root / "control"
        self.voice = dict(VOICE)
        self.intake = NetIntake(self.queue, self.control, lambda: self.voice)
        self.addCleanup(self.intake.stop)
        self.port = free_port()
        self.intake.listen("127.0.0.1", self.port)

    def request(self, path: str, body: bytes | None = None,
                content_type: str = "application/json") -> tuple[int, dict]:
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=body)
        if body is not None:
            req.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def post_json(self, path: str, data) -> tuple[int, dict]:
        return self.request(path, json.dumps(data).encode())

    @staticmethod
    def files(directory: Path) -> list[dict]:
        if not directory.exists():
            return []
        return [json.loads(p.read_text()) for p in sorted(directory.glob("*.json"))]

    def test_health(self) -> None:
        self.assertEqual((200, {"ok": True}), self.request("/health"))

    def test_unknown_path_404(self) -> None:
        self.assertEqual(404, self.request("/nope")[0])
        self.assertEqual(404, self.post_json("/nope", {})[0])

    def test_json_task_with_cwd_adds_session_then_task(self) -> None:
        status, reply = self.post_json("/speak", {"text": "привет", "session_id": "s1",
                                                  "cwd": "/home/u/proj"})
        self.assertEqual(202, status)
        self.assertEqual([{"op": "add", "session": "s1", "cwd": "/home/u/proj"}],
                         self.files(self.control))
        [task] = self.files(self.queue)
        self.assertEqual(reply["id"], task["id"])
        self.assertEqual("привет", task["text"])
        self.assertEqual("s1", task["session_id"])
        self.assertEqual("proj", task["project"])
        self.assertNotIn("cwd", task)
        self.assertIsInstance(task["timestamp"], float)
        self.assertEqual("nova", task["persona"])
        self.assertEqual(1.5, task["speed"])

    def test_task_without_cwd_does_not_add_session(self) -> None:
        self.post_json("/speak", {"text": "x", "session_id": "s1", "project": "p"})
        self.assertEqual([], self.files(self.control))
        self.assertEqual("p", self.files(self.queue)[0]["project"])

    def test_own_voice_kept(self) -> None:
        self.post_json("/speak", {"text": "x", "session_id": "s", "persona": "echo", "speed": 2})
        task = self.files(self.queue)[0]
        self.assertEqual(("echo", 2), (task["persona"], task["speed"]))
        self.assertNotIn("speed_method", task)

    def test_no_voice_available_task_as_is(self) -> None:
        self.voice = None
        self.post_json("/speak", {"text": "x", "session_id": "s"})
        self.assertNotIn("persona", self.files(self.queue)[0])

    def test_plain_text_goes_to_network_session(self) -> None:
        status, _ = self.request("/speak", "просто текст".encode(), "text/plain")
        self.assertEqual(202, status)
        self.assertEqual([{"op": "add", "session": NETWORK_SESSION, "cwd": "network"}],
                         self.files(self.control))
        task = self.files(self.queue)[0]
        self.assertEqual(("просто текст", NETWORK_SESSION), (task["text"], task["session_id"]))

    def test_bad_tasks_400_nothing_written(self) -> None:
        for body in ({"session_id": "s"}, {"text": "  "}, {"text": 5}, [1],
                     {"text": "x", "session_id": 3}, {"text": "x", "cwd": 1, "session_id": "s"}):
            with self.subTest(body=body):
                self.assertEqual(400, self.post_json("/speak", body)[0])
        self.assertEqual(400, self.request("/speak", b"{", "application/json")[0])
        self.assertEqual([], self.files(self.queue))
        self.assertEqual([], self.files(self.control))

    def test_session_request_written_as_is(self) -> None:
        self.assertEqual(202, self.post_json("/session", {"op": "remove", "session": "s1"})[0])
        self.assertEqual([{"op": "remove", "session": "s1"}], self.files(self.control))

    def test_bad_session_request_400(self) -> None:
        self.assertEqual(400, self.post_json("/session", {"op": "drop", "session": "s"})[0])
        self.assertEqual(400, self.post_json("/session", {"op": "add"})[0])
        self.assertEqual([], self.files(self.control))

    def test_same_address_keeps_server_new_address_moves_it(self) -> None:
        self.intake.listen("127.0.0.1", self.port)
        self.assertEqual(200, self.request("/health")[0])
        old = self.port
        self.port = free_port()
        self.intake.listen("127.0.0.1", self.port)
        self.assertEqual(200, self.request("/health")[0])
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", old), timeout=1).close()

    def test_port_zero_stops(self) -> None:
        self.intake.listen("127.0.0.1", 0)
        self.assertIsNone(self.intake.address)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.port), timeout=1).close()

    def test_busy_port_settings_error(self) -> None:
        other = NetIntake(self.queue, self.control)
        self.addCleanup(other.stop)
        with self.assertRaises(SettingsError) as raised:
            other.listen("127.0.0.1", self.port)
        self.assertIn(f"127.0.0.1:{self.port}", str(raised.exception))
        self.assertIsNone(other.address)


if __name__ == "__main__":
    unittest.main()
