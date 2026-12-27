"""Проверки загрузчиков на локальных HTML/JSON и временной библиотеке."""
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from PyQt6.QtCore import QBuffer, QIODevice
from PyQt6.QtGui import QImage

from download_base import BaseDownloadThread, DownloadCancelled
from group_downloader import GroupDownloadThread, is_group_domain
from mangabuff_downloader import MangaBuffDownloadThread
from mangahub_downloader import MangaHubDownloadThread
from mangalib_downloader import MangaLibDownloadThread


def response(text="", status=200, data=None, image=None):
    headers = {"content-type": "image/png"} if image else {}
    resp = Mock(status_code=status, text=text, content=image or text.encode(), headers=headers, url=None)
    resp.json.return_value = data
    return resp


class DownloadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "library"
        self.root.mkdir()
        for guard in (patch.dict(os.environ, LOCALAPPDATA=temp.name), patch("time.sleep"),
                      patch("requests.Session.request", side_effect=AssertionError("network"))):
            guard.start()
            self.addCleanup(guard.stop)

        image = QImage(10, 10, QImage.Format.Format_RGB888)
        image.fill(42)
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        self.assertTrue(image.save(buf, "PNG"))
        self.png = bytes(buf.data())

    def test_select_chapters(self):
        loader = BaseDownloadThread("", self.root, chapter_filter={"start": 7.5, "end": 8})
        chapters = ["7", "7,5", "8", "экстра", "nan", "9"]
        self.assertEqual(loader.filter_chapters(chapters, str), ["7,5", "8"])
        loader.chapter_filter = {"keys": ["экстра", "7"]}
        self.assertEqual(loader.filter_chapters(chapters, str, str), ["7", "экстра"])

    def test_safe_paths(self):
        loader = BaseDownloadThread("", self.root)
        for title in ("..", ".", "  ... ", ""):
            with self.assertRaises(ValueError):
                loader.output_path(title)
        for title in ("../comic", r"C:\books\file", "CON", "LPT2.txt", "a. ", "manga: title"):
            path = loader.output_path(title)
            self.assertEqual(path.parent, self.root)
            path.mkdir()

    def test_cbz_merge_keeps_other_chapters_and_metadata_without_filter(self):
        loader = BaseDownloadThread("", self.root)
        cbz = self.root / "vol1.cbz"
        with zipfile.ZipFile(cbz, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("1/001.jpg", b"old")
            z.writestr("2/001.jpg", b"obsolete")
            z.writestr("2/notes.txt", b"notes")
            z.writestr("ComicInfo.xml", b"xml")
        chapter = self.root / "2"
        chapter.mkdir()
        (chapter / "10.png").write_bytes(b"ten")
        (chapter / "2.png").write_bytes(b"two")
        (chapter / "notes.txt").write_bytes(b"local")
        loader.pack_chapters_to_cbz(cbz, [chapter], lambda f: f.name)
        with zipfile.ZipFile(cbz) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(z.read("1/001.jpg"), b"old")
            self.assertEqual(z.read("2/001.png"), b"two")
            self.assertEqual(z.read("2/002.png"), b"ten")
            self.assertNotIn("2/001.jpg", z.namelist())
            self.assertEqual(z.read("2/notes.txt"), b"notes")
            self.assertEqual(z.read("ComicInfo.xml"), b"xml")
        self.assertEqual((chapter / "notes.txt").read_bytes(), b"local")

    def test_repeat_download_replaces_numbered_page_and_can_roll_back(self):
        loader = self.buff_loader(chapter_filter={"start": 7.5, "end": 7.5})
        folder = self.root / "Title/vol1/7.5"
        folder.mkdir(parents=True)
        old = folder / "001.jpg"
        old.write_bytes(b"old")
        notes = folder / "notes.txt"
        notes.write_text("notes")
        # Имя новой страницы занято каталогом. Публикация должна откатиться.
        conflict = folder / "001.png"
        conflict.mkdir()
        with self.assertLogs(level="ERROR"):
            loader.run()
        self.assertEqual(old.read_bytes(), b"old")
        conflict.rmdir()
        loader.run()
        self.assertFalse(old.exists())
        self.assertEqual(conflict.read_bytes(), self.png)
        self.assertEqual(notes.read_text(), "notes")
        self.assertFalse(any(self.root.rglob(".kirsh-*")))

    def test_auth_window_closed_stops_download_immediately(self):
        loader = GroupDownloadThread("https://readmanga.live/title", self.root)
        loader.session.get = Mock(return_value=response(status=401))
        loader._auth_via_browser = Mock(return_value=False)
        loader.need_auth.connect(loader.auth_via_browser)
        errors = []
        loader.error.connect(errors.append)
        loader.run()
        self.assertEqual(errors, ["Вход в ReadManga не выполнен."])

    def test_cbz_corruption_and_cancellation_preserve_sources(self):
        loader = BaseDownloadThread("", self.root)
        cbz = self.root / "vol.cbz"
        cbz.write_bytes(b"broken")
        chapter = self.root / "1"
        chapter.mkdir()
        page = chapter / "1.png"
        page.write_bytes(self.png)
        with self.assertRaises(zipfile.BadZipFile):
            loader.pack_chapters_to_cbz(cbz, [chapter], lambda f: f.name)
        self.assertEqual(cbz.read_bytes(), b"broken")
        with zipfile.ZipFile(cbz, "w") as z:
            z.writestr("2/001.png", self.png)
        original = cbz.read_bytes()
        loader.request_cancel()
        with self.assertRaises(DownloadCancelled):
            loader.pack_chapters_to_cbz(cbz, [chapter], lambda f: f.name)
        self.assertEqual(cbz.read_bytes(), original)
        self.assertEqual(page.read_bytes(), self.png)
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def buff_loader(self, **kwargs):
        loader = MangaBuffDownloadThread("https://mangabuff.ru/manga/title", self.root, **kwargs)
        html = """
            <h1>Title</h1><div class="manga" data-id="32"></div>
            <meta name="csrf-token" content="csrf"><a class="load-chapters-trigger"></a>
            <a class="chapters__item" href="/manga/title/1/8">8</a>
        """
        extra = """
            <a class="chapters__item" href="/manga/title/1/8">8</a>
            <a class="chapters__item" href="/manga/title/1/7.5">7.5</a>
        """
        loader.session.post = Mock(return_value=response(data={"content": extra}))

        def get(url, **kwargs):
            if url.endswith("/title"):
                return response(html)
            if url.endswith("/7.5"):
                return response('<div class="reader__item"><img data-src="//img.test/page.png"></div>')
            if url.endswith("/8"):
                return response('<div class="reader__item"><img src="/1.png"><img src="/2.png"></div>')
            if url.endswith("2.png"):
                return response("<html>error</html>")
            return response(image=self.png)

        loader.session.get = Mock(side_effect=get)
        return loader

    def test_mangabuff_partial_chapter_never_overwrites_archive_or_folder(self):
        loader = self.buff_loader(output_format="CBZ (архив)")
        self.assertEqual([ch["number"] for ch in loader.list_chapters()], ["7.5", "8"])
        previous = self.root / "Title" / "vol1" / "8" / "001.png"
        previous.parent.mkdir(parents=True)
        previous.write_bytes(b"previous")
        cbz = self.root / "Title" / "vol1.cbz"
        with zipfile.ZipFile(cbz, "w") as z:
            z.writestr("Глава 8/001.png", b"original")
        warnings, done = [], []
        loader.warning.connect(warnings.append)
        loader.downloaded.connect(lambda name, path: done.append(path))
        loader.run()
        self.assertEqual(done, [str(cbz.parent)])
        self.assertIn("1/2", warnings[0])
        self.assertEqual(previous.read_bytes(), b"previous")
        with zipfile.ZipFile(cbz) as z:
            self.assertEqual(z.read("Глава 8/001.png"), b"original")
            self.assertEqual(z.read("Глава 7.5/001.png"), self.png)
        self.assertFalse(any(self.root.glob(".kirsh-*")))

    def test_mangabuff_failure_or_cancellation_preserves_library(self):
        previous = self.root / "Title" / "vol1" / "8" / "001.png"
        previous.parent.mkdir(parents=True)
        previous.write_bytes(b"previous")
        for cancel in (False, True):
            loader = self.buff_loader(chapter_filter={"start": 8, "end": 8})
            events = []
            loader.error.connect(lambda msg: events.append("error"))
            loader.downloaded.connect(lambda name, path: events.append("done"))
            if cancel:
                loader.progress.connect(lambda *_: loader.request_cancel())
            loader.run()
            self.assertEqual(events, [] if cancel else ["error"])
            self.assertEqual(previous.read_bytes(), b"previous")
            self.assertFalse(any(self.root.glob(".kirsh-*")))

    def test_mangalib_select_key_and_fallback_image_host(self):
        loader = MangaLibDownloadThread("https://mangalib.me/ru/manga/title", self.root,
                                        chapter_filter={"keys": ["2|7.5"]})
        loader._api_get = Mock(side_effect=[
            response(data={"data": {"name": "Title"}}),
            response(data={"data": {"imageServers": [
                {"url": "https://bad.test/", "site_ids": [1], "id": "download"},
                {"url": "https://ok.test/", "site_ids": ["1"], "id": "main"}]}}),
            response(data={"data": [{"volume": 1, "number": 7.5}, {"volume": 2, "number": 7.5}]}),
            response(data={"data": {"pages": [{"url": "//manga/a"}, {"url": "/b"}]}}),
        ])
        with patch("mangalib_downloader.requests.get", side_effect=[
            response("no image"), response(image=self.png), response(image=self.png)
        ]) as get:
            loader.run()
            self.assertEqual([args.args[0] for args in get.call_args_list],
                             ["https://bad.test/manga/a", "https://ok.test/manga/a", "https://ok.test/b"])
        self.assertEqual((self.root / "Title/vol2/7.5/002.png").read_bytes(), self.png)
        self.assertFalse((self.root / "Title/vol1").exists())

    def test_mangahub_number_and_extra(self):
        loader = MangaHubDownloadThread("https://mangahub.ru/title/title", self.root,
                                        output_format="CBZ (архив)", chapter_filter={"keys": ["43"]})
        html = """<meta charset="utf-8">
            <div data-item-number="99"><bookmark-progress item-id="43"></bookmark-progress>
            <a href="/read/43">Том 2. Глава 7,5 — экстра</a></div>
            <div data-item-number="98"><bookmark-progress item-id="42"></bookmark-progress>
            <a href="/read/42">Том 2. Глава 7.5</a></div>"""
        loader.session.get = Mock(side_effect=[
            response(html), response('<h1 class="mb-1">Title</h1>'), response(html),
            response('<reader-scan><img src="//img.test/1.png"></reader-scan>')])
        self.assertEqual([ch["number"] for ch in loader.list_chapters()], ["7.5", "7.5"])
        paths = []
        loader.downloaded.connect(lambda name, path: paths.append(path))
        with patch("mangahub_downloader.requests.get", return_value=response(image=self.png)):
            loader.run()
        self.assertEqual(paths, [str(self.root / "Title.cbz")])
        with zipfile.ZipFile(paths[0]) as z:
            self.assertEqual(z.namelist(), ["vol2/7.5_43/001.png"])

    def test_readmanga_mirrors_and_chapter_paths(self):
        self.assertTrue(is_group_domain("2.mintmanga.one"))
        self.assertFalse(is_group_domain("readmanga.live.example.com"))
        self.assertFalse(is_group_domain("notreadmanga.live"))
        self.assertEqual(GroupDownloadThread._parse_vol_chapter(
            "https://a.zazaza.me/title/vol1/7.5?x=1#pages"), ("1", "7.5"))
        self.assertEqual(GroupDownloadThread._parse_vol_chapter("/title/8"), ("0", "8"))

    def test_readmanga_selected_chapter_with_retry(self):
        url = "https://readmanga.live/title"
        loader = GroupDownloadThread(url, self.root, chapter_filter={"start": 2, "end": 2},
                                     output_format="CBZ (архив)")
        loader._load_cookies = Mock(return_value=True)
        main = response("""
            <div class="py-1">Title</div><div class="chapters">
            <a class="chapter-link" href="/title/vol1/2">2</a>
            <a class="chapter-link" href="/title/vol1/1">1</a></div>""")
        main.url = url
        chapter = response("""rm_h.readerInit([['https://img.test/','',"1.png?x=3"]]);""")
        loader.session.get = Mock(side_effect=[main, chapter])
        with patch("group_downloader.requests.get", side_effect=[response(status=429), response(image=self.png)]):
            loader.run()
        self.assertEqual(loader.session.get.call_args.args[0], url + "/vol1/2")
        with zipfile.ZipFile(self.root / "Title/vol1.cbz") as z:
            self.assertEqual(z.namelist(), ["Глава 2/001.png"])

    def test_readmanga_rejects_partly_deleted_chapter(self):
        url = "https://a.zazaza.me/title"
        loader = GroupDownloadThread(url, self.root, output_format="CBZ (архив)")
        loader._load_cookies = Mock(return_value=True)
        main = response('<div class="py-1">Title</div><div class="chapters">'
                        '<a class="chapter-link" href="/title/vol1/2">2</a></div>')
        main.url = url
        chapter = response("""rm_h.readerInit(chapterInfo, [['https://img.test/','',"1.png"],
                              ['','',"/static/deleted1.png?t=2",600,800, '']], false);""", status=404)
        loader.session.get = Mock(side_effect=[main, chapter])
        errors = []
        loader.error.connect(errors.append)
        loader.run()
        self.assertIn("сайт вернул заглушки", errors[0])
        self.assertFalse(list(self.root.iterdir()))
