"""Запуск сервера: `python3 -m tts_server serve`.

Окружение — в `tts_server.config`. Первая строка вывода — http://<host>:<port>/.
Выход: 0 — SIGTERM или SIGINT; 1 — адрес не занять; 2 — неверное окружение или аргументы.
"""

import argparse
import os
import signal
import sys

from tts_server.api import make_server
from tts_server.claude_code import ClaudeCode
from tts_server.config import ConfigError, load_config
from tts_server.inbox import Inbox
from tts_server.store import Store

NAME = "tts_server"


def serve(_args: argparse.Namespace) -> int:
    """Сервер К1, К2 и К3 в этом процессе; SIGTERM, как и SIGINT, — штатная остановка с кодом 0, в том числе во время
    старта.

    Остановка закрывает сервер (`with server`): открытые потоки событий кончаются до закрытия хранилища; затем
    останавливается разборщик хуков, неразобранные записи остаются во входящей таблице.
    """
    # SIGTERM прерывает старт, печать и serve_forever исключением в главном потоке, как SIGINT
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        return run_server()
    except KeyboardInterrupt:
        return 0


def run_server() -> int:
    try:
        config = load_config(os.environ)
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 2
    config.data.mkdir(parents=True, exist_ok=True)
    store = Store(config.database)
    inbox = Inbox(config.database, ClaudeCode(store).handle)
    try:
        try:
            server = make_server(store, inbox, config.host, config.port)
        except OSError as error:
            print(f"{config.host}:{config.port}: адрес не занять: {error}", file=sys.stderr)
            return 1
        with server:
            inbox.start()
            print(f"http://{config.host}:{server.server_address[1]}/", flush=True)
            server.serve_forever()
    finally:
        inbox.stop()
        store.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog=NAME, description="Сервер TTS: хуки Claude Code (К1), общий приём (К2) и поток событий (К3)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="слушать TTS_SERVER_HOST:TTS_SERVER_PORT, данные — в TTS_SERVER_DATA").set_defaults(handler=serve)
    try:
        args = parser.parse_args()
    except SystemExit as error:
        return 2 if error.code else 0
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
