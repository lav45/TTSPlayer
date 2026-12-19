import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from tests.voices import make_voice
from tts_service.voices import Voices

# Языки Supertonic в sherpa-onnx 2.0.4 (kSupertonicAvailableLangs без «na»)
SUPERTONIC_LANGS = ["en", "ko", "ja", "ar", "bg", "cs", "da", "de", "el", "es", "et", "fi", "fr", "hi", "hr", "hu",
                    "id", "it", "lt", "lv", "nl", "pl", "pt", "ro", "ru", "sk", "sl", "sv", "tr", "uk", "vi"]


class VoicesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)

    def test_voice_folder_gives_speakers_from_voice_bin_and_supertonic_langs(self):
        make_voice(self.folder, "supertonic-3", speakers=7)

        [voice] = Voices(self.folder).list()

        self.assertEqual(("supertonic-3", self.folder / "supertonic-3", 7), (voice.id, voice.path, voice.speakers))
        self.assertEqual(SUPERTONIC_LANGS, voice.langs)

    def test_folder_without_tts_json_or_voice_bin_is_skipped_with_a_line_in_stderr(self):
        make_voice(self.folder, "supertonic-3")
        (self.folder / "no-json").mkdir()
        (self.folder / "no-json" / "voice.bin").write_bytes(b"")
        (self.folder / "no-bin").mkdir()
        (self.folder / "no-bin" / "tts.json").write_text("{}")
        errors = io.StringIO()

        with contextlib.redirect_stderr(errors):
            voices = Voices(self.folder).list()

        self.assertEqual(["supertonic-3"], [voice.id for voice in voices])
        lines = errors.getvalue().splitlines()
        self.assertEqual(2, len(lines), lines)
        self.assertIn("no-bin", lines[0])
        self.assertIn("voice.bin", lines[0])
        self.assertIn("no-json", lines[1])
        self.assertIn("tts.json", lines[1])

    def test_short_voice_bin_is_skipped_with_a_line_in_stderr(self):
        voice = make_voice(self.folder, "broken")
        (voice / "voice.bin").write_bytes(b"\1\0")
        errors = io.StringIO()

        with contextlib.redirect_stderr(errors):
            voices = Voices(self.folder).list()

        self.assertEqual([], voices)
        self.assertIn("broken", errors.getvalue())

    def test_voice_bin_without_speakers_is_skipped_with_a_line_in_stderr(self):
        make_voice(self.folder, "silent", speakers=0)
        errors = io.StringIO()

        with contextlib.redirect_stderr(errors):
            voices = Voices(self.folder).list()

        self.assertEqual([], voices)
        self.assertIn("silent", errors.getvalue())

    def test_plain_file_in_the_folder_is_not_a_voice_and_is_silent(self):
        (self.folder / "README").write_text("")
        errors = io.StringIO()

        with contextlib.redirect_stderr(errors):
            voices = Voices(self.folder).list()

        self.assertEqual(([], ""), (voices, errors.getvalue()))

    def test_each_list_reads_the_folder_again(self):
        voices = Voices(self.folder)
        self.assertEqual([], voices.list())

        make_voice(self.folder, "b")
        make_voice(self.folder, "a")

        self.assertEqual(["a", "b"], [voice.id for voice in voices.list()])

    def test_find_gives_the_voice_by_id_or_none(self):
        make_voice(self.folder, "supertonic-3", speakers=4)
        (self.folder / "no-json").mkdir()
        voices = Voices(self.folder)

        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(4, voices.find("supertonic-3").speakers)
            self.assertIsNone(voices.find("no-json"))
            self.assertIsNone(voices.find("missing"))
            self.assertIsNone(voices.find(".."))


if __name__ == "__main__":
    unittest.main()
