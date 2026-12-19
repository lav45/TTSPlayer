import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import array
import io
import math
import os
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import wave
from collections.abc import Mapping
from pathlib import Path

from tts_player.speech_text import speech_sentences
from tts_player.tts_client import TtsClient, TtsError

SERVICE_URL = os.environ.get("TTS_SERVICE_URL")
SKIP_REASON = "TTS_SERVICE_URL не задан: нужен TTS сервис в compose (см. docs/wiki/testing/running-tests.md)"
JOINT_VOICE_ENV = "TTS_JOINT_VOICE"  # папка голоса для стыка, если задана


def joint_voice(environ: Mapping[str, str] = os.environ, home: Path = Path.home()) -> Path:
    """Папка голоса Supertonic 3, которую команда стыка копирует в папку голосов сервиса: TTS_JOINT_VOICE; иначе папка
    с supertonic-3 в имени, tts.json и voice.bin (так голос опознаёт TTS сервис) из папки голосов install.sh client
    (${XDG_DATA_HOME:-~/.local/share}/tts/voices); иначе модель прежней установки claude-tts
    (~/.claude-tts/sherpa-models/supertonic-3)."""
    if environ.get(JOINT_VOICE_ENV):
        return Path(environ[JOINT_VOICE_ENV])
    voices = Path(environ.get("XDG_DATA_HOME") or home / ".local" / "share") / "tts" / "voices"
    found = sorted(path for path in voices.glob("*supertonic-3*")
                   if (path / "tts.json").is_file() and (path / "voice.bin").is_file())
    return found[0] if found else home / ".claude-tts" / "sherpa-models" / "supertonic-3"


VOICE_ID = joint_voice().name  # id голоса в сервисе — имя его папки
LANG = "ru"
SPEAKER = 0
TEXT = "Привет, это проверка синтеза речи. Сервис работает в контейнере и отвечает по сети."
# Сколько тест ждёт запуска сервиса, с; первый синтез грузит модель, поэтому запрос ждёт дольше обычного
STARTUP_WAIT = 15.0
STARTUP_POLL = 0.2
SYNTHESIS_TIMEOUT = 120.0
MIN_DURATION = 0.5  # с: короче — не речь предложения
TARGET_DBFS = -16.0  # уровень речи, к которому сервис приводит каждый WAV
LEVEL_TOLERANCE_DB = 2.0
LEVEL_WINDOW_S = 0.05
LOUD_FRACTION = 0.2  # доля самых громких окон, по которым считается уровень речи
FASTER = 0.7  # WAV на скорости 2.0 короче WAV на скорости 1.0 хотя бы во столько раз
GITHUB_URL = "https://api.github.com/"
GITHUB_PROBE_TIMEOUT = 5.0
SUPERTONIC = "supertonic"  # каталог — ассеты GitHub с этим словом в имени (tts_service.catalog)
BAD_GATEWAY = "502"  # ответ сервиса, когда ему не ответил GitHub


def read_wav(wav: bytes) -> tuple[array.array, int]:
    """Отсчёты 16-битного моно-WAV и частота."""
    with wave.open(io.BytesIO(wav), "rb") as reader:
        samples = array.array("h")
        samples.frombytes(reader.readframes(reader.getnframes()))
        return samples, reader.getframerate()


def duration(wav: bytes) -> float:
    samples, rate = read_wav(wav)
    return len(samples) / rate


def speech_level_dbfs(wav: bytes) -> float:
    """Уровень речи в dBFS: средний RMS самой громкой пятой части окон по 50 мс (как меряет сервис)."""
    samples, rate = read_wav(wav)
    window = int(rate * LEVEL_WINDOW_S)
    levels = sorted(
        math.sqrt(sum(sample * sample for sample in samples[start:start + window]) / window) / 32768
        for start in range(0, len(samples) - window + 1, window)
    )
    loud = levels[int(len(levels) * (1 - LOUD_FRACTION)):]
    return 20 * math.log10(sum(loud) / len(loud))


def github_reachable() -> bool:
    try:
        urllib.request.urlopen(GITHUB_URL, timeout=GITHUB_PROBE_TIMEOUT).close()
        return True
    except urllib.error.HTTPError:
        return True
    except OSError:
        return False


class JointVoiceTest(unittest.TestCase):
    """Откуда команда стыка берёт голос (без сервиса, не пропускается)."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def voice_in_new_folder(self, name: str, files: tuple[str, ...] = ("tts.json", "voice.bin")) -> Path:
        voice = self.home / ".local" / "share" / "tts" / "voices" / name
        voice.mkdir(parents=True)
        for name in files:
            (voice / name).write_text("x")
        return voice

    def test_env_wins(self) -> None:
        self.voice_in_new_folder("sherpa-onnx-supertonic-3-tts-int8-2026-05-11")
        self.assertEqual(Path("/v/x"), joint_voice({JOINT_VOICE_ENV: "/v/x"}, self.home))

    def test_new_voices_folder_comes_next(self) -> None:
        voice = self.voice_in_new_folder("sherpa-onnx-supertonic-3-tts-int8-2026-05-11")
        self.voice_in_new_folder("other")
        self.assertEqual(voice, joint_voice({}, self.home))

    def test_folder_without_voice_bin_is_not_a_voice(self) -> None:
        """Голос — папка с tts.json и voice.bin, как его опознаёт TTS сервис."""
        self.voice_in_new_folder("sherpa-onnx-supertonic-3-a", ("tts.json",))
        voice = self.voice_in_new_folder("sherpa-onnx-supertonic-3-b")
        self.assertEqual(voice, joint_voice({}, self.home))

    def test_xdg_data_home_moves_new_folder(self) -> None:
        data = self.home / "data"
        voice = data / "tts" / "voices" / "supertonic-3"
        voice.mkdir(parents=True)
        (voice / "tts.json").write_text("{}")
        (voice / "voice.bin").write_text("x")
        self.assertEqual(voice, joint_voice({"XDG_DATA_HOME": str(data)}, self.home))

    def test_old_claude_tts_model_is_last(self) -> None:
        self.assertEqual(self.home / ".claude-tts" / "sherpa-models" / "supertonic-3", joint_voice({}, self.home))


@unittest.skipUnless(SERVICE_URL, SKIP_REASON)
class TtsJointTest(unittest.TestCase):
    """TtsClient на хосте против настоящего TTS сервиса в compose с голосом Supertonic во временной папке."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TtsClient(SERVICE_URL, timeout=SYNTHESIS_TIMEOUT)
        cls.wait_for_service()

    @classmethod
    def wait_for_service(cls) -> None:
        """Контейнер только что поднят: ждать, пока сервис начнёт отвечать."""
        probe = TtsClient(SERVICE_URL, timeout=1.0)
        deadline = time.monotonic() + STARTUP_WAIT
        while True:
            try:
                probe.voices()
                return
            except TtsError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(STARTUP_POLL)

    def test_voices_list_contains_the_voice_from_the_mounted_folder(self) -> None:
        voice = next(voice for voice in self.client.voices() if voice.id == VOICE_ID)

        self.assertIn(LANG, voice.langs)
        self.assertGreater(voice.speakers, SPEAKER)

    def test_every_sentence_is_synthesized_into_audible_wav_at_target_level(self) -> None:
        sentences = speech_sentences(TEXT)
        self.assertEqual(2, len(sentences))

        for sentence in sentences:
            with self.subTest(sentence=sentence):
                wav = self.client.synthesize(sentence, VOICE_ID, SPEAKER, 1.0, LANG)

                self.assertGreater(duration(wav), MIN_DURATION)
                self.assertAlmostEqual(TARGET_DBFS, speech_level_dbfs(wav), delta=LEVEL_TOLERANCE_DB)

    def test_double_speed_gives_noticeably_shorter_wav(self) -> None:
        sentence = speech_sentences(TEXT)[0]

        normal = self.client.synthesize(sentence, VOICE_ID, SPEAKER, 1.0, LANG)
        fast = self.client.synthesize(sentence, VOICE_ID, SPEAKER, 2.0, LANG)

        self.assertLess(duration(fast), duration(normal) * FASTER)

    def test_catalog_from_real_github_lists_supertonic_voices(self) -> None:
        if not github_reachable():
            self.skipTest(f"{GITHUB_URL} недоступен: каталог голосов не проверить")

        try:
            catalog = self.client.catalog()
        except TtsError as error:
            if BAD_GATEWAY in str(error):
                self.skipTest(f"контейнер не достучался до GitHub: {error}")
            raise

        supertonic = [voice for voice in catalog if SUPERTONIC in voice.id]
        self.assertTrue(supertonic, f"в каталоге нет голоса Supertonic: {catalog}")
        for voice in supertonic:
            with self.subTest(voice=voice.id):
                self.assertIsInstance(voice.installed, bool)
                self.assertGreater(voice.bytes, 0)
