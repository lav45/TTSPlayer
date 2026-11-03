"""Тесты PlayerSettings: файл настроек плеера (tail, pause_others, gap_ms, dictation_gap_ms)."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tts_player.settings_error import SettingsError
from tts_player.player_settings import PlayerSettings, Prefs

# ключи удалённых настроек: приглушение и кнопка автовоспроизведения
LEGACY_KEYS = ("duck", "autoplay")


class PlayerSettingsCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "tts-player"
        self.path = self.dir / "settings.json"
        self.settings = PlayerSettings(self.path)

    def write_raw(self, text):
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path.write_text(text, encoding="utf-8")

    def load_warned(self, text):
        self.write_raw(text)
        with self.assertLogs("tts_player.player_settings", "WARNING") as logged:
            prefs = self.settings.load()
        self.assertEqual(1, len(logged.records))
        return prefs


class DefaultPathTest(unittest.TestCase):
    def test_xdg_config_home(self):
        path = PlayerSettings.default_path({"XDG_CONFIG_HOME": "/x/cfg", "HOME": "/h"})
        self.assertEqual(path, Path("/x/cfg/tts-player/settings.json"))

    def test_without_xdg(self):
        path = PlayerSettings.default_path({"HOME": "/h"})
        self.assertEqual(path, Path("/h/.config/tts-player/settings.json"))

    def test_empty_xdg_ignored(self):
        path = PlayerSettings.default_path({"XDG_CONFIG_HOME": "", "HOME": "/h"})
        self.assertEqual(path, Path("/h/.config/tts-player/settings.json"))


class LoadTest(PlayerSettingsCase):
    def test_no_file(self):
        self.assertEqual(self.settings.load(), Prefs(5))

    def test_valid(self):
        self.write_raw('{"tail": 7}')
        self.assertEqual(self.settings.load(), Prefs(7))

    def test_missing_pause_others_defaults_to_true_without_warning(self):
        self.write_raw('{"tail": 3}')
        with self.assertNoLogs("tts_player.player_settings", "WARNING"):
            self.assertIs(self.settings.load().pause_others, True)

    def test_no_file_pause_others_is_true(self):
        self.assertIs(Prefs().pause_others, True)
        self.assertIs(self.settings.load().pause_others, True)

    def test_pause_others_false_read_without_warning(self):
        self.write_raw('{"pause_others": false}')
        with self.assertNoLogs("tts_player.player_settings", "WARNING"):
            self.assertIs(self.settings.load().pause_others, False)

    def test_bad_pause_others_defaults_to_true_keeps_others(self):
        for value in ("0", '"false"', "null"):
            with self.subTest(pause_others=value):
                prefs = self.load_warned(
                    '{"tail": 7, "pause_others": %s}' % value)
                self.assertEqual(prefs, Prefs(7, pause_others=True))

    def test_legacy_key_ignored_without_warning(self):
        """Ключ удалённой настройки остался в файлах прежних версий: не читается и не предупреждает."""
        for key in LEGACY_KEYS:
            for value in ("55", "false", "true"):
                with self.subTest(key=key, value=value):
                    self.write_raw('{"tail": 7, "%s": %s, "pause_others": false}' % (key, value))
                    with self.assertNoLogs("tts_player.player_settings", "WARNING"):
                        self.assertEqual(self.settings.load(), Prefs(tail=7, pause_others=False))

    def test_bad_legacy_value_ignored_without_warning(self):
        for key in LEGACY_KEYS:
            with self.subTest(key=key):
                self.write_raw('{"tail": 7, "%s": "loud"}' % key)
                with self.assertNoLogs("tts_player.player_settings", "WARNING"):
                    self.assertEqual(self.settings.load(), Prefs(tail=7))

    def test_broken_json(self):
        self.assertEqual(self.load_warned("{oops"), Prefs())

    def test_not_object(self):
        self.assertEqual(self.load_warned("[1, 2]"), Prefs())

    def test_bad_tail_keeps_pause_others(self):
        for tail in ("0", "21", '"5"', "true", "2.5", "null"):
            with self.subTest(tail=tail):
                prefs = self.load_warned('{"tail": %s, "pause_others": false}' % tail)
                self.assertEqual(prefs, Prefs(5, pause_others=False))

    def test_bounds_accepted(self):
        for tail in (1, 20):
            with self.subTest(tail=tail):
                self.write_raw(json.dumps({"tail": tail}))
                self.assertEqual(self.settings.load().tail, tail)

    def test_missing_gap_ms_defaults_to_3000_without_warning(self):
        self.write_raw('{"tail": 7}')
        with self.assertNoLogs("tts_player.player_settings", "WARNING"):
            self.assertEqual(3000, self.settings.load().gap_ms)

    def test_gap_ms_bounds_accepted(self):
        for gap_ms in (0, 10000):
            with self.subTest(gap_ms=gap_ms):
                self.write_raw(json.dumps({"gap_ms": gap_ms}))
                self.assertEqual(gap_ms, self.settings.load().gap_ms)

    def test_bad_gap_ms_defaults_to_3000_keeps_others(self):
        for gap_ms in ("-1", "10001", '"3000"', "true", "2.5", "null"):
            with self.subTest(gap_ms=gap_ms):
                prefs = self.load_warned('{"tail": 7, "pause_others": false, "gap_ms": %s}' % gap_ms)
                self.assertEqual(Prefs(tail=7, pause_others=False), prefs)

    def test_missing_dictation_gap_ms_defaults_to_3000_without_warning(self):
        self.write_raw('{"tail": 7}')
        with self.assertNoLogs("tts_player.player_settings", "WARNING"):
            self.assertEqual(3000, self.settings.load().dictation_gap_ms)

    def test_dictation_gap_ms_bounds_accepted(self):
        for value in (0, 10000):
            with self.subTest(dictation_gap_ms=value):
                self.write_raw(json.dumps({"dictation_gap_ms": value}))
                self.assertEqual(value, self.settings.load().dictation_gap_ms)

    def test_bad_dictation_gap_ms_defaults_to_3000_keeps_others(self):
        for value in ("-1", "10001", '"3000"', "true", "1.5", "null"):
            with self.subTest(dictation_gap_ms=value):
                prefs = self.load_warned(
                    '{"tail": 7, "gap_ms": 1500, "dictation_gap_ms": %s}' % value)
                self.assertEqual(Prefs(tail=7, gap_ms=1500), prefs)


class SaveTest(PlayerSettingsCase):
    def test_roundtrip_creates_dir_without_tmp(self):
        self.settings.save(Prefs(3))
        self.assertEqual(self.settings.load(), Prefs(3))
        self.assertEqual(json.loads(self.path.read_text()),
                         {"tail": 3, "pause_others": True, "gap_ms": 3000, "dictation_gap_ms": 3000})
        self.assertEqual([p.name for p in self.dir.iterdir()], ["settings.json"])

    def test_pause_others_false_is_written(self):
        self.settings.save(Prefs(4, pause_others=False))
        self.assertEqual(json.loads(self.path.read_text()),
                         {"tail": 4, "pause_others": False, "gap_ms": 3000, "dictation_gap_ms": 3000})

    def test_gap_ms_is_written(self):
        self.settings.save(Prefs(gap_ms=1500))
        self.assertEqual(1500, json.loads(self.path.read_text())["gap_ms"])

    def test_dictation_gap_ms_is_written(self):
        self.settings.save(Prefs(dictation_gap_ms=4500))
        self.assertEqual(4500, json.loads(self.path.read_text())["dictation_gap_ms"])

    def test_bad_dictation_gap_ms_leaves_file_untouched(self):
        self.write_raw('{"tail": 4}')
        before = self.path.read_bytes()
        for value in (-1, 10001, "3000", True, 1.5):
            with self.subTest(dictation_gap_ms=value), self.assertRaises(SettingsError):
                self.settings.save(Prefs(dictation_gap_ms=value))
        self.assertEqual(self.path.read_bytes(), before)

    def test_bad_gap_ms_leaves_file_untouched(self):
        self.write_raw('{"tail": 4}')
        before = self.path.read_bytes()
        for gap_ms in (-1, 10001, "3000", True, 2.5):
            with self.subTest(gap_ms=gap_ms), self.assertRaises(SettingsError):
                self.settings.save(Prefs(gap_ms=gap_ms))
        self.assertEqual(self.path.read_bytes(), before)

    def test_bad_tail_leaves_file_untouched(self):
        self.write_raw('{"tail": 4}')
        before = self.path.read_bytes()
        for tail in (0, 21, "5", True, 2.5):
            with self.subTest(tail=tail), self.assertRaises(SettingsError):
                self.settings.save(Prefs(tail))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual([p.name for p in self.dir.iterdir()], ["settings.json"])

    def test_no_write_permission(self):
        self.dir.mkdir(parents=True)
        self.dir.chmod(0o555)
        self.addCleanup(self.dir.chmod, 0o755)
        if os.access(self.dir, os.W_OK):
            self.skipTest("права не действуют (root)")
        with self.assertRaises(SettingsError):
            self.settings.save(Prefs(3))

    def test_mkdir_failure(self):
        blocker = Path(self.dir.parent / "file")
        blocker.write_text("x")
        with self.assertRaises(SettingsError):
            PlayerSettings(blocker / "sub" / "settings.json").save(Prefs(3))

    def test_non_oserror_leaves_no_tmp(self):
        self.dir.mkdir(parents=True)
        with mock.patch("tts_player.atomic_json.json.dump", side_effect=TypeError("boom")):
            with self.assertRaises(TypeError):
                self.settings.save(Prefs(3))
        self.assertEqual(list(self.dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
