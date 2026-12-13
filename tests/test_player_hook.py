"""Тесты хуков Claude Code (tts_player.hook_command, bin/tts-player-hook).

claude-tts — заглушка первой в PATH: пишет аргументы, окружение и stdin в records/; на
`daemon start` поднимает процесс с claude-tts в команде и кладёт его PID в daemon.pid. Плеер —
заглушка API (tests/fake_player_api.py) по адресу TTS_PLAYER_URL; запуск плеера — заглушка вместо
bin/tts-player: она пишет аргументы, а тест в ответ поднимает API (launches_api). HOME (config.json,
daemon.pid) и каталог состояния — временные.
"""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import io
import json
import os
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.fake_player_api import FakePlayerApi
from tts_player import hook_command

HOOK = Path(__file__).resolve().parent.parent / "bin" / "tts-player-hook"


class HookCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        (self.home / ".claude-tts").mkdir(parents=True)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.records = self.root / "records"
        self.records.mkdir()
        self.stubs = self.root / "stubs"
        self.stubs.mkdir()
        self.sleepers: list[int] = []
        self.addCleanup(self.kill_sleepers)
        self.stub_claude_tts()
        self.player = self.stubs / "tts-player"
        self.player.write_text(f'#!/bin/bash\necho "$*" >> "{self.records}/player.args"\n')
        self.player.chmod(0o755)
        self.config_mode("queue")
        self.api = FakePlayerApi(self.root)
        self.addCleanup(self.api.stop)
        self.launches_api = True  # запуск плеера (заглушка) поднимает API
        self.watching = threading.Event()
        self.addCleanup(self.watching.set)
        threading.Thread(target=self.start_api_on_launch, daemon=True).start()
        env = {"PATH": f"{self.stubs}:{os.environ.get('PATH', '')}",
               "XDG_RUNTIME_DIR": str(self.runtime), "HOME": str(self.home),
               "TTS_PLAYER_URL": self.api.url}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def start_api_on_launch(self) -> None:
        """Заглушка запуска плеера записала аргументы — плеер «стартовал»: API отвечает."""
        while not self.watching.wait(0.02):
            if (self.records / "player.args").exists():
                if self.launches_api:
                    self.api.start()
                return

    def kill_sleepers(self) -> None:
        pid_file = self.home / ".claude-tts" / "daemon.pid"
        if pid_file.exists():
            self.sleepers.append(int(pid_file.read_text()))
        for pid in self.sleepers:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def stub_claude_tts(self, starts_daemon: bool = True, body: str = "") -> None:
        start = (f'if [ "$*" = "daemon start" ]; then\n'
                 f'  (exec -a claude-tts-daemon sleep 30) &\n'
                 f'  echo $! > "{self.home}/.claude-tts/daemon.pid"\n'
                 f'fi\n') if starts_daemon else ""
        path = self.stubs / "claude-tts"
        path.write_text(
            "#!/bin/bash\n"
            f'echo "$*" >> "{self.records}/claude-tts.args"\n'
            f'echo "session=$CLAUDE_TTS_SESSION player=$CLAUDE_TTS_PLAYER_URL" > "{self.records}/claude-tts.env"\n'
            f'[ "$1" = daemon ] || cat > "{self.records}/claude-tts.stdin"\n'
            + start + body)
        path.chmod(0o755)

    def config_mode(self, mode: str | None) -> None:
        data = {} if mode is None else {"mode": mode}
        (self.home / ".claude-tts" / "config.json").write_text(json.dumps(data))

    def running_daemon(self, argv: list[str]) -> None:
        proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)  # раньше kill_sleepers в очереди — значит, после него
        self.addCleanup(proc.kill)
        (self.home / ".claude-tts" / "daemon.pid").write_text(f"{proc.pid}\n")

    def hook(self, event: str, payload: dict | str) -> tuple[int, str, str]:
        stdin = io.StringIO(payload if isinstance(payload, str) else json.dumps(payload))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = hook_command.main([event], stdin, self.home, self.player)
        return code, out.getvalue(), err.getvalue()

    def start(self, session: str = "u1", cwd: str = "/p/X") -> tuple[int, str, str]:
        result = self.hook("start", {"session_id": session, "cwd": cwd, "source": "startup"})
        self.assertEqual("", result[1], "stdout start должен быть пуст")
        return result

    def end(self, session: str = "u1", reason: str = "other", cwd: str | None = None):
        data = {"session_id": session, "reason": reason, "cwd": cwd}
        result = self.hook("end", {k: v for k, v in data.items() if v is not None})
        self.assertEqual("", result[1], "stdout end должен быть пуст")
        return result

    def hook_log(self) -> str:
        path = self.runtime / "tts-player" / "hook.log"
        return path.read_text() if path.exists() else ""

    def record(self, name: str, wait: float = 3.0) -> str | None:
        """Запись заглушки; ждёт файл (отвязанный процесс пишет позже)."""
        path = self.records / name
        deadline = time.monotonic() + wait
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        return path.read_text().strip() if path.exists() else None

    def control_requests(self) -> list[dict]:
        """Запросы сессий, которые плеер выполнил, в порядке прихода."""
        requests = []
        for call in self.api.player.calls:
            request = {"op": call[0], "session": call[1]}
            if len(call) > 2:
                request["cwd"] = call[2]
            requests.append(request)
        return requests

    def hold_player(self) -> None:
        """Плеер запущен: API отвечает."""
        self.api.start()

    def list_session(self, session: str, active: bool = True) -> None:
        """Сессия в списке плеера (active — открыта)."""
        sessions = self.api.player.sessions
        sessions.add(session, "/p/X")
        if active:
            sessions.select(session)


class StartTest(HookCase):
    def test_daemon_absent_is_started(self) -> None:
        code, _out, err = self.start()
        self.assertEqual(0, code, err)
        self.assertEqual("daemon start", self.record("claude-tts.args"))
        self.assertIn("демон запущен", self.hook_log())

    def test_running_daemon_is_left_alone(self) -> None:
        self.running_daemon(["bash", "-c", "exec -a claude-tts sleep 30"])  # команда — «claude-tts 30»
        self.assertEqual(0, self.start()[0])
        self.assertIsNone(self.record("claude-tts.args", wait=0.2))
        self.assertIn("демон уже запущен", self.hook_log())

    def test_foreign_pid_counts_as_no_daemon(self) -> None:
        self.running_daemon(["sleep", "30"])
        self.assertEqual(0, self.start()[0])
        self.assertEqual("daemon start", self.record("claude-tts.args"))

    def test_dead_pid_counts_as_absent(self) -> None:
        (self.home / ".claude-tts" / "daemon.pid").write_text("999999999\n")
        self.assertEqual(0, self.start()[0])
        self.assertEqual("daemon start", self.record("claude-tts.args"))

    def test_failed_start_reports_it(self) -> None:
        self.stub_claude_tts(starts_daemon=False)
        self.assertEqual(0, self.start()[0])
        self.assertIn("демон не запустился", self.hook_log())
        self.assertNotIn("демон запущен", self.hook_log())

    def test_player_started_with_tray_and_session_added(self) -> None:
        code, _out, err = self.start(session="u1", cwd="/p/X")
        self.assertEqual(0, code, err)
        self.assertEqual("--tray", self.record("player.args"))
        self.assertIn("плеер запущен", self.hook_log())
        self.assertEqual([{"op": "add", "session": "u1", "cwd": "/p/X"}], self.control_requests())
        self.assertIn("сессия в списке плеера", self.hook_log())

    def test_player_not_answering_fails_hook(self) -> None:
        """Плеер запущен, но API не ответил за PLAYER_START_WAIT: сессия не добавлена, хук — ошибка."""
        self.launches_api = False
        with mock.patch.object(hook_command, "PLAYER_START_WAIT", 0.3):
            code, _out, err = self.start()
        self.assertEqual(1, code)
        self.assertIn("/health", err)
        self.assertIn("player.log", self.hook_log())
        self.assertEqual([], self.control_requests())

    def test_player_already_running_is_not_started_again(self) -> None:
        self.hold_player()
        self.assertEqual(0, self.start()[0])
        self.assertIsNone(self.record("player.args", wait=0.3))
        self.assertIn("плеер уже запущен", self.hook_log())
        self.assertIn("сессия в списке плеера", self.hook_log())

    def test_mode_not_queue_starts_nothing(self) -> None:
        for mode in ("direct", None):
            with self.subTest(mode=mode):
                self.config_mode(mode)
                self.assertEqual(0, self.start()[0])
                self.assertIn("режим claude-tts не queue", self.hook_log())
        (self.home / ".claude-tts" / "config.json").write_text("{broken")
        self.assertEqual(0, self.start()[0])
        self.assertIsNone(self.record("claude-tts.args", wait=0.2))
        self.assertIsNone(self.record("player.args", wait=0.2))
        self.assertEqual([], self.control_requests())

    def test_event_line_in_log(self) -> None:
        self.start(session="u1", cwd="/p/X")
        first = self.hook_log().splitlines()[0]
        self.assertRegex(first, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d start u1 source=startup reason= cwd=/p/X$")

    def test_missing_claude_tts_exits_1(self) -> None:
        (self.stubs / "claude-tts").unlink()
        with mock.patch.dict(os.environ, {"PATH": str(self.stubs)}):
            code, _out, err = self.start()
        self.assertEqual(1, code)
        self.assertIn("claude-tts", err)

    def test_without_cwd_fails(self) -> None:
        code, _out, err = self.hook("start", {"session_id": "u1"})
        self.assertEqual(1, code)
        self.assertIn("cwd", err)

    def test_without_runtime_dir_fails(self) -> None:
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": ""}), \
                mock.patch("tts_player.runtime_dir.platform.system", return_value="Linux"):
            code, _out, err = self.start()
        self.assertEqual(1, code)
        self.assertIn("XDG_RUNTIME_DIR", err)


class EndTest(HookCase):
    def setUp(self) -> None:
        super().setUp()
        self.hold_player()
        self.list_session("u1")

    def test_end_removes_session_and_starts_nothing(self) -> None:
        self.assertEqual(0, self.end(reason="logout")[0])
        self.assertEqual([{"op": "remove", "session": "u1"}], self.control_requests())
        self.assertIsNone(self.record("claude-tts.args", wait=0.2))
        self.assertIsNone(self.record("player.args", wait=0.2))

    def claude_session(self, pid: int, session: str = "u1", proc_start: str | None = None) -> None:
        """Запись реестра Claude Code ~/.claude/sessions/<pid>.json."""
        sessions = self.home / ".claude" / "sessions"
        sessions.mkdir(parents=True, exist_ok=True)
        if proc_start is None:
            proc_start = hook_command.proc_stat(pid)[1]
        (sessions / f"{pid}.json").write_text(
            json.dumps({"pid": pid, "sessionId": session, "procStart": proc_start}))

    def other_claude(self) -> int:
        proc = subprocess.Popen(["sleep", "30"])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc.pid

    def test_end_keeps_session_open_in_another_process(self) -> None:
        self.claude_session(self.other_claude())
        self.assertEqual(0, self.end()[0])
        self.assertEqual([], self.control_requests())
        self.assertIn("не убирается", self.hook_log())

    def test_end_removes_when_only_own_process_holds_session(self) -> None:
        self.claude_session(os.getppid())
        self.claude_session(os.getpid())
        self.end()
        self.assertEqual([{"op": "remove", "session": "u1"}], self.control_requests())

    def test_end_removes_when_other_process_has_another_session(self) -> None:
        self.claude_session(self.other_claude(), session="u2")
        self.end()
        self.assertEqual([{"op": "remove", "session": "u1"}], self.control_requests())

    def test_end_removes_when_pid_reused_by_another_process(self) -> None:
        self.claude_session(self.other_claude(), proc_start="1")
        self.end()
        self.assertEqual([{"op": "remove", "session": "u1"}], self.control_requests())

    def test_end_removes_when_registered_process_is_dead(self) -> None:
        proc = subprocess.Popen(["true"])
        start = hook_command.proc_stat(proc.pid)
        proc.wait()
        self.claude_session(proc.pid, proc_start=start[1] if start else "0")
        self.end()
        self.assertEqual([{"op": "remove", "session": "u1"}], self.control_requests())

    def test_end_clear_calls_session_clear_with_cwd(self) -> None:
        self.assertEqual(0, self.end(reason="clear", cwd="/p/X")[0])
        self.assertEqual([{"op": "clear", "session": "u1", "cwd": "/p/X"}], self.control_requests())

    def test_end_clear_without_cwd_fails_and_writes_nothing(self) -> None:
        code, _out, err = self.end(reason="clear")
        self.assertEqual(1, code)
        self.assertIn("cwd", err)
        self.assertEqual([], self.control_requests())

    def test_end_works_without_claude_tts(self) -> None:
        (self.stubs / "claude-tts").unlink()
        with mock.patch.dict(os.environ, {"PATH": str(self.stubs)}):
            self.assertEqual(0, self.end()[0])

    def test_end_ignores_mode(self) -> None:
        self.config_mode("direct")
        self.assertEqual(0, self.end()[0])
        self.assertEqual(1, len(self.control_requests()))

    def test_request_failure_fails_hook(self) -> None:
        with mock.patch.object(self.api.player, "remove_session", side_effect=OSError("boom")), \
                self.assertLogs("tts_player.api_server", "ERROR"):
            code, _out, err = self.end()
        self.assertEqual(1, code)
        self.assertIn("session remove не выполнен", err)
        self.assertIn("boom", self.hook_log())

    def test_end_with_player_stopped_is_fine(self) -> None:
        self.api.stop()
        self.assertEqual(0, self.end()[0])
        self.assertIn("убирать нечего", self.hook_log())


class InputTest(HookCase):
    def test_bad_input_exits_1(self) -> None:
        for raw in ("", "not json", "[]", '{"a": 1}\n{"b": 2}'):
            with self.subTest(raw=raw):
                code, _out, err = self.hook("start", raw)
                self.assertEqual(1, code)
                self.assertIn("JSON", err)
        code, _out, err = self.hook("end", {"reason": "x"})
        self.assertEqual(1, code)
        self.assertIn("session_id", err)

    def test_bad_arguments_print_usage_without_reading_stdin(self) -> None:
        stdin = mock.Mock()
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            for args in ([], ["on"], ["start", "end"]):
                self.assertEqual(1, hook_command.main(args, stdin, self.home, self.player))
        stdin.read.assert_not_called()
        self.assertIn("Usage", err.getvalue())

    def test_bin_dispatches_to_module(self) -> None:
        result = subprocess.run([str(HOOK), "bogus"], capture_output=True, text=True, input="")
        self.assertEqual(1, result.returncode)
        self.assertIn("Usage", result.stderr)


class VoicedTest(HookCase):
    PAYLOAD = {"session_id": "u1", "transcript_path": "/t.jsonl"}

    def test_session_not_listed_is_silent(self) -> None:
        self.hold_player()
        for event in ("stop", "post-tool-use", "pre-tool-use", "prompt"):
            with self.subTest(event=event):
                self.assertEqual((0, "", ""), self.hook(event, self.PAYLOAD))
        self.assertIsNone(self.record("claude-tts.args", wait=0.2))

    def test_player_not_running_is_silent(self) -> None:
        self.list_session("u1")
        self.assertEqual(0, self.hook("stop", self.PAYLOAD)[0])
        self.assertIsNone(self.record("claude-tts.args", wait=0.2))

    def test_without_session_id_or_json_is_silent(self) -> None:
        self.hold_player()
        self.assertEqual(0, self.hook("stop", {"x": 1})[0])
        self.assertEqual(0, self.hook("stop", "not json")[0])
        self.assertIsNone(self.record("claude-tts.args", wait=0.2))

    def test_stop_speaks_into_hook_queue(self) -> None:
        self.hold_player()
        self.list_session("u1")
        self.assertEqual(0, self.hook("stop", self.PAYLOAD)[0])
        self.assertEqual("speak --from-hook --hook-type stop", self.record("claude-tts.args"))
        self.assertEqual(f"session=u1 player={self.api.url}", self.record("claude-tts.env"))
        self.assertEqual(self.PAYLOAD, json.loads(self.record("claude-tts.stdin")))

    def test_post_tool_use_hook_type(self) -> None:
        self.hold_player()
        self.list_session("u1")
        self.hook("post-tool-use", self.PAYLOAD)
        self.assertEqual("speak --from-hook --hook-type post_tool_use", self.record("claude-tts.args"))

    def test_pre_tool_use_speaks_as_intermediate(self) -> None:
        """Текст перед вопросом — та же промежуточная речь, что после инструмента."""
        self.hold_player()
        self.list_session("u1")
        self.hook("pre-tool-use", self.PAYLOAD)
        self.assertEqual("speak --from-hook --hook-type post_tool_use", self.record("claude-tts.args"))

    def question_payload(self, transcript: Path) -> dict:
        return {"session_id": "u1", "transcript_path": str(transcript), "tool_name": "AskUserQuestion",
                "tool_use_id": "toolu_Q1", "tool_input": {"questions": [
                    {"question": "Какой вариант?", "options": [{"label": "Первый"}, {"label": "Второй"}]}]}}

    def test_pre_tool_use_waits_for_question_in_transcript(self) -> None:
        """PreToolUse приходит раньше, чем сообщение с вопросом ляжет в transcript (замер
        2026-10-22: +0,2..0,5 с): claude-tts зовётся, когда строка с tool_use_id уже в файле."""
        transcript = self.root / "t.jsonl"
        transcript.write_text('{"type": "user"}\n')
        self.stub_claude_tts(body=f'grep -q toolu_Q1 "{transcript}" && echo "$*" >> "{self.records}/seen"\n')
        self.hold_player()
        self.list_session("u1")
        writer = threading.Timer(0.3, lambda: transcript.open("a").write(
            '{"type": "assistant", "id": "toolu_Q1"}\n'))
        writer.start()
        self.addCleanup(writer.cancel)
        self.assertEqual(0, self.hook("pre-tool-use", self.question_payload(transcript))[0])
        self.assertEqual("speak --from-hook --hook-type post_tool_use", self.record("seen").splitlines()[0])

    def test_pre_tool_use_gives_up_waiting_after_timeout(self) -> None:
        """Строка не появилась за отведённое время — речь всё равно отдаётся claude-tts."""
        transcript = self.root / "t.jsonl"
        transcript.write_text('{"type": "user"}\n')
        self.hold_player()
        self.list_session("u1")
        with mock.patch.object(hook_command, "TOOL_USE_WAIT", 0.2):
            self.assertEqual(0, self.hook("pre-tool-use", self.question_payload(transcript))[0])
        self.assertEqual("speak --from-hook --hook-type post_tool_use",
                         self.record("claude-tts.args").splitlines()[0])

    def test_pre_tool_use_speaks_question_and_options_after_text(self) -> None:
        transcript = self.root / "t.jsonl"
        transcript.write_text('{"id": "toolu_Q1"}\n')
        self.hold_player()
        self.list_session("u1")
        self.hook("pre-tool-use", self.question_payload(transcript))
        self.assertEqual(["speak --from-hook --hook-type post_tool_use",
                          "speak Какой вариант? Варианты: Первый, Второй."],
                         self.record("claude-tts.args").splitlines())
        self.assertEqual(f"session=u1 player={self.api.url}", self.record("claude-tts.env"))

    def test_post_tool_use_does_not_speak_question(self) -> None:
        """После ответа вопрос не повторяется: его читает только pre-tool-use."""
        transcript = self.root / "t.jsonl"
        transcript.write_text('{"id": "toolu_Q1"}\n')
        self.hold_player()
        self.list_session("u1")
        self.hook("post-tool-use", self.question_payload(transcript))
        self.assertEqual(["speak --from-hook --hook-type post_tool_use"],
                         self.record("claude-tts.args").splitlines())

    def test_prompt_passes_tone_to_stdout_without_queue(self) -> None:
        """stdout tone-context — контекст запроса: хук отдаёт его как есть."""
        self.stub_claude_tts(body='echo "тон: спокойный"\n')
        self.hold_player()
        self.list_session("u1")
        result = subprocess.run(
            [str(HOOK), "prompt"], input=json.dumps(self.PAYLOAD), capture_output=True, text=True,
            env=os.environ)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("тон: спокойный\n", result.stdout)
        self.assertEqual("handy tone-context", self.record("claude-tts.args"))
        self.assertEqual("session=u1 player=", self.record("claude-tts.env"))

    def unselected_session(self) -> None:
        self.hold_player()
        self.list_session("u1", active=False)

    def transcript_with(self, *entries: dict) -> Path:
        transcript = self.root / "t.jsonl"
        transcript.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
        return transcript

    def prompts(self, *payloads: dict) -> list[str]:
        """Хук prompt на каждый вход; ждёт строки prompt отвязанных проверок (не дольше
        PROMPT_WAIT с запасом) и отдаёт их значения typed в порядке входов."""
        for payload in payloads:
            self.assertEqual(0, self.hook("prompt", {"session_id": "u1", **payload})[0])
        deadline = time.monotonic() + hook_command.PROMPT_WAIT + 5
        while True:
            lines = [line for line in self.hook_log().splitlines() if " prompt " in line]
            if len(lines) >= len(payloads) or time.monotonic() > deadline:
                break
            time.sleep(0.05)
        self.assertEqual(len(payloads), len(lines), self.hook_log())
        typed = {line.split(" text=")[1]: line.split(" typed=")[1].split()[0] for line in lines}
        return [typed[repr(payload["prompt"][:60].replace("\n", " "))] for payload in payloads]

    def test_prompt_selects_typed_session_after_hook(self) -> None:
        """Ввод делает сессию активной: решает отвязанный процесс, хук его не ждёт; строки — в
        hook.log, stdout хука — только тон."""
        self.stub_claude_tts(body='echo "тон"\n')
        self.unselected_session()
        transcript = self.transcript_with(
            {"type": "user", "promptId": "p1", "origin": {"kind": "human"},
             "message": {"role": "user", "content": "привет"}})
        payload = {"session_id": "u1", "transcript_path": str(transcript), "prompt_id": "p1",
                   "prompt": "привет"}
        result = subprocess.run([str(HOOK), "prompt"], input=json.dumps(payload), capture_output=True,
                                text=True, env=os.environ, timeout=2)
        self.assertEqual((0, "тон\n", ""), (result.returncode, result.stdout, result.stderr))
        deadline = time.monotonic() + 5
        while not self.control_requests() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual([{"op": "select", "session": "u1"}], self.control_requests())
        self.assertIn("typed=True", self.hook_log())

    def test_transcript_record_decides_who_wrote_prompt(self) -> None:
        """Запрос, начавший ход, — запись user с его promptId (пишется до хука): пробуждение
        /loop с обычным текстом — не ввод, набранное — ввод."""
        self.unselected_session()
        transcript = self.transcript_with(
            {"type": "user", "promptId": "p1", "origin": {"kind": "human"},
             "message": {"role": "user", "content": "Продолжить: ревью"}},
            {"type": "user", "promptId": "p2", "turnOrigin": "scheduled",
             "message": {"role": "user", "content": "Продолжить: ревью"}})
        payload = {"transcript_path": str(transcript), "prompt": "Продолжить: ревью"}
        self.assertEqual(["False"], self.prompts({**payload, "prompt_id": "p2"}))
        self.assertEqual([], self.control_requests())

    def test_mid_turn_prompt_waits_for_its_record(self) -> None:
        """Запрос посреди хода несёт promptId хода, а его запись (attachment queued_command)
        Claude Code дописывает после хука: проверка её ждёт. Сообщение субагента с обычным
        текстом — не ввод; набранное посреди хода — ввод."""
        self.unselected_session()
        transcript = self.transcript_with(
            {"type": "user", "promptId": "p1", "origin": {"kind": "human"},
             "message": {"role": "user", "content": [{"type": "text", "text": "сделай"}]}})

        def append_later() -> None:
            time.sleep(0.5)
            with open(transcript, "a") as out:
                for kind, text in (("peer", "отчёт готов"), ("human", "и ещё")):
                    out.write(json.dumps({"type": "attachment", "attachment": {
                        "type": "queued_command", "prompt": text, "origin": {"kind": kind}}}) + "\n")

        writer = threading.Thread(target=append_later)
        writer.start()
        payload = {"transcript_path": str(transcript), "prompt_id": "p1"}
        typed = self.prompts({**payload, "prompt": "отчёт готов"}, {**payload, "prompt": "и ещё"})
        writer.join()
        self.assertEqual(["False", "True"], typed)

    def test_without_record_text_start_decides(self) -> None:
        """Записи нет и за PROMPT_WAIT: служебное узнаётся по началу текста, прочее — ввод."""
        self.unselected_session()
        system = ["<task-notification>\n<task-id>b1</task-id>", '<agent-message from="a1">\n[Subagent',
                  "Another Claude session sent a message:\n<agent-message>",
                  "Your claude.ai usage limit has reset. Continue."]
        payloads = [{**self.PAYLOAD, "prompt": prompt} for prompt in [*system, "привет"]]
        self.assertEqual(["False"] * len(system) + ["True"], self.prompts(*payloads))

    def test_source_decides_over_everything(self) -> None:
        self.unselected_session()
        payloads = [{**self.PAYLOAD, "prompt": f"привет {source}", "source": source}
                    for source in ("system", "loop_wakeup", "schedule_wakeup")]
        payloads.append({**self.PAYLOAD, "prompt": "<task-notification>", "source": "user"})
        self.assertEqual(["False", "False", "False", "True"], self.prompts(*payloads))

    def test_answered_question_selects_session(self) -> None:
        """PostToolUse вопроса приходит после ответа пользователя: это ввод в сессии."""
        self.unselected_session()
        self.hook("post-tool-use", {**self.PAYLOAD, "tool_name": "Bash"})
        self.assertEqual([], self.control_requests())
        self.hook("post-tool-use", {**self.PAYLOAD, "tool_name": "AskUserQuestion"})
        self.assertEqual([{"op": "select", "session": "u1"}], self.control_requests())

    def test_prompt_in_active_session_keeps_it_active(self) -> None:
        self.hold_player()
        self.list_session("u1")
        self.assertEqual(["True"], self.prompts({**self.PAYLOAD, "prompt": "привет"}))
        deadline = time.monotonic() + 5
        while not self.control_requests() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual([{"op": "select", "session": "u1"}], self.control_requests())
        self.assertEqual("u1", self.api.player.sessions.active)

    def test_command_exit_code_is_hooks(self) -> None:
        self.stub_claude_tts(body="exit 3\n")
        self.hold_player()
        self.list_session("u1")
        self.assertEqual(3, self.hook("stop", self.PAYLOAD)[0])


if __name__ == "__main__":
    unittest.main()
