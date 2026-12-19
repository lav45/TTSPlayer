---
okf_version: "0.2.1"
---

# Install

* [Запуск плеера: bin/tts-player](install/launcher.md) - bin/tts-player: скрипт запуска плеера, подкоманды session и sink, выбор Python
* [Удаление: uninstall.sh](install/uninstall-script.md) - uninstall.sh: что убирает, флаги --purge и --claude-tts, что остаётся
* [Установка и обновление: install.sh](install/install-script.md) - install.sh: шаги установки на Linux (apt) и macOS (Homebrew), флаги, повторный запуск

# Integration

* [Плагин OpenCode](integrations/opencode-plugin.md) - Плагин OpenCode: сессии, вкладки TUI и речь ответов уходят на сервер по К2
* [Связь с claude-code-tts](integrations/claude-code-tts.md) - Что плеер берёт у claude-code-tts: config.json для установщика, голос персоны при первом запуске, команда sink
* [Хук claude-code-hook](integrations/claude-code-hook.md) - bin/claude-code-hook: JSON хука Claude Code уходит на сервер по К1 фоновым curl с повторами, журнал hook.log
* [Хуки Claude Code](integrations/claude-code-hooks.md) - Шесть событий Claude Code, которые обрабатывает tts-player-hook, и запись хуков в settings.json

# Module

* [HTTP API плеера и клиент](modules/player-api.md) - Единственный вход плеера: ApiServer, клиент player_api и команда session.
* [TTS сервис: голоса и синтез К5](modules/tts-service.md) - tts_service: папка голосов Supertonic и её каталог на GitHub, синтез предложения в WAV со скоростью и громкостью, маршруты К5, окружение и запуск serve.
* [Воспроизведение, пауза других плееров, медиакнопки](modules/playback.md) - Playback на GStreamer, простой вывода, MPRIS-пауза и захват медиакнопок.
* [Диктовка и ворота звука](modules/dictation.md) - DictationWatch следит за записью через pactl, DictationGate закрывает звук на время диктовки.
* [Источник серверов К7](modules/server-feed.md) - ServerFeed держит поток К3 и клиент К6 каждого сервера из настроек и зовёт FeedPort ядра в цикле GLib; курсоры в файле.
* [Клиент TTS сервиса К5 и подготовка текста](modules/tts-client.md) - TtsClient: голоса, синтез предложения в WAV, каталог, установка и удаление; speech_sentences чистит текст и режет на предложения.
* [Клиент К6: сессии и сообщения сервера](modules/server-api.md) - ServerApi читает у сервера активные сессии, страницы сообщений и текст сообщения; ServerError; общий разбор адреса.
* [Клиент потока событий К3](modules/sse-client.md) - EventStream читает GET /events сервера: события ServerEvent, курсор Last-Event-ID, переподключение.
* [Настройки и служебные модули](modules/settings-and-runtime.md) - PlayerSettings, SettingsError, runtime_dir, Instance, Background, atomic_json.
* [Окно, представление и запуск](modules/window-and-view.md) - PlayerWindow и трей на GTK, view без Gtk, __main__ с разбором аргументов и главным циклом.
* [Сервер: приём хуков Claude Code К1](modules/server/claude-code-hooks.md) - POST /claude-code/{event}, входящая таблица и разборщик, разбор событий хука и transcript без повторов.
* [Сервер: хранилище и журнал событий](modules/server.md) - tts_server: хранилище Store, маршруты К2, поток событий К3, маршруты К6, окружение и запуск serve.
* [Синтез, деление на предложения и хранение](modules/synthesis-and-storage.md) - Synthesizer и TextSpeaker синтезируют через TTS сервис К5, SentenceSplitter делит текст сообщения, хранилище предложений и messages.json.
* [Ядро плеера: курсор, очереди, сессии](modules/player-core.md) - Player ведёт курсор по очередям сессий серверов; FeedPort, MessageQueue, Sessions, кэш и модель данных.

# Testing

* [GUI-тесты окна и e2e плеера](testing/gui-and-e2e.md) - Случаи окна под broadwayd, как их запускает test_window_gui, и приёмка процесса плеера в test_player_e2e
* [Запуск тестов и общие заглушки](testing/running-tests.md) - Команда запуска, окружение GIO без GVfs, общие заглушки источника серверов, API плеера и MPRIS
