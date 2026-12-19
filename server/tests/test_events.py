import contextlib
import http.client
import io
import json
import threading
import socket
import time
import unittest
import unittest.mock

from tests.test_api import ApiTestCase


class EventsTestCase(ApiTestCase):
    # Пинг чаще, чем по умолчанию: конец текущего состояния в потоке виден по первому пингу
    PING_INTERVAL = 0.2

    def setUp(self):
        super().setUp()
        self.server.ping_interval = self.PING_INTERVAL

    def open_stream(self, cursor=None):
        """Ответ на GET /events, уже прочитанный до конца строки retry."""
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", "/events", headers={} if cursor is None else {"Last-Event-ID": cursor})
        response = connection.getresponse()
        self.addCleanup(response.close)
        return response

    def open_live(self):
        """Поток без курсора, прочитанный до конца пустого состояния (retry и блок курсора): дальше — новые события."""
        response = self.open_stream()
        self.read_block(response)
        self.assertEqual(self.cursor_block(), self.read_block(response))
        return response

    def read_block(self, response):
        """Строки одного сообщения потока до пустой строки."""
        lines = []
        while (line := response.readline()) != b"\n":
            if not line:
                raise AssertionError(f"поток закрыт посреди сообщения, прочитано: {lines}")
            lines.append(line.decode().rstrip("\n"))
        return lines

    def read_until_ping(self, response):
        """Сообщения потока до первого пинга, каждое — список строк."""
        blocks = []
        while (block := self.read_block(response)) != [": ping"]:
            blocks.append(block)
        return blocks

    def block(self, event):
        """Сообщение потока, которым сервер отдаёт событие журнала."""
        data = json.dumps(event.data, ensure_ascii=False)
        return [f"id: {self.store.epoch}:{event.n}", f"event: {event.type}", f"data: {data}"]

    def cursor_block(self):
        """Блок с одним id после текущего состояния: курсор клиента — последний номер журнала."""
        return [f"id: {self.store.epoch}:{self.store.last_number()}"]

    def journal(self, *types):
        """События журнала заданных типов по порядку."""
        return [event for event in self.store.events_after(0) if event.type in types]


class StreamStartTest(EventsTestCase):
    def test_first_line_is_retry_and_headers_are_of_event_stream(self):
        response = self.open_stream()

        self.assertEqual(200, response.status)
        self.assertEqual("text/event-stream; charset=utf-8", response.headers["Content-Type"])
        self.assertEqual("no-cache", response.headers["Cache-Control"])
        self.assertEqual("close", response.headers["Connection"])
        self.assertIsNone(response.headers["Content-Length"])
        self.assertEqual(b"retry: 3000\n", response.readline())

    def test_without_cursor_gives_active_sessions_only(self):
        """Сообщения в текущее состояние не входят: клиент берёт их постранично (К6)."""
        self.store.open_session("s1", "/p", "claude-code")
        self.store.add_message("s1", "reply", "привет")
        self.store.open_session("s2", "/q", "opencode")
        self.store.close_session("s2")
        self.store.select_session("s1")
        response = self.open_stream()
        self.read_block(response)

        blocks = self.read_until_ping(response)

        opened = self.journal("session.opened")[0]
        self.assertEqual([self.block(opened), self.cursor_block()], blocks)

    def test_cursor_after_state_replays_nothing_older_on_reconnect(self):
        self.store.open_session("s1", "/p", "claude-code")
        self.store.add_message("s1", "reply", "раз")
        self.store.select_session("s1")
        first = self.open_stream()
        self.read_block(first)
        cursor = self.read_until_ping(first)[-1][0].removeprefix("id: ")

        second = self.open_stream(cursor)
        self.read_block(second)

        self.assertEqual([], self.read_until_ping(second))

    def test_client_gone_ends_stream_after_next_write_quietly(self):
        before = set(threading.enumerate())
        response = self.open_stream()
        self.read_block(response)
        streams = set(threading.enumerate()) - before
        errors = io.StringIO()

        with contextlib.redirect_stderr(errors):
            response.close()
            for thread in streams:
                thread.join(timeout=2)

        self.assertEqual([], [thread for thread in streams if thread.is_alive()])
        self.assertEqual("", errors.getvalue())

    def test_failure_after_start_is_logged_and_ends_stream_without_second_response(self):
        def broken(*_args):
            raise RuntimeError("сбой хранилища")

        errors = io.StringIO()

        with unittest.mock.patch.object(self.store, "wait_after", broken), contextlib.redirect_stderr(errors):
            response = self.open_stream()
            self.read_block(response)
            self.read_block(response)
            rest = response.read()

        self.assertEqual(b"", rest)
        self.assertIn("сбой хранилища", errors.getvalue())


class LiveTest(EventsTestCase):
    def test_posted_message_reaches_open_stream_within_a_second(self):
        self.server.ping_interval = 5
        response = self.open_live()

        started = time.monotonic()
        status, answer, _ = self.request("POST", "/sessions/s1/messages", {"text": "сейчас", "kind": "question"})
        blocks = [self.read_block(response), self.read_block(response)]

        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(201, status)
        self.assertEqual([self.block(event) for event in self.store.events_after(0)], blocks)
        self.assertEqual(f"id: {self.store.epoch}:{answer['id']}", blocks[1][0])
        self.assertNotIn("text", json.loads(blocks[1][2].removeprefix("data: ")))

    def test_ping_comes_when_nothing_happens(self):
        response = self.open_live()

        self.assertEqual([": ping"], self.read_block(response))

    def test_two_clients_with_different_cursors_get_each_their_own_events(self):
        self.store.open_session("s1", "/p", "opencode")
        first_number = self.store.add_message("s1", "reply", "раз")
        self.store.add_message("s1", "reply", "два")
        journal = self.store.events_after(0)
        early = self.open_stream(f"{self.store.epoch}:0")
        late = self.open_stream(f"{self.store.epoch}:{first_number}")
        self.read_block(early)
        self.read_block(late)

        early_blocks = self.read_until_ping(early)
        late_blocks = self.read_until_ping(late)
        self.request("POST", "/sessions/s1/messages", {"text": "три", "kind": "reply"})
        newest = self.block(self.store.events_after(journal[-1].n)[0])

        self.assertEqual([self.block(event) for event in journal], early_blocks)
        self.assertEqual([self.block(journal[-1])], late_blocks)
        self.assertEqual(newest, self.read_block(early))
        self.assertEqual(newest, self.read_block(late))

    def test_k2_routes_answer_while_a_stream_is_open(self):
        self.server.ping_interval = 5
        response = self.open_stream()
        self.read_block(response)

        started = time.monotonic()
        statuses = [
            self.request("POST", "/sessions", {"session_id": "s1", "cwd": "/p", "harness": "h"})[0],
            self.request("POST", "/sessions/s1/select")[0],
            self.request("DELETE", "/sessions/s1")[0],
        ]

        self.assertEqual([201, 204, 204], statuses)
        self.assertLess(time.monotonic() - started, 1)


class CursorTest(EventsTestCase):
    def fill_journal(self):
        self.store.open_session("s1", "/p", "claude-code")
        self.store.add_message("s1", "reply", "раз")
        self.store.open_session("s2", "/q", "opencode")
        self.store.select_session("s1")
        self.store.close_session("s2")
        return self.store.events_after(0)

    def test_own_epoch_gives_exactly_events_after_cursor_in_order(self):
        journal = self.fill_journal()
        response = self.open_stream(f"{self.store.epoch}:{journal[1].n}")
        self.read_block(response)

        blocks = self.read_until_ping(response)

        self.assertEqual([self.block(event) for event in journal[2:]], blocks)

    def test_cursor_at_last_number_gives_nothing_before_ping(self):
        journal = self.fill_journal()
        response = self.open_stream(f"{self.store.epoch}:{journal[-1].n}")
        self.read_block(response)

        self.assertEqual([], self.read_until_ping(response))

    def test_unusable_cursor_gives_reset_then_current_state(self):
        journal = self.fill_journal()
        epoch = self.store.epoch
        cursors = [
            f"{'0' * len(epoch)}:1",
            f"{epoch}:{journal[-1].n + 1}",
            "мусор".encode(),
            f"{epoch}:",
            f"{epoch}:-1",
            f"{epoch}:x1",
            f"{epoch}:\N{SUPERSCRIPT TWO}",
            "",
        ]
        state = [self.block(event) for event in self.store.state()[0]]
        for cursor in cursors:
            with self.subTest(cursor=cursor):
                response = self.open_stream(cursor)
                self.read_block(response)

                blocks = self.read_until_ping(response)

                self.assertEqual([["event: stream.reset", "data: {}"], *state, self.cursor_block()], blocks)


class StopTest(EventsTestCase):
    PING_INTERVAL = 5

    def test_server_close_ends_open_streams_at_once_and_quietly(self):
        before = set(threading.enumerate())
        response = self.open_live()
        streams = set(threading.enumerate()) - before
        errors = io.StringIO()

        started = time.monotonic()
        with contextlib.redirect_stderr(errors):
            self.server.shutdown()
            self.server.server_close()
            self.store.close()
            time.sleep(0.1)

        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual([], [thread for thread in streams if thread.is_alive()])
        self.assertEqual("", errors.getvalue())
        self.assertEqual(b"", response.readline())

    def test_server_close_ends_stream_of_client_that_never_reads(self):
        # текста в событиях нет: размер событию даёт длинный session_id
        session_id = "x" * 1_000_000
        self.store.open_session(session_id, "/p", "opencode")
        stalled = socket.create_connection(self.server.server_address)
        self.addCleanup(stalled.close)
        stalled.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        stalled.sendall(b"GET /events HTTP/1.1\r\nHost: x\r\n\r\n")
        # больше, чем вместят буферы сокетов: запись потока событий встаёт
        for _ in range(16):
            self.store.add_message(session_id, "reply", "x")
        time.sleep(0.5)
        self.server.shutdown()
        closing = threading.Thread(target=self.server.server_close, daemon=True)

        closing.start()
        closing.join(timeout=1)

        stuck = closing.is_alive()
        stalled.close()
        closing.join()
        self.assertFalse(stuck, "server_close ждёт поток, который пишет клиенту, не читающему поток")

    def test_stream_requested_during_stop_does_not_touch_the_store(self):
        self.server.stopping = True
        self.store.close()
        errors = io.StringIO()

        with contextlib.redirect_stderr(errors):
            status, answer, _ = self.request("GET", "/events")

        self.assertEqual(503, status)
        self.assertTrue(answer["error"])
        self.assertEqual("", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
