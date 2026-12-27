"""Сценарии окна загрузки с настоящими потоками Qt и локальными ответами сайта."""

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PyQt6.QtCore import QBuffer, QEvent, QIODevice, QObject, QUrl
from PyQt6.QtGui import QImage
from PyQt6.QtQml import QQmlApplicationEngine
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from app.models import MangaItem, get_chapter_groups
from app.ui.app import QML_DIR, Backend, IconProvider, CoverProvider, PageProvider, RemoteImageProvider
from app.ui.downloads import chapter_filter_from
from app.ui.tasks import wait_for_tasks


URL = "https://mangabuff.ru/manga/test"


class DownloadDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        os.environ.setdefault("QT_QUICK_BACKEND", "software")
        os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.library = Path(temp.name) / "library"
        self.library.mkdir()
        for guard in (patch.dict(os.environ, LOCALAPPDATA=temp.name),
                      patch("app.ui.backend.CONFIG_PATH", str(Path(temp.name) / "config.json")),
                      patch("app.ui.downloads.DATA", Path(temp.name)),
                      patch("requests.Session.get", side_effect=self.site),
                      patch("requests.Session.request", side_effect=AssertionError("network"))):
            guard.start()
            self.addCleanup(guard.stop)
        self.backend = Backend()
        self.backend.config["root_dir"] = str(self.library)
        self.dl = self.backend.downloads
        self.results = []
        self.errors = []
        self.dl.finishedOk.connect(lambda name, path: self.results.append(Path(path)))
        self.dl.failed.connect(self.errors.append)
        img = QImage(120, 160, QImage.Format.Format_RGB888)
        img.fill(123)
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        self.assertTrue(img.save(buf, "PNG"))
        self.page = bytes(buf.data())

    def tearDown(self):
        self.dl.shutdown()
        wait_for_tasks()
        self.app.processEvents()
        self.backend.deleteLater()

    def site(self, url, **kwargs):
        if url == URL:
            data = "<h1>Тест</h1>" + "".join(
                f'<a class="chapters__item" href="/manga/test/1/{n}">{n}</a>'
                for n in ("8", "7.5", "7", "0"))
            return Mock(status_code=200, text=data)
        if url.startswith(URL + "/1/"):
            return Mock(status_code=200, text='<div class="reader__item"><img src="/1.png"></div>')
        if url == "https://mangabuff.ru/1.png":
            return Mock(status_code=200, content=self.page)
        raise AssertionError(url)

    def until(self, condition):
        deadline = time.monotonic() + 8
        while not condition() and time.monotonic() < deadline:
            QTest.qWait(20)
        self.assertTrue(condition(), self.errors)

    def test_numeric_input(self):
        parse = chapter_filter_from
        self.assertEqual(parse({"mode": "one", "one": 0}), ({"start": 0, "end": 0}, ""))
        self.assertEqual(parse({"mode": "range", "from": "9", "to": "7,5"}),
                         ({"start": 7.5, "end": 9}, ""))
        self.assertEqual(parse({"mode": "range", "from": "3"}), ({"start": 3, "end": None}, ""))
        for invalid in ("", "Nan", "inf", "1e10", "-1", "3,2,1"):
            self.assertTrue(parse({"mode": "one", "one": invalid})[1])
        self.assertTrue(parse({"mode": "pick", "keys": []})[1])

    def test_refuse_wrong_domain_or_outdated_selection(self):
        for url in ("https://[", "https://mangabuff.ru@example.org", "https://notmangalib.me/",
                    "https://readmanga.live.invalid", "https://mangahub.ru.example.org/",
                    "https://com-x.life:8090/", "file://mangabuff.ru/test"):
            self.assertFalse(self.dl.detect(url)["site"], url)
        self.assertEqual(self.dl.detect(URL)["site"], "MangaBuff")
        self.assertEqual(self.dl.detect("https://a.zazaza.me/foo")["site"], "ReadManga/MintManga")
        with patch.object(self.dl, "_make_loader") as create:
            self.dl.loadChapters("MangaLib", URL)
            self.dl.start("MangaBuff", URL, "PDF", {"mode": "pick", "keys": ["stale"]})
            create.assert_not_called()
        self.assertEqual(list(self.library.iterdir()), [])

    def test_qml_pick_and_export_without_overwriting_existing_data(self):
        existing = self.library / "Тест"
        existing.mkdir()
        (existing / "old.png").write_bytes(self.page)
        (existing / "vol1.cbz").write_bytes(b"old")
        (self.library / "Тест.epub").write_bytes(b"original")
        engine = QQmlApplicationEngine()
        engine.addImportPath(QML_DIR)
        for name, provider in (("icon", IconProvider()), ("cover", CoverProvider()),
                               ("page", PageProvider(self.backend.reader)), ("remote", RemoteImageProvider())):
            engine.addImageProvider(name, provider)
        engine.rootContext().setContextProperty("backend", self.backend)
        engine.load(QUrl.fromLocalFile(os.path.join(QML_DIR, "Main.qml")))
        win = engine.rootObjects()[0]
        win.resize(960, 620)
        hub = win.findChild(QObject, "hub")
        dialog = win.findChild(QObject, "downloadDialog")
        with patch.object(self.dl, "clipboardLink", return_value=""):
            hub.openDownload()
            self.until(lambda: dialog.property("opened"))
        try:
            dialog.pick({"url": URL, "title": "Тест", "siteLabel": "MangaBuff"})
            self.assertEqual(dialog.property("site"), "MangaBuff")
            dialog.setProperty("chapterMode", "pick")
            dialog.setProperty("formatValue", "EPUB")
            dialog.loadChapters()
            self.until(lambda: not self.dl.chapterListBusy)
            self.assertEqual(len(self.dl.chapterList), 4)
            dialog.toggleChapter(1, False)
            dialog.toggleChapter(2, True)
            self.assertEqual(dialog.property("pickedCount"), 2)
            win.findChild(QObject, "startDownload").clicked.emit()
            self.assertTrue(self.dl.running)
            self.until(lambda: not self.dl.running and not self.backend.loading)
            self.assertFalse(self.errors)
            self.assertEqual(self.results, [self.library / "Тест (2).epub"])
            book = MangaItem(self.results[0])
            self.assertEqual(len(book.pages), 2)
            self.assertEqual(get_chapter_groups(book), ["Том 1, глава 7", "Том 1, глава 7.5"])
            self.assertEqual((self.library / "Тест.epub").read_bytes(), b"original")
            self.assertEqual((existing / "old.png").read_bytes(), self.page)
            self.assertEqual((existing / "vol1.cbz").read_bytes(), b"old")
            self.assertFalse(list(self.library.glob(".kirsh-*")))
        finally:
            win.close()
            # После обновления библиотеки QQuickPixmapReader ещё может читать
            # обложку в Python. Освобождаем движок в цикле Qt, где доступен GIL.
            engine.deleteLater()
            self.app.sendPostedEvents(engine, QEvent.Type.DeferredDelete)

    def test_pdf_failure_keeps_downloaded_chapter(self):
        (self.library / "Тест").mkdir()
        with patch("book_export.export_book", side_effect=OSError("disk")):
            self.dl.start("MangaBuff", URL, "PDF", {"mode": "one", "one": "7,5"})
            self.until(lambda: not self.dl.running)
        self.assertIn("disk", self.errors[0])
        self.assertFalse(self.results)
        self.assertEqual((self.library / "Тест (2)/vol1/7.5/001.png").read_bytes(), self.page)
        self.assertFalse(list(self.library.glob(".kirsh-*")))

    def test_cancel_does_not_allow_concurrent_download(self):
        started = threading.Event()
        release = threading.Event()

        def delayed(*args, **kwargs):
            started.set()
            release.wait(5)
            return self.site(*args, **kwargs)

        with patch("requests.Session.get", side_effect=delayed):
            self.dl.start("MangaBuff", URL, "PDF", {"mode": "all"})
            self.until(started.is_set)
            current = self.dl._loader
            self.dl.cancel()
            self.assertTrue(self.dl.stopping)
            self.dl.start("MangaBuff", URL, "EPUB", {"mode": "all"})
            self.assertIs(current, self.dl._loader)
            release.set()
            self.until(lambda: not self.dl.running)
        self.assertFalse(self.dl.stopping)
        self.assertFalse(self.errors or self.results)
        self.assertEqual(list(self.library.iterdir()), [])
