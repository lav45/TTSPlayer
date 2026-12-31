"""Разбор transcript Claude Code: текст ассистента после места прочитанного, без повторов ответа Stop.

Правила перенесены из форка claude-code-tts (`src/claude_code_tts/cli.py`, ветка lav45: `_scan_transcript`,
`_first_prompt_line`, `_landed_match`, `_covered_reply`, `spoken.normalize`); лицензия MIT, Copyright (c) 2025 JMO —
полный текст в NOTICE рядом с пакетом. Блокировки, файл `.pending` и «двойники» хуков не перенесены: записи сессии
разбираются по одной, по порядку прихода.

Место прочитанного — байт transcript, до которого разбор дошёл; оно и записи об ответах Stop лежат в таблице
`transcripts` базы хранилища, одна строка на сессию, и меняются в транзакции разборщика вместе с сообщениями.
"""

import hashlib
import json
import sqlite3
import sys
from typing import NamedTuple

from tts_server.store import Store

# Состояние — по сессии, а не по пути: EnterWorktree и ExitWorktree переносят тот же файл transcript в папку проектов
# worktree и обратно, хуки несут новый путь, а место прочитанного и ответы Stop остаются в силе. По пути (до 2026-12-31)
# повторный вход в тот же worktree брал отставшее место этого пути, и ответ Stop, записанный под другим путём, читался
# снова.
SCHEMA = """
CREATE TABLE IF NOT EXISTS transcripts (
    session_id TEXT NOT NULL PRIMARY KEY,
    offset     INTEGER NOT NULL DEFAULT 0,
    turn       TEXT NOT NULL DEFAULT '',
    reply_turn TEXT,
    reply_key  TEXT,
    pending    TEXT NOT NULL DEFAULT '[]',
    read_turn  TEXT,
    read_keys  TEXT
)
"""
# Прочитанные строки ассистента с текстом (uuid строки transcript) — по сессии: такие строки не читаются снова, даже
# если место прочитанного не совпало с файлом под новым путём.
READ_SCHEMA = """
CREATE TABLE IF NOT EXISTS transcript_lines (
    session_id TEXT NOT NULL,
    uuid       TEXT NOT NULL,
    PRIMARY KEY (session_id, uuid)
)
"""
# turn — ход, до которого дочитан transcript: promptId (у запроса и результатов инструментов он есть, у строк
# ассистента нет), у запроса без promptId — его uuid; reply_* — последний записанный ответ Stop (ход, ключ текста);
# pending — ответы Stop, строки которых ещё не легли: [[ход, ключ], …]; read_* — последнее прочитанное сообщение: ход
# и ключи его хвостов из блоков (последний блок, два последних, … всё сообщение).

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


class Prompt(NamedTuple):
    """Запрос человека: номер строки среди прочитанных и его ход."""
    line: int
    turn: str


class Scan(NamedTuple):
    messages: list[Message]
    prompts: list[Prompt]
    turn: str
    uuids: list[str]


class State(NamedTuple):
    offset: int
    turn: str
    reply_turn: str | None
    reply_key: str | None
    pending: list[list[str]]
    read_turn: str | None
    read_keys: str | None


NEW = State(0, "", None, None, [], None, None)


class TranscriptReader:
    def __init__(self, store: Store) -> None:
        self._store = store
        with store.transaction() as db:
            _migrate_by_path(db)
            db.execute(SCHEMA)
            db.execute(READ_SCHEMA)
        store.on_sessions_removed(self._forget_removed)

    @staticmethod
    def _forget_removed(db: sqlite3.Connection, session_ids: list[str]) -> None:
        """Сессии удалены из хранилища: места их transcript не нужны."""
        for table in ("transcripts", "transcript_lines"):
            db.execute(f"DELETE FROM {table} WHERE session_id IN (SELECT value FROM json_each(?))", (json.dumps(session_ids),))

    def new_text(self, session_id: str, transcript_path: str) -> str:
        """Текст ассистента после места прочитанного, кроме записанных ответов Stop; место сдвигается на конец
        прочитанного. Transcript ещё не читался — только текущий ход (после последнего запроса человека): прошлые ходы —
        история сессии. Transcript не читается — пусто, строка в stderr, место не сдвигается."""
        return PARAGRAPH.join(message.text for message in self._read(session_id, transcript_path))

    def new_reply(self, session_id: str, transcript_path: str) -> tuple[str, str]:
        """Ответ Stop из transcript, когда его нет во входе хука: (текст до ответа, ответ) — последнее непрочитанное
        сообщение и те, что перед ним; читается, как new_text."""
        messages = self._read(session_id, transcript_path)
        if not messages:
            return "", ""
        return PARAGRAPH.join(message.text for message in messages[:-1]), messages[-1].text

    def note_reply(self, session_id: str, transcript_path: str, prompt_id: str | None, text: str) -> bool:
        """Записывает ответ Stop: его строка, когда ляжет в transcript, не читается. Ход — prompt_id, нет его — ход
        последнего запроса в transcript. False — этот ответ этого хода уже записан (повтор Stop) или уже прочитан из
        transcript в своём ходе; True — записан впервые."""
        reply = key(text)
        with self._store.transaction():
            state = self._state(session_id)
            turn = prompt_id or current_turn(transcript_path, state)
            if (state.reply_turn, state.reply_key) == (turn, reply) or [turn, reply] in state.pending:
                return False
            if turn and state.read_turn == turn and reply in json.loads(state.read_keys or "[]"):
                return False
            self._save(session_id, state._replace(
                reply_turn=turn, reply_key=reply, pending=[*state.pending, [turn, reply]],
            ))
            return True

    def forget(self, session_id: str) -> None:
        """Убирает места прочитанного и записи ответов сессии (конец сессии). Возобновлённая сессия читает transcript
        впервые — только текущий ход."""
        with self._store.transaction() as db:
            db.execute("DELETE FROM transcripts WHERE session_id = ?", (session_id,))
            db.execute("DELETE FROM transcript_lines WHERE session_id = ?", (session_id,))

    def _read(self, session_id: str, transcript_path: str) -> list[Message]:
        """Непрочитанные сообщения без записанных ответов Stop и уже прочитанных строк; место сдвигается."""
        with self._store.transaction() as db:
            if not transcript_path:
                _report("в JSON хука нет transcript_path, текст пропущен")
                return []
            state = self._state(session_id)
            try:
                lines, offset = read_lines(transcript_path, state.offset)
            except OSError as error:
                _report(f"{transcript_path}: не прочитан, текст пропущен: {error}")
                return []
            if offset < state.offset:
                state = NEW
            read = {row[0] for row in db.execute("SELECT uuid FROM transcript_lines WHERE session_id = ?", (session_id,))}
            found = scan(lines, state.turn, read)
            db.executemany("INSERT OR IGNORE INTO transcript_lines (session_id, uuid) VALUES (?, ?)",
                           [(session_id, uuid) for uuid in found.uuids])
            messages = found.messages
            if state.offset == 0 and found.prompts:
                messages = [message for message in messages if message.line > found.prompts[-1].line]
            pending = []
            for turn, reply in state.pending:
                messages, resolved = skip_reply(messages, found.prompts, turn, reply)
                if not resolved:
                    pending.append([turn, reply])
            last = messages[-1] if messages else None
            self._save(session_id, state._replace(
                offset=offset, turn=found.turn, pending=pending,
                read_turn=last.turn if last else state.read_turn,
                read_keys=json.dumps(last.tail_keys()) if last else state.read_keys,
            ))
            return messages

    def _state(self, session_id: str) -> State:
        with self._store.transaction() as db:
            row = db.execute(
                "SELECT offset, turn, reply_turn, reply_key, pending, read_turn, read_keys FROM transcripts"
                " WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return State(*row[:4], json.loads(row[4]), *row[5:]) if row else NEW

    def _save(self, session_id: str, state: State) -> None:
        with self._store.transaction() as db:
            db.execute(
                "INSERT OR REPLACE INTO transcripts (session_id, offset, turn, reply_turn, reply_key, pending,"
                " read_turn, read_keys) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, *state[:4], json.dumps(state.pending), *state[5:]),
            )


def _migrate_by_path(db: sqlite3.Connection) -> None:
    """База с состоянием по (сессия, путь): строки сессии сводятся в одну — место, ход и прочитанное берутся у строки с
    самым дальним местом, ответы Stop, строки которых ещё не легли, — со всех её путей."""
    if "path" not in {row[1] for row in db.execute("PRAGMA table_info(transcripts)")}:
        return
    rows = db.execute(
        "SELECT session_id, offset, turn, reply_turn, reply_key, pending, read_turn, read_keys FROM transcripts"
        " ORDER BY session_id, offset DESC"
    ).fetchall()
    merged: dict[str, list] = {}
    for session_id, *state in rows:
        pending = json.loads(state[4])
        if session_id not in merged:
            merged[session_id] = [*state[:4], pending, *state[5:]]
            continue
        kept = merged[session_id][4]
        kept.extend(item for item in pending if item not in kept)
    db.execute("DROP TABLE transcripts")
    db.execute(SCHEMA)
    db.executemany(
        "INSERT INTO transcripts (session_id, offset, turn, reply_turn, reply_key, pending, read_turn, read_keys)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [(session_id, *state[:4], json.dumps(state[4]), *state[5:]) for session_id, state in merged.items()],
    )


def _report(text: str) -> None:
    print(f"transcript: {text}", file=sys.stderr, flush=True)


def key(text: str) -> str:
    """Ключ текста: дайджест слов через один пробел без регистра — так текст из входа хука и из transcript совпадает,
    как бы Claude Code его ни перенёс (форк: spoken.normalize)."""
    return hashlib.sha256(" ".join(text.split()).casefold().encode()).hexdigest()


def current_turn(transcript_path: str, state: State) -> str:
    """Ход в конце transcript: прочитанного (state.turn) и дописанного после места, место не сдвигается."""
    try:
        lines, _ = read_lines(transcript_path, state.offset)
    except OSError:
        return state.turn
    return scan(lines, state.turn).turn


def skip_reply(messages: list[Message], prompts: list[Prompt], turn: str, reply: str) -> tuple[list[Message], bool]:
    """Убирает из прочитанного строку записанного ответа Stop хода turn: (сообщения, ответ лёг или ход прошёл без него).

    Ответ ложится до всего, что пишет следующий ход, поэтому ищется до первого запроса другого хода: сообщение — сам
    ответ или кончается им (в last_assistant_message — последний блок), тогда остаются блоки до него. До такого запроса
    сообщений нет — первое сообщение после него сравнивается целиком (Claude Code уже писал строку Stop после следующего
    запроса). Запрос другого хода прошёл, ответа нет — запись снимается: те же слова дальше — новый ответ. Запросы
    прошлых ходов — до запроса хода turn (первое чтение после возобновления берёт весь transcript) — не граница."""
    own = max((prompt.line for prompt in prompts if prompt.turn == turn), default=-1)
    boundary = next((prompt.line for prompt in prompts if prompt.turn != turn and prompt.line > own), None)
    tail = [index for index, message in enumerate(messages) if boundary is None or message.line < boundary]
    for index in tail:
        keys = messages[index].tail_keys()
        if reply in keys:
            before = messages[index].blocks[: keys.index(reply)]
            rest = [messages[index]._replace(blocks=before)] if before else []
            return messages[:index] + rest + messages[index + 1:], True
    after = [message for message in messages if boundary is not None and message.line > boundary]
    if not tail and after and after[0].tail_keys()[0] == reply:
        return [message for message in messages if message is not after[0]], True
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


def is_prompt(entry: dict) -> bool:
    """Запрос человека: user без isMeta и без tool_result, с непустым текстом или не текстовым блоком (картинка)."""
    if entry.get("type") != "user" or entry.get("isMeta"):
        return False
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return bool(content.strip())
    if not isinstance(content, list):
        return False
    parts = [part for part in content if isinstance(part, dict)]
    return not any(part.get("type") == "tool_result" for part in parts) and any(
        part.get("type") != "text" or str(part.get("text", "")).strip() for part in parts
    )


def scan(lines: list[bytes], turn: str, read: set[str] = frozenset()) -> Scan:
    """Сообщения ассистента и запросы человека по порядку, ход в конце строк (turn — ход перед ними) и uuid строк
    ассистента с текстом; строки с uuid из read (уже прочитанные) пропускаются.

    Claude Code пишет строку на блок, блоки одного сообщения собираются по его id. Сообщение — его текстовые блоки; нет
    их, но есть скрытое рассуждение (thinking пустой) — непустые thinking с подписью: так Claude Code 2.1.278+ хранит
    текст, показанный перед вызовом инструмента."""
    order: list[str] = []
    first: dict[str, tuple[int, str]] = {}
    texts: dict[str, list[str]] = {}
    summaries: dict[str, list[str]] = {}
    redacted: set[str] = set()
    prompts: list[Prompt] = []
    uuids: list[str] = []
    for number, line in enumerate(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        prompt_id = entry.get("promptId")
        if is_prompt(entry):
            turn = next((value for value in (prompt_id, entry.get("uuid")) if isinstance(value, str) and value), turn)
            prompts.append(Prompt(number, turn))
        elif isinstance(prompt_id, str) and prompt_id:
            turn = prompt_id
        message = entry.get("message") if entry.get("type") == "assistant" else None
        uuid = entry.get("uuid") if isinstance(entry.get("uuid"), str) else None
        if not isinstance(message, dict) or uuid in read:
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
                    uuids.append(uuid)
            elif part.get("type") == "thinking":
                body = part.get("thinking")
                body = body.strip() if isinstance(body, str) else ""
                if body and part.get("signature"):
                    summaries[message_id].append(body)
                    uuids.append(uuid)
                elif not body:
                    redacted.add(message_id)
    messages = []
    for message_id in order:
        blocks = texts[message_id] or (summaries[message_id] if message_id in redacted else [])
        if blocks:
            messages.append(Message(blocks, *first[message_id]))
    return Scan(messages, prompts, turn, [uuid for uuid in dict.fromkeys(uuids) if uuid])
