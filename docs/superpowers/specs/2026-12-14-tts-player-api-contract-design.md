# Контракт плеера — HTTP API

Дата: 2026-12-14. Решение пользователя: всё взаимодействие с плеером — только через его HTTP API; файловые «почтовые
ящики» (`control/`, `hook-queue/`, `inbox/`) и чтение `sessions.json` клиентами уходят.

## Было

| Клиент                                                                             | Канал                                                  |
|------------------------------------------------------------------------------------|--------------------------------------------------------|
| хуки Claude Code (`tts-player-hook`), `tts-player session add/remove/clear/select` | файлы `control/`                                       |
| гейт хуков (`session has`, активная сессия), проба «плеер запущен»                 | `sessions.json`, `player.lock`                         |
| `claude-tts speak --from-hook` (форк, `CLAUDE_TTS_QUEUE_DIR`)                      | файлы `hook-queue/`                                    |
| демон `claude-tts` → `tts-player sink` (WAV на предложение)                        | файлы `inbox/`                                         |
| плагин OpenCode                                                                    | HTTP `/speak`, `/session` (сервер писал в те же ящики) |

## Стало

Единственный вход плеера — HTTP-сервер (`tts_player/api_server.py`, класс `ApiServer`) на `listen_host:listen_port` из
настроек плеера. Порт 0 («не слушать») больше не допускается: 1–65535, по умолчанию `127.0.0.1:8737`.

Сервер работает в своём потоке; каждый запрос, меняющий плеер, выполняется в главном цикле GLib (`GLib.idle_add`), поток
сервера ждёт результат (не дольше `MAIN_LOOP_WAIT`, иначе 503). Поэтому ответ приходит, когда плеер уже сделал своё:
после `POST /session add` сессия в списке.

| Запрос                                           | Тело                                                                                   | Ответ                                                       | Действие                                                                            |
|--------------------------------------------------|----------------------------------------------------------------------------------------|-------------------------------------------------------------|-------------------------------------------------------------------------------------|
| `GET /health`                                    | —                                                                                      | 200 `{"ok": true}`                                          | плеер запущен                                                                       |
| `GET /sessions`                                  | —                                                                                      | 200 `{"active": id\|null, "sessions": [{"id", "project"}]}` | список сессий                                                                       |
| `POST /session`                                  | `{"op": "add"\|"remove"\|"clear"\|"select", "session", "cwd"}` (`cwd` — у add и clear) | 200 `{"ok": true}`                                          | `add_session` / `remove_session` / `clear_session` / `select_typed_session`         |
| `POST /speak`                                    | задача (поля задачи хука, как раньше) или просто текст                                 | 202 `{"id"}`                                                | `cwd` → сначала add; затем `Player.take_task`                                       |
| `POST /sentence?task=<id>&name=<имя WAV демона>` | WAV (`audio/wav`), до 64 МиБ                                                           | 202 `{"ok": true}`                                          | WAV — в `store/` под именем `<recv_ns>_<task>_<name>`, затем `Player.take_sentence` |

Негодный запрос — 400 с причиной; неизвестный путь — 404. Проверки доступа нет (как раньше).

### Плеер

- `Inbox` (слежение за `inbox/`) → `SentenceStore` (`tts_player/sentence_store.py`): владеет `store/` (чистка остатков
  на старте, атомарная запись присланного WAV), `parse_sentence` переезжает туда же.
- Удаляются `control.py`, `hook_tasks.py`, `mailbox.py`, `net_intake.py`; `runtime_dir.inbox_dir/hook_queue_dir`,
  `sessions.control_dir`. `instance.is_locked` остаётся: им `install.sh` и `uninstall.sh` находят процесс плеера, чтобы
  остановить его (управление процессом, а не общение с плеером); клиенты смотрят `/health`.
- Разбор полей задачи (`HookTasks._parse`) переезжает в сервер; `Player._on_hook_task` → `take_task` (без
  `control.drain`: add приходит отдельным запросом раньше), `_on_sentence` → `take_sentence`.
- `sessions.json`, `messages.json`, `player.lock` остаются внутренним состоянием плеера.

### Клиенты

- `tts_player/player_api.py` — клиент на стандартной библиотеке (хук зовут на каждом событии): адрес (`TTS_PLAYER_URL`,
  иначе `listen_host/listen_port` из `settings.json` плеера; `0.0.0.0`/`::` → `127.0.0.1`), `health`, `sessions`,
  `session`, `sentence`. Плеер недоступен — `PlayerUnavailable`.
- `tts-player session …` — через API. Плеер не запущен: `add` — код 1 («сессия не добавлена»); `remove`, `clear`,
  `select` — код 0, делать нечего; `has` — код 1.
- `tts-player-hook start` — плеер не отвечает на `/health` → запуск `tts-player --tray` и ожидание `/health` до
  `PLAYER_START_WAIT`; не дождался — ошибка хука. Затем `session add`.
- Речь хука: `claude-tts speak` получает `CLAUDE_TTS_PLAYER_URL` (вместо `CLAUDE_TTS_QUEUE_DIR`).
- `tts-player sink` — `POST /sentence` с WAV; сбой — stderr и syslog, как раньше.
- Форк `claude-code-tts`: `msgqueue.write_message` при `CLAUDE_TTS_PLAYER_URL` отправляет сообщение `POST /speak`, а не
  пишет файл очереди; `CLAUDE_TTS_QUEUE_DIR` убирается. Плеер недоступен — ошибка в stderr, файла нет.
- Плагин OpenCode — уже через API.

Плеер не запущен — запросы речи и предложений теряются (решено пользователем): раньше файлы копились до его старта.

## Переход

Хуки и `sink` работают из рабочего дерева `master` сразу после коммита, поэтому в одну минуту: коммит плеера, коммит
форка, переустановка `claude-tts` из клона (`uv tool install --reinstall`), перезапуск плеера. Старые каталоги `inbox/`,
`hook-queue/`, `control/` в `$XDG_RUNTIME_DIR/tts-player` больше не читаются; `uninstall.sh --purge` убирает весь
каталог.
