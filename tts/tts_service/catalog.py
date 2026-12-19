"""Каталог голосов: Supertonic из выпуска tts-models sherpa-onnx на GitHub."""

import http.client
import json
import shutil
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from tts_service.voices import Voice, VoiceError, Voices, is_voice_id, read_voice

# Выпуск sherpa-onnx, в котором лежат архивы голосов
RELEASE_PATH = "/repos/k2-fsa/sherpa-onnx/releases/tags/tts-models"
# Голос каталога — ассет с этим словом в имени и этим расширением; id голоса — имя без расширения
KEYWORD = "supertonic"
ARCHIVE_SUFFIX = ".tar.bz2"
USER_AGENT = "tts-service"
# Предел ожидания ответа GitHub (на соединение и на каждое чтение), с
TIMEOUT = 30
# Предел всего скачивания одного архива, с: на медленной раздаче (по байту за TIMEOUT) оно не держит голос вечно;
# архив до 130 МБ при 2 Мбит/с укладывается
DOWNLOAD_DEADLINE = 600
# Размер куска чтения при скачивании, байт
CHUNK = 1024 * 1024
# Адрес скачивания из ответа GitHub — только по этим схемам (не file: и не ftp:)
URL_SCHEMES = ("http", "https")


# Префикс временной папки в папке голосов: с точки — Voices её не видит; рядом с голосами — переименование в голос
# остаётся в одной файловой системе и не копирует файлы
TEMP_PREFIX = ".tmp-"


class CatalogError(Exception):
    """GitHub не дал каталог или архив, или архив не голос — причина одной строкой."""


class NotInCatalogError(Exception):
    """В каталоге нет голоса с таким id."""


@dataclass(frozen=True)
class Asset:
    id: str
    bytes: int
    url: str


class Catalog:
    """Голоса GitHub api_url, которые можно положить в папку голосов voices."""

    def __init__(self, api_url: str, voices: Voices) -> None:
        self._api_url = api_url
        self._voices = voices
        # установка и удаление одного голоса идут по очереди: второй POST ждёт первый и получает «уже есть»; медленная
        # раздача одного голоса не держит другие. Замки заводятся только на id из каталога и на подпапки-голоса
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def list(self) -> list[Asset]:
        """Голоса выпуска в порядке GitHub. Нет ответа или он не тот — CatalogError."""
        request = urllib.request.Request(
            self._api_url + RELEASE_PATH,
            headers={"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT},
        )
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                release = json.load(response)
            assets = (parse_asset(raw) for raw in release["assets"])
            return [asset for asset in assets if asset is not None]
        except urllib.error.HTTPError as error:
            error.close()
            raise CatalogError(f"GitHub: {error}") from error
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as error:
            raise CatalogError(f"GitHub: {error}") from error

    def installed(self, asset: Asset) -> bool:
        return self._voices.find(asset.id) is not None

    def install(self, voice_id: str) -> tuple[Voice, bool]:
        """(голос, скачан ли сейчас). Архив скачивается и распаковывается во временную папку рядом с голосами и
        переименовывается в голос целиком: при любом сбое папка голосов не меняется. Нет в каталоге —
        NotInCatalogError, сбой скачивания и битый архив — CatalogError."""
        voice = self._voices.find(voice_id)
        if voice is not None:
            return voice, False
        asset = next((asset for asset in self.list() if asset.id == voice_id), None)
        if asset is None:
            raise NotInCatalogError(voice_id)
        with self._lock_of(voice_id):
            voice = self._voices.find(voice_id)
            if voice is not None:
                return voice, False
            with tempfile.TemporaryDirectory(prefix=TEMP_PREFIX, dir=self._voices.folder) as work:
                archive = Path(work) / "archive"
                download(asset, archive)
                root = unpack(archive, Path(work) / "unpacked")
                try:
                    read_voice(root)
                except VoiceError as error:
                    raise CatalogError(f"архив {asset.id}: это не голос: {error}") from error
                try:
                    root.rename(self._voices.folder / voice_id)
                except OSError as error:
                    raise CatalogError(f"голос {voice_id} не положить в папку голосов: {error}") from error
            return self._voices.find(voice_id), True

    def remove(self, voice_id: str) -> bool:
        """Удалена ли папка голоса voice_id (нет такого голоса — False; подпапка, которая не голос, остаётся). Папка
        сначала переименовывается во временную: список голосов не увидит наполовину удалённый голос."""
        if self._voices.find(voice_id) is None:
            return False
        with self._lock_of(voice_id):
            if self._voices.find(voice_id) is None:
                return False
            with tempfile.TemporaryDirectory(prefix=TEMP_PREFIX, dir=self._voices.folder) as work:
                (self._voices.folder / voice_id).rename(Path(work) / voice_id)
            return True

    def clear_temp(self) -> None:
        """Убирает временные папки, оставшиеся от прерванных скачивания и удаления; вызывается при старте сервиса."""
        for path in self._voices.folder.glob(TEMP_PREFIX + "*"):
            shutil.rmtree(path)

    def _lock_of(self, voice_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(voice_id, threading.Lock())


def parse_asset(raw: dict) -> Asset | None:
    """Голос каталога из ассета выпуска; ассет, который не голос (имя без supertonic или расширения, id не имя
    подпапки, адрес не http и не https), — None."""
    name = raw["name"]
    voice_id = name.removesuffix(ARCHIVE_SUFFIX)
    if KEYWORD not in name or not name.endswith(ARCHIVE_SUFFIX) or not is_voice_id(voice_id):
        return None
    url = raw["browser_download_url"]
    if urlsplit(url).scheme not in URL_SCHEMES:
        return None
    return Asset(voice_id, raw["size"], url)


def download(asset: Asset, path: Path) -> None:
    """Архив asset — в файл path; размер должен совпасть с размером ассета, иначе скачивание оборвано."""
    try:
        deadline = time.monotonic() + DOWNLOAD_DEADLINE
        with urllib.request.urlopen(asset.url, timeout=TIMEOUT) as response, path.open("wb") as stream:
            while True:
                if time.monotonic() >= deadline:
                    raise CatalogError(f"скачать {asset.id}: дольше {DOWNLOAD_DEADLINE} с")
                chunk = response.read(CHUNK)
                if not chunk:
                    break
                stream.write(chunk)
    except urllib.error.HTTPError as error:
        error.close()
        raise CatalogError(f"скачать {asset.id}: {error}") from error
    except (OSError, http.client.HTTPException) as error:
        raise CatalogError(f"скачать {asset.id}: {error}") from error
    size = path.stat().st_size
    if size != asset.bytes:
        raise CatalogError(f"скачать {asset.id}: получено {size} байт из {asset.bytes}")


def unpack(archive: Path, target: Path) -> Path:
    """Архив tar.bz2 — в папку target; результат — единственная папка архива (папка голоса). Пути вне target, ссылки
    наружу и специальные файлы отвергает фильтр data."""
    target.mkdir()
    try:
        with tarfile.open(archive, "r:bz2") as stream:
            stream.extractall(target, filter="data")
    except (tarfile.TarError, OSError, EOFError) as error:
        raise CatalogError(f"архив не распаковать: {error}") from error
    entries = list(target.iterdir())
    if len(entries) != 1 or not entries[0].is_dir() or entries[0].is_symlink():
        raise CatalogError("архив: нужна одна папка голоса")
    return entries[0]
