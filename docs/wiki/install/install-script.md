---
type: Install
title: "Установка и обновление: install.sh"
description: "install.sh: роли server (Linux) и client (Linux и macOS), шаги каждой, запуск из канала, повторный запуск"
sources:
  - resource: ../../../install.sh
  - resource: ../../../tests/test_install_server.py
  - resource: ../../../tests/test_install_client.py
  - resource: ../../../tests/install_scripts.py
  - resource: ../../../tts/compose.macos.yaml
verified: 2026-12-19T19:02:06Z
---

# Установка и обновление: install.sh

Скрипт ставит и обновляет части системы по ролям: `./install.sh <роль>…`, роли `server` и `client`, можно обе
(`./install.sh server client` — сначала server, потом client). Удаление — [uninstall.sh](uninstall-script.md); запуск
плеера — [bin/tts-player](launcher.md).

## Роли и проверки

- `server` — сервер сообщений, хуки Claude Code и плагин OpenCode, см. [«Роль server»](#роль-server);
- `client` — плеер и TTS сервис, см. [«Роль client»](#роль-client).

Без роли — ошибка (выход 1) с подсказкой ролей, ничего не делается: роли по умолчанию нет. Другой аргумент без `--` —
ошибка. Роль `client` — Linux и macOS, роль `server` — только Linux (её сервис ставится в systemd): `server` на macOS и
любая роль на другой ОС — ошибка до первого шага. Нет `docker` в PATH (на Linux — и `systemctl`) — ошибка до первого
шага любой из названных ролей, ничего не записано; скрипт их не ставит.

## Флаги

- `--dir <каталог>` — куда клонировать репозиторий; только при запуске из канала, по умолчанию
  `~/.local/share/tts-player`.
- `-h`, `--help` — справка.

## Запуск из канала

`curl -fsSL https://raw.githubusercontent.com/lav45/TTSReader/master/install.sh | bash -s -- [--dir <каталог>] <роль>…`.
Роль проверяется до клона. Если у скрипта нет файла, он клонирует `https://github.com/lav45/TTSReader.git` в каталог
`--dir` (при отсутствии git на Linux ставит его через apt-get, на macOS просит `xcode-select --install`) или, если там
уже клон, делает `git pull --ff-only`. Затем запускает `install.sh` из клона с теми же аргументами. Непустой каталог, не
являющийся клоном, — ошибка.

## Контейнер сервисом systemd

На Linux обе роли ставят свой контейнер одинаково (`make_env`, `install_unit`): `.env` каталога из `.env.example`,
только если файла нет; образ из текущего кода клона (`systemd/<имя>-service build`, то есть `docker compose build`);
ссылка `~/.local/bin/<имя>-service` на `systemd/<имя>-service` (её зовёт юнит); `systemctl --user link` юнита
`systemd/<имя>.service`, `enable` и `restart`: запущенный сервис перезапускается на новом образе, остановленный —
запускается.

Адрес контейнера для запросов с этой машины скрипт берёт из `.env` построчно, значения не исполняются (`env_value`):
адрес и порт на хосте; нет ключа — значение по умолчанию из `ports` `compose.yaml`; `0.0.0.0` (все адреса хоста) —
`127.0.0.1`.

## Роль server

1. `server/.env` из `server/.env.example`, если его нет.
2. Адрес сервера для хука: `bin/.env` с `TTS_SERVER_URL=http://<адрес>:<порт>`, только если файла нет. Адрес и порт —
   `TTS_SERVER_HOST` и `TTS_SERVER_PORT` из `server/.env` (без ключа — `127.0.0.1` и `8737`)
   ([хук](../integrations/claude-code-hook.md#адрес)).
3. Образ и сервис `tts-server` (`server/`), см. выше.
4. Хуки Claude Code: системный `python3 -m tts_player.claude_settings <клон>/bin/claude-code-hook` пишет в
   `~/.claude/settings.json` шесть записей ([запись хуков](../integrations/claude-code-hook.md#запись-в-settingsjson));
   хуки `tts-player-hook` прежнего плеера заменяются, чужие остаются.
5. Плагин OpenCode: ссылка `~/.config/opencode/plugins/tts-player` на `integrations/opencode/tts-player`
   ([плагин](../integrations/opencode-plugin.md)); если там не ссылка, а настоящий файл или каталог, он остаётся.

Transcript Claude Code сервер читает через том compose (см. [сервер](../modules/server.md)). Готовые `server/.env` и
`bin/.env` не трогаются (порт в `server/.env` поменяли после установки — `bin/.env` правится вручную).

## Роль client

1. Системные пакеты. Linux, через apt: `python3-gi`, `gir1.2-gtk-3.0`, `gir1.2-gstreamer-1.0`,
   `gir1.2-gst-plugins-base-1.0`, `gstreamer1.0-plugins-base`, `gstreamer1.0-plugins-good`, `pulseaudio-utils` (`pactl`
   для [диктовки](../modules/dictation.md)), `curl` (запрос каталога голосов), плюс необязательный `gir1.2-xapp-1.0`
   (значок трея XApp; без него — Gtk.StatusIcon), если он есть в репозитории. Ставятся только недостающие (`dpkg -s`),
   через `sudo apt-get install -y`. Без apt-get скрипт лишь называет нужные пакеты. macOS, через Homebrew: `pygobject3`,
   `gtk+3`, `gstreamer`, `adwaita-icon-theme` — недостающие (`brew list --formula`) через `brew install`; без Homebrew —
   ошибка.
2. Python 3.10+ с PyGObject, GTK 3 и GStreamer (Linux — `/usr/bin/python3`; macOS — `python3` и `python3.N` из
   `brew --prefix`, под один из них собран pygobject3; затем `python3` из PATH). Его путь пишется в `.python` в корне
   клона; его читает `bin/tts-player`. Не нашёлся — ошибка.
3. `tts/.env` из `tts/.env.example`, если его нет. Папка голосов создаётся: `TTS_VOICES_DIR` из `tts/.env`, без ключа —
   `${XDG_DATA_HOME:-~/.local/share}/tts/voices`, как в `volumes` `tts/compose.yaml`.
4. Образ и сервис `tts-service` (`tts/`, [TTS сервис](../modules/tts-service.md)): на Linux — сервис systemd, см. выше;
   на macOS systemd нет — образ из текущего кода (`tts/systemd/tts-service-service build`), затем
   `docker compose -f compose.yaml -f compose.macos.yaml up -d` в `tts/`: `compose.macos.yaml` даёт контейнеру
   `restart: unless-stopped`, его поднимает Docker Desktop; `up -d` пересоздаёт контейнер на новом образе. Ссылки
   `tts-service-service` на macOS нет.
5. Голос. В папке есть голос (подпапка с `tts.json` и `voice.bin`; с `supertonic-3` в имени — первой) — он, без
   скачивания. Иначе скрипт просит у TTS сервиса (`TTS_SERVICE_HOST`, `TTS_SERVICE_PORT` из `tts/.env`, без ключа —
   `127.0.0.1`, `8738`) `GET /voices/catalog` (curl повторяет запрос до 30 с, пока поднимается контейнер), берёт первый
   id, в котором есть `supertonic-3`, и скачивает его `POST /voices/<id>` (~130 МБ; curl ждёт до 660 с — дольше 600 с
   сервис сам не качает). Сервис не ответил, в каталоге нет `supertonic-3` или скачивание не удалось — установка идёт
   дальше со строкой «ВНИМАНИЕ: голос не скачан (<причина>)…»: голос скачивается в один щелчок в плеере — настройки,
   «Голоса в каталоге», «Скачать» ([окно](../modules/window-and-view.md)). Голос, который есть или скачан, — id его
   папки (у скачанного — id каталога, например `sherpa-onnx-supertonic-3-tts-int8-2026-05-11`) — вписывается в `voice`
   [настроек плеера](../modules/settings-and-runtime.md) (`PlayerSettings.import_voice`) вместе с говорящим и скоростью
   активной [персоны claude-tts](../integrations/claude-code-tts.md) (`~/.claude-tts/config.json`, если есть; голос
   персоны не берётся), только если `voice` там ещё нет: выбор пользователя остаётся. Плеер ещё не запускался, поэтому
   его собственный перенос персоны голос в файле уже застал бы. Строка «голос плеера: <голос>, говорящий …, скорость …».
6. Ссылка `~/.local/bin/tts-player` на `bin/tts-player`. Ссылка `~/.local/bin/tts-player-hook`, ведущая в этот клон,
   убирается: скрипта прежнего хука в клоне нет.
7. Хуки прежнего плеера: `tts_player.claude_settings --remove` убирает из `~/.claude/settings.json` хуки
   `tts-player-hook`; чужие хуки и хуки `claude-code-hook` остаются. Демон прежней установки claude-tts: если
   `claude-tts` есть в PATH и процесс из `~/.claude-tts/daemon.pid` жив — `claude-tts daemon stop` и одна строка
   (остановлен или не остановился); файлы `~/.claude-tts` не трогаются.
8. Запущенный плеер (держит блокировку экземпляра в каталоге сеанса: `$XDG_RUNTIME_DIR`, на macOS `$TMPDIR`)
   останавливается и стартует снова как `tts-player --tray` в своей сессии (`setsid`, на macOS — `nohup`) с журналом в
   `player.log`; не запущен — скрипт называет команду запуска.

claude-tts и форк роль не ставит и не зовёт; демон только останавливает (шаг 7).

## Повторный запуск

Повторный запуск — обновление: образы собираются заново и сервисы перезапускаются, хуки не дублируются, готовые `.env`
не трогаются, скачанный голос не скачивается снова. Сбой шага — сообщение и выход с кодом 1; сделанные шаги остаются,
повторный запуск их пропускает.

## Тесты

`tests/test_install_server.py` и `tests/test_install_client.py` запускают скрипты подпроцессом из копии клона во
временном HOME (общее — `tests/install_scripts.py`: копия файлов `git ls-files` рабочего дерева, заглушки команд на PATH
пишут вызовы в `calls.log`, окружение — только HOME, PATH и `STUB_CALLS`, без `XDG_RUNTIME_DIR` запущенный плеер не
виден). Заглушки: `docker`, `systemctl` (`STUB_UNIT_MISSING=1` — юнит не установлен), у клиента ещё `dpkg` (пакета нет),
`apt-cache`, `apt-get`, `sudo` (исполняет команду), `curl` (каталог с `supertonic` и `supertonic-3`; `STUB_CURL_FAIL=1`
— сервис не отвечает), `uv`, `claude-tts`, `claude-tts-install` (их вызовов быть не должно, кроме
`claude-tts daemon stop` при живом pid в `~/.claude-tts/daemon.pid`); macOS — `uname` отвечает `Darwin`, `brew` (формулы
нет, `--prefix` без python3). Python с PyGObject ищется настоящий.
