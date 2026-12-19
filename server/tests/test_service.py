import subprocess
import unittest
from pathlib import Path

SERVICE = Path(__file__).resolve().parent.parent / "systemd" / "tts-server-service"


class ServiceScriptTest(unittest.TestCase):
    def test_no_argument_prints_usage_and_exits_2(self):
        result = subprocess.run([SERVICE], capture_output=True, text=True)

        self.assertEqual(2, result.returncode)
        self.assertEqual("usage: tts-server-service start|stop\n", result.stderr)

    def test_unknown_argument_prints_usage_and_exits_2(self):
        result = subprocess.run([SERVICE, "restart"], capture_output=True, text=True)

        self.assertEqual(2, result.returncode)
        self.assertEqual("usage: tts-server-service start|stop\n", result.stderr)
