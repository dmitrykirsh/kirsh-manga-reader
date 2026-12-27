"""Автономные проверки поиска, обложек и загрузки Com-X без браузера и сети."""
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import requests
from bs4 import BeautifulSoup
from PyQt6.QtCore import QBuffer, QIODevice, QSize
from PyQt6.QtGui import QImage

import browser_driver
import site_search
from app.ui.network import RemoteImageProvider, qml_image_url
from comx_downloader import ComXDownloadThread, is_comx_url


def png():
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    image = QImage(10, 20, QImage.Format.Format_RGB32)
    image.fill(0xff12aabb)
    assert image.save(buf, "PNG")
    return bytes(buf.data())


class SearchTests(unittest.TestCase):
    @patch("site_search.requests.get")
    def test_api_search_covers(self, get):
        get.return_value.json.return_value = {"data": [
            {"slug_url": "1-book", "rus_name": "  Два   слова ", "name": "Two",
             "cover": {"thumbnail": "//cover.imglib.info/img.jpg"}}
        ]}
        result, = site_search.search_mangalib("два")
        self.assertEqual(result["title"], "Два слова")
        self.assertEqual(result["cover"], "https://cover.imglib.info/img.jpg")
        self.assertEqual(result["url"], "https://mangalib.me/ru/manga/1-book")
        get.return_value.json.return_value = [{"slug": "one", "release": 2025, "image": "/one.jpg"}]
        result, = site_search.search_mangabuff("one")
        self.assertEqual(result["cover"], "https://mangabuff.ru/one.jpg")
        self.assertEqual(result["subtitle"], "2025")

    @patch("site_search.requests.get")
    def test_readmanga_mirror_and_external_links(self, get):
        response = Mock(url="https://web.usagi.one/search/suggestion")
        response.json.return_value = {"suggestions": [
            {"link": "one", "thumbnail": "/one.jpg", "value": "One"},
            {"link": "//mintmanga.live/two", "value": "Two"},
            {"link": "/film", "elementId": {"type": "VIDEO"}},
            {"link": "//readmanga.live.example.org/three"},
            {"link": "https://readmanga.live@example.org/four"},
            {"link": "file:///local"}
        ]}
        get.side_effect = [requests.Timeout(), response]
        items = site_search.search_readmanga("one")
        self.assertEqual([x["url"] for x in items], ["https://web.usagi.one/one", "https://mintmanga.live/two"])
        self.assertEqual(items[0]["cover"], "https://web.usagi.one/one.jpg")

    @patch("site_search.hub_search_page")
    def test_mangahub_lazy_image_and_duplicate(self, fetch):
        html = """
          <div class="item-slide">
            <a href="/title/one" class="fw-medium">One</a>
            <img src="/placeholder.png" data-src="/covers/one.jpg">
          </div>
          <div class="item-slide"><a href="https://minthub.one/title/one">One</a></div>
          <div class="item-slide"><a href="https://minthub.one.invalid/title/two">Two</a></div>
        """
        fetch.return_value = BeautifulSoup(html, "html.parser"), "https://minthub.one"
        result, = site_search.search_mangahub("one")
        self.assertEqual(result["url"], "https://minthub.one/title/one")
        self.assertEqual(result["cover"], "https://minthub.one/covers/one.jpg")

    @patch("browser_driver.launch_headless_browser")
    def test_comx_forbidden_closes_browser_immediately(self, launch):
        driver = launch.return_value
        driver.title = "403 Forbidden"
        driver.current_url = "https://com-x.life/31-book.html"
        loader = ComXDownloadThread(driver.current_url, "")
        loader._load_cookies = Mock(return_value=False)
        for action in (lambda: site_search.search_comx("Book"), loader.list_chapters):
            with self.assertRaisesRegex(RuntimeError, "403"):
                action()
        self.assertEqual(driver.quit.call_count, 2)
        driver.execute_script.assert_not_called()

    @patch("browser_driver.launch_headless_browser")
    def test_comx_browser_cleanup_and_host(self, launch):
        driver = launch.return_value
        driver.current_url = "https://com-x.life/index.php"
        driver.execute_script.side_effect = [200, True, [
            {"url": "/31-book.html", "title": " Book ", "cover": "//img.test/x.webp"},
            {"url": "https://com-x.life.example.org/title"},
        ]]
        item, = site_search.search_comx("A&B")
        self.assertEqual(item["url"], "https://com-x.life/31-book.html")
        self.assertEqual(item["cover"], "https://img.test/x.webp")
        self.assertIn("A%26B", driver.get.call_args.args[0])
        driver.quit.assert_called_once()
        driver.get.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            site_search.search_comx("A&B")
        self.assertEqual(driver.quit.call_count, 2)
        for url in ("file:///x", "https://u@com-x.life/x", "https://com-x.life:123/x", "https://[bad"):
            self.assertFalse(is_comx_url(url))

    def test_edge_fallback(self):
        with patch.object(browser_driver, "_launch_chrome", side_effect=RuntimeError()), \
                patch.object(browser_driver, "_launch_edge") as edge:
            self.assertIs(browser_driver.launch_headless_browser(), edge.return_value)
            edge.assert_called_once_with(True)

    @patch("app.ui.network.requests.get")
    def test_cover_provider_limits_headers_and_cache(self, get):
        provider = RemoteImageProvider()
        raw = png()
        get.return_value.__enter__.return_value.iter_content.return_value = [raw]
        url = "https://cover.imglib.info/one%20book.jpg?x=3&y=4"
        key = qml_image_url(url).removeprefix("image://remote/")
        image, size = provider.requestImage(key, QSize(5, 10))
        self.assertFalse(image.isNull())
        self.assertEqual(size, QSize(5, 10))
        self.assertEqual(provider._fetch(url), raw)
        get.assert_called_once()
        self.assertEqual(get.call_args.args[0], url)
        self.assertEqual(get.call_args.kwargs["headers"]["Referer"], "https://mangalib.me/")
        provider.MAX_IMAGE_BYTES = len(raw) - 1
        with self.assertRaises(ValueError):
            provider._fetch("https://cover.imglib.info/large.jpg")
        for value in ("file:///local", "image://remote/x", "https://[bad", "https://user@imglib.info/x"):
            self.assertEqual(qml_image_url(value), "")


class ComXTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.url = "https://com-x.life/31-book.html"
        self.loader = ComXDownloadThread(self.url, str(self.root), "CBZ (архив)")
        self.loader._cookies_file = self.root / "cookies.json"
        self.data = {"title": "Book", "chapters": [
            {"posi": "10", "id": 110, "title": "# 10", "number": 7},
            {"posi": "2", "id": 102, "title": "Глава 2,5", "number": 7}
        ]}
        self.driver = MagicMock(current_url=self.url)
        self.driver.execute_script.return_value = "mock browser"
        self.loader._load_cookies = Mock(return_value=True)
        self.loader._open_manga_page = Mock(return_value=(self.driver, self.data))
        self.loader._request_manifest = Mock(side_effect=lambda _, __, ids: {
            "chapters": [{"chapter_id": i, "pages": [f"/{i}.png"]} for i in ids]
        })
        self.loader._download_page = Mock(return_value=png())
        self.loader._commit = Mock()
        self.errors, self.completed, self.warnings = [], [], []
        self.loader.error.connect(self.errors.append)
        self.loader.warning.connect(self.warnings.append)
        self.loader.downloaded.connect(lambda _, path: self.completed.append(path))

    def test_list_numbers_order_and_browser_close(self):
        self.driver.execute_script.return_value = self.data
        with patch("browser_driver.launch_headless_browser", return_value=self.driver):
            items = self.loader.list_chapters()
        self.assertEqual([(i["key"], i["number"]) for i in items], [("102", "2.5"), ("110", "10")])
        self.assertEqual(items[0]["label"], "Глава 2.5")
        self.driver.quit.assert_called_once()

    @patch("browser_driver.launch_authenticated_browser")
    def test_browser_closed_while_logging_in(self, launch):
        launch.return_value = (self.driver, "Mock")
        self.driver.get_cookies.side_effect = RuntimeError("no such window")
        self.loader._load_cookies.return_value = False
        self.loader.need_auth.connect(self.loader.auth_via_browser)
        self.loader.run()
        self.driver.quit.assert_called_once()
        self.assertTrue(self.errors)
        self.assertFalse(self.loader._cookies_file.exists())
        self.loader._open_manga_page.assert_not_called()

    def test_blocked_download_never_requests_pages(self):
        self.data["bulkdl"] = {"blocked": True, "blocked_note": "Лимит"}
        self.loader.run()
        self.assertIn("Лимит", self.errors[0])
        self.loader._request_manifest.assert_not_called()
        self.loader._commit.assert_not_called()
        self.assertFalse(list(self.root.iterdir()))

    def test_resume_uses_archive_and_preserves_unrelated_files(self):
        unrelated = self.root / "Book" / "Notes"
        unrelated.mkdir(parents=True)
        (unrelated / "keep.txt").write_text("keep")
        archive = self.root / "Book.cbz"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("Ch_002/001.png", png())
        self.loader.run()
        self.assertEqual(self.errors, [])
        self.loader._request_manifest.assert_called_once_with(self.driver, "31", [110])
        self.loader._commit.assert_called_once_with(self.driver, [110])
        self.assertEqual(self.completed, [str(archive)])
        self.assertEqual((unrelated / "keep.txt").read_text(), "keep")
        with zipfile.ZipFile(archive) as zf:
            self.assertEqual(sorted(zf.namelist()), ["Ch_002/001.png", "Ch_010/001.png"])
        self.loader.run()
        self.loader._request_manifest.assert_called_once()

    def test_failed_page_not_committed(self):
        self.loader._download_page.side_effect = [png(), b"<html>not an image</html>"]
        self.loader.run()
        self.assertTrue(self.warnings)
        self.loader._commit.assert_called_once_with(self.driver, [102])
        with zipfile.ZipFile(self.root / "Book.cbz") as zf:
            self.assertEqual(zf.namelist(), ["Ch_002/001.png"])

    def test_cancellation_keeps_completed_chapters_only(self):
        def page(url):
            if url == "/110.png":
                self.loader.request_cancel()
            return png()

        self.loader._download_page.side_effect = page
        self.loader.run()
        self.assertEqual(self.errors, [])
        self.assertEqual(self.completed, [])
        self.loader._commit.assert_called_once_with(self.driver, [102])
        self.driver.quit.assert_called_once()
        self.assertTrue((self.root / "Book" / "Ch_002" / "001.png").is_file())
        self.assertFalse((self.root / "Book" / "Ch_010").exists())
        self.assertFalse(list(self.root.glob(".kirsh-*")))

    def test_existing_folder_not_deleted_on_single_chapter_export(self):
        folder = self.root / "Book" / "Ch_002"
        folder.mkdir(parents=True)
        (folder / "001.png").write_bytes(png())
        self.loader.chapter_filter = {"start": 2.5, "end": 2.5}
        self.loader.run()
        self.assertEqual(self.errors, [])
        self.loader._request_manifest.assert_not_called()
        self.assertTrue((folder / "001.png").exists())
        with zipfile.ZipFile(self.root / "Book.cbz") as zf:
            self.assertEqual(zf.namelist(), ["Ch_002/001.png"])

    def test_invalid_title_cannot_touch_parent(self):
        self.data["title"] = ".."
        self.loader.run()
        self.assertTrue(self.errors)
        self.loader._request_manifest.assert_not_called()

    def test_scoped_cookies(self):
        cookies = [{"name": "dle_user_id", "domain": ".com-x.life", "value": "123"}]
        self.loader._cookies_file.write_text(json.dumps(cookies))
        self.assertTrue(ComXDownloadThread._load_cookies(self.loader))
        self.driver.get_cookies.return_value = cookies
        self.loader._sync_session(self.driver)
        request = requests.Request("GET", "https://cdn.example.org/page.png")
        self.assertNotIn("Cookie", self.loader.session.prepare_request(request).headers)
        same_site = requests.Request("GET", self.url)
        self.assertEqual(self.loader.session.prepare_request(same_site).headers["Cookie"], "dle_user_id=123")


if __name__ == "__main__":
    unittest.main()
