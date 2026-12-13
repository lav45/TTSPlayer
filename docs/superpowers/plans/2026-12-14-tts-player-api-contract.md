# План: контракт плеера — HTTP API

Спецификация: `docs/superpowers/specs/2026-12-14-tts-player-api-contract-design.md`.

1. `sentence_store.py` (`SentenceStore`, `parse_sentence`) вместо `inbox.py`; тесты.
2. `api_server.py` (`ApiServer`): /health, /sessions, /session, /speak, /sentence; вызовы в главный цикл; тесты вместо
   `test_net_intake.py`.
3. `Player`: без `Inbox`, `ControlRequests`, `HookTasks`, `NetIntake`; `take_task`, `take_sentence`, `sessions_view`,
   `listen`; `__main__`; удалить `control.py`, `hook_tasks.py`, `mailbox.py`, `net_intake.py` и их тесты;
   `test_player.py` — подача через `take_sentence`/`take_task`.
4. Настройки: порт 1–65535 (`player_settings`, экран настроек).
5. `player_api.py` + `session_command`, `hook_command`, `sink_command` через API; `runtime_dir`, `sessions`, `instance`
   без лишнего; тесты, e2e.
6. Форк `claude-code-tts`: `CLAUDE_TTS_PLAYER_URL` в `msgqueue.write_message`; тесты форка; коммит; push — не делать
   (пользователь сам).
7. README, README плагина OpenCode, докстринги; полный прогон тестов обоих репозиториев.
8. Коммит, переустановка `claude-tts`, перезапуск плеера, проверка живым: `/health`, `/sessions`, хук `start`, речь
   ответа Claude Code через `sink`.
