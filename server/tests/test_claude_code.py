"""Приём хуков Claude Code (`POST /claude-code/{event}`) и их разбор в операции хранилища — на сервере в процессе
теста; ожидание разбора — по событиям хранилища."""

import contextlib
import io
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.test_api import ApiTestCase
from tests.test_transcript import REPLY, Transcript
from tts_server.claude_code import ClaudeCode, HookError, is_typed, questions_text, wait_for_tool_use
from tts_server.inbox import Stopped
from tts_server.store import Store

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


class PurgeTest(unittest.TestCase):
    def test_purge_forgets_ended_mark_of_removed_session_only(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        database = Path(directory.name) / "server.db"
        store = Store(database)
        self.addCleanup(store.close)
        ClaudeCode(store)
        old = datetime.now(timezone.utc) - timedelta(days=60)
        for session_id in ("gone", "kept"):
            number = store.add_message(session_id, "reply", "текст")
            with store.transaction() as db:
                db.execute("INSERT INTO claude_code_ended (session_id) VALUES (?)", (session_id,))
                db.execute("UPDATE messages SET at = ? WHERE id = ?", (old.isoformat(), number))
        store.close_session("gone")

        store.purge(datetime.now(timezone.utc), timedelta(days=30))

        with contextlib.closing(sqlite3.connect(database)) as db:
            self.assertEqual([("kept",)], db.execute("SELECT session_id FROM claude_code_ended").fetchall())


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

    def test_end_keeps_history_and_next_start_opens_session_again(self):
        """claude --resume: та же сессия после end снова активна, её сообщения на месте."""
        self.hook("start", {"session_id": "s1", "cwd": "/proj"})
        with contextlib.redirect_stderr(io.StringIO()):  # без transcript_path — строка в stderr
            self.hook("stop", {"session_id": "s1", "last_assistant_message": "Готово."})
            number = self.wait_for("message.created").data["id"]
        self.hook("end", {"session_id": "s1"})
        self.wait_for("session.closed")

        self.hook("start", {"session_id": "s1", "cwd": "/proj"})
        self.settle_opened(2)

        self.assertEqual(["s1"], [session["session_id"] for session in self.store.active_sessions()])
        self.assertEqual([number], [item["id"] for item in self.store.page("s1", None, 10)["data"]])
        self.assertEqual("Готово.", self.store.message("s1", number)["text"])

    def settle_opened(self, count):
        """Ждёт count событий session.opened в журнале."""
        position = 0
        opened = 0
        while opened < count:
            events = self.store.wait_after(position, WAIT)
            if not events:
                raise AssertionError(f"нет {count} session.opened за {WAIT} с, журнал: {self.types()}")
            opened += sum(event.type == "session.opened" for event in events)
            position = events[-1].n


class StopTest(ClaudeCodeTestCase):
    def test_stop_writes_reply_with_last_assistant_message(self):
        self.hook("start", {"session_id": "s1", "cwd": "/proj"})

        # без transcript_path текста перед ответом нет — строка в stderr
        with contextlib.redirect_stderr(io.StringIO()):
            status, _ = self.hook("stop", {"session_id": "s1", "last_assistant_message": "Готово."})
            self.wait_for("message.created")

        self.assertEqual(202, status)
        event = self.wait_for("message.created")
        self.assertEqual(("s1", "reply"), (event.data["session_id"], event.data["kind"]))
        self.assertEqual("Готово.", self.store.message("s1", event.data["id"])["text"])

    def test_empty_or_blank_reply_writes_no_message(self):
        self.hook("start", {"session_id": "s1", "cwd": "/proj"})
        for text in ("", "  \n\t"):
            self.hook("stop", {"session_id": "s1", "last_assistant_message": text})
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            # без поля ответ берётся из transcript, а его нет
            self.hook("stop", {"session_id": "s1"})

            # записи сессии разбираются по порядку: после session.closed пустые ответы уже разобраны
            self.hook("end", {"session_id": "s1"})
            self.wait_for("session.closed")

        self.assertEqual(["session.opened", "session.closed"], self.types())
        self.assertIn("нет transcript_path", stderr.getvalue())


class AfterEndTest(ClaudeCodeTestCase):
    def test_records_after_end_are_dropped_until_next_start(self):
        """Фоновые повторы хука доносят stop и другие записи сессии после её end: они не открывают сессию заново;
        start с тем же session_id (claude --resume) снимает отметку."""
        self.hook("start", {"session_id": "s1", "cwd": "/proj"})
        self.hook("end", {"session_id": "s1"})
        question = {"questions": [{"question": "Какое место оставить?"}]}
        with contextlib.redirect_stderr(io.StringIO()):
            self.hook("stop", {"session_id": "s1", "last_assistant_message": "Поздно."})
            self.hook("post-tool-use", {"session_id": "s1", "tool_name": "AskUserQuestion"})
            self.hook("pre-tool-use", {"session_id": "s1", "tool_name": "AskUserQuestion", "tool_input": question})
            self.hook("prompt", {"session_id": "s1", "prompt": "привет", "source": "user"})
            self.hook("start", {"session_id": "s1", "cwd": "/proj"})
            self.hook("stop", {"session_id": "s1", "last_assistant_message": "Снова."})
            self.wait_for("message.created")

        self.assertEqual(["session.opened", "session.closed", "session.opened", "message.created"], self.types())
        self.assertEqual("/proj", self.store.events_after(0)[2].data["cwd"])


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


class TranscriptTestCase(ClaudeCodeTestCase):
    """События, текст которых — из transcript: файл во временном каталоге, строки — образцы tests/fixtures/."""

    QUESTION = {"questions": [{"question": "Какое место оставить?", "options": [{"label": "cli.py"}, {"label": "config.py"}]}]}

    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.transcript = Transcript(Path(directory.name))
        self.hook("start", {"session_id": "s1", "cwd": "/proj"})

    def tool_hook(self, event, tool_name="Bash", **fields):
        return self.hook(event, {"session_id": "s1", "transcript_path": str(self.transcript.path),
                                 "tool_name": tool_name, **fields})

    def stop(self, **fields):
        return self.hook("stop", {"session_id": "s1", "transcript_path": str(self.transcript.path), **fields})

    def settle(self):
        """Записи сессии разбираются по порядку: ждёт session.selected от введённого запроса после них."""
        position = self.store.last_number()
        self.hook("prompt", {"session_id": "s1", "prompt": "метка", "source": "user"})
        while True:
            events = self.store.wait_after(position, WAIT)
            if not events:
                raise AssertionError(f"записи не разобраны за {WAIT} с, журнал: {self.types()}")
            if "session.selected" in [event.type for event in events]:
                return
            position = events[-1].n

    def messages(self):
        return [(event.data["kind"], self.store.message("s1", event.n)["text"]) for event in self.store.events_after(0)
                if event.type == "message.created"]


class PostToolUseTest(TranscriptTestCase):
    def test_new_text_is_intermediate_once(self):
        self.transcript.append("prompt", "intermediate")

        for _ in range(2):
            self.assertEqual(202, self.tool_hook("post-tool-use")[0])
        self.settle()

        self.assertEqual([("intermediate", "Смотрю файлы, где читается конфиг.")], self.messages())

    def test_answer_to_question_selects_session(self):
        """PostToolUse вопроса приходит после ответа человека (как voiced_event в tts_player/hook_command.py)."""
        self.transcript.append("prompt", "question-text", "question-tool-use", "answer")

        self.tool_hook("post-tool-use", "AskUserQuestion")

        self.assertEqual("s1", self.wait_for("session.selected").data["session_id"])

    def test_end_forgets_transcript_and_resumed_session_reads_only_new_turn(self):
        self.transcript.append("prompt", "intermediate")
        self.tool_hook("post-tool-use")
        self.hook("end", {"session_id": "s1"})
        self.wait_for("session.closed")
        with sqlite3.connect(self.database) as db:
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0])

        # claude --resume: та же сессия и тот же transcript, новый ход
        self.hook("start", {"session_id": "s1", "cwd": "/proj"})
        self.transcript.append("next-prompt", "question-text")
        self.tool_hook("post-tool-use")
        self.settle()

        # сообщение прошлого хода хранится, новое — только из нового хода, без повтора прошлого
        self.assertEqual([("intermediate", "Смотрю файлы, где читается конфиг."),
                          ("intermediate", "Конфиг читается в двух местах.")], self.messages())

    def test_missing_transcript_gives_no_event_and_stderr_line(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.hook("post-tool-use", {"session_id": "s1", "transcript_path": "/нет/такого.jsonl", "tool_name": "Bash"})
            self.settle()

        self.assertEqual([], self.messages())
        self.assertIn("/нет/такого.jsonl", stderr.getvalue())


class PreToolUseTest(TranscriptTestCase):
    def test_question_waits_for_its_tool_use_line_and_has_text_and_questions(self):
        self.transcript.append("prompt")

        def append_later():
            time.sleep(0.5)
            self.transcript.append("question-text", "question-tool-use")

        writer = threading.Thread(target=append_later)
        writer.start()
        self.tool_hook("pre-tool-use", "AskUserQuestion", tool_use_id="toolu_q1", tool_input=self.QUESTION)
        self.settle()
        writer.join()

        self.assertEqual(
            [("question", "Конфиг читается в двух местах.\n\nКакое место оставить? Варианты: cli.py, config.py.")],
            self.messages(),
        )

    def test_other_tool_gives_no_event(self):
        self.transcript.append("prompt", "intermediate")

        self.tool_hook("pre-tool-use", "Bash", tool_use_id="toolu_b1", tool_input={"command": "rg config"})
        self.settle()

        self.assertEqual([], self.messages())


class StopTranscriptTest(TranscriptTestCase):
    def test_two_stops_of_one_turn_give_one_reply(self):
        self.transcript.append("prompt")

        for _ in range(2):
            self.stop(prompt_id="p1", last_assistant_message=REPLY)
        self.settle()

        self.assertEqual([("reply", REPLY)], self.messages())

    def test_reply_is_not_repeated_when_its_line_lands(self):
        self.transcript.append("prompt", "intermediate")
        self.stop(prompt_id="p1", last_assistant_message=REPLY)
        self.settle()

        self.transcript.append("reply", "next-prompt", "question-text")
        self.tool_hook("post-tool-use")
        self.settle()

        self.assertEqual([("intermediate", "Смотрю файлы, где читается конфиг."), ("reply", REPLY),
                          ("intermediate", "Конфиг читается в двух местах.")], self.messages())

    def test_reply_of_several_blocks_gives_blocks_before_last_and_last_once(self):
        self.transcript.append("prompt")
        self.stop(prompt_id="p1", last_assistant_message="Итог: всё зелёное.")
        self.settle()

        self.transcript.append("reply-blocks")
        self.stop(prompt_id="p1", last_assistant_message="Итог: всё зелёное.")
        self.tool_hook("post-tool-use")
        self.settle()

        self.assertEqual([("reply", "Итог: всё зелёное."), ("intermediate", "Сначала прогнал тесты.")], self.messages())

    def test_stop_without_reply_field_takes_reply_from_transcript(self):
        self.transcript.append("prompt", "intermediate", "reply")

        self.stop(prompt_id="p1")
        self.settle()

        self.assertEqual([("intermediate", "Смотрю файлы, где читается конфиг."), ("reply", REPLY)], self.messages())


class WaitForToolUseTest(unittest.TestCase):
    def test_stop_during_wait_interrupts_it(self):
        with tempfile.NamedTemporaryFile(suffix=".jsonl") as transcript:
            stopping = threading.Event()
            stopping.set()

            with self.assertRaises(Stopped):
                wait_for_tool_use(transcript.name, "toolu_q1", stopping)


class QuestionsTextTest(unittest.TestCase):
    """Перенесено из tts_player/hook_command.py без изменения правила."""

    def test_questions_with_options_in_a_row(self):
        tool_input = {"questions": [
            {"question": "Какое место оставить?", "options": [{"label": "cli.py"}, {"label": ""}, {"label": "config.py"}]},
            {"question": "Удалить старое?"},
            "не вопрос",
        ]}

        self.assertEqual("Какое место оставить? Варианты: cli.py, config.py. Удалить старое?", questions_text(tool_input))

    def test_no_questions_is_empty(self):
        for tool_input in (None, {}, {"questions": "нет"}, []):
            with self.subTest(tool_input=tool_input):
                self.assertEqual("", questions_text(tool_input))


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
