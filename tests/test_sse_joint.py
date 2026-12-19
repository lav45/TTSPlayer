import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import json
import os
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable

from tts_player.sse_client import EventStream, ServerEvent

SERVER_URL = os.environ.get("TTS_SERVER_URL")
WATCHDOG = 10.0
FOREIGN_EPOCH = "foreign-epoch"


@unittest.skipUnless(SERVER_URL, "TTS_SERVER_URL не задан: нужен сервер К2/К3 (compose, см. docs/wiki/testing/running-tests.md)")
class SseJointTest(unittest.TestCase):
    """Модуль чтения К3 на хосте против настоящего сервера: сессии и сообщения уходят по К2, возвращаются по К3."""

    def setUp(self) -> None:
        self.session_id = f"joint-{uuid.uuid4().hex}"
        self.addCleanup(self.delete_session)

    def delete_session(self) -> None:
        self.request("DELETE", f"/sessions/{urllib.parse.quote(self.session_id, safe='')}")

    def request(self, method: str, path: str, body: dict | None = None) -> int:
        data = None if body is None else json.dumps(body).encode()
        headers = {} if body is None else {"Content-Type": "application/json"}
        request = urllib.request.Request(SERVER_URL + path, data=data, headers=headers, method=method)
        with urllib.request.urlopen(request, timeout=WATCHDOG) as response:
            return response.status

    def open_session(self) -> None:
        self.request("POST", "/sessions", {"session_id": self.session_id, "cwd": "/tmp", "harness": "joint"})

    def add_message(self, text: str) -> None:
        self.request("POST", f"/sessions/{urllib.parse.quote(self.session_id, safe='')}/messages",
                     {"text": text, "kind": "reply"})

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

    def is_message(self, text: str) -> Callable[[ServerEvent], bool]:
        return lambda event: (event.type == "message.created" and event.data.get("session_id") == self.session_id
                              and event.data.get("text") == text)

    def test_session_and_message_sent_over_k2_arrive_over_k3(self) -> None:
        self.open_session()
        self.add_message("привет из стыка")

        events = self.ours(self.read_until(EventStream(SERVER_URL), self.is_message("привет из стыка")))

        self.assertEqual(["session.opened", "message.created"], [event.type for event in events])
        self.assertEqual("привет из стыка", events[1].data["text"])

    def test_second_stream_with_cursor_of_first_gets_only_later_events(self) -> None:
        self.open_session()
        self.add_message("до курсора")
        first = EventStream(SERVER_URL)
        self.read_until(first, self.is_message("до курсора"))
        self.add_message("после курсора")

        second = EventStream(SERVER_URL, first.last_event_id)
        events = self.ours(self.read_until(second, self.is_message("после курсора")))

        self.assertEqual([("message.created", "после курсора")], [(event.type, event.data["text"]) for event in events])

    def test_cursor_of_foreign_epoch_gives_reset_then_state(self) -> None:
        self.open_session()
        self.add_message("состояние")

        events = self.read_until(EventStream(SERVER_URL, f"{FOREIGN_EPOCH}:1"), self.is_message("состояние"))

        self.assertEqual("stream.reset", events[0].type)
        self.assertEqual(["session.opened", "message.created"], [event.type for event in self.ours(events)])
