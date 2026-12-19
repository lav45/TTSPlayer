"""Хуки Claude Code: `tts-player-hook <событие>`, JSON хука — на stdin. Только стандартная
библиотека и лёгкие модули плеера: хук зовут на каждом событии.

События (записи в ~/.claude/settings.json вписывает install.sh):
  start          SessionStart: гейт режима, демон claude-tts, плеер, `session add`;
  end            SessionEnd: `session clear` при reason clear (/clear), иначе `session remove` —
                 если сессия не открыта в другом живом процессе Claude Code (open_elsewhere);
  stop           Stop: речь ответа — `claude-tts speak --from-hook --hook-type stop`;
  post-tool-use  PostToolUse: промежуточная речь — то же с --hook-type post_tool_use;
  pre-tool-use   PreToolUse вопроса (AskUserQuestion): та же промежуточная речь до показа вопроса —
                 PostToolUse вопроса приходит только после ответа; следом — вопросы и варианты
                 из tool_input (`claude-tts speak <текст>`);
  prompt         UserPromptSubmit: сессия, в которой ввели текст, — активная в плеере
                 (`session select`); тон голоса в контекст — `claude-tts handy tone-context`.
                 Хук приходит и на служебные сообщения Claude Code (уведомление фоновой задачи,
                 сообщение другой сессии или субагента, продолжение после лимита, /loop) — их
                 сессию он не выбирает. Решает отвязанный процесс (spawn_prompt_check): ждёт
                 запись запроса в transcript до PROMPT_WAIT — хук и ответ агента не ждут его,
                 а ввод пользователю не озвучивается, так что выбор с задержкой ничего не теряет.
Ответ пользователя на вопрос агента (post-tool-use с tool_name AskUserQuestion) — тоже ввод:
сессия выбирается, как в prompt.

start. Гейт режима: в ~/.claude-tts/config.json mode не queue (нет файла, нечитаемый файл или
нет поля — считается direct) — одна строка в hook.log, код 0, ничего не запускается. Демона нет
(PID из ~/.claude-tts/daemon.pid не жив или чужой: в его команде нет claude-tts и
claude_code_tts) — `claude-tts daemon start`. Звук демон отдаёт плееру по player_command из
config.json: его читают на каждое предложение, перезапуск демона не нужен. Плеер не запущен
(проба блокировки экземпляра) — `tts-player --tray` из этого же репозитория отвязанным процессом
(новая сессия процессов, вывод в player.log), и хук ждёт, пока его API ответит на /health (не
дольше PLAYER_START_WAIT). Затем сессия — в список плеера (POST /session add): с плеером хуки и
команды говорят только через его API (tts_player.player_api).

stop, post-tool-use, pre-tool-use, prompt. Гейт сессии: нет session_id или сессии нет в списке
запущенного плеера — выход 0 молча. Иначе команда claude-tts получает вход хука как есть, её
stdout — stdout хука (у prompt хук async — его stdout в контекст не попадает), код — код хука. pre-tool-use сначала ждёт, пока в
transcript ляжет строка с tool_use_id из входа, не дольше TOOL_USE_WAIT: хук приходит раньше,
чем Claude Code допишет сообщение с вопросом (замер 2026-10-22: строки нет при +0,2 с, есть при
+0,5 с), а claude-tts без новых строк ждёт лишь 0,6 с и, найдя чужие новые строки, не ждёт вовсе.
Не дождался — речь отдаётся как есть, текст прозвучит в PostToolUse после ответа. Повтора нет:
claude-tts двигает водяной знак transcript за прочитанное, а вопросы читает только pre-tool-use.
CLAUDE_TTS_SESSION — UUID сессии Claude
Code (настройки сессий claude-tts ведутся по нему); у речи ещё CLAUDE_TTS_PLAYER_URL — адрес API
плеера: `claude-tts speak` отдаёт задачу плееру (POST /speak), плеер хранит текст и сам кладёт её
демону.

stdout start и end пуст всегда (stdout SessionStart попал бы в контекст Claude): строки
состояния дописываются в <runtime>/tts-player/hook.log, первой строкой каждого вызова start и
end — событие `<дата время> start|end <UUID> source=… reason=… cwd=…`; ошибки — в stderr.
Код 1: неверные аргументы (stdin не читается), stdin не один JSON-объект, нет session_id (у start
и cwd) непустой строкой, у end с reason clear нет cwd, нет claude-tts в PATH (кроме end), нет
каталога состояния, плеер не ответил за PLAYER_START_WAIT, запрос в список сессий не выполнен.
"""
import contextlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from shutil import which

from tts_player import player_api, session_command
from tts_player.runtime_dir import APP_DIR, MISSING, runtime_dir

USAGE = "Usage: tts-player-hook start|end|stop|post-tool-use|pre-tool-use|prompt (JSON хука на stdin)"
PLAYER_BIN = Path(__file__).resolve().parent.parent / "bin" / "tts-player"
SPEECH = {"stop": "stop", "post-tool-use": "post_tool_use", "pre-tool-use": "post_tool_use"}
DAEMON_MARKS = ("claude-tts", "claude_code_tts")
PLAYER_START_WAIT = 20.0  # запуск плеера до ответа API: GTK, трей, сессионная шина
PLAYER_START_POLL = 0.1
TOOL_USE_WAIT = 10.0
TOOL_USE_POLL = 0.05
# Начала текстов, которые Claude Code сам подаёт в UserPromptSubmit, — запасной признак, когда
# ни source, ни записи в transcript нет. Сообщение другой сессии и отчёт субагента приходят в
# хук как «<agent-message …>» (в transcript перед ним ещё «Another Claude session sent a message:»).
SYSTEM_PROMPT_STARTS = ("<task-notification>", "<agent-message", "Another Claude session sent a message:",
                        "Your claude.ai usage limit has reset")
TRANSCRIPT_TAIL = 1 << 20  # байт с конца transcript, где ищется запись запроса
# запрос посреди хода Claude Code записывает (queued_command) через ~0,2 с после хука
PROMPT_WAIT = 3.0
PROMPT_POLL = 0.1
PROMPT_HEAD = 200  # символов текста запроса для проверки: ищется начало в 40
REPO_ROOT = Path(__file__).resolve().parent.parent


class HookError(Exception):
    """Сбой хука: сообщение — в stderr, код 1."""


def main(args: list[str], stdin=None, home: Path | None = None,
         player_bin: Path = PLAYER_BIN) -> int:
    if len(args) != 1 or args[0] not in ("start", "end", "prompt", *SPEECH):
        print(f"tts-player-hook: {USAGE}", file=sys.stderr)
        return 1
    event = args[0]
    home = Path.home() if home is None else home
    try:
        raw = (sys.stdin if stdin is None else stdin).read()
        if event in ("start", "end"):
            return session_event(event, parse(raw), home, player_bin)
        return voiced_event(event, raw)
    except HookError as error:
        print(f"tts-player-hook: {error}", file=sys.stderr)
        return 1


def parse(raw: str) -> dict:
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise HookError("stdin не один JSON-объект")
    return data


def field(data: dict, key: str) -> str:
    """Поле строкой или пусто."""
    value = data.get(key)
    return value if isinstance(value, str) else ""


def state_dir() -> Path:
    runtime = runtime_dir()
    if runtime is None:
        raise HookError(MISSING)
    state = runtime / APP_DIR
    try:
        state.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise HookError(f"не удалось создать {state}: {error}") from error
    return state


def session_event(event: str, data: dict, home: Path, player_bin: Path) -> int:
    state = state_dir()
    session_id = field(data, "session_id")
    if not session_id:
        raise HookError("в JSON нет session_id")
    log = Log(state / "hook.log")
    # по строке события видно, с каким cwd пришли SessionEnd и следующий SessionStart
    log(f"{time.strftime('%F %T')} {event} {session_id} source={field(data, 'source')}"
        f" reason={field(data, 'reason')} cwd={field(data, 'cwd')}")
    cwd = field(data, "cwd")
    if event == "start":
        if not cwd:
            raise HookError("в JSON нет cwd")
        return start(session_id, cwd, home, state, log, player_bin)
    if field(data, "reason") == "clear":
        if not cwd:
            raise HookError("в JSON нет cwd (reason clear)")
        return session_request(log, "session clear", session_command.session_clear, session_id, cwd)
    other = open_elsewhere(session_id, home)
    if other is not None:
        log(f"сессия открыта в другом процессе Claude Code (PID {other}) — не убирается")
        return 0
    return session_request(log, "session remove", session_command.session_remove, session_id)


def open_elsewhere(session_id: str, home: Path) -> int | None:
    """PID живого процесса Claude Code, у которого открыта та же сессия, кроме предков хука.

    `claude --continue`/`--resume` открывает уже открытую сессию вторым окном; SessionEnd при его
    закрытии не значит, что сессия закончилась. Реестр — ~/.claude/sessions/<pid>.json
    (pid, sessionId, procStart — starttime из /proc/<pid>/stat: номер умершего мог занять другой
    процесс). Сбой чтения записи — запись пропускается."""
    own = ancestors()
    for path in (home / ".claude" / "sessions").glob("*.json"):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(entry, dict) or entry.get("sessionId") != session_id:
            continue
        pid = entry.get("pid")
        if not isinstance(pid, int) or pid in own:
            continue
        stat = proc_stat(pid)
        if stat is None:
            continue
        started = entry.get("procStart")
        if isinstance(started, str) and started != stat[1]:
            continue
        return pid
    return None


def ancestors() -> set[int]:
    """Этот процесс и его предки: закрывающийся Claude Code — среди них."""
    found: set[int] = set()
    pid = os.getpid()
    while pid > 1 and pid not in found:
        found.add(pid)
        stat = proc_stat(pid)
        if stat is None:
            break
        pid = stat[0]
    return found


def proc_stat(pid: int) -> tuple[int, str] | None:
    """(ppid, starttime) из /proc/<pid>/stat; процесса нет — None."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    fields = text[text.rfind(")") + 2:].split()  # имя процесса может содержать пробелы и скобки
    return int(fields[1]), fields[19]


def start(session_id: str, cwd: str, home: Path, state: Path, log: "Log", player_bin: Path) -> int:
    claude_tts = which("claude-tts")
    if claude_tts is None:
        raise HookError("claude-tts не найден в PATH")
    if claude_tts_mode(home) != "queue":
        log("режим claude-tts не queue — плеер не участвует, сессия не добавлена")
        return 0
    if daemon_alive(home):
        log("демон уже запущен")
    else:
        subprocess.run([claude_tts, "daemon", "start"], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log("демон запущен" if daemon_alive(home) else
            "демон не запустился, см. ~/.claude-tts/daemon.log")
    if player_api.health():
        log("плеер уже запущен")
    else:
        with open(state / "player.log", "ab") as player_log:
            subprocess.Popen([str(player_bin), "--tray"], stdin=subprocess.DEVNULL,
                             stdout=player_log, stderr=player_log, start_new_session=True)
        if not wait_for_player():
            log(f"плеер не ответил за {PLAYER_START_WAIT:g} с, см. {state / 'player.log'}")
            raise HookError(f"плеер не ответил на {player_api.player_url()}/health за"
                            f" {PLAYER_START_WAIT:g} с, см. {state / 'player.log'}")
        log("плеер запущен")
    return session_request(log, "session add", session_command.session_add, session_id, cwd)


def wait_for_player() -> bool:
    """Запущенный плеер отвечает на /health; не дольше PLAYER_START_WAIT."""
    deadline = time.monotonic() + PLAYER_START_WAIT
    while not player_api.health():
        if time.monotonic() >= deadline:
            return False
        time.sleep(PLAYER_START_POLL)
    return True


def claude_tts_mode(home: Path) -> str:
    """mode из config.json claude-tts; нет файла, нечитаемый файл или нет поля — direct."""
    try:
        config = json.loads((home / ".claude-tts" / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "direct"
    mode = config.get("mode") if isinstance(config, dict) else None
    return mode if isinstance(mode, str) else "direct"


def daemon_alive(home: Path) -> bool:
    """PID из daemon.pid жив и это claude-tts: номер умершего демона мог занять чужой процесс."""
    try:
        pid = int((home / ".claude-tts" / "daemon.pid").read_text().strip())
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        command = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True,
                                 text=True).stdout
    except OSError:
        return False
    return any(mark in command for mark in DAEMON_MARKS)


def session_request(log: "Log", what: str, request: Callable[..., int], *args: str) -> int:
    """Запрос в список сессий плеера; его строки — в hook.log, не в stdout хука."""
    with log.open() as out, contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = request(*args)
    if code != 0:
        raise HookError(f"{what} не выполнен, см. {log.path}")
    return 0


def voiced_event(event: str, raw: str) -> int:
    """stop, post-tool-use, pre-tool-use, prompt: команда claude-tts, только для сессии из списка плеера."""
    try:
        data = json.loads(raw)
    except ValueError:
        return 0
    session_id = field(data, "session_id") if isinstance(data, dict) else ""
    if not session_id or session_command.session_has(session_id) != 0:
        return 0
    claude_tts = which("claude-tts")
    if claude_tts is None:
        raise HookError("claude-tts не найден в PATH")
    env = {**os.environ, "CLAUDE_TTS_SESSION": session_id}
    if event not in SPEECH:
        spawn_prompt_check(data)
        return subprocess.run([claude_tts, "handy", "tone-context"], input=raw, text=True, env=env).returncode
    if event == "post-tool-use" and field(data, "tool_name") == "AskUserQuestion":
        select_typed(session_id)  # PostToolUse вопроса приходит после ответа пользователя
    env["CLAUDE_TTS_PLAYER_URL"] = player_api.player_url()
    if event == "pre-tool-use":
        wait_for_tool_use(field(data, "transcript_path"), field(data, "tool_use_id"))
    command = [claude_tts, "speak", "--from-hook", "--hook-type", SPEECH[event]]
    code = subprocess.run(command, input=raw, text=True, env=env).returncode
    questions = questions_text(data.get("tool_input")) if event == "pre-tool-use" else ""
    if questions:
        subprocess.run([claude_tts, "speak", questions], input="", text=True, env=env)
    return code


def spawn_prompt_check(data: dict) -> None:
    """Отвязанный процесс решает, ввод ли это, и выбирает сессию (prompt_check); хук не ждёт:
    sh запускает его в фоне и выходит сразу. Вход — нужные поля аргументом, у текста только
    начало (запрос может быть большим). Вывод — в hook.log: stdout хука prompt — контекст запроса."""
    try:
        log = Log(state_dir() / "hook.log")
    except HookError:
        return
    check = {key: data.get(key) for key in ("session_id", "transcript_path", "prompt_id", "source")}
    check["prompt"] = field(data, "prompt")[:PROMPT_HEAD]
    code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
            "from tts_player.hook_command import prompt_check\n"
            "prompt_check(sys.argv[2])")
    with log.open() as out:
        subprocess.run(["sh", "-c", '"$@" &', "sh", sys.executable, "-c", code, str(REPO_ROOT),
                        json.dumps(check)], stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                       start_new_session=True)


def prompt_check(raw: str) -> None:
    """Ввод пользователя — сессия выбрана; строка prompt в hook.log — на каждый запрос."""
    data = json.loads(raw)
    typed = is_typed(data)
    prompt_log(data, typed)
    if typed:
        select_typed(field(data, "session_id"))


def is_typed(data: dict, wait: float = PROMPT_WAIT) -> bool:
    """Запрос UserPromptSubmit введён пользователем, а не подан Claude Code (уведомление задачи,
    сообщение другой сессии или субагента, пробуждение /loop, продолжение после лимита).
    Порядок признаков: поле source входа (user — ввод; Claude Code вводит его постепенно, на
    2026-11-12 его нет) → запись запроса в transcript, ждём её до wait (origin.kind или
    turnOrigin, human — ввод) → начало текста служебных сообщений."""
    source = data.get("source")
    if isinstance(source, str):
        return source == "user"
    prompt = field(data, "prompt")
    deadline = time.monotonic() + wait
    while True:
        kind = transcript_prompt_kind(field(data, "transcript_path"), field(data, "prompt_id"), prompt)
        if kind is not None:
            return kind == "human"
        if time.monotonic() >= deadline:
            return not prompt.startswith(SYSTEM_PROMPT_STARTS)
        time.sleep(PROMPT_POLL)


def transcript_prompt_kind(transcript_path: str, prompt_id: str, prompt: str) -> str | None:
    """Кто подал запрос, по последней записи transcript с началом его текста: user с promptId
    входа (запрос, начавший ход, — Claude Code пишет её до хука) или attachment queued_command
    (запрос посреди хода — пишется после хука; promptId у него — хода, поэтому нужен текст).
    Признак — origin.kind, у user ещё turnOrigin. Нет файла, записи или признака — None."""
    if not transcript_path:
        return None
    try:
        with open(transcript_path, "rb") as transcript:
            transcript.seek(max(0, transcript.seek(0, os.SEEK_END) - TRANSCRIPT_TAIL))
            lines = transcript.read().splitlines()
    except OSError:
        return None
    needle = prompt.strip()[:40]
    marker = prompt_id.encode() if prompt_id else None
    for line in reversed(lines):
        if b'"queued_command"' not in line and (marker is None or marker not in line):
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        kind, text = record_kind(entry, prompt_id)
        if kind and needle in text:
            return kind
    return None


def record_kind(entry: object, prompt_id: str) -> tuple[str, str]:
    """(кто подал, текст) записи запроса; не запись запроса — ("", "")."""
    if not isinstance(entry, dict):
        return "", ""
    attachment = entry.get("attachment")
    if entry.get("type") == "attachment" and isinstance(attachment, dict) \
            and attachment.get("type") == "queued_command":
        origin = attachment.get("origin")
        kind = origin.get("kind") if isinstance(origin, dict) else None
        return (kind if isinstance(kind, str) else ""), field(attachment, "prompt")
    if entry.get("type") != "user" or not prompt_id or entry.get("promptId") != prompt_id:
        return "", ""
    origin = entry.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else None
    return (kind if isinstance(kind, str) else field(entry, "turnOrigin")), entry_text(entry)


def entry_text(entry: dict) -> str:
    """Текст сообщения записи transcript: строка или текстовые части списка."""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(field(part, "text") for part in content if isinstance(part, dict))
    return ""


def prompt_log(data: dict, typed: bool) -> None:
    """Строка в hook.log на каждый prompt: по ней видно, что Claude Code подаёт как ввод."""
    try:
        log = Log(state_dir() / "hook.log")
    except HookError:
        return
    head = field(data, "prompt")[:60].replace("\n", " ")
    log(f"{time.strftime('%F %T')}.{int(time.time() * 1000) % 1000:03d} prompt"
        f" {field(data, 'session_id')} id={field(data, 'prompt_id')} source={data.get('source')}"
        f" typed={typed} text={head!r}")


def select_typed(session_id: str) -> None:
    """Ввод текста делает сессию активной в плеере. Строки запроса — в hook.log, не в stdout
    (stdout prompt — контекст запроса); сбой выбора не мешает тону."""
    try:
        log = Log(state_dir() / "hook.log")
    except HookError:
        return
    with log.open() as out, contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        session_command.session_select(session_id)


def wait_for_tool_use(transcript_path: str, tool_use_id: str) -> None:
    """Ждёт строку с tool_use_id в transcript, читая только дописанное после входа в хук."""
    if not transcript_path or not tool_use_id:
        return
    needle = tool_use_id.encode()
    deadline = time.monotonic() + TOOL_USE_WAIT
    try:
        with open(transcript_path, "rb") as transcript:
            # хвост на случай, если строка легла до открытия файла
            transcript.seek(max(0, transcript.seek(0, os.SEEK_END) - 65536))
            seen = b""
            while True:
                seen = seen[-len(needle):] + transcript.read()
                if needle in seen or time.monotonic() >= deadline:
                    return
                time.sleep(TOOL_USE_POLL)
    except OSError:
        return


def questions_text(tool_input: object) -> str:
    """Вопросы AskUserQuestion с вариантами: «Вопрос? Варианты: А, Б.» подряд."""
    questions = tool_input.get("questions") if isinstance(tool_input, dict) else None
    if not isinstance(questions, list):
        return ""
    parts = []
    for question in questions:
        if not isinstance(question, dict):
            continue
        options = question.get("options")
        labels = [field(option, "label") for option in options if isinstance(option, dict)] \
            if isinstance(options, list) else []
        labels = [label for label in labels if label]
        text = field(question, "question")
        if labels:
            text += f" Варианты: {', '.join(labels)}."
        if text:
            parts.append(text)
    return " ".join(parts)


class Log:
    """hook.log: строка на вызов log(text); open() — для вывода запросов в список сессий."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def __call__(self, text: str) -> None:
        with self.open() as out:
            out.write(text + "\n")

    def open(self):
        return open(self.path, "a", encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
