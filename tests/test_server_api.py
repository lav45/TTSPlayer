import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import http.server
import json
import socket
import threading
import unittest

from tts_player.server_api import ServerApi, ServerError


class StubHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        stub = self.server
        stub.requests.append(self.path)
        status, body = stub.routes.get(self.path, (404, '{"error": "нет"}'.encode()))
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass


class ServerApiTestCase(unittest.TestCase):
    """Заглушка сервера К6 на http.server в процессе теста: путь запроса -> (код, тело)."""

    def setUp(self) -> None:
        self.stub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
        self.stub.requests = []
        self.stub.routes = {}
        thread = threading.Thread(target=self.stub.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.stub.server_close)
        self.addCleanup(self.stub.shutdown)
        self.api = ServerApi(f"http://127.0.0.1:{self.stub.server_port}", timeout=1.0)

    def route(self, path: str, body, status: int = 200) -> None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.stub.routes[path] = (status, raw)


class SessionsTest(ServerApiTestCase):
    def test_sessions_parse_into_session_info(self) -> None:
        from tts_player.server_api import SessionInfo
        self.route("/sessions", [
            {"session_id": "a", "cwd": "/w", "harness": "claude-code", "at": "2026-12-19T10:00:00Z"},
            {"session_id": "b", "cwd": None, "harness": "opencode", "at": "2026-12-19T11:00:00Z"},
        ])
        self.assertEqual(self.api.sessions(), [
            SessionInfo("a", "/w", "claude-code", "2026-12-19T10:00:00Z"),
            SessionInfo("b", None, "opencode", "2026-12-19T11:00:00Z"),
        ])


PAGE = {
    "data": [{"id": 4, "kind": "assistant", "at": "t4"}, {"id": 5, "kind": "user", "at": "t5"}],
    "iterator": "5",
    "prevIterator": "-4",
    "done": False,
}


class MessagesTest(ServerApiTestCase):
    def test_page_parses_into_page_of_message_info(self) -> None:
        from tts_player.server_api import MessageInfo, Page
        self.route("/sessions/s1/messages", PAGE)
        self.assertEqual(self.api.messages("s1"), Page(
            items=[MessageInfo(4, "assistant", "t4"), MessageInfo(5, "user", "t5")],
            iterator="5", prev_iterator="-4", done=False,
        ))

    def test_page_item_title_is_read_and_missing_one_is_empty(self) -> None:
        from tts_player.server_api import MessageInfo
        self.route("/sessions/s1/messages", {**PAGE, "data": [{"id": 4, "kind": "reply", "at": "t4", "title": "Готово…"},
                                                               {"id": 5, "kind": "reply", "at": "t5"}]})
        self.assertEqual([MessageInfo(4, "reply", "t4", "Готово…"), MessageInfo(5, "reply", "t5", "")],
                         self.api.messages("s1").items)

    def test_page_without_neighbours_has_none_iterators(self) -> None:
        self.route("/sessions/s1/messages", {"data": [], "iterator": None, "prevIterator": None, "done": True})
        page = self.api.messages("s1")
        self.assertEqual((page.items, page.iterator, page.prev_iterator, page.done), ([], None, None, True))

    def test_session_id_is_encoded_in_path(self) -> None:
        self.route("/sessions/a%2Fb%20c/messages", PAGE)
        self.assertIsNotNone(self.api.messages("a/b c"))
        self.assertEqual(self.stub.requests, ["/sessions/a%2Fb%20c/messages"])

    def test_iterator_and_limit_go_as_given(self) -> None:
        self.route("/sessions/s1/messages?limit=3&iterator=-7", PAGE)
        self.assertIsNotNone(self.api.messages("s1", "-7", 3))

    def test_iterator_alone_and_limit_alone(self) -> None:
        self.route("/sessions/s1/messages?iterator=7", PAGE)
        self.route("/sessions/s1/messages?limit=3", PAGE)
        self.api.messages("s1", iterator="7")
        self.api.messages("s1", limit=3)
        self.assertEqual(self.stub.requests, ["/sessions/s1/messages?iterator=7", "/sessions/s1/messages?limit=3"])

    def test_no_session_is_none(self) -> None:
        self.assertIsNone(self.api.messages("none"))


class MessageTest(ServerApiTestCase):
    def test_message_parses_into_message(self) -> None:
        from tts_player.server_api import Message
        self.route("/sessions/a%2Fb/messages/9", {"id": 9, "session_id": "a/b", "kind": "assistant", "text": "Привет", "at": "t"})
        self.assertEqual(self.api.message("a/b", 9), Message(9, "a/b", "assistant", "Привет", "t"))

    def test_no_message_is_none(self) -> None:
        self.assertIsNone(self.api.message("s1", 9))


class ResponseFieldsTest(ServerApiTestCase):
    """Ответ читается по известным полям: лишние сервер вправе добавить, поле не того типа — ошибка с его именем."""

    SESSION = {"session_id": "a", "cwd": "/w", "harness": "claude-code", "at": "t"}
    MESSAGE = {"id": 9, "session_id": "s1", "kind": "assistant", "text": "Привет", "at": "t"}

    def test_extra_fields_are_ignored(self) -> None:
        from tts_player.server_api import Message, MessageInfo, Page, SessionInfo
        self.route("/sessions", [{**self.SESSION, "color": "red"}])
        self.route("/sessions/s1/messages", {
            "data": [{"id": 4, "kind": "assistant", "at": "t4", "size": 3}],
            "iterator": "4", "prevIterator": "-4", "done": False, "total": 1,
        })
        self.route("/sessions/s1/messages/9", {**self.MESSAGE, "voice": "x"})
        self.assertEqual(self.api.sessions(), [SessionInfo("a", "/w", "claude-code", "t")])
        self.assertEqual(self.api.messages("s1"), Page([MessageInfo(4, "assistant", "t4")], "4", "-4", False))
        self.assertEqual(self.api.message("s1", 9), Message(9, "s1", "assistant", "Привет", "t"))

    def test_field_of_wrong_type_is_server_error_naming_the_field(self) -> None:
        wrong = {
            "/sessions": ([{**self.SESSION, "harness": 5}], "harness"),
            "/sessions/s1/messages": ({**PAGE, "data": [{"id": "4", "kind": "assistant", "at": "t4"}]}, "id"),
            "/sessions/s1/messages/9": ({**self.MESSAGE, "text": None}, "text"),
        }
        calls = {
            "/sessions": self.api.sessions,
            "/sessions/s1/messages": lambda: self.api.messages("s1"),
            "/sessions/s1/messages/9": lambda: self.api.message("s1", 9),
        }
        for path, (body, name) in wrong.items():
            self.route(path, body)
            with self.subTest(path=path), self.assertRaisesRegex(ServerError, name):
                calls[path]()

    def test_page_fields_of_wrong_type_are_server_error(self) -> None:
        for name, value in (("iterator", 5), ("prevIterator", 5), ("done", "yes"), ("data", {})):
            self.route("/sessions/s1/messages", {**PAGE, name: value})
            with self.subTest(name=name), self.assertRaisesRegex(ServerError, name):
                self.api.messages("s1")

    def test_boolean_is_not_a_message_number(self) -> None:
        self.route("/sessions/s1/messages", {**PAGE, "data": [{"id": True, "kind": "assistant", "at": "t"}]})
        with self.assertRaisesRegex(ServerError, "id"):
            self.api.messages("s1")

    def test_cwd_may_be_null_but_not_missing(self) -> None:
        from tts_player.server_api import SessionInfo
        self.route("/sessions", [{**self.SESSION, "cwd": None}])
        self.assertEqual(self.api.sessions(), [SessionInfo("a", None, "claude-code", "t")])
        self.route("/sessions", [{key: value for key, value in self.SESSION.items() if key != "cwd"}])
        with self.assertRaisesRegex(ServerError, "cwd"):
            self.api.sessions()


class FailureTest(ServerApiTestCase):
    def test_error_status_is_server_error_with_status_and_reason(self) -> None:
        for status in (400, 500):
            with self.subTest(status=status):
                self.route("/sessions", {"error": "limit: плохо"}, status)
                with self.assertRaisesRegex(ServerError, rf"{status}.*limit: плохо"):
                    self.api.sessions()

    def test_not_found_is_server_error_for_sessions(self) -> None:
        with self.assertRaisesRegex(ServerError, "404"):
            self.api.sessions()

    def test_broken_json_is_server_error(self) -> None:
        for call in (self.api.sessions, lambda: self.api.messages("s1"), lambda: self.api.message("s1", 1)):
            with self.subTest(call=call):
                for path in ("/sessions", "/sessions/s1/messages", "/sessions/s1/messages/1"):
                    self.route(path, b"{oops")
                with self.assertRaisesRegex(ServerError, "JSON"):
                    call()

    def test_json_of_wrong_shape_is_server_error(self) -> None:
        self.route("/sessions", {"not": "a list"})
        self.route("/sessions/s1/messages", [1])
        self.route("/sessions/s1/messages/1", {"id": 1})
        for call in (self.api.sessions, lambda: self.api.messages("s1"), lambda: self.api.message("s1", 1)):
            with self.subTest(call=call), self.assertRaisesRegex(ServerError, "ответ"):
                call()

    def test_connection_refused_is_server_error(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with self.assertRaisesRegex(ServerError, "нет связи"):
            ServerApi(f"http://127.0.0.1:{port}").sessions()

    def test_silent_server_is_server_error_after_timeout(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            with self.assertRaisesRegex(ServerError, "тайм-аут"):
                ServerApi(f"http://127.0.0.1:{sock.getsockname()[1]}", timeout=0.2).sessions()

    def test_dropped_connection_is_server_error(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            threading.Thread(target=lambda: sock.accept()[0].close(), daemon=True).start()
            with self.assertRaisesRegex(ServerError, "оборвал"):
                ServerApi(f"http://127.0.0.1:{sock.getsockname()[1]}", timeout=1.0).sessions()


class AddressTest(unittest.TestCase):
    def test_address_must_be_plain_http_host_and_port(self) -> None:
        for url in ("http://h:1/x", "http://h:1?q=1", "https://h:1", "h:1", "http://h:1#f", ""):
            with self.subTest(url=url), self.assertRaises(ValueError):
                ServerApi(url)

    def test_bare_host_and_trailing_slash_are_accepted(self) -> None:
        ServerApi("http://h")
        ServerApi("http://h:8080/")


if __name__ == "__main__":
    unittest.main()
