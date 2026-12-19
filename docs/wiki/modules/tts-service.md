---
type: Module
title: "TTS сервис: голоса и синтез К5"
description: "tts_service: папка голосов Supertonic и её каталог на GitHub, синтез предложения в WAV со скоростью и громкостью, маршруты К5, окружение и запуск serve."
sources:
  - resource: ../../../tts/tts_service/voices.py
  - resource: ../../../tts/tts_service/engine.py
  - resource: ../../../tts/tts_service/catalog.py
  - resource: ../../../tts/tts_service/api.py
  - resource: ../../../tts/tts_service/config.py
  - resource: ../../../tts/tts_service/__main__.py
  - resource: ../../../tts/tests/test_voices.py
  - resource: ../../../tts/tests/test_engine.py
  - resource: ../../../tts/tests/test_catalog.py
  - resource: ../../../tts/tests/test_api.py
  - resource: ../../../tts/tests/service.py
  - resource: ../../../tts/tests/github.py
  - resource: ../../../tts/tests/test_config.py
  - resource: ../../../tts/tests/test_service.py
  - resource: ../../../tts/Dockerfile
  - resource: ../../../tts/compose.yaml
  - resource: ../../../tts/.env.example
  - resource: ../../../tts/systemd/tts-service-service
  - resource: ../../../tts/systemd/tts-service.service
  - resource: ../../../server/tts_server/api.py
  - resource: ../../../server/tts_server/config.py
verified: 2026-12-19T15:42:44Z
---

# TTS сервис: голоса и синтез К5

Сервис — пакет `tts_service` в `tts/` (Python 3.15, стандартная библиотека и `sherpa-onnx` 2.0.4, ffmpeg) в своём
контейнере. Один запрос синтеза — одно предложение: текст режет и чистит клиент, скорость и громкость применяет сервис.
Синтез, скорость и громкость перенесены из claude-code-tts (`tts_service/NOTICE`).

## Папка голосов

`Voices(folder)` (`voices.py`) читает папку заново на каждый вызов. Голос — подпапка с `tts.json` и `voice.bin`, `id` —
имя подпапки. `list()` — голоса по возрастанию `id`: `Voice(id, path, speakers, langs)`. `find(id)` читает только
подпапку `id` и молча, без строк в stderr, даёт `None`, если она не голос. `id`, который не имя подпапки (`is_voice_id`:
пустой, с `/` или NUL, с точки в начале — `.`, `..` и временные папки `.tmp-…`), — не голос; `list()` такие подпапки
пропускает молча.

- `speakers` — первое число заголовка `voice.bin` (шесть int64 — формы ttl и dp, как читает sherpa-onnx); модель для
  этого не грузится.
- `langs` — `SUPERTONIC_LANGS`: языки, которые движок Supertonic в sherpa-onnx 2.0.4 принимает в запросе (31, без
  служебного `na`). Список задаёт движок, а не файлы голоса: он одинаков у всех голосов.
- Подпапка без `tts.json` или `voice.bin`, с `voice.bin`, который не прочитать (`OSError`), с заголовком короче 48 байт
  или без говорящих в `list()` пропускается со строкой `voices: <имя> пропущен: <причина>` в stderr; файлы в папке
  голосов пропускаются молча.

## Каталог голосов

`Catalog(api_url, voices)` (`catalog.py`) — голоса выпуска `tts-models` sherpa-onnx на GitHub: ассеты с `supertonic` в
имени и расширением `.tar.bz2`, `id` — имя без расширения (должно быть именем подпапки голоса). Список берётся из
`<api_url>/repos/k2-fsa/sherpa-onnx/releases/tags/tts-models` на каждый запрос, адрес — `TTS_SERVICE_GITHUB_API`.

Ассет с адресом скачивания не по `http` и не по `https` в каталог не попадает.

- `install(id)` → `(голос, скачан ли сейчас)`. Голос уже есть в папке (в том числе не из каталога) — он сразу, GitHub не
  спрашивается. Иначе нет `id` в каталоге — `NotInCatalogError`. Установка и удаление одного голоса идут по очереди под
  замком этого голоса: второй запрос ждёт первый и видит голос уже установленным, другие голоса не ждут. Архив (адрес из
  ответа GitHub) скачивается во временную папку `.tmp-…` внутри папки голосов не дольше `DOWNLOAD_DEADLINE` (600 с),
  размер должен совпасть с размером ассета; `tarfile` с фильтром `data` распаковывает его; результат — единственная
  папка архива, она должна быть голосом (`read_voice`: `tts.json`, `voice.bin` с заголовком) и переименовывается в папку
  голосов целиком. Любой сбой (ответ GitHub, обрыв, битый архив, путь вне папки, не одна папка, не голос, занятое имя) —
  `CatalogError`; временная папка убирается, папка голосов не меняется.
- `remove(id)` — папка голоса переименовывается во временную и удаляется; нет такого голоса — `False`, подпапка, которая
  не голос, остаётся.
- `clear_temp()` — убирает временные папки `.tmp-…`, оставшиеся от прерванных скачивания и удаления; `serve` зовёт его
  при старте.

## Синтез

`Synthesizer(engine)` (`engine.py`): `synthesize(voice, text, speaker, speed, lang)` → байты WAV (16 бит, моно, частота
модели). Модель голоса грузится (`engine.load(voice.path)`) при первом запросе к голосу и остаётся в памяти по `id`;
загрузка и синтез идут по очереди под одной блокировкой. Шаги:

1. Модель синтезирует со скоростью 1.0 (Supertonic на большой скорости смазывает последние слова), язык — `lang`
   запроса.
2. `speed` ≠ 1 — `ffmpeg -af atempo=<speed>` (не дольше `FFMPEG_TIMEOUT`, 15 с); из очень короткого звука atempo не
   выдаёт ни одного отсчёта при коде 0 — это сбой.
3. Громкость: уровень речи — средний RMS самой громкой пятой части окон по 50 мс — приводится к -16 dBFS
   (`TARGET_DBFS`), но пик не выше -1 dBFS (`PEAK_DBFS`); усиление меньше 0.1 дБ не применяется.

`unload(id)` выгружает модель голоса из памяти (удаление голоса). Сбой загрузки или синтеза модели, пустой звук, сбой
ffmpeg — `SynthesisError` с причиной; модель, которая не загрузилась, грузится снова при следующем запросе.

Движок — интерфейс `Engine` (`load(path) -> Model`,
`Model.generate(text, speaker, lang) -> Audio(samples, sample_rate)`). `SherpaEngine` строит `OfflineTts` Supertonic из
файлов `*.int8.onnx`, `tts.json`, `unicode_indexer.bin` и `voice.bin` папки голоса, 4 потока onnxruntime. Тесты
подменяют движок (`tests/engines.py`).

## Маршруты К5

`api.make_server(voices, synthesizer, catalog, host, port)` — `ServiceServer` (`ThreadingHTTPServer`); таблица `ROUTES`
и диспетчер в `api.Handler`, как у сервера. Диспетчер `Handler` (`dispatch`, `read_body`, `find_route`, `json_object`,
`reply`) и чтение окружения (`config.read_text`, `config.read_number`) — копии из `server/tts_server/api.py` и
`server/tts_server/config.py`: сервер и сервис — отдельные образы, копии правятся вместе, вручную.

| Запрос                                                   | Ответ                                                                                                   |
|----------------------------------------------------------|---------------------------------------------------------------------------------------------------------|
| `GET /voices`                                            | 200 `[{id, speakers, langs}]` — `Voices.list()`                                                         |
| `POST /synthesize` `{text, voice, speaker, speed, lang}` | 200 `audio/wav` — `Synthesizer.synthesize`                                                              |
| `GET /voices/catalog`                                    | 200 `[{id, bytes, installed}]`; `installed` — голос есть в папке                                        |
| `POST /voices/{id}`                                      | 201 `{id, speakers, langs}` — скачан; 200 — уже был; 404 — нет в каталоге; 502 — сбой GitHub или архива |
| `DELETE /voices/{id}`                                    | 204 — папка голоса удалена, модель выгружена; 404 — нет такого голоса                                   |

Все поля `/synthesize` обязательны. Проверки по порядку: `text` — непустая строка, иначе 400, длиннее 10 000 символов
(`MAX_TEXT`) — 413; `voice` — непустая строка; `speed` — число от 0.5 до 4.0; голоса нет в папке — 404; `speaker` —
целое от 0 до `speakers - 1` голоса; `lang` — из `langs` голоса. Неверное поле — 400 с его именем в причине, до синтеза.
Сбой GitHub или архива в маршрутах каталога — 502 `{"error"}` с причиной. Сбой синтеза — 500
`{"error": "синтез не удался: …"}` и строка в stderr. Остальное — как у сервера: битый JSON или не объект — 400; тело
больше 1 МБ (`MAX_BODY`) — 413, тело не читается; неизвестный путь — 404; неизвестный метод — 405 с `Allow`; другой сбой
— 500. У каждой ошибки тело `{"error": "<причина>"}`, журнал запросов не ведётся.

## Окружение и запуск

`python3 -m tts_service serve` читает (`config.load_config`):

| Переменная               | По умолчанию             | Значение                                                             |
|--------------------------|--------------------------|----------------------------------------------------------------------|
| `TTS_SERVICE_HOST`       | `0.0.0.0`                | непустая строка                                                      |
| `TTS_SERVICE_PORT`       | `8738`                   | целое 1–65535                                                        |
| `TTS_SERVICE_VOICES`     | `/voices`                | папка голосов, создаётся                                             |
| `TTS_SERVICE_GITHUB_API` | `https://api.github.com` | адрес API GitHub для каталога (в тестах — заглушка), без `/` в конце |

Первая строка вывода — `http://<host>:<port>/`. Выход: 0 — SIGTERM или SIGINT; 1 — адрес не занять (первая строка stderr
начинается с `<host>:<port>`); 2 — неверное окружение (первая строка stderr начинается с имени переменной) или
аргументы; 3 — папку голосов не создать или не убрать в ней временные папки (первая строка stderr начинается с пути
папки).

## Тесты

`tts/tests/`: `test_voices.py` — папка голосов на временных данных (`tests/voices.py` пишет `tts.json` и заголовок
`voice.bin`); `test_engine.py` — `Synthesizer` с подменённым движком (синус вместо речи: длина WAV после atempo, уровень
-16 dBFS, потолок пика, загрузка модели один раз, сбои) и тест с настоящей моделью: запускается, когда
`TTS_SERVICE_TEST_VOICE` — путь к папке голоса Supertonic, русское предложение даёт WAV длиннее 0,5 с и не тишину;
`test_api.py` — маршруты синтеза на сервере в процессе теста (`tests/service.py`: свободный порт, подменённый движок,
заглушка GitHub); `test_catalog.py` — маршруты каталога против заглушки GitHub на `http.server` (`tests/github.py`:
ответ API выпуска, раздача tar.bz2, обрыв, код ошибки, пауза скачивания): список, установка, сбои, два одновременных
POST, медленное скачивание одного голоса не держит другие, предел скачивания, удаление с выгрузкой модели и только
настоящего голоса; `test_config.py` — окружение и процесс `serve` (вывод, создание папки голосов, уборка `.tmp-…` при
старте, SIGTERM, коды выхода 1, 2 и 3); `test_service.py` — usage, `build` и `start` (образа нет — сборка, затем
`compose up`; есть — сразу `compose up`) `tts-service-service` с заглушкой `docker`. Запуск — стадия `test` образа:
`docker build --target test -t tts-service:test tts && docker run --rm --label owner=claude-code --name claude-tts-service-unit tts-service:test`.
С настоящей моделью — копия папки голоса во временной папке, смонтированная в контейнер, и
`-e TTS_SERVICE_TEST_VOICE=/voices/supertonic-3`.

## Образ и установка

`tts/Dockerfile`: стадия `app` (`python:3.15-slim`, ffmpeg из apt, `sherpa-onnx==2.0.4` из pip, пакет в
`/app/tts_service`, `/app` в пути импорта файлом `app.pth`) и стадия `test` (плюс тесты и `systemd/`).
`tts/compose.yaml` поднимает образ `${TTS_SERVICE_IMAGE:-tts-service:app}`: внутри контейнера `0.0.0.0:8738`, на хосте
`${TTS_SERVICE_HOST:-127.0.0.1}:${TTS_SERVICE_PORT:-8738}` из `tts/.env`; папка голосов —
`${TTS_VOICES_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/tts/voices}` → `/voices`, на запись.

Вручную, из каталога `tts`:

```bash
cp .env.example .env   # адрес и порт на хосте, папка голосов; .env в git не идёт
ln -s "$PWD/systemd/tts-service-service" ~/.local/bin/tts-service-service
systemctl --user link "$PWD/systemd/tts-service.service"
systemctl --user enable --now tts-service.service
```

`tts-service-service start` собирает образ, если его нет, и держит `docker compose up` на переднем плане; `stop` —
`docker compose down`; `build` — `docker compose build`; без аргумента или с другим — usage в stderr и выход 2.
