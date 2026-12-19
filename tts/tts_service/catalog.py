"""Каталог голосов: Supertonic из выпуска tts-models sherpa-onnx на GitHub."""

import http.client
import json
import shutil
import tarfile
import tempfile
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from tts_service.voices import Voice, VoiceError, Voices, is_voice_id, read_voice

# Выпуск sherpa-onnx, в котором лежат архивы голосов
RELEASE_PATH = "/repos/k2-fsa/sherpa-onnx/releases/tags/tts-models"
# Голос каталога — ассет с этим словом в имени и этим расширением; id голоса — имя без расширения
KEYWORD = "supertonic"
ARCHIVE_SUFFIX = ".tar.bz2"
USER_AGENT = "tts-service"
# Предел ожидания ответа GitHub (на соединение и на каждое чтение), с
TIMEOUT = 30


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
        # установка и удаление идут по очереди: второй POST того же голоса ждёт первый и получает «уже есть»
        self._lock = threading.Lock()

    def list(self) -> list[Asset]:
        """Голоса выпуска в порядке GitHub. Нет ответа или он не тот — CatalogError."""
        request = urllib.request.Request(
            self._api_url + RELEASE_PATH,
            headers={"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT},
        )
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                release = json.load(response)
            return [Asset(name.removesuffix(ARCHIVE_SUFFIX), asset["size"], asset["browser_download_url"])
                    for asset in release["assets"]
                    if KEYWORD in (name := asset["name"]) and name.endswith(ARCHIVE_SUFFIX)
                    and is_voice_id(name.removesuffix(ARCHIVE_SUFFIX))]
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
        asset = next((asset for asset in self.list() if asset.id == voice_id), None)
        if asset is None:
            raise NotInCatalogError(voice_id)
        with self._lock:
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
        """Удалена ли папка голоса voice_id (нет такой — False). Папка сначала переименовывается во временную: список
        голосов не увидит наполовину удалённый голос."""
        with self._lock:
            if not self._voices.exists(voice_id):
                return False
            with tempfile.TemporaryDirectory(prefix=TEMP_PREFIX, dir=self._voices.folder) as work:
                (self._voices.folder / voice_id).rename(Path(work) / voice_id)
            return True


def download(asset: Asset, path: Path) -> None:
    """Архив asset — в файл path; размер должен совпасть с размером ассета, иначе скачивание оборвано."""
    try:
        with urllib.request.urlopen(asset.url, timeout=TIMEOUT) as response, path.open("wb") as stream:
            shutil.copyfileobj(response, stream)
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
