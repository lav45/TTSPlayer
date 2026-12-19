"""Заглушка GitHub для тестов каталога: ответ API выпуска и раздача архивов на http.server в процессе теста."""

import io
import json
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tests import TIMEOUT
from tests.voices import voice_bin

# Путь API GitHub к выпуску tts-models sherpa-onnx
RELEASE_PATH = "/repos/k2-fsa/sherpa-onnx/releases/tags/tts-models"


def make_archive(files: dict[str, bytes], top: str = "voice") -> bytes:
    """tar.bz2 с файлами files; путь в архиве — top/имя (top пустой — файлы в корне архива)."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:bz2") as archive:
        for name, content in files.items():
            member = tarfile.TarInfo(f"{top}/{name}" if top else name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return stream.getvalue()


def voice_files(speakers: int = 10) -> dict[str, bytes]:
    return {"tts.json": b"{}", "voice.bin": voice_bin(speakers)}


class GithubStub:
    """Выпуск с архивами assets (имя -> байты) на свободном порту. Настройки теста:
    - release_status: код ответа API выпуска;
    - download_status: код ответа на скачивание;
    - urls: имя -> адрес скачивания вместо адреса заглушки;
    - cut: имя -> сколько байт архива отдать до обрыва;
    - gates: имя -> событие, пока оно не выставлено, раздача этого архива ждёт.
    Что видит тест: downloads — имена скачанных архивов; started — скачивание началось."""

    def __init__(self) -> None:
        self.assets: dict[str, bytes] = {}
        self.release_status = 200
        self.download_status = 200
        self.urls: dict[str, str] = {}
        self.cut: dict[str, int] = {}
        self.gates: dict[str, threading.Event] = {}
        self.downloads: list[str] = []
        self.started = threading.Event()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                if self.path == RELEASE_PATH:
                    stub.send_release(self)
                elif self.path.startswith("/download/") and self.path[len("/download/"):] in stub.assets:
                    stub.send_archive(self, self.path[len("/download/"):])
                else:
                    self.send_error(404)

            def log_message(self, *_args) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(TIMEOUT)

    def send_release(self, handler: BaseHTTPRequestHandler) -> None:
        if self.release_status != 200:
            handler.send_error(self.release_status)
            return
        assets = [{"name": name, "size": len(content),
                   "browser_download_url": self.urls.get(name, f"{self.url}/download/{name}")}
                  for name, content in self.assets.items()]
        body = json.dumps({"tag_name": "tts-models", "assets": assets}).encode()
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def send_archive(self, handler: BaseHTTPRequestHandler, name: str) -> None:
        self.downloads.append(name)
        self.started.set()
        if name in self.gates:
            self.gates[name].wait(TIMEOUT)
        if self.download_status != 200:
            handler.send_error(self.download_status)
            return
        content = self.assets[name]
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(content)))
        handler.end_headers()
        handler.wfile.write(content[:self.cut.get(name, len(content))])
        # обрыв: заголовок обещал больше, чем отдано
        handler.close_connection = True
