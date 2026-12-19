import contextlib
import http.client
import io
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from datetime import timedelta
from pathlib import Path

import tts_server
from tts_server.__main__ import RetentionPurge
from tts_server.config import ConfigError, load_config
from tts_server.store import Store


class LoadConfigTest(unittest.TestCase):
    def test_empty_environment_gives_defaults(self):
        config = load_config({})

        self.assertEqual(("0.0.0.0", 8737, "/data"), (config.host, config.port, str(config.data)))
        self.assertEqual((timedelta(days=30), 10), (config.retention, config.page_limit))

    def test_retention_and_page_limit_from_environment(self):
        config = load_config({"TTS_SERVER_RETENTION_DAYS": "7", "TTS_SERVER_PAGE_LIMIT": "250"})

        self.assertEqual((timedelta(days=7), 250), (config.retention, config.page_limit))

    def test_bad_retention_and_page_limit_name_the_variable(self):
        cases = {
            "TTS_SERVER_RETENTION_DAYS": ("0", "-1", "abc", "", "1.5", " 7", str(timedelta.max.days + 1), "9" * 1000),
            "TTS_SERVER_PAGE_LIMIT": ("0", "251", "abc", "", "+5"),
        }
        for name, values in cases.items():
            for value in values:
                with self.subTest(name=name, value=value):
                    with self.assertRaises(ConfigError) as caught:
                        load_config({name: value})

                    self.assertTrue(str(caught.exception).startswith(name), str(caught.exception))

    def test_values_from_environment(self):
        config = load_config({"TTS_SERVER_HOST": "127.0.0.1", "TTS_SERVER_PORT": "9000", "TTS_SERVER_DATA": "/tmp/x"})

        self.assertEqual(("127.0.0.1", 9000, "/tmp/x"), (config.host, config.port, str(config.data)))

    def test_bad_port_names_the_variable(self):
        for value in ("0", "70000", "abc", "", " 80", "+80", "1_0", "-1", "9" * 1000):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError) as caught:
                    load_config({"TTS_SERVER_PORT": value})

                self.assertTrue(str(caught.exception).startswith("TTS_SERVER_PORT"), str(caught.exception))

    def test_port_bounds_are_accepted(self):
        self.assertEqual(1, load_config({"TTS_SERVER_PORT": "1"}).port)
        self.assertEqual(65535, load_config({"TTS_SERVER_PORT": "65535"}).port)

    def test_empty_host_and_data_name_the_variable(self):
        for name in ("TTS_SERVER_HOST", "TTS_SERVER_DATA"):
            with self.subTest(name=name):
                with self.assertRaises(ConfigError) as caught:
                    load_config({name: ""})

                self.assertTrue(str(caught.exception).startswith(name), str(caught.exception))


def store_with_old_message(path):
    """Хранилище в path с одним сообщением старше любого срока; (хранилище, номер сообщения)."""
    store = Store(path)
    number = store.add_message("s1", "reply", "старое")
    with store.transaction() as db:
        db.execute("UPDATE messages SET at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (number,))
    return store, number


class RetentionPurgeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store, self.number = store_with_old_message(Path(directory.name) / "server.db")
        self.addCleanup(self.store.close)

    def wait_until_purged(self):
        deadline = time.monotonic() + 5
        while self.store.message("s1", self.number) is not None:
            if time.monotonic() > deadline:
                self.fail("старое сообщение не удалено за 5 с")
            time.sleep(0.02)

    def test_purges_every_interval_until_stopped(self):
        purge = RetentionPurge(self.store, timedelta(days=30), interval=0.05)
        purge.start()
        self.addCleanup(purge.stop)

        self.wait_until_purged()

    def test_failed_purge_is_reported_and_next_interval_purges_again(self):
        failures = [RuntimeError("база занята")]
        purge_store = self.store.purge

        def flaky(*args):
            if failures:
                raise failures.pop()
            return purge_store(*args)

        errors = io.StringIO()
        with unittest.mock.patch.object(self.store, "purge", flaky), contextlib.redirect_stderr(errors):
            purge = RetentionPurge(self.store, timedelta(days=30), interval=0.05)
            purge.start()
            self.addCleanup(purge.stop)
            self.wait_until_purged()

        self.assertIn("база занята", errors.getvalue())


    def test_failed_purge_before_the_interval_is_reported_and_does_not_raise(self):
        errors = io.StringIO()
        with unittest.mock.patch.object(self.store, "purge", side_effect=RuntimeError("база занята")):
            with contextlib.redirect_stderr(errors):
                RetentionPurge(self.store, timedelta(days=30), interval=3600).purge()

        self.assertIn("purge: ", errors.getvalue())
        self.assertIn("база занята", errors.getvalue())


class ServeTest(unittest.TestCase):
    # Каталог, из которого пакет импортируется: `-I` не кладёт его в путь поиска, а процесс serve запускается без `-I`
    PACKAGE_ROOT = Path(tts_server.__file__).resolve().parent.parent
    TIMEOUT = 20

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)

    def start(self, **environment):
        return self.launch(["-m", "tts_server", "serve"], environment)

    def start_script(self, code, **environment):
        """Процесс, который исполняет code (python -c) в каталоге пакета: в нём serve с подставленными частями."""
        return self.launch(["-c", code], environment)

    def launch(self, arguments, environment):
        env = {**os.environ, "TTS_SERVER_DATA": str(self.data), **environment}
        process = subprocess.Popen(
            [sys.executable, *arguments],
            cwd=self.PACKAGE_ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(process.wait, self.TIMEOUT)
        self.addCleanup(process.kill)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stderr.close)
        return process

    def free_port(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            return probe.getsockname()[1]

    def test_bad_environment_exits_2_and_names_the_variable(self):
        cases = (("TTS_SERVER_PORT", "0"), ("TTS_SERVER_PORT", "70000"), ("TTS_SERVER_PORT", "abc"),
                 ("TTS_SERVER_RETENTION_DAYS", "0"), ("TTS_SERVER_PAGE_LIMIT", "251"))
        for name, value in cases:
            with self.subTest(name=name, value=value):
                process = self.start(**{name: value})

                _, stderr = process.communicate(timeout=self.TIMEOUT)

                self.assertEqual(2, process.returncode)
                self.assertTrue(stderr.splitlines()[0].startswith(name), stderr)

    def test_prints_address_first_serves_and_stops_on_sigterm(self):
        port = self.free_port()
        process = self.start(TTS_SERVER_HOST="127.0.0.1", TTS_SERVER_PORT=str(port))

        first_line = process.stdout.readline().strip()

        self.assertEqual(f"http://127.0.0.1:{port}/", first_line)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=self.TIMEOUT)
        self.addCleanup(connection.close)
        connection.request("POST", "/sessions", body=b'{"session_id": "s1", "cwd": "/p", "harness": "h"}')
        self.assertEqual(201, connection.getresponse().status)
        process.send_signal(signal.SIGTERM)
        process.wait(self.TIMEOUT)
        self.assertEqual(0, process.returncode)
        self.assertTrue((self.data / "server.db").exists())

    def test_sigterm_with_open_event_stream_exits_0_quickly_and_quietly(self):
        port = self.free_port()
        process = self.start(TTS_SERVER_HOST="127.0.0.1", TTS_SERVER_PORT=str(port))
        process.stdout.readline()
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=self.TIMEOUT)
        self.addCleanup(connection.close)
        connection.request("GET", "/events")
        response = connection.getresponse()
        self.assertEqual(b"retry: 3000\n", response.readline())

        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        _, stderr = process.communicate(timeout=self.TIMEOUT)

        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual((0, ""), (process.returncode, stderr))

    def test_purges_by_retention_before_serving(self):
        store, number = store_with_old_message(self.data / "server.db")
        store.close()
        process = self.start(TTS_SERVER_HOST="127.0.0.1", TTS_SERVER_PORT=str(self.free_port()))

        process.stdout.readline()

        store = Store(self.data / "server.db")
        self.addCleanup(store.close)
        self.assertIsNone(store.message("s1", number))

    def test_purges_by_retention_every_interval_while_serving(self):
        process = self.start_script(
            "import os, sys; from tts_server.__main__ import serve_with; sys.exit(serve_with(os.environ, 0.1))",
            TTS_SERVER_HOST="127.0.0.1", TTS_SERVER_PORT=str(self.free_port()),
        )
        process.stdout.readline()

        store, number = store_with_old_message(self.data / "server.db")
        self.addCleanup(store.close)

        deadline = time.monotonic() + self.TIMEOUT
        while store.message("s1", number) is not None:
            self.assertLess(time.monotonic(), deadline, "старое сообщение не удалено серверной чисткой")
            time.sleep(0.05)

    def test_failed_purge_at_start_is_reported_and_server_keeps_running(self):
        process = self.start_script(
            "import os, sys; from unittest import mock; from tts_server.__main__ import serve_with; "
            "mock.patch('tts_server.store.Store.purge', side_effect=RuntimeError('база занята')).start(); "
            "sys.exit(serve_with(os.environ, 3600))",
            TTS_SERVER_HOST="127.0.0.1", TTS_SERVER_PORT=str(self.free_port()),
        )
        first_line = process.stdout.readline().strip()

        process.send_signal(signal.SIGTERM)
        _, stderr = process.communicate(timeout=self.TIMEOUT)

        self.assertTrue(first_line.startswith("http://127.0.0.1:"), first_line)
        self.assertEqual(0, process.returncode)
        self.assertIn("purge: ", stderr)
        self.assertIn("база занята", stderr)

    def test_page_limit_from_environment_is_the_default_page_size(self):
        port = self.free_port()
        process = self.start(TTS_SERVER_HOST="127.0.0.1", TTS_SERVER_PORT=str(port), TTS_SERVER_PAGE_LIMIT="3")
        process.stdout.readline()
        for index in range(5):
            self.request(port, "POST", "/sessions/s1/messages", {"text": f"раз {index}", "kind": "reply"})

        status, page = self.request(port, "GET", "/sessions/s1/messages")

        self.assertEqual(200, status)
        self.assertEqual(3, len(page["data"]))

    def request(self, port, method, path, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=self.TIMEOUT)
        self.addCleanup(connection.close)
        connection.request(method, path, body=None if body is None else json.dumps(body).encode())
        response = connection.getresponse()
        return response.status, json.loads(response.read() or "null")

    def test_busy_port_exits_1_and_names_the_address(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            port = busy.getsockname()[1]
            process = self.start(TTS_SERVER_HOST="127.0.0.1", TTS_SERVER_PORT=str(port))

            _, stderr = process.communicate(timeout=self.TIMEOUT)

        self.assertEqual(1, process.returncode)
        self.assertTrue(stderr.startswith(f"127.0.0.1:{port}"), stderr)


if __name__ == "__main__":
    unittest.main()
