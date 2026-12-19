"""Основа тестов маршрутов: сервис в процессе теста — подменённый движок, заглушка GitHub, свободный порт."""

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from tests import TIMEOUT
from tests.engines import FakeEngine
from tests.github import GithubStub
from tts_service.api import make_server
from tts_service.catalog import Catalog
from tts_service.engine import Synthesizer
from tts_service.voices import Voices


class ServiceTestCase(unittest.TestCase):
    """folder — пустая папка голосов; engine — подменённый движок; github — заглушка GitHub."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.engine = FakeEngine()
        self.github = GithubStub()
        self.addCleanup(self.github.stop)
        voices = Voices(self.folder)
        server = make_server(voices, Synthesizer(self.engine), Catalog(self.github.url, voices), "127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, TIMEOUT)
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]

    def request(self, method, path, body=None):
        """(статус, заголовки, тело) ответа; body — объект JSON или bytes."""
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=TIMEOUT)
        self.addCleanup(connection.close)
        data = body if body is None or isinstance(body, bytes) else json.dumps(body).encode()
        connection.request(method, path, body=data)
        response = connection.getresponse()
        return response.status, response.headers, response.read()

    def assertError(self, status, word, response):
        self.assertEqual(status, response[0], response[2])
        self.assertEqual("application/json; charset=utf-8", response[1]["Content-Type"])
        self.assertIn(word, json.loads(response[2])["error"])
