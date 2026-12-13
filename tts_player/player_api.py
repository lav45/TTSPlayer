"""Клиент HTTP API плеера (tts_player.api_server) — для хуков Claude Code, `tts-player session` и
`tts-player sink`. Только стандартная библиотека и лёгкие модули плеера: хук и sink зовут на каждом
событии и предложении.

Адрес: TTS_PLAYER_URL (http://host:port), иначе listen_host и listen_port из settings.json плеера
(PlayerSettings, $XDG_CONFIG_HOME/tts-player); адрес «все интерфейсы» (0.0.0.0, ::) — значит 127.0.0.1.
Плеер не отвечает (нет соединения, таймаут) — PlayerUnavailable; ответил ошибкой — PlayerError.
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping

from tts_player.player_settings import PlayerSettings

REQUEST_TIMEOUT = 5.0
HEALTH_TIMEOUT = 1.0
LOOPBACK = "127.0.0.1"


class PlayerUnavailable(Exception):
    """Плеер не отвечает: не запущен, не слушает этот адрес или не успел ответить."""


class PlayerError(Exception):
    """Плеер ответил ошибкой: status — код HTTP, текст — его причина."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"плеер ответил {status}: {message}")
        self.status = status


def connect_host(host: str) -> str:
    """Адрес «все интерфейсы» — к нему со своей машины ходим через 127.0.0.1; IPv6 — в скобках."""
    if host in ("", "0.0.0.0", "::"):
        return LOOPBACK
    return f"[{host}]" if ":" in host else host


def player_url(environ: Mapping[str, str] = os.environ) -> str:
    """Адрес API плеера без завершающего /."""
    from_env = environ.get("TTS_PLAYER_URL", "").strip()
    if from_env:
        return from_env.rstrip("/")
    prefs = PlayerSettings(PlayerSettings.default_path(environ)).load()
    return f"http://{connect_host(prefs.listen_host)}:{prefs.listen_port}"


def health(url: str | None = None, timeout: float = HEALTH_TIMEOUT) -> bool:
    """Плеер отвечает на GET /health."""
    try:
        _request("GET", "/health", url=url, timeout=timeout)
    except (PlayerUnavailable, PlayerError):
        return False
    return True


def sessions(url: str | None = None) -> dict:
    """GET /sessions: {"active": ..., "sessions": [{"id", "project"}, ...]}."""
    return _request("GET", "/sessions", url=url)


def session(op: str, session_id: str, cwd: str | None = None, url: str | None = None) -> None:
    """POST /session: add, remove, clear или select; отвечает, когда плеер его выполнил."""
    body: dict = {"op": op, "session": session_id}
    if cwd is not None:
        body["cwd"] = cwd
    _request("POST", "/session", json.dumps(body).encode("utf-8"), "application/json", url=url)


def sentence(wav: bytes, task_id: str, name: str, url: str | None = None) -> None:
    """POST /sentence: WAV предложения демона с id его задачи и именем файла демона."""
    query = urllib.parse.urlencode({"task": task_id, "name": name})
    _request("POST", f"/sentence?{query}", wav, "audio/wav", url=url)


def _request(method: str, path: str, body: bytes | None = None, content_type: str | None = None,
             url: str | None = None, timeout: float = REQUEST_TIMEOUT) -> dict:
    base = player_url() if url is None else url
    request = urllib.request.Request(f"{base}{path}", data=body, method=method)
    if content_type is not None:
        request.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as error:
        try:
            message = json.loads(error.read()).get("error", "")
        except (ValueError, AttributeError):
            message = ""
        raise PlayerError(error.code, message or error.reason) from None
    except (urllib.error.URLError, OSError) as error:
        reason = getattr(error, "reason", error)
        raise PlayerUnavailable(f"плеер {base} не отвечает: {reason}") from None
    except ValueError as error:  # негодный адрес (TTS_PLAYER_URL без http://)
        raise PlayerUnavailable(f"адрес плеера {base} негоден: {error}") from None
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        raise PlayerError(200, "ответ не JSON") from None
    return data if isinstance(data, dict) else {}
