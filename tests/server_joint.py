"""Общее тестов стыка с сервером в compose (test_sse_joint, test_hook_joint): адрес, сторожевой таймер, ожидание
запуска сервера и уборка сессии."""
import contextlib
import os
import time
import urllib.error
import urllib.parse
import urllib.request

SERVER_URL = os.environ.get("TTS_SERVER_URL")
# Сколько тест ждёт ответа сервера и события потока, с
WATCHDOG = 15.0
SKIP_REASON = "TTS_SERVER_URL не задан: нужен сервер в compose (см. docs/wiki/testing/running-tests.md)"


def wait_for_server() -> None:
    """Контейнер только что поднят: ждать, пока сервер начнёт отвечать (на незнакомый путь — 404)."""
    deadline = time.monotonic() + WATCHDOG
    while True:
        try:
            urllib.request.urlopen(SERVER_URL + "/", timeout=WATCHDOG).close()
            return
        except urllib.error.HTTPError:
            return
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.1)


def delete_session(session_id: str) -> None:
    """DELETE /sessions/{session_id}; сбой уборки не должен заслонить сбой самого теста."""
    request = urllib.request.Request(f"{SERVER_URL}/sessions/{urllib.parse.quote(session_id, safe='')}", method="DELETE")
    with contextlib.suppress(OSError):
        urllib.request.urlopen(request, timeout=WATCHDOG).close()
