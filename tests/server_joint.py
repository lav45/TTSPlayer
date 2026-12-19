"""Общее тестов стыка с сервером в compose (test_sse_joint, test_hook_joint, test_paging_joint): адрес, сторожевой
таймер, ожидание запуска сервера, запросы К2 и уборка сессии."""
import contextlib
import json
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


def send(method: str, path: str, body: dict | None = None) -> bytes:
    """Запрос К2 к серверу; тело ответа (у 201 на сообщение — {"id": …}). Ответ не 2xx — исключение."""
    data = None if body is None else json.dumps(body).encode()
    headers = {} if body is None else {"Content-Type": "application/json"}
    request = urllib.request.Request(SERVER_URL + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=WATCHDOG) as response:
        return response.read()


def open_session(session_id: str) -> None:
    """POST /sessions: открыть сессию (или открыть закрытую снова)."""
    send("POST", "/sessions", {"session_id": session_id, "cwd": "/tmp", "harness": "joint"})


def add_message(session_id: str, text: str, kind: str = "reply") -> int:
    """POST /sessions/{session_id}/messages; номер сообщения."""
    path = f"/sessions/{urllib.parse.quote(session_id, safe='')}/messages"
    return json.loads(send("POST", path, {"text": text, "kind": kind}))["id"]


def delete_session(session_id: str) -> None:
    """DELETE /sessions/{session_id}; сбой уборки не должен заслонить сбой самого теста."""
    request = urllib.request.Request(f"{SERVER_URL}/sessions/{urllib.parse.quote(session_id, safe='')}", method="DELETE")
    with contextlib.suppress(OSError):
        urllib.request.urlopen(request, timeout=WATCHDOG).close()
