"""Сообщения между запусками плеера: $XDG_STATE_HOME/tts-player/messages.json (переживает перезагрузку).

Пишет Player.shutdown (снимки очередей всех сессий одним снимком, MessageQueue.release, и номера
прослушанных сообщений каждого сервера) и Player на ходу — после прослушивания и уборки сессии (снимок
MessageQueue.snapshot), читает Player.start до первых вызовов источника серверов и раскладывает
сообщения по очередям сессий по их (server, session_id). Файл не удаляется: процесс, убитый без
выхода, оставляет последнюю запись на ходу. Перезапуск плеера и перезагрузка сохраняют текст и кэш (озвучка — в store/
$XDG_CACHE_HOME). Файл до серверов (version 1, сообщения демона) не переносится."""
import json
import logging
from pathlib import Path

from tts_player import atomic_json
from tts_player.sentence_store import parse_sentence
from tts_player.model import Message, SpeechVoice
from tts_player.queue import QueueSnapshot
from tts_player.sessions import SessionKey

log = logging.getLogger("tts_player.saved_messages")

VERSION = 2


class SavedMessages:
    """messages.json: снимок очереди; файлы предложений — по имени в store/."""

    def __init__(self, path: Path, store: Path) -> None:
        self._path = path
        self._store = store

    def save(self, snapshot: QueueSnapshot, heard: dict[str, dict[int, float]],
             names: dict[SessionKey, tuple[str, float]]) -> None:
        """Атомарная запись снимка, номеров прослушанных сообщений по адресу сервера с временем
        прослушивания и папок сессий, убранных здесь, с временем уборки (names: [[сервер, id, папка,
        время], …]); сбой — WARNING (файлы в store/ следующий старт удалит)."""
        started = [snapshot.messages.index(m) for m in snapshot.started]
        data = {
            "version": VERSION,
            "heard": {server: sorted([number, at] for number, at in numbers.items())
                      for server, numbers in heard.items()},
            "names": [[key.server, key.id, name, at] for key, (name, at) in names.items()],
            "task_order": snapshot.task_order,
            "delivered": snapshot.delivered,
            "messages": [self._to_dict(m, i in started) for i, m in enumerate(snapshot.messages)],
        }
        try:
            atomic_json.write_json(self._path, data)
        except OSError as error:
            log.warning("сообщения не сохранены в %s: %s", self._path, error)

    def load(self) -> tuple[QueueSnapshot, dict[str, dict[int, float]], dict[SessionKey, tuple[str, float]]]:
        """(снимок, номера прослушанных по серверу → время, папки убранных здесь сессий) прошлого запуска; файл
        остаётся до следующей записи. Нет файла — пусто; файл до серверов — пусто и строка INFO; битый — WARNING и
        пусто. Пропавшие файлы предложений выпадают."""
        empty = QueueSnapshot([], [], {}, 0), {}, {}
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return empty
        except OSError as error:
            log.warning("сообщения прошлого запуска не прочитаны из %s: %s", self._path, error)
            return empty
        try:
            data = json.loads(text)
            if data.get("version") != VERSION:
                log.info("%s прежнего вида (version %r, до серверов): сообщения не переносятся",
                         self._path, data.get("version"))
                return empty
            return self._snapshot(data), self._heard(data["heard"]), self._names(data["names"])
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            log.warning("%s битый (%r), сообщения прошлого запуска не восстановлены",
                        self._path, error)
            return empty

    @classmethod
    def _heard(cls, value) -> dict[str, dict[int, float]]:
        """{сервер: [[номер, время], …]} → {сервер: {номер: время}}."""
        if not isinstance(value, dict):
            raise TypeError(f"ожидался словарь: {value!r}")
        return {cls._text(server): {cls._count(number): cls._number(at) for number, at in pairs}
                for server, pairs in value.items()}

    @classmethod
    def _names(cls, value) -> dict[SessionKey, tuple[str, float]]:
        if not isinstance(value, list):
            raise TypeError(f"ожидался список: {value!r}")
        return {SessionKey(cls._text(server), cls._text(session_id)): (cls._text(name), cls._number(at))
                for server, session_id, name, at in value}

    @classmethod
    def _number(cls, value) -> float:
        number = cls._optional_number(value)
        if number is None:
            raise TypeError("ожидалось число, а не null")
        return number

    def _snapshot(self, data: dict) -> QueueSnapshot:
        messages: list[Message] = []
        started: list[Message] = []
        for item in data["messages"]:
            message = self._from_dict(item)
            messages.append(message)
            if item["started"]:
                started.append(message)
        task_order = {str(task_id): int(order) for task_id, order in data["task_order"].items()}
        return QueueSnapshot(messages, started, task_order, int(data["delivered"]))

    @staticmethod
    def _to_dict(message: Message, started: bool) -> dict:
        return {
            "server": message.server,
            "session_id": message.session_id,
            "number": message.number,
            "project": message.project,
            "title": message.title,
            "text": message.text,
            "no_text": message.no_text,
            "voice": None if message.voice is None else vars(message.voice),
            "task_ids": sorted(message.task_ids),
            "received_at": message.received_at,
            "sent": message.sent,
            "heard": message.heard,
            "deferred": message.deferred,
            "started": started,
            "sentences": [s.path.name for s in message.sentences],
            "played_indices": sorted(message.played_indices),
            "pieces": message.pieces,
        }

    def _from_dict(self, item: dict) -> Message:
        return Message(
            server=self._text(item["server"]),
            session_id=self._text(item["session_id"]),
            number=self._count(item["number"]),
            project=self._optional_text(item["project"]),
            title=self._text(item.get("title", "")),  # файл до заголовков — без него
            text=self._optional_text(item["text"]),
            no_text=bool(item["no_text"]),
            voice=self._voice(item["voice"]),
            task_ids={self._text(task_id) for task_id in item["task_ids"]},
            sentences=self._sentences(item["sentences"]),
            received_at=self._optional_number(item["received_at"]),
            sent=bool(item["sent"]),
            heard=bool(item["heard"]),
            deferred=bool(item["deferred"]),
            played_indices={self._count(index) for index in item["played_indices"]},
            # деление текста (speech) не хранится: его запросит Player.start
            pieces=self._pieces(item["pieces"]),
        )

    @classmethod
    def _voice(cls, value) -> SpeechVoice | None:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise TypeError(f"ожидался словарь голоса: {value!r}")
        speed = cls._optional_number(value["speed"])
        if speed is None:
            raise TypeError(f"голос без скорости: {value!r}")
        return SpeechVoice(cls._text(value["voice"]), cls._count(value["speaker"]),
                           cls._text(value["lang"]), speed)

    def _pieces(self, pieces) -> dict[str, int]:
        if not isinstance(pieces, dict):
            raise TypeError(f"ожидался словарь: {pieces!r}")
        return {self._text(task_id): self._count(index) for task_id, index in pieces.items()}

    def _sentences(self, names: list) -> list:
        sentences = []
        for name in names:
            path = self._store / self._text(name)
            sentence = parse_sentence(path)
            if sentence is None or not path.is_file():
                log.info("предложение %s прошлого запуска пропало", name)
                continue
            sentences.append(sentence)
        return sentences

    @staticmethod
    def _text(value) -> str:
        if not isinstance(value, str):
            raise TypeError(f"ожидалась строка: {value!r}")
        return value

    @classmethod
    def _optional_text(cls, value) -> str | None:
        return None if value is None else cls._text(value)

    @staticmethod
    def _count(value) -> int:
        """Индекс, номер сообщения или говорящий: целое ≥ 0."""
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise TypeError(f"ожидалось целое ≥ 0: {value!r}")
        return value

    @staticmethod
    def _optional_number(value) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(f"ожидалось число: {value!r}")
        return float(value)
