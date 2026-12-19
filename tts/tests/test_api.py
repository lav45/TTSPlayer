import contextlib
import io
import json
import unittest
import wave

from tests.engines import RATE
from tests.service import ServiceTestCase
from tests.voices import make_voice


class ApiTest(ServiceTestCase):
    def setUp(self):
        super().setUp()
        make_voice(self.folder, "supertonic-3", speakers=10)

    def synthesize(self, **fields):
        request = {"text": "Привет.", "voice": "supertonic-3", "speaker": 3, "speed": 2.0, "lang": "ru", **fields}
        return self.request("POST", "/synthesize", {name: value for name, value in request.items() if value is not ...})

    def test_voices_lists_voice_folders_with_speakers_and_langs(self):
        status, headers, body = self.request("GET", "/voices")

        self.assertEqual(200, status)
        self.assertEqual("application/json; charset=utf-8", headers["Content-Type"])
        [voice] = json.loads(body)
        self.assertEqual({"id", "speakers", "langs"}, set(voice))
        self.assertEqual(("supertonic-3", 10), (voice["id"], voice["speakers"]))
        self.assertIn("ru", voice["langs"])

    def test_voices_reads_the_folder_on_every_request_and_skips_folders_that_are_not_voices(self):
        self.request("GET", "/voices")
        make_voice(self.folder, "another", speakers=2)
        (self.folder / "empty").mkdir()
        errors = io.StringIO()

        with contextlib.redirect_stderr(errors):
            status, _, body = self.request("GET", "/voices")

        self.assertEqual(200, status)
        self.assertEqual([("another", 2), ("supertonic-3", 10)],
                         [(voice["id"], voice["speakers"]) for voice in json.loads(body)])
        self.assertIn("empty", errors.getvalue())

    def test_synthesize_gives_wav_of_the_sentence(self):
        status, headers, body = self.synthesize(speed=1.0)

        self.assertEqual(200, status)
        self.assertEqual("audio/wav", headers["Content-Type"])
        self.assertEqual(str(len(body)), headers["Content-Length"])
        with wave.open(io.BytesIO(body), "rb") as reader:
            self.assertEqual((RATE, RATE), (reader.getframerate(), reader.getnframes()))
        self.assertEqual([("Привет.", 3, "ru")], self.engine.requests)

    def test_synthesize_does_not_report_other_folders_that_are_not_voices(self):
        (self.folder / "empty").mkdir()
        errors = io.StringIO()

        with contextlib.redirect_stderr(errors):
            status, _, _ = self.synthesize()

        self.assertEqual((200, ""), (status, errors.getvalue()))

    def test_synthesize_applies_the_speed(self):
        status, _, body = self.synthesize(speed=2.0)

        self.assertEqual(200, status)
        with wave.open(io.BytesIO(body), "rb") as reader:
            self.assertAlmostEqual(0.5, reader.getnframes() / RATE, delta=0.02)

    def test_second_request_to_a_voice_does_not_load_the_model_again(self):
        self.synthesize()
        self.synthesize()

        self.assertEqual([self.folder / "supertonic-3"], self.engine.loads)

    def test_bounds_of_speed_and_speaker_are_accepted(self):
        for fields in ({"speed": 0.5}, {"speed": 4.0}, {"speed": 3}, {"speaker": 0}, {"speaker": 9}):
            with self.subTest(fields=fields):
                self.assertEqual(200, self.synthesize(**fields)[0])

    def test_text_of_10000_characters_is_accepted_and_longer_is_413(self):
        self.assertEqual(200, self.synthesize(text="а" * 10000)[0])

        self.assertError(413, "text", self.synthesize(text="а" * 10001))
        self.assertEqual([], self.engine.requests[1:])

    def test_bad_fields_are_400_naming_the_field(self):
        cases = (
            ("text", {"text": ...}), ("text", {"text": ""}), ("text", {"text": "  "}), ("text", {"text": 5}),
            ("voice", {"voice": ...}), ("voice", {"voice": 5}),
            ("speed", {"speed": ...}), ("speed", {"speed": 0.49}), ("speed", {"speed": 4.01}),
            ("speed", {"speed": "2"}), ("speed", {"speed": True}),
            ("speaker", {"speaker": ...}), ("speaker", {"speaker": -1}), ("speaker", {"speaker": 10}),
            ("speaker", {"speaker": 1.5}), ("speaker", {"speaker": True}),
            ("lang", {"lang": ...}), ("lang", {"lang": "xx"}), ("lang", {"lang": 1}),
        )
        for word, fields in cases:
            with self.subTest(fields=fields):
                self.assertError(400, word, self.synthesize(**fields))
        self.assertEqual([], self.engine.requests)

    def test_body_that_is_not_a_json_object_is_400(self):
        for body in (b"{", b"[]"):
            with self.subTest(body=body):
                self.assertError(400, "JSON", self.request("POST", "/synthesize", body))

    def test_unknown_voice_is_404(self):
        self.assertError(404, "missing", self.synthesize(voice="missing"))
        self.assertError(404, "..", self.synthesize(voice=".."))

    def test_engine_failure_is_500_with_the_cause(self):
        self.engine.failure = RuntimeError("onnx упал")

        with contextlib.redirect_stderr(io.StringIO()):
            self.assertError(500, "onnx упал", self.synthesize())

    def test_unknown_path_is_404_and_unknown_method_is_405(self):
        self.assertError(404, "/nothing", self.request("GET", "/nothing"))

        status, headers, _ = self.request("DELETE", "/synthesize")
        self.assertEqual((405, "POST"), (status, headers["Allow"]))
        status, headers, _ = self.request("POST", "/voices")
        self.assertEqual((405, "GET"), (status, headers["Allow"]))


if __name__ == "__main__":
    unittest.main()
