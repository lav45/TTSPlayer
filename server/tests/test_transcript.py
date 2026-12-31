"""Разбор transcript (TranscriptReader): место прочитанного в базе хранилища, текст ассистента без повторов ответа Stop.
Transcript собирается из образцов tests/fixtures/ — строк в форме, которую пишет Claude Code."""

import contextlib
import io
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tts_server.store import Store
from tts_server.transcript import TranscriptReader

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class Transcript:
    """Файл transcript во временном каталоге; append дописывает строки образцов по порядку."""

    def __init__(self, root: Path) -> None:
        self.path = root / "session.jsonl"
        self.path.touch()

    def append(self, *fixtures: str) -> None:
        with open(self.path, "a", encoding="utf-8") as out:
            for name in fixtures:
                out.write((FIXTURES / f"{name}.jsonl").read_text(encoding="utf-8"))


class TranscriptTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.database = self.root / "server.db"
        self.transcript = Transcript(self.root)
        self.reader = self.open_reader()

    def open_reader(self):
        store = Store(self.database)
        self.addCleanup(store.close)
        return TranscriptReader(store)

    def new_text(self, reader=None):
        return (reader or self.reader).new_text("s1", str(self.transcript.path))


class NewTextTest(TranscriptTestCase):
    def test_text_after_last_read_place_once(self):
        self.transcript.append("prompt", "intermediate")

        self.assertEqual(["Смотрю файлы, где читается конфиг.", ""], [self.new_text(), self.new_text()])

    def test_prose_stored_as_signed_thinking_beside_redacted_reasoning_is_read(self):
        """Claude Code 2.1.278+ иногда хранит текст перед вызовом инструмента как короткий thinking с подписью рядом с
        пустым (скрытым) рассуждением: этот блок пользователь и видел."""
        self.transcript.append("prompt", "summary")

        self.assertEqual("Проверяю, кто зовёт load_config.", self.new_text())

    def test_line_being_written_is_read_once_complete(self):
        self.transcript.append("prompt")
        line = (FIXTURES / "intermediate.jsonl").read_bytes().splitlines(keepends=True)[1]
        with open(self.transcript.path, "ab") as out:
            out.write(line[:20])

        first = self.new_text()
        with open(self.transcript.path, "ab") as out:
            out.write(line[20:])

        self.assertEqual(["", "Смотрю файлы, где читается конфиг."], [first, self.new_text()])

    def test_missing_transcript_gives_no_text_and_stderr_line(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            text = self.reader.new_text("s1", str(self.root / "missing.jsonl"))

        self.assertEqual("", text)
        self.assertIn("missing.jsonl", stderr.getvalue())

    def test_transcript_never_read_gives_only_its_current_turn(self):
        """Сервер впервые видит transcript посреди сессии (или база потеряна): прошлые ходы не читаются, место — в конце."""
        self.transcript.append("prompt", "intermediate", "reply", "next-prompt", "question-text")

        self.assertEqual(["Конфиг читается в двух местах.", ""], [self.new_text(), self.new_text()])

    def test_forget_removes_session_places(self):
        self.transcript.append("prompt", "intermediate")
        self.new_text()

        self.reader.forget("s1")

        with contextlib.closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0])

    def test_purge_of_removed_session_forgets_its_places_only(self):
        self.transcript.append("prompt", "intermediate")
        store = self.reader._store
        old = datetime.now(timezone.utc) - timedelta(days=60)
        for session_id in ("s1", "kept"):
            self.reader.new_text(session_id, str(self.transcript.path))
            number = store.add_message(session_id, "reply", "текст")
            with store.transaction() as db:
                db.execute("UPDATE messages SET at = ? WHERE id = ?", (old.isoformat(), number))
        store.close_session("s1")

        store.purge(datetime.now(timezone.utc), timedelta(days=30))

        with contextlib.closing(sqlite3.connect(self.database)) as db:
            self.assertEqual([("kept",)], db.execute("SELECT session_id FROM transcripts").fetchall())

    def test_state_by_path_merges_into_one_per_session(self):
        """База с состоянием по (сессия, путь): место — у пути, дочитанного дальше, ответы Stop — со всех путей."""
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DROP TABLE transcripts")
            db.execute("CREATE TABLE transcripts (session_id TEXT NOT NULL, path TEXT NOT NULL, offset INTEGER NOT NULL"
                       " DEFAULT 0, turn TEXT NOT NULL DEFAULT '', reply_turn TEXT, reply_key TEXT, pending TEXT NOT NULL"
                       " DEFAULT '[]', read_turn TEXT, read_keys TEXT, PRIMARY KEY (session_id, path))")
            db.executemany("INSERT INTO transcripts (session_id, path, offset, turn, pending) VALUES (?, ?, ?, ?, ?)",
                           [("s1", "main", 10, "p1", '[["p1", "a"]]'), ("s1", "worktree", 30, "p2", '[["p2", "b"]]'),
                            ("s2", "main", 5, "p9", "[]")])

        self.open_reader()

        with contextlib.closing(sqlite3.connect(self.database)) as db:
            self.assertEqual([("s1", 30, "p2", '[["p2", "b"], ["p1", "a"]]'), ("s2", 5, "p9", "[]")],
                             db.execute("SELECT session_id, offset, turn, pending FROM transcripts"
                                        " ORDER BY session_id").fetchall())

    def test_place_survives_restart(self):
        """Перезапуск сервера с той же базой: прочитанное не повторяется, непрочитанное не теряется."""
        self.transcript.append("prompt", "intermediate")
        self.new_text()
        self.transcript.append("question-text")

        self.assertEqual("Конфиг читается в двух местах.", self.new_text(self.open_reader()))

    def test_lines_read_under_another_path_are_not_read_again(self):
        """EnterWorktree и ExitWorktree переносят transcript сессии в другую папку проектов и обратно: хуки несут новый
        путь, у старого пути — прежнее место прочитанного; прочитанные строки (uuid) не читаются снова."""
        self.transcript.append("prompt", "intermediate")
        first = self.new_text()
        worktree = self.root / "worktree.jsonl"
        self.transcript.path.rename(worktree)
        with open(worktree, "a", encoding="utf-8") as out:
            out.write((FIXTURES / "question-text.jsonl").read_text(encoding="utf-8"))
        second = self.reader.new_text("s1", str(worktree))
        worktree.rename(self.transcript.path)
        self.transcript.append("reply")

        self.assertEqual(["Смотрю файлы, где читается конфиг.", "Конфиг читается в двух местах.", REPLY],
                         [first, second, self.new_text()])

    def test_transcript_shorter_than_place_is_read_from_start(self):
        """Файл под тем же именем стал короче места прочитанного — это другой transcript (форк: сброс watermark)."""
        self.transcript.append("prompt", "intermediate", "question-text")
        self.new_text()
        self.transcript.path.write_text("")
        self.transcript.append("prompt", "reply")

        self.assertEqual("Готово: конфиг читается только в config.py.", self.new_text())


REPLY = "Готово: конфиг читается только в config.py."


class NoteReplyTest(TranscriptTestCase):
    """Ответ Stop из last_assistant_message: Claude Code (2.1.286+) пишет его строку в transcript уже после хука."""

    def note(self, prompt_id="p1", text=REPLY, reader=None):
        return (reader or self.reader).note_reply("s1", str(self.transcript.path), prompt_id, text)

    def test_second_stop_of_same_turn_is_a_repeat(self):
        self.assertEqual([True, False], [self.note(), self.note()])

    def test_same_words_in_another_turn_are_a_new_reply(self):
        self.assertEqual([True, True], [self.note("p1"), self.note("p2")])

    def test_reply_line_landing_later_is_not_read_again(self):
        self.transcript.append("prompt", "intermediate")
        self.new_text()
        self.note()

        self.transcript.append("reply")

        self.assertEqual("", self.new_text())

    def test_unread_text_before_landed_reply_is_read_without_it(self):
        self.transcript.append("prompt")
        self.new_text()
        self.note()

        self.transcript.append("intermediate", "reply")

        self.assertEqual("Смотрю файлы, где читается конфиг.", self.new_text())

    def test_reply_of_several_blocks_noted_by_last_block_gives_blocks_before_it(self):
        """Финальное сообщение из нескольких блоков приходит в last_assistant_message последним блоком."""
        self.transcript.append("prompt")
        self.new_text()
        self.note(text="Итог: всё зелёное.")

        self.transcript.append("reply-blocks")

        self.assertEqual(["Сначала прогнал тесты.", ""], [self.new_text(), self.new_text()])

    def test_reply_landing_right_after_next_prompt_is_not_read_again(self):
        """Claude Code уже писал строку Stop после следующего запроса (2.1.286): первое сообщение после запроса, равное
        ответу целиком, — этот ответ."""
        self.transcript.append("prompt")
        self.new_text()
        self.note()

        self.transcript.append("next-prompt", "reply")

        self.assertEqual("", self.new_text())

    def test_reply_that_never_landed_before_next_turn_does_not_hide_same_words_later(self):
        self.transcript.append("prompt")
        self.new_text()
        self.note()
        self.transcript.append("next-prompt", "intermediate")
        self.new_text()

        self.transcript.append("next-reply")

        self.assertEqual(REPLY, self.new_text())

    def test_reply_already_read_in_its_turn_is_a_repeat(self):
        """Строка ответа легла и прочитана раньше Stop (post-tool-use субагента несёт transcript родителя)."""
        self.transcript.append("prompt", "intermediate", "reply")
        self.new_text()

        self.assertFalse(self.note())

    def test_reply_of_several_blocks_in_turn_without_tools_is_not_read_again(self):
        """Ход без инструментов: запрос этого же хода — среди непрочитанных строк, он не граница поиска ответа."""
        self.transcript.append("prompt", "intermediate")
        self.new_text()
        self.note("p2", "Итог: всё зелёное.")

        self.transcript.append("next-prompt", "reply-blocks")

        self.assertEqual("Сначала прогнал тесты.", self.new_text())

    def test_reply_not_landed_before_next_stop_is_still_not_read_again(self):
        """Ответ хода p1 не лёг до Stop хода p2: обе строки ложатся потом, ни одна не читается."""
        self.transcript.append("prompt")
        self.new_text()
        self.note("p1", REPLY)
        self.transcript.append("next-prompt", "reply", "other-reply")

        self.assertTrue(self.note("p2", "Ответ на второй вопрос готов."))
        self.assertEqual("", self.new_text())

    def test_reply_noted_after_forget_is_not_read_again_beside_earlier_turns(self):
        """Сессия возобновлена (end забыл место): первое чтение берёт весь transcript, запросы прошлых ходов в нём — не
        граница поиска ответа, записанного до того, как его строка легла."""
        self.transcript.append("prompt", "intermediate")
        self.new_text()
        self.reader.forget("s1")
        self.transcript.append("next-prompt")
        self.note("p2", "Ответ на второй вопрос готов.")
        self.new_text()

        self.transcript.append("other-reply")

        self.assertEqual("", self.new_text())

    def test_reply_noted_before_second_entry_into_same_worktree_is_not_read_again(self):
        """Сессия входит в тот же worktree второй раз: хуки снова несут его путь, а место прочитанного — одно на сессию,
        не прежнее место этого пути; ответ Stop, записанный под основным путём, не читается вместе с новым текстом."""
        worktree = self.root / "worktree.jsonl"
        self.transcript.append("prompt", "intermediate")
        self.new_text()
        self.transcript.path.rename(worktree)
        self.reader.new_text("s1", str(worktree))
        worktree.rename(self.transcript.path)
        self.note()
        self.transcript.append("reply", "next-prompt", "other-reply")
        self.transcript.path.rename(worktree)

        self.assertEqual("Ответ на второй вопрос готов.", self.reader.new_text("s1", str(worktree)))

    def test_without_prompt_id_turn_is_the_transcript_one(self):
        """Stop без prompt_id: ход — последний запрос в transcript; те же слова в другом ходе — новый ответ."""
        self.transcript.append("prompt")
        first = [self.note(None), self.note(None)]
        self.transcript.append("reply", "next-prompt")

        self.assertEqual([True, False, True], [*first, self.note(None)])

    def test_noted_reply_survives_restart(self):
        self.transcript.append("prompt")
        self.new_text()
        self.note()

        restarted = self.open_reader()
        self.transcript.append("reply")

        self.assertEqual(["", False], [self.new_text(restarted), self.note(reader=restarted)])



class NewReplyTest(TranscriptTestCase):
    """Stop без last_assistant_message (Claude Code до 2.1.47): ответ — последнее непрочитанное сообщение."""

    def new_reply(self):
        return self.reader.new_reply("s1", str(self.transcript.path))

    def test_last_unread_message_is_reply_and_earlier_are_text_before_it(self):
        self.transcript.append("prompt")
        self.new_text()
        self.transcript.append("intermediate", "question-text", "reply")

        self.assertEqual(
            [("Смотрю файлы, где читается конфиг.\n\nКонфиг читается в двух местах.", REPLY), ("", "")],
            [self.new_reply(), self.new_reply()],
        )

    def test_transcript_never_read_gives_only_its_current_turn(self):
        """Ничего ещё не прочитано: прошлые ходы — история сессии, ответ и текст до него — после последнего запроса."""
        self.transcript.append("prompt", "question-text", "next-prompt", "intermediate", "reply")

        self.assertEqual(("Смотрю файлы, где читается конфиг.", REPLY), self.new_reply())


if __name__ == "__main__":
    unittest.main()
