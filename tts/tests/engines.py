"""Движок синтеза для тестов: вместо модели Supertonic — заданные отсчёты."""

import math
from pathlib import Path

from tts_service.engine import Audio

RATE = 22050


def sine(seconds: float, amplitude: float, rate: int = RATE) -> list[float]:
    """Синус 440 Гц: отсчёты от -1 до 1."""
    return [amplitude * math.sin(2 * math.pi * 440 * index / rate) for index in range(int(seconds * rate))]


class FakeModel:
    def __init__(self, engine: "FakeEngine") -> None:
        self._engine = engine

    def generate(self, text: str, speaker: int, lang: str) -> Audio:
        self._engine.requests.append((text, speaker, lang))
        if self._engine.failure is not None:
            raise self._engine.failure
        return Audio(self._engine.samples, self._engine.rate)


class FakeEngine:
    """load считает загрузки (loads — пути папок голосов); модель отдаёт samples или бросает failure."""

    def __init__(self, samples: list[float] | None = None, rate: int = RATE) -> None:
        self.samples = sine(1.0, 0.1) if samples is None else samples
        self.rate = rate
        self.failure: Exception | None = None
        self.load_failure: Exception | None = None
        self.loads: list[Path] = []
        self.requests: list[tuple[str, int, str]] = []

    def load(self, path: Path) -> FakeModel:
        self.loads.append(path)
        if self.load_failure is not None:
            raise self.load_failure
        return FakeModel(self)
