import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import threading
import time
import unittest
import urllib.parse
import uuid
from collections.abc import Callable

from tests.server_joint import (SERVER_URL, SKIP_REASON, WATCHDOG, add_message, delete_session, open_session, send,
                                wait_for_server)
from tts_player.server_api import ServerApi
from tts_player.sse_client import EventStream, ServerEvent

FOREIGN_EPOCH = "foreign-epoch"


@unittest.skipUnless(SERVER_URL, SKIP_REASON)
class SseJointTest(unittest.TestCase):
    """Модуль чтения К3 на хосте против настоящего сервера: сессии и сообщения уходят по К2, возвращаются по К3;
    текст сообщения в потоке не приходит — его берёт ServerApi.message."""

    @classmethod
    def setUpClass(cls) -> None:
        wait_for_server()

    def setUp(self) -> None:
        self.session_id = f"joint-{uuid.uuid4().hex}"
        self.addCleanup(delete_session, self.session_id)

    def read_until(self, stream: EventStream, done: Callable[[ServerEvent], bool]) -> list[ServerEvent]:
        """События потока до первого, для которого done истинно; сторожевой таймер кончает ожидание."""
        stop = threading.Event()
        watchdog = threading.Timer(WATCHDOG, stop.set)
        watchdog.start()
        self.addCleanup(watchdog.cancel)
        events = []
        for event in stream.follow(stop):
            events.append(event)
            if done(event):
                stop.set()
        return events

    def ours(self, events: list[ServerEvent]) -> list[ServerEvent]:
        return [event for event in events if event.data.get("session_id") == self.session_id]

    def is_message(self, number: int) -> Callable[[ServerEvent], bool]:
        return lambda event: (event.type == "message.created" and event.data.get("session_id") == self.session_id
                              and event.data.get("id") == number)

    def is_opened(self, event: ServerEvent) -> bool:
        return event.type == "session.opened" and event.data.get("session_id") == self.session_id

    def test_message_sent_over_k2_arrives_over_k3_without_text(self) -> None:
        open_session(self.session_id)
        # после session.opened в журнале есть более поздняя запись: блок с одним id состояния не совпадает с ним
        send("POST", f"/sessions/{urllib.parse.quote(self.session_id, safe='')}/select")
        cursor = self.cursor_after_state(EventStream(SERVER_URL), self.is_opened)
        number = add_message(self.session_id, "привет из стыка")

        events = self.ours(self.read_until(EventStream(SERVER_URL, cursor), self.is_message(number)))

        self.assertEqual(["message.created"], [event.type for event in events])
        self.assertNotIn("text", events[0].data)
        self.assertEqual("привет из стыка", ServerApi(SERVER_URL).message(self.session_id, events[0].data["id"]).text)

    def test_second_stream_with_cursor_of_first_gets_only_later_events(self) -> None:
        open_session(self.session_id)
        before = add_message(self.session_id, "до курсора")
        first = EventStream(SERVER_URL)
        self.read_until(first, self.is_message(before))
        after = add_message(self.session_id, "после курсора")

        second = EventStream(SERVER_URL, first.last_event_id)
        events = self.ours(self.read_until(second, self.is_message(after)))

        self.assertEqual([("message.created", after)], [(event.type, event.data["id"]) for event in events])

    def test_cursor_after_state_does_not_replay_older_events(self) -> None:
        open_session(self.session_id)
        add_message(self.session_id, "до состояния")
        send("POST", f"/sessions/{urllib.parse.quote(self.session_id, safe='')}/select")
        first = EventStream(SERVER_URL)
        cursor = self.cursor_after_state(first, self.is_opened)
        after = add_message(self.session_id, "после состояния")

        second = EventStream(SERVER_URL, cursor)
        events = self.ours(self.read_until(second, self.is_message(after)))

        self.assertEqual([("message.created", after)], [(event.type, event.data["id"]) for event in events])

    def cursor_after_state(self, stream: EventStream, last_of_state: Callable[[ServerEvent], bool]) -> str:
        """Курсор потока после блока с одним id, которым сервер кончает состояние; событий после состояния нет."""
        stop = threading.Event()
        watchdog = threading.Timer(WATCHDOG, stop.set)
        watchdog.start()
        self.addCleanup(watchdog.cancel)
        events: list[ServerEvent] = []

        def read() -> None:
            for event in stream.follow(stop):
                events.append(event)

        reader = threading.Thread(target=read)
        reader.start()
        self.addCleanup(reader.join, WATCHDOG)
        self.addCleanup(stop.set)
        while not stop.is_set() and not any(last_of_state(event) for event in events):
            time.sleep(0.01)
        last_id = next(event.id for event in events if last_of_state(event))
        while not stop.is_set() and stream.last_event_id == last_id:
            time.sleep(0.01)
        self.assertNotEqual(last_id, stream.last_event_id, "блок с одним id после состояния не пришёл")
        return stream.last_event_id

    def test_state_has_sessions_only_without_messages(self) -> None:
        open_session(self.session_id)
        number = add_message(self.session_id, "состояние")

        events = self.read_until(EventStream(SERVER_URL), self.is_opened)

        self.assertEqual(["session.opened"], [event.type for event in self.ours(events)])
        self.assertNotIn("message.created", [event.type for event in events])
        self.assertEqual("состояние", ServerApi(SERVER_URL).message(self.session_id, number).text)

    def test_cursor_of_foreign_epoch_gives_reset_then_state(self) -> None:
        open_session(self.session_id)

        events = self.read_until(EventStream(SERVER_URL, f"{FOREIGN_EPOCH}:1"), self.is_opened)

        self.assertEqual("stream.reset", events[0].type)
        self.assertEqual(["session.opened"], [event.type for event in self.ours(events)])
