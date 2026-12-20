"""Тесты MediaKeys: поддельный демон медиакнопок на временной шине Gio.TestDBus."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import unittest

from gi.repository import Gio, GLib

from tests.mpris_fake import FakeBus
from tests.test_mpris_pause import spin
from tts_player.media_keys import APPLICATION, BUS_NAME, INTERFACE, OBJECT_PATH, MediaKeys

DAEMON_XML = """<node><interface name="org.gnome.SettingsDaemon.MediaKeys">
<method name="GrabMediaPlayerKeys"><arg type="s" direction="in"/><arg type="u" direction="in"/></method>
<method name="ReleaseMediaPlayerKeys"><arg type="s" direction="in"/></method>
<signal name="MediaPlayerKeyPressed"><arg type="s"/><arg type="s"/></signal>
</interface></node>"""


class FakeDaemon:
    """csd-media-keys: пишет вызовы захвата в calls, press() шлёт сигнал нажатия."""

    def __init__(self, bus: FakeBus) -> None:
        self.calls: list[tuple] = []
        self._connection = bus.connect()
        node = Gio.DBusNodeInfo.new_for_xml(DAEMON_XML)
        self._connection.register_object(OBJECT_PATH, node.interfaces[0], self._on_call, None, None)
        self._connection.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "RequestName",
            GLib.Variant("(su)", (BUS_NAME, 0)), None, Gio.DBusCallFlags.NONE, -1, None)

    def _on_call(self, _connection, _sender, _path, _interface, method, parameters, invocation):
        self.calls.append((method, parameters.unpack()[0]))
        invocation.return_value(None)

    def press(self, application: str, key: str) -> None:
        self._connection.emit_signal(None, OBJECT_PATH, INTERFACE, "MediaPlayerKeyPressed",
                                     GLib.Variant("(ss)", (application, key)))


class MediaKeysTest(unittest.TestCase):
    def setUp(self) -> None:
        self.bus = FakeBus()
        self.addCleanup(self.bus.down)
        self.daemon = FakeDaemon(self.bus)
        self.keys = MediaKeys(self.bus.connect())
        self.pressed: list[str] = []
        self.keys.on_key = self.pressed.append

    def test_grab_and_release_once(self) -> None:
        self.keys.hold(True)
        self.keys.hold(True)
        self.keys.hold(False)
        self.keys.hold(False)
        expected = [("GrabMediaPlayerKeys", APPLICATION), ("ReleaseMediaPlayerKeys", APPLICATION)]
        self.assertTrue(spin(lambda: self.daemon.calls == expected))

    def test_key_reaches_only_while_grabbed(self) -> None:
        self.daemon.press(APPLICATION, "Play")
        spin()
        self.keys.hold(True)
        self.daemon.press("other", "Play")
        self.daemon.press(APPLICATION, "Pause")
        self.assertTrue(spin(lambda: self.pressed == ["Pause"]))

    def test_grab_and_press_are_logged(self) -> None:
        with self.assertLogs("tts_player.media_keys", "INFO") as logs:
            self.keys.hold(True)
            self.assertTrue(spin(lambda: len(logs.output) == 1))
            self.daemon.press(APPLICATION, "Pause")
            self.assertTrue(spin(lambda: self.pressed == ["Pause"]))
        self.assertEqual(["INFO:tts_player.media_keys:медиакнопки: GrabMediaPlayerKeys",
                          f"INFO:tts_player.media_keys:медиакнопка Pause для {APPLICATION}, кнопки захвачены"],
                         logs.output)

    def test_no_daemon_is_not_an_error(self) -> None:
        bus = FakeBus()
        self.addCleanup(bus.down)
        keys = MediaKeys(bus.connect())
        with self.assertLogs("tts_player.media_keys", "WARNING"):
            keys.hold(True)
            spin(limit_ms=1500)

    def test_stop_releases(self) -> None:
        self.keys.hold(True)
        self.keys.stop()
        self.assertTrue(spin(lambda: self.daemon.calls[-1:] == [("ReleaseMediaPlayerKeys",
                                                                 APPLICATION)]))


if __name__ == "__main__":
    unittest.main()
