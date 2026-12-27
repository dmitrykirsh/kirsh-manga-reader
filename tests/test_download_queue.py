"""Очередь на настоящих потоках Qt, с временной библиотекой и без обращений к сайтам."""
import base64
import os
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from PyQt6.QtCore import QEvent, QObject, QUrl, pyqtProperty
from PyQt6.QtQml import QQmlApplicationEngine
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from app.ui.app import QML_DIR, IconProvider
from app.ui.downloads import DownloadController
from app.ui.tasks import wait_for_tasks
from comx_downloader import ComXDownloadThread
from download_base import BaseDownloadThread


SITE = "MangaBuff"
URL = "https://mangabuff.ru/manga/"
CBZ = "CBZ (архив)"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUB"
    "AScY42YAAAAASUVORK5CYII=")


class Host(QObject):
    def __init__(self, library):
        super().__init__()
        self.config = {"root_dir": str(library)}
        self.controller = DownloadController(self)
        self.notices = []

    @pyqtProperty(QObject, constant=True)
    def downloads(self):
        return self.controller

    def toast(self, kind, message):
        self.notices.append(message)


class QueueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        os.environ.setdefault("QT_QUICK_BACKEND", "software")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.host = Host(self.root)
        self.dl = self.host.downloads
        self.started, self.errors, self.completed = [], [], []
        self.gate = threading.Event()
        self.gate.set()
        self.dl.failed.connect(self.errors.append)
        self.dl.finishedOk.connect(lambda title, path: self.completed.append(Path(path)))
        for guard in (patch.dict(os.environ, LOCALAPPDATA=tmp.name),
                      patch("app.ui.downloads.DATA", self.root),
                      patch("requests.Session.request", side_effect=AssertionError("network")),
                      patch.object(self.dl, "_make_loader", side_effect=self.factory)):
            guard.start()
            self.addCleanup(guard.stop)

    def tearDown(self):
        self.gate.set()
        self.dl.shutdown()
        wait_for_tasks()
        self.app.processEvents()
        self.host.deleteLater()

    def until(self, condition):
        end = time.monotonic() + 6
        while not condition() and time.monotonic() < end:
            QTest.qWait(15)
        self.assertTrue(condition(), (self.errors, self.dl.queueItems, self.started))

    def factory(self, site, url, root, fmt, chapters):
        self.started.append((site, url, root, fmt, chapters))
        if site == "Com-X.life":
            loader = ComXDownloadThread(url, root, fmt, chapters)
            data = {"title": "Book", "chapters": [
                {"posi": n, "id": n, "title": f"# {n}"} for n in (1, 2)]}
            loader._request_manifest = lambda _, __, ids: {
                "chapters": [{"chapter_id": i, "pages": [f"/{i}.png"]} for i in ids]}
            loader._commit = lambda *_: None
            loader._download_page = lambda _: PNG
            loader._run_download = lambda: loader._download_chapters(None, data)
            return loader
        loader = BaseDownloadThread(url, root, fmt, chapters)

        def run():
            while not self.gate.wait(0.01):
                loader.check_cancelled()
            loader.check_cancelled()
            name = url.rsplit("/", 1)[-1]
            if name == "fail" and not self.errors:
                loader.error.emit("Сбой главы")
                return
            folder = loader.output_path(name)
            page = folder / "1/001.png"
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_bytes(PNG)
            loader.downloaded.emit(name, str(folder))

        loader._run_download = run
        return loader

    def test_fifo_freezes_selection_and_location_while_changing_sites(self):
        self.gate.clear()
        self.assertTrue(self.dl.start(SITE, URL + "first", CBZ, {}))
        self.assertFalse(self.dl.start(SITE, URL + "first", CBZ, {}))
        link = "https://mangalib.me/ru/manga/second"
        self.dl.set("chapterListUrl", link)
        self.dl.set("chapterList", [{"key": "42"}])
        selection = {"mode": "pick", "keys": ["42"]}
        self.assertTrue(self.dl.start("MangaLib", link, "Папки с картинками", selection))
        self.assertTrue(self.dl.start(SITE, URL + "third", CBZ, {"mode": "range", "from": "3", "to": "8"}))
        self.assertEqual(len(self.started), 1)
        self.assertEqual(len(self.dl.queueItems), 2)
        self.dl.clearChapters()
        selection["keys"].clear()
        self.host.config["root_dir"] = ""
        self.gate.set()
        self.until(lambda: len(self.completed) == 3)
        self.assertEqual([p.name for p in self.completed], ["first", "second", "third"])
        self.assertEqual(self.started[1], ("MangaLib", link, str(self.root), "Папки с картинками", {"keys": ["42"]}))
        self.assertEqual(self.started[2][-1], {"start": 3, "end": 8})
        self.assertFalse(self.dl.queueItems or self.errors)

    def test_picked_chapter_and_search_title_survive_changes_to_form(self):
        self.dl.setQueuePaused(True)
        url = URL + "book"
        self.dl.set("searchResults", [{"url": url, "title": "Серия"}])
        self.dl.set("chapterListUrl", url)
        self.dl.set("chapterList", [{"key": "id", "label": "Том 2 · Глава 7.5"}])
        self.assertTrue(self.dl.start(SITE, url, CBZ, {"mode": "pick", "keys": ["id"]}))
        self.dl.clearSearch()
        self.dl.clearChapters()
        self.dl.start(SITE, URL + "other", CBZ, {})
        first = self.dl.queueItems[0]
        self.assertEqual(first["name"], "Серия")
        self.assertIn("Том 2 · Глава 7.5", first["details"])

    def test_comx_adds_chapters_to_same_cbz_but_separates_namesakes(self):
        book = "https://com-x.life/31-book.html"
        other = "https://com-x.life/32-book.html"
        existing = self.root / "Book (2).cbz"
        existing.write_bytes(b"keep")
        for url, chapter in ((book, 1), (book, 2), (other, 2), (other, 1)):
            self.assertTrue(self.dl.start("Com-X.life", url, CBZ, {"mode": "one", "one": chapter}))
        self.until(lambda: len(self.completed) == 4)
        self.assertEqual(self.completed, [self.root / "Book.cbz"] * 2 + [self.root / "Book (3).cbz"] * 2)
        for path in set(self.completed):
            with zipfile.ZipFile(path) as archive:
                self.assertCountEqual(archive.namelist(), ["Ch_001/001.png", "Ch_002/001.png"])
                self.assertIsNone(archive.testzip())
        self.assertEqual(existing.read_bytes(), b"keep")

    def test_paused_queue_removes_only_waiting_jobs_and_never_resumes_on_shutdown(self):
        self.gate.clear()
        for name in ("active", "remove", "clear"):
            self.dl.start(SITE, URL + name, CBZ, {})
        self.dl.setQueuePaused(True)
        self.dl.removeQueued(self.dl.queueItems[0]["id"])
        self.assertEqual(len(self.dl.queueItems), 1)
        self.dl.clearQueue()
        self.assertTrue(self.dl.running)
        self.dl.start(SITE, URL + "pending", CBZ, {})
        self.gate.set()
        self.until(lambda: len(self.completed) == 1)
        self.assertEqual(len(self.started), 1)
        self.dl.setQueuePaused(False)
        self.dl.shutdown()
        QTest.qWait(50)
        self.assertEqual(len(self.started), 1)
        self.assertFalse(self.dl.queueItems)
        self.assertFalse(Host(self.root).downloads.queueItems)

    def test_failed_job_does_not_block_next_and_can_be_retried(self):
        self.dl.start(SITE, URL + "fail", CBZ, {"mode": "one", "one": "7,5"})
        self.dl.start(SITE, URL + "second", CBZ, {})
        self.until(lambda: len(self.completed) == 1)
        self.assertEqual(self.errors, ["Сбой главы"])
        failed, = self.dl.queueItems
        self.assertEqual(failed["error"], self.errors[0])
        self.dl.retryQueued(failed["id"])
        self.until(lambda: len(self.completed) == 2)
        self.assertEqual(self.started[0], self.started[2])
        self.assertFalse(self.dl.queueItems)

    def test_preparation_failure_and_cancel_do_not_stall_pending_jobs(self):
        self.gate.clear()
        self.dl.start(SITE, URL + "cancel", CBZ, {})
        self.dl.start(SITE, URL + "missing", "EPUB", {})
        self.dl.start(SITE, URL + "last", CBZ, {})

        def prepare(site, url, *args):
            if url.endswith("/missing"):
                raise ValueError("Нет доступа к папке")
            return self.factory(site, url, *args)

        self.dl._make_loader.side_effect = prepare
        self.dl.cancel()
        self.until(lambda: len(self.started) == 2)
        self.gate.set()
        self.until(lambda: self.completed == [self.root / "last"])
        self.assertEqual(self.errors, ["Нет доступа к папке"])
        self.assertEqual(len(self.dl.queueItems), 1)
        self.assertFalse(list(self.root.glob(".kirsh-*")))

    def test_waits_until_export_finishes_without_replacing_a_book(self):
        entered = threading.Event()
        release = threading.Event()
        (self.root / "one.pdf").write_bytes(b"original")

        def export(_, path, *args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError()
            Path(path).write_bytes(b"ready")

        with patch("book_export.export_book", side_effect=export):
            self.dl.start(SITE, URL + "one", "PDF", {})
            self.until(entered.is_set)
            self.dl.start(SITE, URL + "two", CBZ, {})
            self.assertEqual(len(self.started), 1)
            release.set()
            self.until(lambda: len(self.completed) == 2)
        self.assertEqual((self.root / "one.pdf").read_bytes(), b"original")
        self.assertEqual(self.completed[0].read_bytes(), b"ready")
        self.assertFalse(list(self.root.glob(".kirsh-*")))

    def test_offscreen_dialog_can_enqueue_pause_cancel_and_resume(self):
        self.gate.clear()
        engine = QQmlApplicationEngine()
        engine.addImportPath(QML_DIR)
        engine.addImageProvider("icon", IconProvider())
        engine.rootContext().setContextProperty("backend", self.host)
        engine.loadData(b"""
            import QtQuick 2.15
            import QtQuick.Controls.Basic 2.15 as C
            import "dialogs"
            C.ApplicationWindow {
                visible: true; width: 960; height: 620
                DownloadDialog { }
            }
        """, QUrl.fromLocalFile(os.path.join(QML_DIR, "TestQueue.qml")))
        win = engine.rootObjects()[0]
        dialog = win.findChild(QObject, "downloadDialog")

        def click(name):
            button = win.findChild(QObject, name)
            self.assertTrue(button.property("visible") and button.property("enabled"), name)
            button.clicked.emit()

        try:
            with patch.object(self.dl, "clipboardLink", return_value=""):
                dialog.open()
                self.until(lambda: dialog.property("opened"))
                dialog.pick({"url": URL + "one", "title": "One", "siteLabel": SITE})
                click("startDownload")
                self.assertTrue(dialog.property("showingQueue"))
                click("pauseQueue")
                click("addAnother")
                dialog.pick({"url": URL + "two", "title": "Two", "siteLabel": SITE})
                click("startDownload")
            jobs = win.findChild(QObject, "queuedJobs")
            self.until(lambda: jobs.property("count") == 1 and jobs.property("height") > 0)
            self.assertLessEqual(dialog.property("height"), 620)
            self.assertTrue(self.dl.queuePaused)
            click("cancelCurrent")
            self.until(lambda: not self.dl.running)
            self.assertFalse(self.completed or self.errors)
            self.assertEqual(len(self.started), 1)
            self.gate.set()
            click("pauseQueue")
            self.until(lambda: self.completed == [self.root / "two"])
            self.until(lambda: not dialog.property("visible"))

            # Если задача завершилась во время ввода, черновик остаётся открыт.
            with patch.object(self.dl, "clipboardLink", return_value=""):
                self.gate.clear()
                dialog.open()
                self.until(lambda: dialog.property("opened"))
                dialog.pick({"url": URL + "three", "title": "Three", "siteLabel": SITE})
                click("startDownload")
                click("addAnother")
                dialog.pick({"url": URL + "fail", "title": "Four", "siteLabel": SITE})
                self.gate.set()
                self.until(lambda: len(self.completed) == 2)
                self.assertTrue(dialog.property("opened"))
                click("startDownload")
                self.until(lambda: self.errors and jobs.property("currentItem") is not None)
                retry = jobs.property("currentItem").findChild(QObject, "retryQueued")
                self.assertTrue(retry.property("visible"))
                retry.clicked.emit()
                self.until(lambda: len(self.completed) == 3)
                self.assertEqual(self.completed[-1], self.root / "fail")
        finally:
            win.close()
            engine.deleteLater()
            self.app.sendPostedEvents(engine, QEvent.Type.DeferredDelete)
