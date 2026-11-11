"""Тесты DictationGate: ворота закрыты, пока идёт диктовка, и открыты сразу с её концом."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import unittest

from tts_player.dictation_gate import DictationGate


class DictationGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.calls: list[bool] = []
        self.gate = DictationGate()
        self.addCleanup(self.gate.stop)
        self.gate.subscribe(lambda: self.calls.append(self.gate.closed()))

    def test_open_at_start(self) -> None:
        self.assertFalse(self.gate.closed())

    def test_dictation_closes_once(self) -> None:
        self.gate.set_dictating(True)
        self.assertTrue(self.gate.closed())
        self.assertEqual([True], self.calls)

    def test_end_opens_at_once(self) -> None:
        self.gate.set_dictating(True)
        self.gate.set_dictating(False)
        self.assertFalse(self.gate.closed())
        self.assertEqual([True, False], self.calls)

    def test_same_value_changes_nothing(self) -> None:
        self.gate.set_dictating(False)
        self.assertEqual([], self.calls)
        self.gate.set_dictating(True)
        self.gate.set_dictating(True)
        self.assertEqual([True], self.calls)
        self.gate.set_dictating(False)
        self.gate.set_dictating(False)
        self.assertEqual([True, False], self.calls)

    def test_stop_ends_callbacks(self) -> None:
        self.gate.set_dictating(True)
        self.gate.stop()
        self.gate.set_dictating(False)
        self.assertEqual([True], self.calls)

    def test_subscriber_error_does_not_break_gate(self) -> None:
        gate = DictationGate()
        self.addCleanup(gate.stop)
        seen: list[bool] = []

        def broken() -> None:
            raise RuntimeError("сбой подписчика")

        gate.subscribe(broken)
        gate.subscribe(lambda: seen.append(gate.closed()))
        with self.assertLogs("tts_player.dictation_gate", "ERROR"):
            gate.set_dictating(True)
        self.assertEqual([True], seen)

    def test_stop_from_subscriber_skips_the_rest(self) -> None:
        gate = DictationGate()
        self.addCleanup(gate.stop)
        seen: list[bool] = []
        gate.subscribe(gate.stop)
        gate.subscribe(lambda: seen.append(gate.closed()))
        gate.set_dictating(True)
        self.assertEqual([], seen)


if __name__ == "__main__":
    unittest.main()
