"""Фон из терминала (tts_player.background): родитель ждёт готовности потомка и выходит."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CHILD = """
import os, sys, time
from pathlib import Path
from tts_player.background import detach
log, before, exit_code = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
detached = detach(log)
if isinstance(detached, int):
    sys.exit(detached)
print(before, file=sys.stderr, flush=True)
if exit_code != "-":
    sys.exit(int(exit_code))
detached.ready()
print(f"{os.getpid()} {os.getsid(0)} после", file=sys.stderr, flush=True)
time.sleep(30)
"""


class BackgroundTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "tts-player" / "player.log"

    def launch(self, exit_code: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-c", CHILD, str(self.log), "до готовности",
                               exit_code], cwd=ROOT, capture_output=True, text=True, timeout=10)

    def wait_log(self) -> str:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.log.exists() and "после" in self.log.read_text():
                return self.log.read_text()
            time.sleep(0.05)
        self.fail("потомок не написал в журнал")

    def test_parent_exits_when_child_is_ready_and_child_writes_to_log(self) -> None:
        result = self.launch("-")
        self.assertEqual(0, result.returncode)
        self.assertIn("до готовности", result.stderr)
        self.assertIn("работает в фоне (PID", result.stderr)
        self.assertNotIn("после", result.stderr)
        pid, sid = (int(field) for field in self.wait_log().split()[:2])
        self.addCleanup(os.kill, pid, 15)
        self.assertEqual(pid, sid)  # своя сессия процессов: Ctrl+C терминала не дойдёт
        self.assertIn(f"PID {pid}", result.stderr)

    def test_parent_exits_with_child_code_when_child_ends_before_ready(self) -> None:
        result = self.launch("3")
        self.assertEqual(3, result.returncode)
        self.assertIn("до готовности", result.stderr)
        self.assertNotIn("работает в фоне", result.stderr)
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
