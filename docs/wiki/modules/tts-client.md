---
type: Module
title: "Клиент TTS сервиса К5 и подготовка текста"
description: "TtsClient: голоса, синтез предложения в WAV, каталог, установка и удаление; speech_sentences чистит текст и режет на предложения."
sources:
  - resource: ../../../tts_player/tts_client.py
  - resource: ../../../tts_player/speech_text.py
  - resource: ../../../tts_player/server_address.py
  - resource: ../../../tts_player/server_reply.py
  - resource: ../../../tests/test_tts_client.py
  - resource: ../../../tests/test_speech_text.py
verified: 2026-12-19T15:42:44Z
---

# Клиент TTS сервиса К5 и подготовка текста

`tts_client.py` — читающая сторона [маршрутов К5 сервиса](tts-service.md): `TtsClient(url, *, timeout=60.0)`,
стандартная библиотека (`http.client`), каждый запрос на своём соединении. Адрес — `http://хост:порт` без пути, запроса
и фрагмента, иначе `ValueError`; разбор общий с [клиентом К6](server-api.md) и [потоком К3](sse-client.md)
(`parse_server_address`). Проверка типа поля и текст причины ответа — общие с клиентом К6, `server_reply.py` (`field`,
`error_text`).

## Запросы

| Метод                                           | Запрос                | Результат                                  |
|-------------------------------------------------|-----------------------|--------------------------------------------|
| `voices()`                                      | `GET /voices`         | `list[Voice(id, speakers, langs)]`         |
| `synthesize(text, voice, speaker, speed, lang)` | `POST /synthesize`    | `bytes` — WAV одного предложения           |
| `catalog()`                                     | `GET /voices/catalog` | `list[CatalogVoice(id, bytes, installed)]` |
| `install(voice_id)`                             | `POST /voices/{id}`   | `None` (201 и 200 — успех)                 |
| `remove(voice_id)`                              | `DELETE /voices/{id}` | `None` (204)                               |

`synthesize` шлёт JSON `{text, voice, speaker, speed, lang}`; ответ без заголовка WAV (`RIFF`…`WAVE`) — ошибка.
`install` ждёт ответа `INSTALL_TIMEOUT` (630 с): сервис качает голос с GitHub до `DOWNLOAD_DEADLINE` (600 с), остальные
запросы — `timeout` клиента. `voice_id` в пути кодируется целиком. Лишние поля ответа игнорируются, тип каждого
проверяется (`speakers` и `bytes` — целые, не `true`; `langs` — список строк; `installed` — булево).

## Ошибки

Любой сбой — `TtsError` с причиной в тексте: нет связи, тайм-аут, обрыв соединения, ответ не 2xx (код, причина и поле
`error` ответа сервиса, иначе начало тела; 404 голоса — тоже), ответ не JSON или не того вида.

## Подготовка текста

`speech_text.py` — `speech_sentences(text)`: `filter_text` (убирает разметку, код, ссылки, секреты, служебные фразы
агента) и `split_sentences` (деление по знаку конца и пробелу). Нечего произносить — пустой список. Правила перенесены
из claude-code-tts без изменений (MIT, уведомление в шапке модуля), `speech_sentences` добавлена; режим документа форка
(`filter_document`) не перенесён.

## Тесты

`tests/test_tts_client.py`: заглушка сервиса на `http.server` в процессе теста отдаёт по (методу, пути) заранее заданные
код и тело и запоминает запросы; тайм-аут и обрыв — слушающий сокет без `accept` и с закрытием сразу после него.
`tests/test_speech_text.py`: тесты форка на `filter_text`, секреты и `split_sentences`, плюс `speech_sentences`.
