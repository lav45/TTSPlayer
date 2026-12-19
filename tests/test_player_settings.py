"""Тесты PlayerSettings: файл настроек плеера (tail, autoplay, pause_others, gap_ms)."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tts_player.model import SpeechVoice
from tts_player.settings_error import SettingsError
from tts_player.player_settings import PlayerSettings, Prefs

# ключи удалённых настроек: приглушение
LEGACY_KEYS = ("duck",)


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

    def test_autoplay_defaults_to_true_and_false_is_read(self):
        self.assertIs(self.settings.load().autoplay, True)
        self.write_raw('{"autoplay": false}')
        with self.assertNoLogs("tts_player.player_settings", "WARNING"):
            self.assertIs(self.settings.load().autoplay, False)

    def test_bad_autoplay_defaults_to_true_keeps_others(self):
        for value in ("0", '"false"', "null"):
            with self.subTest(autoplay=value):
                prefs = self.load_warned('{"tail": 7, "autoplay": %s}' % value)
                self.assertEqual(prefs, Prefs(7, autoplay=True))

    def test_autoplay_saved_and_read_back(self):
        self.settings.save(Prefs(tail=4, autoplay=False))
        self.assertEqual(self.settings.load(), Prefs(tail=4, autoplay=False))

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

    def test_old_dictation_gap_ms_key_is_ignored_without_warning(self):
        """Поле «Продолжать после диктовки через» убрано: ключ прежних версий не мешает."""
        self.write_raw('{"tail": 7, "gap_ms": 1500, "dictation_gap_ms": 4500}')
        with self.assertNoLogs("tts_player.player_settings", "WARNING"):
            self.assertEqual(Prefs(tail=7, gap_ms=1500), self.settings.load())


class ListenLoadTest(PlayerSettingsCase):
    def test_missing_listen_keys_default_without_warning(self):
        self.write_raw('{"tail": 3}')
        with self.assertNoLogs("tts_player.player_settings", "WARNING"):
            prefs = self.settings.load()
        self.assertEqual(("127.0.0.1", 8737), (prefs.listen_host, prefs.listen_port))

    def test_bad_listen_values_default_keep_others(self):
        for raw in ('{"tail": 7, "listen_host": ""}', '{"tail": 7, "listen_host": 1}',
                    '{"tail": 7, "listen_port": 70000}', '{"tail": 7, "listen_port": "1"}',
                    '{"tail": 7, "listen_port": 0}'):
            with self.subTest(raw=raw):
                self.assertEqual(Prefs(7), self.load_warned(raw))


class SaveTest(PlayerSettingsCase):
    def test_roundtrip_creates_dir_without_tmp(self):
        self.settings.save(Prefs(3))
        self.assertEqual(self.settings.load(), Prefs(3))
        self.assertEqual(json.loads(self.path.read_text()),
                         {"tail": 3, "autoplay": True, "pause_others": True, "gap_ms": 3000,
                          "listen_host": "127.0.0.1", "listen_port": 8737,
                          "tts_url": "http://127.0.0.1:8738", "voice": "supertonic-3",
                          "speaker": 3, "lang": "ru", "speed": 1.7,
                          "servers": ["http://127.0.0.1:8737"], "text_cache_count": 500,
                          "text_cache_days": 30, "audio_cache_count": 200, "audio_cache_days": 7})
        self.assertEqual([p.name for p in self.dir.iterdir()], ["settings.json"])

    def test_pause_others_false_is_written(self):
        self.settings.save(Prefs(4, pause_others=False))
        self.assertEqual(json.loads(self.path.read_text()),
                         {"tail": 4, "autoplay": True, "pause_others": False, "gap_ms": 3000,
                          "listen_host": "127.0.0.1", "listen_port": 8737,
                          "tts_url": "http://127.0.0.1:8738", "voice": "supertonic-3",
                          "speaker": 3, "lang": "ru", "speed": 1.7,
                          "servers": ["http://127.0.0.1:8737"], "text_cache_count": 500,
                          "text_cache_days": 30, "audio_cache_count": 200, "audio_cache_days": 7})

    def test_listen_address_is_written_and_read_back(self):
        self.settings.save(Prefs(listen_host="0.0.0.0", listen_port=9000))
        data = json.loads(self.path.read_text())
        self.assertEqual(("0.0.0.0", 9000), (data["listen_host"], data["listen_port"]))
        self.assertEqual(Prefs(listen_host="0.0.0.0", listen_port=9000), self.settings.load())

    def test_bad_listen_address_leaves_file_untouched(self):
        self.write_raw('{"tail": 4}')
        before = self.path.read_bytes()
        for prefs in (Prefs(listen_host=""), Prefs(listen_host="a b"), Prefs(listen_host=5),
                      Prefs(listen_port=-1), Prefs(listen_port=0), Prefs(listen_port=65536), Prefs(listen_port="80"),
                      Prefs(listen_port=True)):
            with self.subTest(prefs=prefs), self.assertRaises(SettingsError):
                self.settings.save(prefs)
        self.assertEqual(self.path.read_bytes(), before)

    def test_gap_ms_is_written(self):
        self.settings.save(Prefs(gap_ms=1500))
        self.assertEqual(1500, json.loads(self.path.read_text())["gap_ms"])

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


class VoiceTest(PlayerSettingsCase):
    """Голос озвучки и адрес TTS сервиса (К5): голос, говорящий, язык, скорость."""

    def test_defaults_are_installed_supertonic_voice_and_local_service(self):
        prefs = self.settings.load()
        self.assertEqual(SpeechVoice("supertonic-3", 3, "ru", 1.7), prefs.speech_voice)
        self.assertEqual("http://127.0.0.1:8738", prefs.tts_url)

    def test_saved_voice_is_read_back(self):
        prefs = Prefs(voice="other", speaker=1, lang="en", speed=2.25,
                      tts_url="http://10.0.0.2:9000")
        self.settings.save(prefs)
        self.assertEqual(prefs, self.settings.load())

    def test_bad_voice_values_are_defaults_with_warning(self):
        defaults = Prefs()
        for key, value in (("voice", ""), ("voice", 3), ("speaker", -1), ("speaker", True),
                           ("lang", ""), ("speed", 0.4), ("speed", 4.5), ("speed", "2"),
                           ("tts_url", "http://h:1/path"), ("tts_url", 5)):
            with self.subTest(key=key, value=value):
                prefs = self.load_warned(json.dumps({key: value}))
                self.assertEqual(getattr(defaults, key), getattr(prefs, key))

    def test_bad_voice_values_are_not_saved(self):
        for prefs in (Prefs(voice=""), Prefs(speaker=-1), Prefs(lang=""), Prefs(speed=5.0),
                      Prefs(tts_url="ftp://h:1")):
            with self.subTest(prefs=prefs), self.assertRaises(SettingsError):
                self.settings.save(prefs)
        self.assertFalse(self.path.exists())


class ImportVoiceTest(PlayerSettingsCase):
    """Первый запуск: голос, говорящий и скорость — из активной персоны claude-tts."""

    def test_without_voice_in_file_persona_values_are_saved(self):
        self.write_raw('{"tail": 7}')
        self.settings.import_voice({"voice": "supertonic-2", "speaker": 5, "speed": 1.5})
        self.assertEqual(Prefs(7, voice="supertonic-2", speaker=5, speed=1.5), self.settings.load())

    def test_persona_with_only_speed_keeps_supertonic_voice(self):
        """Живая персона без sherpa-голоса: голос — supertonic-3 (его ставит установщик),
        скорость — персоны."""
        self.settings.import_voice({"speed": 2.0})
        self.assertEqual(SpeechVoice("supertonic-3", 3, "ru", 2.0),
                         self.settings.load().speech_voice)

    def test_saved_voice_is_not_replaced(self):
        self.settings.save(Prefs(voice="mine"))
        self.settings.import_voice({"voice": "supertonic-2"})
        self.assertEqual("mine", self.settings.load().voice)

    def test_persona_speed_out_of_range_is_not_taken(self):
        self.settings.import_voice({"voice": "supertonic-2", "speed": 9})
        self.assertEqual(Prefs(voice="supertonic-2"), self.settings.load())

    def test_no_file_and_no_persona_values_writes_nothing(self):
        self.settings.import_voice({})
        self.assertFalse(self.path.exists())



class ServersAndCacheTest(PlayerSettingsCase):
    """Серверы К3/К6 и сроки кэша: текст — 500 сообщений и 30 дней, озвучка — 200 и 7 дней."""

    def test_defaults(self):
        prefs = self.settings.load()
        self.assertEqual((("http://127.0.0.1:8737",), 500, 30, 200, 7),
                         (prefs.servers, prefs.text_cache_count, prefs.text_cache_days,
                          prefs.audio_cache_count, prefs.audio_cache_days))

    def test_saved_and_read_back(self):
        prefs = Prefs(servers=("http://10.0.0.2:8737", "http://127.0.0.1:9000"), text_cache_count=10,
                      text_cache_days=2, audio_cache_count=3, audio_cache_days=1)
        self.settings.save(prefs)
        self.assertEqual(prefs, self.settings.load())
        self.assertEqual(["http://10.0.0.2:8737", "http://127.0.0.1:9000"],
                         json.loads(self.path.read_text(encoding="utf-8"))["servers"])

    def test_no_servers_is_allowed(self):
        self.write_raw('{"servers": []}')
        self.assertEqual((), self.settings.load().servers)

    def test_bad_servers_default_with_warning(self):
        for value in ('"http://a:1"', '["http://a:1/path"]', '["a:1"]', '[1]'):
            with self.subTest(value=value):
                prefs = self.load_warned('{"servers": %s, "tail": 7}' % value)
                self.assertEqual((Prefs().servers, 7), (prefs.servers, prefs.tail))

    def test_bad_cache_limits_default_with_warning(self):
        for key in ("text_cache_count", "text_cache_days", "audio_cache_count", "audio_cache_days"):
            for value in ("0", "-1", "1.5", "true", '"5"'):
                with self.subTest(key=key, value=value):
                    prefs = self.load_warned('{"%s": %s}' % (key, value))
                    self.assertEqual(getattr(Prefs(), key), getattr(prefs, key))

    def test_save_rejects_bad_server_and_limit(self):
        with self.assertRaisesRegex(SettingsError, "http://хост:порт"):
            self.settings.save(Prefs(servers=("localhost",)))
        with self.assertRaisesRegex(SettingsError, "целое ≥ 1"):
            self.settings.save(Prefs(audio_cache_days=0))


if __name__ == "__main__":
    unittest.main()
