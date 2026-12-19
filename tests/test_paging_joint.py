import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import threading
import unittest
import uuid

from tests.server_joint import (SERVER_URL, SKIP_REASON, WATCHDOG, add_message, close_session, delete_session,
                                open_session, read_state, wait_for_server)
from tts_player.server_api import ServerApi
from tts_player.sse_client import EventStream, ServerEvent

MESSAGE_COUNT = 12
PAGE_LIMIT = 10  # размер страницы, который тест просит у сервера явно


@unittest.skipUnless(SERVER_URL, SKIP_REASON)
class PagingJointTest(unittest.TestCase):
    """К6 через стык: закрытая сессия не стирается и листается, `--resume` возвращает её в активные, страницы идут от
    новых к старым, текст — по номеру сообщения."""

    @classmethod
    def setUpClass(cls) -> None:
        wait_for_server()

    def setUp(self) -> None:
        self.session_id = f"paging-joint-{uuid.uuid4().hex}"
        self.addCleanup(delete_session, self.session_id)
        self.api = ServerApi(SERVER_URL)
        open_session(self.session_id)
        self.texts = {}
        for index in range(MESSAGE_COUNT):
            text = f"сообщение {index}"
            self.texts[add_message(self.session_id, text)] = text
        self.numbers = sorted(self.texts)

    def active_ids(self) -> list[str]:
        return [session.session_id for session in self.api.sessions()]

    def is_opened(self, event: ServerEvent) -> bool:
        return event.type == "session.opened" and event.data.get("session_id") == self.session_id

    def read_until_opened(self, cursor: str) -> list[ServerEvent]:
        """События потока после курсора до живого session.opened нашей сессии."""
        stop = threading.Event()
        watchdog = threading.Timer(WATCHDOG, stop.set)
        watchdog.start()
        self.addCleanup(watchdog.cancel)
        events = []
        for event in EventStream(SERVER_URL, cursor).follow(stop):
            events.append(event)
            if self.is_opened(event):
                stop.set()
        return [event for event in events if event.data.get("session_id") == self.session_id]

    def test_closed_session_leaves_active_list_but_pages_stay(self) -> None:
        self.assertIn(self.session_id, self.active_ids())

        close_session(self.session_id)

        self.assertNotIn(self.session_id, self.active_ids())
        page = self.api.messages(self.session_id, limit=PAGE_LIMIT)
        self.assertEqual(self.numbers[-PAGE_LIMIT:], [item.id for item in page.items])

    def test_reopened_session_is_active_again_and_arrives_in_stream(self) -> None:
        cursor, _state = read_state(self, EventStream(SERVER_URL), self.is_opened)
        close_session(self.session_id)

        open_session(self.session_id)

        self.assertIn(self.session_id, self.active_ids())
        events = self.read_until_opened(cursor)
        self.assertEqual(["session.closed", "session.opened"], [event.type for event in events])

    def test_pages_go_from_newest_to_oldest_and_text_comes_by_number(self) -> None:
        newest = self.api.messages(self.session_id, limit=PAGE_LIMIT)
        self.assertEqual(self.numbers[-PAGE_LIMIT:], [item.id for item in newest.items])
        self.assertFalse(newest.done)

        oldest = self.api.messages(self.session_id, newest.prev_iterator, PAGE_LIMIT)
        self.assertEqual(self.numbers[:MESSAGE_COUNT - PAGE_LIMIT], [item.id for item in oldest.items])
        self.assertTrue(oldest.done)

        for item in newest.items + oldest.items:
            self.assertEqual(self.texts[item.id], self.api.message(self.session_id, item.id).text)

    def test_unknown_session_and_message_are_none(self) -> None:
        self.assertIsNone(self.api.messages(f"{self.session_id}-нет"))
        self.assertIsNone(self.api.message(self.session_id, self.numbers[-1] + 10**6))


if __name__ == "__main__":
    unittest.main()
