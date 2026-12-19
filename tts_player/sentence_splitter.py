"""Деление текста сообщения на предложения для синтеза (speech_sentences: чистка и деление, как в
TTS сервисе ждут — одно предложение на POST /synthesize); ответ приходит в цикл GLib."""
from typing import Callable

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from tts_player.speech_text import speech_sentences  # noqa: E402

OnSplit = Callable[[list[str]], None]
"""Ответ: предложения текста для синтеза по порядку; нечего произносить — пустой список."""


class SentenceSplitter:
    """split(text, on_split) — запрос, on_split(предложения) — ответ из цикла GLib, по порядку
    запросов: задача хука принимается сразу, а чистка длинного текста (миллисекунды) идёт
    следующим шагом цикла. Владелец — Player: stop в shutdown снимает ждущие ответы."""

    def __init__(self) -> None:
        self._pending: set[int] = set()
        self._stopped = False

    def split(self, text: str, on_split: OnSplit) -> None:
        if self._stopped:
            return
        source_id = 0

        def answer() -> bool:
            self._pending.discard(source_id)
            on_split(speech_sentences(text))
            return GLib.SOURCE_REMOVE

        source_id = GLib.idle_add(answer)
        self._pending.add(source_id)

    def stop(self) -> None:
        """Выход плеера: ждущие запросы без ответа, новые не принимаются."""
        self._stopped = True
        for source_id in self._pending:
            GLib.source_remove(source_id)
        self._pending.clear()
