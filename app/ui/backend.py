"""Корневой объект QML-приложения: конфиг, навигация, библиотека, действия над файлами."""

import os
import json
import shutil
import logging
import subprocess
import tempfile
import datetime
import urllib.request
import webbrowser
from pathlib import Path

import requests
from natsort import natsorted
from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot, pyqtProperty, QTimer
from PyQt6.QtWidgets import QFileDialog

import mangadex_client
from app import info_data, reading_state, theme
from app.cache import BoundedCache, COVER_CACHE
from app.constants import (CONFIG_PATH, VALID_EXTENSIONS, ARCHIVE_EXTENSIONS, APP_VERSION,
                           GITHUB_REPO, is_newer_version)
from app.models import MangaItem, get_custom_cover_path
from app.ui import library, volumes
from app.ui.downloads import DownloadController
from app.ui.info import InfoController
from app.ui.library import LibraryModel
from app.ui.reader import ReaderController
from app.ui.tasks import run_async

TAB_TITLES = ["Библиотека", "Продолжить чтение", "Завершено", "В планах"]
TAB_MODES = [None, "reading", "done", "planned"]


class Backend(QObject):
    themeChanged = pyqtSignal()
    pageChanged = pyqtSignal()
    tabChanged = pyqtSignal()
    dirChanged = pyqtSignal()
    libraryChanged = pyqtSignal()
    libraryOptionsChanged = pyqtSignal()
    cardWidthChanged = pyqtSignal()
    rootChanged = pyqtSignal()
    updateChanged = pyqtSignal()
    toastRequested = pyqtSignal(str, str)
    keyboardNavChanged = pyqtSignal()
    switchingChanged = pyqtSignal()
    mangadexEnabledChanged = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.config = {
            "root_dir": "", "progress": {}, "theme": theme.DEFAULT_PRESET,
            "archive_cache": {}, "card_width": 220, "show_navigation_hint": True,
            "metadata": {}, "webtoon_mode": {}, "mangadex_enabled": True,
            "bookmarks": {}, "rtl_mode": {},
        }
        self._load_config()
        self.config["theme"] = theme.normalize_name(self.config.get("theme"))
        MangaItem.GLOBAL_CACHE = BoundedCache(300, self.config.get("archive_cache", {}))
        stats = self.config.get("archive_stats", {})
        if isinstance(stats, dict):
            for path, pages in list(MangaItem.GLOBAL_CACHE.items()):
                entry = stats.get(path)
                if isinstance(pages, list) and isinstance(entry, dict):
                    MangaItem.GLOBAL_CACHE[path] = dict(entry, pages=pages)

        self._page = "library"
        self._tab = 0
        self._dir = self.config.get("root_dir", "")
        self._loading = False
        self._scan_gen = 0
        self._search = ""
        self._cover_ver = {}
        self._volumes_cache = {}
        self._origin = "library"
        self._empty_kind = ""
        self._update = {"available": False, "version": "", "url": ""}
        self._keyboard_nav = False
        self._switching = False

        self._model = LibraryModel(self)
        self._reader = ReaderController(self)
        self._info = InfoController(self)
        self._downloads = DownloadController(self)
        self._downloads.finishedOk.connect(self._on_download_finished)
        self._downloads.failed.connect(lambda m: self.toast("error", f"Не удалось скачать: {m}"))
        self._downloads.warned.connect(lambda m: self.toast("warn", m))
        self._reader.requestInfo.connect(self._reader_to_info)
        self._reader.requestClose.connect(self.closeReader)

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(500)
        self._save_timer.timeout.connect(self.save_config)

    # ---------------------------------------------------------------- конфиг
    def _load_config(self):
        primary = Path(CONFIG_PATH)
        backup = primary.with_suffix(primary.suffix + ".bak")
        self._config_bytes = None
        self._config_read_failed = False
        self._config_from_backup = False
        for path in (primary, backup):
            try:
                content = path.read_bytes()
                data = json.loads(content.decode("utf-8-sig"))
                mappings = (*reading_state.SECTIONS, "archive_cache")
                if (not isinstance(data, dict) or not isinstance(data.get("root_dir", ""), str)
                        or any(not isinstance(data.get(key, {}), dict) for key in mappings)):
                    raise ValueError("Неверная структура настроек")
            except FileNotFoundError:
                continue
            except (OSError, ValueError, RecursionError) as exc:
                logging.error("Не удалось прочитать %s: %s", path.name, exc)
                self._config_read_failed = True
                continue
            self.config.update(data)
            self._config_bytes = content
            self._config_read_failed = False
            self._config_from_backup = path == backup
            if self._config_from_backup:
                logging.warning("Настройки восстановлены из %s", backup.name)
            return
        if self._config_read_failed:
            logging.error("Автосохранение отключено, чтобы не перезаписать нечитаемые настройки.")

    def save_config(self):
        if self._config_read_failed:
            return

        def atomic_write(path, content):
            tmp = tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False)
            try:
                with tmp:
                    tmp.write(content)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)

        try:
            # Фоновые задачи добавляют и перемещают записи в OrderedDict.
            # При конфликте сохраняем прогресс с предыдущим снимком кэша.
            try:
                cache = dict(MangaItem.GLOBAL_CACHE)
                # Версия 3.6 читает список страниц архива напрямую. Храним
                # сигнатуры отдельно, чтобы можно было вернуться к прежнему EXE.
                stats = {}
                for path, entry in cache.items():
                    if isinstance(entry, dict) and entry.get("type") in ("zip", "rar"):
                        stats[path] = {"signature": entry["signature"], "type": entry["type"]}
                        cache[path] = entry["pages"]
            except (RuntimeError, KeyError):
                cache = self.config.get("archive_cache", {})
                stats = self.config.get("archive_stats", {})
            snapshot = dict(self.config, archive_cache=cache, archive_stats=stats)
            content = json.dumps(snapshot, ensure_ascii=False, indent=4).encode("utf-8")
            primary = Path(CONFIG_PATH)
            backup = primary.with_suffix(primary.suffix + ".bak")
            if not self._config_from_backup:
                if content == self._config_bytes and primary.is_file() and backup.is_file():
                    return
                # Копируем только ранее успешно прочитанные или записанные данные.
                atomic_write(backup, self._config_bytes or content)
            atomic_write(primary, content)
            self._config_bytes = content
            self._config_from_backup = False
            self.config["archive_cache"] = cache
            self.config["archive_stats"] = stats
        except Exception as e:
            logging.error(f"Не удалось сохранить конфиг: {e}")

    def report_progress(self, path, page, total):
        self.config["progress"][path] = {
            "page": page, "total": total, "updated_at": datetime.datetime.now().timestamp(),
        }
        self._save_timer.start()

    def get_webtoon_pref(self, path):
        return self.config.get("webtoon_mode", {}).get(path, False)

    def set_webtoon_pref(self, path, enabled):
        prefs = self.config.setdefault("webtoon_mode", {})
        if enabled:
            prefs[path] = True
        else:
            prefs.pop(path, None)
        self.save_config()

    def set_item_status(self, path, status):
        meta = self.config.setdefault("metadata", {})
        if status == "none":
            if path in meta:
                meta[path].pop("status", None)
                if not meta[path]:
                    meta.pop(path)
        else:
            meta.setdefault(path, {})["status"] = status
        self.save_config()

    def set_item_rating(self, path, rating):
        meta = self.config.setdefault("metadata", {})
        if rating in (None, "none", 0):
            if path in meta:
                meta[path].pop("rating", None)
                if not meta[path]:
                    meta.pop(path)
        else:
            meta.setdefault(path, {})["rating"] = int(rating)
        self.save_config()

    def cover_version(self, path):
        return self._cover_ver.get(path, 0)

    def toast(self, kind, text):
        self.toastRequested.emit(kind, text)

    # ------------------------------------------------------------ свойства QML
    @pyqtProperty(QObject, constant=True)
    def library(self):
        return self._model

    @pyqtProperty(QObject, constant=True)
    def info(self):
        return self._info

    @pyqtProperty(QObject, constant=True)
    def reader(self):
        return self._reader

    @pyqtProperty(QObject, constant=True)
    def downloads(self):
        return self._downloads

    @pyqtProperty(str, constant=True)
    def appVersion(self):
        return APP_VERSION

    @pyqtProperty(bool, constant=True)
    def motionEnabled(self):
        return theme.motion_enabled()

    @pyqtProperty(str, notify=themeChanged)
    def themeName(self):
        return self.config["theme"]

    @pyqtProperty("QVariantMap", notify=themeChanged)
    def palette(self):
        return theme.get_preset(self.config["theme"])

    @pyqtProperty("QVariantList", constant=True)
    def themes(self):
        out = []
        for n in theme.PRESET_ORDER:
            p = theme.get_preset(n)
            out.append({"name": n, "accent": p["accent"], "accentHi": p["accent_hi"], "bg": p["bg"],
                        "panel": p["panel"], "elevated": p["elevated"], "card": p["card"]})
        return out

    @pyqtProperty(bool, notify=keyboardNavChanged)
    def keyboardNav(self):
        return self._keyboard_nav

    def set_keyboard_nav(self, value):
        if value != self._keyboard_nav:
            self._keyboard_nav = value
            self.keyboardNavChanged.emit()

    @pyqtProperty(bool, notify=switchingChanged)
    def themeSwitching(self):
        return self._switching

    @pyqtProperty(bool, notify=mangadexEnabledChanged)
    def mangadexEnabled(self):
        return bool(self.config.get("mangadex_enabled", True))

    @pyqtSlot(bool)
    def setMangadexEnabled(self, value):
        value = bool(value)
        if value == self.config.get("mangadex_enabled", True):
            return
        self.config["mangadex_enabled"] = value
        self.save_config()
        self.mangadexEnabledChanged.emit()

    @pyqtProperty(str, notify=pageChanged)
    def page(self):
        return self._page

    @pyqtProperty(int, notify=tabChanged)
    def tab(self):
        return self._tab

    @pyqtProperty(str, notify=dirChanged)
    def title(self):
        if self._tab == 0 and self._dir and self._dir != self.config.get("root_dir"):
            return os.path.basename(self._dir.rstrip("\\/")) or TAB_TITLES[0]
        return TAB_TITLES[self._tab]

    @pyqtProperty(bool, notify=dirChanged)
    def canGoUp(self):
        return self._tab == 0 and bool(self._dir) and self._dir != self.config.get("root_dir")

    @pyqtProperty(bool, notify=libraryChanged)
    def loading(self):
        return self._loading

    @pyqtProperty(str, notify=libraryChanged)
    def emptyKind(self):
        return self._empty_kind

    @pyqtProperty(str, notify=libraryOptionsChanged)
    def librarySort(self):
        key = self.config.get("library_sort", "name")
        return key if key in library.SORTS else "name"

    @pyqtProperty(str, notify=libraryOptionsChanged)
    def libraryStatus(self):
        return self._model.status_filter

    @pyqtProperty(int, notify=libraryOptionsChanged)
    def libraryRating(self):
        return self._model.rating_filter

    @pyqtProperty(int, notify=libraryChanged)
    def libraryTotal(self):
        return self._model.total_count()

    @pyqtProperty(int, notify=cardWidthChanged)
    def cardWidth(self):
        return int(self.config.get("card_width", 220))

    @pyqtProperty(str, notify=rootChanged)
    def rootDir(self):
        return self.config.get("root_dir", "")

    @pyqtProperty("QVariantMap", notify=updateChanged)
    def update(self):
        return self._update

    # ------------------------------------------------------------ тема/размер
    @pyqtSlot(str)
    def setTheme(self, name):
        name = theme.normalize_name(name)
        if name == self.config["theme"]:
            return
        # Смена темы — без анимаций цвета, иначе все поверхности «плывут» разом.
        self._switching = True
        self.switchingChanged.emit()
        self.config["theme"] = name
        self.save_config()
        self.themeChanged.emit()
        QTimer.singleShot(120, self._end_switching)

    def _end_switching(self):
        self._switching = False
        self.switchingChanged.emit()

    @pyqtSlot(int)
    def setCardWidth(self, value):
        self.config["card_width"] = int(value)
        self._save_timer.start()
        self.cardWidthChanged.emit()

    # -------------------------------------------------------------- навигация
    def _set_page(self, page):
        if page != self._page:
            self._page = page
            self.pageChanged.emit()

    @pyqtSlot(int)
    def setTab(self, index):
        if index == self._tab and self._page == "library":
            return
        self._tab = index
        self._set_page("library")
        self.tabChanged.emit()
        self.dirChanged.emit()
        self.refresh_library()

    @pyqtSlot()
    def goUp(self):
        if self.canGoUp:
            self._dir = os.path.dirname(self._dir)
            self.dirChanged.emit()
            self.refresh_library()

    @pyqtSlot()
    def showLibrary(self):
        if self._reader.get("active"):
            self._reader.close_reader()
        self._set_page("library")
        self.refresh_library()

    @pyqtSlot(str)
    def setSearch(self, text):
        self._search = text or ""
        self._model.set_filter(self._search)
        self._update_empty()

    @pyqtSlot(str, str, int)
    def setLibraryOptions(self, sort_key, status, rating):
        if not self._model.set_options(sort_key, status, rating):
            return
        # Фильтры действуют на все вкладки до сброса или закрытия читалки.
        if sort_key != self.librarySort:
            self.config["library_sort"] = sort_key
            self._save_timer.start()
        self.libraryOptionsChanged.emit()
        self._update_empty()

    def refresh_library_soft(self):
        """Обновить карточки после смены статуса/оценки, не трогая страницу."""
        self.refresh_library()

    @pyqtSlot()
    def refresh_library(self):
        self._scan_gen += 1
        gen = self._scan_gen
        root = self.config.get("root_dir")
        self._loading = True
        self.libraryChanged.emit()
        if not root or not os.path.exists(root):
            self._model.set_entries([], self.librarySort)
            self._finish_scan(no_root=True)
            return
        if self._tab == 0 and (not self._dir or not os.path.exists(self._dir)):
            self._dir = root
            self.dirChanged.emit()
        snapshot = {"root_dir": root, "progress": dict(self.config.get("progress", {})),
                    "metadata": dict(self.config.get("metadata", {}))}
        ver = dict(self._cover_ver)
        mode = TAB_MODES[self._tab]
        target = self._dir

        def work():
            return library.scan_directory(snapshot, ver, target) if mode is None \
                else library.scan_flat(snapshot, ver, mode)

        def done(result, error):
            if gen != self._scan_gen:
                return
            if error is not None:
                self.toast("error", f"Не удалось прочитать библиотеку: {error}")
                result = []
            self._model.set_entries(result, self.librarySort)
            self._finish_scan()

        run_async(work, done)

    def _finish_scan(self, no_root=False):
        self._loading = False
        self._update_empty(no_root)

    def _update_empty(self, no_root=None):
        # Фильтры и поиск работают только со снимком уже открытой папки.
        if no_root is None:
            no_root = self._empty_kind == "noRoot" or not self.config.get("root_dir")
        if no_root:
            kind = "noRoot"
        elif self._model.total_count() == 0:
            kind = "emptyFolder" if self._tab == 0 else "emptyTab"
        elif self._model.shown_count() == 0:
            kind = "noResults"
        else:
            kind = ""
        self._empty_kind = kind
        self.libraryChanged.emit()

    # ---------------------------------------------------------- открытие манги
    @pyqtSlot(int)
    def openEntry(self, row):
        e = self._model.entry(row)
        if not e:
            return
        act, path = e["open"], e["path"]
        if act == "info":
            manga = MangaItem(path)
            if manga.pages:
                self.open_manga_info(manga)
        elif act == "series":
            self.open_series_info(path)
        elif act == "enter":
            self._dir = path
            self.dirChanged.emit()
            self.refresh_library()
        elif act == "continue":
            self._open_folder_continue(path)
        elif act == "completed":
            self._open_folder_completed(path)
        elif act == "planned":
            if volumes.is_series_folder(path):
                self.open_series_info(path)
            else:
                self._tab = 0
                self._dir = path
                self.tabChanged.emit()
                self.dirChanged.emit()
                self.refresh_library()
        elif act == "end":
            manga = MangaItem(path)
            if manga.pages:
                self.open_manga(manga, start_page=len(manga.pages) - 1)

    def _open_folder_continue(self, folder):
        norm = os.path.normcase(os.path.abspath(folder))
        progress = self.config["progress"]
        candidates = []
        for path, data in progress.items():
            current = os.path.normcase(os.path.abspath(path))
            if ((current == norm or current.startswith(norm + os.sep)) and isinstance(data, dict)
                    and 0 < data.get("page", 0) < data.get("total", 0) - 1 and os.path.exists(path)):
                candidates.append(path)
        target = max(candidates, key=lambda p: reading_state.read_time(progress[p]), default=None)
        if not target:
            for root, _, files in os.walk(folder):
                arch = [os.path.join(root, f) for f in files if f.lower().endswith(ARCHIVE_EXTENSIONS)]
                if arch:
                    target = natsorted(arch)[0]
                    break
        if target:
            manga = MangaItem(target)
            if manga.pages:
                self.open_manga(manga)

    def _open_folder_completed(self, folder):
        files = []
        for root, _, names in os.walk(folder):
            files.extend(os.path.join(root, f) for f in names if f.lower().endswith(ARCHIVE_EXTENSIONS))
        if files:
            manga = MangaItem(natsorted(files)[-1])
            if manga.pages:
                self.open_manga(manga, start_page=len(manga.pages) - 1)

    def _list_volumes(self, folder):
        if folder not in self._volumes_cache:
            self._volumes_cache[folder] = volumes.compute_local_volumes(folder)
        return self._volumes_cache[folder]

    def _series_dir_for(self, manga_path):
        """Папка серии (тома/главы) для файла манги — или None, если файл лежит
        прямо в корне библиотеки и сам по себе не часть серии."""
        parent_dir = os.path.dirname(manga_path)
        root = os.path.normpath(self.config.get("root_dir", ""))
        parent_name = os.path.basename(parent_dir)
        grand = os.path.dirname(parent_dir)
        if os.path.normpath(parent_dir) == root:
            return None
        if volumes.VOL_FOLDER_RE.match(parent_name) and os.path.normpath(grand) != os.path.normpath(parent_dir):
            return grand
        return parent_dir

    def open_manga_info(self, manga):
        series_dir = self._series_dir_for(manga.path)
        self._set_origin_page()
        if series_dir:
            self._info.show_for(manga, os.path.basename(series_dir), series_dir, self._list_volumes(series_dir))
        else:
            self._info.show_for(manga, manga.display_name, manga.path, [])
        self._set_page("info")

    def open_series_info(self, folder):
        vols = self._list_volumes(folder)
        first = None
        for entry in vols:
            if entry["chapters"] and not entry.get("internal"):
                cands = [c[1] for c in entry["chapters"]]
            else:
                cands = [entry["path"]]
            for p in cands:
                if p:
                    m = MangaItem(p)
                    if m.pages:
                        first = m
                        break
            if first:
                break
        if not first:
            self._dir = folder
            self.dirChanged.emit()
            self._tab = 0
            self.tabChanged.emit()
            self.refresh_library()
            return
        self._set_origin_page()
        self._info.show_for(first, os.path.basename(folder), folder, vols)
        self._set_page("info")

    def _set_origin_page(self):
        if self._page in ("library", "info"):
            self._origin = self._page

    def open_manga(self, manga, start_page=None, force_webtoon=None):
        if start_page is None:
            prog = self.config["progress"].get(manga.path, {})
            start_page = prog.get("page", 0) if isinstance(prog, dict) else 0
        if self._page in ("library", "info"):
            self._origin = self._page
        series_dir = self._series_dir_for(manga.path)
        series_volumes = self._list_volumes(series_dir) if series_dir else []
        self._reader.open_manga(manga, start_page, force_webtoon, series_volumes)
        self._set_page("reader")

    @pyqtSlot()
    def closeReader(self):
        """Назад из читалки — туда, откуда пришли (страница манги или библиотека)."""
        self._reader.close_reader()
        self.save_config()
        if self._origin == "info" and self._info.current_manga is not None:
            self._info.refresh_progress()
            self._set_page("info")
        else:
            self._set_page("library")
            self.refresh_library()

    def _reader_to_info(self):
        manga = self._reader.manga
        if manga:
            self._reader.close_reader()
            self.save_config()
            self.open_manga_info(manga)

    # ---------------------------------------------------- действия над файлами
    @pyqtSlot(str, str)
    def itemAction(self, action, path):
        if action == "reset":
            self._reset_progress(path)
        elif action == "mark_read":
            self._mark_read(path)
        elif action == "open_folder":
            self._open_in_explorer(path)
            return
        elif action == "remove_cover":
            self._remove_cover(path)
        elif action.startswith("status:"):
            self.set_item_status(path, action.split(":", 1)[1])
        elif action.startswith("rating:"):
            v = action.split(":", 1)[1]
            self.set_item_rating(path, None if v == "none" else int(v))
        self._after_change()

    def _after_change(self):
        if self._page == "info":
            self._info.refresh_progress()
        self.refresh_library()

    def _reset_progress(self, path):
        if os.path.isdir(path):
            norm = os.path.abspath(path) + os.sep
            for p in [p for p in self.config["progress"] if os.path.abspath(p).startswith(norm)]:
                self.config["progress"].pop(p, None)
        self.config["progress"].pop(path, None)
        self.save_config()

    def _mark_read(self, path):
        progress = self.config["progress"]
        if os.path.isdir(path):
            for root, dirs, files in os.walk(path):
                has_images = any(f.lower().endswith(VALID_EXTENSIONS) for f in files)
                has_arch = any(f.lower().endswith(ARCHIVE_EXTENSIONS) for f in files)
                valid_dirs = [d for d in dirs if not d.startswith('.')]
                if has_images and not has_arch and not valid_dirs:
                    targets = [root]
                else:
                    targets = [os.path.join(root, f) for f in files if f.lower().endswith(ARCHIVE_EXTENSIONS)]
                for p in targets:
                    m = MangaItem(p)
                    if m.pages:
                        progress[p] = {"page": len(m.pages) - 1, "total": len(m.pages)}
        else:
            m = MangaItem(path)
            if m.pages:
                progress[path] = {"page": len(m.pages) - 1, "total": len(m.pages)}
        self.save_config()

    def _open_in_explorer(self, path):
        path = os.path.abspath(path)
        if not os.path.exists(path):
            self.toast("error", f"Путь не найден: {path}")
            return
        if os.path.isdir(path):
            os.startfile(path)
        else:
            subprocess.Popen(f'explorer /select, "{path}"')

    @pyqtSlot(str, str)
    def renameItem(self, path, new_base):
        old_name = os.path.basename(path)
        ext = os.path.splitext(old_name)[1] if os.path.isfile(path) else ""
        base = new_base.strip()
        for ch in r'<>:"/\|?*':
            base = base.replace(ch, '_')
        if not base:
            return
        new_name = base + ext
        if new_name == old_name:
            return
        new_path = os.path.join(os.path.dirname(path), new_name)
        if os.path.exists(new_path):
            self.toast("error", f"Имя «{new_name}» уже занято. Выберите другое.")
            return
        try:
            os.rename(path, new_path)
        except Exception as e:
            self.toast("error", f"Не удалось переименовать: {e}")
            return
        self._volumes_cache.clear()
        reading_state.move_records(self.config, path, new_path)
        for store in (COVER_CACHE, MangaItem.GLOBAL_CACHE):
            if path in store:
                store[new_path] = store.pop(path)
        info_data.rename_cached_info(path, new_path)
        old_cover = get_custom_cover_path(path)
        if os.path.isfile(old_cover):
            try:
                os.replace(old_cover, get_custom_cover_path(new_path))
            except OSError as exc:
                self.toast("warn", f"Не удалось перенести обложку: {exc}")
        self.save_config()
        self.toast("success", f"Переименовано: {new_name}")
        if self._page == "info":
            self._set_page("library")
        self.refresh_library()

    @pyqtSlot(str)
    def deleteItem(self, path):
        try:
            if os.path.isdir(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
            self._volumes_cache.clear()
            reading_state.move_records(self.config, path)
            COVER_CACHE.pop(path, None)
            MangaItem.GLOBAL_CACHE.pop(path, None)
            cp = get_custom_cover_path(path)
            if cp and os.path.exists(cp):
                os.remove(cp)
            self.save_config()
        except Exception as e:
            self.toast("error", f"Не удалось удалить: {e}")
            return
        self.toast("success", "Удалено с устройства.")
        if self._page == "info":
            self._set_page("library")
        self.refresh_library()

    # ------------------------------------------------------------ обложки
    def _cover_changed(self, path):
        COVER_CACHE.pop(path, None)
        self._cover_ver[path] = self._cover_ver.get(path, 0) + 1
        self.refresh_library()

    @pyqtSlot(str)
    def coverFromFile(self, path):
        f, _ = QFileDialog.getOpenFileName(None, "Выберите изображение", "", "Изображения (*.png *.jpg *.jpeg *.webp *.bmp)")
        if not f:
            return
        try:
            shutil.copy(f, get_custom_cover_path(path))
            self._cover_changed(path)
            self.toast("success", "Обложка обновлена.")
        except Exception as e:
            self.toast("error", f"Не удалось скопировать файл: {e}")

    @pyqtSlot(str, str)
    def coverFromUrl(self, path, url):
        url = url.strip()
        if not url:
            return
        target = get_custom_cover_path(path)

        def work():
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=10) as r:
                data = r.read()
            with open(target, 'wb') as f:
                f.write(data)

        def done(_, error):
            if error:
                self.toast("error", f"Не удалось скачать обложку: {error}")
            else:
                self._cover_changed(path)
                self.toast("success", "Обложка обновлена.")

        run_async(work, done)

    @pyqtSlot(str)
    def coverFromMangadex(self, path):
        target = get_custom_cover_path(path)

        def work():
            cached = info_data.load_cached_info(path)
            url = cached.get("cover_url") if cached else None
            if not url:
                query = os.path.splitext(os.path.basename(path))[0]
                results = info_data.search_mangadex_best(query, limit=1)
                if results:
                    url = mangadex_client.get_cover_url(results[0]["id"], results[0].get("relationships"))
            if not url:
                return False
            resp = requests.get(url, timeout=15)
            resp.raise_for_status()
            with open(target, 'wb') as f:
                f.write(resp.content)
            return True

        def done(ok, error):
            if error:
                self.toast("error", f"Не удалось загрузить обложку: {error}")
            elif not ok:
                self.toast("warn", "На MangaDex не нашлась обложка для этой манги.")
            else:
                self._cover_changed(path)
                self.toast("success", "Обложка с MangaDex установлена.")

        self.toast("info", "Ищу обложку на MangaDex…")
        run_async(work, done)

    def _remove_cover(self, path):
        cp = get_custom_cover_path(path)
        if cp and os.path.exists(cp):
            try:
                os.remove(cp)
                self._cover_changed(path)
                self.toast("success", "Своя обложка удалена.")
            except Exception as e:
                self.toast("error", f"Не удалось удалить обложку: {e}")
        else:
            self.toast("info", "У этого элемента нет своей обложки.")

    # ------------------------------------------------------------- настройки
    @pyqtSlot()
    def pickRoot(self):
        folder = QFileDialog.getExistingDirectory(None, "Выберите корневую папку с мангой", self.config.get("root_dir", ""))
        if not folder:
            return
        self.config["root_dir"] = folder
        self._dir = folder
        self._volumes_cache.clear()
        self.save_config()
        self.rootChanged.emit()
        self.dirChanged.emit()
        self.refresh_library()

    @pyqtSlot()
    def rescan(self):
        COVER_CACHE.clear()
        MangaItem.GLOBAL_CACHE = BoundedCache(max_size=300)
        self._volumes_cache.clear()
        self.refresh_library()
        self.toast("success", "Библиотека пересканирована.")

    @pyqtSlot()
    def exportProgress(self):
        root = self.config.get("root_dir")
        if not root:
            self.toast("warn", "Сначала выберите папку с мангой.")
            return
        path, _ = QFileDialog.getSaveFileName(None, "Экспорт прогресса чтения", "kirsh_manga_progress.json", "JSON (*.json)")
        if not path:
            return
        try:
            payload = reading_state.export_state(self.config)
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            count = sum(len(payload[k]) for k in reading_state.SECTIONS)
            self.toast("success", f"Экспортировано записей: {count}.")
        except Exception as e:
            self.toast("error", f"Не удалось сохранить файл: {e}")

    @pyqtSlot(bool)
    def importProgress(self, replace):
        root = self.config.get("root_dir")
        if not root:
            self.toast("warn", "Сначала выберите папку с мангой.")
            return
        path, _ = QFileDialog.getOpenFileName(None, "Импорт прогресса чтения", "", "JSON (*.json)")
        if not path:
            return
        try:
            with open(path, 'r', encoding='utf-8-sig') as f:
                payload = json.load(f)
            added, skipped = reading_state.import_state(self.config, payload, replace)
        except Exception as e:
            self.toast("error", f"Не удалось прочитать файл: {e}")
            return
        if added:
            self.save_config()
            self._after_change()
        msg = f"Импортировано записей: {added}."
        if skipped:
            msg += f" Нет книги или неверные данные: {skipped}."
        self.toast("success" if added else ("warn" if skipped else "info"), msg)

    # ------------------------------------------------------------ обновления
    @pyqtSlot(bool)
    def checkUpdates(self, manual):
        if not manual and self.config.get("last_update_check") == datetime.date.today().isoformat():
            return

        def work():
            resp = requests.get(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest", timeout=6,
                                headers={"Accept": "application/vnd.github+json"})
            if resp.status_code == 200:
                data = resp.json()
                tag = (data.get("tag_name") or "").lstrip("vV")
                if tag and is_newer_version(tag, APP_VERSION):
                    return {"available": True, "version": tag,
                            "url": data.get("html_url") or f"https://github.com/{GITHUB_REPO}/releases/latest"}
                return {"available": False}
            if resp.status_code == 404:
                return {"available": False}
            raise RuntimeError(f"HTTP {resp.status_code}")

        def done(result, error):
            self.config["last_update_check"] = datetime.date.today().isoformat()
            self.save_config()
            if error:
                if manual:
                    self.toast("error", f"Не удалось проверить обновления ({error}). "
                                        "Возможно, исчерпан лимит запросов GitHub — повторите позже.")
                return
            self._update = {"available": result["available"], "version": result.get("version", ""), "url": result.get("url", "")}
            self.updateChanged.emit()
            if result["available"]:
                self.toast("info", f"Доступна версия {result['version']}. Откройте настройки, чтобы перейти к релизу.")
            elif manual:
                self.toast("success", f"У вас последняя версия ({APP_VERSION}).")

        run_async(work, done)

    @pyqtSlot()
    def openUpdate(self):
        if self._update.get("url"):
            webbrowser.open(self._update["url"])

    @pyqtSlot(str)
    def openUrl(self, url):
        if url.startswith(("http://", "https://")):
            webbrowser.open(url)

    # ------------------------------------------------------------- загрузки
    def _on_download_finished(self, title, folder):
        # При докачке том меняется на месте. Не показывать старый список страниц и обложку.
        prefix = os.path.normcase(os.path.abspath(folder))
        paths = {folder}
        for cache in (MangaItem.GLOBAL_CACHE, COVER_CACHE, self._volumes_cache):
            for path in list(cache):
                current = os.path.normcase(os.path.abspath(path))
                if current == prefix or current.startswith(prefix + os.sep):
                    cache.pop(path, None)
                    paths.add(path)
        for path in paths:
            self._cover_ver[path] = self.cover_version(path) + 1
        self.toast("success", f"Манга «{title}» скачана: {folder}")
        self.refresh_library()

    @pyqtSlot()
    def start(self):
        """Первичная загрузка библиотеки и проверка обновлений."""
        self.refresh_library()
        QTimer.singleShot(2500, lambda: self.checkUpdates(False))
