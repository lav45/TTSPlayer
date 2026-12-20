"""GUI-тесты окна (tests/gui_window_cases.py) на бэкенде GTK Broadway.

broadwayd — свой дисплей в памяти с HTTP на 127.0.0.1: окна рисуются туда, а не на экран
пользователя. Подпроцесс тестов идёт без DISPLAY/WAYLAND_DISPLAY, с GDK_BACKEND=broadway
и своим XDG_RUNTIME_DIR (там сокет broadwayd).
"""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import os
import select
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.ports import free_port

ROOT = Path(__file__).resolve().parent.parent
BROADWAYD = shutil.which("broadwayd")
DISPLAY_NUMBER = 7
START_WAIT = 5.0
RUN_WAIT = 60.0


def broadway_env(environ: dict[str, str], runtime: Path) -> dict[str, str]:
    """Окружение процесса с окном на дисплее broadwayd в каталоге runtime, без экрана пользователя."""
    env = {k: v for k, v in environ.items()
           if k not in ("DISPLAY", "WAYLAND_DISPLAY", "TTS_PLAYER_GUI_TESTS")}
    env.update(XDG_RUNTIME_DIR=str(runtime), GDK_BACKEND="broadway",
               BROADWAY_DISPLAY=f":{DISPLAY_NUMBER}")
    return env


def start_broadwayd(case: unittest.TestCase, env: dict[str, str]) -> None:
    """Сокет broadwayd — абстрактный, с путём от XDG_RUNTIME_DIR: в своём каталоге номер
    дисплея не занят. Порт HTTP — свободный. Готовность — строка «Listening on»; остановка —
    в cleanup теста."""
    broadwayd = subprocess.Popen(
        [BROADWAYD, "--address", "127.0.0.1", "--port", str(free_port()), f":{DISPLAY_NUMBER}"],
        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True)
    case.addCleanup(stop_broadwayd, broadwayd)
    ready, _, _ = select.select([broadwayd.stdout], [], [], START_WAIT)
    line = broadwayd.stdout.readline() if ready else ""
    if not line.startswith("Listening on"):
        case.fail(f"broadwayd не готов за {START_WAIT} с: {line!r}")


def stop_broadwayd(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=START_WAIT)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    proc.stdout.close()


@unittest.skipUnless(BROADWAYD, "нет broadwayd (пакет libgtk-3-bin): GUI-тесты окна не запускаются")
class WindowGuiTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runtime = Path(tmp.name)
        self.runtime.chmod(0o700)
        self.env = broadway_env(dict(os.environ), self.runtime)
        start_broadwayd(self, self.env)

    def test_window_cases(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "unittest", "tests.gui_window_cases", "-v"],
            cwd=ROOT, env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, timeout=RUN_WAIT)
        output = result.stdout + result.stderr
        self.assertEqual(0, result.returncode, output)
        self.assertNotIn("skipped", output, output)
        self.assertIn("OK", output, output)


if __name__ == "__main__":
    unittest.main()
