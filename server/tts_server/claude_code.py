"""Разбор событий хука Claude Code (К1) в операции хранилища.

Признак «текст ввёл человек» (`is_typed` и разбор записи запроса в transcript), текст вопросов (`questions_text`) и
ожидание строки вызова инструмента (`wait_for_tool_use`) перенесены из `tts_player/hook_command.py` без изменения
правил; паузы прерываются остановкой разборщика. Текст ассистента из transcript — `transcript.TranscriptReader`.
"""

import json
import os
import sqlite3
import threading
import time
from functools import partial

from tts_server.inbox import Stopped, Write
from tts_server.store import Store
from tts_server.transcript import PARAGRAPH, TranscriptReader

HARNESS = "claude-code"
EVENTS = ("start", "end", "prompt", "stop", "post-tool-use", "pre-tool-use")
# Начала текстов, которые Claude Code сам подаёт в UserPromptSubmit, — запасной признак, когда
# ни source, ни записи в transcript нет. Сообщение другой сессии и отчёт субагента приходят в
# хук как «<agent-message …>» (в transcript перед ним ещё «Another Claude session sent a message:»).
SYSTEM_PROMPT_STARTS = ("<task-notification>", "<agent-message", "Another Claude session sent a message:",
                        "Your claude.ai usage limit has reset")
TRANSCRIPT_TAIL = 1 << 20  # байт с конца transcript, где ищется запись запроса
# запрос посреди хода Claude Code записывает (queued_command) через ~0,2 с после хука
PROMPT_WAIT = 3.0
PROMPT_POLL = 0.1
# Инструмент вопроса человеку: его PreToolUse — вопрос, PostToolUse — ответ человека
ASK_TOOL = "AskUserQuestion"
# строку tool_use Claude Code дописывает в transcript после PreToolUse
TOOL_USE_WAIT = 10.0
TOOL_USE_POLL = 0.05
TOOL_USE_TAIL = 65536  # байт с конца transcript, где строка могла лечь до начала ожидания
# Сессии, закрытые записью end: фоновые повторы хука доносят записи сессии и после её end — они отбрасываются, иначе
# add_message открыл бы закрытую сессию заново. Отметку снимает start той же сессии.
ENDED_SCHEMA = "CREATE TABLE IF NOT EXISTS claude_code_ended (session_id TEXT PRIMARY KEY)"


class HookError(Exception):
    """Запись хука не разобрать: причина — в stderr, запись помечается упавшей."""


class ClaudeCode:
    """Обработчик записей входящей таблицы: событие хука → операция Store (таблица К1)."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._reader = TranscriptReader(store)
        with store.transaction() as db:
            db.execute(ENDED_SCHEMA)
        store.on_sessions_removed(self._forget_ended)

    @staticmethod
    def _forget_ended(db: sqlite3.Connection, session_ids: list[str]) -> None:
        """Сессии удалены из хранилища: их отметки «закрыта end» не нужны."""
        db.execute("DELETE FROM claude_code_ended WHERE session_id IN (SELECT value FROM json_each(?))", (json.dumps(session_ids),))

    def handle(self, event: str, data: dict, stopping: threading.Event) -> Write | None:
        """Операция Store для записи хука или None — без событий; ожидание (is_typed, wait_for_tool_use) — здесь, до
        транзакции разборщика, сама операция (и чтение transcript) выполняется в ней."""
        session_id = field(data, "session_id")
        if not session_id:
            raise HookError("в JSON нет session_id")
        if event == "start":
            return partial(self._start, session_id, field(data, "cwd"))
        if event == "end":
            return partial(self._end, session_id)
        write = self._session_write(event, session_id, data, stopping)
        return None if write is None else partial(self._unless_ended, session_id, write)

    def _session_write(self, event: str, session_id: str, data: dict, stopping: threading.Event) -> Write | None:
        """Запись в хранилище для события открытой сессии (prompt, stop, post-tool-use, pre-tool-use) или None."""
        if event == "prompt" and is_typed(data, stopping):
            return partial(self._store.select_session, session_id)
        transcript_path = field(data, "transcript_path")
        if event == "stop":
            # нет поля — Claude Code до 2.1.47, ответ берётся из transcript; пустое — ход кончился без ответа
            reply = field(data, "last_assistant_message") if "last_assistant_message" in data else None
            return partial(self._stop, session_id, transcript_path, field(data, "prompt_id"), reply)
        asked = field(data, "tool_name") == ASK_TOOL
        if event == "post-tool-use":
            return partial(self._post_tool_use, session_id, transcript_path, asked)
        if event == "pre-tool-use" and asked:
            wait_for_tool_use(transcript_path, field(data, "tool_use_id"), stopping)
            return partial(self._question, session_id, transcript_path, questions_text(data.get("tool_input")))
        return None

    def _start(self, session_id: str, cwd: str) -> None:
        """Сессия открыта; отметка «закрыта end» снята (claude --resume)."""
        with self._store.transaction() as db:
            db.execute("DELETE FROM claude_code_ended WHERE session_id = ?", (session_id,))
            self._store.open_session(session_id, cwd, HARNESS)

    def _end(self, session_id: str) -> None:
        """Сессия закрыта и отмечена закрытой, её места в transcript забыты."""
        with self._store.transaction() as db:
            self._reader.forget(session_id)
            self._store.close_session(session_id)
            db.execute("INSERT OR IGNORE INTO claude_code_ended (session_id) VALUES (?)", (session_id,))

    def _unless_ended(self, session_id: str, write: Write) -> None:
        """write, если сессию не закрыла запись end; закрыта — запись отбрасывается."""
        with self._store.transaction() as db:
            ended = db.execute("SELECT 1 FROM claude_code_ended WHERE session_id = ?", (session_id,)).fetchone()
            if ended is None:
                write()

    def _stop(self, session_id: str, transcript_path: str, prompt_id: str, reply: str | None) -> None:
        """Ответ Stop и непрочитанный текст хода перед ним. Повтор Stop того же хода — ничего."""
        if reply is None:
            before, reply = self._reader.new_reply(session_id, transcript_path)
        elif not reply.strip() or not self._reader.note_reply(session_id, transcript_path, prompt_id or None, reply):
            return
        else:
            before = self._reader.new_text(session_id, transcript_path)
        if before:
            self._store.add_message(session_id, "intermediate", before)
        if reply:
            self._store.add_message(session_id, "reply", reply)

    def _post_tool_use(self, session_id: str, transcript_path: str, answered: bool) -> None:
        """Новый текст ассистента — промежуточный; ответ человека на вопрос выбирает сессию."""
        if answered:
            self._store.select_session(session_id)
        text = self._reader.new_text(session_id, transcript_path)
        if text:
            self._store.add_message(session_id, "intermediate", text)

    def _question(self, session_id: str, transcript_path: str, questions: str) -> None:
        """Вопрос человеку: новый текст ассистента перед ним и вопросы с вариантами."""
        text = PARAGRAPH.join(part for part in (self._reader.new_text(session_id, transcript_path), questions) if part)
        if text:
            self._store.add_message(session_id, "question", text)


def wait_for_tool_use(transcript_path: str, tool_use_id: str, stopping: threading.Event) -> None:
    """Ждёт строку с tool_use_id в transcript до TOOL_USE_WAIT, читая хвост и дописанное; не дождался — дальше без неё.
    Остановка разборщика во время ожидания — Stopped."""
    if not transcript_path or not tool_use_id:
        return
    needle = tool_use_id.encode()
    deadline = time.monotonic() + TOOL_USE_WAIT
    try:
        with open(transcript_path, "rb") as transcript:
            transcript.seek(max(0, transcript.seek(0, os.SEEK_END) - TOOL_USE_TAIL))
            seen = b""
            while True:
                seen = seen[-len(needle):] + transcript.read()
                if needle in seen or time.monotonic() >= deadline:
                    return
                if stopping.wait(TOOL_USE_POLL):
                    raise Stopped
    except OSError:
        return


def questions_text(tool_input: object) -> str:
    """Вопросы AskUserQuestion с вариантами: «Вопрос? Варианты: А, Б.» подряд."""
    questions = tool_input.get("questions") if isinstance(tool_input, dict) else None
    if not isinstance(questions, list):
        return ""
    parts = []
    for question in questions:
        if not isinstance(question, dict):
            continue
        options = question.get("options")
        labels = [field(option, "label") for option in options if isinstance(option, dict)] \
            if isinstance(options, list) else []
        labels = [label for label in labels if label]
        text = field(question, "question")
        if labels:
            text += f" Варианты: {', '.join(labels)}."
        if text:
            parts.append(text)
    return " ".join(parts)


def field(data: dict, key: str) -> str:
    """Поле строкой или пусто."""
    value = data.get(key)
    return value if isinstance(value, str) else ""


def is_typed(data: dict, stopping: threading.Event, wait: float = PROMPT_WAIT) -> bool:
    """Запрос UserPromptSubmit введён пользователем, а не подан Claude Code (уведомление задачи,
    сообщение другой сессии или субагента, пробуждение /loop, продолжение после лимита).
    Порядок признаков: поле source входа (user — ввод; Claude Code вводит его постепенно, на
    2026-11-12 его нет) → запись запроса в transcript, ждём её до wait (origin.kind или
    turnOrigin, human — ввод) → начало текста служебных сообщений. Остановка разборщика во время
    ожидания — Stopped."""
    source = data.get("source")
    if isinstance(source, str):
        return source == "user"
    prompt = field(data, "prompt")
    deadline = time.monotonic() + wait
    while True:
        kind = transcript_prompt_kind(field(data, "transcript_path"), field(data, "prompt_id"), prompt)
        if kind is not None:
            return kind == "human"
        if time.monotonic() >= deadline:
            return not prompt.startswith(SYSTEM_PROMPT_STARTS)
        if stopping.wait(PROMPT_POLL):
            raise Stopped


def transcript_prompt_kind(transcript_path: str, prompt_id: str, prompt: str) -> str | None:
    """Кто подал запрос, по последней записи transcript с началом его текста: user с promptId
    входа (запрос, начавший ход, — Claude Code пишет её до хука) или attachment queued_command
    (запрос посреди хода — пишется после хука; promptId у него — хода, поэтому нужен текст).
    Признак — origin.kind, у user ещё turnOrigin. Нет файла, записи или признака — None."""
    if not transcript_path:
        return None
    try:
        with open(transcript_path, "rb") as transcript:
            transcript.seek(max(0, transcript.seek(0, os.SEEK_END) - TRANSCRIPT_TAIL))
            lines = transcript.read().splitlines()
    except OSError:
        return None
    needle = prompt.strip()[:40]
    marker = prompt_id.encode() if prompt_id else None
    for line in reversed(lines):
        if b'"queued_command"' not in line and (marker is None or marker not in line):
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        kind, text = record_kind(entry, prompt_id)
        if kind and needle in text:
            return kind
    return None


def record_kind(entry: object, prompt_id: str) -> tuple[str, str]:
    """(кто подал, текст) записи запроса; не запись запроса — ("", "")."""
    if not isinstance(entry, dict):
        return "", ""
    attachment = entry.get("attachment")
    if entry.get("type") == "attachment" and isinstance(attachment, dict) \
            and attachment.get("type") == "queued_command":
        origin = attachment.get("origin")
        kind = origin.get("kind") if isinstance(origin, dict) else None
        return (kind if isinstance(kind, str) else ""), field(attachment, "prompt")
    if entry.get("type") != "user" or not prompt_id or entry.get("promptId") != prompt_id:
        return "", ""
    origin = entry.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else None
    return (kind if isinstance(kind, str) else field(entry, "turnOrigin")), entry_text(entry)


def entry_text(entry: dict) -> str:
    """Текст сообщения записи transcript: строка или текстовые части списка."""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(field(part, "text") for part in content if isinstance(part, dict))
    return ""
