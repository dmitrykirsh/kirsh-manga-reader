"""Локальные CBZ/PDF из диалога импорта Com-X."""

import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication

from app import book_import
from app.book_import import import_download
from app.cache import COVER_CACHE
from app.models import MangaItem
from book_export import export_book


class BookImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.folder = Path(work.name)
        self.library = self.folder / "library"
        self.library.mkdir()
        self.page = self.folder / "001.png"
        img = QImage(64, 96, QImage.Format.Format_RGB888)
        img.fill(0xFF6622)
        self.assertTrue(img.save(str(self.page)))
        self.source = self.folder / "Тест.CBZ"
        with zipfile.ZipFile(self.source, "w") as archive:
            archive.write(self.page, "1/001.png")
            archive.writestr("ComicInfo.xml", b"metadata")

    def test_copy_and_duplicate_leave_original_and_books_intact(self):
        original = self.source.read_bytes()
        existing = self.library / self.source.name
        existing.write_bytes(b"already here")
        for i in (2, 3):
            target = import_download(str(self.source), str(self.library))
            self.assertEqual(target, str(self.library / f"Тест ({i}).CBZ"))
            self.assertEqual(Path(target).read_bytes(), original)
        self.assertEqual(existing.read_bytes(), b"already here")
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(len(list(self.library.iterdir())), 3)

    def test_nested_book_is_validated_in_place_even_with_stale_cover(self):
        target = self.library / "series" / "vol.cbz"
        target.parent.mkdir()
        target.write_bytes(self.source.read_bytes())
        self.assertEqual(import_download(target, self.library), str(target))
        self.assertEqual(list(self.library.iterdir()), [target.parent])
        MangaItem.GLOBAL_CACHE[str(target)] = ["1/001.png"]
        COVER_CACHE[str(target)] = self.page.read_bytes()
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr("1/001.png", b"broken")
        with self.assertRaisesRegex(ValueError, "первую страницу"):
            import_download(target, self.library)
        self.assertTrue(target.is_file())

    def test_pdf_renders_only_cover(self):
        second = self.folder / "002.png"
        second.write_bytes(self.page.read_bytes())
        source = self.folder / "Тест.pdf"
        export_book(self.folder, source, "Тест", "PDF")
        render = MangaItem._render_pdf_page
        with patch.object(MangaItem, "_render_pdf_page", autospec=True, side_effect=render) as pages:
            target = import_download(source, self.library)
        self.assertEqual([call.args[1] for call in pages.call_args_list], [0])
        self.assertEqual(Path(target).read_bytes(), source.read_bytes())
        self.assertEqual(len(MangaItem(target).pages), 2)

    def test_unsupported_empty_and_corrupt_files_are_not_published(self):
        for name in ("bad.pdf", "bad.cbz", "book.epub", "archive.zip", "empty.cbz", "crc.cbz"):
            with self.subTest(name=name):
                source = self.folder / name
                if name == "empty.cbz":
                    with zipfile.ZipFile(source, "w") as z:
                        z.writestr("ComicInfo.xml", b"only metadata")
                elif name == "crc.cbz":
                    source.write_bytes(self.source.read_bytes().replace(b"metadata", b"damaged!"))
                else:
                    source.write_bytes(b"<html>Unfinished</html>")
                with self.assertRaises(ValueError):
                    import_download(source, self.library)
                self.assertTrue(source.is_file())
                self.assertEqual(list(self.library.iterdir()), [])

    def test_bomb_is_rejected_before_decompression(self):
        with zipfile.ZipFile(self.source, "a", compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr("002.png", bytes(2 * 1024 * 1024))
        with patch.object(zipfile.ZipFile, "open") as read:
            with self.assertRaisesRegex(ValueError, "сжатия"):
                import_download(self.source, self.library)
            read.assert_not_called()
        self.assertEqual(list(self.library.iterdir()), [])

    def test_cancellation_and_write_failure_leave_no_partial_book(self):
        original = self.source.read_bytes()
        with patch.object(book_import, "_CHUNK", 64):
            states = iter((False, False, True))
            with self.assertRaises(InterruptedError):
                import_download(self.source, self.library, lambda: next(states))
        with patch.object(book_import, "_validate", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                import_download(self.source, self.library)
        self.assertEqual(list(self.library.iterdir()), [])
        self.assertEqual(self.source.read_bytes(), original)
