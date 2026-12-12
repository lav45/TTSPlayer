# Плагин OpenCode для TTS Player

Плагин слушает события сервера OpenCode и отправляет ответы ассистента в плеер так же, как это делают хуки Claude Code:
текст копится по сессиям, озвучивается открытая в плеере сессия.

## Установка

Ссылкой из этого каталога (OpenCode подхватывает плагины без перезапуска):

```bash
mkdir -p ~/.config/opencode/plugins
ln -sfn "$(git -C /path/to/TTSPlayer rev-parse --show-toplevel)/integrations/opencode/tts-player" \
    ~/.config/opencode/plugins/tts-player
```

После установки в журнале плагина появляется строка `setup`:

```bash
tail -f "$XDG_RUNTIME_DIR/tts-player-opencode/plugin.log"
```

## Что делает

- `session.created` — `tts-player session add`: сессия появляется в списке плеера. Дочерние сессии субагентов в список
  не добавляются, их текст уходит в корневую сессию.
- `session.step.ended` (и `session.step.failed`) — берёт из `ctx.session.context` текст assistant-сообщения шага,
  выбрасывает markdown, код, ссылки и служебные блоки (те же правила, что у фильтра `claude-tts`) и кладёт задачу в
  `$XDG_RUNTIME_DIR/tts-player/hook-queue` — тот же вход, куда пишет хук Claude Code. Голос (`persona`, `speed`,
  `speed_method`) берётся из `~/.claude-tts/config.json`, как у хука.
- `session.deleted` — `tts-player session remove`.
- Активную сессию плагин не переключает: открытую сессию выбирает пользователь щелчком в плеере (в отличие от хука
  `UserPromptSubmit` Claude Code сессию не выбирает).

Задача не пишется, если плеер не запущен (`player.lock` не отвечает), `claude-tts` не в режиме `queue` или включён
`muted`. Повторная обработка одного шага двумя экземплярами плагина отсекается маркером в
`$XDG_RUNTIME_DIR/tts-player-opencode/seen/` (ключ — id сообщения).
