---
type: Module
title: "Диктовка и ворота звука"
description: "DictationWatch следит за записью через pactl, DictationGate закрывает звук на время диктовки."
sources:
  - resource: ../../../tts_player/dictation_gate.py
  - resource: ../../../tts_player/dictation_watch.py
verified: 2026-12-19T00:00:01Z
---

# Диктовка и ворота звука

## DictationWatch

`DictationWatch` (`dictation_watch.py`) решает, идёт ли диктовка. Диктовка идёт, если есть поток записи
(`source-output`), у клиента которого процесс (PID из `pipewire.sec.pid`) запущен из `claude_dir` (по умолчанию
`~/.local/share/claude/versions`), или у потока метка `application.name = whisper-dictate`. Других имён не смотрит.

`start()` запускает `pactl subscribe` и первую проверку; на события `new` и `remove` по `source-output` проверка —
список потоков, затем список клиентов. Проверки не перекрываются: событие во время проверки даёт ещё одну после неё.
Каждый вызов `pactl` идёт с `LC_ALL=C`. `on_change(active)` зовётся из цикла GLib только при смене. Сбой (`pactl` не
запустился, `subscribe` вышел, список не прочитан) — одна строка WARNING, диктовка считается неидущей, слежение до конца
запуска не возобновляется. `stop()` убивает процессы pactl. Слежение запускается только на Linux при наличии `pactl`
([__main__](window-and-view.md)).

## DictationGate

`DictationGate` (`dictation_gate.py`) — один на процесс. `closed()` истинно, пока диктовка идёт; кончилась — ворота
открыты сразу. `set_dictating(active)` зовёт DictationWatch. `subscribe(on_change)` — подписчики
([Player](player-core.md) и [TextSpeaker](synthesis-and-storage.md)) зовутся только при смене `closed()`; ошибка
подписчика пишется в журнал и остальных не останавливает. Подписчик не вызывает `set_dictating`. `stop()` — выход
плеера: колбэков больше нет.

Закрытые ворота не пускают звук плеера и своего текста; для других плееров плеер при этом считается звучащим. Закрылись
при звуке — пауза, как ⏸, на начале прерванного предложения; открытие её не снимает, продолжает ▶.
