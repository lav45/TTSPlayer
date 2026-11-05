"""Тесты TextSpeaker (контракт (10)): поддельный процесс синтеза — скрипт во временном каталоге,
звук — Playback с fakesink, главный плеер — запись hold/release или настоящий Player с
заглушкой MprisPause (D-Bus не зовётся)."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from tts_player.daemon_queue import DaemonQueue  # noqa: E402
from tts_player.daemon_settings import DaemonSettings  # noqa: E402
from tts_player.dictation_gate import DictationGate  # noqa: E402
from tts_player.player import Player  # noqa: E402
from tts_player.player_settings import Prefs  # noqa: E402
from tts_player.sessions import Sessions  # noqa: E402
from tts_player.text_speaker import TextSpeaker, TextState  # noqa: E402

LOOP_LIMIT_S = 10.0

WORKER = '''
import json
import signal
import sys
import time
import wave
from pathlib import Path

PLAN = json.loads({plan!r})
LOG = {log!r}


def note(line):
    with open(LOG, "a", encoding="utf-8") as log:
        log.write(line + "\\n")


def on_term(signum, frame):
    note("term")
    sys.exit(143)


def emit(message):
    print(json.dumps(message, ensure_ascii=False), flush=True)


signal.signal(signal.SIGTERM, on_term)
out = Path(sys.argv[1])
note("start " + sys.stdin.buffer.read().decode("utf-8") + " " + out.name)
for step in PLAN:
    kind = step[0]
    if kind == "sleep":
        time.sleep(step[1])
    elif kind == "count":
        emit({{"count": step[1]}})
    elif kind == "wav":
        index, seconds = step[1], step[2]
        path = out / f"{{index}}.wav"
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(b"\\x00\\x00" * int(8000 * seconds))
        start, end = step[3:5] if len(step) > 3 else (0, 0)
        emit({{"index": index, "path": str(path), "duration": seconds,
               "start": start, "end": end}})
    elif kind == "done":
        emit({{"done": True}})
    elif kind == "error":
        emit({{"error": step[1]}})
    elif kind == "exit":
        sys.exit(step[1])
'''


class FakePlayer:
    """Подменяет Player: запоминает hold/release."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def hold(self) -> None:
        self.calls.append("hold")

    def release(self) -> None:
        self.calls.append("release")

    def keep_others(self, paused: bool) -> None:
        self.calls.append(f"keep_others {paused}")


class FakePause:
    """Подменяет MprisPause: журнал вызовов; pause_playing отвечает сразу: кто-то встал."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.holding = False

    def pause_playing(self, done) -> None:
        self.calls.append("pause_playing")
        self.holding = True
        done(True)

    def resume(self) -> None:
        self.calls.append("resume")
        self.holding = False

    def stop(self) -> None:
        self.calls.append("stop")


class TextSpeakerCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.text_dir = self.runtime / "tts-player" / "text"
        self.log = self.root / "worker.log"
        self.worker = self.root / "fake_worker.py"
        self.player = FakePlayer()
        self.states: list[TextState] = []
        self.plays: list[tuple[str, float, float]] = []  # файл, start_s, длина в момент запуска
        self.stops = 0  # вызовы Playback.stop

    def make(self, plan: list, player=None, python: Path | None = None,
             dictation: DictationGate | None = None) -> TextSpeaker:
        self.worker.write_text(WORKER.format(plan=json.dumps(plan), log=str(self.log)))
        speaker = TextSpeaker(self.runtime, python or Path(sys.executable), self.worker,
                              player or self.player, audio_sink="fakesink",
                              dictation=dictation)
        self.addCleanup(speaker.shutdown)
        speaker.on_change = self.states.append
        playback = speaker._playback
        original = playback.play
        original_stop = playback.stop

        def play(path: Path, start_s: float = 0.0) -> None:
            self.plays.append((path.name, start_s, speaker.state().length_s))
            original(path, start_s)

        def stop() -> None:
            self.stops += 1
            original_stop()

        playback.play = play
        playback.stop = stop
        self.speaker = speaker
        return speaker

    def run_until(self, predicate, limit: float = LOOP_LIMIT_S) -> None:
        context = GLib.MainContext.default()
        deadline = time.monotonic() + limit
        while not predicate():
            if time.monotonic() > deadline:
                self.fail(f"не дождался; состояние {self.speaker.state()}")
            if not context.iteration(False):
                time.sleep(0.005)

    def status(self) -> str:
        return self.speaker.state().status

    def log_lines(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def starts(self) -> list[str]:
        return [line for line in self.log_lines() if line.startswith("start ")]


class TextSpeakerPlayTest(TextSpeakerCase):
    def test_initial_state_is_empty(self) -> None:
        speaker = self.make([])
        self.assertEqual(TextState("empty", 0.0, 0.0, ""), speaker.state())

    def test_blank_text_does_not_start(self) -> None:
        speaker = self.make([["count", 0], ["done"]])
        speaker.set_text("  \n")
        speaker.toggle_play_pause()
        self.assertEqual("empty", self.status())
        self.assertEqual([], self.player.calls)
        self.assertEqual([], self.starts())

    def test_play_holds_and_plays_first_before_last_arrives(self) -> None:
        speaker = self.make([["count", 3], ["wav", 0, 0.3], ["sleep", 0.6], ["wav", 1, 0.3],
                             ["sleep", 0.6], ["wav", 2, 0.3], ["done"]])
        speaker.set_text("Раз. Два. Три.")
        self.assertEqual("stopped", self.status())
        speaker.toggle_play_pause()
        self.assertEqual("synthesizing", self.status())
        self.assertEqual(["hold"], self.player.calls)
        self.run_until(lambda: self.status() == "stopped")
        self.assertEqual(["0.wav", "1.wav", "2.wav"], [name for name, _, _ in self.plays])
        self.assertAlmostEqual(0.3, self.plays[0][2])
        lengths = sorted({round(s.length_s, 3) for s in self.states})
        self.assertEqual([0.0, 0.3, 0.6, 0.9], lengths)
        self.assertIn("playing", [s.status for s in self.states])
        state = speaker.state()
        self.assertEqual(("stopped", 0.0, True, ""),
                         (state.status, state.position_s, speaker._complete, state.error))
        self.assertAlmostEqual(0.9, state.length_s)
        self.assertEqual(["hold", "release"], self.player.calls)
        self.assertEqual(["start Раз. Два. Три. 1"], self.starts())

    def test_replay_after_end_without_new_process(self) -> None:
        speaker = self.make([["count", 1], ["wav", 0, 0.2], ["done"]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "stopped")
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.assertEqual("playing", self.status())
        self.run_until(lambda: self.status() == "stopped")
        self.assertEqual(1, len(self.starts()))
        self.assertEqual(["0.wav", "0.wav"], [name for name, _, _ in self.plays])
        self.assertEqual(["hold", "release", "hold", "release"], self.player.calls)

    def test_pause_releases_keeps_others_and_resume_continues_from_position(self) -> None:
        """⏸ — главный плеер отпущен, но другие остаются на паузе: keep_others(True) раньше
        release; ▶ — hold раньше keep_others(False): для других озвучка не замолкает."""
        speaker = self.make([["count", 1], ["wav", 0, 1.0], ["done"]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker.state().position_s > 0.2)
        speaker.toggle_play_pause()
        state = speaker.state()
        self.assertEqual("paused", state.status)
        self.assertEqual(["hold", "keep_others True", "release"], self.player.calls)
        speaker.toggle_play_pause()
        self.assertEqual("playing", self.status())
        self.assertEqual(["hold", "keep_others True", "release", "hold", "keep_others False"],
                         self.player.calls)
        self.assertAlmostEqual(state.position_s, self.plays[-1][1], places=2)
        self.run_until(lambda: self.status() == "stopped")
        self.assertEqual(["hold", "keep_others True", "release", "hold", "keep_others False",
                          "release"], self.player.calls)

    def test_edit_while_paused_stops_keeping_others(self) -> None:
        speaker = self.make([["count", 1], ["wav", 0, 1.0], ["done"]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker.state().position_s > 0.2)
        speaker.toggle_play_pause()
        speaker.set_text("Два.")
        self.assertEqual("stopped", self.status())
        self.assertEqual(["hold", "keep_others True", "release", "keep_others False"],
                         self.player.calls)

    def test_clear_while_paused_stops_keeping_others(self) -> None:
        speaker = self.make([["count", 1], ["wav", 0, 1.0], ["done"]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker.state().position_s > 0.2)
        speaker.toggle_play_pause()
        speaker.set_text("")
        self.assertEqual("empty", self.status())
        self.assertEqual(["hold", "keep_others True", "release", "keep_others False"],
                         self.player.calls)

    def test_pause_during_synthesis_keeps_synthesizing(self) -> None:
        speaker = self.make([["count", 1], ["sleep", 0.3], ["wav", 0, 0.2, 0, 4], ["done"]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        speaker.toggle_play_pause()
        self.assertEqual("paused", self.status())
        self.run_until(lambda: speaker._complete)
        self.assertEqual(TextState("paused", 0.0, 0.2, "", (0, 4)), speaker.state())
        self.assertEqual([], self.plays)
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "stopped")
        self.assertEqual(["0.wav"], [name for name, _, _ in self.plays])

    def test_seek_within_synthesized(self) -> None:
        speaker = self.make([["count", 2], ["wav", 0, 0.5], ["wav", 1, 0.5], ["done"]])
        speaker.set_text("Раз. Два.")
        speaker.toggle_play_pause()
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker._complete)
        speaker.seek(5.0)
        self.assertAlmostEqual(1.0, speaker.state().position_s)
        speaker.seek(0.7)
        self.assertAlmostEqual(0.7, speaker.state().position_s)
        speaker.toggle_play_pause()
        name, start_s, _ = self.plays[-1]
        self.assertEqual("1.wav", name)
        self.assertAlmostEqual(0.2, start_s)
        self.run_until(lambda: self.status() == "stopped")

    def test_play_at_end_starts_from_beginning(self) -> None:
        speaker = self.make([["count", 1], ["wav", 0, 0.3], ["done"]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker._complete)
        speaker.seek(0.3)
        speaker.toggle_play_pause()
        self.assertEqual(("0.wav", 0.0), self.plays[-1][:2])
        self.run_until(lambda: self.status() == "stopped")


class TextSpeakerCancelTest(TextSpeakerCase):
    def test_set_text_during_synthesis_terminates_and_removes_dir(self) -> None:
        speaker = self.make([["count", 2], ["sleep", 30]])
        speaker.set_text("Раз. Два.")
        speaker.toggle_play_pause()
        self.run_until(lambda: len(self.starts()) == 1)
        self.assertTrue((self.text_dir / "1").is_dir())
        speaker.set_text("Другой.")
        self.assertIn("term", self.log_lines())
        self.assertFalse((self.text_dir / "1").exists())
        self.assertEqual(TextState("stopped", 0.0, 0.0, ""), speaker.state())
        self.assertEqual(["hold", "release"], self.player.calls)
        speaker.toggle_play_pause()
        self.run_until(lambda: len(self.starts()) == 2)
        self.assertEqual("start Другой. 2", self.starts()[1])
        self.assertTrue((self.text_dir / "2").is_dir())

    def test_set_text_after_end_removes_dir(self) -> None:
        speaker = self.make([["count", 1], ["wav", 0, 0.2], ["done"]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "stopped")
        speaker.set_text("Два.")
        self.assertFalse((self.text_dir / "1").exists())
        self.assertEqual(TextState("stopped", 0.0, 0.0, ""), speaker.state())
        speaker.set_text("")
        self.assertEqual("empty", self.status())

    def test_set_text_kills_worker_ignoring_sigterm(self) -> None:
        speaker = self.make([])
        self.worker.write_text(
            'import signal, sys, time\n'
            'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
            'sys.stdin.read()\n'
            f'open({str(self.log)!r}, "a").write("start упрямый 1\\n")\n'
            'time.sleep(60)\n')
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: len(self.starts()) == 1)
        started = time.monotonic()
        speaker.set_text("Два.")
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertFalse((self.text_dir / "1").exists())
        self.assertEqual("stopped", self.status())

    def test_set_text_kills_grandchildren_of_worker_group(self) -> None:
        speaker = self.make([])
        child_pid_file = self.root / "child.pid"
        self.worker.write_text(
            'import os, subprocess, sys, time\n'
            'os.setpgid(0, 0)\n'  # как настоящий synth_worker: лидер своей группы
            'sys.stdin.read()\n'
            'child = subprocess.Popen(["sleep", "60"])\n'
            f'open({str(child_pid_file)!r}, "w").write(str(child.pid))\n'
            'time.sleep(60)\n')
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(child_pid_file.exists)
        child_pid = int(child_pid_file.read_text())
        speaker.set_text("Два.")
        self.assertTrue(self.wait_gone(child_pid), "внук процесса синтеза пережил set_text")

    def test_worker_argv_has_isolated_flag(self) -> None:
        speaker = self.make([])
        argv_file = self.root / "argv.json"
        self.worker.write_text(
            'import json, sys\n'
            f'open({str(argv_file)!r}, "w").write(json.dumps([sys.flags.safe_path, sys.path[0]]))\n'
            'import time; time.sleep(60)\n')
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(argv_file.exists)
        time.sleep(0.1)
        safe_path, first = json.loads(argv_file.read_text())
        self.assertTrue(safe_path)  # -P: каталог скрипта не в sys.path, queue.py не затеняет stdlib
        self.assertNotEqual(str(self.root), first)

    @staticmethod
    def wait_gone(pid: int, limit: float = 3.0) -> bool:
        """Процесс исчез (зомби до подбора init считается исчезнувшим)."""
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            try:
                state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
            except OSError:
                return True
            if state == "Z":
                return True
            time.sleep(0.02)
        return False

    def test_shutdown_kills_process_removes_dir_and_releases(self) -> None:
        speaker = self.make([["count", 2], ["sleep", 30]])
        speaker.set_text("Раз. Два.")
        speaker.toggle_play_pause()
        self.run_until(lambda: len(self.starts()) == 1)
        speaker.shutdown()
        self.assertIn("term", self.log_lines())
        self.assertFalse((self.text_dir / "1").exists())
        self.assertEqual(["hold", "release"], self.player.calls)

    def test_shutdown_while_stopped_releases(self) -> None:
        speaker = self.make([])
        speaker.shutdown()
        self.assertEqual(["release"], self.player.calls)

    def test_cleanup_leftovers_keeps_inbox(self) -> None:
        speaker = self.make([])
        (self.text_dir / "3").mkdir(parents=True)
        (self.text_dir / "3" / "0.wav").write_bytes(b"x")
        (self.text_dir / "4.part").write_bytes(b"x")
        inbox = self.runtime / "tts-player" / "inbox"
        inbox.mkdir()
        (inbox / "a.wav").write_bytes(b"x")
        speaker.cleanup_leftovers()
        self.assertEqual([], list(self.text_dir.iterdir()))
        self.assertTrue((inbox / "a.wav").exists())

    def test_cleanup_leftovers_without_text_dir(self) -> None:
        self.make([]).cleanup_leftovers()
        self.assertFalse(self.text_dir.exists())


class TextSpeakerErrorTest(TextSpeakerCase):
    def test_error_line_after_ready_sentence_plays_it(self) -> None:
        speaker = self.make([["count", 2], ["wav", 0, 0.3], ["error", "сбой синтеза"], ["exit", 1]])
        speaker.set_text("Раз. Два.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "error")
        state = speaker.state()
        self.assertEqual("сбой синтеза", state.error)
        self.assertFalse(speaker._complete)
        self.assertAlmostEqual(0.3, state.length_s)
        self.assertEqual(["0.wav"], [name for name, _, _ in self.plays])
        self.assertEqual(["hold", "release"], self.player.calls)

    def test_ready_sentence_replays_after_error_without_new_process(self) -> None:
        speaker = self.make([["count", 2], ["wav", 0, 0.2], ["error", "сбой синтеза"], ["exit", 1]])
        speaker.set_text("Раз. Два.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "error")
        speaker.toggle_play_pause()
        self.assertEqual("playing", self.status())
        self.run_until(lambda: self.status() == "error")
        self.assertEqual(["0.wav", "0.wav"], [name for name, _, _ in self.plays])
        self.assertEqual(1, len(self.starts()))

    def test_exit_2_with_error_line(self) -> None:
        speaker = self.make([["error", "import claude_code_tts: нет пакета"], ["exit", 2]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker.state().error.startswith("синтез недоступен"))
        self.assertEqual("error", self.status())
        self.assertEqual("синтез недоступен: import claude_code_tts: нет пакета", speaker.state().error)
        self.assertEqual([], self.plays)
        self.assertEqual(["hold", "release"], self.player.calls)

    def test_exit_2_without_error_line_is_unavailable(self) -> None:
        speaker = self.make([["exit", 2]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker.state().error.startswith("синтез недоступен: "))
        self.assertEqual("error", self.status())

    def test_play_after_error_without_sound_starts_new_process(self) -> None:
        speaker = self.make([["error", "нет голоса"], ["exit", 1]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "error")
        self.assertTrue((self.text_dir / "1").exists())
        speaker.toggle_play_pause()
        self.assertEqual(TextState("synthesizing", 0.0, 0.0, ""), speaker.state())
        self.assertFalse((self.text_dir / "1").exists())
        self.run_until(lambda: self.status() == "error")
        self.assertEqual(2, len(self.starts()))

    def test_exit_code_without_error_line(self) -> None:
        speaker = self.make([["count", 1], ["exit", 3]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "error")
        self.assertIn("3", speaker.state().error)
        self.assertEqual(["hold", "release"], self.player.calls)

    def test_exit_0_without_done(self) -> None:
        speaker = self.make([["count", 1]])
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "error")
        self.assertNotEqual("", speaker.state().error)

    def test_process_not_started(self) -> None:
        speaker = self.make([], python=self.root / "нет-интерпретатора")
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        state = speaker.state()
        self.assertEqual("error", state.status)
        self.assertNotEqual("", state.error)
        self.assertEqual([], self.player.calls)  # звучать нечему — главный плеер не тронут

    def test_undecodable_output_is_error(self) -> None:
        speaker = self.make([])
        self.worker.write_text('import sys, time\nsys.stdin.read()\n'
                               'sys.stdout.buffer.write(b"\\xff\\xfe\\n")\n'
                               'sys.stdout.flush()\ntime.sleep(30)\n')
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "error")
        self.assertNotEqual("", speaker.state().error)
        self.assertIsNone(speaker._run)

    def test_garbage_line_is_error(self) -> None:
        speaker = self.make([["count", 1], ["sleep", 30]])
        self.worker.write_text('import sys, time\nsys.stdin.read()\nprint("шум", flush=True)\n'
                               'time.sleep(30)\n')
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "error")
        self.assertIn("шум", speaker.state().error)


class TextSpeakerDictationTest(TextSpeakerCase):
    """Ворота диктовки: закрыты — свой текст молчит, статус и удержание главного плеера как
    при звуке; открылись — с начала прерванного предложения. gap_ms=0: ворота меняются сразу."""

    def setUp(self) -> None:
        super().setUp()
        self.gate = DictationGate(gap_ms=0)

    def play_second_sentence(self) -> TextSpeaker:
        """Звучит второе предложение (начало — 0.3 с), уже не с его начала."""
        speaker = self.make([["count", 2], ["wav", 0, 0.3, 0, 4], ["wav", 1, 1.0, 5, 9],
                             ["done"]], dictation=self.gate)
        speaker.set_text("Раз. Два.")
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker.state().position_s > 0.5)
        self.assertEqual("1.wav", self.plays[-1][0])
        return speaker

    def test_closing_stops_sound_at_sentence_start_and_keeps_playing(self) -> None:
        speaker = self.play_second_sentence()
        plays, stops = len(self.plays), self.stops
        self.gate.set_dictating(True)
        self.assertEqual(stops + 1, self.stops)
        self.assertEqual(plays, len(self.plays))
        state = speaker.state()
        self.assertEqual("playing", state.status)
        self.assertAlmostEqual(0.3, state.position_s)
        self.assertEqual(["hold"], self.player.calls)

    def test_opening_plays_interrupted_sentence_from_its_start(self) -> None:
        speaker = self.play_second_sentence()
        self.gate.set_dictating(True)
        self.gate.set_dictating(False)
        self.assertEqual(("1.wav", 0.0), self.plays[-1][:2])
        self.assertEqual("playing", self.status())
        self.run_until(lambda: self.status() == "stopped")
        self.assertEqual(["hold", "release"], self.player.calls)

    def test_first_sentence_waits_for_gate(self) -> None:
        self.gate.set_dictating(True)
        speaker = self.make([["count", 1], ["wav", 0, 0.2, 0, 4], ["done"]],
                            dictation=self.gate)
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.assertEqual("synthesizing", self.status())
        self.run_until(lambda: speaker._complete)
        self.assertEqual([], self.plays)
        self.assertEqual(TextState("playing", 0.0, 0.2, "", (0, 4)), speaker.state())
        self.assertEqual(["hold"], self.player.calls)
        self.gate.set_dictating(False)
        self.assertEqual([("0.wav", 0.0)], [play[:2] for play in self.plays])
        self.run_until(lambda: self.status() == "stopped")

    def test_synthesis_error_while_closed_keeps_waiting_sentence(self) -> None:
        self.gate.set_dictating(True)
        speaker = self.make([["count", 2], ["wav", 0, 0.2], ["error", "сбой"]],
                            dictation=self.gate)
        speaker.set_text("Раз. Два.")
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker._synth_failed)
        self.assertEqual("playing", self.status())
        self.gate.set_dictating(False)
        self.assertEqual([("0.wav", 0.0)], [play[:2] for play in self.plays])
        self.run_until(lambda: self.status() == "error")
        self.assertEqual("сбой", speaker.state().error)

    def test_pause_while_closed_stays_paused_after_opening(self) -> None:
        speaker = self.play_second_sentence()
        self.gate.set_dictating(True)
        speaker.toggle_play_pause()
        state = speaker.state()
        self.assertEqual("paused", state.status)
        self.assertAlmostEqual(0.3, state.position_s)
        plays = len(self.plays)
        self.gate.set_dictating(False)
        self.assertEqual(plays, len(self.plays))
        self.assertEqual("paused", self.status())
        self.assertEqual(["hold", "keep_others True", "release"], self.player.calls)

    def test_seek_while_closed_does_not_sound(self) -> None:
        speaker = self.play_second_sentence()
        self.gate.set_dictating(True)
        plays = len(self.plays)
        speaker.seek(0.1)
        self.assertEqual(plays, len(self.plays))
        self.assertEqual(TextState("playing", 0.1, 1.3, "", (0, 4)), speaker.state())
        self.gate.set_dictating(False)
        self.assertEqual(("0.wav", 0.1), self.plays[-1][:2])

    def test_gate_after_shutdown_does_nothing(self) -> None:
        speaker = self.play_second_sentence()
        speaker.shutdown()
        states, plays, stops = len(self.states), len(self.plays), self.stops
        self.gate.set_dictating(True)
        self.gate.set_dictating(False)
        self.assertEqual((states, plays, stops), (len(self.states), len(self.plays), self.stops))


class TextSpeakerPauseTest(TextSpeakerCase):
    """Пауза других плееров на свой текст — через главный Player в удержании и общий
    MprisPause; тишины до речи (gap_ms) у своего текста нет: его звук идёт своим Playback."""

    def setUp(self) -> None:
        super().setUp()
        self.pause = FakePause()
        self.main = Player(self.runtime, "fakesink", pause=self.pause,
                           sessions=Sessions(self.runtime / "sessions.json"),
                           daemon_queue=DaemonQueue(self.runtime / "daemon-queue"),
                           daemon_settings=DaemonSettings(self.runtime / "claude-tts"))
        self.main_down = False  # выход главного проверяет сам тест
        self.addCleanup(lambda: self.main_down or self.main.shutdown())

    def test_play_pauses_others_once_and_sounds_without_gap(self) -> None:
        speaker = self.make([["count", 1], ["wav", 0, 0.2], ["done"]], player=self.main)
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.run_until(lambda: self.plays, limit=Prefs().gap_ms / 1000 - 0.5)
        self.run_until(lambda: self.status() == "stopped")
        self.assertEqual(["pause_playing"], self.pause.calls)  # продолжение — через gap_ms тишины

    def test_pause_does_not_resume_at_once(self) -> None:
        speaker = self.make([["count", 1], ["wav", 0, 1.0], ["done"]], player=self.main)
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "playing")
        speaker.toggle_play_pause()
        self.assertEqual(["pause_playing"], self.pause.calls)

    def test_shutdown_resumes_others(self) -> None:
        speaker = self.make([["count", 1], ["sleep", 30]], player=self.main)
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        speaker.shutdown()
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.main_down = True
        self.main.shutdown()
        self.assertEqual(["pause_playing", "resume", "stop"], self.pause.calls)
        self.assertEqual("idle", self.main.state().status)


class TextSpeakerSharedDictationTest(TextSpeakerCase):
    """Одни ворота диктовки (gap_ms=0) на главный Player и свой текст, как в процессе: закрылись,
    пока звучит свой текст, — он молчит на начале предложения, главный плеер остаётся в
    удержании, другие плееры стоят; открылись — свой текст с начала того же предложения."""

    def setUp(self) -> None:
        super().setUp()
        self.pause = FakePause()
        self.gate = DictationGate(gap_ms=0)
        self.main = Player(self.runtime, "fakesink", pause=self.pause,
                           sessions=Sessions(self.runtime / "sessions.json"),
                           daemon_queue=DaemonQueue(self.runtime / "daemon-queue"),
                           daemon_settings=DaemonSettings(self.runtime / "claude-tts"),
                           dictation=self.gate)
        self.addCleanup(self.main.shutdown)

    def test_own_text_waits_for_gate_while_main_stays_held(self) -> None:
        speaker = self.make([["count", 2], ["wav", 0, 0.3], ["wav", 1, 1.0], ["done"]],
                            player=self.main, dictation=self.gate)
        speaker.set_text("Раз. Два.")
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker.state().position_s > 0.5)
        self.assertEqual("1.wav", self.plays[-1][0])
        plays = len(self.plays)
        self.gate.set_dictating(True)
        state = speaker.state()
        self.assertEqual(("playing", plays), (state.status, len(self.plays)))
        self.assertAlmostEqual(0.3, state.position_s)
        self.assertTrue(self.main._held)
        # вторая — от начала диктовки: на паузу и тех, кто заиграл, пока звучал свой текст
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)
        self.gate.set_dictating(False)
        self.assertEqual(("1.wav", 0.0), self.plays[-1][:2])
        self.assertEqual(plays + 1, len(self.plays))
        self.assertTrue(self.main._held)
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)
        self.run_until(lambda: self.status() == "stopped")

    def test_dictation_while_own_text_paused_pauses_others_playing_again(self) -> None:
        """Свой текст на паузе держит других; музыку включили руками — диктовка ставит на паузу
        и её, как на экране сессий."""
        speaker = self.make([["count", 1], ["wav", 0, 1.0], ["done"]],
                            player=self.main, dictation=self.gate)
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "playing")
        speaker.toggle_play_pause()
        self.assertEqual(["pause_playing"], self.pause.calls)
        self.gate.set_dictating(True)
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)
        self.gate.set_dictating(False)
        self.assertEqual(["pause_playing", "pause_playing"], self.pause.calls)


if __name__ == "__main__":
    unittest.main()


class TextSpeakerMarksTest(TextSpeakerCase):
    """Звучащее предложение: его место в тексте под позицией."""

    def paused_at(self, position_s: float) -> TextState:
        # «Раз два.» — первые 0.7 с, «Три.» — следующие 1.0 с
        speaker = self.make([["count", 2], ["wav", 0, 0.7, 0, 8], ["wav", 1, 1.0, 9, 13],
                             ["done"]])
        speaker.set_text("Раз два. Три.")
        speaker.toggle_play_pause()
        self.run_until(lambda: speaker._complete)
        speaker.toggle_play_pause()
        speaker.seek(position_s)
        return speaker.state()

    def test_first_sentence(self) -> None:
        self.assertEqual((0, 8), self.paused_at(0.2).sentence)
        self.assertEqual((0, 8), self.paused_at(0.6).sentence)

    def test_second_sentence(self) -> None:
        self.assertEqual((9, 13), self.paused_at(1.0).sentence)

    def test_no_sentence_when_stopped_or_empty(self) -> None:
        speaker = self.make([["count", 1], ["wav", 0, 0.1, 0, 4], ["done"]])
        self.assertIsNone(speaker.state().sentence)
        speaker.set_text("Раз.")
        speaker.toggle_play_pause()
        self.run_until(lambda: self.status() == "stopped")
        self.assertIsNone(speaker.state().sentence)
