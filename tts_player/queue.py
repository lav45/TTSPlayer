"""Очередь сообщений: порядок номеров сервера, связь с задачами синтеза, навигация, длина, хвост
начатых и обрезка до tail; сроки кэша текста и озвучки (expired)."""
import bisect
import itertools
import logging
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from tts_player.model import Message, Sentence

log = logging.getLogger("tts_player.queue")

DAY_SECONDS = 86400


def expired(messages: Iterable[Message], keep: int, days: int, now: float) -> list[Message]:
    """Сообщения вне кэша: сверх keep самых новых (по received_at, затем номеру; без времени —
    старше всех) или старше days дней от now. Порядок — как в messages."""
    def newest_first(message: Message) -> tuple:
        return message.received_at is not None, message.received_at or 0.0, message.number

    ordered = sorted(messages, key=newest_first, reverse=True)
    oldest = now - days * DAY_SECONDS
    beyond = {id(m) for i, m in enumerate(ordered)
              if i >= keep or (m.received_at is not None and m.received_at < oldest)}
    return [m for m in messages if id(m) in beyond]


@dataclass
class QueueSnapshot:
    """Очередь между запусками плеера (MessageQueue.release → messages.json → restore).

    started — начатые (хвост) из messages, от старых к новым; task_order — порядок
    постановки задач синтеза для id задач этих сообщений; delivered — наибольший порядок
    задачи, от которой пришло предложение: по ним restore восстанавливает завершённость."""
    messages: list[Message]
    started: list[Message]
    task_order: dict[str, int]
    delivered: int


class TaskOrder:
    """Порядок постановки задач синтеза для всех сессий и наибольший доставленный.

    Synthesizer синтезирует задачи всех сессий строго по одной в порядке постановки, поэтому
    порядок один на все очереди сессий (MessageQueue): предложение поздней задачи одной
    сессии завершает более раннее сообщение другой. Помнит задачи за всё время, в том
    числе забытых сообщений."""

    def __init__(self) -> None:
        self._sequence = itertools.count(1)
        self._order: dict[str, int] = {}
        self._delivered = 0  # наибольший порядок задачи, от которой пришло предложение

    def link(self, task_id: str) -> None:
        """Задача поставлена в синтез: ей следующий номер."""
        self._order[task_id] = next(self._sequence)

    def order(self, task_id: str) -> int:
        return self._order[task_id]

    def deliver(self, task_id: str) -> None:
        """От задачи пришло предложение."""
        self._delivered = max(self._delivered, self._order[task_id])

    def delivered_after(self, task_id: str) -> bool:
        """Доставлена задача, поставленная позже task_id."""
        return self._delivered > self._order[task_id]

    def snapshot(self, task_ids: Iterable[str]) -> tuple[dict[str, int], int]:
        """(порядок указанных задач, наибольший доставленный) — для QueueSnapshot."""
        return {task_id: self._order[task_id] for task_id in task_ids}, self._delivered

    def restore(self, task_order: dict[str, int], delivered: int) -> None:
        """Принимает порядок прошлого запуска; новые задачи — после всех известных и
        доставленных (clear забывает задачи, но не delivered): иначе новое сообщение
        считалось бы завершённым с первого предложения."""
        self._order.update(task_order)
        self._delivered = max(self._delivered, delivered)
        last = max([*self._order.values(), self._delivered])
        self._sequence = itertools.count(last + 1)


class MessageQueue:
    """Сообщения сессии в порядке номеров сервера; хвост из tail начатых сообщений.

    Очередь не знает, что играет: текущее сообщение и позицию держит Player. Очередь
    связывает предложения с сообщениями по id задач синтеза (link), отвечает на вопросы о
    порядке (following), длине и завершённости сообщения, отображает
    позицию в файл (locate) и владеет файлами своих сообщений: удаляет их при вытеснении из
    хвоста, обрезке (trim), в forget_audio() и clear(); на выходе плеера отдаёт их вместе с
    сообщениями снимком (release), на старте принимает снимок прошлого запуска (restore).

    following/is_complete принимают только живые сообщения — из messages;
    сообщение, вытесненное, обрезанное или забытое после clear()/release(), им не передаётся.

    tail задаёт снаружи Player (настройки плеера) и может меняться на ходу: start()
    подгоняет хвост начатых к нему постепенно (см. start), trim() режет всю очередь сразу,
    trim_behind() — всё позади текущего сразу; кого из них звать, решает Player (фокус).
    paged — сколько сообщений пользователь подгрузил листанием назад (Player.older): столько мест
    сверх tail у trim и trim_behind, чтобы подгруженная страница не срезалась сразу.
    """

    def __init__(self, tail: int, order: TaskOrder) -> None:
        self.tail = tail
        self.paged = 0
        self._order = order  # общий с очередями других сессий
        self._forget()

    def _forget(self) -> None:
        self._messages: list[Message] = []
        self._started: list[Message] = []
        self._durations: dict[Path, float] = {}

    @property
    def messages(self) -> list[Message]:
        """Сообщения в порядке прихода (копия списка)."""
        return list(self._messages)

    def insert(self, message: Message) -> None:
        """Сообщение сервера — на место по номеру (новое — в конец, страница назад — перед ними);
        предложений у него ещё нет."""
        numbers = [m.number for m in self._messages]
        self._messages.insert(bisect.bisect_right(numbers, message.number), message)

    def has_number(self, number: int) -> bool:
        return any(m.number == number for m in self._messages)

    def link(self, message: Message, task_id: str) -> None:
        """Задача синтеза task_id поставлена для message: её предложения — его."""
        message.task_ids.add(task_id)
        self._order.link(task_id)

    def link_piece(self, message: Message, task_id: str, index: int) -> None:
        """Задача синтеза task_id отдаёт одно предложение index текста message (speech)."""
        message.pieces[task_id] = index
        self.link(message, task_id)

    @staticmethod
    def by_sentence(message: Message) -> bool:
        """Текст сообщения идёт в синтез по одному предложению: деление известно (speech), а задач
        всего текста разом у него нет."""
        return message.speech is not None and message.task_ids <= message.pieces.keys()

    def next_piece(self, message: Message) -> int | None:
        """Первое предложение текста, которое в синтез ещё не отдавалось (и не сорвалось); None —
        отдано всё."""
        done, flying = self._pieces(message)
        return next((i for i in range(len(message.speech)) if i not in done | flying), None)

    def in_flight(self, message: Message) -> bool:
        """Синтез ещё озвучивает что-то, отданное для сообщения: предложение текста по одному —
        его файла нет, сбоя нет и синтез не ушёл дальше; текст разом — сообщение не завершено."""
        if self.by_sentence(message):
            return bool(self._pieces(message)[1])
        return message.sent and not self.is_complete(message)

    def _pieces(self, message: Message) -> tuple[set[int], set[int]]:
        """(готовые, в работе) предложения текста по одному. Готово — файл пришёл, доигран и
        удалён при выходе (played_indices), синтез не удался (failed) или синтез взял задачу
        позже, а файла нет (предложение потеряно — не повторяется). В работе — остальные
        отданные."""
        arrived = {s.task_id for s in message.sentences}
        done = message.played_indices | message.failed
        flying = set()
        for task_id, index in message.pieces.items():
            if task_id in arrived or self._order.delivered_after(task_id):
                done = done | {index}
            else:
                flying.add(index)
        return done, flying - done

    def task_of(self, message: Message) -> str | None:
        """Последняя задача синтеза сообщения; None, если ни одна не поставлена."""
        return max(message.task_ids, key=self._order.order, default=None)

    def owns(self, task_id: str) -> bool:
        """Задача — одного из живых сообщений очереди."""
        return self.message_of(task_id) is not None

    def add(self, sentence: Sentence, sounded: Sentence | None = None) -> None:
        """Добавляет предложение в сообщение его задачи. Задача чужая (нет сообщения:
        unknown, прошлый запуск, вытесненное или очищенное) — файл удалён, WARNING; сообщение
        прослушано — файл удалён, кроме предложения текста, отданного по одному (pieces):
        его поздние предложения — его.

        Дубль индекса той же задачи (новый проход синтеза начат с оборванного
        предложения) — остаётся предложение позднего прохода (больший recv_ns), файл другого
        удалён; но уже звучавшее (sounded — играющее предложение сообщения, и всё до него)
        не заменяется: удаляется пришедшее."""
        message = self.message_of(sentence.task_id)
        if message is None:
            log.warning("чужое предложение %s (задача %s), удаляю", sentence.path.name,
                        sentence.task_id)
            self._unlink(sentence)
            return
        if message.heard and sentence.task_id not in message.pieces:
            log.info("предложение прослушанного сообщения %s не играется: %s",
                     sentence.task_id, sentence.path)
            self._unlink(sentence)
            return
        self._order.deliver(sentence.task_id)
        if not self._replace_duplicate(message, sentence, sounded):
            return
        received = [s.recv_ns for s in message.sentences]
        message.sentences.insert(bisect.bisect_right(received, sentence.recv_ns), sentence)

    def _replace_duplicate(self, message: Message, sentence: Sentence,
                           sounded: Sentence | None) -> bool:
        """Дубль индекса sentence в message: True — sentence добавлять (дубля нет или он убран),
        False — sentence удалено."""
        duplicate = next((s for s in message.sentences
                          if s.task_id == sentence.task_id and s.index == sentence.index), None)
        if duplicate is None:
            return True
        played = (message.sentences[:message.sentences.index(sounded) + 1]
                 if sounded in message.sentences else [])
        if duplicate in played or sentence.recv_ns < duplicate.recv_ns:
            log.info("дубль предложения %d задачи %s, оставлено %s", sentence.index,
                     sentence.task_id, duplicate.path.name)
            self._unlink(sentence)
            return False
        log.info("дубль предложения %d задачи %s, оставлено %s", sentence.index,
                 sentence.task_id, sentence.path.name)
        message.sentences.remove(duplicate)
        self._unlink(duplicate)
        return True

    def forget_audio(self, message: Message) -> None:
        """Кэш сообщения устарел: файлы предложений удалены, сообщение — как только пришедшее
        (без предложений, отметки «прослушано» и доигранных индексов; число предложений
        остаётся — текст тот же), сбоев синтеза нет. Задачи предложений по одному сообщению больше
        не принадлежат: их поздние предложения — чужие, и отдавать текст можно заново с первого."""
        for sentence in message.sentences:
            self._unlink(sentence)
        message.sentences = []
        message.heard = False
        message.played_indices = set()
        message.task_ids -= message.pieces.keys()
        message.pieces = {}
        message.failed = set()

    def uncache_audio(self, message: Message) -> None:
        """Озвучка вышла из кэша по сроку или количеству (forget_audio): сообщение снова отложено
        — начало проигрывания озвучит его, автопереход не пропустит как «без звука»."""
        self.forget_audio(message)
        message.sent = False
        message.deferred = True

    @staticmethod
    def forget_text(message: Message) -> None:
        """Текст вышел из кэша: текста и деления нет, озвучка (если есть) играет; понадобится
        текст — Player скачает его снова."""
        message.text = None
        message.speech = None

    def following(self, message: Message) -> Message | None:
        index = self._messages.index(message) + 1
        return self._messages[index] if index < len(self._messages) else None

    def start(self, message: Message) -> None:
        """Сообщение начато: входит в хвост; лишние начатые удаляются, самые старые первыми.

        Хвост больше tail (tail уменьшили) сокращается постепенно: за один start начатых
        становится не больше чем на одно меньше, чем было до него. Пока хвост не больше
        tail, новое начатое вытесняет самое старое только сверх tail.
        """
        if message not in self._messages:
            log.debug("сообщение %s/%s уже не в очереди, не начинается",
                      message.session_id, self.task_of(message))
            return
        if message in self._started:
            return
        limit = max(self.tail, len(self._started) - 1)
        self._started.append(message)
        while len(self._started) > limit:
            self._drop(self._started[0])

    def trim(self, keep: Message | None = None) -> None:
        """Оставляет tail последних сообщений: старшие — любые, начатые и нет, прослушанные и
        отложенные — удаляются с файлами, как при вытеснении из хвоста. keep (текущее) места
        в tail не занимает: старше них — остаётся сверх tail."""
        older = self._messages[:max(len(self._messages) - self.tail - self.paged, 0)]
        for message in older:
            if message is not keep:
                self._drop(message)

    def trim_behind(self, current: Message) -> None:
        """Позади курсора — не больше tail сообщений: старшие текущего сверх tail — любые,
        начатые и нет, прослушанные и отложенные — удаляются с файлами. Текущее и всё новее
        него остаются."""
        behind = self._messages[:self._messages.index(current)]
        for message in behind[:max(len(behind) - self.tail - self.paged, 0)]:
            self._drop(message)

    def is_started(self, message: Message) -> bool:
        """Сообщение начато и ещё в хвосте (не вытеснено, не забыто)."""
        return message in self._started

    def mark_heard(self, message: Message) -> None:
        message.heard = True

    def length(self, message: Message) -> float:
        """Длина сообщения, с: сумма полученных предложений."""
        return sum(self._duration(s) for s in message.sentences)

    def is_complete(self, message: Message) -> bool:
        """Сообщение больше не растёт. Текст по предложениям — готово каждое предложение текста
        (_pieces): пока какое-то не отдано, сообщение растёт. Текст разом — у его последней
        задачи пришли (или сорвались, failed) предложения со всеми индексами 0…n−1, где
        n = len(message.speech) (любого прохода; n == 0 — ждать нечего). Запасные признаки —
        деление неизвестно: задачи нет (ждать нечего); или пришло предложение задачи,
        поставленной позже его последней, — синтез идёт строго по одной задаче в порядке
        постановки.
        """
        if self.by_sentence(message):
            return self._pieces(message)[0].issuperset(range(len(message.speech)))
        if not message.sent:
            return True
        task_id = self.task_of(message)
        if self._all_indices(message, task_id):
            return True
        return task_id is not None and self._order.delivered_after(task_id)

    @staticmethod
    def _all_indices(message: Message, task_id: str | None) -> bool:
        """У задачи task_id сообщения есть предложения со всеми своими индексами, вместе с
        удалёнными доигранными при выходе (played_indices) и сорвавшимися (failed); деление
        неизвестно — False."""
        if message.speech is None:
            return False
        received = {s.index for s in message.sentences if s.task_id == task_id}
        done = received | message.played_indices | message.failed
        return done.issuperset(range(len(message.speech)))

    def clear(self) -> None:
        """Удаляет файлы всех сообщений, включая хвост, и забывает их вместе с задачами:
        поздние предложения очищенных — чужие (add удаляет их файлы). Новые сообщения
        приходят как обычно."""
        for message in self._messages:
            for sentence in message.sentences:
                self._unlink(sentence)
        self._forget()

    def release(self, current: Message | None = None, position_s: float = 0.0) -> QueueSnapshot:
        """Выход плеера: прослушанные убраны из кэша — их файлы удалены, в снимок они не входят;
        файлы остальных остаются в store/; очередь забывает всё и отдаёт снимок для следующего
        запуска.

        current (непрослушанное) на позиции position_s > 0: предложения, кончившиеся до
        неё, удаляются — следующий запуск продолжит с недоигранного (предложение
        нулевой длины на позиции и начинающееся на ней остаются); индексы удалённых
        предложений (последней задачи; у текста по предложениям — индексы текста) остаются в
        played_indices для is_complete."""
        if current is not None and not current.heard and position_s > 0:
            self._drop_played(current, position_s)
        for message in self._messages:
            if message.heard:
                for sentence in message.sentences:
                    self._unlink(sentence)
        snapshot = self.snapshot()
        self._forget()
        return snapshot

    def snapshot(self) -> QueueSnapshot:
        """Снимок без прослушанных на ходу: очередь и файлы не трогаются (Player пишет его в messages.json на
        случай, если процесс умрёт без выхода; следующий запуск начнёт текущее с начала)."""
        kept = [m for m in self._messages if not m.heard]
        task_ids = [task_id for message in kept for task_id in message.task_ids]
        task_order, delivered = self._order.snapshot(task_ids)
        return QueueSnapshot(kept, [m for m in self._started if not m.heard], task_order, delivered)

    def _drop_played(self, message: Message, position_s: float) -> None:
        played = [s for s in message.sentences if not self._unfinished(message, s, position_s)]
        if self.by_sentence(message):
            message.played_indices |= {message.pieces[s.task_id] for s in played}
        else:
            task_id = self.task_of(message)
            message.played_indices |= {s.index for s in played if s.task_id == task_id}
        for sentence in played:
            self._unlink(sentence)
        message.sentences = [s for s in message.sentences if s not in played]

    def _unfinished(self, message: Message, sentence: Sentence, position_s: float) -> bool:
        start = self.offset_of(message, sentence)
        return start + self._duration(sentence) > position_s or start >= position_s

    def restore(self, snapshot: QueueSnapshot) -> None:
        """Старт плеера: сообщения прошлого запуска — перед уже пришедшими, с их задачами
        (поздние предложения этих задач — их) и завершённостью; хвост начатых подгоняется
        к tail, лишние удаляются, самые старые первыми. Отданное в синтез прошлым запуском и не
        озвученное им — не отдано (forget_lost)."""
        self._order.restore(snapshot.task_order, snapshot.delivered)
        for message in snapshot.messages:
            self.forget_lost(message)
        self._messages[:0] = snapshot.messages
        self._started[:0] = snapshot.started
        while len(self._started) > self.tail:
            self._drop(self._started[0])

    def forget_lost(self, message: Message) -> None:
        """Очередь синтеза (Synthesizer) живёт в процессе плеера: что прошлый запуск отдал в
        синтез и не получил, уже не придёт. Предложения текста по одному в работе — не отданы
        (из pieces и task_ids): _feed отдаёт их снова. Текст разом, не завершённый, — без звука
        и не отдан (sent False): начало проигрывания отдаёт его заново, а пришедшие предложения
        не выдают недоговорённое за целое. Деление текста на старте ещё неизвестно: текст разом,
        от которого что-то пришло, без деления не решается — его решает Player, когда деление
        придёт (_on_split). Повторный вызов ничего не меняет."""
        if message.pieces and message.task_ids <= message.pieces.keys():
            flying = self._pieces(message)[1]
            lost = {task_id for task_id, index in message.pieces.items() if index in flying}
            for task_id in lost:
                del message.pieces[task_id]
            message.task_ids -= lost
            message.sent = bool(message.pieces)
        elif (message.sent and not self.is_complete(message)
              and (message.speech is not None
                   or not (message.sentences or message.played_indices))):
            self.forget_audio(message)
            message.sent = False

    def message_of(self, task_id: str) -> Message | None:
        return next((m for m in self._messages if task_id in m.task_ids), None)

    def _drop(self, message: Message) -> None:
        """Сообщение уходит из очереди и хвоста начатых, его файлы удалены."""
        self._messages.remove(message)
        if message in self._started:
            self._started.remove(message)
        for sentence in message.sentences:
            self._unlink(sentence)
        log.info("сообщение %s/%s удалено из очереди", message.session_id,
                 self.task_of(message))

    def _unlink(self, sentence: Sentence) -> None:
        self._durations.pop(sentence.path, None)
        try:
            sentence.path.unlink()
        except FileNotFoundError:
            log.debug("файл уже удалён: %s", sentence.path)
        except OSError:
            log.exception("не удалось удалить файл %s", sentence.path)

    def locate(self, message: Message, position_s: float) -> tuple[Path, float]:
        """Файл и смещение в нём для позиции в сообщении (за концом — конец последнего).

        Предложение, которое кончается после позиции или начинается на ней: предложение
        нулевой длины (битый файл) на позиции не пропускается. Сообщение без предложений
        сюда не передаётся.
        """
        remaining = max(position_s, 0.0)
        for sentence in message.sentences:
            duration = self._duration(sentence)
            if remaining < duration or remaining <= 0:
                return sentence.path, remaining
            remaining -= duration
        last = message.sentences[-1]
        return last.path, self._duration(last)

    def offset_of(self, message: Message, sentence: Sentence) -> float:
        """Начало предложения в сообщении, с."""
        offset = 0.0
        for item in message.sentences:
            if item == sentence:
                break
            offset += self._duration(item)
        return offset

    def _duration(self, sentence: Sentence) -> float:
        cached = self._durations.get(sentence.path)
        if cached is not None:
            return cached
        try:
            with wave.open(str(sentence.path), "rb") as w:
                duration = w.getnframes() / w.getframerate()
        except (OSError, EOFError, wave.Error, ZeroDivisionError, RuntimeError):
            # RuntimeError — wave на куске за краем файла (chunk.skip)
            log.warning("длительность %s не прочитана, считается 0", sentence.path,
                        exc_info=True)
            duration = 0.0
        self._durations[sentence.path] = duration
        return duration
