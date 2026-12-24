---
type: Module
title: "Клиент К6: сессии и сообщения сервера"
description: "ServerApi читает у сервера активные сессии, страницы сообщений и текст сообщения; ServerError; общий разбор адреса."
sources:
  - resource: ../../../tts_player/server_api.py
  - resource: ../../../tts_player/server_address.py
  - resource: ../../../tts_player/server_reply.py
  - resource: ../../../tests/test_server_api.py
verified: 2026-12-19T15:42:44Z
---

# Клиент К6: сессии и сообщения сервера

`server_api.py` — читающая сторона [маршрутов К6 сервера](server.md): `ServerApi(url, *, timeout=5.0)`, стандартная
библиотека (`http.client`), каждый запрос на своём соединении. Адрес — `http://хост:порт` без пути, запроса и фрагмента,
иначе `ValueError`. Ответ читается по известным полям датаклассов: лишние поля сервера игнорируются, тип каждого поля
проверяется (`cwd` и `iterator` — строка или `null`, `id` — целое, не `true`, `done` — булево). Разбор адреса общий с
[клиентом потока К3](sse-client.md): `parse_server_address` в `server_address.py`; проверка типа поля (`field`) и текст
причины ответа (`error_text`: поле `error`, иначе начало тела до 200 знаков) — общие с [клиентом К5](tts-client.md),
`server_reply.py`.

## Запросы

| Метод                                   | Запрос                                          | Результат                                         |
|-----------------------------------------|-------------------------------------------------|---------------------------------------------------|
| `sessions()`                            | `GET /sessions`                                 | `list[SessionInfo(session_id, cwd, harness, at)]` |
| `messages(session_id, iterator, limit)` | `GET /sessions/{sid}/messages?limit=&iterator=` | `Page(items, iterator, prev_iterator, done)`      |
| `message(session_id, message_id)`       | `GET /sessions/{sid}/messages/{id}`             | `Message(id, session_id, kind, text, at)`         |

`items` — `MessageInfo(id, kind, at, title)` без текста (`title` — заголовок сервера, нет в ответе — `""`; необязательны
поля со значением по умолчанию); `cwd` может быть `None`. `session_id` в пути кодируется целиком (`/` и пробел тоже).
`iterator` и `limit` уходят в запрос как есть, без них — не уходят; их допустимость решает сервер (400).

## Ошибки

Нет сессии или сообщения (404) у `messages` и `message` — `None`. Всё остальное — `ServerError` с причиной в тексте: нет
связи, тайм-аут, обрыв соединения, ответ не 200 и не 404 (код, причина и поле `error` ответа сервера; 404 на `sessions`
тоже), ответ не JSON или не того вида (нет поля, поле не того типа — имя поля в причине).

## Тесты

`tests/test_server_api.py`: заглушка сервера на `http.server` в процессе теста отдаёт по пути запроса заранее заданные
код и тело и запоминает пути; лишние поля и поля не того типа — `ResponseFieldsTest`; тайм-аут и обрыв — слушающий сокет
без `accept` и с закрытием сразу после него.
