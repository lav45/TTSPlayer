"""Приём хуков Claude Code (`POST /claude-code/{event}`) и их разбор в операции хранилища — на сервере в процессе
теста; ожидание разбора — по событиям хранилища."""

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from tests.test_api import ApiTestCase
from tts_server.claude_code import ClaudeCode, HookError, is_typed

# Сколько тест ждёт событие разбора, с
WAIT = 5


class ClaudeCodeTestCase(ApiTestCase):
    def hook(self, event, body):
        status, answer, _ = self.request("POST", f"/claude-code/{event}", body)
        return status, answer

    def wait_for(self, event_type):
        """Первое событие журнала типа `event_type`; ждёт его по событиям хранилища не дольше WAIT."""
        position = 0
        while True:
            events = self.store.wait_after(position, WAIT)
            if not events:
                raise AssertionError(f"нет события {event_type} за {WAIT} с, журнал: {self.types()}")
            for event in events:
                if event.type == event_type:
                    return event
            position = events[-1].n


class StartTest(ClaudeCodeTestCase):
    def test_start_is_202_and_opens_claude_code_session(self):
        status, _ = self.hook("start", {"session_id": "s1", "cwd": "/proj"})

        self.assertEqual(202, status)
        event = self.wait_for("session.opened")
        self.assertEqual(("s1", "/proj", "claude-code"), tuple(event.data[key] for key in ("session_id", "cwd", "harness")))


class EndTest(ClaudeCodeTestCase):
    def test_end_closes_session(self):
        self.hook("start", {"session_id": "s1", "cwd": "/proj"})

        status, _ = self.hook("end", {"session_id": "s1", "reason": "other"})

        self.assertEqual(202, status)
        self.assertEqual("s1", self.wait_for("session.closed").data["session_id"])


class StopTest(ClaudeCodeTestCase):
    def test_stop_writes_reply_with_last_assistant_message(self):
        self.hook("start", {"session_id": "s1", "cwd": "/proj"})

        status, _ = self.hook("stop", {"session_id": "s1", "last_assistant_message": "Готово."})

        self.assertEqual(202, status)
        event = self.wait_for("message.created")
        self.assertEqual(("s1", "reply", "Готово."), tuple(event.data[key] for key in ("session_id", "kind", "text")))

    def test_empty_or_blank_reply_writes_no_message(self):
        self.hook("start", {"session_id": "s1", "cwd": "/proj"})
        for text in ("", "  \n\t"):
            self.hook("stop", {"session_id": "s1", "last_assistant_message": text})
        self.hook("stop", {"session_id": "s1"})

        # записи сессии разбираются по порядку: после session.closed пустые ответы уже разобраны
        self.hook("end", {"session_id": "s1"})
        self.wait_for("session.closed")

        self.assertEqual(["session.opened", "session.closed"], self.types())


class PromptTest(ClaudeCodeTestCase):
    def test_typed_prompt_selects_session(self):
        self.hook("start", {"session_id": "s1", "cwd": "/proj"})

        status, _ = self.hook("prompt", {"session_id": "s1", "prompt": "привет", "source": "user"})

        self.assertEqual(202, status)
        self.assertEqual("s1", self.wait_for("session.selected").data["session_id"])

    def test_system_prompt_selects_nothing(self):
        self.hook("start", {"session_id": "s1", "cwd": "/proj"})
        self.hook("prompt", {"session_id": "s1", "prompt": "<task-notification>", "source": "system"})

        self.hook("end", {"session_id": "s1"})
        self.wait_for("session.closed")

        self.assertEqual(["session.opened", "session.closed"], self.types())


class IsTypedTest(unittest.TestCase):
    """Правило «текст ввёл человек» — перенесено из tts_player/hook_command.py вместе с тестами
    (tests/test_player_hook.py, VoicedTest) без изменений правила."""

    PAYLOAD = {"session_id": "u1", "transcript_path": "/t.jsonl"}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.stopping = threading.Event()

    def transcript_with(self, *entries):
        transcript = self.root / "t.jsonl"
        transcript.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
        return transcript

    def typed(self, *payloads, wait=None):
        options = {} if wait is None else {"wait": wait}
        return [is_typed({"session_id": "u1", **payload}, self.stopping, **options) for payload in payloads]

    def test_transcript_record_decides_who_wrote_prompt(self):
        """Запрос, начавший ход, — запись user с его promptId (пишется до хука): пробуждение
        /loop с обычным текстом — не ввод, набранное — ввод."""
        transcript = self.transcript_with(
            {"type": "user", "promptId": "p1", "origin": {"kind": "human"},
             "message": {"role": "user", "content": "Продолжить: ревью"}},
            {"type": "user", "promptId": "p2", "turnOrigin": "scheduled",
             "message": {"role": "user", "content": "Продолжить: ревью"}})
        payload = {"transcript_path": str(transcript), "prompt": "Продолжить: ревью"}

        self.assertEqual([False, True], self.typed({**payload, "prompt_id": "p2"}, {**payload, "prompt_id": "p1"}))

    def test_mid_turn_prompt_waits_for_its_record(self):
        """Запрос посреди хода несёт promptId хода, а его запись (attachment queued_command)
        Claude Code дописывает после хука: проверка её ждёт. Сообщение субагента с обычным
        текстом — не ввод; набранное посреди хода — ввод."""
        transcript = self.transcript_with(
            {"type": "user", "promptId": "p1", "origin": {"kind": "human"},
             "message": {"role": "user", "content": [{"type": "text", "text": "сделай"}]}})

        def append_later():
            time.sleep(0.5)
            with open(transcript, "a") as out:
                for kind, text in (("peer", "отчёт готов"), ("human", "и ещё")):
                    out.write(json.dumps({"type": "attachment", "attachment": {
                        "type": "queued_command", "prompt": text, "origin": {"kind": kind}}}) + "\n")

        writer = threading.Thread(target=append_later)
        writer.start()
        payload = {"transcript_path": str(transcript), "prompt_id": "p1"}
        typed = self.typed({**payload, "prompt": "отчёт готов"}, {**payload, "prompt": "и ещё"})
        writer.join()

        self.assertEqual([False, True], typed)

    def test_without_record_text_start_decides(self):
        """Записи нет и за время ожидания: служебное узнаётся по началу текста, прочее — ввод."""
        system = ["<task-notification>\n<task-id>b1</task-id>", '<agent-message from="a1">\n[Subagent',
                  "Another Claude session sent a message:\n<agent-message>",
                  "Your claude.ai usage limit has reset. Continue."]
        payloads = [{**self.PAYLOAD, "prompt": prompt} for prompt in [*system, "привет"]]

        self.assertEqual([False] * len(system) + [True], self.typed(*payloads, wait=0.2))

    def test_source_decides_over_everything(self):
        payloads = [{**self.PAYLOAD, "prompt": f"привет {source}", "source": source}
                    for source in ("system", "loop_wakeup", "schedule_wakeup")]
        payloads.append({**self.PAYLOAD, "prompt": "<task-notification>", "source": "user"})

        self.assertEqual([False, False, False, True], self.typed(*payloads))


class ToolUseTest(ClaudeCodeTestCase):
    def test_tool_use_records_are_accepted_removed_and_give_no_events(self):
        self.hook("start", {"session_id": "s1", "cwd": "/proj"})
        for event in ("post-tool-use", "pre-tool-use"):
            status, _ = self.hook(event, {"session_id": "s1", "tool_name": "AskUserQuestion", "tool_input": {}})
            self.assertEqual(202, status)

        # записи сессии разбираются по порядку: после session.closed записи инструментов уже разобраны
        self.hook("end", {"session_id": "s1"})
        self.wait_for("session.closed")

        self.assertEqual(["session.opened", "session.closed"], self.types())
        with sqlite3.connect(self.database) as db:
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0])


class SessionIdTest(ClaudeCodeTestCase):
    def test_record_without_session_id_fails_with_reason(self):
        handle = ClaudeCode(self.store).handle
        for body in ({}, {"session_id": ""}, {"session_id": 5}):
            with self.subTest(body=body):
                with self.assertRaisesRegex(HookError, "session_id"):
                    handle("start", body, threading.Event())
        self.assertEqual([], self.types())


class RejectTest(ClaudeCodeTestCase):
    def inbox_size(self):
        with sqlite3.connect(self.database) as db:
            return db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0]

    def test_unknown_event_is_400_and_inbox_stays_empty(self):
        status, answer = self.hook("subagent-stop", {"session_id": "s1"})

        self.assertEqual(400, status)
        self.assertTrue(answer["error"])
        self.assertEqual(0, self.inbox_size())

    def test_body_not_json_object_is_400_and_inbox_stays_empty(self):
        for body in (b"{not json", b"[1]", b"", b"\xff\xfe", b'"s1"'):
            with self.subTest(body=body):
                status, answer = self.hook("start", body)

                self.assertEqual(400, status)
                self.assertTrue(answer["error"])
        self.assertEqual(0, self.inbox_size())


if __name__ == "__main__":
    unittest.main()
