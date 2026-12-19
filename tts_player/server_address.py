"""Адрес сервера К2–К6 и сервиса К5, общий для клиентов: sse_client, server_api и tts_client."""
import http.client
import urllib.parse


def parse_server_address(url: str) -> tuple[str, int]:
    """(хост, порт) из http://хост:порт; путь, запрос или фрагмент в адресе потерялись бы молча — ValueError."""
    parts = urllib.parse.urlsplit(url)
    # путь маршрута клиент дописывает сам
    if parts.scheme != "http" or not parts.hostname or parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ValueError(f"адрес сервера: нужен http://хост:порт без пути, а не {url!r}")
    return parts.hostname, parts.port or http.client.HTTP_PORT
