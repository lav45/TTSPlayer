"""Запуск TTS сервиса: `python3 -m tts_service serve`.

Окружение — в `tts_service.config`. Первая строка вывода — http://<host>:<port>/.
Выход: 0 — SIGTERM или SIGINT; 1 — адрес не занять; 2 — неверное окружение или аргументы.
"""

import argparse
import os
import signal
import sys

from tts_service.api import make_server
from tts_service.catalog import Catalog
from tts_service.config import ConfigError, load_config
from tts_service.engine import SherpaEngine, Synthesizer
from tts_service.voices import Voices

NAME = "tts_service"


def serve(_args: argparse.Namespace) -> int:
    """Сервис К5 над окружением процесса; SIGTERM, как и SIGINT, — штатная остановка с кодом 0, в том числе во время
    старта."""
    # SIGTERM прерывает старт, печать и serve_forever исключением в главном потоке, как SIGINT
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        return run_server(os.environ)
    except KeyboardInterrupt:
        return 0


def run_server(environ: dict[str, str]) -> int:
    try:
        config = load_config(environ)
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 2
    config.voices.mkdir(parents=True, exist_ok=True)
    try:
        voices = Voices(config.voices)
        catalog = Catalog(config.github_api, voices)
        catalog.clear_temp()
        server = make_server(voices, Synthesizer(SherpaEngine()), catalog, config.host, config.port)
    except OSError as error:
        print(f"{config.host}:{config.port}: адрес не занять: {error}", file=sys.stderr)
        return 1
    with server:
        print(f"http://{config.host}:{server.server_address[1]}/", flush=True)
        server.serve_forever()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog=NAME, description="TTS сервис К5: голоса Supertonic из папки и синтез предложения в WAV")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="слушать TTS_SERVICE_HOST:TTS_SERVICE_PORT, голоса — в TTS_SERVICE_VOICES").set_defaults(handler=serve)
    try:
        args = parser.parse_args()
    except SystemExit as error:
        return 2 if error.code else 0
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
