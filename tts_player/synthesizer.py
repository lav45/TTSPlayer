"""Синтез сообщений через TTS сервис (К5): предложения задачи — по одному POST /synthesize в фоновом
потоке, WAV — в store/ (SentenceStore), готовое предложение и сбой — в главный цикл GLib."""
import logging
import queue
import secrets
import threading
from typing import Callable

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from tts_player.model import Sentence, SpeechVoice  # noqa: E402
from tts_player.sentence_store import SentenceStore  # noqa: E402
from tts_player.tts_client import TtsClient, TtsError, Voice  # noqa: E402

log = logging.getLogger("tts_player.synthesizer")


def pick_voice(voices: list[Voice], chosen: SpeechVoice) -> SpeechVoice:
    """Голос, которым звучать: выбранный, если он есть в voices; нет — первый доступный.
    Говорящий и язык выбранного остаются, если они есть у голоса, иначе — первые его. Голосов
    нет — TtsError."""
    if not voices:
        raise TtsError("в TTS сервисе нет ни одного голоса")
    voice = next((v for v in voices if v.id == chosen.voice), voices[0])
    speaker = chosen.speaker if 0 <= chosen.speaker < voice.speakers else 0
    lang = chosen.lang if chosen.lang in voice.langs or not voice.langs else voice.langs[0]
    return SpeechVoice(voice.id, speaker, lang, chosen.speed)


class Synthesizer:
    """Задачи синтеза сообщений: put(sentences, voice, session_id) ставит задачу и сразу отдаёт
    её id; фоновый поток синтезирует задачи строго по одной в порядке постановки (порядок, на
    который опирается TaskOrder очередей), предложения задачи — по порядку. Готовое предложение
    ложится в store/ под именем tts_queue_<сессия>_<id>_s<номер>.wav и приходит в on_sentence,
    сбой предложения (сервис не ответил, ошибся, файл не записан) — в on_failed(id задачи,
    номер, причина); остальные предложения задачи синтезируются дальше. Колбэки зовутся в
    главном цикле GLib; после stop — нет.

    speak — синтез одного текста здесь же, в потоке вызывающего (свой текст): голос настроек,
    нет его в сервисе — первый доступный (pick_voice)."""

    def __init__(self, client: TtsClient, store: SentenceStore,
                 new_id: Callable[[], str] = lambda: secrets.token_hex(8)) -> None:
        self.on_sentence: Callable[[Sentence], None] = lambda sentence: None
        self.on_failed: Callable[[str, int, str], None] = lambda task_id, index, reason: None
        self._client = client
        self._store = store
        self._new_id = new_id
        self._tasks: queue.SimpleQueue = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._stopped = threading.Event()

    def put(self, sentences: list[str], voice: SpeechVoice, session_id: str) -> str:
        task_id = self._new_id()
        self._tasks.put((task_id, sentences, voice, session_id))
        if self._thread is None:
            self._thread = threading.Thread(target=self._work, name="synthesizer", daemon=True)
            self._thread.start()
        return task_id

    def speak(self, text: str, voice: SpeechVoice) -> bytes:
        """WAV текста голосом voice (pick_voice); сбой — TtsError."""
        chosen = pick_voice(self._client.voices(), voice)
        return self._client.synthesize(text, chosen.voice, chosen.speaker, chosen.speed,
                                       chosen.lang)

    def stop(self) -> None:
        """Выход плеера: поставленное не синтезируется, колбэков больше нет. Идущий запрос
        поток не ждёт: он ничей (daemon) и кончится с процессом."""
        self._stopped.set()
        self._tasks.put(None)

    def _work(self) -> None:
        while not self._stopped.is_set():
            task = self._tasks.get()
            if task is None:
                return
            task_id, sentences, voice, session_id = task
            for index, text in enumerate(sentences):
                if self._stopped.is_set():
                    return
                self._synthesize(task_id, index, text, voice, session_id)

    def _synthesize(self, task_id: str, index: int, text: str, voice: SpeechVoice,
                    session_id: str) -> None:
        name = f"tts_queue_{session_id}_{task_id}_s{index}.wav"
        try:
            sentence = self._store.put(self.speak(text, voice), task_id, name)
        except (TtsError, OSError, ValueError) as error:
            log.warning("предложение %d задачи %s не синтезировано: %s", index, task_id, error)
            self._on_main(self.on_failed, task_id, index, str(error))
            return
        self._on_main(self.on_sentence, sentence)

    def _on_main(self, callback: Callable, *args) -> None:
        def call() -> bool:
            if not self._stopped.is_set():
                callback(*args)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(call)
