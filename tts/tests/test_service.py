import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SERVICE = Path(__file__).resolve().parent.parent / "systemd" / "tts-service-service"


class ServiceScriptTest(unittest.TestCase):
    def test_no_argument_prints_usage_and_exits_2(self):
        result = subprocess.run([SERVICE], capture_output=True, text=True)

        self.assertEqual(2, result.returncode)
        self.assertEqual("usage: tts-service-service start|stop|build\n", result.stderr)

    def test_unknown_argument_prints_usage_and_exits_2(self):
        result = subprocess.run([SERVICE, "restart"], capture_output=True, text=True)

        self.assertEqual(2, result.returncode)
        self.assertEqual("usage: tts-service-service start|stop|build\n", result.stderr)

    def test_build_builds_image_of_compose_project(self):
        with tempfile.TemporaryDirectory() as stubs:
            docker = Path(stubs) / "docker"
            docker.write_text('#!/bin/sh\necho "$PWD $*"\n')
            docker.chmod(0o755)
            result = subprocess.run([SERVICE, "build"], capture_output=True, text=True,
                                    env={**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"})

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(f"{SERVICE.parent.parent} compose build\n", result.stdout)
