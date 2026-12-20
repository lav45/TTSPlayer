"""Медиакнопки (клавиатура, кнопка Bluetooth-гарнитуры) через демон настроек рабочего стола.

Кнопку гарнитуры BlueZ отдаёт как клавишу XF86AudioPlay / XF86AudioPause, её ловит
csd-media-keys (Cinnamon) или gsd-media-keys (старый GNOME). Приложение, вызвавшее
GrabMediaPlayerKeys последним, получает нажатия сигналом MediaPlayerKeyPressed; пока никто не
захватил, демон шлёт PlayPause плееру MPRIS. Поэтому MediaKeys захватывает кнопки только на
время, пока озвучка звучит или стоит на паузе (музыка на ней тоже молчит), а после остановки
и конца очереди отпускает их другим плеерам.

Вызовы D-Bus асинхронные, с таймаутом; ошибка (нет демона, нет ответа) — предупреждение в лог,
наружу исключение не выходит."""
import logging
from collections.abc import Callable

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

log = logging.getLogger(__name__)

APPLICATION = "tts-player"
BUS_NAME = "org.gnome.SettingsDaemon"
OBJECT_PATH = "/org/gnome/SettingsDaemon/MediaKeys"
INTERFACE = "org.gnome.SettingsDaemon.MediaKeys"
KEY_SIGNAL = "MediaPlayerKeyPressed"
CALL_TIMEOUT_MS = 1000
CURRENT_TIME = 0  # время захвата «сейчас»: демон отдаёт кнопки самому позднему захвату


class MediaKeys:
    """Захват медиакнопок на время озвучки; нажатие — on_key(имя кнопки: "Play", "Pause", …)."""

    def __init__(self, connection: Gio.DBusConnection) -> None:
        self._connection = connection
        self.on_key: Callable[[str], None] = lambda _key: None
        self._grabbed = False
        self._subscription = connection.signal_subscribe(
            None, INTERFACE, KEY_SIGNAL, OBJECT_PATH, None, Gio.DBusSignalFlags.NONE,
            self._on_signal)

    def hold(self, wanted: bool) -> None:
        """wanted — кнопки нужны плееру: захватить, если ещё не захвачены; иначе отпустить."""
        if wanted == self._grabbed:
            return
        self._grabbed = wanted
        if wanted:
            self._call("GrabMediaPlayerKeys", GLib.Variant("(su)", (APPLICATION, CURRENT_TIME)))
        else:
            self._call("ReleaseMediaPlayerKeys", GLib.Variant("(s)", (APPLICATION,)))

    def stop(self) -> None:
        """Отпустить кнопки и отписаться от сигнала; при выходе плеера."""
        self.hold(False)
        self._connection.signal_unsubscribe(self._subscription)

    def _on_signal(self, _connection, _sender, _path, _interface, _signal,
                   parameters: GLib.Variant) -> None:
        application, key = parameters.unpack()
        # в журнал: без этой строки по журналу не понять, дошло ли нажатие кнопки гарнитуры
        log.info("медиакнопка %s для %s, кнопки %s", key, application,
                 "захвачены" if self._grabbed else "отпущены")
        if application == APPLICATION and self._grabbed:
            self.on_key(key)

    def _call(self, method: str, parameters: GLib.Variant) -> None:
        self._connection.call(BUS_NAME, OBJECT_PATH, INTERFACE, method, parameters, None,
                              Gio.DBusCallFlags.NONE, CALL_TIMEOUT_MS, None,
                              self._on_reply, method)

    def _on_reply(self, connection: Gio.DBusConnection, result: Gio.AsyncResult,
                  method: str) -> None:
        try:
            connection.call_finish(result)
        except GLib.Error as error:
            log.warning("медиакнопки: %s не прошёл: %s", method, error.message)
        else:
            log.info("медиакнопки: %s", method)
