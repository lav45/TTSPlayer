"""Ворота диктовки: «звука сейчас нельзя», пока идёт диктовка (Claude Code или whisper-dictate).
Один DictationGate на процесс: DictationWatch сообщает диктовку, Player и TextSpeaker
подписываются на смену ворот."""
import logging
from typing import Callable

log = logging.getLogger("tts_player.dictation_gate")


class DictationGate:
    """closed() — диктовка идёт; кончилась — ворота открыты сразу.

    set_dictating(active) зовёт DictationWatch из цикла GLib. Подписчики зовутся только при
    смене closed(). Ошибка подписчика пишется в журнал и остальных не останавливает. Подписчик
    не зовёт set_dictating: вложенный вызов дошёл бы до следующих подписчиков раньше, чем
    внешний, — в обратном порядке. stop() — выход плеера: колбэков больше нет, и тем, до кого
    текущий обход не дошёл, тоже."""

    def __init__(self) -> None:
        self._dictating = False
        self._stopped = False
        self._subscribers: list[Callable[[], None]] = []

    def closed(self) -> bool:
        return self._dictating

    def subscribe(self, on_change: Callable[[], None]) -> None:
        self._subscribers.append(on_change)

    def set_dictating(self, active: bool) -> None:
        if self._stopped or active == self._dictating:
            return
        self._dictating = active
        self._notify()

    def stop(self) -> None:
        self._stopped = True

    def _notify(self) -> None:
        for on_change in list(self._subscribers):
            if self._stopped:  # подписчик остановил ворота — остальным не звать
                return
            try:
                on_change()
            except Exception:
                log.exception("on_change: ошибка подписчика ворот диктовки")
