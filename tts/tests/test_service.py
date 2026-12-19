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

    def run_start(self, image_exists):
        """start с заглушкой docker: (результат, вызовы docker по строкам)."""
        with tempfile.TemporaryDirectory() as stubs:
            calls = Path(stubs) / "calls"
            docker = Path(stubs) / "docker"
            docker.write_text(
                "#!/bin/sh\n"
                f'echo "$*" >> "{calls}"\n'
                'case "$*" in\n'
                '    "compose config --images") echo tts-service:app ;;\n'
                f'    "image inspect tts-service:app") exit {0 if image_exists else 1} ;;\n'
                "esac\n"
            )
            docker.chmod(0o755)
            result = subprocess.run([SERVICE, "start"], capture_output=True, text=True,
                                    env={**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"})
            return result, calls.read_text().splitlines()

    def test_start_builds_missing_image_then_runs_compose_up(self):
        result, calls = self.run_start(image_exists=False)

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(["compose config --images", "image inspect tts-service:app", "compose build",
                          "compose up --no-build"], calls)

    def test_start_with_image_runs_compose_up_without_build(self):
        result, calls = self.run_start(image_exists=True)

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(["compose config --images", "image inspect tts-service:app", "compose up --no-build"], calls)

    def test_build_builds_image_of_compose_project(self):
        with tempfile.TemporaryDirectory() as stubs:
            docker = Path(stubs) / "docker"
            docker.write_text('#!/bin/sh\necho "$PWD $*"\n')
            docker.chmod(0o755)
            result = subprocess.run([SERVICE, "build"], capture_output=True, text=True,
                                    env={**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"})

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(f"{SERVICE.parent.parent} compose build\n", result.stdout)
