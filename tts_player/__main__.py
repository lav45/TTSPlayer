"""Процесс плеера: разбор аргументов и главный цикл; устройство — в tts_player.player.

Запуск: python3 -m tts_player [--audio-sink NAME] [--tts-config-dir DIR] [--settings-file FILE]
                              [--no-gui] [--show] [--tray] [--foreground]
       python3 -m tts_player session add UUID CWD | remove UUID | clear UUID CWD | select UUID | has UUID
                                  (подкоманда — в tts_player.session_command; has: выход 0 — сессия в списке)
Каталоги — tts_player.runtime_dir: на время сеанса $XDG_RUNTIME_DIR (на macOS $TMPDIR) — замок,
журнал, свой текст; сессии, сообщения, курсоры серверов и прослушанное — $XDG_STATE_HOME/tts-player
(иначе ~/.local/state), озвучка — $XDG_CACHE_HOME/tts-player/store (иначе ~/.cache).
Синтез — TTS сервис (К5) по адресу tts_url настроек плеера (читается при старте), голос — из них
же; первый запуск без голоса в настройках берёт его из активной персоны claude-tts
(--tts-config-dir). Сессии и сообщения — с серверов из настроек (servers): источник ServerFeed
(К3 и К6), ядро — его FeedPort.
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
from tts_player.claude_tts_config import persona_voice  # noqa: E402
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
    MISSING, cache_home, player_log_path, runtime_dir, state_home)
from tts_player.sentence_splitter import SentenceSplitter  # noqa: E402
from tts_player.sentence_store import SentenceStore  # noqa: E402
from tts_player.server_feed import ServerFeed  # noqa: E402
from tts_player.sessions import Sessions, sessions_path  # noqa: E402
from tts_player import session_command  # noqa: E402
from tts_player.synthesizer import Synthesizer  # noqa: E402
from tts_player.text_speaker import TextSpeaker  # noqa: E402
from tts_player.tts_client import TtsClient  # noqa: E402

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
                        help="каталог claude-tts: при первом запуске голос, говорящий и"
                             " скорость активной персоны переносятся в настройки плеера")
    parser.add_argument("--settings-file",
                        default=str(PlayerSettings.default_path(os.environ)),
                        help="файл настроек плеера: хвост, пауза других плееров, голос,"
                             " адрес TTS сервиса")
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
    prefs = PlayerSettings(Path(args.settings_file).expanduser())
    tts_config = Path(args.tts_config_dir).expanduser() / "config.json"
    try:
        prefs.import_voice(persona_voice(tts_config))  # первый запуск: голос персоны claude-tts
    except SettingsError as e:
        logging.warning("голос персоны claude-tts не перенесён: %s", e)
    loaded_prefs = prefs.load()
    # синтез сообщений и своего текста; адрес сервиса — из настроек, при старте
    tts = TtsClient(loaded_prefs.tts_url)
    state = state_home()  # постоянное: переживает перезагрузку
    store = SentenceStore(cache_home())  # озвучка; общая у синтеза и ядра
    synthesizer = Synthesizer(tts, store)
    sessions = Sessions(sessions_path(state))
    sessions.load()  # сессии прошлого запуска — до player.start()
    output = OutputIdle()  # один на процесс: звук очереди и своего текста будит вывод для обоих
    gate = DictationGate()  # один на процесс: молчат и очередь, и свой текст
    watch = DictationWatch(dictation_changed(gate))  # слежение за диктовкой Claude Code
    try:
        if dictation_available():
            watch.start()
        player = Player(state, args.audio_sink, pause,
                        store=store, synthesizer=synthesizer, sessions=sessions,
                        # источник серверов: вызовы ядра — в главном цикле; остановит Player.shutdown
                        feed=lambda port, cursor_file: ServerFeed(list(loaded_prefs.servers), port,
                                                                  cursor_file),
                        splitter=SentenceSplitter(),  # остановит Player.shutdown
                        output=output, dictation=gate)
        player.apply_prefs(loaded_prefs)  # до start(): восстановленное режется по настройкам
        if args.no_gui:
            loop = GLib.MainLoop()
            run(player, loop.run, loop.quit)
        else:
            text_speaker = TextSpeaker(runtime, synthesizer, player,
                                       args.audio_sink, output, dictation=gate)
            run_gui(player, prefs, text_speaker, tts, args.show, pause is not None)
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


def run_gui(player: Player, prefs: PlayerSettings, text_speaker: TextSpeaker, tts: TtsClient,
            show: bool, pause_others_available: bool) -> None:
    from gi.repository import Gtk

    from tts_player.window import PlayerWindow, TrayIcon

    keys = media_keys()
    window = PlayerWindow(player, prefs, text_speaker, tts,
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
