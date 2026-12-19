import contextlib
import http.client
import io
import json
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path

from tts_server.api import MAX_BODY, make_server
from tts_server.claude_code import ClaudeCode
from tts_server.config import DEFAULT_PAGE_LIMIT
from tts_server.inbox import Inbox
from tts_server.store import Store


class ApiTestCase(unittest.TestCase):
    # Размер страницы К6 без limit в запросе
    PAGE_LIMIT = DEFAULT_PAGE_LIMIT

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "server.db"
        self.store = Store(self.database)
        self.addCleanup(self.store.close)
        self.inbox = Inbox(self.store, ClaudeCode(self.store).handle)
        self.addCleanup(self.inbox.stop)
        self.inbox.start()
        self.server = make_server(self.store, self.inbox, "127.0.0.1", 0, self.PAGE_LIMIT)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None):
        """(код, тело как JSON или None, заголовки); body — объект для JSON или готовые байты."""
        payload = body if isinstance(body, bytes) else None if body is None else json.dumps(body).encode()
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1])
        self.addCleanup(connection.close)
        connection.request(method, path, body=payload)
        response = connection.getresponse()
        raw = response.read()
        return response.status, json.loads(raw) if raw else None, response.headers

    def types(self):
        return [event.type for event in self.store.events_after(0)]


class OpenSessionTest(ApiTestCase):
    BODY = {"session_id": "s1", "cwd": "/proj", "harness": "opencode"}

    def test_new_session_is_201_and_writes_opened_event(self):
        status, _, _ = self.request("POST", "/sessions", self.BODY)

        self.assertEqual(201, status)
        events = self.store.events_after(0)
        self.assertEqual(["session.opened"], [event.type for event in events])
        self.assertEqual(("s1", "/proj", "opencode"), tuple(events[0].data[key] for key in ("session_id", "cwd", "harness")))

    def test_closed_session_is_opened_again_with_201(self):
        self.request("POST", "/sessions", self.BODY)
        self.request("DELETE", "/sessions/s1")

        status, _, _ = self.request("POST", "/sessions", self.BODY)

        self.assertEqual(201, status)
        self.assertEqual(["session.opened", "session.closed", "session.opened"], self.types())

    def test_repeat_is_200_and_writes_no_event(self):
        self.request("POST", "/sessions", self.BODY)

        status, _, _ = self.request("POST", "/sessions", self.BODY)

        self.assertEqual(200, status)
        self.assertEqual(["session.opened"], self.types())

    def test_bad_fields_are_400_with_reason_and_write_nothing(self):
        bad = [
            {"cwd": "/p", "harness": "h"},
            {"session_id": "", "cwd": "/p", "harness": "h"},
            {"session_id": 1, "cwd": "/p", "harness": "h"},
            {"session_id": "s", "cwd": 1, "harness": "h"},
            {"session_id": "s", "cwd": "/p", "harness": None},
            {"session_id": "s", "cwd": "/p", "harness": ""},
            {"session_id": "s", "cwd": "/p", "harness": "  "},
            {"session_id": "s", "cwd": "/p"},
            ["s"],
        ]
        for body in bad:
            with self.subTest(body=body):
                status, answer, _ = self.request("POST", "/sessions", body)

                self.assertEqual(400, status)
                self.assertTrue(answer["error"])
        self.assertEqual([], self.types())

    def test_broken_json_is_400(self):
        status, answer, _ = self.request("POST", "/sessions", b"{not json")

        self.assertEqual(400, status)
        self.assertTrue(answer["error"])
        self.assertEqual([], self.types())


class CloseSessionTest(ApiTestCase):
    def test_close_is_204_and_writes_closed_event(self):
        self.request("POST", "/sessions", {"session_id": "s1", "cwd": "/p", "harness": "h"})
        self.request("POST", "/sessions/s1/messages", {"text": "hi", "kind": "reply"})

        status, answer, _ = self.request("DELETE", "/sessions/s1")

        self.assertEqual((204, None), (status, answer))
        self.assertEqual(["session.opened", "message.created", "session.closed"], self.types())

    def test_unknown_session_is_204_without_event(self):
        status, _, _ = self.request("DELETE", "/sessions/nope")

        self.assertEqual(204, status)
        self.assertEqual([], self.types())

    def test_session_id_is_percent_decoded(self):
        self.request("POST", "/sessions", {"session_id": "a b/c", "cwd": "/p", "harness": "h"})

        self.request("DELETE", "/sessions/a%20b%2Fc")

        self.assertEqual(["session.opened", "session.closed"], self.types())


class SelectSessionTest(ApiTestCase):
    def test_known_session_is_204_and_writes_selected_event(self):
        self.request("POST", "/sessions", {"session_id": "s1", "cwd": "/p", "harness": "h"})

        status, _, _ = self.request("POST", "/sessions/s1/select")

        self.assertEqual(204, status)
        self.assertEqual(["session.opened", "session.selected"], self.types())

    def test_unknown_session_is_404_with_reason_and_no_event(self):
        status, answer, _ = self.request("POST", "/sessions/nope/select")

        self.assertEqual(404, status)
        self.assertTrue(answer["error"])
        self.assertEqual([], self.types())


class AddMessageTest(ApiTestCase):
    def test_message_is_201_with_id_of_its_event(self):
        self.request("POST", "/sessions", {"session_id": "s1", "cwd": "/p", "harness": "h"})

        status, answer, _ = self.request("POST", "/sessions/s1/messages", {"text": "привет", "kind": "reply"})

        self.assertEqual(201, status)
        events = self.store.events_after(0)
        self.assertEqual("message.created", events[-1].type)
        self.assertEqual({"id": events[-1].data["id"]}, answer)
        self.assertEqual("reply", events[-1].data["kind"])
        self.assertNotIn("text", events[-1].data)
        self.assertEqual("привет", self.store.message("s1", answer["id"])["text"])

    def test_every_kind_is_accepted(self):
        for kind in ("reply", "intermediate", "question"):
            with self.subTest(kind=kind):
                status, _, _ = self.request("POST", "/sessions/s1/messages", {"text": "t", "kind": kind})

                self.assertEqual(201, status)

    def test_unknown_session_is_opened_by_the_message(self):
        self.request("POST", "/sessions/new/messages", {"text": "t", "kind": "reply"})

        self.assertEqual(["session.opened", "message.created"], self.types())

    def test_bad_body_is_400_and_writes_nothing(self):
        bad = [
            {"text": "", "kind": "reply"},
            {"text": "   ", "kind": "reply"},
            {"kind": "reply"},
            {"text": 5, "kind": "reply"},
            {"text": "t", "kind": "shout"},
            {"text": "t"},
            {"text": "t", "kind": None},
            b"[1]",
            b"",
            b"\xff\xfe",
        ]
        for body in bad:
            with self.subTest(body=body):
                status, answer, _ = self.request("POST", "/sessions/s1/messages", body)

                self.assertEqual(400, status)
                self.assertTrue(answer["error"])
        self.assertEqual([], self.types())

    def test_body_over_limit_is_413_and_store_unchanged(self):
        body = json.dumps({"text": "x" * MAX_BODY, "kind": "reply"}).encode()

        status, answer, _ = self.request("POST", "/sessions/s1/messages", body)

        self.assertEqual(413, status)
        self.assertTrue(answer["error"])
        self.assertEqual([], self.types())

    def test_body_exactly_at_limit_is_read(self):
        overhead = len(json.dumps({"text": "", "kind": "reply"}).encode())
        body = json.dumps({"text": "x" * (MAX_BODY - overhead), "kind": "reply"}).encode()
        self.assertEqual(MAX_BODY, len(body))

        status, _, _ = self.request("POST", "/sessions/s1/messages", body)

        self.assertEqual(201, status)


class DispatchTest(ApiTestCase):
    def test_unknown_path_is_404(self):
        for path in ("/", "/nope", "/sessions/s1/nope", "/sessions/s1/messages/1"):
            with self.subTest(path=path):
                status, answer, _ = self.request("GET", path)

                self.assertEqual(404, status)
                self.assertTrue(answer["error"])

    def test_store_failure_is_500_without_details_and_server_lives(self):
        def broken(*_args):
            raise RuntimeError("секрет базы")

        with unittest.mock.patch.object(self.store, "close_session", broken), contextlib.redirect_stderr(io.StringIO()):
            status, answer, _ = self.request("DELETE", "/sessions/s1")

        self.assertEqual(500, status)
        self.assertNotIn("секрет", answer["error"])
        status, _, _ = self.request("DELETE", "/sessions/s1")
        self.assertEqual(204, status)

    def test_bad_content_length_is_400(self):
        for value in ("abc", "-1"):
            with self.subTest(value=value):
                connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1])
                self.addCleanup(connection.close)
                connection.putrequest("POST", "/sessions")
                connection.putheader("Content-Length", value)
                connection.endheaders()
                response = connection.getresponse()

                self.assertEqual(400, response.status)
                self.assertTrue(json.loads(response.read())["error"])
        self.assertEqual([], self.types())

    def test_unknown_method_is_405_with_allow(self):
        cases = {
            ("PUT", "/sessions"): "GET, POST",
            ("PUT", "/sessions/s1"): "DELETE",
            ("GET", "/sessions/s1/select"): "POST",
            ("DELETE", "/sessions/s1/messages"): "GET, POST",
        }
        for (method, path), allowed in cases.items():
            with self.subTest(method=method, path=path):
                status, answer, headers = self.request(method, path)

                self.assertEqual(405, status)
                self.assertTrue(answer["error"])
                self.assertEqual(allowed, headers["Allow"])
        self.assertEqual([], self.types())


if __name__ == "__main__":
    unittest.main()
