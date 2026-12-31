import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import http.server
import socket
import threading
import time
import unittest
from dataclasses import dataclass, field

from tts_player.sse_client import EventStream, ServerEvent

HOLD = "hold"  # шаг сценария: молчать, пока заглушка не остановлена
WATCHDOG = 5.0


@dataclass
class Script:
    """Один ответ заглушки: код, пауза до заголовков и шаги тела — байты, секунды сна или HOLD."""
    steps: list = field(default_factory=list)
    status: int = 200
    delay: float = 0.0


class StubHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        stub = self.server
        stub.requests.append({"path": self.path, "headers": dict(self.headers), "at": time.monotonic()})
        script = stub.next_script()
        if stub.stopped.wait(script.delay):
            return
        self.send_response(script.status)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        for step in script.steps:
            if step == HOLD:
                stub.stopped.wait(WATCHDOG)
            elif isinstance(step, float):
                time.sleep(step)
            else:
                self.wfile.write(step)
                self.wfile.flush()

    def log_message(self, *args) -> None:
        pass


class StubServer(http.server.ThreadingHTTPServer):
    """Заглушка сервера К3: i-й запрос получает i-й сценарий, после последнего — пустой ответ 200."""
    daemon_threads = True

    def __init__(self, scripts: list[Script]) -> None:
        super().__init__(("127.0.0.1", 0), StubHandler)
        self.scripts = list(scripts)
        self.requests: list[dict] = []
        self.stopped = threading.Event()
        self.lock = threading.Lock()

    def next_script(self) -> Script:
        with self.lock:
            return self.scripts.pop(0) if self.scripts else Script()

    def handle_error(self, request, client_address) -> None:
        pass  # клиент оборвал соединение посреди сценария

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


def free_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


def blackholed_url(test: unittest.TestCase) -> str:
    """Адрес, подключение к которому висит: очередь входящих полна, ядро отбрасывает новые SYN."""
    server = socket.socket()
    test.addCleanup(server.close)
    server.bind(("127.0.0.1", 0))
    server.listen(0)
    port = server.getsockname()[1]
    for _ in range(8):
        filler = socket.socket()
        test.addCleanup(filler.close)
        filler.setblocking(False)
        filler.connect_ex(("127.0.0.1", port))
    time.sleep(0.2)
    return f"http://127.0.0.1:{port}"


def frame(event_id: str | None, event_type: str, data: str) -> bytes:
    lines = [f"id: {event_id}"] if event_id is not None else []
    return ("\n".join([*lines, f"event: {event_type}", f"data: {data}"]) + "\n\n").encode()


class EventStreamTest(unittest.TestCase):
    def serve(self, *scripts: Script) -> StubServer:
        stub = StubServer(list(scripts))
        threading.Thread(target=stub.serve_forever, daemon=True).start()

        def close() -> None:
            stub.stopped.set()
            stub.shutdown()
            stub.server_close()

        self.addCleanup(close)
        return stub

    def collect(self, stream: EventStream, count: int) -> list[ServerEvent]:
        """События потока, пока их не станет count; сторожевой таймер кончает ожидание."""
        stop = threading.Event()
        watchdog = threading.Timer(WATCHDOG, stop.set)
        watchdog.start()
        self.addCleanup(watchdog.cancel)
        events = []
        for event in stream.follow(stop):
            events.append(event)
            if len(events) >= count:
                stop.set()
        return events

    def test_block_with_only_id_moves_cursor_and_calls_on_cursor_block(self) -> None:
        stub = self.serve(Script([b"id: e:5\n\n", b'id: e:6\nevent: session.selected\ndata: {"session_id": "a"}\n\n']))
        blocks = []
        stream = EventStream(stub.url, on_cursor_block=blocks.append)
        events = self.collect(stream, 1)
        self.assertEqual(["e:6"], [event.id for event in events])
        self.assertEqual(["e:5"], blocks)

    def test_events_arrive_with_id_type_and_parsed_data_and_ping_is_skipped(self) -> None:
        stub = self.serve(Script([
            b"retry: 3000\n\n",
            b": ping\n\n",
            frame("e:1", "session.opened", '{"id": "s1", "cwd": "/tmp"}'),
            b": ping\n\n",
            frame("e:2", "message.created", '{"id": 7, "text": "привет"}'),
        ]))

        events = self.collect(EventStream(stub.url), 2)

        self.assertEqual([
            ServerEvent("e:1", "session.opened", {"id": "s1", "cwd": "/tmp"}),
            ServerEvent("e:2", "message.created", {"id": 7, "text": "привет"}),
        ], events)

    def test_data_lines_are_joined_with_newline(self) -> None:
        stub = self.serve(Script([b'id: e:1\nevent: message.created\ndata: {"id": 1,\ndata: "text": "a"}\n\n']))

        events = self.collect(EventStream(stub.url), 1)

        self.assertEqual([ServerEvent("e:1", "message.created", {"id": 1, "text": "a"})], events)

    def test_reconnect_after_drop_sends_last_event_id(self) -> None:
        stub = self.serve(
            Script([b"retry: 50\n\n", frame("e:1", "session.opened", "{}"), frame("e:2", "session.closed", "{}")]),
            Script([frame("e:3", "session.selected", "{}")]),
        )

        events = self.collect(EventStream(stub.url), 3)

        self.assertEqual(["e:1", "e:2", "e:3"], [event.id for event in events])
        self.assertEqual(2, len(stub.requests))
        self.assertNotIn("Last-Event-ID", stub.requests[0]["headers"])
        self.assertEqual("e:2", stub.requests[1]["headers"]["Last-Event-ID"])
        self.assertEqual("/events", stub.requests[1]["path"])

    def test_given_last_event_id_is_sent_on_first_connect(self) -> None:
        stub = self.serve(Script([frame("e:6", "session.closed", "{}")]))

        self.collect(EventStream(stub.url, "e:5"), 1)

        self.assertEqual("e:5", stub.requests[0]["headers"]["Last-Event-ID"])

    def test_retry_field_sets_pause_before_reconnect(self) -> None:
        stub = self.serve(Script([b"retry: 500\n\n", frame("e:1", "session.opened", "{}")]),
                          Script([frame("e:2", "session.closed", "{}")]))
        stream = EventStream(stub.url)

        self.collect(stream, 2)

        self.assertEqual(500, stream.retry_ms)
        gap = stub.requests[1]["at"] - stub.requests[0]["at"]
        self.assertGreaterEqual(gap, 0.5)
        self.assertLess(gap, 1.5)

    def test_on_online_true_while_stream_open_false_after_it_ends(self) -> None:
        stub = self.serve(Script([frame("e:1", "session.opened", "{}")]), Script(status=503), Script([HOLD]))
        seen: list[bool] = []
        stream = EventStream(stub.url, on_online=seen.append)
        stream.retry_ms = 50
        with self.assertLogs("tts_player.sse_client", level="WARNING"):
            stop = threading.Event()
            worker = threading.Thread(target=lambda: list(stream.follow(stop)))
            worker.start()
            deadline = time.monotonic() + WATCHDOG
            while len(stub.requests) < 3 and time.monotonic() < deadline:
                time.sleep(0.02)
            time.sleep(0.1)
            self.assertEqual([True, False, True], seen, "ответ 503 онлайн не даёт")
            stop.set()
            worker.join(WATCHDOG)
        self.assertEqual([True, False, True, False], seen)

    def test_retry_default_is_3000(self) -> None:
        self.assertEqual(3000, EventStream("http://127.0.0.1:1").retry_ms)

    def test_unknown_type_and_broken_json_are_skipped_with_log(self) -> None:
        stub = self.serve(Script([
            frame("e:1", "session.exploded", "{}"),
            frame("e:2", "message.created", "{not json"),
            frame("e:3", "message.created", "[1, 2]"),
            frame("e:4", "session.closed", "{}"),
        ]))

        with self.assertLogs("tts_player.sse_client", level="WARNING") as logs:
            events = self.collect(EventStream(stub.url), 1)

        self.assertEqual(["e:4"], [event.id for event in events])
        self.assertEqual(3, len(logs.records))

    def test_skipped_event_does_not_move_cursor(self) -> None:
        stub = self.serve(Script([b"retry: 50\n\n", frame("e:1", "session.opened", "{}"),
                                  frame("e:2", "session.exploded", "{}")]),
                          Script([frame("e:3", "session.closed", "{}")]))
        stream = EventStream(stub.url)

        with self.assertLogs("tts_player.sse_client", level="WARNING"):
            self.collect(stream, 2)

        self.assertEqual("e:1", stub.requests[1]["headers"]["Last-Event-ID"])

    def test_non_200_response_is_retried_without_exception(self) -> None:
        stub = self.serve(Script([b"retry: 50\n\n"], status=503),
                          Script([frame("e:1", "session.opened", "{}")]))

        with self.assertLogs("tts_player.sse_client", level="WARNING"):
            events = self.collect(EventStream(stub.url), 1)

        self.assertEqual(["e:1"], [event.id for event in events])
        self.assertEqual(2, len(stub.requests))

    def test_unavailable_server_is_retried_and_stop_ends_iteration_fast(self) -> None:
        stream = EventStream(free_url())
        stream.retry_ms = 30000
        stop = threading.Event()
        worker = threading.Thread(target=lambda: list(stream.follow(stop)))
        with self.assertLogs("tts_player.sse_client", level="WARNING") as logs:
            worker.start()
            time.sleep(0.3)
            self.assertTrue(worker.is_alive())

            started = time.monotonic()
            stop.set()
            worker.join(WATCHDOG)

        self.assertEqual(1, len(logs.records))

        self.assertFalse(worker.is_alive())
        self.assertLess(time.monotonic() - started, 1.0)

    def test_stop_ends_iteration_fast_while_connecting(self) -> None:
        stream = EventStream(blackholed_url(self))
        stop = threading.Event()
        worker = threading.Thread(target=lambda: list(stream.follow(stop)))
        worker.start()
        time.sleep(0.3)

        started = time.monotonic()
        stop.set()
        worker.join(WATCHDOG)

        self.assertFalse(worker.is_alive())
        self.assertLess(time.monotonic() - started, 1.0)

    def test_connect_longer_than_read_timeout_is_reported(self) -> None:
        stream = EventStream(blackholed_url(self), read_timeout=0.3)
        stream.retry_ms = 30000
        stop = threading.Event()
        worker = threading.Thread(target=lambda: list(stream.follow(stop)))
        self.addCleanup(worker.join, WATCHDOG)
        self.addCleanup(stop.set)

        with self.assertLogs("tts_player.sse_client", level="WARNING") as logs:
            worker.start()
            time.sleep(0.8)

        self.assertEqual(1, len(logs.records))
        self.assertIn("TimeoutError", logs.output[0])

    def test_stop_ends_iteration_fast_while_waiting_for_data(self) -> None:
        stub = self.serve(Script([frame("e:1", "session.opened", "{}"), HOLD]))
        self.assert_stop_is_fast(stub)

    def test_stop_ends_iteration_fast_while_waiting_for_headers(self) -> None:
        stub = self.serve(Script(delay=WATCHDOG))
        self.assert_stop_is_fast(stub)

    def assert_stop_is_fast(self, stub: StubServer) -> None:
        stream = EventStream(stub.url)
        stop = threading.Event()
        worker = threading.Thread(target=lambda: list(stream.follow(stop)))
        worker.start()
        deadline = time.monotonic() + WATCHDOG
        while not stub.requests and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.2)

        started = time.monotonic()
        stop.set()
        worker.join(WATCHDOG)

        self.assertFalse(worker.is_alive())
        self.assertLess(time.monotonic() - started, 1.0)

    def test_silence_longer_than_read_timeout_reconnects(self) -> None:
        stub = self.serve(Script([b"retry: 50\n\n", frame("e:1", "session.opened", "{}"), HOLD]),
                          Script([frame("e:2", "session.closed", "{}")]))

        with self.assertLogs("tts_player.sse_client", level="WARNING"):
            events = self.collect(EventStream(stub.url, read_timeout=0.5), 2)

        self.assertEqual(["e:1", "e:2"], [event.id for event in events])
        self.assertEqual("e:1", stub.requests[1]["headers"]["Last-Event-ID"])

    def test_repeated_silent_connections_are_reported_once(self) -> None:
        silent = [Script([b"retry: 50\n\n", HOLD]) for _ in range(3)]
        stub = self.serve(*silent, Script([frame("e:1", "session.opened", "{}")]))

        with self.assertLogs("tts_player.sse_client", level="WARNING") as logs:
            events = self.collect(EventStream(stub.url, read_timeout=0.3), 1)

        self.assertEqual(["e:1"], [event.id for event in events])
        self.assertEqual(1, len(logs.records))

    def test_stream_closed_by_server_is_logged_at_info(self) -> None:
        stub = self.serve(Script([b"retry: 50\n\n", frame("e:1", "session.opened", "{}")]),
                          Script([frame("e:2", "session.closed", "{}")]))

        with self.assertLogs("tts_player.sse_client", level="INFO") as logs:
            self.collect(EventStream(stub.url), 2)

        self.assertEqual(["INFO"], [record.levelname for record in logs.records])
        self.assertIn("закрыл поток", logs.output[0])

    def test_ping_keeps_connection_within_read_timeout(self) -> None:
        stub = self.serve(Script([b": ping\n\n", 0.3, b": ping\n\n", 0.3, frame("e:1", "session.opened", "{}")]))

        events = self.collect(EventStream(stub.url, read_timeout=0.5), 1)

        self.assertEqual(["e:1"], [event.id for event in events])
        self.assertEqual(1, len(stub.requests))

    def test_stream_reset_has_no_id_and_keeps_cursor(self) -> None:
        stub = self.serve(Script([b"retry: 50\n\n", frame("e:1", "session.opened", "{}"),
                                  frame(None, "stream.reset", "{}")]),
                          Script([frame("e:2", "session.closed", "{}")]))
        stream = EventStream(stub.url)

        events = self.collect(stream, 3)

        self.assertEqual([None], [event.id for event in events if event.type == "stream.reset"])
        self.assertEqual("e:1", stub.requests[1]["headers"]["Last-Event-ID"])
        self.assertEqual("e:2", stream.last_event_id)

    def test_block_with_only_id_moves_cursor_without_event(self) -> None:
        stub = self.serve(Script([b"retry: 50\n\n", frame("e:1", "session.opened", "{}"), b"id: e:5\n\n"]),
                          Script([frame("e:6", "session.closed", "{}")]))
        stream = EventStream(stub.url)

        events = self.collect(stream, 2)

        self.assertEqual(["e:1", "e:6"], [event.id for event in events])
        self.assertEqual("e:5", stub.requests[1]["headers"]["Last-Event-ID"])

    def test_crlf_and_split_chunks_are_parsed(self) -> None:
        stub = self.serve(Script([b"id: e:1\r\nevent: sess", 0.05, b"ion.opened\r\ndata: {\"a\": \"\xd0",
                                  0.05, b"\xbf\"}\r\n\r\n"]))

        events = self.collect(EventStream(stub.url), 1)

        self.assertEqual([ServerEvent("e:1", "session.opened", {"a": "п"})], events)

    def test_non_http_url_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            EventStream("https://example.com")

    def test_url_with_path_is_refused(self) -> None:
        for url in ("http://127.0.0.1:8737/prefix", "http://127.0.0.1:8737/prefix/", "http://127.0.0.1:8737/?a=1"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                EventStream(url)

    def test_url_with_trailing_slash_is_accepted(self) -> None:
        self.assertEqual(8737, EventStream("http://127.0.0.1:8737/").port)


if __name__ == "__main__":
    unittest.main()
