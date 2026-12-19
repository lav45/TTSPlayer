"""Голос активной персоны claude-tts для первого запуска плеера."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import json
import tempfile
import unittest
from pathlib import Path

from tts_player.claude_tts_config import persona_voice

SUPERTONIC = "supertonic-3"


class PersonaVoiceTest(unittest.TestCase):
    """Голос активной персоны для настроек плеера при первом запуске (PlayerSettings.import_voice)."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.json"

    def voice_of(self, persona: dict) -> dict:
        self.path.write_text(json.dumps({"active_persona": "p", "personas": {"p": persona}}),
                             encoding="utf-8")
        return persona_voice(self.path)

    def test_sherpa_voice_speaker_and_speed_of_active_persona(self) -> None:
        self.assertEqual({"voice": SUPERTONIC, "speaker": 3, "speed": 1.7},
                         self.voice_of({"voice_sherpa": SUPERTONIC, "speaker_sherpa": 3,
                                        "speed": 1.7, "speed_method": "length_scale"}))

    def test_persona_without_sherpa_voice_gives_only_speed(self) -> None:
        self.assertEqual({"speed": 2.0}, self.voice_of({"voice": "en_US-hfc_male-medium",
                                                        "speed": 2.0}))

    def test_values_the_player_cannot_take_are_left_out(self) -> None:
        self.assertEqual({}, self.voice_of({"voice_sherpa": "", "speaker_sherpa": -1,
                                            "speed": "fast"}))

    def test_config_shaped_like_live_one_gives_only_speed(self) -> None:
        """Как живой config.json: активная персона Piper (voice, speed 2.0, speed_method
        playback), sherpa-голоса нет ни у персоны, ни в файле — берётся только скорость: у
        Supertonic форк тоже синтезирует на 1.0 и ускоряет atempo, как TTS сервис."""
        self.path.write_text(json.dumps({
            "version": 2, "mode": "queue", "active_persona": "claude-prime", "muted": False,
            "queue": {"max_depth": 20, "normalize_dbfs": -16},
            "personas": {
                "claude-prime": {"description": "d", "voice": "en_US-hfc_male-medium",
                                 "speed": 2.0, "speed_method": "playback", "max_chars": 10000,
                                 "ai_type": "claude"},
                "claude-chill": {"voice": "en_US-hfc_male-medium", "speed": 1.5,
                                 "speed_method": "length_scale"}}}), encoding="utf-8")
        self.assertEqual({"speed": 2.0}, persona_voice(self.path))

    def test_missing_or_broken_config_gives_nothing(self) -> None:
        self.assertEqual({}, persona_voice(self.path))
        self.path.write_text("{не json", encoding="utf-8")
        self.assertEqual({}, persona_voice(self.path))
        self.path.write_text(json.dumps({"active_persona": "x", "personas": {}}), encoding="utf-8")
        self.assertEqual({}, persona_voice(self.path))


if __name__ == "__main__":
    unittest.main()
