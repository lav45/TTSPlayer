import array
import io
import math
import os
import tempfile
import unittest
import wave
from pathlib import Path

from tests.engines import RATE, FakeEngine, sine
from tests.voices import make_voice
from tts_service.engine import SherpaEngine, SynthesisError, Synthesizer
from tts_service.voices import Voices

# Путь к папке голоса Supertonic для теста с настоящей моделью
VOICE_ENV = "TTS_SERVICE_TEST_VOICE"


def read_wav(data: bytes) -> wave._wave_params:
    with wave.open(io.BytesIO(data), "rb") as reader:
        return reader.getparams()


class SynthesizerTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        folder = Path(directory.name)
        make_voice(folder, "a")
        self.voice = Voices(folder).find("a")
        self.engine = FakeEngine()
        self.synthesizer = Synthesizer(self.engine)

    def test_speed_1_gives_16_bit_mono_wav_of_the_model_samples(self):
        data = self.synthesizer.synthesize(self.voice, "Привет.", 3, 1.0, "ru")

        params = read_wav(data)
        self.assertEqual((1, 2, RATE, RATE), (params.nchannels, params.sampwidth, params.framerate, params.nframes))
        self.assertEqual([("Привет.", 3, "ru")], self.engine.requests)

    def test_model_loads_on_first_request_to_a_voice_and_stays(self):
        other = make_voice(self.voice.path.parent, "b")

        self.synthesizer.synthesize(self.voice, "Раз.", 0, 1.0, "ru")
        self.synthesizer.synthesize(self.voice, "Два.", 0, 1.0, "ru")
        self.assertEqual([self.voice.path], self.engine.loads)

        self.synthesizer.synthesize(Voices(other.parent).find("b"), "Три.", 0, 1.0, "ru")
        self.assertEqual([self.voice.path, other], self.engine.loads)

    def test_speed_2_halves_the_duration_through_atempo(self):
        data = self.synthesizer.synthesize(self.voice, "Привет.", 0, 2.0, "ru")

        params = read_wav(data)
        self.assertEqual(RATE, params.framerate)
        self.assertAlmostEqual(0.5, params.nframes / RATE, delta=0.02)

    def test_speed_0_5_doubles_the_duration_through_atempo(self):
        data = self.synthesizer.synthesize(self.voice, "Привет.", 0, 0.5, "ru")

        self.assertAlmostEqual(2.0, read_wav(data).nframes / RATE, delta=0.05)

    def test_quiet_and_loud_speech_come_out_at_minus_16_dbfs(self):
        # синус: RMS = амплитуда / √2; -16 dBFS — RMS 0.1585, амплитуда 0.2241
        for amplitude in (0.02, 0.9):
            with self.subTest(amplitude=amplitude):
                self.engine.samples = sine(1.0, amplitude)

                samples = pcm(self.synthesizer.synthesize(self.voice, "Привет.", 0, 1.0, "ru"))

                self.assertAlmostEqual(-16.0, dbfs(rms(samples)), delta=0.2)

    def test_gain_stops_where_the_peak_reaches_minus_1_dbfs(self):
        # тихая речь с одним щелчком в полную шкалу: до -16 dBFS не поднять, пик упирается в -1 dBFS (0.891)
        self.engine.samples = sine(1.0, 0.01)
        self.engine.samples[100] = 1.0

        samples = pcm(self.synthesizer.synthesize(self.voice, "Привет.", 0, 1.0, "ru"))

        self.assertAlmostEqual(-1.0, dbfs(max(abs(sample) for sample in samples) / 32768), delta=0.05)

    def test_speed_and_level_together(self):
        self.engine.samples = sine(1.0, 0.02)

        data = self.synthesizer.synthesize(self.voice, "Привет.", 0, 2.0, "ru")

        self.assertAlmostEqual(0.5, read_wav(data).nframes / RATE, delta=0.02)
        self.assertAlmostEqual(-16.0, dbfs(rms(pcm(data))), delta=0.3)

    def test_model_failure_raises_synthesis_error_with_the_cause(self):
        self.engine.failure = RuntimeError("onnx упал")

        with self.assertRaises(SynthesisError) as caught:
            self.synthesizer.synthesize(self.voice, "Привет.", 0, 1.0, "ru")

        self.assertIn("onnx упал", str(caught.exception))

    def test_load_failure_raises_synthesis_error_and_the_next_request_loads_again(self):
        self.engine.load_failure = RuntimeError("нет vocoder.int8.onnx")

        with self.assertRaises(SynthesisError) as caught:
            self.synthesizer.synthesize(self.voice, "Привет.", 0, 1.0, "ru")
        self.assertIn("нет vocoder.int8.onnx", str(caught.exception))

        self.engine.load_failure = None
        self.synthesizer.synthesize(self.voice, "Привет.", 0, 1.0, "ru")
        self.assertEqual(2, len(self.engine.loads))

    def test_no_frames_after_atempo_raise_synthesis_error(self):
        # ffmpeg 7.1 из 100 отсчётов при atempo=4 не выдаёт ни одного и завершается с кодом 0
        self.engine.samples = [0.1] * 100

        with self.assertRaises(SynthesisError) as caught:
            self.synthesizer.synthesize(self.voice, "Привет.", 0, 4.0, "ru")

        self.assertIn("atempo", str(caught.exception))

    def test_no_samples_raise_synthesis_error(self):
        self.engine.samples = []

        with self.assertRaises(SynthesisError):
            self.synthesizer.synthesize(self.voice, "Привет.", 0, 1.0, "ru")


@unittest.skipUnless(os.environ.get(VOICE_ENV), f"{VOICE_ENV} не задан: нет папки голоса Supertonic")
class SherpaEngineTest(unittest.TestCase):
    """Настоящая модель: VOICE_ENV — путь к папке голоса Supertonic (tts.json, voice.bin, *.int8.onnx)."""

    def test_russian_sentence_gives_speech_longer_than_half_a_second(self):
        path = Path(os.environ[VOICE_ENV])
        voice = Voices(path.parent).find(path.name)
        self.assertIsNotNone(voice, f"{path}: не голос Supertonic")

        data = Synthesizer(SherpaEngine()).synthesize(voice, "Привет, это проверка синтеза речи.", 0, 1.0, "ru")

        params = read_wav(data)
        self.assertGreater(params.nframes / params.framerate, 0.5)
        self.assertGreater(dbfs(rms(pcm(data))), -40.0)


def pcm(data: bytes) -> array.array:
    with wave.open(io.BytesIO(data), "rb") as reader:
        samples = array.array("h")
        samples.frombytes(reader.readframes(reader.getnframes()))
    return samples


def rms(samples: array.array) -> float:
    return math.sqrt(sum(sample * sample for sample in samples) / len(samples)) / 32768


def dbfs(linear: float) -> float:
    return 20 * math.log10(linear)


if __name__ == "__main__":
    unittest.main()
