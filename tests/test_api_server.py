"""Тесты ApiServer: HTTP API плеера — разбор запросов и вызовы плеера."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from tts_player.api_server import (  # noqa: E402
    NETWORK_SESSION, ApiServer, MainLoopBusy, run_on_main)
from tts_player.sentence_store import SentenceStore  # noqa: E402
from tts_player.settings_error import SettingsError  # noqa: E402

VOICE = {"persona": "nova", "speed": 1.5, "speed_method": "playback"}
WAV = "tts_queue_S_ab_s0.wav"


class FakePlayer:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.fail = False

    def take_task(self, task) -> None:
        if self.fail:
            raise RuntimeError("плеер упал")
        self.calls.append(("task", task))

    def take_sentence(self, sentence) -> None:
        self.calls.append(("sentence", sentence))

    def add_session(self, session_id, cwd) -> None:
        self.calls.append(("add", session_id, cwd))

    def remove_session(self, session_id) -> None:
        self.calls.append(("remove", session_id))

    def clear_session(self, session_id, cwd) -> None:
        self.calls.append(("clear", session_id, cwd))

    def select_typed_session(self, session_id) -> None:
        self.calls.append(("select", session_id))

    def sessions_view(self) -> dict:
        return {"active": "s1", "sessions": [{"id": "s1", "project": "p"}]}


class ApiServerTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runtime = Path(tmp.name)
        self.player = FakePlayer()
        self.voice = dict(VOICE)
        self.api = ApiServer(self.player, SentenceStore(self.runtime), lambda: self.voice,
                             on_main=lambda fn: fn())
        self.addCleanup(self.api.stop)
        self.api.listen("127.0.0.1", 0)
        self.port = self.api.address[1]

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

    def tasks(self) -> list:
        return [call[1] for call in self.player.calls if call[0] == "task"]

    def test_health(self) -> None:
        self.assertEqual((200, {"ok": True}), self.request("/health"))

    def test_unknown_path_404(self) -> None:
        self.assertEqual(404, self.request("/nope")[0])
        self.assertEqual(404, self.post_json("/nope", {})[0])

    def test_sessions(self) -> None:
        self.assertEqual((200, {"active": "s1", "sessions": [{"id": "s1", "project": "p"}]}),
                         self.request("/sessions"))

    def test_session_ops_call_player(self) -> None:
        for request in ({"op": "add", "session": "s1", "cwd": "/p/X"},
                        {"op": "remove", "session": "s1"},
                        {"op": "clear", "session": "s2", "cwd": "/p/Y"},
                        {"op": "select", "session": "s3"}):
            self.assertEqual((200, {"ok": True}), self.post_json("/session", request))
        self.assertEqual([("add", "s1", "/p/X"), ("remove", "s1"), ("clear", "s2", "/p/Y"),
                          ("select", "s3")], self.player.calls)

    def test_bad_session_request_400(self) -> None:
        for request in ({"op": "drop", "session": "s"}, {"op": "add", "session": ""},
                        {"op": "add", "session": "s"}, {"op": "clear", "session": "s", "cwd": 5}):
            with self.subTest(request=request):
                status, reply = self.post_json("/session", request)
                self.assertEqual(400, status)
                self.assertIn("error", reply)
        self.assertEqual([], self.player.calls)

    def test_json_task_with_cwd_adds_session_then_task(self) -> None:
        status, reply = self.post_json("/speak", {"text": "привет", "session_id": "s1",
                                                  "cwd": "/home/u/proj"})
        self.assertEqual(202, status)
        add, (kind, task) = self.player.calls
        self.assertEqual(("add", "s1", "/home/u/proj"), add)
        self.assertEqual("task", kind)
        self.assertEqual(reply["id"], task.id)
        self.assertEqual(("привет", "s1", "proj", "nova", 1.5),
                         (task.text, task.session_id, task.project, task.persona, task.speed))
        self.assertNotIn("cwd", task.fields)
        self.assertEqual("playback", task.fields["speed_method"])
        self.assertIsInstance(task.timestamp, float)

    def test_task_without_cwd_does_not_add_session(self) -> None:
        self.post_json("/speak", {"text": "x", "session_id": "s1", "project": "p", "id": "abc"})
        [task] = self.tasks()
        self.assertEqual(("abc", "p"), (task.id, task.project))
        self.assertEqual(1, len(self.player.calls))

    def test_own_voice_kept(self) -> None:
        self.post_json("/speak", {"text": "x", "session_id": "s", "persona": "echo", "speed": 2})
        [task] = self.tasks()
        self.assertEqual(("echo", 2.0), (task.persona, task.speed))
        self.assertNotIn("speed_method", task.fields)

    def test_no_voice_leaves_task_as_is(self) -> None:
        self.voice = None
        self.post_json("/speak", {"text": "x", "session_id": "s"})
        self.assertEqual("", self.tasks()[0].persona)

    def test_plain_text_goes_to_network_session(self) -> None:
        status, _ = self.request("/speak", "просто текст".encode(), content_type="text/plain")
        self.assertEqual(202, status)
        add, (_, task) = self.player.calls
        self.assertEqual(("add", NETWORK_SESSION, "network"), add)
        self.assertEqual(("просто текст", NETWORK_SESSION), (task.text, task.session_id))

    def test_bad_speak_400(self) -> None:
        for body in ({"text": "  "}, {"session_id": "s"}, {"text": "x", "session_id": 5},
                     {"text": "x", "cwd": ""}):
            with self.subTest(body=body):
                self.assertEqual(400, self.post_json("/speak", body)[0])
        self.assertEqual(400, self.request("/speak", b"[1]")[0])
        self.assertEqual(400, self.request("/speak", b"{bad")[0])
        self.assertEqual([], self.player.calls)

    def test_player_failure_500(self) -> None:
        self.player.fail = True
        with self.assertLogs("tts_player.api_server", level="ERROR"):
            status, reply = self.post_json("/speak", {"text": "x", "session_id": "s"})
        self.assertEqual(500, status)
        self.assertIn("плеер упал", reply["error"])

    def test_sentence_stored_and_taken(self) -> None:
        status, reply = self.request(f"/sentence?task=0a1f&name={WAV}", b"RIFFwav",
                                     content_type="audio/wav")
        self.assertEqual((202, {"ok": True}), (status, reply))
        [(kind, sentence)] = self.player.calls
        self.assertEqual(("sentence", "0a1f", "S", 0), (kind, sentence.task_id,
                                                        sentence.session_id, sentence.index))
        self.assertEqual(b"RIFFwav", sentence.path.read_bytes())

    def test_sentence_without_task_is_unknown(self) -> None:
        self.request(f"/sentence?name={WAV}", b"wav", content_type="audio/wav")
        self.assertEqual("unknown", self.player.calls[0][1].task_id)

    def test_bad_sentence_400(self) -> None:
        for path in (f"/sentence?task=ZZ&name={WAV}", "/sentence?task=0a&name=../x.wav",
                     "/sentence?task=0a"):
            with self.subTest(path=path):
                self.assertEqual(400, self.request(path, b"wav", content_type="audio/wav")[0])
        self.assertEqual([], self.player.calls)
        store = self.runtime / "tts-player" / "store"
        self.assertFalse(store.exists() and any(store.iterdir()))

    def test_listen_same_address_is_noop_and_busy_port_raises(self) -> None:
        self.api.listen("127.0.0.1", self.port)
        self.assertEqual(self.port, self.api.address[1])
        other = ApiServer(FakePlayer(), SentenceStore(self.runtime), on_main=lambda fn: fn())
        self.addCleanup(other.stop)
        with self.assertRaises(SettingsError):
            other.listen("127.0.0.1", self.port)

    def test_stop_closes_port(self) -> None:
        self.api.stop()
        self.assertIsNone(self.api.address)
        with self.assertRaises(urllib.error.URLError):
            urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2)


class RunOnMainTest(unittest.TestCase):
    def test_runs_in_main_loop_and_returns(self) -> None:
        loop = GLib.MainLoop()
        result: dict = {}
        main = threading.get_ident()

        def worker() -> None:
            try:
                result["value"] = run_on_main(lambda: threading.get_ident() == main)
                result["error"] = None
                try:
                    run_on_main(lambda: 1 / 0)
                except ZeroDivisionError as e:
                    result["error"] = e
            finally:
                GLib.idle_add(loop.quit)

        threading.Thread(target=worker).start()
        GLib.timeout_add(5000, loop.quit)
        loop.run()
        self.assertIs(True, result["value"])
        self.assertIsInstance(result["error"], ZeroDivisionError)

    def test_busy_loop_times_out(self) -> None:
        with self.assertRaises(MainLoopBusy):
            run_on_main(lambda: None, timeout=0.05)  # главный цикл не крутится


if __name__ == "__main__":
    unittest.main()
