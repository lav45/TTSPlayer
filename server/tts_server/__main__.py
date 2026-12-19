"""Запуск сервера: `python3 -m tts_server serve`.

Окружение — в `tts_server.config`. Первая строка вывода — http://<host>:<port>/.
Выход: 0 — SIGTERM или SIGINT; 1 — адрес не занять; 2 — неверное окружение или аргументы.
"""

import argparse
import os
import signal
import sys
import threading
from datetime import datetime, timedelta, timezone

from tts_server.api import make_server
from tts_server.claude_code import ClaudeCode
from tts_server.config import ConfigError, load_config
from tts_server.inbox import Inbox
from tts_server.store import Store

NAME = "tts_server"
# Как часто serve чистит хранилище по сроку, с
PURGE_INTERVAL = 3600


class RetentionPurge:
    """Чистка хранилища по сроку (Store.purge): purge() — сейчас, start() — ещё и раз в interval секунд в своём потоке.
    Сбой чистки — строка в stderr и ничего больше: сервер работает, следующая чистка — в срок."""

    def __init__(self, store: Store, retention: timedelta, interval: float) -> None:
        self._store = store
        self._retention = retention
        self._interval = interval
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, name="purge", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Ждёт конца начатой чистки; новых нет."""
        self._stopping.set()
        if self._thread.is_alive():
            self._thread.join()

    def purge(self) -> None:
        try:
            self._store.purge(datetime.now(timezone.utc), self._retention)
        except Exception as error:
            print(f"purge: чистка по сроку не удалась: {error!r}", file=sys.stderr, flush=True)

    def _run(self) -> None:
        while not self._stopping.wait(self._interval):
            self.purge()


def serve(_args: argparse.Namespace) -> int:
    """Сервер К1, К2, К3 и К6 в этом процессе над окружением процесса; чистка по сроку — раз в PURGE_INTERVAL."""
    return serve_with(os.environ, PURGE_INTERVAL)


def serve_with(environ: dict[str, str], purge_interval: float) -> int:
    """Сервер над окружением environ; SIGTERM, как и SIGINT, — штатная остановка с кодом 0, в том числе во время
    старта. Хранилище чистится по сроку при старте, до первой строки вывода, и раз в purge_interval секунд; сбой
    чистки, и при старте, и в срок, — строка в stderr, сервер работает.

    Остановка закрывает сервер (`with server`): открытые потоки событий кончаются до закрытия хранилища; затем
    останавливаются чистка по сроку и разборщик хуков, неразобранные записи остаются во входящей таблице.
    """
    # SIGTERM прерывает старт, печать и serve_forever исключением в главном потоке, как SIGINT
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        return run_server(environ, purge_interval)
    except KeyboardInterrupt:
        return 0


def run_server(environ: dict[str, str], purge_interval: float) -> int:
    try:
        config = load_config(environ)
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 2
    config.data.mkdir(parents=True, exist_ok=True)
    store = Store(config.database)
    inbox = Inbox(store, ClaudeCode(store).handle)
    purge = RetentionPurge(store, config.retention, purge_interval)
    try:
        purge.purge()
        try:
            server = make_server(store, inbox, config.host, config.port, config.page_limit)
        except OSError as error:
            print(f"{config.host}:{config.port}: адрес не занять: {error}", file=sys.stderr)
            return 1
        with server:
            inbox.start()
            purge.start()
            print(f"http://{config.host}:{server.server_address[1]}/", flush=True)
            server.serve_forever()
    finally:
        purge.stop()
        inbox.stop()
        store.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog=NAME, description="Сервер TTS: хуки Claude Code (К1), общий приём (К2), поток событий (К3) и сессии с сообщениями постранично (К6)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="слушать TTS_SERVER_HOST:TTS_SERVER_PORT, данные — в TTS_SERVER_DATA").set_defaults(handler=serve)
    try:
        args = parser.parse_args()
    except SystemExit as error:
        return 2 if error.code else 0
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
