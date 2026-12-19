import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import http.server
import json
import socket
import threading
import time
import unittest

from tts_player.tts_client import DOWNLOAD_DEADLINE, INSTALL_TIMEOUT, CatalogVoice, TtsClient, TtsError, Voice

WAV = b"RIFF\x24\x00\x00\x00WAVEfmt "


class StubHandler(http.server.BaseHTTPRequestHandler):
    def handle_any(self) -> None:
        stub = self.server
        length = int(self.headers.get("Content-Length", 0))
        stub.requests.append((self.command, self.path, self.rfile.read(length), self.headers.get("Content-Type")))
        time.sleep(stub.delay)
        status, body = stub.routes.get((self.command, self.path), (404, '{"error": "нет пути"}'.encode()))
        self.send_response(status)
        if body:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_DELETE = handle_any

    def log_message(self, *args) -> None:
        pass


class TtsClientTestCase(unittest.TestCase):
    """Заглушка сервиса К5 на http.server в процессе теста: (метод, путь) -> (код, тело)."""

    def setUp(self) -> None:
        self.stub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
        self.stub.requests = []
        self.stub.routes = {}
        self.stub.delay = 0.0  # с, на сколько заглушка медлит с ответом
        thread = threading.Thread(target=self.stub.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.stub.server_close)
        self.addCleanup(self.stub.shutdown)
        self.client = TtsClient(f"http://127.0.0.1:{self.stub.server_port}", timeout=1.0)

    def route(self, method: str, path: str, body, status: int = 200) -> None:
        raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.stub.routes[(method, path)] = (status, raw)


class AddressTest(unittest.TestCase):
    def test_address_with_path_is_value_error(self) -> None:
        with self.assertRaises(ValueError):
            TtsClient("http://127.0.0.1:8738/voices")

    def test_https_address_is_value_error(self) -> None:
        with self.assertRaises(ValueError):
            TtsClient("https://127.0.0.1:8738")


class VoicesTest(TtsClientTestCase):
    def test_voices_parse_into_voice(self) -> None:
        self.route("GET", "/voices", [
            {"id": "ru", "speakers": 10, "langs": ["ru", "en"], "extra": 1},
            {"id": "en", "speakers": 2, "langs": ["en"]},
        ])
        self.assertEqual(self.client.voices(), [Voice("ru", 10, ["ru", "en"]), Voice("en", 2, ["en"])])

    def test_voice_with_wrong_field_type_is_tts_error(self) -> None:
        for bad in ({"id": "ru", "speakers": True, "langs": ["ru"]},
                    {"id": "ru", "speakers": 1, "langs": "ru"},
                    {"id": "ru", "speakers": 1, "langs": [1]},
                    {"id": "ru", "speakers": 1},
                    "ru"):
            with self.subTest(bad=bad):
                self.route("GET", "/voices", [bad])
                with self.assertRaisesRegex(TtsError, "неожиданного вида"):
                    self.client.voices()

    def test_not_a_list_is_tts_error(self) -> None:
        self.route("GET", "/voices", {"id": "ru"})
        with self.assertRaisesRegex(TtsError, "неожиданного вида"):
            self.client.voices()


class SynthesizeTest(TtsClientTestCase):
    def test_synthesize_posts_json_and_returns_wav(self) -> None:
        self.route("POST", "/synthesize", WAV)
        wav = self.client.synthesize("Привет.", "ru", 3, 1.5, "ru")
        self.assertEqual(wav, WAV)
        [(method, path, body, content_type)] = self.stub.requests
        self.assertEqual((method, path, content_type), ("POST", "/synthesize", "application/json"))
        self.assertEqual(json.loads(body), {"text": "Привет.", "voice": "ru", "speaker": 3, "speed": 1.5, "lang": "ru"})

    def test_unknown_voice_is_tts_error_with_reason(self) -> None:
        self.route("POST", "/synthesize", {"error": "нет голоса zz"}, 404)
        with self.assertRaisesRegex(TtsError, "404.*нет голоса zz"):
            self.client.synthesize("Привет.", "zz", 0, 1.0, "ru")

    def test_other_refusals_are_tts_error_with_reason(self) -> None:
        for status, reason in ((400, "speaker: целое"), (500, "синтез не удался: x"), (502, "GitHub не ответил")):
            with self.subTest(status=status):
                self.route("POST", "/synthesize", {"error": reason}, status)
                with self.assertRaisesRegex(TtsError, f"{status}.*{reason}"):
                    self.client.synthesize("Привет.", "ru", 0, 1.0, "ru")

    def test_body_that_is_not_wav_is_tts_error(self) -> None:
        self.route("POST", "/synthesize", b"<html>proxy</html>")
        with self.assertRaisesRegex(TtsError, "не WAV"):
            self.client.synthesize("Привет.", "ru", 0, 1.0, "ru")

    def test_error_body_that_is_not_json_goes_into_reason_as_text(self) -> None:
        self.route("POST", "/synthesize", b"bad gateway", 502)
        with self.assertRaisesRegex(TtsError, "502.*bad gateway"):
            self.client.synthesize("Привет.", "ru", 0, 1.0, "ru")


class CatalogTest(TtsClientTestCase):
    def test_catalog_parses_into_catalog_voice(self) -> None:
        self.route("GET", "/voices/catalog", [
            {"id": "ru", "bytes": 1000, "installed": True},
            {"id": "en", "bytes": 2000, "installed": False},
        ])
        self.assertEqual(self.client.catalog(), [CatalogVoice("ru", 1000, True), CatalogVoice("en", 2000, False)])

    def test_installed_must_be_bool(self) -> None:
        self.route("GET", "/voices/catalog", [{"id": "ru", "bytes": 1000, "installed": 1}])
        with self.assertRaisesRegex(TtsError, "неожиданного вида"):
            self.client.catalog()

    def test_catalog_unreachable_github_is_tts_error(self) -> None:
        self.route("GET", "/voices/catalog", {"error": "GitHub: тайм-аут"}, 502)
        with self.assertRaisesRegex(TtsError, "502.*GitHub: тайм-аут"):
            self.client.catalog()


class InstallRemoveTest(TtsClientTestCase):
    def test_install_new_and_installed_voice(self) -> None:
        for status in (201, 200):
            with self.subTest(status=status):
                self.route("POST", "/voices/ru", {"id": "ru", "speakers": 10, "langs": ["ru"]}, status)
                self.assertIsNone(self.client.install("ru"))

    def test_install_waits_for_download_longer_than_default_timeout(self) -> None:
        """Скачивание голоса сервисом идёт до DOWNLOAD_DEADLINE: install ждёт дольше обычного тайм-аута."""
        self.route("POST", "/voices/ru", {"id": "ru", "speakers": 10, "langs": ["ru"]}, 201)
        self.stub.delay = 1.5  # дольше timeout клиента (1 с)
        self.assertIsNone(self.client.install("ru"))
        self.assertGreater(INSTALL_TIMEOUT, DOWNLOAD_DEADLINE)

    def test_other_requests_keep_default_timeout(self) -> None:
        self.route("DELETE", "/voices/ru", b"", 204)
        self.stub.delay = 1.5
        with self.assertRaisesRegex(TtsError, "тайм-аут"):
            self.client.remove("ru")

    def test_install_id_is_encoded_in_path(self) -> None:
        self.route("POST", "/voices/a%2Fb", {"id": "a/b", "speakers": 1, "langs": ["en"]}, 201)
        self.client.install("a/b")
        self.assertEqual(self.stub.requests[0][1], "/voices/a%2Fb")

    def test_install_not_in_catalog_is_tts_error(self) -> None:
        self.route("POST", "/voices/zz", {"error": "в каталоге нет голоса zz"}, 404)
        with self.assertRaisesRegex(TtsError, "404.*в каталоге нет голоса zz"):
            self.client.install("zz")

    def test_remove(self) -> None:
        self.route("DELETE", "/voices/ru", b"", 204)
        self.assertIsNone(self.client.remove("ru"))
        self.assertEqual(self.stub.requests[0][:2], ("DELETE", "/voices/ru"))

    def test_remove_unknown_voice_is_tts_error(self) -> None:
        self.route("DELETE", "/voices/zz", {"error": "нет голоса zz"}, 404)
        with self.assertRaisesRegex(TtsError, "404.*нет голоса zz"):
            self.client.remove("zz")


class TransportFailureTest(TtsClientTestCase):
    def test_no_connection_is_tts_error(self) -> None:
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        with self.assertRaisesRegex(TtsError, "нет связи"):
            TtsClient(f"http://127.0.0.1:{port}", timeout=1.0).voices()

    def test_silent_service_is_timeout_tts_error(self) -> None:
        with socket.socket() as silent:
            silent.bind(("127.0.0.1", 0))
            silent.listen(1)
            client = TtsClient(f"http://127.0.0.1:{silent.getsockname()[1]}", timeout=0.2)
            with self.assertRaisesRegex(TtsError, "тайм-аут"):
                client.voices()

    def test_service_closing_connection_is_tts_error(self) -> None:
        with socket.socket() as closing:
            closing.bind(("127.0.0.1", 0))
            closing.listen(1)
            threading.Thread(target=lambda: closing.accept()[0].close(), daemon=True).start()
            client = TtsClient(f"http://127.0.0.1:{closing.getsockname()[1]}", timeout=1.0)
            with self.assertRaisesRegex(TtsError, "оборвал"):
                client.voices()

    def test_response_that_is_not_json_is_tts_error(self) -> None:
        self.route("GET", "/voices", b"<html>")
        with self.assertRaisesRegex(TtsError, "не JSON"):
            self.client.voices()


if __name__ == "__main__":
    unittest.main()
