"""Общее тестов стыка с сервером в compose (test_sse_joint, test_hook_joint, test_paging_joint): адрес, сторожевой
таймер, ожидание запуска сервера, запросы К2 и уборка сессии."""
import contextlib
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from unittest import TestCase

from tts_player.sse_client import EventStream, ServerEvent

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


def session_path(session_id: str) -> str:
    return f"/sessions/{urllib.parse.quote(session_id, safe='')}"


def add_message(session_id: str, text: str, kind: str = "reply") -> int:
    """POST /sessions/{session_id}/messages; номер сообщения."""
    return json.loads(send("POST", f"{session_path(session_id)}/messages", {"text": text, "kind": kind}))["id"]


def select_session(session_id: str) -> None:
    send("POST", f"{session_path(session_id)}/select")


def close_session(session_id: str) -> None:
    """DELETE /sessions/{session_id}: закрытие без стирания сообщений."""
    send("DELETE", session_path(session_id))


def delete_session(session_id: str) -> None:
    """Уборка сессии после теста: сбой уборки не должен заслонить сбой самого теста."""
    with contextlib.suppress(OSError):
        close_session(session_id)


def read_state(test: TestCase, stream: EventStream, last_of_state: Callable[[ServerEvent], bool]
               ) -> tuple[str, list[ServerEvent]]:
    """Состояние нового потока: курсор после блока с одним id, которым сервер кончает состояние, и события до него.
    last_of_state узнаёт последнее событие, которое тест ждёт в состоянии; событий после состояния нет."""
    stop = threading.Event()
    watchdog = threading.Timer(WATCHDOG, stop.set)
    watchdog.start()
    test.addCleanup(watchdog.cancel)
    events: list[ServerEvent] = []

    def read() -> None:
        for event in stream.follow(stop):
            events.append(event)

    reader = threading.Thread(target=read)
    reader.start()
    test.addCleanup(reader.join, WATCHDOG)
    test.addCleanup(stop.set)
    while not stop.is_set() and not any(last_of_state(event) for event in events):
        time.sleep(0.01)
    last_id = next(event.id for event in events if last_of_state(event))
    while not stop.is_set() and stream.last_event_id == last_id:
        time.sleep(0.01)
    test.assertNotEqual(last_id, stream.last_event_id, "блок с одним id после состояния не пришёл")
    return stream.last_event_id, list(events)
