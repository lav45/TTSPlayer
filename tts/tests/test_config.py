import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import tts_service
from tests import TIMEOUT
from tests.voices import make_voice
from tts_service.config import ConfigError, load_config


class LoadConfigTest(unittest.TestCase):
    def test_empty_environment_gives_defaults(self):
        config = load_config({})

        self.assertEqual(("0.0.0.0", 8738, "/voices", "https://api.github.com"),
                         (config.host, config.port, str(config.voices), config.github_api))

    def test_values_from_environment(self):
        config = load_config({"TTS_SERVICE_HOST": "127.0.0.1", "TTS_SERVICE_PORT": "9000",
                              "TTS_SERVICE_VOICES": "/tmp/v"})

        self.assertEqual(("127.0.0.1", 9000, "/tmp/v"), (config.host, config.port, str(config.voices)))

    def test_github_api_from_environment_without_trailing_slash(self):
        config = load_config({"TTS_SERVICE_GITHUB_API": "http://127.0.0.1:9/"})

        self.assertEqual("http://127.0.0.1:9", config.github_api)

    def test_port_bounds_are_accepted(self):
        self.assertEqual(1, load_config({"TTS_SERVICE_PORT": "1"}).port)
        self.assertEqual(65535, load_config({"TTS_SERVICE_PORT": "65535"}).port)

    def test_bad_port_names_the_variable(self):
        for value in ("0", "65536", "abc", "", " 80", "+80", "1_0", "-1", "9" * 1000):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError) as caught:
                    load_config({"TTS_SERVICE_PORT": value})

                self.assertTrue(str(caught.exception).startswith("TTS_SERVICE_PORT"), str(caught.exception))

    def test_empty_host_and_voices_name_the_variable(self):
        for name in ("TTS_SERVICE_HOST", "TTS_SERVICE_VOICES", "TTS_SERVICE_GITHUB_API"):
            with self.subTest(name=name):
                with self.assertRaises(ConfigError) as caught:
                    load_config({name: ""})

                self.assertTrue(str(caught.exception).startswith(name), str(caught.exception))


class ServeTest(unittest.TestCase):
    # Каталог, из которого пакет импортируется: `-I` не кладёт его в путь поиска, а процесс serve запускается без `-I`
    PACKAGE_ROOT = Path(tts_service.__file__).resolve().parent.parent
    TIMEOUT = TIMEOUT

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.voices = Path(directory.name) / "voices"

    def start(self, **environment):
        env = {**os.environ, "TTS_SERVICE_VOICES": str(self.voices), **environment}
        process = subprocess.Popen(
            [sys.executable, "-m", "tts_service", "serve"],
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
        for name, value in (("TTS_SERVICE_PORT", "0"), ("TTS_SERVICE_PORT", "abc"), ("TTS_SERVICE_VOICES", "")):
            with self.subTest(name=name, value=value):
                process = self.start(**{name: value})

                _, stderr = process.communicate(timeout=self.TIMEOUT)

                self.assertEqual(2, process.returncode)
                self.assertTrue(stderr.splitlines()[0].startswith(name), stderr)

    def test_unknown_command_exits_2(self):
        process = subprocess.run([sys.executable, "-m", "tts_service", "listen"], cwd=self.PACKAGE_ROOT,
                                 capture_output=True, text=True, timeout=self.TIMEOUT)

        self.assertEqual(2, process.returncode)

    def test_creates_voices_folder_prints_address_first_serves_and_stops_on_sigterm(self):
        port = self.free_port()
        process = self.start(TTS_SERVICE_HOST="127.0.0.1", TTS_SERVICE_PORT=str(port))

        first_line = process.stdout.readline().strip()

        self.assertEqual(f"http://127.0.0.1:{port}/", first_line)
        self.assertTrue(self.voices.is_dir())
        make_voice(self.voices, "supertonic-3")
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=self.TIMEOUT)
        self.addCleanup(connection.close)
        connection.request("GET", "/voices")
        response = connection.getresponse()
        self.assertEqual((200, ["supertonic-3"]), (response.status, [voice["id"] for voice in json.load(response)]))
        process.send_signal(signal.SIGTERM)
        process.wait(self.TIMEOUT)
        self.assertEqual(0, process.returncode)

    def test_start_removes_temporary_folders_left_in_the_voices_folder(self):
        (self.voices / ".tmp-left").mkdir(parents=True)
        make_voice(self.voices, "supertonic-3")
        process = self.start(TTS_SERVICE_HOST="127.0.0.1", TTS_SERVICE_PORT=str(self.free_port()))

        process.stdout.readline()

        self.assertEqual(["supertonic-3"], [path.name for path in self.voices.iterdir()])

    def test_unusable_voices_folder_exits_3_and_names_the_folder(self):
        self.voices.parent.mkdir(parents=True, exist_ok=True)
        self.voices.write_text("не папка")
        process = self.start(TTS_SERVICE_HOST="127.0.0.1", TTS_SERVICE_PORT=str(self.free_port()))

        _, stderr = process.communicate(timeout=self.TIMEOUT)

        self.assertEqual(3, process.returncode)
        self.assertTrue(stderr.startswith(f"{self.voices}: папка голосов"), stderr)

    def test_busy_port_exits_1_and_names_the_address(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            port = busy.getsockname()[1]
            process = self.start(TTS_SERVICE_HOST="127.0.0.1", TTS_SERVICE_PORT=str(port))

            _, stderr = process.communicate(timeout=self.TIMEOUT)

        self.assertEqual(1, process.returncode)
        self.assertTrue(stderr.startswith(f"127.0.0.1:{port}"), stderr)


if __name__ == "__main__":
    unittest.main()
