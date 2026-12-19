import http.client
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import tts_server
from tts_server.config import ConfigError, load_config


class LoadConfigTest(unittest.TestCase):
    def test_empty_environment_gives_defaults(self):
        config = load_config({})

        self.assertEqual(("0.0.0.0", 8737, "/data"), (config.host, config.port, str(config.data)))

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


class ServeTest(unittest.TestCase):
    # Каталог, из которого пакет импортируется: `-I` не кладёт его в путь поиска, а процесс serve запускается без `-I`
    PACKAGE_ROOT = Path(tts_server.__file__).resolve().parent.parent
    TIMEOUT = 20

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)

    def start(self, **environment):
        env = {**os.environ, "TTS_SERVER_DATA": str(self.data), **environment}
        process = subprocess.Popen(
            [sys.executable, "-m", "tts_server", "serve"],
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

    def test_bad_port_exits_2_and_names_the_variable(self):
        for value in ("0", "70000", "abc"):
            with self.subTest(value=value):
                process = self.start(TTS_SERVER_PORT=value)

                _, stderr = process.communicate(timeout=self.TIMEOUT)

                self.assertEqual(2, process.returncode)
                self.assertTrue(stderr.splitlines()[0].startswith("TTS_SERVER_PORT"), stderr)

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
