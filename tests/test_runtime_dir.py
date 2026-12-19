"""Каталог состояния: $XDG_RUNTIME_DIR, на macOS без него — $TMPDIR."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import unittest
from pathlib import Path

from tts_player.runtime_dir import cache_home, runtime_dir, state_home


class RuntimeDirTest(unittest.TestCase):
    def test_xdg_runtime_dir_wins_everywhere(self) -> None:
        env = {"XDG_RUNTIME_DIR": "/run/user/1000", "TMPDIR": "/var/folders/x/T/"}
        self.assertEqual(Path("/run/user/1000"), runtime_dir(env, "Linux"))
        self.assertEqual(Path("/run/user/1000"), runtime_dir(env, "Darwin"))

    def test_macos_falls_back_to_tmpdir(self) -> None:
        self.assertEqual(Path("/var/folders/x/T"), runtime_dir({"TMPDIR": "/var/folders/x/T/"}, "Darwin"))

    def test_linux_without_xdg_runtime_dir_has_none(self) -> None:
        self.assertIsNone(runtime_dir({"TMPDIR": "/tmp"}, "Linux"))
        self.assertIsNone(runtime_dir({"XDG_RUNTIME_DIR": ""}, "Darwin"))



class StateAndCacheHomeTest(unittest.TestCase):
    """Постоянные каталоги: кэш ядра, курсоры и прослушанное — XDG_STATE_HOME, озвучка — XDG_CACHE_HOME."""

    def test_xdg_variables_win(self) -> None:
        env = {"XDG_STATE_HOME": "/x/state", "XDG_CACHE_HOME": "/x/cache", "HOME": "/h"}
        self.assertEqual((Path("/x/state"), Path("/x/cache")), (state_home(env), cache_home(env)))

    def test_without_variables_or_empty_home_based(self) -> None:
        for env in ({"HOME": "/h"}, {"HOME": "/h", "XDG_STATE_HOME": "", "XDG_CACHE_HOME": ""}):
            with self.subTest(env=env):
                self.assertEqual((Path("/h/.local/state"), Path("/h/.cache")), (state_home(env), cache_home(env)))


if __name__ == "__main__":
    unittest.main()
