import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import http.server
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from tests.fake_player_api import free_port

SCRIPT = Path(__file__).resolve().parent.parent / "bin" / "claude-code-hook"
HOST = "127.0.0.1"
FAST = 0.5  # хук выходит быстрее: Claude Code не ждёт доставки
WAIT = 30.0  # фоновая доставка с повторами уходит в журнал не позже
BODY = b'{"session_id": "s1", "text": "\xd0\x9f\xd1\x80\xd0\xb8\xd0\xb2\xd0\xb5\xd1\x82"}\r\n\x00\xff\n'


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        stub = self.server
        body = self.rfile.read(int(self.headers["Content-Length"]))
        stub.requests.append((self.path, body))
        stub.arrived.set()
        if stub.hold:
            stub.stopped.wait(WAIT)
            return
        self.send_response(202)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args) -> None:
        pass


class Stub(http.server.ThreadingHTTPServer):
    """Заглушка сервера К1: пишет путь и тело запроса; hold — принять и молчать."""
    daemon_threads = True

    def __init__(self, port: int, hold: bool = False) -> None:
        super().__init__((HOST, port), Handler)
        self.hold = hold
        self.requests: list[tuple[str, bytes]] = []
        self.arrived = threading.Event()
        self.stopped = threading.Event()
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.stopped.set()
        self.shutdown()
        self.server_close()


class ClaudeCodeHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="claude-code-hook-test-"))
        self.state = self.root / "state"
        self.tmp = self.root / "tmp"
        self.tmp.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.script = self.bin / "claude-code-hook"
        shutil.copy2(SCRIPT, self.script)
        self.stubs: list[Stub] = []

    def tearDown(self) -> None:
        for stub in self.stubs:
            stub.stop()
        deadline = time.monotonic() + WAIT
        while any(self.tmp.iterdir()) and time.monotonic() < deadline:
            time.sleep(0.1)  # фоновый curl ещё доставляет: каталог убирается после него
        shutil.rmtree(self.root)

    def serve(self, hold: bool = False, port: int | None = None) -> Stub:
        stub = Stub(port or free_port(), hold)
        self.stubs.append(stub)
        return stub

    def point_to(self, port: int) -> None:
        (self.bin / ".env").write_text(f"TTS_SERVER_URL=http://{HOST}:{port}\n")

    def run_hook(self, *args: str, stdin: bytes = BODY, script: Path | None = None):
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "XDG_STATE_HOME": str(self.state),
            "TMPDIR": str(self.tmp),
        }
        started = time.monotonic()
        # capture_output: communicate() ждёт закрытия труб всеми потомками, фоновый curl удержал бы их
        done = subprocess.run([str(script or self.script), *args], input=stdin, env=env,
                              capture_output=True, timeout=10)
        return done, time.monotonic() - started

    def wait_log(self, needle: str) -> str:
        log = self.state / "tts" / "hook.log"
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            text = log.read_text() if log.exists() else ""
            if needle in text:
                return text
            time.sleep(0.1)
        self.fail(f"в hook.log нет {needle!r}: {log.read_text() if log.exists() else 'файла нет'}")

    def test_body_arrives_byte_for_byte(self) -> None:
        stub = self.serve()
        self.point_to(stub.server_port)
        done, _ = self.run_hook("prompt")
        self.assertEqual(0, done.returncode)
        self.assertTrue(stub.arrived.wait(5))
        self.assertEqual([("/claude-code/prompt", BODY)], stub.requests)

    def test_every_event_goes_to_its_route(self) -> None:
        stub = self.serve()
        self.point_to(stub.server_port)
        events = ["start", "end", "prompt", "stop", "pre-tool-use", "post-tool-use"]
        for event in events:
            self.run_hook(event)
        deadline = time.monotonic() + 5
        while len(stub.requests) < len(events) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(sorted(f"/claude-code/{event}" for event in events),
                         sorted(path for path, _ in stub.requests))

    def test_exits_fast_when_server_holds_connection(self) -> None:
        stub = self.serve(hold=True)
        self.point_to(stub.server_port)
        done, elapsed = self.run_hook("stop")
        self.assertEqual(0, done.returncode)
        self.assertLess(elapsed, FAST)

    def test_exits_fast_when_port_is_closed(self) -> None:
        self.point_to(free_port())
        done, elapsed = self.run_hook("stop")
        self.assertEqual(0, done.returncode)
        self.assertLess(elapsed, FAST)

    def test_server_started_one_second_later_still_gets_the_request(self) -> None:
        port = free_port()
        self.point_to(port)
        self.run_hook("start")
        time.sleep(1.0)
        stub = self.serve(port=port)
        self.assertTrue(stub.arrived.wait(5))
        self.assertEqual([("/claude-code/start", BODY)], stub.requests)

    def test_server_never_up_logs_event_and_reason_and_removes_body_file(self) -> None:
        self.point_to(free_port())
        self.run_hook("end")
        text = self.wait_log("end")
        self.assertIn("end", text)
        self.assertIn("curl", text)
        deadline = time.monotonic() + 5
        while any(self.tmp.iterdir()) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual([], list(self.tmp.iterdir()))

    def test_env_file_next_to_script_sets_address(self) -> None:
        stub = self.serve()
        self.point_to(stub.server_port)
        self.run_hook("stop")
        self.assertTrue(stub.arrived.wait(5))

    def test_symlink_reads_env_next_to_real_file(self) -> None:
        stub = self.serve()
        self.point_to(stub.server_port)
        link_dir = self.root / "elsewhere"
        link_dir.mkdir()
        link = link_dir / "hook-link"
        link.symlink_to(self.script)
        done, _ = self.run_hook("stop", script=link)
        self.assertEqual(0, done.returncode)
        self.assertTrue(stub.arrived.wait(5))

    def test_env_file_ignores_other_keys_and_comments(self) -> None:
        stub = self.serve()
        (self.bin / ".env").write_text(
            f"# адрес\nOTHER=http://127.0.0.1:1\n\nTTS_SERVER_URL=http://{HOST}:{stub.server_port}\n")
        self.run_hook("stop")
        self.assertTrue(stub.arrived.wait(5))

    def test_unknown_event_and_no_argument_log_and_send_nothing(self) -> None:
        stub = self.serve()
        self.point_to(stub.server_port)
        for args, needle in [(("bogus",), "bogus"), ((), "нет события")]:
            with self.subTest(args=args):
                done, _ = self.run_hook(*args)
                self.assertEqual(0, done.returncode)
                self.wait_log(needle)
        time.sleep(0.3)
        self.assertEqual([], stub.requests)
        self.assertEqual([], list(self.tmp.iterdir()))


if __name__ == "__main__":
    unittest.main()
