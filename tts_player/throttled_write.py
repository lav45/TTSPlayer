"""Запись файла не чаще раза в интервал, в главном цикле GLib: курсоры потоков серверов (server_feed.CursorStore) и
сообщения между запусками плеера (Player, messages.json)."""
import time
from collections.abc import Callable

from gi.repository import GLib


class ThrottledWrite:
    """changed — данные изменились: write сразу, если с прошлой записи прошло interval секунд или at_once, иначе
    таймером к концу интервала; flush — сразу, если есть незаписанное; cancel — таймер снят, незаписанное забыто."""

    def __init__(self, interval: float, write: Callable[[], None]) -> None:
        self.interval = interval
        self.write = write
        self.dirty = False
        self.written_at = float("-inf")
        self.timer: int | None = None

    def changed(self, *, at_once: bool) -> None:
        self.dirty = True
        wait = self.written_at + self.interval - time.monotonic()
        if at_once or wait <= 0:
            self.flush()
        elif self.timer is None:
            self.timer = GLib.timeout_add(int(wait * 1000) + 1, self.on_timer)

    def on_timer(self) -> bool:
        self.timer = None
        self.flush()
        return GLib.SOURCE_REMOVE

    def flush(self) -> None:
        self.cancel_timer()
        if not self.dirty:
            return
        self.dirty = False
        self.written_at = time.monotonic()
        self.write()

    def cancel(self) -> None:
        self.cancel_timer()
        self.dirty = False

    def cancel_timer(self) -> None:
        if self.timer is not None:
            GLib.source_remove(self.timer)
            self.timer = None
