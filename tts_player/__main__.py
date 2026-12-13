"""Процесс плеера: разбор аргументов и главный цикл; устройство — в tts_player.player.

Запуск: python3 -m tts_player [--audio-sink NAME] [--tts-config-dir DIR] [--settings-file FILE]
                              [--tts-python FILE]
                              [--no-gui] [--show] [--tray] [--foreground]
       python3 -m tts_player session add UUID CWD | remove UUID | clear UUID CWD | select UUID | has UUID
                                  (подкоманда — в tts_player.session_command; has: выход 0 — сессия в списке)
Каталог состояния — tts_player.runtime_dir: $XDG_RUNTIME_DIR, на macOS $TMPDIR.
Без --no-gui — Gtk.main, значок в трее и окно (tts_player.window) с экраном «Озвучка текста»
(tts_player.text_speaker); нет графической сессии — выход 1. С --no-gui — GLib.MainLoop без Gtk
и XApp (e2e).
Запуск из терминала (stdin — терминал) без --foreground уходит в фон (tts_player.background):
команда возвращает терминал, когда плеер готов, вывод дальше — в player.log. Хук и запуск с
перенаправленным stdin уже отвязаны и в фон не уходят.
"""
import argparse
import logging
import os
import platform
import shutil
import signal
import sys
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from tts_player.background import Background, detach  # noqa: E402
from tts_player.claude_tts_python import claude_tts_python  # noqa: E402
from tts_player.daemon_queue import DaemonQueue  # noqa: E402
from tts_player.daemon_settings import DaemonSettings  # noqa: E402
from tts_player.dictation_gate import DictationGate  # noqa: E402
from tts_player.dictation_watch import DictationWatch  # noqa: E402
from tts_player.instance import Instance  # noqa: E402
from tts_player.media_keys import MediaKeys  # noqa: E402
from tts_player.mpris_pause import MprisPause  # noqa: E402
from tts_player.output_idle import OutputIdle  # noqa: E402
from tts_player.player import Player  # noqa: E402
from tts_player.player_settings import PlayerSettings  # noqa: E402
from tts_player.settings_error import SettingsError  # noqa: E402
from tts_player.runtime_dir import (  # noqa: E402
    MISSING, hook_queue_dir, player_log_path, runtime_dir)
from tts_player.sentence_counter import SentenceCounter  # noqa: E402
from tts_player.sessions import Sessions, control_dir, sessions_path  # noqa: E402
from tts_player import session_command  # noqa: E402
from tts_player.text_speaker import TextSpeaker  # noqa: E402

SYNTH_WORKER = Path(__file__).resolve().parent / "synth_worker.py"
SENTENCE_COUNT_WORKER = Path(__file__).resolve().parent / "sentence_count_worker.py"

dictation_log = logging.getLogger("tts_player.dictation")


def dictation_changed(gate: DictationGate) -> Callable[[bool], None]:
    """on_change вотча: строка в журнал и ворота озвучки (Player и TextSpeaker)."""
    def on_change(active: bool) -> None:
        dictation_log.info("диктовка началась" if active else "диктовка кончилась")
        gate.set_dictating(active)

    return on_change


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["session"]:
        return session_command.main(argv[1:])
    parser = argparse.ArgumentParser(prog="tts_player")
    parser.add_argument("--audio-sink", default=None, help="элемент GStreamer для вывода звука")
    parser.add_argument("--tts-config-dir", default="~/.claude-tts",
                        help="каталог claude-tts: голос и скорость (экран настроек,"
                             " переозвучка), очередь демона queue/")
    parser.add_argument("--settings-file",
                        default=str(PlayerSettings.default_path(os.environ)),
                        help="файл настроек плеера: хвост, пауза других плееров")
    parser.add_argument("--tts-python", default=None,
                        help="интерпретатор окружения claude-tts: синтез своего текста и"
                             " счёт предложений сообщения; по умолчанию — из скрипта"
                             " claude-tts в PATH")
    parser.add_argument("--no-gui", action="store_true",
                        help="без окна и трея: только плеер в цикле GLib")
    parser.add_argument("--show", action="store_true", help="показать окно сразу при запуске")
    parser.add_argument("--tray", action="store_true",
                        help="запуск в трее со скрытым окном (то же, что без --show)")
    parser.add_argument("--foreground", action="store_true",
                        help="из терминала не уходить в фон: вывод в терминал, Ctrl+C — выход")
    args = parser.parse_args(argv)
    if args.tray and (args.show or args.no_gui):
        parser.error("--tray не сочетается с --show и --no-gui")
    if args.no_gui and args.show:
        parser.error("--show не сочетается с --no-gui")
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)

    runtime = runtime_dir()
    if runtime is None:
        print(f"tts_player: {MISSING}", file=sys.stderr)
        return 1
    background: Background | None = None
    if not args.foreground and sys.stdin.isatty():
        # до блокировки экземпляра и окна: их берёт потомок, родитель только ждёт
        detached = detach(player_log_path(runtime))
        if isinstance(detached, int):
            return detached
        background = detached
    tts_python = Path(args.tts_python).expanduser() if args.tts_python else claude_tts_python()
    if tts_python is None:
        print("tts_player: claude-tts не найден в PATH (или его скрипт не от uv) —"
              " задайте --tts-python", file=sys.stderr)
        return 1

    instance = Instance.acquire(runtime)  # до Player(): второй экземпляр store/ не трогает
    if instance is None:
        pid = Instance.holder_pid(runtime)
        shown = "ещё стартует" if pid is None else f"PID {pid}"
        print(f"tts-player уже запущен ({shown})", file=sys.stderr)
        return 0

    if not args.no_gui and not gtk_ready():
        print("tts_player: нет графической сессии, окно и трей открыть негде"
              " (без окна — --no-gui)", file=sys.stderr)
        return 1
    if background is not None:
        background.ready()  # ошибки запуска показаны в терминале; дальше вывод — в player.log

    pause = mpris_pause()
    tts_config_dir = Path(args.tts_config_dir).expanduser()
    # голос и скорость: экран настроек и переозвучка сообщений с устаревшим кэшем;
    # очередь демона — в том же каталоге claude-tts, чтобы не разошлись
    settings = DaemonSettings(tts_config_dir)
    sessions = Sessions(sessions_path(runtime))
    sessions.load()  # сессии прошлого запуска — до player.start()
    output = OutputIdle()  # один на процесс: звук очереди и своего текста будит вывод для обоих
    gate = DictationGate()  # один на процесс: молчат и очередь, и свой текст
    watch = DictationWatch(dictation_changed(gate))  # слежение за диктовкой Claude Code
    try:
        if dictation_available():
            watch.start()
        player = Player(runtime, args.audio_sink, pause,
                        hook_tasks_dir=hook_queue_dir(runtime),
                        daemon_queue=DaemonQueue(tts_config_dir / "queue"),
                        daemon_settings=settings, sessions=sessions,
                        control_dir=control_dir(runtime),
                        # процесс — с первым запросом, остановит Player.shutdown
                        sentence_counter=SentenceCounter(tts_python, SENTENCE_COUNT_WORKER),
                        output=output, dictation=gate)
        prefs = PlayerSettings(Path(args.settings_file).expanduser())
        loaded_prefs = prefs.load()
        player.apply_prefs(loaded_prefs)  # до start(): накопленное в inbox/ играет по настройкам
        try:
            player.listen(loaded_prefs.listen_host, loaded_prefs.listen_port)
        except SettingsError as e:
            logging.warning("сеть: %s — сообщения по сети не принимаются", e)
        if args.no_gui:
            loop = GLib.MainLoop()
            run(player, loop.run, loop.quit)
        else:
            text_speaker = TextSpeaker(runtime, tts_python, SYNTH_WORKER, player,
                                       args.audio_sink, output, dictation=gate)
            run_gui(player, settings, prefs, text_speaker, args.show, pause is not None)
    finally:
        watch.stop()  # процессы pactl убиты и подобраны; повторный stop безвреден
        gate.stop()  # после выхода Player и TextSpeaker ворота колбэков не зовут
    return 0


def dictation_available() -> bool:
    """Диктовку видно через pactl и /proc: только Linux с PulseAudio или PipeWire."""
    return platform.system() == "Linux" and shutil.which("pactl") is not None


def mpris_pause() -> MprisPause | None:
    """Пауза других плееров на сессионной шине; шины нет — строка в лог, других не трогать."""
    try:
        connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except GLib.Error as error:
        logging.warning("сессионной шины D-Bus нет, другие плееры не ставятся на паузу: %s",
                        error.message)
        return None
    return MprisPause(connection)


def gtk_ready() -> bool:
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk

    initialized, _argv = Gtk.init_check(None)
    return initialized


def run_gui(player: Player, settings: DaemonSettings, prefs: PlayerSettings,
            text_speaker: TextSpeaker, show: bool, pause_others_available: bool) -> None:
    from gi.repository import Gtk

    from tts_player.window import PlayerWindow, TrayIcon

    keys = media_keys()
    window = PlayerWindow(player, settings, prefs, text_speaker,
                          pause_others_available=pause_others_available,
                          media_keys=keys)
    tray = TrayIcon(window, Gtk.main_quit)  # noqa: F841 — значок живёт, пока жива ссылка
    if show:
        window.present()
    try:
        run(player, Gtk.main, Gtk.main_quit, text_speaker)
    finally:
        if keys is not None:
            keys.stop()


def media_keys() -> MediaKeys | None:
    """Медиакнопки рабочего стола на сессионной шине; шины нет — без них."""
    try:
        connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except GLib.Error:
        return None
    return MediaKeys(connection)


def run(player: Player, main_loop: Callable[[], None], quit_loop: Callable[[], None],
        text_speaker: TextSpeaker | None = None) -> None:
    """Плеер в главном цикле; SIGTERM/SIGINT/SIGHUP — выход, сообщения сохраняются в
    messages.json для следующего запуска (Player.shutdown).

    Свой текст (только с окном): остатки прошлых запусков удаляются до player.start(), выход
    TextSpeaker — до player.shutdown(), иначе его release() пришёл бы в остановленный плеер."""
    def on_signal() -> bool:
        quit_loop()
        return GLib.SOURCE_REMOVE

    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGTERM, on_signal)
    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGINT, on_signal)
    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGHUP, on_signal)  # закрытие терминала

    try:
        if text_speaker is not None:
            text_speaker.cleanup_leftovers()
        player.start()
        main_loop()
    finally:
        try:
            if text_speaker is not None:
                text_speaker.shutdown()
        finally:
            player.shutdown()


if __name__ == "__main__":
    sys.exit(main())
