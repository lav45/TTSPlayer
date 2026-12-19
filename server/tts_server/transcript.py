"""Разбор transcript Claude Code: текст ассистента после места прочитанного, без повторов ответа Stop.

Правила перенесены из форка claude-code-tts (`src/claude_code_tts/cli.py`, ветка lav45: `_scan_transcript`,
`_first_prompt_line`, `_landed_match`, `_covered_reply`, `spoken.normalize`); лицензия MIT, Copyright (c) 2025 JMO —
полный текст в NOTICE рядом с пакетом. Блокировки,
файл `.pending` и «двойники» хуков не перенесены: записи сессии разбираются по одной, по порядку прихода.

Место прочитанного — байт transcript, до которого разбор дошёл; оно и записи об ответах Stop лежат в таблице
`transcripts` базы хранилища и меняются в транзакции разборщика вместе с сообщениями.
"""

import hashlib
import json
import sys
from typing import NamedTuple

from tts_server.store import Store

SCHEMA = """
CREATE TABLE IF NOT EXISTS transcripts (
    session_id   TEXT NOT NULL,
    path         TEXT NOT NULL,
    offset       INTEGER NOT NULL DEFAULT 0,
    turn         TEXT NOT NULL DEFAULT '',
    reply_turn   TEXT,
    reply_key    TEXT,
    reply_landed INTEGER NOT NULL DEFAULT 1,
    read_turn    TEXT,
    read_keys    TEXT,
    PRIMARY KEY (session_id, path)
)
"""
# turn — promptId хода, до которого дочитан transcript (у строк ассистента его нет, у запроса и результатов инструментов
# есть); reply_* — последний ответ Stop: ход, ключ текста, его строка уже прочитана (или ход прошёл без неё); read_* —
# последнее прочитанное сообщение: ход и ключи его хвостов из блоков (последний блок, два последних, … всё сообщение).

# Между текстами разных сообщений и блоками одного
PARAGRAPH = "\n\n"


class Message(NamedTuple):
    """Сообщение ассистента: текстовые блоки по порядку, номер его первой строки среди прочитанных, ход."""
    blocks: list[str]
    line: int
    turn: str

    @property
    def text(self) -> str:
        return PARAGRAPH.join(self.blocks)

    def tail_keys(self) -> list[str]:
        """Ключи хвостов: с i-го блока до конца, i = 0 … последний."""
        return [key(PARAGRAPH.join(self.blocks[i:])) for i in range(len(self.blocks))]


class State(NamedTuple):
    offset: int
    turn: str
    reply_turn: str | None
    reply_key: str | None
    reply_landed: bool
    read_turn: str | None
    read_keys: str | None


NEW = State(0, "", None, None, True, None, None)


class TranscriptReader:
    def __init__(self, store: Store) -> None:
        self._store = store
        with store.transaction() as db:
            db.execute(SCHEMA)

    def new_text(self, session_id: str, transcript_path: str) -> str:
        """Текст ассистента после места прочитанного, кроме уже записанного ответа Stop; место сдвигается на конец
        прочитанного. Transcript не читается — пусто, строка в stderr, место не сдвигается."""
        messages, _ = self._read(session_id, transcript_path)
        return PARAGRAPH.join(message.text for message in messages)

    def new_reply(self, session_id: str, transcript_path: str) -> tuple[str, str]:
        """Ответ Stop из transcript, когда его нет во входе хука: (текст до ответа, ответ) — последнее непрочитанное
        сообщение и те, что перед ним; место сдвигается, как у new_text. Transcript ещё не читался — он история сессии:
        только его последнее сообщение (форк: Stop без watermark)."""
        messages, first_read = self._read(session_id, transcript_path)
        if not messages:
            return "", ""
        before = [] if first_read else messages[:-1]
        return PARAGRAPH.join(message.text for message in before), messages[-1].text

    def note_reply(self, session_id: str, transcript_path: str, prompt_id: str | None, text: str) -> bool:
        """Записывает ответ Stop: его строка, когда ляжет в transcript, не читается. False — этот ответ уже записан
        (повтор Stop того же хода) или уже прочитан из transcript в своём ходе; True — записан впервые."""
        turn = prompt_id or ""
        reply = key(text)
        with self._store.transaction():
            state = self._state(session_id, transcript_path)
            if (state.reply_turn, state.reply_key) == (turn, reply):
                return False
            if turn and state.read_turn == turn and reply in json.loads(state.read_keys or "[]"):
                return False
            self._save(session_id, transcript_path,
                       state._replace(reply_turn=turn, reply_key=reply, reply_landed=False))
            return True

    def _read(self, session_id: str, transcript_path: str) -> tuple[list[Message], bool]:
        """Непрочитанные сообщения без записанного ответа Stop и признак «transcript читается впервые»; место сдвигается."""
        with self._store.transaction():
            if not transcript_path:
                _report("в JSON хука нет transcript_path, текст пропущен")
                return [], False
            state = self._state(session_id, transcript_path)
            try:
                lines, offset = read_lines(transcript_path, state.offset)
            except OSError as error:
                _report(f"{transcript_path}: не прочитан, текст пропущен: {error}")
                return [], False
            if offset < state.offset:
                state = NEW
            first_read = state.offset == 0
            messages, turn = scan(lines, state.turn)
            landed = state.reply_landed
            if not landed:
                messages, landed = skip_reply(messages, lines, state.reply_key, first_read)
            last = messages[-1] if messages else None
            self._save(session_id, transcript_path, state._replace(
                offset=offset, turn=turn, reply_landed=landed,
                read_turn=last.turn if last else state.read_turn,
                read_keys=json.dumps(last.tail_keys()) if last else state.read_keys,
            ))
            return messages, first_read

    def _state(self, session_id: str, transcript_path: str) -> State:
        with self._store.transaction() as db:
            row = db.execute(
                "SELECT offset, turn, reply_turn, reply_key, reply_landed, read_turn, read_keys FROM transcripts"
                " WHERE session_id = ? AND path = ?",
                (session_id, transcript_path),
            ).fetchone()
        return State(*row[:4], bool(row[4]), *row[5:]) if row else NEW

    def _save(self, session_id: str, transcript_path: str, state: State) -> None:
        with self._store.transaction() as db:
            db.execute(
                "INSERT OR REPLACE INTO transcripts (session_id, path, offset, turn, reply_turn, reply_key, reply_landed,"
                " read_turn, read_keys) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, transcript_path, *state[:4], int(state.reply_landed), *state[5:]),
            )


def _report(text: str) -> None:
    print(f"transcript: {text}", file=sys.stderr, flush=True)


def key(text: str) -> str:
    """Ключ текста: дайджест слов через один пробел без регистра — так текст из входа хука и из transcript совпадает,
    как бы Claude Code его ни перенёс (форк: spoken.normalize)."""
    return hashlib.sha256(" ".join(text.split()).casefold().encode()).hexdigest()


def skip_reply(messages: list[Message], lines: list[bytes], reply: str | None,
               first_read: bool) -> tuple[list[Message], bool]:
    """Убирает из прочитанного строку записанного ответа Stop: (сообщения, ответ лёг или ход прошёл без него).

    Ответ ложится до всего, что пишет следующий ход, поэтому ищется до первого запроса человека среди прочитанных
    строк: сообщение — сам ответ или кончается им (в last_assistant_message — последний блок), тогда остаются блоки до
    него. До запроса сообщений нет — первое сообщение после него сравнивается целиком (Claude Code уже писал строку
    Stop после следующего запроса). Запрос прошёл, ответа нет — запись снимается: те же слова дальше — новый ответ.
    При первом чтении transcript запрос не ищется — он в начале файла."""
    boundary = None if first_read else first_prompt_line(lines)
    tail = [index for index, message in enumerate(messages) if boundary is None or message.line < boundary]
    for index in tail:
        keys = messages[index].tail_keys()
        if reply in keys:
            before = messages[index].blocks[: keys.index(reply)]
            rest = [messages[index]._replace(blocks=before)] if before else []
            return messages[:index] + rest + messages[index + 1:], True
    if not tail and messages and messages[0].tail_keys()[0] == reply:
        return messages[1:], True
    return messages, boundary is not None


def read_lines(transcript_path: str, offset: int) -> tuple[list[bytes], int]:
    """Целые строки transcript после байта offset и байт после последней из них. Файл короче offset — другой transcript
    под тем же именем: читается с начала (возвращённый байт меньше offset). Недописанная последняя строка ждёт
    следующего чтения."""
    with open(transcript_path, "rb") as transcript:
        if transcript.seek(0, 2) < offset:
            offset = 0
        transcript.seek(offset)
        data = transcript.read()
    complete = data[: data.rfind(b"\n") + 1]
    return complete.splitlines(), offset + len(complete)


def entries(lines: list[bytes]):
    """(номер строки, запись) для строк — JSON-объектов."""
    for number, line in enumerate(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            yield number, entry


def first_prompt_line(lines: list[bytes]) -> int | None:
    """Номер первой строки запроса человека: user без isMeta и без tool_result, с непустым текстом или не текстовым
    блоком (картинка)."""
    for number, entry in entries(lines):
        if entry.get("type") != "user" or entry.get("isMeta"):
            continue
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str) and content.strip():
            return number
        if isinstance(content, list):
            parts = [part for part in content if isinstance(part, dict)]
            if not any(part.get("type") == "tool_result" for part in parts) and any(
                part.get("type") != "text" or str(part.get("text", "")).strip() for part in parts
            ):
                return number
    return None


def scan(lines: list[bytes], turn: str) -> tuple[list[Message], str]:
    """Сообщения ассистента по порядку и ход в конце строк (turn — ход перед ними).

    Claude Code пишет строку на блок, блоки одного сообщения собираются по его id. Сообщение — его текстовые блоки; нет
    их, но есть скрытое рассуждение (thinking пустой) — непустые thinking с подписью: так Claude Code 2.1.278+ хранит
    текст, показанный перед вызовом инструмента."""
    order: list[str] = []
    first: dict[str, tuple[int, str]] = {}
    texts: dict[str, list[str]] = {}
    summaries: dict[str, list[str]] = {}
    redacted: set[str] = set()
    for number, entry in entries(lines):
        prompt_id = entry.get("promptId")
        if isinstance(prompt_id, str) and prompt_id:
            turn = prompt_id
        message = entry.get("message") if entry.get("type") == "assistant" else None
        if not isinstance(message, dict):
            continue
        message_id = message.get("id") or f"line-{number}"
        if message_id not in first:
            order.append(message_id)
            first[message_id] = (number, turn)
            texts[message_id], summaries[message_id] = [], []
        content = message.get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        for part in content if isinstance(content, list) else []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                text = part.get("text")
                if isinstance(text, str) and text.strip():
                    texts[message_id].append(text)
            elif part.get("type") == "thinking":
                body = part.get("thinking")
                body = body.strip() if isinstance(body, str) else ""
                if body and part.get("signature"):
                    summaries[message_id].append(body)
                elif not body:
                    redacted.add(message_id)
    messages = []
    for message_id in order:
        blocks = texts[message_id] or (summaries[message_id] if message_id in redacted else [])
        if blocks:
            messages.append(Message(blocks, *first[message_id]))
    return messages, turn
