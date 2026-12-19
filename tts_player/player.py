"""Плеер-контроллер: курсор по очереди, команды кнопок, снимок состояния для окна."""
import logging
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Literal

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from tts_player.api_server import ApiServer  # noqa: E402
from tts_player.dictation_gate import DictationGate  # noqa: E402
from tts_player.model import UNKNOWN_TASK, HookTask, Message, Sentence, SpeechVoice  # noqa: E402
from tts_player.mpris_pause import MprisPause  # noqa: E402
from tts_player.output_idle import OutputIdle  # noqa: E402
from tts_player.playback import Playback  # noqa: E402
from tts_player.player_settings import Prefs  # noqa: E402
from tts_player.queue import MessageQueue, QueueSnapshot, TaskOrder  # noqa: E402
from tts_player.saved_messages import SavedMessages  # noqa: E402
from tts_player.sentence_splitter import SentenceSplitter  # noqa: E402
from tts_player.sentence_store import SentenceStore  # noqa: E402
from tts_player.sessions import Session, Sessions  # noqa: E402
from tts_player.speech_text import speech_sentences  # noqa: E402
from tts_player.synthesizer import Synthesizer  # noqa: E402

log = logging.getLogger("tts_player.player")

Status = Literal["playing", "paused", "stopped", "idle"]


@dataclass(frozen=True)
class PlayerState:
    """Снимок для окна. Сообщения и курсор — очереди активной сессии (нет активной —
    сообщений нет). idle — ничего не играет: current доигран либо ещё не начат
    (пока звучит свой текст), или None — фокуса нет (сообщений нет, папка только открыта)."""
    status: Status
    current: Message | None
    position_s: float  # внутри текущего сообщения
    length_s: float  # queue.length(current), 0 без текущего
    messages: list[Message]
    output_down: bool
    lengths: list[float]  # queue.length(m) для каждого из messages, в том же порядке
    sessions: list[Session]  # порядок списка (Sessions.sessions)
    active: str | None  # активная сессия; None — не выбрана
    autoplay: bool = True  # кнопка автовоспроизведения ⏩: последний apply_prefs
    error: str = ""  # последний сбой синтеза; "" — нет или следующее предложение уже готово


class Player:
    """Курсор (текущее сообщение + позиция) поверх очереди; команды кнопок из спеки.

    Играется файл queue.locate(current, позиция); доигравший файл сменяется следующим
    предложением сообщения. Сообщение кончилось и завершено (queue.is_complete) —
    прослушано, дальше следующее по порядку; за последним — idle, и первое предложение нового
    сообщения начинает само это сообщение, а не более ранние непрослушанные (накопленные в
    закрытой папке, отложенные): автопереход идёт только вперёд; не завершено — статус
    playing без звука, пока не придёт предложение. На паузе и после stop автоперехода нет.
    play/pause без текущего начинает последнее сообщение очереди.

    Длина истории — по фокусу (_focused): у очереди активной сессии фокус — пока
    текущее звучит, стоит на паузе или выбрано и не запущено (stopped), а в idle — пока есть
    отданный в синтез в этом запуске ответ, до которого дойдёт автопереход (новее текущего,
    ещё не завершён); у закрытых папок фокуса нет. Без фокуса очередь режется до tail
    (MessageQueue.trim): старшие — прослушанные, непрослушанные, отложенные — удаляются с
    файлами; текущее места в tail не занимает и остаётся. С фокусом сообщения новее курсора
    копятся, позади курсора любые — прослушанные и нет — ограничены tail
    (MessageQueue.trim_behind), начатые где угодно — тоже (MessageQueue.start). Режет одно
    место — _trim_history из _changed (новое сообщение, конец последнего, открытие и закрытие
    папки, смена tail, смена текущего) и из start() после восстановления messages.json.
    Открытая (активная) сессия играет подряд: следующая дорожка и новые ответы начинаются
    сами (контракт (6)). Плеер сам не начинает (_starts_by_itself) только пока звучит свой
    текст (hold) или открыт его экран: тогда конец сообщения — stopped на следующем по
    порядку, новое сообщение в тишине только попадает в список, а задача хука откладывается
    (deferred), как у закрытой папки.
    Кнопка ⏩ (prefs.autoplay) решает, какая папка открывается сама: нажата — новая сессия
    (если открытой нет) и сессия, где вводят текст; отжата — ни та ни другая, папку открывает
    только клик, а открытая играет подряд так же.
    Кнопка ⏹ (stop) снимает курсор: звук стоп, текущего нет, idle, как после конца
    последнего; сам начнётся ответ новее снятого, а снятое — нет, пока
    не начата или не выбрана дорожка (_stopped, _after_stopped).

    Ошибка файла — пропуск. Отказ вывода звука — тот же файл с той же позиции через
    RETRY_SECONDS, строка error — одна на отказ, а не на каждый повтор. Отказ кончается,
    когда звук пошёл (Playback.on_started); повтор, упавший до звука, — тот же отказ.

    Сессии (Sessions, вход «сессии»): у каждой сессии из списка своя MessageQueue — свой
    хвост, — все над одним TaskOrder: Synthesizer синтезирует задачи всех сессий по одной.
    Курсор ходит по очереди активной сессии (_queue); нет активной — по пустой очереди.
    Предложение (13) идёт в очередь, которой принадлежит его задача (MessageQueue.owns);
    чужое предложение удаляет играемая очередь.

    Сообщение заводит задача хука (контракт (11)) своей сессии: сессия активна и свой текст не
    звучит — текст сразу уходит в синтез (Synthesizer, TTS сервис К5), иначе сообщение отложено
    (deferred) — только текст; сессии нет в списке — задача удалена. Предложения текста для
    синтеза (Message.speech, по их числу конец сообщения — MessageQueue.is_complete) делит
    SentenceSplitter один раз на сообщение; ответ асинхронный (_on_split), и пришедший после
    конца полученного завершает ожидающее сообщение. Сообщение с текстом — в конец своей
    очереди, ещё без звука; предложения приходят по id задачи синтеза (take_sentence). Начало
    проигрывания (_start: play/pause, автопереход) отложенного сообщения отдаёт его текст в
    синтез голосом настроек (apply_prefs); сообщения, которое синтез уже не озвучивает, —
    сверяет его голос с голосом настроек: другой голос, говорящий, язык или скорость, или синтез
    его предложения сорвался (Message.failed) — кэш удаляется и текст уходит в синтез заново
    (переозвучка). В обоих случаях сообщение играет по мере прихода предложений, как растущее.
    Сообщение без звука (не отложенное) переозвучивает только команда пользователя; автозапуск
    его пропускает (прослушано).
    Текст по предложениям (_feed): когда деление текста известно, в синтез уходит по одному
    предложению на задачу, и у каждого сообщения — запись, какое предложение какой задачей
    отдано (Message.pieces). Текущему, пока оно играет или стоит на паузе, — следующее
    неотданное, как только синтез озвучил предыдущее: в работе не больше одного его
    предложения, первое звучит, пока синтезируется второе. Новому ответу открытой сессии, пока
    плеер ведёт сам, — только первое предложение; следующему за текущим отложенному — тоже.
    Остальное ждёт, пока сообщение не станет текущим. Ушёл с дорожки — её предложения больше не
    отдаются, синтез договаривает одно; вернулся — с первого неотданного. Деления ещё нет (play
    раньше ответа SentenceSplitter) или нет делителя — текст уходит в синтез разом.
    Сбой синтеза (TTS сервис не ответил или ошибся, _on_synthesis_failed) — предложение не
    звучит и считается готовым (Message.failed), в снимке для окна — строка error до следующего
    готового предложения; дозвучавшее со сбоем сообщение не прослушано.

    Пауза других плееров (pause, контракт (9')): плеер начал звучать (_speaking стал True) —
    pause.pause_playing, и звук ждёт ответа: кто-то встал на паузу — первый звук через
    gap_ms тишины, никто — сразу. Пауза пользователя — ⏸ сообщения (_user_paused) или своего
    текста (keep_others) — пауза для всего: для других плеер звучит, после ▶ новой паузы и
    тишины нет. Замолчал (stop, конец, idle), и пауза кого-то держит, — pause.resume через
    те же gap_ms тишины; речь снова до них — таймер снят, новой паузы нет, звук сразу
    (если тишина до речи уже прошла). Ожидание предложения растущего сообщения — тоже playing:
    другие стоят. Удержание (hold, контракт (10)) — звучит свой текст: плеер на паузе, а для
    других звучит (_speaking); ушедший в hold из playing паузу не повторяет, а тишины до речи у
    своего текста нет: его звук идёт своим Playback, ворота держат только звук этого плеера.
    Закрытые ворота диктовки — тоже «звучит» для других, в любом статусе (idle, ⏸, stopped):
    диктовка ставит их на паузу, как начало речи, а продолжают они, когда плеер замолчал
    совсем — ворота открылись, озвучки нет, и ещё gap_ms. Тишины до речи у диктовки нет
    (звука плеера нет); озвучка, начатая за воротами или продолжившаяся после них, — та же
    речь: новой паузы нет, звук с открытием ворот, другие ждут её конца.
    Замолчал до ответа pause_playing — продолжение решает ответ. Решает одно место — _follow_status из _changed,
    после которого видна каждая смена статуса.
    Флажок pause_others (apply_prefs, контракт (6)): снят — речь других не трогает, звук сразу
    (без pause_playing и без тишины). Снят, пока другие стоят, — они продолжают сразу
    (pause.resume без тишины), таймер продолжения и тишина до речи сняты; снят, пока
    ответ pause_playing не пришёл, — по ответу они продолжают сразу, без тишины. Поставлен —
    пауза со следующего начала речи, идущей речи не касается. То же значение ничего не меняет.
    Новое gap_ms действует с ближайшего таймера, идущий не трогается.
    Ворота звука: _start_file только запоминает файл и позицию (_due), Playback.play зовёт
    _follow_status, когда ответа не ждут и тишина до речи не идёт. Поэтому команды в эту тишину
    (⏸, клик и ▶, перемотка) меняют, что заиграет, а не когда: отсчёт не перезапускается,
    другие уже стоят; окно видит playing на позиции курсора.
    Ворота диктовки (dictation, DictationGate): закрыты, пока идёт диктовка (Claude Code или
    whisper-dictate), — _follow_status звука не пускает, а для других плееров плеер звучит
    (_speaking): закрылись — другие на паузу, если ещё не стоят (флажок pause_others снят — не
    трогаются). Закрылись при playing — пауза пользователя, как ⏸, на начале прерванного
    предложения (_file_base: файл — одно предложение): открытие её не снимает, продолжает ▶,
    другие стоят, как на любой паузе. Открылись — _changed, запомненное (▶ или новый звук за
    воротами) звучит; нечего — другие продолжают через gap_ms. Новый звук (новое сообщение,
    ▶, клик) за закрытыми воротами ждёт открытия. После shutdown смена ворот ничего не делает.
    """
    RETRY_SECONDS = 2

    def __init__(self, runtime_dir: Path, audio_sink: str | None,
                 pause: MprisPause | None = None, *,
                 synthesizer: Synthesizer,
                 sessions: Sessions,
                 splitter: SentenceSplitter | None = None,
                 output: OutputIdle | None = None,
                 dictation: DictationGate | None = None) -> None:
        """pause None — других плееров не трогать; плеер её владелец (останавливает в shutdown);
        synthesizer — синтез сообщений через TTS сервис, плеер его владелец (останавливает в
        shutdown), голос — из настроек (apply_prefs); sessions — список сессий, уже
        загруженный: его сессиям очереди заводятся здесь, а сообщения прошлого запуска
        раскладывает по ним start(). Вход плеера — HTTP API (ApiServer, слушает с первого
        listen()): задачи, предложения и запросы сессий; splitter — деление текста на
        предложения, плеер его владелец (останавливает в shutdown); None — деления нет, текст
        уходит в синтез разом, конец сообщения по запасным признакам;
        output — простой вывода, общий со своим текстом (Playback), None — без тишины
        пробуждения; dictation — ворота диктовки, общие со своим текстом, None — без них;
        владелец — процесс, плеер только подписывается."""
        self.on_change: Callable[[PlayerState], None] = lambda state: None
        defaults = Prefs()
        self._tail = defaults.tail
        # тишина перед первым словом, если кто-то встал на паузу, и тишина плеера, после
        # которой другие продолжают (apply_prefs)
        self._gap_ms = defaults.gap_ms
        self._voice = defaults.speech_voice
        self._task_order = TaskOrder()  # общий порядок задач синтеза для очередей сессий
        self._sessions = sessions
        # по session_id, сессии из Sessions; нет активной — курсор ходит по пустой
        self._queues = {session.id: self._new_queue() for session in sessions.sessions}
        self._no_session = self._new_queue()
        self._playback = Playback(audio_sink, output)
        self._playback.on_finished = self._on_finished
        self._playback.on_error = self._on_error
        self._playback.on_started = self._on_started
        self._store = SentenceStore(runtime_dir)
        self._saved = SavedMessages(Path(runtime_dir) / "tts-player" / "messages.json",
                                    self._store.store)
        self._synthesizer = synthesizer
        synthesizer.on_sentence = self.take_sentence
        synthesizer.on_failed = self._on_synthesis_failed
        self._splitter = splitter
        self._api = ApiServer(self, self._store)
        self._status: Status = "idle"
        self._error = ""  # последний сбой синтеза (PlayerState.error)
        self._current: Message | None = None
        self._stopped: Message | None = None  # снят кнопкой ⏹: сам не начинается (stop)
        # Позиция, с которой запущен _file (без файла — курсор); _file_base — начало
        # _file в сообщении. _sentence — предложение _file или последнее доигравшее.
        self._position = 0.0
        self._file: Path | None = None
        self._file_base = 0.0
        self._sentence: Sentence | None = None
        self._output_down = False
        self._retry_id = 0
        self._held = False  # звучит свой текст: сам ничего не начинаю (hold/release)
        self._text_open = False  # открыт экран своего текста: сам ничего не начинаю
        self._due = False  # _file запомнен, Playback.play ещё не звали (ворота звука)
        self._pause = pause
        self._spoke = False  # _speaking() на прошлом _follow_status
        # пауза пользователя держит других на паузе: своя — пока статус paused, своего текста —
        # пока он на паузе (keep_others) и сам плеер не начал звучать
        self._user_paused = False
        self._text_paused = False
        self._pausing = False  # pause_playing вызван, ответа ещё нет
        self._forget_others = False  # диктовка: по ответу pause_playing забыть стоящих (forget)
        self._gap_id = 0  # таймер тишины до речи (_gap_ms): идёт — звук ждёт
        self._resume_id = 0  # таймер тишины после речи (_gap_ms) до pause.resume
        self._pause_others = defaults.pause_others  # флажок паузы других (apply_prefs)
        # кнопка ⏩: отжата — новые сессии и ввод текста в сессии её не открывают (apply_prefs)
        self._autoplay = defaults.autoplay
        # Отданные в синтез в этом запуске (_send) и ещё живые в очередях: только они, пока
        # синтезируются, дают фокус в idle (_focused); восстановленные из messages.json — нет
        self._sent_in_run: set[Message] = set()
        self._dictation = dictation
        self._shut = False  # после shutdown смена ворот диктовки ничего не делает
        if dictation is not None:
            dictation.subscribe(self._on_dictation)

    def apply_prefs(self, prefs: Prefs) -> None:
        """Настройки плеера: хвост очереди каждой сессии, флажок
        паузы других плееров, тишина до и после речи, голос озвучки (новые задачи синтеза и
        переозвучка при начале проигрывания); играющее не трогается. Флажок снят —
        другие продолжают сразу, звук без тишины (_follow_status); поставлен — пауза со
        следующего начала речи. Новая тишина — с ближайшего таймера. Очереди без
        фокуса режутся до нового tail сразу, с фокусом — хвост начатых постепенно
        (MessageQueue.start). Звук отсюда не начинается: путь только к обрезке и окну
        (_changed)."""
        self._tail = prefs.tail
        self._autoplay = prefs.autoplay
        self._pause_others = prefs.pause_others
        self._gap_ms = prefs.gap_ms
        self._voice = prefs.speech_voice
        for queue in [*self._queues.values(), self._no_session]:
            queue.tail = prefs.tail
        self._changed()

    def listen(self, host: str, port: int) -> None:
        """HTTP API плеера (ApiServer) на host:port; тот же адрес — ничего не меняется. Не
        удалось — SettingsError."""
        self._api.listen(host, port)

    @property
    def api_address(self) -> tuple[str, int] | None:
        """Адрес, который слушает API (порт — настоящий), или None."""
        return self._api.address

    def sessions_view(self) -> dict:
        """GET /sessions: активная сессия и список в порядке окна."""
        return {"active": self._sessions.active,
                "sessions": [{"id": s.id, "project": s.project} for s in self._sessions.sessions]}

    @property
    def voice(self) -> SpeechVoice:
        """Голос озвучки из настроек (последний apply_prefs): им же синтезируется свой текст."""
        return self._voice

    def hold(self) -> None:
        """Свой текст начал звучать: playing → paused с запомненной позицией; пока держит,
        плеер сам не начинает ни следующее, ни новое сообщение. Команды пользователя
        работают как обычно."""
        self._held = True
        self._user_paused = False
        if self._status == "playing":
            self._position = self._now()
            self._halt()
            self._status = "paused"
        self._changed()

    def release(self) -> None:
        """Свой текст замолчал: удержание снято, статус не меняется."""
        self._held = False
        self._changed()

    def keep_others(self, paused: bool) -> None:
        """Свой текст на паузе (paused) — другие плееры остаются на паузе, как при паузе
        сообщения: пользователь ставит на паузу всё. Снимается, когда текст ушёл с паузы или
        начал звучать сам плеер."""
        self._text_paused = paused
        self._changed()

    def open_text(self) -> None:
        """Переход на экран своего текста — как в другую сессию: playing → paused с
        запомненной позицией; пока экран открыт, плеер сам не начинает ни следующее, ни новое
        сообщение, даже когда свой текст молчит. Активная сессия и курсор остаются, другим
        плеерам плеер на паузе не звучит (в отличие от hold)."""
        self._text_open = True
        self._user_paused = False
        if self._status == "playing":
            self._position = self._now()
            self._halt()
            self._status = "paused"
        self._changed()

    def close_text(self) -> None:
        """Возврат к списку сессий: активна та же сессия на той же позиции, статус не
        меняется; плеер снова ведёт сам."""
        self._text_open = False
        self._changed()

    def start(self) -> None:
        """Сообщения прошлого запуска (messages.json) восстанавливаются до приёма через API,
        каждое — в очередь своей сессии; сообщения сессий не из списка не восстанавливаются.
        Поздние предложения восстановленных задач — их, а не чужие; файлы store/, на которые
        сообщения не ссылаются, удаляет SentenceStore. Сам плеер ничего не начинает: открытая папка
        ждёт (idle, текущего нет), восстановленные очереди без фокуса режутся до tail; новые ответы
        играют как обычно. Деление текста на предложения в messages.json не хранится —
        восстановленным оно запрашивается заново (та же функция — то же деление)."""
        self._restore(self._saved.load())
        self._trim_history()
        for queue in self._queues.values():
            for message in queue.messages:
                if message.speech is None:
                    self._split(message)
        self._store.start(self._store_files())
        self._changed()

    def _new_queue(self) -> MessageQueue:
        return MessageQueue(self._tail, self._task_order)

    def _restore(self, snapshot: QueueSnapshot) -> None:
        """Снимок прошлого запуска — по очередям сессий из списка; сообщения прочих сессий
        забываются (их файлы удалит SentenceStore: на них никто не ссылается)."""
        for session_id, queue in self._queues.items():
            messages = [m for m in snapshot.messages if m.session_id == session_id]
            started = [m for m in snapshot.started if m.session_id == session_id]
            queue.restore(QueueSnapshot(messages, started, snapshot.task_order,
                                        snapshot.delivered))
        for session_id in {m.session_id for m in snapshot.messages} - self._queues.keys():
            log.info("сообщения сессии %s не восстановлены: её нет в списке", session_id)

    @property
    def _queue(self) -> MessageQueue:
        """Очередь, по которой ходит курсор: активной сессии; нет активной — пустая."""
        return self._queues.get(self._sessions.active, self._no_session)

    def _store_files(self) -> frozenset[Path]:
        """Файлы store/, которые держат сообщения очередей сессий: их предложения."""
        messages = [m for queue in self._queues.values() for m in queue.messages]
        return frozenset(s.path for m in messages for s in m.sentences)

    def add_session(self, session_id: str, cwd: str) -> None:
        """Запрос `session add` (новая сессия, `/clear`, `/resume` сессии не из списка): у неё
        пустая очередь. Активной она становится сама, только если нажата кнопка ⏩ и активной
        нет (текущего нет, idle); при отжатой ⏩ — закрытая папка, её ответы отложены, пока
        пользователь её не откроет. Иначе звучащая не прерывается — активной сессию делает ввод текста в ней
        (`session select` из хука UserPromptSubmit) или клик по папке. Строку журнала (её читает
        e2e) пишет только настоящая смена."""
        if not self._sessions.add(session_id, cwd):
            return
        self._queues[session_id] = self._new_queue()
        if self._autoplay and self._sessions.active is None:
            self._activate(session_id)
        # после активации: по строке журнала e2e читает sessions.json уже с новой активной
        log.info("session add %s", session_id)
        self._changed()

    def remove_session(self, session_id: str) -> None:
        """Запрос `session remove` (хук `SessionEnd`) и «Удалить» в подтверждении ссылки «[ удалить ]» в строке сессии: файлы и тексты
        сессии удалены, её поздние предложения — чужие, задачи хука — не из списка. Была
        активной — звук стоп, активной нет, пока пользователь не выберет сессию: текущего нет,
        статус idle. Строка журнала — только при настоящей смене."""
        if self._end_session(session_id) is not None:
            log.info("session remove %s", session_id)
            self._changed()

    def clear_session(self, session_id: str, cwd: str) -> None:
        """Запрос `session clear` (`/clear` в Claude Code): сессия кончилась как при remove;
        новая, что придёт следом, станет активной сама (add_session), поэтому cwd не нужен.
        Нет в списке — ничего. Строка журнала — только при настоящей смене."""
        if self._end_session(session_id) is not None:
            log.info("session clear %s", session_id)
            self._changed()

    def _end_session(self, session_id: str) -> bool | None:
        """Общая часть remove и clear: сессия и её очередь убраны, была активной — звук стоп,
        курсор сброшен. None — сессии нет в списке, было ли активной — иначе."""
        was_active = session_id == self._sessions.active
        if not self._sessions.remove(session_id):
            return None
        if was_active:
            self._halt()
            self._reset_cursor()
        self._queues.pop(session_id).clear()
        return was_active

    def select_session(self, session_id: str) -> None:
        """Клик по закрытой папке и запрос `session select` (ввод текста в сессии, хук
        UserPromptSubmit): активная или не из списка — ничего. Иначе звук стоп, она
        активна, фокуса нет (текущего нет, idle): играть начнёт ▶, клик по строке или её новое
        сообщение."""
        if session_id == self._sessions.active or not self._sessions.has(session_id):
            return
        self._activate(session_id)
        log.info("session select %s", session_id)
        self._changed()

    def move_session(self, session_id: str, index: int) -> None:
        """Перетаскивание папки в окне: сессия встаёт на место index списка. Звук, активная
        сессия и очереди не меняются; порядок — в sessions.json, переживает перезапуск плеера."""
        if self._sessions.move(session_id, index):
            log.info("session move %s %d", session_id, index)
            self._changed()

    def select_typed_session(self, session_id: str) -> None:
        """Запрос `session select` (ввод текста в сессии, хук UserPromptSubmit): при нажатой
        кнопке ⏩ — как клик по папке (select_session); при отжатой — ничего, сессию открывает
        только клик."""
        if self._autoplay:
            self.select_session(session_id)

    def _activate(self, session_id: str) -> None:
        """Сессия из списка становится активной: звук стоп, фокуса нет (текущего нет, idle)."""
        self._halt()
        self._sessions.select(session_id)
        self._reset_cursor()

    def close_session(self) -> None:
        """Клик по открытой папке: звук стоп, активной нет, пока пользователь не выберет
        сессию; её сообщения и файлы остаются. Без активной — ничего."""
        session_id = self._sessions.active
        if not self._sessions.deselect():
            return
        log.info("session close %s", session_id)
        self._halt()
        self._reset_cursor()
        self._changed()

    def take_task(self, task: HookTask) -> None:
        """Задача пришла через API (POST /speak: речь хука `claude-tts speak`, плагин OpenCode,
        любой клиент; сессию клиент добавляет раньше — POST /session add или cwd задачи). Сессии
        нет в списке — задача удалена (строка «dropped»). Иначе (строка «chars» — её читает e2e)
        сообщение с её текстом — в конец очереди сессии, ещё без звука; сессия активна и
        плеер ведёт сам (признак _leads_itself: свой текст не звучит и его экран закрыт) — с
        делением текста в синтез уйдёт первое предложение (_feed), а без делителя текст уходит
        в синтез разом; иначе сообщение отложено (строка «deferred») до play/pause. Деление
        текста запрашивается и у отложенного: текст не меняется и при переозвучке. Голос и
        скорость задачи хука не используются: голос — из настроек плеера."""
        session_id = task.session_id
        if not self._sessions.has(session_id):
            log.info("task %s %s dropped: not in list", task.id, session_id)
            return
        log.info("task %s %s %d chars", task.id, session_id, len(task.text))
        message = Message(session_id, project=task.project, text=task.text,
                          received_at=task.timestamp)
        queue = self._queues[session_id]
        queue.append(message)
        if session_id == self._sessions.active and self._leads_itself():
            if self._splitter is not None:
                message.sent = False  # первое предложение — с делением текста (_feed)
            else:
                self._send(queue, message, f"задача хука {task.id}")
        else:
            message.sent = False
            message.deferred = True
            log.info("task %s %s deferred", task.id, session_id)
        self._split(message)
        self._changed()

    def _send(self, queue: MessageQueue, message: Message, origin: str) -> None:
        """Весь текст message очереди queue — в синтез одной задачей голосом настроек;
        отложенное перестаёт им быть. Деления ещё нет — текст делится здесь той же функцией.
        Произносить нечего — задачи нет, ждать нечего (sent False), строка в журнал с origin."""
        message.deferred = False
        message.voice = self._voice
        sentences = (message.speech if message.speech is not None
                     else speech_sentences(message.text or ""))
        if not sentences:
            message.sent = False
            log.info("%s %s: произносить нечего", origin, message.session_id)
            return
        task_id = self._synthesizer.put(sentences, self._voice, message.session_id)
        log.info("whole %s %d %s", message.session_id, len(sentences), task_id)
        message.sent = True
        queue.link(message, task_id)
        self._sent_in_run.add(message)

    def _split(self, message: Message) -> None:
        """Запрос деления текста message на предложения; ответ — в _on_split. Без делителя или
        текста — ничего: деление остаётся неизвестным."""
        if self._splitter is None or message.text is None:
            return
        self._splitter.split(message.text, lambda speech: self._on_split(message, speech))

    def _on_split(self, message: Message, speech: list[str]) -> None:
        """Предложения текста пришли: дальше текст — по предложениям (_feed), если разом он в
        синтез не отдавался. Текст разом, отданный прошлым запуском и не договорённый им (по
        делению это теперь видно), — не отдан (MessageQueue.forget_lost). Текущее, доигранное
        до конца полученного и ждущее предложения, могло этим завершиться: тогда — конец
        сообщения."""
        message.speech = speech
        if message not in self._sent_in_run:
            for queue in self._queues.values():
                if message in queue.messages:
                    queue.forget_lost(message)
        if message is self._current:
            self._end_if_waiting()
        self._changed()

    def _on_synthesis_failed(self, task_id: str, index: int, reason: str) -> None:
        """Synthesizer: предложение index задачи task_id не синтезировано. Предложение не
        звучит и считается готовым (Message.failed: индекс текста у задачи предложения, индекс
        задачи у последней задачи всего текста), сообщение с ним не прослушано; строка error —
        в снимок для окна. Задача ничья (сообщение ушло из очереди, переозвучено) — только
        строка error."""
        self._error = reason
        for queue in self._queues.values():
            message = queue.message_of(task_id)
            if message is None:
                continue
            if task_id in message.pieces:
                message.failed.add(message.pieces[task_id])
            elif task_id == queue.task_of(message):
                message.failed.add(index)
            if message is self._current:
                self._end_if_waiting()
        self._changed()

    def shutdown(self) -> None:
        """Выход процесса: другие плееры продолжают сразу, без тишины; деление текста и синтез
        остановлены; сообщения — в messages.json для следующего запуска (файлы
        непрослушанных остаются в store/, прослушанных — удаляются), вместе с id их задач."""
        self._shut = True
        self._api.stop()  # первым: новые запросы плеер уже не меняют
        if self._gap_id:
            GLib.source_remove(self._gap_id)
            self._gap_id = 0
        if self._resume_id:
            self._cancel_resume()
        if self._pause is not None:
            self._pause.resume()
            self._pause.stop()
        if self._splitter is not None:
            self._splitter.stop()
        self._synthesizer.stop()
        position = self._now()
        self._halt()
        self._saved.save(self._release(position))

    def _release(self, position: float) -> QueueSnapshot:
        """Снимки очередей всех сессий одним снимком (сообщение помнит свою сессию); текущее
        с позицией — только у играемой. Порядок задач общий: delivered у снимков один."""
        messages, started, task_order, delivered = [], [], {}, 0
        for queue in self._queues.values():
            current = self._current if queue is self._queue else None
            snapshot = queue.release(current, position)
            messages += snapshot.messages
            started += snapshot.started
            task_order.update(snapshot.task_order)
            delivered = max(delivered, snapshot.delivered)
        return QueueSnapshot(messages, started, task_order, delivered)

    def state(self) -> PlayerState:
        current = self._current
        length = 0.0 if current is None else self._queue.length(current)
        messages = self._queue.messages
        lengths = [self._queue.length(m) for m in messages]
        sessions = self._sessions.sessions
        return PlayerState(self._status, current, self._now(), length,
                           messages, self._output_down, lengths,
                           sessions, self._sessions.active, self._autoplay, self._error)

    def toggle_play_pause(self) -> None:
        """Кнопка play/pause: playing — пауза с запомненной позицией; paused — с неё дальше;
        stopped и idle — текущее с курсора (курсор в конце — с начала), но доигранное
        текущее (прослушано, курсор в конце) уступает следующему по порядку, пришедшему
        после конца, — оно с начала; без текущего — последнее сообщение очереди с начала
        (отложенное озвучивается), очередь пуста — ничего."""
        if self._status == "playing":
            self._position = self._now()
            self._halt()
            self._status = "paused"
            self._user_paused = True
        elif self._status == "paused":
            self._status = "playing"
            self._play_at(self._position)
        elif self._current is not None:
            following = self._following_finished()
            if following is None:
                self._resume()
            else:
                self._begin(following, requested=True)
        else:
            messages = self._queue.messages
            if messages:
                self._begin(messages[-1], requested=True)
        self._changed()

    def _following_finished(self) -> Message | None:
        """Следующее по порядку за доигранным текущим (прослушано, курсор в конце); иначе None."""
        current = self._current
        if not current.heard or self._position < self._queue.length(current):
            return None
        return self._queue.following(current)

    def _resume(self) -> None:
        """Текущее с курсора после stop или конца; курсор в конце — с начала. Текущее,
        ставшее им без звука (конец сообщения, пока звучал свой текст), входит в хвост здесь."""
        position = self._position
        if position >= self._queue.length(self._current):
            position = 0.0
        self._start(self._current, position, requested=True)

    def play_message(self, message: Message) -> None:
        """Клик по строке списка — выбранное сразу играет, без play/pause. Другое сообщение —
        с начала, как по play/pause (requested: переозвучка и отложенное); покинутое прослушано,
        только если начато и завершено (как в _leave). Текущее: играет — ничего не меняется;
        пауза — дальше с места; stopped и idle — с курсора (курсор в конце — с начала).
        Клик по вытесненному из очереди сообщению ничего не меняет."""
        if not any(message is queued for queued in self._queue.messages):
            return
        current = self._current
        if message is current:
            if self._status == "playing":
                return
            if self._status == "paused":
                self._status = "playing"
                self._play_at(self._position)
            else:
                self._resume()
            self._changed()
            return
        if current is not None:
            self._leave(current)
        self._output_down = False  # повтор снят _leave: отказ вывода больше не показывается
        self._begin(message, requested=True)
        self._changed()

    def stop(self) -> None:
        """Кнопка ⏹: звук стоп, текущего нет, idle — то же состояние, что после конца
        последнего сообщения: сам начнётся ответ новее
        снятого (_after_stopped), очередь без фокуса режется до tail. Снятое прослушано по
        правилу клика на другую строку (_leave); само оно не начинается, пока не начата или
        не выбрана дорожка. Без текущего — ничего."""
        current = self._current
        if current is None:
            return
        self._leave(current)
        self._reset_cursor()
        self._stopped = current
        self._changed()

    def seek(self, position_s: float) -> None:
        """Позиция в текущем сообщении, в пределах [0, length]; статус не меняется."""
        current = self._current
        if current is not None:
            position = min(max(position_s, 0.0), self._queue.length(current))
            if self._status == "playing":
                self._halt()
                self._play_at(position)
            else:
                self._position = position
        self._changed()

    def _reset_cursor(self) -> None:
        """Текущего нет, статус idle (после _halt): очередь очищена или сессии больше нет."""
        self._current = None
        self._stopped = None
        self._sentence = None
        self._position = 0.0
        self._status = "idle"
        self._output_down = False

    def take_sentence(self, sentence: Sentence) -> None:
        """Предложение синтезировано (Synthesizer; или пришло через API, POST /sentence) и уже
        лежит в store/; строки error больше нет: синтез снова идёт. Предложение — в очередь,
        которой принадлежит его задача; ничья — играемой, она удаляет его как чужое. Предложение другой сессии не играет, но может завершить
        ожидающее текущее: порядок задач общий. Предложение без id задачи (обёртка не нашла
        current_message в playback.json демона claude-tts) относится к задаче своего прохода синтеза, если
        у какого-то сообщения уже есть предложение с той же меткой прохода."""
        self._error = ""
        sentence = self._claim_unknown(sentence)
        queue = next((q for q in self._queues.values() if q.owns(sentence.task_id)), self._queue)
        current = self._current
        playing_it = current is not None and sentence.task_id in current.task_ids
        queue.add(sentence, sounded=self._sentence if playing_it else None)
        if queue is not self._queue:
            self._end_if_waiting()
        elif self._status == "idle" and self._starts_by_itself():
            message = self._queue.message_of(sentence.task_id)
            if (message is not None and not message.heard and not message.deferred
                    and self._after_stopped(message)):
                self._begin(message, requested=False)
        elif self._waiting():
            following = self._next_sentence()
            if following is not None:
                self._play_sentence(following)
            else:
                self._message_end()
        self._changed()

    def _after_stopped(self, message: Message) -> bool:
        """Сообщение новее снятого кнопкой ⏹ (или снятого нет, или его уже нет в очереди):
        автопереход в idle идёт только вперёд от остановленного."""
        messages = self._queue.messages
        stopped = self._stopped
        if not any(stopped is m for m in messages):
            return True
        return messages.index(message) > messages.index(stopped)

    def _claim_unknown(self, sentence: Sentence) -> Sentence:
        if sentence.task_id != UNKNOWN_TASK:
            return sentence
        task_id = next((t for q in self._queues.values()
                        if (t := q.task_of_pass(sentence.session_id, sentence.token))), None)
        if task_id is None:
            return sentence
        log.info("предложение без id задачи отнесено к задаче %s по проходу %s: %s", task_id,
                 sentence.token, sentence.path.name)
        return replace(sentence, task_id=task_id)

    def _on_started(self, path: Path) -> None:
        if self._output_down:
            self._output_down = False
            self._changed()

    def _on_finished(self, path: Path) -> None:
        self._output_down = False
        self._after_file()
        self._changed()

    def _on_error(self, path: Path, text: str, output_failed: bool) -> None:
        if not output_failed:
            self._output_down = False
            log.info("error %s: %s", path.name, text)
            self._after_file()
            self._changed()
            return
        if not self._output_down:
            log.info("error %s: %s", path.name, text)
        self._output_down = True
        self._retry_id = GLib.timeout_add_seconds(self.RETRY_SECONDS, self._retry)
        self._changed()

    def _retry(self) -> bool:
        self._retry_id = 0
        # Повтор ставится только из on_error играющего файла; всё, что сбрасывает _file,
        # проходит через _halt и снимает повтор.
        assert self._file is not None, "повтор без играющего файла"
        self._playback.play(self._file, start_s=self._position - self._file_base)
        return GLib.SOURCE_REMOVE

    def _after_file(self) -> None:
        """Файл доиграл или пропущен: следующее предложение или конец сообщения."""
        self._file = None
        following = None if self._sentence is None else self._sentence_after(self._sentence)
        if following is not None:
            self._play_sentence(following)
            return
        self._position = self._queue.length(self._current)
        self._message_end()

    def _message_end(self) -> None:
        current = self._current
        if not self._queue.is_complete(current):
            return  # ждём предложение: статус playing, звук молчит
        log.info("ended %s %s", current.session_id, self._queue.task_of(current))
        self._mark_heard(current)
        if not self._starts_by_itself():
            self._stop_after(current)
            return
        upcoming = self._queue.following(current)
        if upcoming is None:
            self._end_last(current)
            return
        self._begin(upcoming, requested=False)

    def _end_last(self, message: Message) -> None:
        """Доиграно последнее сообщение очереди — как кнопка ⏹ (stop): текущего нет, idle,
        полоса на нуле; само снятое не начинается, новее него — по обычным правилам."""
        self._reset_cursor()
        self._stopped = message

    def _starts_by_itself(self) -> bool:
        """Плеер сам начинает следующее и новое: свой текст не звучит (нет удержания) и его
        экран закрыт. Решает конец сообщения и первое предложение в idle;
        задачу хука решает тот же признак напрямую (_leads_itself)."""
        return self._leads_itself()

    def _leads_itself(self) -> bool:
        """Плеер ведёт сам, новое отдаётся в синтез сразу: свой текст не звучит (нет удержания)
        и экран своего текста закрыт. Единственное место
        этого условия: по нему _starts_by_itself решает переходы, а take_task — отправку
        или отсрочку задачи."""
        return not self._held and not self._text_open

    def _stop_after(self, message: Message) -> None:
        """Конец сообщения, когда плеер сам не начинает (звучит свой текст или открыт его
        экран): stopped; текущим становится следующее по порядку с позиции 0,
        нет его — как кнопка ⏹ (_end_last)."""
        following = self._queue.following(message)
        if following is None:
            self._end_last(message)
            return
        self._status = "stopped"
        self._current = following
        self._sentence = None
        self._position = 0.0

    def _leave(self, message: Message) -> None:
        """Сообщение покинуто по клику на другую строку: звук стоп; прослушанным считается только
        начатое и завершённое — у растущего ещё придут предложения, а текущее, ставшее им
        без звука (конец сообщения, пока звучал свой текст), не звучало."""
        self._halt()
        if self._queue.is_started(message) and self._queue.is_complete(message):
            self._mark_heard(message)

    def _mark_heard(self, message: Message) -> None:
        """Завершённое сообщение дослушано (конец или уход с него): прослушано, если синтез ни
        одного его предложения не сорвался; со сбоем — нет, его начало озвучит заново."""
        if message.failed:
            log.info("не прослушано %s: синтез предложений %s сорвался", message.session_id,
                     sorted(message.failed))
            return
        self._queue.mark_heard(message)

    def _begin(self, message: Message, requested: bool) -> None:
        self._start(message, 0.0, requested)

    def _start(self, message: Message, position: float, requested: bool) -> None:
        """Начало проигрывания — одно место для play/pause и автоперехода:
        сообщение входит в хвост; отложенное или с устаревшим кэшем — озвучка с начала.
        requested — команда пользователя (play/pause); только она переозвучивает
        сообщение без звука, автозапуск его пропускает (_play_at: прослушано, дальше
        следующее), кроме отложенного: его текст в синтез ещё не отдавался."""
        self._queue.start(message)
        self._current = message
        self._stopped = None
        self._status = "playing"
        if self._voice_if_due(message, requested):
            position = 0.0
        self._play_at(position)

    def _voice_if_due(self, message: Message, requested: bool) -> bool:
        """Сообщение, которое синтез уже не озвучивает (is_complete), с голосом, отличным от
        голоса настроек, со сбоем синтеза (failed) или без звука (отложенное — всегда, прочее —
        только requested): файлы удалены, текст — в синтез голосом настроек. True — озвучка
        начата (и когда произносить нечего: старого звука уже нет). Текст по предложениям —
        _revoice_pieces."""
        if self._queue.by_sentence(message):
            return self._revoice_pieces(message, requested)
        if not self._queue.is_complete(message):
            return False
        silent = not message.sentences
        if silent and not requested and not message.deferred:
            return False
        if not silent and message.voice == self._voice and not message.failed:
            return False
        if message.deferred:
            log.info("voice deferred %s: %s", message.session_id, self._voice)
            origin = "отложенное сообщение"
        else:
            log.info("revoice %s %s: %s -> %s", message.session_id,
                     self._queue.task_of(message), message.voice, self._voice)
            origin = "переозвучка"
        self._queue.forget_audio(message)
        self._send(self._queue, message, origin)
        return True

    def _revoice_pieces(self, message: Message, requested: bool) -> bool:
        """Начало сообщения с текстом по предложениям: оно больше не отложено, дальше его
        предложения отдаёт _feed. Отданное другим голосом или со сбоем синтеза — кэш удалён,
        текст отдаётся заново с первого предложения (True); озвученное без звука (синтез ничего
        не прислал) — так же, но только по команде пользователя: автозапуск его пропускает."""
        message.deferred = False
        if not message.pieces:
            return False
        stale = message.voice != self._voice or bool(message.failed)
        silent = requested and not message.sentences and self._queue.is_complete(message)
        if not stale and not silent:
            return False
        log.info("revoice %s %s: %s -> %s", message.session_id,
                 self._queue.task_of(message), message.voice, self._voice)
        self._queue.forget_audio(message)
        return True

    def _feed(self) -> None:
        """Предложения текста — в синтез по одному (текст по предложениям,
        MessageQueue.by_sentence) очереди активной сессии: текущему, пока оно играет или на
        паузе, — следующее неотданное; новому ответу (не отложен, ничего не отдавалось) —
        первое; следующему за текущим отложенному, пока плеер ведёт сам, — первое (оно остаётся
        отложенным). Одно в работе на сообщение (MessageQueue.in_flight): ушёл с сообщения —
        его следующие предложения ждут, пока оно снова не станет текущим."""
        queue = self._queue
        current = self._current
        listening = (current is not None and self._status in ("playing", "paused")
                     and current in queue.messages)
        if listening and not current.deferred and queue.by_sentence(current):
            self._feed_next(queue, current)
        for message in queue.messages:
            if not message.deferred and not message.heard and self._unfed(queue, message):
                self._feed_next(queue, message)
        if listening and self._leads_itself():
            upcoming = queue.following(current)
            if upcoming is not None and upcoming.deferred and self._unfed(queue, upcoming):
                self._feed_next(queue, upcoming)

    @staticmethod
    def _unfed(queue: MessageQueue, message: Message) -> bool:
        """Текст по предложениям, и в синтез ещё не отдавалось ни одно."""
        return queue.by_sentence(message) and not message.pieces and not message.failed

    def _feed_next(self, queue: MessageQueue, message: Message) -> None:
        """Следующее неотданное предложение message — задачей синтеза голосом настроек, если
        в работе нет другого его предложения."""
        if queue.in_flight(message):
            return
        index = queue.next_piece(message)
        if index is None:
            return
        message.voice = self._voice
        task_id = self._synthesizer.put([message.speech[index]], self._voice,
                                        message.session_id)
        message.sent = True
        queue.link_piece(message, task_id, index)
        self._sent_in_run.add(message)
        log.info("piece %s %d/%d %s", message.session_id, index + 1, len(message.speech),
                 task_id)

    def _play_at(self, position: float) -> None:
        current = self._current
        if not current.sentences:
            # звука ещё нет: ждём предложение, как у растущего; не ждём — конец сообщения
            self._file = None
            self._sentence = None
            self._position = 0.0
            self._message_end()
            return
        path, offset = self._queue.locate(current, position)
        self._sentence = next(s for s in current.sentences if s.path == path)
        self._start_file(path, position - offset, position)

    def _play_sentence(self, sentence: Sentence) -> None:
        self._sentence = sentence
        base = self._queue.offset_of(self._current, sentence)
        self._start_file(sentence.path, base, base)

    def _start_file(self, path: Path, base: float, position: float) -> None:
        """Файл и позиция запомнены; звук пускает _follow_status (ворота звука)."""
        self._file = path
        self._file_base = base
        self._position = position
        self._due = True

    def _sound(self) -> None:
        self._due = False
        log.info("playing %s", self._file.name)
        self._playback.play(self._file, start_s=self._position - self._file_base)

    def _halt(self) -> None:
        self._due = False
        self._playback.stop()
        if self._retry_id:
            GLib.source_remove(self._retry_id)
            self._retry_id = 0
        self._file = None

    def _end_if_waiting(self) -> None:
        """Текущее ждёт предложение, а следующего нет: признак завершённости мог смениться без
        его предложения (предложение другой задачи, число предложений) — конец, если
        завершено."""
        if self._waiting() and self._next_sentence() is None:
            self._message_end()

    def _waiting(self) -> bool:
        """Сообщение доиграно до конца полученного и не завершено: ждём предложение."""
        return self._status == "playing" and self._file is None

    def _next_sentence(self) -> Sentence | None:
        """Что играть ожидающему сообщению: следующее за доигравшим, а если ещё ничего не
        играло (сообщение без звука при начале) — первое."""
        if self._sentence is None:
            return next(iter(self._current.sentences), None)
        return self._sentence_after(self._sentence)

    def _sentence_after(self, sentence: Sentence) -> Sentence | None:
        sentences = self._current.sentences
        index = sentences.index(sentence) + 1
        return sentences[index] if index < len(sentences) else None

    def _now(self) -> float:
        """Позиция в текущем сообщении: начало играющего файла плюс позиция в нём."""
        if self._file is None:
            return self._position
        at = self._playback.position()
        return self._position if at is None else self._file_base + at

    def _follow_status(self) -> None:
        """Пауза других по статусу и ворота звука: начал звучать — снять таймер продолжения
        или поставить других на паузу; замолчал — продолжение через _gap_ms тишины.
        Запомненный файл звучит, когда ответа паузы не ждут, тишина до речи не идёт и ворота
        диктовки открыты. Флажок pause_others снят — сначала другие отпущены (_release_others)."""
        if not self._pause_others:
            self._release_others()
        if self._status != "paused":
            self._user_paused = False
        if self._status == "playing":
            self._text_paused = False
        speaking = self._speaking()
        if speaking != self._spoke:
            self._spoke = speaking
            if speaking:
                self._speech_started()
            else:
                self._resume_later()
        if self._due and not self._pausing and not self._gap_id and not self._dictating():
            self._sound()

    def _dictating(self) -> bool:
        """Ворота диктовки закрыты: звука сейчас нельзя."""
        return self._dictation is not None and self._dictation.closed()

    def _on_dictation(self) -> None:
        """Ворота диктовки сменились. Закрылись при playing (звучит, ждёт тишины до речи, повтора
        вывода или следующего предложения) — пауза пользователя, как ⏸, на начале прерванного
        предложения: открытие ворот её не снимает, продолжает ▶. Закрылись в любом статусе —
        играющие другие на паузу (_pause_playing_others); открылись — запомненное (новый звук,
        начатый за воротами) пускает _follow_status."""
        if self._shut:
            return
        if self._dictating() and self._status == "playing":
            position = self._file_base if self._file is not None else self._now()
            self._halt()
            self._position = position
            self._status = "paused"
            self._user_paused = True
        self._changed()
        if self._dictating():
            self._pause_playing_others()

    def _pause_playing_others(self) -> None:
        """Диктовка началась: на паузу и тех, кто играет сейчас, хотя плеер уже звучал для
        других (пауза сообщения или своего текста, удержание, таймер продолжения) — музыку могли
        включить руками. Уже стоящих MprisPause не трогает; ответа ждут — не повторять.
        По ответу (этому или уже ожидаемому) все стоящие забыты (forget): музыка и видео
        остаются на паузе, пока пользователь не включит их сам."""
        if self._pause is not None and self._pause_others:
            self._forget_others = True
            if not self._pausing:
                self._pausing = True
                self._pause.pause_playing(self._on_others_paused)

    def _speaking(self) -> bool:
        """Для других плееров плеер звучит: играет сам, держит паузу ради своего текста,
        закрыты ворота диктовки (пользователь диктует и ещё их тишину после) или пользователь
        поставил озвучку на паузу — сообщение или свой текст: пауза — для всего, музыка не
        возвращается, пока озвучку не остановят или она не доиграет."""
        return (self._status == "playing" or self._held or self._dictating()
                or self._user_paused or self._text_paused)

    def _speech_started(self) -> None:
        """Таймер продолжения идёт — другие ещё стоят: снять его. Ответа ждут — паузу не
        повторять. Иначе — pause_playing, звук ждёт ответа; флажок снят — другие не трогаются."""
        if self._resume_id:
            self._cancel_resume()
        elif self._pause is not None and self._pause_others and not self._pausing:
            self._pausing = True
            self._pause.pause_playing(self._on_others_paused)

    def _on_others_paused(self, paused: bool) -> None:
        """Ответ pause_playing. Статус playing и кто-то встал — _gap_ms тишины, и за закрытыми
        воротами диктовки тоже (сообщение начато за воротами до ответа): звук пойдёт, когда
        кончатся и тишина, и ворота. Не playing (удержание; idle, ⏸, stopped во время диктовки) —
        звука этого плеера нет, тишину выдерживать некому. Прежняя тишина ещё идёт (пауза
        пользователя и снова ▶, пока другой плеер уже не держится) — звук по ней, второго
        отсчёта нет. Замолчал, пока ждал ответа, — продолжение через _gap_ms тишины. Флажок снят, пока ждали, — тишины нет, другие отпускает
        _follow_status из _changed. Диктовка просила забыть стоящих — забыты (forget), продолжать
        некого."""
        self._pausing = False
        if self._forget_others:
            self._forget_others = False
            if self._pause_others:
                self._pause.forget()
        if not self._speaking():
            self._resume_later()
        elif paused and self._pause_others and self._status == "playing" and not self._gap_id:
            self._gap_id = GLib.timeout_add(self._gap_ms, self._gap_over)
        self._changed()

    def _gap_over(self) -> bool:
        self._gap_id = 0
        self._changed()
        return GLib.SOURCE_REMOVE

    def _resume_later(self) -> None:
        """Таймер продолжения, если пауза кого-то держит; ответа ждут — решит ответ; флажок
        снят — другие уже отпущены (_release_others)."""
        if (self._pause is None or not self._pause_others or self._pausing
                or not self._pause.holding):
            return
        self._resume_id = GLib.timeout_add(self._gap_ms, self._resume_others)

    def _resume_others(self) -> bool:
        self._resume_id = 0
        self._pause.resume()
        return GLib.SOURCE_REMOVE

    def _release_others(self) -> None:
        """Флажок pause_others снят: тишина до речи и таймер продолжения сняты, пауза других
        отпущена сразу. Ответа pause_playing ждут — отпустит _follow_status после ответа
        (к ответу состав pause.holding окончательный). Повторный вызов ничего не делает."""
        if self._gap_id:
            GLib.source_remove(self._gap_id)
            self._gap_id = 0
        if self._resume_id:
            self._cancel_resume()
        if self._pause is not None and not self._pausing and self._pause.holding:
            self._pause.resume()

    def _cancel_resume(self) -> None:
        GLib.source_remove(self._resume_id)
        self._resume_id = 0

    def _focused(self, queue: MessageQueue) -> bool:
        """Фокус очереди — только у играемой (активной сессии); у закрытых папок его нет
        никогда. У играемой фокус: текущее есть
        и статус playing, paused или stopped; либо в idle есть ответ, до которого дойдёт
        автопереход, — новее текущего (без текущего — любой), отданный в синтез в этом запуске
        и ещё синтезируемый (не отложен, не прослушан, в синтезе его предложение): его первое предложение начнёт его само, и пачка ответов быстрее синтеза не
        теряет ранние. Восстановленное из messages.json фокуса не даёт, даже растущее: иначе
        сообщение, чей конец прошёл без плеера и уже не будет замечен, держало бы очередь
        необрезанной."""
        if queue is not self._queue:
            return False
        if self._current is not None and self._status != "idle":
            return True
        ahead = queue.messages
        if self._current is not None:
            ahead = ahead[ahead.index(self._current) + 1:]
        return any(m in self._sent_in_run and not m.deferred and not m.heard
                   and queue.in_flight(m) for m in ahead)

    def _trim_history(self) -> None:
        """Очереди без фокуса — до tail, самые старые первыми; текущее места в tail не
        занимает и не удаляется. С фокусом — до tail позади текущего, новее него копится.
        Ушедшие из очередей забываются в _sent_in_run."""
        for queue in self._queues.values():
            if not self._focused(queue):
                queue.trim(keep=self._current)
            elif self._current in queue.messages:
                queue.trim_behind(self._current)
        live = {m for queue in self._queues.values() for m in queue.messages}
        self._sent_in_run &= live

    def _changed(self) -> None:
        """Каждая смена статуса доходит сюда: сначала длина очередей по фокусу, предложения
        в синтез, пауза других и ворота звука по статусу, затем окно."""
        self._trim_history()
        self._feed()
        self._follow_status()
        try:
            self.on_change(self.state())
        except Exception:
            log.exception("on_change: ошибка обработчика окна")
