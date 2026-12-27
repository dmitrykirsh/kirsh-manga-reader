"""Импорт выбранной пользователем книги Com-X без изменения исходника."""

import os
import tempfile
import zipfile
import zlib
from pathlib import Path

from app.cache import COVER_CACHE
from app.image_utils import load_image_bounded
from app.models import MangaItem


_CHUNK = 1024 * 1024
_MAX_ENTRIES = 20_000
_MAX_ENTRY_SIZE = 64 * _CHUNK
_MAX_TOTAL_SIZE = 4096 * _CHUNK


def _check_stop(should_stop):
    if should_stop():
        raise InterruptedError("Импорт отменён.")


def _check_cbz(path, should_stop):
    """Сначала лимиты по каталогу ZIP, затем потоковая проверка CRC без распаковки на диск."""
    try:
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if len(entries) > _MAX_ENTRIES or sum(e.file_size for e in entries) > _MAX_TOTAL_SIZE:
                raise ValueError("Слишком большой объём содержимого CBZ.")
            for entry in entries:
                if (entry.file_size > _MAX_ENTRY_SIZE
                        or entry.file_size > max(_CHUNK, 500 * entry.compress_size)):
                    raise ValueError("Файл в CBZ превышает безопасный размер или степень сжатия.")
                if entry.flag_bits & 1:
                    raise ValueError("CBZ защищён паролем.")
                if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise ValueError("Неподдерживаемый метод сжатия CBZ.")
            for entry in entries:
                _check_stop(should_stop)
                with archive.open(entry) as stream:
                    while stream.read(_CHUNK):
                        _check_stop(should_stop)
    except (zipfile.BadZipFile, EOFError, zlib.error) as error:
        raise ValueError("Не удалось прочитать CBZ. Проверьте, завершилось ли скачивание.") from error


def _validate(path, should_stop):
    if path.suffix.lower() == ".cbz":
        _check_cbz(path, should_stop)
    _check_stop(should_stop)
    # Не принимаем за обложку старую страницу из кэша одноимённого файла.
    # Путь временной копии тоже не должен попасть в настройки библиотеки.
    key = str(path)
    MangaItem.GLOBAL_CACHE.pop(key, None)
    COVER_CACHE.pop(key, None)
    manga = MangaItem(key)
    try:
        if not manga.pages:
            raise ValueError("Книга повреждена, защищена или не содержит страниц.")
        _check_stop(should_stop)
        cover = manga.get_page_data(0)
        if not cover or load_image_bounded(cover).isNull():
            raise ValueError("Не удалось открыть первую страницу книги.")
    finally:
        manga.close_archive()
        MangaItem.GLOBAL_CACHE.pop(key, None)
        COVER_CACHE.pop(key, None)
    _check_stop(should_stop)


def import_download(path: str, root: str, should_stop=lambda: False) -> str:
    """Возвращает абсолютный путь к проверенной книге в библиотеке."""
    _check_stop(should_stop)
    source, library = Path(path).resolve(), Path(root).resolve()
    if not root or not library.is_dir():
        raise ValueError("Выберите существующую папку библиотеки.")
    if not source.is_file() or source.suffix.lower() not in (".cbz", ".pdf"):
        raise ValueError("Выберите скачанный файл CBZ или PDF.")
    if source.is_relative_to(library):
        _validate(source, should_stop)
        return str(source)

    with tempfile.TemporaryDirectory(dir=library, prefix=".kirsh-import-") as work:
        staged = Path(work) / ("book" + source.suffix)
        with source.open("rb") as src, staged.open("xb") as dst:
            while chunk := src.read(_CHUNK):
                _check_stop(should_stop)
                dst.write(chunk)
        _validate(staged, should_stop)
        # Публикуем целиком. Даже если другой импорт успел создать файл
        # с тем же именем, операция не заменит его.
        index = 1
        while True:
            _check_stop(should_stop)
            name = source.name if index == 1 else f"{source.stem} ({index}){source.suffix}"
            target = library / name
            index += 1
            if os.path.lexists(target):
                continue
            try:
                if os.name == "nt":
                    staged.rename(target)
                else:
                    os.link(staged, target)
            except FileExistsError:
                continue
            return str(target)
