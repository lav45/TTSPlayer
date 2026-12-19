import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import unittest
from unittest import mock

from tts_player.throttled_write import ThrottledWrite

INTERVAL = 1.0


class ThrottledWriteTest(unittest.TestCase):
    """Запись не чаще раза в INTERVAL: время — заглушка monotonic, таймер — заглушка GLib."""

    def setUp(self) -> None:
        glib = mock.patch("tts_player.throttled_write.GLib")
        self.glib = glib.start()
        self.addCleanup(glib.stop)
        clock = mock.patch("tts_player.throttled_write.time.monotonic", return_value=100.0)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.writes = 0
        self.writer = ThrottledWrite(INTERVAL, self.write)

    def write(self) -> None:
        self.writes += 1

    def test_first_change_is_written_at_once_and_next_within_interval_by_timer(self) -> None:
        self.writer.changed(at_once=False)
        self.writer.changed(at_once=False)
        self.writer.changed(at_once=False)
        self.assertEqual((1, 1), (self.writes, self.glib.timeout_add.call_count))
        self.glib.timeout_add.call_args.args[1]()
        self.assertEqual(2, self.writes)

    def test_at_once_writes_within_interval(self) -> None:
        self.writer.changed(at_once=False)
        self.writer.changed(at_once=True)
        self.assertEqual(2, self.writes)

    def test_cancel_drops_pending_write_and_its_timer(self) -> None:
        self.writer.changed(at_once=False)
        self.writer.changed(at_once=False)
        self.writer.cancel()
        self.writer.flush()
        self.assertEqual(1, self.writes)
        self.glib.source_remove.assert_called_once_with(self.glib.timeout_add.return_value)


if __name__ == "__main__":
    unittest.main()
