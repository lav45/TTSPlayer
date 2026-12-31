import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import http.server
import json
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

from gi.repository import GLib

from tts_player.atomic_json import write_json
from tts_player.server_api import MessageInfo, SessionInfo
from tts_player.server_feed import ServerFeed

HOLD = "hold"  # шаг сценария потока: молчать, пока заглушка не остановлена
WATCHDOG = 5.0


class StubHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        stub = self.server
        stub.requests.append({"path": self.path, "headers": dict(self.headers)})
        if self.path == "/events":
            self.stream(stub.next_script())
            return
        if self.path in stub.held_paths:  # ответ задержан до остановки заглушки: запрос «в полёте»
            stub.stopped.wait(WATCHDOG)
        status, body = stub.routes.get(self.path, (404, '{"error": "нет"}'.encode()))
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def stream(self, steps: list) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        for step in steps:
            if step == HOLD:
                self.server.stopped.wait(WATCHDOG)
            elif isinstance(step, threading.Event):  # шаг-ворота: поток ждёт, пока тест их не откроет
                step.wait(WATCHDOG)
            else:
                self.wfile.write(step)
                self.wfile.flush()

    def log_message(self, *args) -> None:
        pass


class StubServer(http.server.ThreadingHTTPServer):
    """Сервер К3 и К6 в процессе теста: i-е подключение к /events получает i-й сценарий, остальные пути — routes."""
    daemon_threads = True

    def __init__(self, scripts: list[list]) -> None:
        super().__init__(("127.0.0.1", 0), StubHandler)
        self.scripts = list(scripts)
        self.routes: dict[str, tuple[int, bytes]] = {}
        self.requests: list[dict] = []
        self.held_paths: set[str] = set()
        self.stopped = threading.Event()
        self.lock = threading.Lock()

    def next_script(self) -> list:
        with self.lock:
            return self.scripts.pop(0) if self.scripts else [HOLD]

    def route(self, path: str, body, status: int = 200) -> None:
        self.routes[path] = (status, json.dumps(body).encode())

    def handle_error(self, request, client_address) -> None:
        pass  # клиент оборвал соединение посреди сценария

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def paths(self) -> list[str]:
        return [request["path"] for request in self.requests]


def block(event_id: str | None, event: str | None = None, data: dict | None = None) -> bytes:
    lines = ([f"id: {event_id}"] if event_id else []) + ([f"event: {event}"] if event else [])
    lines += [f"data: {json.dumps(data)}"] if data is not None else []
    return ("\n".join(lines) + "\n\n").encode()


class RecordingPort:
    """FeedPort: каждый вызов — кортеж (метод, аргументы...) в порядке прихода; server_online — отдельно, в online."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.online: list[tuple[str, bool]] = []

    def server_online(self, server: str, online: bool) -> None:
        self.online.append((server, online))

    def __getattr__(self, name: str):
        return lambda *args: self.calls.append((name, *args))


def session_json(session_id: str) -> dict:
    return {"session_id": session_id, "cwd": f"/work/{session_id}", "harness": "claude-code", "at": "2026-12-19T10:00:00+01:00"}


def session(session_id: str) -> SessionInfo:
    return SessionInfo(session_id, f"/work/{session_id}", "claude-code", "2026-12-19T10:00:00+01:00")


class ServerFeedTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.port = RecordingPort()
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.cursors = Path(state.name) / "player" / "feed-cursors.json"  # каталога файла ещё нет: источник создаёт его

    def serve(self, scripts: list[list]) -> StubServer:
        stub = StubServer(scripts)
        thread = threading.Thread(target=stub.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(stub.server_close)
        self.addCleanup(stub.shutdown)
        self.addCleanup(stub.stopped.set)
        return stub

    def start_feed(self, servers: list[str]) -> ServerFeed:
        feed = ServerFeed(servers, self.port, self.cursors)
        self.addCleanup(feed.stop)
        return feed

    def wait_for(self, condition, what: str) -> None:
        """Крутит главный цикл GLib, пока условие не выполнится: вызовы источника приходят в нём."""
        context = GLib.MainContext.default()
        deadline = time.monotonic() + WATCHDOG
        while not condition():
            if time.monotonic() > deadline:
                self.fail(f"не дождались: {what}; вызовы: {self.port.calls}")
            context.iteration(False)
            time.sleep(0.005)

    def wait_for_calls(self, count: int) -> None:
        self.wait_for(lambda: len(self.port.calls) >= count, f"{count} вызовов")

    def wait_for_queued_delivery(self) -> None:
        """Ждёт вызов ядра в очереди главного цикла, сам цикл не крутя."""
        context = GLib.MainContext.default()
        deadline = time.monotonic() + WATCHDOG
        while not context.pending():
            if time.monotonic() > deadline:
                self.fail("вызов ядра в очередь цикла не встал")
            time.sleep(0.005)

    @staticmethod
    def drain_main_loop() -> None:
        context = GLib.MainContext.default()
        while context.iteration(False):
            pass


class EventsTest(ServerFeedTestCase):
    def test_first_connection_lists_sessions_then_follows_stream_after_state(self) -> None:
        stub = self.serve([[block("e:3", "session.opened", session_json("a")), block("e:4", "session.opened", session_json("b")),
                            block("e:5"), block("e:6", "message.created",
                                                 {"id": 7, "session_id": "a", "kind": "reply", "at": "t"})]])
        stub.route("/sessions", [session_json("a"), session_json("b")])
        self.start_feed([stub.url])
        self.wait_for_calls(3)
        self.assertEqual([("session_opened", stub.url, session("a")), ("session_opened", stub.url, session("b")),
                          ("message_created", stub.url, "a", MessageInfo(7, "reply", "t"))], self.port.calls)
        self.assertEqual(["/sessions", "/events"], stub.paths())
        self.assertNotIn("Last-Event-ID", stub.requests[1]["headers"])

    def test_cursor_survives_restart_and_resumes_without_listing_sessions(self) -> None:
        stub = self.serve([[block("e:5"), block("e:6", "session.selected", {"session_id": "a"})],
                           [block("e:7", "session.closed", {"session_id": "a"})]])
        stub.route("/sessions", [session_json("a")])
        feed = self.start_feed([stub.url])
        self.wait_for_calls(2)
        self.wait_for(lambda: feed.cursors.get(stub.url) == "e:6", "курсор после доставки")
        feed.stop()
        self.assertEqual({stub.url: "e:6"}, json.loads(self.cursors.read_text()))
        self.port.calls.clear()
        self.start_feed([stub.url])
        self.wait_for_calls(1)
        self.assertEqual([("session_closed", stub.url, "a")], self.port.calls)
        self.assertEqual(["/sessions", "/events", "/events"], stub.paths())
        self.assertEqual("e:6", stub.requests[2]["headers"]["Last-Event-ID"])

    def test_stream_reset_forgets_server_and_lists_sessions_again(self) -> None:
        stub = self.serve([[block("e:4", "session.opened", session_json("a")), block("e:5"),
                            block(None, "stream.reset", {}),
                            block("f:1", "session.opened", session_json("a")), block("f:2")]])
        stub.route("/sessions", [session_json("a")])
        self.start_feed([stub.url])
        self.wait_for_calls(3)
        self.wait_for(lambda: stub.paths().count("/sessions") == 2, "второй GET /sessions")
        self.assertEqual([("session_opened", stub.url, session("a")), ("server_reset", stub.url, True),
                          ("session_opened", stub.url, session("a"))], self.port.calls)

    def test_stream_reset_of_same_epoch_says_epoch_did_not_change(self) -> None:
        """Испорченный курсор своей эпохи: stream.reset, но хранилище то же — номера прослушанного у ядра верны.
        Эпоху сервер называет первым id после сброса; до него вызовов ядра нет: сброс идёт раньше состояния."""
        stub = self.serve([[block("e:4", "session.opened", session_json("a")), block("e:5"),
                            block(None, "stream.reset", {}),
                            block(None, "session.opened", session_json("b")), block("e:7")]])
        stub.route("/sessions", [session_json("a")])
        self.start_feed([stub.url])
        self.wait_for_calls(5)
        self.assertEqual([("session_opened", stub.url, session("a")), ("server_reset", stub.url, False),
                          ("session_opened", stub.url, session("a")), ("session_opened", stub.url, session("b")),
                          ("session_closed", stub.url, "a")], self.port.calls)

    def test_epoch_of_saved_cursor_is_compared_after_restart(self) -> None:
        stub = self.serve([[block(None, "stream.reset", {}), block("g:1")]])
        stub.route("/sessions", [])
        self.cursors.parent.mkdir(parents=True)
        self.cursors.write_text(json.dumps({stub.url: "e:9"}))
        self.start_feed([stub.url])
        self.wait_for_calls(1)
        self.assertEqual([("server_reset", stub.url, True)], self.port.calls)


def page_json(ids: list[int], iterator: str | None, prev_iterator: str | None, done: bool) -> dict:
    return {"data": [{"id": number, "kind": "reply", "at": "t"} for number in ids],
            "iterator": iterator, "prevIterator": prev_iterator, "done": done}


def infos(ids: list[int]) -> list[MessageInfo]:
    return [MessageInfo(number, "reply", "t") for number in ids]


class OlderTest(ServerFeedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.stub = self.serve([[block("e:4", "session.opened", session_json("a")), block("e:5"), HOLD]])
        self.stub.route("/sessions", [session_json("a")])
        self.feed = self.start_feed([self.stub.url])
        self.wait_for_calls(1)
        self.port.calls.clear()

    def test_older_pages_go_from_newest_back_until_done(self) -> None:
        self.stub.route("/sessions/a/messages", page_json([8, 9, 10], "10", "-8", False))
        self.stub.route("/sessions/a/messages?iterator=-8", page_json([6, 7], "7", None, True))
        self.feed.older(self.stub.url, "a")
        self.wait_for_calls(1)
        self.feed.older(self.stub.url, "a")
        self.wait_for_calls(2)
        self.assertEqual([("messages_listed", self.stub.url, "a", infos([8, 9, 10]), False),
                          ("messages_listed", self.stub.url, "a", infos([6, 7]), True)], self.port.calls)
        self.feed.older(self.stub.url, "a")
        self.wait_for_calls(3)
        self.assertEqual(("messages_listed", self.stub.url, "a", [], True), self.port.calls[2])
        requested = [path for path in self.stub.paths() if path.startswith("/sessions/a/messages")]
        self.assertEqual(["/sessions/a/messages", "/sessions/a/messages?iterator=-8"], requested)  # третий — без запроса

    def test_forget_older_starts_again_from_newest_page(self) -> None:
        """Ядро закрыло папку и срезало подгруженное: следующее листание — снова с самой новой страницы."""
        self.stub.route("/sessions/a/messages", page_json([8, 9, 10], "10", "-8", True))
        self.feed.older(self.stub.url, "a")
        self.wait_for_calls(1)
        self.feed.forget_older(self.stub.url, "a")
        self.feed.older(self.stub.url, "a")
        self.wait_for_calls(2)
        self.assertEqual(("messages_listed", self.stub.url, "a", infos([8, 9, 10]), True), self.port.calls[1])
        requested = [path for path in self.stub.paths() if path.startswith("/sessions/a/messages")]
        self.assertEqual(["/sessions/a/messages"] * 2, requested)


class FetchTextTest(ServerFeedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.stub = self.serve([[block("e:5"), HOLD]])
        self.stub.route("/sessions", [])
        self.feed = self.start_feed([self.stub.url])
        self.texts: list = []

    def test_fetch_text_gives_text_or_none_for_missing_message(self) -> None:
        self.stub.route("/sessions/a/messages/7",
                        {"id": 7, "session_id": "a", "kind": "reply", "text": "Привет", "at": "t"})
        self.feed.fetch_text(self.stub.url, "a", 7, self.texts.append)
        self.feed.fetch_text(self.stub.url, "a", 8, self.texts.append)
        self.wait_for(lambda: len(self.texts) == 2, "два ответа")
        self.assertCountEqual(["Привет", None], self.texts)

    def test_fetch_text_without_connection_gives_none(self) -> None:
        self.stub.shutdown()
        self.stub.server_close()
        with self.assertLogs("tts_player.server_feed", "WARNING"):
            self.feed.fetch_text(self.stub.url, "a", 7, self.texts.append)
            self.wait_for(lambda: self.texts, "ответ без связи")
        self.assertEqual([None], self.texts)


class ServersTest(ServerFeedTestCase):
    def test_unreachable_server_is_retried_and_does_not_block_the_other(self) -> None:
        down = self.serve([])
        down.route("/sessions", {"error": "занят"}, 503)
        up = self.serve([[block("e:1"), block("e:2", "session.selected", {"session_id": "b"}), HOLD]])
        up.route("/sessions", [])
        with (unittest.mock.patch("tts_player.server_feed.SYNC_RETRY_SECONDS", 0.05),
              self.assertLogs("tts_player.server_feed", "WARNING") as logs):
            self.start_feed([down.url, up.url])
            self.wait_for(lambda: self.port.calls == [("session_selected", up.url, "b")], "события второго сервера")
            self.wait_for(lambda: down.paths().count("/sessions") >= 2, "повтор GET /sessions")
            down.route("/sessions", [session_json("a")])
            self.wait_for(lambda: ("session_opened", down.url, session("a")) in self.port.calls, "сессии после повтора")
        self.assertEqual(1, len(logs.records), "неудача подряд — одна строка в журнале")

    def test_set_servers_adds_and_removes_servers_on_the_fly(self) -> None:
        first = self.serve([[block("e:0", "session.opened", session_json("a")), block("e:1"), HOLD]])
        first.route("/sessions", [session_json("a")])
        second = self.serve([[block("g:0", "session.opened", session_json("b")), block("g:1"), HOLD]])
        second.route("/sessions", [session_json("b")])
        feed = self.start_feed([first.url])
        self.wait_for_calls(1)
        feed.set_servers([first.url, second.url])
        self.wait_for_calls(2)
        self.wait_for(lambda: feed.cursors.get(second.url) == "g:1", "курсор после состояния")
        feed.set_servers([second.url])
        self.assertEqual([("session_opened", first.url, session("a")), ("session_opened", second.url, session("b")),
                          ("server_reset", first.url, False)], self.port.calls)
        feed.stop()
        self.assertEqual({second.url: "g:1"}, json.loads(self.cursors.read_text()))

    def test_open_stream_is_reported_online_and_removed_server_offline(self) -> None:
        stub = self.serve([[block("e:1"), HOLD]])
        stub.route("/sessions", [])
        feed = self.start_feed([stub.url])
        self.wait_for(lambda: self.port.online == [(stub.url, True)], "онлайн после открытия потока")
        feed.set_servers([])
        self.assertEqual([(stub.url, True), (stub.url, False)], self.port.online)

    def test_stop_ends_all_threads_within_a_second(self) -> None:
        stub = self.serve([[block("e:1"), HOLD]])
        stub.route("/sessions", [])
        with self.assertLogs("tts_player.server_feed", "WARNING"):
            feed = self.start_feed([stub.url, "http://127.0.0.1:9"])
            self.wait_for(lambda: stub.paths() == ["/sessions", "/events"], "подключение")
            time.sleep(0.1)  # недоступный сервер успел отказать и записать строку в журнал
            started = time.monotonic()
            feed.stop()
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertFalse(any(link.thread.is_alive() for link in feed.links.values()))


class DeliveryTest(ServerFeedTestCase):
    def test_event_not_delivered_before_stop_is_replayed_after_restart(self) -> None:
        selected = block("e:1", "session.selected", {"session_id": "a"})
        stub = self.serve([[selected, HOLD], [selected, HOLD]])
        stub.route("/sessions", [])
        self.drain_main_loop()
        feed = self.start_feed([stub.url])
        self.wait_for_queued_delivery()
        feed.stop()
        self.drain_main_loop()
        self.assertEqual([], self.port.calls)
        self.assertFalse(self.cursors.exists(), "курсор не уходит дальше недоставленного")
        self.start_feed([stub.url])
        self.wait_for_calls(1)
        self.assertEqual([("session_selected", stub.url, "a")], self.port.calls)
        self.assertNotIn("Last-Event-ID", stub.requests[-1]["headers"])

    def test_cursor_file_is_written_once_a_second_and_on_stop(self) -> None:
        selected = [block(f"e:{number}", "session.selected", {"session_id": "a"}) for number in range(1, 6)]
        stub = self.serve([[*selected, HOLD]])
        stub.route("/sessions", [])
        writes: list[dict] = []
        real_write = write_json

        def counting_write(path: Path, data: dict) -> None:
            writes.append(dict(data))
            real_write(path, data)

        with unittest.mock.patch("tts_player.server_feed.write_json", counting_write):
            feed = self.start_feed([stub.url])
            self.wait_for_calls(5)
            self.wait_for(lambda: feed.cursors.get(stub.url) == "e:5", "курсор последнего события")
            self.assertEqual([{stub.url: "e:1"}], writes)
            feed.stop()
        self.assertEqual([{stub.url: "e:1"}, {stub.url: "e:5"}], writes)
        self.assertEqual({stub.url: "e:5"}, json.loads(self.cursors.read_text()))

    def test_cursor_after_state_block_is_written_at_once(self) -> None:
        stub = self.serve([[block("e:1", "session.opened", session_json("a")), block("e:2"), HOLD]])
        stub.route("/sessions", [session_json("a")])
        self.start_feed([stub.url])
        self.wait_for(lambda: self.cursors.exists() and json.loads(self.cursors.read_text()) == {stub.url: "e:2"},
                      "курсор после состояния в файле")

    def test_first_connection_closes_listed_sessions_missing_from_state(self) -> None:
        stub = self.serve([[block("e:1", "session.opened", session_json("a")), block("e:2"), HOLD]])
        stub.route("/sessions", [session_json("a"), session_json("b")])
        self.start_feed([stub.url])
        self.wait_for_calls(3)
        self.assertEqual([("session_opened", stub.url, session("a")), ("session_opened", stub.url, session("b")),
                          ("session_closed", stub.url, "b")], self.port.calls)

    def test_events_with_wrong_field_types_are_skipped(self) -> None:
        stub = self.serve([[block("e:1"), block("e:2", "session.selected", {"session_id": 5}),
                            block("e:3", "message.created", {"id": "x", "session_id": "a", "kind": "reply", "at": "t"}),
                            block("e:4", "session.selected", {"session_id": "a"}), HOLD]])
        stub.route("/sessions", [])
        with self.assertLogs("tts_player.server_feed", "WARNING") as logs:
            feed = self.start_feed([stub.url])
            self.wait_for_calls(1)
            self.wait_for(lambda: feed.cursors.get(stub.url) == "e:4", "курсор после пропущенных событий")
        self.assertEqual([("session_selected", stub.url, "a")], self.port.calls)
        self.assertEqual(2, len(logs.records))

    def test_corrupt_cursor_file_starts_from_state(self) -> None:
        self.cursors.parent.mkdir(parents=True)
        self.cursors.write_text("{не json")
        stub = self.serve([[block("e:1"), HOLD]])
        stub.route("/sessions", [])
        with self.assertLogs("tts_player.server_feed", "WARNING"):
            self.start_feed([stub.url])
            self.wait_for(lambda: stub.paths() == ["/sessions", "/events"], "подключение с состояния")
        self.assertNotIn("Last-Event-ID", stub.requests[1]["headers"])


class InFlightTest(ServerFeedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.stub = self.serve([[block("e:1"), HOLD]])
        self.stub.route("/sessions", [])
        self.stub.route("/sessions/a/messages/7", {"id": 7, "session_id": "a", "kind": "reply", "text": "t", "at": "t"})
        self.stub.held_paths.add("/sessions/a/messages/7")
        self.feed = self.start_feed([self.stub.url])
        self.texts: list = []
        self.feed.fetch_text(self.stub.url, "a", 7, self.texts.append)
        self.wait_for(lambda: "/sessions/a/messages/7" in self.stub.paths(), "запрос текста дошёл до сервера")

    def assert_answered_none_once(self) -> None:
        self.wait_for(lambda: self.texts == [None], "ответ None")
        self.stub.stopped.set()  # сервер отвечает, но связи уже нет: второго ответа не будет
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            self.drain_main_loop()
            time.sleep(0.01)
        self.assertEqual([None], self.texts)

    def test_fetch_text_in_flight_gives_none_when_server_is_removed(self) -> None:
        self.feed.set_servers([])
        self.assert_answered_none_once()

    def test_fetch_text_in_flight_gives_none_when_feed_stops(self) -> None:
        self.feed.stop()
        self.assert_answered_none_once()


class PagingTest(ServerFeedTestCase):
    def test_older_on_missing_session_is_done(self) -> None:
        stub = self.serve([[block("e:1"), HOLD]])
        stub.route("/sessions", [])
        feed = self.start_feed([stub.url])
        feed.older(stub.url, "a")
        self.wait_for_calls(1)
        self.assertEqual([("messages_listed", stub.url, "a", [], True)], self.port.calls)

    def test_closing_session_resets_its_paging(self) -> None:
        gate = threading.Event()
        stub = self.serve([[block("e:0", "session.opened", session_json("a")), block("e:1"), gate,
                            block("e:2", "session.closed", {"session_id": "a"}),
                            block("e:3", "session.opened", session_json("a")), HOLD]])
        stub.route("/sessions", [session_json("a")])
        stub.route("/sessions/a/messages", page_json([8, 9], "9", "-8", False))
        stub.route("/sessions/a/messages?iterator=-8", page_json([6, 7], "7", None, True))
        feed = self.start_feed([stub.url])
        self.wait_for_calls(1)
        feed.older(stub.url, "a")
        self.wait_for_calls(2)
        gate.set()
        self.wait_for_calls(4)
        feed.older(stub.url, "a")
        self.wait_for_calls(5)
        requested = [path for path in stub.paths() if path.startswith("/sessions/a/messages")]
        self.assertEqual(["/sessions/a/messages", "/sessions/a/messages"], requested)


if __name__ == "__main__":
    unittest.main()
