"""Каталог предложений плеера store/: WAV, синтезированные TTS сервисом (Synthesizer) или
присланные через API (POST /sentence).

Имя файла — <recv_ns>_<task_id>_<имя WAV> (контракт (13)); recv_ns — time.time_ns() приёма,
порядок имён совпадает с порядком приёма. Имя прежнего вида, без <task_id>_ (файл, сохранённый
messages.json старой версии), читается с id "unknown".
"""
import logging
import os
import re
import secrets
import time
from pathlib import Path

from tts_player.model import UNKNOWN_TASK, Sentence
from tts_player.runtime_dir import APP_DIR

log = logging.getLogger("tts_player.sentence_store")

NAME_PATTERN = re.compile(
    r"^(?P<recv_ns>\d{19})_(?:(?P<task_id>[0-9a-f]{1,64}|" + UNKNOWN_TASK + r")_)?"
    r"tts_queue_(?P<session_id>.+)_(?P<token>[0-9a-f]+)_s(?P<index>\d+)\.wav$"
)
TASK_ID = re.compile(r"[0-9a-f]{1,64}|" + UNKNOWN_TASK)
# имя WAV: tts_queue_<сессия>_<проход>_s<номер>.wav, без каталогов
WAV_NAME = re.compile(r"tts_queue_[^/\\]+_[0-9a-f]+_s\d+\.wav")


def parse_sentence(path: Path) -> Sentence | None:
    """Предложение по имени файла (NAME_PATTERN); имя не по шаблону — None."""
    match = NAME_PATTERN.match(path.name)
    if match is None:
        return None
    return Sentence(
        recv_ns=int(match["recv_ns"]),
        task_id=match["task_id"] or UNKNOWN_TASK,
        session_id=match["session_id"],
        token=match["token"],
        index=int(match["index"]),
        path=path,
    )


class SentenceStore:
    """store/ принадлежит запущенному плееру: start() удаляет остатки прошлого запуска, кроме
    keep — файлов сообщений, сохранённых им при выходе (messages.json); put() кладёт
    присланное предложение. put() зовут поток синтеза и поток сервера API: только запись файла."""

    def __init__(self, base: Path) -> None:
        """base — каталог данных: у плеера $XDG_CACHE_HOME (runtime_dir.cache_home), у старого входа
        (ApiServer) и тестов — свой; store/ — в его подкаталоге APP_DIR."""
        self._store = Path(base) / APP_DIR / "store"

    @property
    def store(self) -> Path:
        """Каталог предложений этого запуска."""
        return self._store

    def start(self, keep: frozenset[Path] = frozenset()) -> None:
        self._store.mkdir(parents=True, exist_ok=True)
        with os.scandir(self._store) as entries:
            leftovers = [entry.path for entry in entries
                         if entry.is_file() and Path(entry.path) not in keep]
        if not leftovers:
            return
        log.warning("В store/ остались файлы прошлого запуска (%d), удаляю", len(leftovers))
        for path in leftovers:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError:
                log.exception("Не удалось удалить остаток %s", path)

    def put(self, data: bytes, task_id: str, name: str) -> Sentence:
        """WAV предложения — в store/ под именем <recv_ns>_<task_id>_<name>, атомарно (запись в
        скрытый .part, затем rename). Негодные task_id или name — ValueError, файла нет; сбой
        записи — OSError, файла нет."""
        if not TASK_ID.fullmatch(task_id):
            raise ValueError(f"task не [0-9a-f]{{1,64}} и не {UNKNOWN_TASK}")
        if not WAV_NAME.fullmatch(name):
            raise ValueError("name не имя WAV tts_queue_<сессия>_<проход>_s<номер>.wav")
        self._store.mkdir(parents=True, exist_ok=True)
        target = self._store / f"{time.time_ns()}_{task_id}_{name}"
        part = self._store / f".{target.name}.{secrets.token_hex(4)}.part"
        try:
            part.write_bytes(data)
            os.replace(part, target)
        except OSError:
            part.unlink(missing_ok=True)
            raise
        sentence = parse_sentence(target)
        assert sentence is not None  # имя собрано по шаблону
        return sentence
