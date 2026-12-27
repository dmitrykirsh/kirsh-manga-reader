"""Автономные проверки чтения MintManga. Все адреса, сеансы и страницы — фикстуры."""
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, call, patch
from urllib.parse import urlparse

from PyQt6.QtCore import QBuffer, QIODevice
from PyQt6.QtGui import QImage

from group_downloader import GroupDownloadThread, MINT_HOST


ORIGIN = "https://" + MINT_HOST
BOOK = ORIGIN + "/demo"
FIRST = BOOK + "/vol1/1?mtr=true&d=fresh%2B1"
SECOND = BOOK + "/vol1/2.5?d=fresh%2B2&mtr=true"
CATALOG = b"""
    <div class="py-1">Demo</div>
    <div class="chapters">
      <a class="chapter-link" href="/demo/vol1/2.5">Two</a>
      <a class="chapter-link" href="/demo/vol1/1?d=outdated">One</a>
    </div>
"""


class MintReaderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "library"
        self.archive = self.root / "Demo" / "vol1.cbz"
        for guard in (patch.dict(os.environ, LOCALAPPDATA=tmp.name), patch("time.sleep"),
                      patch("requests.Session.request", side_effect=AssertionError("network")),
                      patch("browser_driver.launch_authenticated_browser", side_effect=AssertionError("browser"))):
            guard.start()
            self.addCleanup(guard.stop)

        self.loader = GroupDownloadThread(BOOK, str(self.root), "CBZ (архив)")
        self.loader.edge_only = True
        self.loader.session.get = Mock(return_value=Mock(url=BOOK, status_code=200, content=CATALOG))
        self.loader._wait_for_auth = Mock(return_value=False)
        self.loader.wait_before_retry = Mock()
        self.loader._cookies_file.write_text(json.dumps([
            {"name": "JSESSIONID", "value": "current", "domain": MINT_HOST, "httpOnly": True},
            {"name": "remember_me", "value": "login", "domain": ".mintmanga.one", "secure": True},
        ]))
        self.errors, self.warnings, self.done = [], [], []
        self.loader.error.connect(self.errors.append)
        self.loader.warning.connect(self.warnings.append)
        self.loader.downloaded.connect(lambda title, path: self.done.append(title))

        self.links = [FIRST, SECOND]
        self.scripts = {
            FIRST: """rm_h.readerInit(info, [['https://img.example/', '', "first.png"]], false);""",
            SECOND: """rm_h.readerInit(info, [['https://img.example/', '', "second.png"]], false);""",
        }
        self.redirects = {}
        self.driver = self.reader()
        self.launch = self.patched("browser_driver.launch_headless_browser", return_value=self.driver)
        self.get_image = self.patched("group_downloader.requests.get",
                                       return_value=Mock(status_code=200, content=self.png()))

    def patched(self, target, **kwargs):
        guard = patch(target, **kwargs)
        self.addCleanup(guard.stop)
        return guard.start()

    @staticmethod
    def png():
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image = QImage(10, 10, QImage.Format.Format_RGB888)
        image.fill(42)
        assert image.save(buffer, "PNG")
        return bytes(buffer.data())

    def reader(self):
        driver = Mock(current_url="about:blank", window_handles=["isolated"])

        def navigate(url):
            target = self.redirects.get(url, url)
            if isinstance(target, Exception):
                raise target
            driver.current_url = target

        def script(source, *args):
            # Не привязываемся к реализации ожидания обновлённых ссылок в JS.
            if driver.current_url == BOOK:
                return self.links
            if "responseStatus" in source:
                return 200
            return self.scripts[driver.current_url]

        link = Mock()
        link.click.side_effect = lambda: navigate(ORIGIN + "/list")
        driver.find_elements.return_value = [link]
        driver.get.side_effect = navigate
        driver.execute_script.side_effect = script
        return driver

    def assert_closed(self):
        self.driver.quit.assert_called_once_with()
        self.assertIsNone(self.loader._reader)
        self.assertFalse(self.loader._mint_chapters)
        self.assertFalse(list(self.root.glob(".kirsh-*")))

    def test_refreshed_links_and_one_browser_for_two_chapters(self):
        # Второй сайт с тем же путём не должен заменить ссылку самой MintManga.
        self.links.append("https://external.example/demo/vol1/1?d=foreign")
        self.loader.run()
        self.assertEqual(self.errors, [])
        self.assertEqual(self.warnings, [])
        self.assertEqual(self.done, ["Demo"])
        self.launch.assert_called_once_with(edge_only=True)
        chapters = [c.args[0] for c in self.driver.get.call_args_list if "/vol1/" in c.args[0]]
        self.assertEqual(chapters, [FIRST, SECOND])
        self.assertEqual([c.args[0] for c in self.get_image.call_args_list],
                         ["https://img.example/first.png", "https://img.example/second.png"])
        with zipfile.ZipFile(self.archive) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(z.namelist(), ["Глава 1/001.png", "Глава 2.5/001.png"])
        self.assert_closed()

    def test_session_replacement_and_host_only_browser_cookies(self):
        self.loader.session.cookies.set("stale", "first-login", domain=MINT_HOST)
        cookies = json.loads(self.loader._cookies_file.read_text())
        cookies += [
            {"name": "remember_me", "value": "expired", "expiry": 1, "domain": MINT_HOST},
            {"name": "JSESSIONID", "value": "expired-import", "expirationDate": "1.5"},
            {"name": "JSESSIONID", "value": "bad-date", "expiry": "not a date"},
            {"name": "JSESSIONID", "value": "portal", "domain": "3.grouple.co"},
            {"name": "remember_me", "value": "mirror", "domain": "web.usagi.one"},
            {"name": "__ddg1_", "value": "excluded"},
            {"name": "_ym_uid", "value": "excluded"},
            {"name": "theme", "value": "dark"},
        ]
        self.loader._cookies_file.write_text(json.dumps(cookies))
        self.loader.run()
        self.assertEqual(self.errors, [])
        self.assertEqual(self.loader.session.cookies.get_dict(domain=MINT_HOST),
                         {"JSESSIONID": "current", "remember_me": "login", "theme": "dark"})
        self.assertEqual(self.driver.add_cookie.call_args_list, [
            call({"name": "JSESSIONID", "value": "current", "httpOnly": True}),
            call({"name": "remember_me", "value": "login", "secure": True}),
        ])
        for image_request in self.get_image.call_args_list:
            self.assertNotIn("cookies", image_request.kwargs)
            self.assertNotIn("cookie", {key.lower() for key in image_request.kwargs["headers"]})
        self.assert_closed()

    def test_redirect_from_catalog_cannot_receive_session(self):
        self.redirects[ORIGIN + "/list"] = "https://2.mintmanga.one.example/list"
        self.loader.run()
        self.assertTrue(self.errors)
        self.driver.add_cookie.assert_not_called()
        self.get_image.assert_not_called()
        self.assertFalse(self.archive.exists())
        self.assert_closed()

    def test_chapter_redirect_to_unrelated_login_is_not_accepted(self):
        self.redirects[FIRST] = "https://external.example/internal/auth/login"
        self.loader.run()
        self.assertTrue(self.errors)
        self.loader._wait_for_auth.assert_not_called()
        self.get_image.assert_not_called()
        self.assertNotIn(call(SECOND), self.driver.get.call_args_list)
        self.assertFalse(self.archive.exists())
        self.assert_closed()

    def test_missing_refreshed_chapter_does_not_use_stale_http_href(self):
        self.links = [SECOND]
        self.loader.chapter_filter = {"start": 1, "end": 1}
        self.loader.run()
        self.assertTrue(self.errors)
        self.assertFalse(any("/vol1/" in urlparse(c.args[0]).path for c in self.driver.get.call_args_list))
        self.get_image.assert_not_called()
        self.assert_closed()

    def test_wait_for_browser_to_finish_updating_links(self):
        self.loader.chapter_filter = {"start": 1, "end": 1}
        self.links = []
        self.loader.wait_before_retry.side_effect = lambda _: self.links.append(FIRST)
        self.loader.run()
        self.assertEqual(self.done, ["Demo"])
        self.loader.wait_before_retry.assert_called_once()
        self.assertIn(call(FIRST), self.driver.get.call_args_list)
        self.assert_closed()

    def test_group_login_restarts_reader_with_new_session_and_links(self):
        self.loader.chapter_filter = {"start": 1, "end": 1}
        self.redirects[FIRST] = "https://3.grouple.co/internal/auth/login"
        refreshed = BOOK + "/vol1/1?d=after-login"
        self.scripts[refreshed] = self.scripts[FIRST]
        second = self.reader()
        self.launch.side_effect = [self.driver, second]

        def reauthenticate():
            self.driver.quit.assert_called_once_with()
            self.loader._apply_cookies([{"name": "JSESSIONID", "value": "renewed"}])
            self.links = [refreshed]
            return True

        self.loader._wait_for_auth.side_effect = reauthenticate
        self.loader.run()
        self.assertEqual(self.errors, [])
        self.assertEqual(self.done, ["Demo"])
        self.loader._wait_for_auth.assert_called_once_with()
        second.add_cookie.assert_called_once_with({"name": "JSESSIONID", "value": "renewed"})
        self.assertIn(call(refreshed), second.get.call_args_list)
        self.assertNotIn(call(FIRST), second.get.call_args_list)
        second.quit.assert_called_once_with()
        self.assert_closed()

    def test_browser_failure_keeps_first_completed_chapter(self):
        self.redirects[SECOND] = RuntimeError("browser closed")
        with self.assertLogs(level="WARNING"):
            self.loader.run()
        self.assertTrue(self.warnings)
        self.assertEqual(self.done, ["Demo"])
        with zipfile.ZipFile(self.archive) as z:
            self.assertEqual(z.namelist(), ["Глава 1/001.png"])
        self.assert_closed()

    def test_placeholder_among_pages_preserves_existing_volume(self):
        self.archive.parent.mkdir(parents=True)
        with zipfile.ZipFile(self.archive, "w") as z:
            z.writestr("Глава 1/001.png", self.png())
        previous = self.archive.read_bytes()
        self.loader.chapter_filter = {"start": 1, "end": 1}
        self.scripts[FIRST] = """rm_h.readerInit(info, [
            ['https://img.example/', '', "first.png"],
            ['', '', "/static/deleted1.png?t=5", 600, 800, '']
        ], false);"""
        self.loader.run()
        self.assertTrue(self.errors)
        self.assertFalse(self.done)
        self.get_image.assert_not_called()
        self.assertEqual(self.archive.read_bytes(), previous)
        self.assert_closed()

    def test_cancellation_closes_reader_before_image_requests(self):
        self.driver.add_cookie.side_effect = lambda _: self.loader.request_cancel()
        self.loader.run()
        self.assertFalse(self.errors)
        self.assertFalse(self.done)
        self.get_image.assert_not_called()
        self.assertFalse(self.archive.exists())
        self.assert_closed()
