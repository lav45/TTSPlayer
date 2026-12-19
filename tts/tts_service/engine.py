"""Синтез предложения в WAV: модель голоса Supertonic (sherpa-onnx), скорость (ffmpeg atempo) и громкость.

Модель, скорость и громкость перенесены из claude-code-tts (sherpa_speak.py, audio.py, level.py; уведомление MIT — в
NOTICE): Supertonic говорит со скоростью 1.0, скорость даёт ffmpeg atempo, речь выравнивается до -16 dBFS, как в демоне.
"""

import array
import math
import subprocess
import tempfile
import threading
import wave
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import sherpa_onnx

from tts_service.voices import Voice

# Уровень речи, к которому приводится каждый WAV (DEFAULT_NORMALIZE_DBFS демона), и потолок пика (level.normalize)
TARGET_DBFS = -16.0
PEAK_DBFS = -1.0
# Окно и доля самых громких окон, по которым меряется уровень речи (level.py)
WINDOW_S = 0.05
LOUD_FRACTION = 0.2
# Усиление меньше этого не применяется (level.py)
MIN_GAIN_DB = 0.1
# Отсчёт WAV — 16 бит со знаком
FULL_SCALE = 32768.0
# Предел ffmpeg atempo на одно предложение, с (_apply_pitch_filter демона)
FFMPEG_TIMEOUT = 15
# Потоков onnxruntime на модель Supertonic (sherpa_speak.py)
NUM_THREADS = 4


class SynthesisError(Exception):
    """Синтез не удался: причина одной строкой."""


@dataclass(frozen=True)
class Audio:
    """Отсчёты модели от -1 до 1, моно."""

    samples: Sequence[float]
    sample_rate: int


class Model(Protocol):
    def generate(self, text: str, speaker: int, lang: str) -> Audio: ...


class Engine(Protocol):
    def load(self, path: Path) -> Model:
        """Модель голоса из папки path."""
        ...


class SherpaModel:
    def __init__(self, tts: sherpa_onnx.OfflineTts) -> None:
        self._tts = tts

    def generate(self, text: str, speaker: int, lang: str) -> Audio:
        config = sherpa_onnx.GenerationConfig()
        config.sid = speaker
        # Supertonic на большой скорости смазывает последние слова: скорость даёт atempo
        config.speed = 1.0
        # Supertonic многоязычный: язык — у каждого запроса
        config.extra = {"lang": lang}
        audio = self._tts.generate(text, config)
        return Audio(audio.samples, audio.sample_rate)


class SherpaEngine:
    """Модели Supertonic в sherpa-onnx; файлы модели — как в выпусках tts-models sherpa-onnx (int8)."""

    def load(self, path: Path) -> SherpaModel:
        supertonic = sherpa_onnx.OfflineTtsSupertonicModelConfig(
            duration_predictor=str(path / "duration_predictor.int8.onnx"),
            text_encoder=str(path / "text_encoder.int8.onnx"),
            vector_estimator=str(path / "vector_estimator.int8.onnx"),
            vocoder=str(path / "vocoder.int8.onnx"),
            tts_json=str(path / "tts.json"),
            unicode_indexer=str(path / "unicode_indexer.bin"),
            voice_style=str(path / "voice.bin"),
        )
        model = sherpa_onnx.OfflineTtsModelConfig(supertonic=supertonic, num_threads=NUM_THREADS)
        return SherpaModel(sherpa_onnx.OfflineTts(sherpa_onnx.OfflineTtsConfig(model=model)))


class Synthesizer:
    """Синтез голосами папки: модель голоса грузится при первом запросе к нему и остаётся в памяти; модели
    грузятся и синтезируют по очереди."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._models: dict[str, Model] = {}
        self._lock = threading.Lock()

    def synthesize(self, voice: Voice, text: str, speaker: int, speed: float, lang: str) -> bytes:
        """WAV предложения text: 16 бит, моно, скорость speed, речь на TARGET_DBFS. Сбой — SynthesisError."""
        audio = self._generate(voice, text, speaker, lang)
        if not audio.samples:
            raise SynthesisError(f"голос {voice.id}: модель не дала звука")
        with tempfile.TemporaryDirectory(prefix="synthesize-") as folder:
            path = Path(folder) / "speech.wav"
            write_wav(path, audio)
            if speed != 1.0:
                path = change_tempo(path, speed)
            normalize(path, TARGET_DBFS, PEAK_DBFS)
            return path.read_bytes()

    def unload(self, voice_id: str) -> None:
        """Выгружает модель голоса voice_id из памяти; не загружена — ничего."""
        with self._lock:
            self._models.pop(voice_id, None)

    def _generate(self, voice: Voice, text: str, speaker: int, lang: str) -> Audio:
        with self._lock:
            try:
                model = self._models.get(voice.id)
                if model is None:
                    model = self._models[voice.id] = self._engine.load(voice.path)
                return model.generate(text, speaker, lang)
            except Exception as error:
                raise SynthesisError(f"голос {voice.id}: {error}") from error


def write_wav(path: Path, audio: Audio) -> None:
    peak = FULL_SCALE - 1
    samples = array.array("h", (round(max(-1.0, min(1.0, sample)) * peak) for sample in audio.samples))
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(audio.sample_rate)
        writer.writeframes(samples.tobytes())


def change_tempo(path: Path, speed: float) -> Path:
    """WAV path со скоростью speed (ffmpeg atempo) — новым файлом рядом."""
    output = path.with_name("tempo.wav")
    command = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(path), "-af", f"atempo={speed}", str(output)]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SynthesisError(f"ffmpeg atempo: {error}") from error
    if result.returncode != 0:
        raise SynthesisError(f"ffmpeg atempo: {result.stderr.strip() or f'выход {result.returncode}'}")
    with wave.open(str(output), "rb") as reader:
        if reader.getnframes() == 0:
            # из очень короткого звука atempo не выдаёт ни одного отсчёта и выходит с кодом 0
            raise SynthesisError(f"ffmpeg atempo={speed}: на выходе нет звука")
    return output


def dbfs(linear: float) -> float:
    return 20.0 * math.log10(linear) if linear > 0 else -120.0


def measure(samples: array.array, rate: int) -> tuple[float, float]:
    """(пик, уровень речи) моно-отсчётов в dBFS. Уровень речи — средний RMS самой громкой пятой части окон по 50 мс:
    паузы между предложениями его не тянут вниз, а один щелчок — вверх."""
    peak = max(abs(sample) for sample in samples) / FULL_SCALE
    window = max(1, int(rate * WINDOW_S))
    levels = []
    for start in range(0, len(samples) - window + 1, window):
        chunk = samples[start:start + window]
        levels.append(math.sqrt(sum(sample * sample for sample in chunk) / window) / FULL_SCALE)
    if len(levels) < 5:
        speech = math.sqrt(sum(sample * sample for sample in samples) / len(samples)) / FULL_SCALE
    else:
        levels.sort()
        loud = levels[int(len(levels) * (1 - LOUD_FRACTION)):]
        speech = sum(loud) / len(loud)
    return dbfs(peak), dbfs(speech)


def apply_gain(samples: array.array, gain_db: float) -> array.array:
    """Отсчёты, умноженные на gain_db, с ограничением шкалы; через таблицу на 65536 значений."""
    gain = 10 ** (gain_db / 20.0)
    table = [0] * 65536
    for index in range(65536):
        value = index - 65536 if index >= 32768 else index
        table[index] = max(-32768, min(32767, round(value * gain)))
    return array.array("h", map(table.__getitem__, map((0xFFFF).__and__, samples)))


def normalize(path: Path, target_dbfs: float, peak_dbfs: float) -> None:
    """Уровень речи 16-битного моно-WAV path — к target_dbfs, но пик не выше peak_dbfs; файл переписывается."""
    with wave.open(str(path), "rb") as reader:
        params = reader.getparams()
        samples = array.array("h")
        samples.frombytes(reader.readframes(params.nframes))
    peak, speech = measure(samples, params.framerate)
    gain = min(target_dbfs - speech, peak_dbfs - peak)
    if abs(gain) < MIN_GAIN_DB:
        return
    with wave.open(str(path), "wb") as writer:
        writer.setparams(params)
        writer.writeframes(apply_gain(samples, gain).tobytes())
