"""Разбор событий хука Claude Code (К1) в операции хранилища.

Признак «текст ввёл человек» (`is_typed` и разбор записи запроса в transcript) перенесён из
`tts_player/hook_command.py` без изменения правила; пауза между попытками прерывается остановкой разборщика.
"""

import json
import os
import threading
import time
from functools import partial

from tts_server.inbox import Stopped, Write
from tts_server.store import Store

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


class HookError(Exception):
    """Запись хука не разобрать: причина — в stderr, запись помечается упавшей."""


class ClaudeCode:
    """Обработчик записей входящей таблицы: событие хука → операция Store (таблица К1)."""

    def __init__(self, store: Store) -> None:
        self._store = store

    def handle(self, event: str, data: dict, stopping: threading.Event) -> Write | None:
        """Операция Store для записи хука или None — без событий; ожидание (is_typed) — здесь, до транзакции
        разборщика, сама операция выполняется в ней."""
        session_id = field(data, "session_id")
        if not session_id:
            raise HookError("в JSON нет session_id")
        if event == "start":
            return partial(self._store.open_session, session_id, field(data, "cwd"), HARNESS)
        if event == "end":
            return partial(self._store.close_session, session_id)
        if event == "prompt" and is_typed(data, stopping):
            return partial(self._store.select_session, session_id)
        text = field(data, "last_assistant_message")
        if event == "stop" and text.strip():
            return partial(self._store.add_message, session_id, "reply", text)
        return None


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
