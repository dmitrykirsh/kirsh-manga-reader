"""Подлинные CBZ и интерфейс читалки в изолированной временной библиотеке."""

import json
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from PyQt6.QtCore import QBuffer, QEvent, QIODevice, QObject, QPoint, QPointF, Qt, QUrl
from PyQt6.QtQml import QQmlApplicationEngine
from PyQt6.QtGui import QImage
from PyQt6.QtQuick import QQuickView
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from app.models import MangaItem
from app.ui.backend import Backend
from app.ui.providers import IconProvider, PageProvider
from app.ui.tasks import wait_for_tasks


class ReaderPreferencesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        os.environ.setdefault("QT_QUICK_BACKEND", "software")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = Path(temp.name) / "config.json"
        for guard in (patch.dict(os.environ, LOCALAPPDATA=temp.name),
                      patch("app.ui.backend.CONFIG_PATH", str(self.config)),
                      patch("app.ui.downloads.DATA", Path(temp.name)),
                      patch.object(MangaItem, "GLOBAL_CACHE", {})):
            guard.start()
            self.addCleanup(guard.stop)
        self.root = Path(temp.name) / "library"
        self.series = self.root / "Серия"
        self.series.mkdir(parents=True)
        self.first = self.series / "Том 1.cbz"
        self.second = self.series / "Том 2.cbz"
        self.solo = self.root / "Книга.cbz"
        img = QImage(60, 90, QImage.Format.Format_RGB32)
        img.fill(Qt.GlobalColor.red)
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        self.assertTrue(img.save(buf, "PNG"))
        for file in (self.first, self.second, self.solo):
            with zipfile.ZipFile(file, "w") as archive:
                for i in range(6):
                    archive.writestr(f"chapter-{i // 3 + 1}/{i}.png", bytes(buf.data()))
        self.backend = Backend()
        self.backend.config.update(root_dir=str(self.root), show_navigation_hint=False)
        self.rd = self.backend.reader
        self.open_file(self.first)

    def tearDown(self):
        self.backend.downloads.shutdown()
        wait_for_tasks()
        self.app.processEvents()
        self.rd.close_reader()
        self.backend.deleteLater()
        self.app.sendPostedEvents(self.backend, QEvent.Type.DeferredDelete)

    def open_file(self, file, page=0):
        self.backend.open_manga(MangaItem(file), start_page=page)

    def test_main_window_keyboard_after_navigation_and_download_popup(self):
        qml = Path(__file__).resolve().parents[1] / "app" / "qml"
        self.backend.config["mangadex_enabled"] = False
        self.backend._set_page("library")
        engine = QQmlApplicationEngine()
        engine.addImportPath(str(qml))
        engine.addImageProvider("icon", IconProvider())
        engine.addImageProvider("page", PageProvider(self.rd))
        engine.rootContext().setContextProperty("backend", self.backend)
        engine.rootContext().setContextProperty("appDisplayFont", "Arial")
        warnings = []
        engine.warnings.connect(lambda issues: warnings.extend(x.description() for x in issues))
        engine.load(QUrl.fromLocalFile(str(qml / "Main.qml")))
        win = engine.rootObjects()[0]
        try:
            win.resize(960, 620)
            win.requestActivate()
            QTest.qWait(120)
            self.open_file(self.first)
            QTest.qWait(350)
            # Не передаём фокус дочерней странице вручную и не кликаем по ней.
            QTest.keyClick(win, Qt.Key.Key_R)
            QTest.keyClick(win, Qt.Key.Key_Left)
            self.assertTrue(self.rd.rtl)
            self.assertEqual(self.rd.page, 1)
            dl = self.backend.downloads
            dl.setQueuePaused(True)
            self.assertTrue(dl.start("MangaBuff", "https://mangabuff.ru/manga/sample", "CBZ (архив)", {}))
            self.assertEqual(win.property("jobCount"), 1)
            QTest.keyClick(win, Qt.Key.Key_J, Qt.KeyboardModifier.ControlModifier)
            dlg = win.findChild(QObject, "downloadDialog")
            for _ in range(60):
                if dlg.property("opened"):
                    break
                QTest.qWait(25)
            self.assertTrue(dlg.property("opened"))
            self.assertTrue(dlg.property("showingQueue"))
            QTest.keyClick(win, Qt.Key.Key_Escape)
            QTest.qWait(350)
            self.assertFalse(dlg.property("visible"))
            QTest.keyClick(win, Qt.Key.Key_B)
            self.assertTrue(self.rd.bookmarked)
            self.assertEqual(warnings, [])
        finally:
            win.close()
            engine.deleteLater()
            self.app.sendPostedEvents(engine, QEvent.Type.DeferredDelete)

    def test_bookmarks_follow_files_in_series_and_restore_position(self):
        self.rd.jumpTo(4)
        self.rd.toggleBookmark()
        self.rd.jumpTo(0)
        self.assertFalse(self.rd.bookmarked)
        self.rd.toggleBookmark()
        self.open_file(self.second, 2)
        self.assertFalse(self.rd.bookmarked)
        self.rd.toggleBookmark()
        self.assertEqual([m["page"] for m in self.rd.bookmarks], [0, 4, 2])
        saved = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(saved["bookmarks"], {str(self.first): [0, 4], str(self.second): [2]})
        self.rd.openBookmark(str(self.first), 4)
        self.assertEqual(self.rd.manga.path, str(self.first))
        self.assertEqual(self.rd.page, 4)
        self.assertTrue(self.rd.bookmarked)
        self.assertEqual(self.backend.config["progress"][str(self.first)]["page"], 4)
        self.rd.removeBookmark(str(self.second), 2)
        self.assertNotIn(str(self.second), self.backend.config["bookmarks"])
        self.rd.toggleBookmark()
        self.assertFalse(self.rd.bookmarked)
        self.open_file(self.solo)
        self.assertEqual(self.rd.bookmarks, [])
        self.rd.openBookmark(str(self.first), 0)
        self.assertEqual(self.rd.manga.path, str(self.solo))

    def test_direction_is_shared_by_volumes_but_not_unrelated_books(self):
        order = list(self.rd.manga.pages)
        self.rd.toggleRtl()
        self.assertEqual(self.rd.manga.pages, order)
        self.rd.nextChapter()
        self.assertEqual(self.rd.page, 3)
        self.rd.nextChapter()
        self.assertEqual(self.rd.manga.path, str(self.second))
        self.assertTrue(self.rd.rtl)
        self.open_file(self.solo)
        self.assertFalse(self.rd.rtl)
        self.rd.toggleRtl()
        self.open_file(self.first)
        self.rd.toggleRtl()
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8"))["rtl_mode"], {str(self.solo): True})
        self.open_file(self.solo)
        self.assertTrue(self.rd.rtl)

    def test_stale_bookmark_can_be_removed_without_opening_a_wrong_page(self):
        self.backend.config["bookmarks"] = {str(self.first): [False, -3, 10, 10, "x"]}
        self.open_file(self.first, 2)
        self.assertEqual([m["page"] for m in self.rd.bookmarks], [10])
        errors = []
        self.backend.toastRequested.connect(lambda kind, msg: errors.append(kind))
        self.rd.openBookmark(str(self.first), 10)
        self.assertEqual(errors, ["error"])
        self.assertEqual(self.rd.page, 2)
        self.rd.removeBookmark(str(self.first), 10)
        self.assertEqual(self.backend.config["bookmarks"], {})

    def start_view(self):
        qml = Path(__file__).resolve().parents[1] / "app" / "qml"
        self.view = QQuickView()
        self.view.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        self.view.resize(960, 620)
        self.engine = engine = self.view.engine()
        engine.addImportPath(str(qml))
        self.providers = {"icon": IconProvider(), "page": PageProvider(self.rd)}
        for key, provider in self.providers.items():
            engine.addImageProvider(key, provider)
        engine.rootContext().setContextProperty("backend", self.backend)
        engine.rootContext().setContextProperty("appDisplayFont", "Arial")
        self.view.setSource(QUrl.fromLocalFile(str(qml / "pages" / "ReaderPage.qml")))
        self.ui = self.view.rootObject()
        self.assertIsNotNone(self.ui, self.view.errors())
        self.ui.setProperty("active", True)
        self.view.show()
        self.view.requestActivate()
        self.ui.forceActiveFocus()
        QTest.qWait(120)

    def stop_view(self):
        self.view.close()
        self.view.deleteLater()
        self.app.sendPostedEvents(self.view, QEvent.Type.DeferredDelete)

    def click(self, name):
        def find(parent):
            if parent.objectName() == name and parent.isVisible():
                return parent
            for child in parent.childItems():
                found = find(child)
                if found is not None:
                    return found

        # Row меняет visible синхронно, но пересчитывает координаты при следующей
        # отрисовке. Ждём, пока кнопка займёт своё место в окне.
        deadline = time.monotonic() + 2
        previous = None
        while time.monotonic() < deadline:
            QTest.qWait(20)
            item = find(self.view.contentItem())
            if item is None or not item.isEnabled():
                continue
            point = item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()
            if point == previous and 0 < point.x() < self.view.width() and 0 < point.y() < self.view.height():
                break
            previous = point
        else:
            self.fail(f"Кнопка {name} недоступна в окне, последняя позиция {previous}")
        QTest.mouseClick(self.view, Qt.MouseButton.LeftButton, pos=point)
        QTest.qWait(240)

    def test_qml_bookmark_shortcuts_list_jump_and_removal(self):
        self.start_view()
        try:
            QTest.keyClick(self.view, Qt.Key.Key_B)
            self.assertTrue(self.rd.bookmarked)
            QTest.keyClick(self.view, Qt.Key.Key_Right)
            self.assertFalse(self.rd.bookmarked)
            QTest.keyClick(self.view, Qt.Key.Key_B, Qt.KeyboardModifier.ControlModifier)
            QTest.qWait(260)
            self.assertTrue(self.ui.property("overlayOpen"))
            self.click("openBookmark0")
            self.assertEqual(self.rd.page, 0)
            self.click("showBookmarks")
            self.click("removeBookmark0")
            self.assertFalse(self.rd.bookmarked)
            self.assertEqual(self.rd.bookmarks, [])
            self.click("bookmarkCurrentPage")
            self.assertTrue(self.rd.bookmarked)
            QTest.keyClick(self.view, Qt.Key.Key_Escape)
            QTest.qWait(240)
            self.click("toggleBookmark")
            self.assertFalse(self.rd.bookmarked)
            self.assertEqual(self.rd.page, 0)
        finally:
            self.stop_view()

    def test_qml_rtl_arrows_taps_and_vertical_mode(self):
        self.start_view()
        try:
            QTest.keyClick(self.view, Qt.Key.Key_R)
            self.assertTrue(self.ui.property("rtl"))
            QTest.keyClick(self.view, Qt.Key.Key_Left)
            self.assertEqual(self.rd.page, 1)
            QTest.keyClick(self.view, Qt.Key.Key_D)
            self.assertEqual(self.rd.page, 0)
            self.click("readerLeft")
            self.assertEqual(self.rd.page, 1)
            self.click("readerRight")
            self.assertEqual(self.rd.page, 0)
            for x, page in ((60, 1), (900, 0)):
                QTest.mouseClick(self.view, Qt.MouseButton.LeftButton, pos=QPoint(x, 300))
                QTest.qWait(450)
                self.assertEqual(self.rd.page, page)
            QTest.keyClick(self.view, Qt.Key.Key_PageDown)
            self.assertEqual(self.rd.page, 1)
            QTest.keyClick(self.view, Qt.Key.Key_M)
            self.assertTrue(self.rd.webtoon)
            self.assertFalse(self.ui.property("rtl"))
            QTest.keyClick(self.view, Qt.Key.Key_R)
            self.assertTrue(self.rd.rtl)
            QTest.keyClick(self.view, Qt.Key.Key_M)
            self.assertTrue(self.ui.property("rtl"))
            self.click("toggleDirection")
            self.assertFalse(self.rd.rtl)
        finally:
            self.stop_view()

    def test_bookmark_jump_preserves_webtoon_and_renders_after_zoom(self):
        self.start_view()
        try:
            self.rd.toggleRtl()
            self.rd.jumpTo(4)
            self.rd.toggleBookmark()
            self.ui.setProperty("zoom", 2)
            QTest.qWait(260)
            frame = self.view.grabWindow()
            self.assertEqual(frame.pixelColor(frame.rect().center()).name(), "#ff0000")
            self.open_file(self.second, 1)
            self.rd.toggleWebtoon()
            self.rd.openBookmark(str(self.first), 4)
            QTest.qWait(400)
            self.assertEqual(self.rd.page, 4)
            self.assertTrue(self.rd.webtoon)
            self.assertTrue(self.rd.rtl)
            self.assertFalse(self.ui.property("rtl"))
            QTest.keyClick(self.view, Qt.Key.Key_Home)
            QTest.qWait(320)
            for _ in range(3):
                QTest.keyClick(self.view, Qt.Key.Key_Right)
            self.assertGreater(self.rd.page, 0)
        finally:
            self.stop_view()
