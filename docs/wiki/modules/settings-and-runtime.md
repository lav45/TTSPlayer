---
type: Module
title: "Настройки и служебные модули"
description: "PlayerSettings, SettingsError, runtime_dir, Instance, Background, atomic_json."
sources:
  - resource: ../../../tts_player/player_settings.py
  - resource: ../../../tts_player/settings_error.py
  - resource: ../../../tts_player/runtime_dir.py
  - resource: ../../../tts_player/instance.py
  - resource: ../../../tts_player/background.py
  - resource: ../../../tts_player/atomic_json.py
verified: 2026-12-19T18:26:56Z
---

# Настройки и служебные модули

## PlayerSettings

`PlayerSettings` (`player_settings.py`) — собственные настройки плеера в `$XDG_CONFIG_HOME/tts-player/settings.json`
(иначе `~/.config/tts-player/settings.json`). `Prefs` и значения по умолчанию:

- `tail` = 5, целое 1–20 — длина хвоста очереди;
- `autoplay` = true — кнопка ⏩;
- `pause_others` = true — пауза других плееров;
- `gap_ms` = 3000, целое 0–10000 — тишина до и после речи;
- `tts_url` = `http://127.0.0.1:8738` — адрес [TTS сервиса](tts-service.md), `http://хост:порт`, читается при старте;
- `voice` = `supertonic-3`, `speaker` = 3 (целое ≥ 0), `lang` = `ru`, `speed` = 1.7 (0.5–4.0) — голос озвучки,
  `speech_voice` собирает их в `SpeechVoice`; `voice` по умолчанию — только когда в файле его нет: [install.sh
  client](../install/install-script.md#роль-client) вписывает id скачанного голоса (например
  `sherpa-onnx-supertonic-3-tts-int8-2026-05-11`) с говорящим и скоростью [персоны
  claude-tts](../integrations/claude-code-tts.md), первый запуск плеера без голоса в файле переносит голос персоны, а
  скачанный в окне голос становится голосом плеера, если голоса настроек нет в сервисе ([окно](window-and-view.md));
  `import_voice` пишет переданные значения, только если `voice` в файле нет;
- `servers` = `["http://127.0.0.1:8737"]` — адреса серверов сообщений, каждый `http://хост:порт`, список может быть
  пуст; плеер передаёт их [источнику серверов](server-feed.md) при старте и в `apply_prefs`;
- `text_cache_count` = 500 и `text_cache_days` = 30, `audio_cache_count` = 200 и `audio_cache_days` = 7 — сколько
  сообщений и дней плеер хранит скачанный текст и озвучку ([кэш ядра](player-core.md)); целые ≥ `CACHE_LIMIT_MIN` (1).

`load` не бросает: на порче возвращает значения по умолчанию и пишет предупреждение; лишние ключи игнорируются (и
`listen_host`, `listen_port` старых файлов: адреса API плеера в настройках нет, `save` их не пишет). `save` пишет файл.
`import_voice(voice)` — голоса в файле нет — годные голос, говорящий и скорость записываются в файл: при первом запуске
плеера — активной персоны claude-tts (`persona_voice`), у install.sh client — id установленного голоса с говорящим и
скоростью персоны. Экран настроек — в [окне](window-and-view.md).

## SettingsError

`SettingsError` (`settings_error.py`) — причина, по которой настройки не прочитаны или не сохранены; текст показывается
на экране.

## Каталоги

`runtime_dir()` (`runtime_dir.py`) возвращает `$XDG_RUNTIME_DIR`; на macOS без него — `$TMPDIR`; иначе `None`. Там — то,
что живёт с процессом: `player.lock`, `player.log` (`player_log_path`: сюда дописывает перезапуск из install.sh и плеер,
ушедший в фон), `text/` своего текста. `state_home()` — `$XDG_STATE_HOME` (пустой или нет — `~/.local/state`): плеер
держит в `tts-player/` `sessions.json`, `messages.json`, `cursors.json`. `cache_home()` — `$XDG_CACHE_HOME` (иначе
`~/.cache`): `tts-player/store/` с озвучкой. Постоянные каталоги переживают перезагрузку. Модуль использует только
стандартную библиотеку: его импортируют install.sh и uninstall.sh.

## Instance

`Instance` (`instance.py`) — единственный экземпляр плеера: `flock` на `player.lock`, в файле PID владельца. `acquire`
возвращает экземпляр или `None`, если блокировка занята. `holder_pid`, `read_pid` читают PID, `is_locked` проверяет
блокировку без записи. Клиенты блокировку не смотрят: запущен ли плеер, узнают по `GET /health`.

## Background

`detach(log)` (`background.py`) делит процесс надвое: потомок уходит в новую сессию процессов (`setsid`), stdin —
`/dev/null`, пока не готов, вывод идёт в терминал. Родитель ждёт: готов — строка «работает в фоне» и выход 0; потомок
вышел раньше — выход с его кодом. `Background.ready()` в потомке переводит вывод в журнал. Звать до первого потока и до
открытия окна. Использует только стандартную библиотеку.

## atomic_json

`write_json(path, data, create=True)` (`atomic_json.py`) пишет временный файл рядом и делает `os.replace`; сбой до
замены убирает временный. `OSError` наружу как есть. Пользуются `PlayerSettings`, `Sessions` и `SavedMessages`.
