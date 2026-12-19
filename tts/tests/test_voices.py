import contextlib
import io
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from tests.voices import make_voice
from tts_service.voices import SUPERTONIC_LANGS, Voices, read_voice


class VoicesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)

    def test_voice_folder_gives_speakers_from_voice_bin_and_supertonic_langs(self):
        make_voice(self.folder, "supertonic-3", speakers=7)

        [voice] = Voices(self.folder).list()

        self.assertEqual(("supertonic-3", self.folder / "supertonic-3", 7), (voice.id, voice.path, voice.speakers))
        self.assertEqual(list(SUPERTONIC_LANGS), voice.langs)
        self.assertTrue({"ru", "en"} <= set(voice.langs), voice.langs)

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

    def test_unreadable_voice_bin_is_skipped_with_a_line_in_stderr(self):
        make_voice(self.folder, "locked")
        make_voice(self.folder, "open")
        errors = io.StringIO()
        real_open = Path.open

        def deny_locked(path, *args, **kwargs):
            if path.parent.name == "locked":
                raise PermissionError(13, "Permission denied", str(path))
            return real_open(path, *args, **kwargs)

        with unittest.mock.patch.object(Path, "open", deny_locked), contextlib.redirect_stderr(errors):
            voices = Voices(self.folder).list()

        self.assertEqual(["open"], [voice.id for voice in voices])
        self.assertIn("locked", errors.getvalue())
        self.assertIn("Permission denied", errors.getvalue())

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

    def test_find_gives_the_voice_by_id_or_none_without_lines_in_stderr(self):
        make_voice(self.folder, "supertonic-3", speakers=4)
        (self.folder / "no-json").mkdir()
        (self.folder / "README").write_text("")
        make_voice(self.folder / "nested", "inner")
        voices = Voices(self.folder)
        errors = io.StringIO()

        with contextlib.redirect_stderr(errors):
            self.assertEqual(4, voices.find("supertonic-3").speakers)
            for voice_id in ("no-json", "README", "missing", "..", ".", "", "nested/inner", "/", "a\0b"):
                with self.subTest(voice_id=voice_id):
                    self.assertIsNone(voices.find(voice_id))

        self.assertEqual("", errors.getvalue())

    def test_find_reads_only_the_folder_asked_for(self):
        make_voice(self.folder, "supertonic-3")
        make_voice(self.folder, "other")
        voices = Voices(self.folder)

        with unittest.mock.patch("tts_service.voices.read_voice", wraps=read_voice) as reader:
            voices.find("supertonic-3")

        self.assertEqual([unittest.mock.call(self.folder / "supertonic-3")], reader.call_args_list)

    def test_folder_with_a_dot_name_is_not_a_voice_and_is_silent(self):
        make_voice(self.folder, ".tmp-download")
        make_voice(self.folder, "a")
        voices = Voices(self.folder)
        errors = io.StringIO()

        with contextlib.redirect_stderr(errors):
            self.assertEqual(["a"], [voice.id for voice in voices.list()])
            self.assertIsNone(voices.find(".tmp-download"))

        self.assertEqual("", errors.getvalue())

    def test_exists_is_true_for_any_subfolder_with_a_voice_name(self):
        make_voice(self.folder, "a")
        (self.folder / "no-json").mkdir()
        (self.folder / ".tmp-x").mkdir()
        (self.folder / "README").write_text("")
        voices = Voices(self.folder)

        for voice_id in ("a", "no-json"):
            with self.subTest(voice_id=voice_id):
                self.assertTrue(voices.exists(voice_id))
        for voice_id in ("missing", "README", ".tmp-x", "..", "", "a/b"):
            with self.subTest(voice_id=voice_id):
                self.assertFalse(voices.exists(voice_id))


if __name__ == "__main__":
    unittest.main()
