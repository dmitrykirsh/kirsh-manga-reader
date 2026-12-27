"""Офлайн-проверки экспорта, библиотеки, оглавления и страниц QML."""
import json
import os
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PyQt6.QtCore import QObject, QSize
from PyQt6.QtGui import QColor, QImage
from PyQt6.QtWidgets import QApplication

from app.models import MangaItem, get_chapter_groups, get_first_page_of_chapter
from app.ui.library import scan_directory
from app.ui.providers import CoverProvider, PageProvider
from app.ui.reader import ReaderController, _probe_sizes
from app.ui.volumes import classify_volume_folder, next_sibling
from book_export import ExportCancelled, export_book


class _Backend(QObject):
    def __init__(self, library):
        super().__init__()
        self.config = {"root_dir": str(library), "progress": {}}

    def report_progress(self, path, page, total):
        self.config["progress"][path] = {"page": page, "total": total}


class BookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "главы"
        self.library = Path(temp.name) / "библиотека"
        self.library.mkdir()

    def save_page(self, rel, color, fmt="PNG", size=(160, 240)):
        file = self.source / rel
        file.parent.mkdir(parents=True, exist_ok=True)
        img = QImage(*size, QImage.Format.Format_RGB888)
        img.fill(QColor(color))
        self.assertTrue(img.save(str(file), fmt))
        return file

    def test_roundtrip(self):
        self.save_page("vol2/7.5/1.png", "blue")
        self.save_page("vol2/7.25/10.webp", "green", "WEBP")
        self.save_page("vol2/7.25/2.jpg", "red", "PNG", (300, 180))
        self.save_page("vol10/8/1.jpg", "yellow", "JPEG")
        self.save_page("vol10/9.part/1.png", "black")
        expected = {"Том 2, глава 7.25": 0, "Том 2, глава 7.5": 2, "Том 10, глава 8": 3}
        for fmt in ("EPUB", "PDF"):
            with self.subTest(fmt=fmt), ThreadPoolExecutor(2) as pool:
                path = self.library / f"Тест.{fmt}"
                progress = []
                pool.submit(export_book, self.source, path, "Тест <1> & 2", fmt,
                            lambda done, total: progress.append((done, total))).result()
                self.assertEqual(progress, [(n, 4) for n in range(5)])
                if fmt == "EPUB":
                    with zipfile.ZipFile(path) as book:
                        self.assertEqual(book.namelist()[0], "mimetype")
                        self.assertEqual(book.read("mimetype"), b"application/epub+zip")
                        self.assertIn("OEBPS/images/p00001.png", book.namelist())
                        self.assertIn("OEBPS/images/p00002.jpg", book.namelist())
                backend = _Backend(self.library)
                items = pool.submit(scan_directory, backend.config, {}, str(self.library)).result()
                item = next(i for i in items if i["path"] == str(path))
                self.assertEqual((item["kind"], item["name"], item["total"]), ("manga", "Тест", 4))
                # После перезапуска кэш берётся из JSON.
                cache = MangaItem.GLOBAL_CACHE
                cache[str(path)] = json.loads(json.dumps(cache[str(path)]))
                manga = MangaItem(path)
                self.assertEqual(get_chapter_groups(manga), list(expected))
                self.assertEqual([get_first_page_of_chapter(manga, ch) for ch in expected],
                                 list(expected.values()))
                cover, _ = CoverProvider().requestImage(item["cover"].split("image://cover/")[1], QSize(80, 80))
                self.assertEqual(cover.size(), QSize(80, 48))
                reader = ReaderController(backend)
                reader.open_manga(manga, force_webtoon=False)
                try:
                    provider = PageProvider(reader)
                    sizes = pool.submit(_probe_sizes, manga, 4)
                    for i, color in enumerate(("red", "green", "blue", "yellow")):
                        image, size = pool.submit(provider.requestImage, f"{reader.gen}/{i}", QSize()).result()
                        self.assertEqual(sizes.result()[i], [size.width(), size.height()])
                        actual = image.pixelColor(20, 20).getRgb()
                        self.assertLess(max(abs(a - b) for a, b in zip(actual, QColor(color).getRgb())), 8)
                    self.assertEqual(reader.chapterName, "Том 2, глава 7.25")
                    reader.nextChapter()
                    self.assertEqual((reader.chapterName, reader.page), ("Том 2, глава 7.5", 2))
                    self.assertEqual(backend.config["progress"][str(path)], {"page": 2, "total": 4})
                finally:
                    reader.close_reader()

    def test_interrupted_export_keeps_original(self):
        self.save_page("Ch_001/1.jpg", "green")
        bad = self.save_page("Ch_002/2.jpg", "red")
        bad.write_bytes(b"<html>not an image</html>")
        for fmt in ("EPUB", "PDF"):
            with self.subTest(fmt=fmt):
                out = self.library / f"original.{fmt}"
                out.write_bytes(b"old book")
                part = out.with_suffix(out.suffix + ".part")
                part.write_bytes(b"other download")
                with self.assertRaisesRegex(RuntimeError, r"2.jpg"):
                    export_book(self.source, out, "Test", fmt)
                calls = iter((False, True))
                with self.assertRaises(ExportCancelled):
                    export_book(self.source, out, "Test", fmt, should_stop=lambda: next(calls))
                self.assertEqual(out.read_bytes(), b"old book")
                self.assertEqual(part.read_bytes(), b"other download")
                self.assertTrue(bad.exists())
                self.assertFalse(list(self.library.glob(".kirsh-export-*")))

    def test_reexport_refreshes_library_and_chapter_cache(self):
        for fmt in ("EPUB", "PDF"):
            with self.subTest(fmt=fmt):
                path = self.library / f"book.{fmt}"
                self.save_page("Ch_002/1.png", "green")
                export_book(self.source, path, "Book", fmt)
                self.assertEqual(len(MangaItem(path).pages), 1)
                extra = self.save_page("Ch_001/1.png", "blue")
                export_book(self.source, path, "Book", fmt)
                self.assertEqual(get_chapter_groups(MangaItem(path)), ["Глава 1", "Глава 2"])
                extra.unlink()

    def test_epub_uses_spine_including_repeated_pages(self):
        path = self.library / "test.epub"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("META-INF/container.xml", '<container><rootfile full-path="Book/main.opf"/></container>')
            z.writestr("Book/main.opf", """
                <package><manifest>
                    <item id="a" href="1.gif" media-type="image/gif"/>
                    <item id="b" href="pages/p.xhtml" media-type="application/xhtml+xml"/>
                </manifest><spine><itemref idref="b"/><itemref idref="a"/><itemref idref="b"/></spine></package>""")
            z.writestr("Book/pages/p.xhtml", '<svg xmlns:xlink="urn:xlink"><image xlink:href="../2%20b.png"/></svg>')
            z.writestr("Book/1.gif", b"gif")
            z.writestr("Book/2 b.png", b"png")
        self.assertEqual(MangaItem(path).pages, ["Book/2 b.png", "Book/1.gif", "Book/2 b.png"])

    def test_fractional_chapters_in_cbz_and_folders(self):
        chapters = ["7", "7.25", "7.5", "10"]
        path = self.library / "test.cbz"
        with zipfile.ZipFile(path, "w") as archive:
            for name in reversed(chapters):
                page = self.save_page(f"vol1/{name}/1.png", "green")
                archive.write(page, f"vol1/{name}/001.png")
            archive.write(page, "vol2/7/001.png")
        manga = MangaItem(path)
        self.assertEqual(get_chapter_groups(manga), ["vol1/7", "7.25", "7.5", "10", "vol2/7"])
        self.assertEqual(get_first_page_of_chapter(manga, "vol2/7"), 4)
        vol = self.source / "vol1"
        self.assertEqual([name for name, _ in classify_volume_folder(vol)], chapters)
        self.assertEqual(next_sibling(str(vol / "7"), str(self.source)), str(vol / "7.25"))

    def test_long_webtoon_page_in_pdf(self):
        self.save_page("Ch_001/1.png", "red", size=(32, 30000))
        path = self.library / "webtoon.pdf"
        export_book(self.source, path, "Webtoon", "PDF")
        manga = MangaItem(path)
        try:
            page = QImage.fromData(manga.get_page_data(0))
            self.assertEqual(page.size(), QSize(*manga.get_page_size(0)))
            self.assertGreater(page.pixelColor(page.width() // 2, page.height() - 10).red(), 240)
        finally:
            manga.close_archive()
