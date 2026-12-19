"""Модель данных плеера."""
from dataclasses import dataclass, field
from pathlib import Path

UNKNOWN_TASK = "unknown"
"""id задачи, когда отправитель предложения не назвал её (POST /sentence, контракт (13))."""


@dataclass(frozen=True)
class SpeechVoice:
    """Голос озвучки из настроек плеера (PlayerSettings): голос TTS сервиса, говорящий, язык и
    скорость — поля запроса POST /synthesize (К5)."""
    voice: str
    speaker: int
    lang: str
    speed: float

    def __str__(self) -> str:
        """Для журнала: supertonic-3/3/ru ×1.7."""
        return f"{self.voice}/{self.speaker}/{self.lang} ×{self.speed:g}"


@dataclass(frozen=True)
class Sentence:
    """Предложение, уже перенесённое в store/.

    task_id — id задачи синтеза из имени файла (Synthesizer; POST /sentence) или UNKNOWN_TASK;
    token — проход синтеза: повторный проход одной задачи получает новый token.
    """
    recv_ns: int
    task_id: str
    session_id: str
    token: str
    index: int
    path: Path


@dataclass(eq=False)
class Message:
    """Сообщение сессии сервера: его номер на сервере, текст и предложения его задач синтеза по
    возрастанию recv_ns.

    Появляется с message.created или страницей сообщений сервера (К7) — без текста и без
    предложений. server и session_id — сессия плеера (SessionKey); number — номер сообщения на
    сервере (уникален в пределах сервера). text — None, пока не скачан (ServerFeed.fetch_text: при
    начале проигрывания, следующему — заранее) или когда убран из кэша по сроку; no_text — сервер
    текста не отдал (нет сообщения или связи): сообщение не звучит, не прослушано, следующее начало
    проигрывания спрашивает текст снова. task_ids — id задач
    синтеза (Synthesizer), поставленных для него: исходной и переозвучек; предложение с одним из
    них — его. sent — последняя задача поставлена; False — текст отложен или произносить нечего,
    ждать предложений нечего. deferred — текст ещё не отдан в синтез: сессия была неактивна или
    звучал свой текст; отдаётся при начале проигрывания, флаг снимается с поставленной задачей.
    voice — голос, которым озвучен (или озвучивается) кэш: сравнивается с голосом настроек при
    начале проигрывания. received_at — время сообщения на сервере (at), по нему строка списка и
    срок кэша. Сравнивается по идентичности: два объекта — два разных сообщения очереди.
    project — папка его сессии.
    heard — сообщение прослушано (MessageQueue.mark_heard): его поздние предложения
    не добавляются.
    speech — предложения текста для синтеза (SentenceSplitter: speech_sentences); None — ещё не
    поделён. Число предложений задачи всего текста разом — len(speech). played_indices —
    индексы предложений, удалённых доигранными при выходе плеера (MessageQueue.release):
    последней задачи — у текста разом, индексы speech — у текста по предложениям; они пришли, и
    конец сообщения по числу их учитывает.
    Деление известно — текст уходит в синтез по одному предложению (Player._feed): pieces —
    какое предложение speech (индекс) какой задачей отдано; в задаче оно одно, и его файл
    приходит с индексом 0. По pieces плеер знает, что уже озвучено, а что нет: вернувшись к
    дорожке, он отдаёт в синтез первое неотданное предложение. Задачи сообщения не из pieces —
    весь текст разом (деления ещё не было). failed — индексы предложений, синтез которых не
    удался (TTS сервис не ответил или ошибся; у текста разом — индексы последней задачи, у
    текста по предложениям — индексы speech): они не звучат, сообщение с ними не прослушано, а
    начало проигрывания озвучивает его заново.
    """
    server: str
    session_id: str
    number: int
    project: str | None = None
    text: str | None = None
    no_text: bool = False
    voice: SpeechVoice | None = None
    task_ids: set[str] = field(default_factory=set)
    sentences: list[Sentence] = field(default_factory=list)
    received_at: float | None = None
    sent: bool = True
    heard: bool = False
    deferred: bool = False
    played_indices: set[int] = field(default_factory=set)
    speech: list[str] | None = None
    pieces: dict[str, int] = field(default_factory=dict)
    failed: set[int] = field(default_factory=set)


@dataclass(frozen=True)
class HookTask:
    """Задача озвучки, пришедшая через API (POST /speak: `claude-tts speak` хука, плагин OpenCode,
    любой клиент; контракт (11)).

    fields — вся задача как есть: из неё берут остальное (голос, метод скорости и т.д.)."""
    id: str
    timestamp: float
    session_id: str
    project: str
    text: str
    persona: str
    speed: float
    fields: dict
