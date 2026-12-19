import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from collections.abc import Callable
from pathlib import Path

from tests.server_joint import SERVER_URL, SKIP_REASON, WATCHDOG, delete_session, wait_for_server
from tts_player.server_api import ServerApi
from tts_player.sse_client import EventStream, ServerEvent

PROJECTS_DIR = os.environ.get("CLAUDE_PROJECTS_DIR")
ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / "bin" / "claude-code-hook"
FIXTURES = ROOT / "server" / "tests" / "fixtures"
CWD = "/tmp/hook-joint-project"
TYPED_PROMPT = "Где читается конфиг?"
QUESTION_TOOL_USE_ID = "toolu_q1"
QUESTION_TEXT = "Какое место оставить? Варианты: cli.py, config.py."
INTERMEDIATE_TEXT = "Смотрю файлы, где читается конфиг."
REPLY_TEXT = "Готово: конфиг читается только в config.py."


class Collector:
    """Поток К3 в фоне: события копятся, wait_for ждёт нужное без пауз-наугад."""

    def __init__(self, url: str) -> None:
        self.events: list[ServerEvent] = []
        self.stop = threading.Event()
        self._changed = threading.Condition()
        self._stream = EventStream(url)
        self._reader = threading.Thread(target=self._read)

    def _read(self) -> None:
        for event in self._stream.follow(self.stop):
            with self._changed:
                self.events.append(event)
                self._changed.notify_all()

    def start(self) -> None:
        self._reader.start()

    def close(self) -> None:
        self.stop.set()
        self._reader.join(WATCHDOG)

    def wait_for(self, found: Callable[[ServerEvent], bool]) -> ServerEvent | None:
        """Первое событие, для которого found истинно; нет такого за WATCHDOG — None."""
        deadline = time.monotonic() + WATCHDOG
        with self._changed:
            while True:
                for event in self.events:
                    if found(event):
                        return event
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._changed.wait(remaining)


@unittest.skipUnless(SERVER_URL, SKIP_REASON)
class HookJointTest(unittest.TestCase):
    """Скрипт хука на хосте → сервер в compose → поток К3: transcript — во временном CLAUDE_PROJECTS_DIR, который
    смонтирован в контейнер по тому же пути."""

    @classmethod
    def setUpClass(cls) -> None:
        if not PROJECTS_DIR:
            raise RuntimeError("CLAUDE_PROJECTS_DIR не задан: каталог transcript, смонтированный в контейнер")
        wait_for_server()
        # скрипт читает адрес из .env рядом с настоящим файлом: копия с собственным .env, живой bin/.env не нужен
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.hook = Path(scratch.name) / "claude-code-hook"
        shutil.copy2(HOOK, cls.hook)
        (Path(scratch.name) / ".env").write_text(f"TTS_SERVER_URL={SERVER_URL}\n")
        cls.state_dir = scratch.name

    def setUp(self) -> None:
        self.session_id = f"hook-joint-{uuid.uuid4().hex}"
        self.addCleanup(delete_session, self.session_id)
        project = Path(PROJECTS_DIR) / f"project-{uuid.uuid4().hex}"
        project.mkdir()
        self.transcript = project / f"{self.session_id}.jsonl"
        self.transcript.touch()
        self.collector = Collector(SERVER_URL)
        self.collector.start()
        self.addCleanup(self.collector.close)

    def append_transcript(self, fixture: str) -> None:
        with self.transcript.open("a") as file:
            file.write((FIXTURES / f"{fixture}.jsonl").read_text())

    def call_hook(self, event: str, **fields: object) -> None:
        body = {"session_id": self.session_id, "transcript_path": str(self.transcript), **fields}
        result = subprocess.run(
            [self.hook, event], input=json.dumps(body).encode(), capture_output=True, timeout=WATCHDOG,
            env={**os.environ, "XDG_STATE_HOME": self.state_dir})
        self.assertEqual(0, result.returncode, result.stderr)

    def ours(self, event_type: str, **data: object) -> Callable[[ServerEvent], bool]:
        return lambda event: (event.type == event_type and event.data.get("session_id") == self.session_id
                              and all(event.data.get(key) == value for key, value in data.items()))

    def expect(self, event_type: str, **data: object) -> ServerEvent:
        event = self.collector.wait_for(self.ours(event_type, **data))
        self.assertIsNotNone(event, f"{event_type} {data} не пришло по К3")
        return event

    def expect_message(self, kind: str, text: str) -> None:
        """message.created вида kind пришло без текста; текст сообщения — тот, что нашёл хук (ServerApi.message)."""
        event = self.expect("message.created", kind=kind)
        self.assertNotIn("text", event.data)
        message = ServerApi(SERVER_URL).message(self.session_id, event.data["id"])
        self.assertEqual((kind, text), (message.kind, message.text))

    def test_hook_calls_of_one_turn_arrive_as_events_of_the_stream(self) -> None:
        self.call_hook("start", cwd=CWD)
        self.assertEqual(CWD, self.expect("session.opened", harness="claude-code").data["cwd"])

        self.append_transcript("prompt")
        self.call_hook("prompt", prompt=TYPED_PROMPT, prompt_id="p1")
        self.expect("session.selected")

        self.append_transcript("intermediate")
        self.call_hook("post-tool-use", tool_name="Bash", prompt_id="p1")
        self.expect_message("intermediate", INTERMEDIATE_TEXT)

        self.append_transcript("question-tool-use")
        options = [{"label": "cli.py"}, {"label": "config.py"}]
        self.call_hook("pre-tool-use", tool_name="AskUserQuestion", tool_use_id=QUESTION_TOOL_USE_ID,
                       tool_input={"questions": [{"question": "Какое место оставить?", "options": options}]})
        self.expect_message("question", QUESTION_TEXT)

        self.append_transcript("reply")
        self.call_hook("stop", prompt_id="p1", last_assistant_message=REPLY_TEXT)
        self.expect_message("reply", REPLY_TEXT)

        self.call_hook("end")
        self.expect("session.closed")


if __name__ == "__main__":
    unittest.main()
