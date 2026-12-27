import os
import re
import shutil
import logging
import math
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path
from threading import Event

import requests
from PyQt6.QtCore import QBuffer, QIODevice, QThread, pyqtSignal
from PyQt6.QtGui import QImageReader

IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp'}


class DownloadCancelled(Exception):
    pass


class BaseDownloadThread(QThread):
    """Общий предок для загрузчиков манги с разных сайтов.

    Даёт единый набор сигналов для прогресс-диалога в MainWindow,
    общую упаковку скачанных глав в CBZ и выбор глав (chapter_filter).
    Сама логика получения списка глав и скачивания страниц у каждого
    сайта своя и переопределяется в _run_download() подкласса.
    """

    progress = pyqtSignal(int, int, str)
    status = pyqtSignal(str)
    downloaded = pyqtSignal(str, str)
    error = pyqtSignal(str)
    need_auth = pyqtSignal()
    # Некритичное предупреждение при частичном успехе (часть глав не скачалась,
    # но остальное скачано и downloaded всё равно будет отправлен).
    warning = pyqtSignal(str)

    def __init__(self, url, dest_root, output_format="Папки с картинками", chapter_filter=None):
        super().__init__()
        self.url = url
        self.dest_root = dest_root
        self.output_format = output_format
        self.output_name_resolver = None
        # None — все главы; {"start": a, "end": b} — по номерам глав (одна глава: a == b,
        # любая граница может быть None); {"keys": [...]} — главы, отмеченные в списке
        # (ключи из list_chapters() того же загрузчика).
        self.chapter_filter = chapter_filter or None
        self.session = requests.Session()
        self.edge_only = False
        self._cancel_requested = False
        self._cancel_event = Event()
        self._auth_done = Event()

    def request_cancel(self):
        """Кооперативная отмена — сама загрузка/авторизация должна
        периодически проверять self._cancel_requested и аккуратно
        остановиться (закрыть браузер, выйти из цикла ожидания)."""
        self._cancel_requested = True
        self._cancel_event.set()

    def check_cancelled(self):
        if self._cancel_requested:
            raise DownloadCancelled()

    def wait_before_retry(self, seconds):
        if self._cancel_event.wait(seconds):
            raise DownloadCancelled()

    def auth_via_browser(self):
        try:
            if not self._cancel_requested:
                return self._auth_via_browser()
            return False
        finally:
            self._auth_done.set()

    def _wait_for_auth(self):
        """Закрытие браузера также завершает ожидание в потоке загрузки."""
        self.check_cancelled()
        self._auth_done.clear()
        self.need_auth.emit()
        for _ in range(360):
            self.check_cancelled()
            if self._auth_done.wait(0.5):
                self.check_cancelled()
                return self._cookies_loaded
        self.request_cancel()
        self.error.emit("Время ожидания авторизации истекло. Попробуйте снова.")
        raise DownloadCancelled()

    def run(self):
        try:
            self.check_cancelled()
            self._run_download()
        except DownloadCancelled:
            self.status.emit("Скачивание отменено")
        except Exception as e:
            if self._cancel_requested:
                self.status.emit("Скачивание отменено")
            else:
                logging.exception("Ошибка загрузки")
                self.error.emit(str(e))

    # -- выбор глав

    def list_chapters(self):
        """Список глав для окна выбора: [{"key", "label", "number"}] от первой главы к последней.
        Вызывается в фоновом потоке до запуска скачивания; сигналы тут не эмитим."""
        raise NotImplementedError

    @staticmethod
    def chapter_number(value):
        """Номер главы числом ("7.5", "7,5", 12) или None, если номера нет."""
        try:
            n = float(str(value).strip().replace(',', '.'))
            return n if math.isfinite(n) else None
        except (TypeError, ValueError):
            return None

    def filter_chapters(self, chapters, number, key=None):
        """Оставляет главы, выбранные в chapter_filter. number(ch) — номер главы,
        key(ch) — ключ из list_chapters(). Без фильтра возвращает все главы."""
        f = self.chapter_filter
        if not f:
            return list(chapters)
        keys = f.get("keys")
        if keys is not None:
            wanted = {str(k) for k in keys}
            return [ch for ch in chapters if key is not None and str(key(ch)) in wanted]
        start, end = f.get("start"), f.get("end")
        result = []
        for ch in chapters:
            n = self.chapter_number(number(ch))
            if n is None:
                continue  # главу без номера в диапазон не отнести
            if start is not None and n < start:
                continue
            if end is not None and n > end:
                continue
            result.append(ch)
        return result

    def describe_filter(self):
        """Человекочитаемое описание выбора для сообщений об ошибках."""
        f = self.chapter_filter or {}
        if f.get("keys") is not None:
            return "отмеченные главы"
        start, end = f.get("start"), f.get("end")
        fmt = lambda n: f"{n:g}"
        if start is not None and start == end:
            return f"глава {fmt(start)}"
        if start is not None and end is not None:
            return f"главы {fmt(start)}–{fmt(end)}"
        if start is not None:
            return f"главы с {fmt(start)}"
        if end is not None:
            return f"главы до {fmt(end)}"
        return "все главы"

    @staticmethod
    def safe_name(value):
        """Одно имя файла/папки, даже если на сайте указаны путь или имя устройства Windows."""
        name = re.sub(r'[\\/*?:"<>|\x00-\x1f]', '_', str(value)).strip(' .')
        if not name:
            raise ValueError("Пустое название манги, тома или главы.")
        if re.match(r'^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]) *(?:\.|$)', name, re.I):
            name = '_' + name
        return name

    def output_path(self, name):
        root = Path(self.dest_root)
        name = self.safe_name(name)
        if self.output_name_resolver:
            name = self.safe_name(self.output_name_resolver(root, name))
        path = root / name
        if path.resolve().parent != root.resolve():
            raise ValueError("Папка манги выходит за пределы папки загрузки.")
        return path

    @staticmethod
    def valid_image(content):
        """Проверка заголовка без декодирования всего скана. Сервер может вернуть HTML с HTTP 200."""
        if not content:
            return False
        buf = QBuffer()
        buf.setData(content)
        buf.open(QIODevice.OpenModeFlag.ReadOnly)
        reader = QImageReader(buf)
        return reader.canRead() and not reader.size().isEmpty()

    @contextmanager
    def download_workspace(self):
        """Временные файлы текущего запуска отделены от уже скачанных глав."""
        Path(self.dest_root).mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.dest_root, prefix=".kirsh-") as tmp:
            yield Path(tmp)

    def publish_chapter(self, manga_path, folder, saved, total):
        """В библиотеку и в очередь CBZ попадают только полностью скачанные главы."""
        self.check_cancelled()
        if not saved or saved != total:
            return False
        if self.output_format != "CBZ (архив)":
            target = manga_path / folder.parent.name / folder.name
            if target.resolve() != manga_path.resolve() / folder.parent.name / folder.name:
                raise ValueError("Папка главы выходит за пределы папки манги.")
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                folder.rename(target)
            else:
                self._replace_pages(folder, target)
        return True

    @staticmethod
    def _replace_pages(folder, target):
        """Заменяет страницы по номеру, в том числе при смене расширения у источника."""
        pages = list(folder.iterdir())
        stems = {p.stem for p in pages}
        # Резервную копию держим вне временной папки загрузки до конца переноса.
        backup = Path(tempfile.mkdtemp(dir=target.parent, prefix=".kirsh-old-"))
        published = []
        try:
            for old in target.iterdir():
                if old.stem in stems and old.suffix.lower() in IMAGE_EXTENSIONS and old.is_file():
                    old.rename(backup / old.name)
            for page in pages:
                page.rename(target / page.name)
                published.append(target / page.name)
        except OSError:
            for page in published:
                page.rename(folder / page.name)
            for old in backup.iterdir():
                old.rename(target / old.name)
            backup.rmdir()
            raise
        shutil.rmtree(backup, ignore_errors=True)

    # -- упаковка

    @staticmethod
    def natural_sort_key(path):
        nums = re.findall(r'\d+', path.stem)
        return int(nums[0]) if nums else 0

    def pack_chapters_to_cbz(self, cbz_path, chapter_folders, arcname_prefix_fn,
                             keep_existing=True, remove_sources=True):
        """Упаковывает картинки из каждой папки главы (отсортированные по номеру)
        в cbz_path, под именем arcname_prefix_fn(chapter_folder) + порядковый номер.
        При remove_sources после успешной упаковки удаляются только добавленные картинки.

        Даже при выборе «Все» часть глав может быть недоступна на сайте, поэтому
        по умолчанию заменяем в томе только главы, скачанные сейчас."""
        chapters = {}
        for folder in chapter_folders:
            if folder.is_dir():
                images = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS]
                if images:
                    chapters[arcname_prefix_fn(folder)] = sorted(images, key=self.natural_sort_key)
        if not chapters:
            return None

        cbz_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=cbz_path.parent, suffix=".tmp", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            with zipfile.ZipFile(tmp_path, 'w', zipfile.ZIP_DEFLATED) as zf:
                if keep_existing and cbz_path.exists():
                    with zipfile.ZipFile(cbz_path) as old:
                        for info in old.infolist():
                            self.check_cancelled()
                            if (info.filename.rpartition('/')[0] in chapters
                                    and Path(info.filename).suffix.lower() in IMAGE_EXTENSIONS):
                                continue
                            with old.open(info) as src, zf.open(info, 'w') as dst:
                                shutil.copyfileobj(src, dst)
                for prefix, images in chapters.items():
                    for i, img in enumerate(images, 1):
                        self.check_cancelled()
                        zf.write(img, f"{prefix}/{i:03d}{img.suffix}")
            self.check_cancelled()
            os.replace(tmp_path, cbz_path)
        finally:
            tmp_path.unlink(missing_ok=True)
        if remove_sources:
            for images in chapters.values():
                for img in images:
                    img.unlink(missing_ok=True)
                try:
                    images[0].parent.rmdir()
                except OSError:
                    pass
        return cbz_path
