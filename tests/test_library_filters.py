"""Фильтры открытой библиотеки и их QML-меню на изолированной коллекции."""
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from PyQt6.QtCore import QObject, QPointF, Qt, QUrl
from PyQt6.QtQuick import QQuickView
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from app.models import MangaItem
from app.ui.backend import Backend
from app.ui.library import LibraryModel, scan_directory, scan_flat
from app.ui.volumes import find_last_progress
from app.ui.providers import IconProvider


def entry(name, status, rating, progress, recent, modified):
    return dict(name=name, path=name, kind="manga", open="info", status=status, statusLabel="",
                rating=rating, progress=progress, recent=recent, modified=modified, cover="")


def sample():
    return [
        entry("Ёж 10", "dropped", 5, 0.1, 0, 40),
        entry("Ёж 2", "dropped", 5, 0.3, 10, 10),
        entry("Ёж 1", "reading", 4, 0.7, 30, 20),
        entry("Ёж 3", "none", 0, 0.2, 20, 30),
    ]


def names(model):
    return [model.entry(i)["name"] for i in range(model.rowCount())]


class LibraryModelTests(unittest.TestCase):
    def test_orders_with_natural_tie_breaks(self):
        model = LibraryModel()
        model.set_entries(sample())
        for key, order in {
            "name": [1, 2, 3, 10], "name_desc": [10, 3, 2, 1],
            "rating": [2, 10, 1, 3], "progress": [1, 2, 3, 10],
            "recent": [1, 3, 2, 10], "modified": [10, 3, 1, 2],
        }.items():
            with self.subTest(key=key):
                model.set_options(key, "all", -1)
                self.assertEqual(names(model), [f"Ёж {n}" for n in order])

    def test_bad_options_preserve_view_and_row_identity(self):
        model = LibraryModel()
        model.set_entries(sample())
        model.set_options("modified", "dropped", 5)
        for args in [("invalid", "all", -1), ("name", "unknown", 2), ("rating", "all", 6)]:
            self.assertFalse(model.set_options(*args))
        self.assertEqual(names(model), ["Ёж 10", "Ёж 2"])
        self.assertEqual(model.entry(0)["path"], "Ёж 10")
        self.assertIsNone(model.entry(2))


class LibraryFilterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        os.environ.setdefault("QT_QUICK_BACKEND", "software")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "books"
        self.root.mkdir()
        for stub in (patch("app.ui.backend.CONFIG_PATH", str(self.root.parent / "test.json")),
                     patch.object(MangaItem, "GLOBAL_CACHE", {})):
            stub.start()
            self.addCleanup(stub.stop)
        self.backend = Backend()
        self.addCleanup(self.backend._save_timer.stop)
        self.backend.config["root_dir"] = str(self.root)
        self.backend.library.set_entries(sample())
        self.backend._update_empty()

    def test_search_combines_with_metadata_without_disk_access(self):
        b = self.backend
        with patch("os.path.exists", side_effect=AssertionError("disk")), \
                patch("os.path.getmtime", side_effect=AssertionError("mtime")), \
                patch("app.ui.library.MangaItem", side_effect=AssertionError("archive")):
            b.setSearch("  ЕЖ 1 ")
            b.setLibraryOptions("name", "dropped", 5)
            self.assertEqual(names(b.library), ["Ёж 10"])
            self.assertEqual(b.libraryTotal, 4)
            b.setLibraryOptions("rating", "none", 0)
            self.assertEqual(b.emptyKind, "noResults")
            b.setSearch("")
            self.assertEqual(names(b.library), ["Ёж 3"])
            self.assertEqual(b.emptyKind, "")

    def test_return_to_latest_unfinished_volume_not_first_or_highest_number(self):
        series = self.root / "GTO"
        series.mkdir()
        books = [series / f"{n}.cbz" for n in range(1, 4)]
        for path in books:
            with zipfile.ZipFile(path, "w") as z:
                for i in range(5):
                    z.writestr(f"{i}.jpg", b"page")
        items = [{"path": str(path)} for path in books]
        progress = self.backend.config["progress"]
        for path in books:
            progress[str(path)] = {"page": 2, "total": 5}
        self.assertEqual(find_last_progress(progress, items)[0], str(books[2]))
        self.backend.report_progress(str(books[1]), 3, 5)
        self.assertEqual(find_last_progress(progress, items)[0], str(books[1]))
        with patch.object(self.backend, "open_manga") as open_book:
            self.backend._open_folder_continue(str(series))
            self.assertEqual(open_book.call_args.args[0].path, str(books[1]))

    def test_short_unread_folder_does_not_count_as_completed(self):
        series = self.root / "Short"
        series.mkdir()
        book = series / "volume.cbz"
        with zipfile.ZipFile(book, "w") as z:
            z.writestr("1.jpg", b"page")
        self.assertEqual(scan_flat(self.backend.config, {}, "done"), [])
        self.backend.report_progress(str(book), 0, 1)
        self.assertEqual(len(scan_flat(self.backend.config, {}, "done")), 1)

    def test_newest_read_time_in_series_and_old_progress(self):
        series = self.root / "Series"
        series.mkdir()
        for path in (series / "1.cbz", series / "2.cbz", self.root / "Old.cbz"):
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("1.png", b"page")
            self.backend.config["progress"][str(path)] = {"page": 0, "total": 1}
        self.backend.report_progress(str(series / "1.cbz"), 0, 1)
        self.backend.config["progress"][str(series / "2.cbz")]["updated_at"] = 1
        os.utime(series, (20000, 20000))
        items = scan_directory(self.backend.config, {}, str(self.root))
        self.backend.library.set_entries(items, "recent")
        first = self.backend.library.entry(0)
        self.assertEqual(first["path"], str(series))
        self.assertGreater(first["recent"], 1)
        self.assertEqual(first["modified"], 20000)
        self.assertEqual(self.backend.library.entry(1)["recent"], 0)

    def test_search_and_options_survive_tab_switch_and_late_scan(self):
        b = self.backend
        tasks = []
        with patch("app.ui.backend.run_async", side_effect=lambda fn, done: tasks.append(done)):
            b.setTab(1)
            b.setTab(3)
            b.setSearch("ёж")
            b.setLibraryOptions("rating", "planned", 4)
            tasks[1]([dict(sample()[2], status="planned"), sample()[0]], None)
            tasks[0]([], None)
            self.assertEqual(names(b.library), ["Ёж 1"])
            self.assertEqual(b.libraryTotal, 2)
            self.assertEqual(b.emptyKind, "")
            b.setTab(2)
            tasks[2]([], None)
            self.assertEqual(b.emptyKind, "emptyTab")
            self.assertEqual(b.libraryRating, 4)

    def test_sort_persists_but_filters_clear_on_restart(self):
        self.backend.setLibraryOptions("rating", "reading", 4)
        self.backend.save_config()
        new = Backend()
        with patch("app.ui.backend.run_async", side_effect=lambda fn, done: done(sample(), None)):
            new.refresh_library()
        self.assertEqual((new.librarySort, new.libraryStatus, new.libraryRating), ("rating", "all", -1))
        self.assertEqual(names(new.library), ["Ёж 2", "Ёж 10", "Ёж 1", "Ёж 3"])

    def test_qml_compact_menu_filters_resets_and_fits_narrow_window(self):
        view = QQuickView()
        qml = Path(__file__).resolve().parents[1] / "app" / "qml"
        view.engine().addImportPath(str(qml))
        view.engine().addImageProvider("icon", IconProvider())
        view.rootContext().setContextProperty("backend", self.backend)
        view.rootContext().setContextProperty("appDisplayFont", "Arial")
        view.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        view.resize(1200, 720)

        def find(parent, name):
            if parent.objectName() == name:
                return parent
            for child in parent.childItems():
                item = find(child, name)
                if item is not None:
                    return item
            return None

        def click(name):
            item = find(view.contentItem(), name)
            self.assertIsNotNone(item, name)
            self.assertTrue(item.isVisible() and item.isEnabled(), name)
            point = item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()
            QTest.mouseClick(view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
            QTest.qWait(40)

        try:
            view.setSource(QUrl.fromLocalFile(str(qml / "pages" / "LibraryPage.qml")))
            page = view.rootObject()
            self.assertIsNotNone(page, view.errors())
            view.show()
            QTest.qWait(60)
            menu = page.findChild(QObject, "libraryOptionsPopup")
            for width in (1200, 500):
                view.resize(width, 620)
                QTest.qWait(40)
                click("libraryOptionsButton")
                click("libraryChoice_dropped")
                click("libraryChoice_modified")
                click("libraryRating_4")
                self.assertTrue(menu.property("visible"))
                self.assertLessEqual(menu.property("x") + menu.property("width"), width)
                self.assertLessEqual(menu.property("y") + menu.property("height"), view.height())
                self.assertEqual(page.property("filterCount"), 2)
                self.assertEqual(self.backend.emptyKind, "noResults")
                click("libraryReset")
                self.assertEqual(page.property("filterCount"), 0)
                self.assertEqual(self.backend.librarySort, "name")
                self.assertEqual(self.backend.library.rowCount(), 4)
                click("libraryOptionsDone")
                self.assertFalse(menu.property("visible"))
        finally:
            view.close()
            view.deleteLater()
            QTest.qWait(20)
