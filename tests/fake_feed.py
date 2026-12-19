"""Заглушка источника серверов (ServerFeed) для тестов ядра плеера: Player(feed=FakeFeed)."""
from pathlib import Path
from typing import Callable


class FakeFeed:
    """Подменяет ServerFeed: запоминает вызовы ядра (older, set_servers, stop); fetch_text ждёт, пока
    тест не ответит (deliver) — текстом из texts по (сервер, сессия, номер), нет его — None (нет
    сообщения или связи). Ядро получает класс как фабрику: Player(feed=FakeFeed); созданный
    источник — Player._source."""

    def __init__(self, port, cursor_file: Path) -> None:
        self.port = port
        self.cursor_file = cursor_file
        self.texts: dict[tuple[str, str, int], str | None] = {}
        self.pending: list[tuple[str, str, int, Callable[[str | None], None]]] = []
        self.fetched: list[tuple[str, str, int]] = []
        self.older_calls: list[tuple[str, str]] = []
        self.forgotten: list[tuple[str, str]] = []  # forget_older
        self.servers: list[list[str]] = []
        self.stopped = False

    def set_servers(self, servers: list[str]) -> None:
        self.servers.append(list(servers))

    def older(self, server: str, session_id: str) -> None:
        self.older_calls.append((server, session_id))

    def forget_older(self, server: str, session_id: str) -> None:
        self.forgotten.append((server, session_id))

    def fetch_text(self, server: str, session_id: str, message_id: int,
                   on_text: Callable[[str | None], None]) -> None:
        self.fetched.append((server, session_id, message_id))
        self.pending.append((server, session_id, message_id, on_text))

    def deliver(self) -> None:
        """Ответы на все запросы текста, и на те, что ядро сделает, получая ответы."""
        while self.pending:
            server, session_id, number, on_text = self.pending.pop(0)
            on_text(self.texts.get((server, session_id, number)))

    def stop(self) -> None:
        self.stopped = True
