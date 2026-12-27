"""Офлайн-проверки гостевого чтения, входа и адресов страниц сети ReadManga."""
import os
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from PyQt6.QtCore import QBuffer, QIODevice
from PyQt6.QtGui import QImage

from group_downloader import ChapterUnavailable, GroupDownloadThread, group_login_domain, is_group_domain


class GroupFixesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "library"
        for guard in (patch.dict(os.environ, LOCALAPPDATA=tmp.name), patch("time.sleep"),
                      patch("requests.Session.request", side_effect=AssertionError("network"))):
            guard.start()
            self.addCleanup(guard.stop)

        self.url = "https://1.selfmanga.live/kot_grisha"
        self.loader = GroupDownloadThread(self.url, str(self.root), "CBZ (архив)")
        self.errors = []
        self.loader.error.connect(self.errors.append)
        self.catalog = Mock(url=self.url, status_code=200, content=b"""
            <div class="py-1">Cat</div>
            <div class="chapters"><a href="/kot_grisha/vol1/1" class="chapter-link">1</a></div>
        """)
        self.chapter = Mock(url=self.url + "/vol1/1", status_code=200, text="""
            rm_h.readerInit(chapterInfo, [
                ['https://sm.one-way.work/', '', "001.png?t=5&u=1&h=test", 8, 8, ''],
                ['https://sm.one-way.work/', '', "002.png?t=6&u=1&h=test", 8, 8, '']
            ], false);
        """)
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        image = QImage(8, 8, QImage.Format.Format_RGB888)
        image.fill(42)
        self.assertTrue(image.save(buf, "PNG"))
        self.image = Mock(status_code=200, content=bytes(buf.data()))

    def test_public_chapter_without_login_or_cookie_forwarding(self):
        self.assertTrue(is_group_domain("1.selfmanga.live"))
        self.assertFalse(is_group_domain("1.selfmanga.live.example.com"))
        self.loader._wait_for_auth = Mock(side_effect=AssertionError("unexpected login"))
        self.loader.session.cookies.set("session", "local", domain="1.selfmanga.live")
        self.loader.session.get = Mock(side_effect=[self.catalog, self.chapter])
        with patch("group_downloader.requests.get", return_value=self.image) as get:
            self.loader.run()
        self.assertEqual(self.errors, [])
        self.loader._wait_for_auth.assert_not_called()
        self.assertEqual([call.args[0] for call in get.call_args_list],
                         ["https://sm.one-way.work/001.png", "https://sm.one-way.work/002.png"])
        for call in get.call_args_list:
            self.assertNotIn("cookies", call.kwargs)
            headers = {k.lower(): v for k, v in call.kwargs["headers"].items()}
            self.assertEqual(headers["referer"], "https://1.selfmanga.live/")
            self.assertNotIn("authorization", headers)
            self.assertNotIn("cookie", headers)
        with zipfile.ZipFile(self.root / "Cat/vol1.cbz") as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(archive.namelist(), ["Глава 1/001.png", "Глава 1/002.png"])

    def test_site_requests_login_once_during_download(self):
        locked = Mock(url=self.chapter.url, status_code=401)
        self.loader.session.get = Mock(side_effect=[self.catalog, locked, self.chapter])
        self.loader._wait_for_auth = Mock(return_value=True)
        with patch("group_downloader.requests.get", return_value=self.image):
            self.loader.run()
        self.loader._wait_for_auth.assert_called_once_with()
        self.assertEqual(self.errors, [])
        self.assertTrue((self.root / "Cat/vol1.cbz").is_file())

    def test_chapter_listing_does_not_open_browser(self):
        self.loader.session.get = Mock(return_value=Mock(url=self.url, status_code=401))
        self.loader._wait_for_auth = Mock(side_effect=AssertionError("unexpected login"))
        with self.assertRaisesRegex(ChapterUnavailable, "войдите"):
            self.loader.list_chapters()
        self.loader._wait_for_auth.assert_not_called()

    def test_group_portal_redirect_requests_login_but_rejects_foreign_site(self):
        locked = Mock(url="https://3.grouple.co/internal/auth/login", status_code=200)
        self.loader.session.get = Mock(side_effect=[locked, self.catalog])
        self.loader._wait_for_auth = Mock(return_value=True)
        self.loader.get_chapter_links(allow_auth=True)
        self.loader._wait_for_auth.assert_called_once_with()
        self.assertEqual(self.loader.links, ["/kot_grisha/vol1/1"])
        locked.url = "https://3.grouple.co.example.net/internal/auth/login"
        self.loader.session.get = Mock(return_value=locked)
        with self.assertRaisesRegex(ChapterUnavailable, "за пределы"):
            self.loader.list_chapters()

    def test_legacy_login_aliases_do_not_transfer_session_data(self):
        self.assertEqual(group_login_domain("ReadManga.live"), "a.zazaza.me")
        self.assertEqual(group_login_domain("mintmanga.live"), "2.mintmanga.one")
        self.assertEqual(group_login_domain("1.seimanga.me"), "1.seimanga.me")
        loader = GroupDownloadThread("https://2.mintmanga.one/", "")
        self.assertEqual(loader.headers['referer'], "https://2.mintmanga.one/list")
        self.assertFalse(loader._site_cookies([
            {"domain": "mintmanga.live", "name": "session", "value": "legacy"}
        ]))

    def test_portal_navigation_and_auth_cookie_scope(self):
        for domain, path in (("2.mintmanga.one", "/list"), ("web.usagi.one", "/")):
            with self.subTest(domain=domain):
                loader = GroupDownloadThread("https://" + domain, "")
                loader.edge_only = True
                driver = Mock(window_handles=["main"], current_url="https://3.grouple.co/")
                portal_link, login_button, profile = Mock(), Mock(), Mock()
                portal_link.click.side_effect = lambda: setattr(driver, "current_url", "https://" + domain + path)
                login_button.click.side_effect = lambda: setattr(driver, "current_url",
                                                                "https://3.grouple.co/internal/auth/login")

                def elements(by, selector):
                    if "data-ui-view-show" in selector:
                        return []
                    if "data-ui-view-hide" in selector:
                        return [profile]
                    if 'href="/internal/auth"' in selector:
                        return [login_button]
                    self.assertIn("https://" + domain + path, selector)
                    return [portal_link]

                driver.find_elements.side_effect = elements
                driver.get_cookies.return_value = [
                    {"domain": domain, "name": "session", "value": "ok"},
                    {"domain": "3.grouple.co", "name": "portal", "value": "ignored"},
                    {"domain": "accounts.example", "name": "provider", "value": "ignored"},
                ]
                with patch("browser_driver.launch_authenticated_browser", return_value=(driver, "Edge")) as launch:
                    with patch("group_downloader.time.sleep", side_effect=lambda _: setattr(
                            driver, "current_url", "https://" + domain + path)):
                        self.assertTrue(loader.auth_via_browser())
                launch.assert_called_once_with(edge_only=True)
                driver.get.assert_called_once_with("https://3.grouple.co/")
                portal_link.click.assert_called_once()
                login_button.click.assert_called_once()
                driver.quit.assert_called_once()
                self.assertEqual(json.loads(loader._cookies_file.read_text()), [driver.get_cookies.return_value[0]])

    def test_browser_close_during_external_login_never_saves_provider_cookies(self):
        driver = Mock(current_url="https://accounts.example/login")
        driver.window_handles = ["main"]
        self.loader._cookies_file.write_text("[]")
        ticks = iter([["main"], []])

        def clock_tick(_):
            self.loader.confirm_manual_auth()
            driver.window_handles = next(ticks)

        with patch("browser_driver.launch_authenticated_browser", return_value=(driver, "Edge")):
            with patch("group_downloader.time.sleep", side_effect=clock_tick):
                self.assertFalse(self.loader.auth_via_browser())
        driver.get.assert_called_once_with("https://1.selfmanga.live/internal/auth")
        driver.get_cookies.assert_not_called()
        driver.quit.assert_called_once()
        self.assertEqual(self.loader._cookies_file.read_text(), "[]")
        self.assertFalse(self.loader._cookies_loaded)
        self.assertFalse(self.errors)

    def test_collapsed_portal_menu_and_new_login_tab(self):
        loader = GroupDownloadThread("https://web.usagi.one/", "")
        driver = Mock(window_handles=["portal"], current_url="https://3.grouple.co/")
        toggle, portal_link, sign_in = Mock(), Mock(), Mock()
        portal_link.is_displayed.side_effect = lambda: toggle.click.called
        portal_link.get_attribute.return_value = "_blank"
        portal_link.click.side_effect = lambda: driver.window_handles.append("catalog")
        driver.switch_to.window.side_effect = lambda _: setattr(driver, "current_url", "https://web.usagi.one/")
        driver.find_elements.side_effect = [[portal_link], [toggle], [portal_link], [sign_in]]
        loader._open_login(driver)
        toggle.click.assert_called_once()
        portal_link.click.assert_called_once()
        driver.switch_to.window.assert_called_once_with("catalog")
        sign_in.click.assert_called_once()

    def test_visible_guest_panel_prevents_false_positive_login(self):
        driver = Mock(current_url="https://1.selfmanga.live/", window_handles=["main"])
        driver.find_elements.return_value = [Mock()]
        with patch("browser_driver.launch_authenticated_browser", return_value=(driver, "Edge")):
            with patch("group_downloader.time.sleep", side_effect=lambda _: self.loader.confirm_manual_auth()):
                self.assertFalse(self.loader.auth_via_browser())
        driver.get_cookies.assert_not_called()
        driver.quit.assert_called_once()
        self.assertFalse(self.loader._cookies_file.exists())

    def test_manual_confirmation_does_not_save_cookies_on_error_page(self):
        driver = Mock(current_url="https://1.selfmanga.live/error", window_handles=["main"])
        driver.find_elements.return_value = []
        with patch("browser_driver.launch_authenticated_browser", return_value=(driver, "Edge")):
            with patch("group_downloader.time.sleep", side_effect=lambda _: self.loader.confirm_manual_auth()):
                self.assertFalse(self.loader.auth_via_browser())
        driver.get_cookies.assert_not_called()
        self.assertFalse(self.loader._cookies_file.exists())

    def test_follow_mirror_uses_its_own_saved_session(self):
        self.catalog.url = "https://a.zazaza.me/kot_grisha"
        self.loader.session.get = Mock(return_value=self.catalog)
        local = self.loader._cookies_file_for("a.zazaza.me")
        local.write_text('[{"name":"session","value":"mirror"}]')
        self.loader.list_chapters()
        self.assertEqual(self.loader.domain, "a.zazaza.me")
        self.assertEqual(self.loader.session.cookies.get("session", domain="a.zazaza.me"), "mirror")
        self.assertIsNone(self.loader.session.cookies.get("session", domain="1.selfmanga.live"))

    def test_http_403_no_retries_or_empty_file(self):
        self.loader.session.get = Mock(side_effect=[self.catalog, self.chapter])
        with patch("group_downloader.requests.get", return_value=Mock(status_code=403)) as get:
            self.loader.run()
        self.assertEqual(get.call_count, 1)
        self.assertIn("HTTP 403", self.errors[0])
        self.assertFalse(list(self.root.iterdir()))

    def test_reader_keeps_other_cdn_parameters_and_uses_public_page(self):
        source = """rm_h.readerInit(chapterInfo, [
            ['https://sei.one-way.work/', '', "page1.png?t=test", 8, 8, ''],
            ['https://img.example/', '', "page2.png?t=test", 8, 8, ''],
            ['https://sei.one-way.work/', '', "page3.png", 8, 8, '/public/page3.png'],
            ['https://not-one-way.work/', '', "page4.png?t=test"]
        ], false);"""
        self.assertEqual(self.loader._page_urls(source, self.url), [
            "https://sei.one-way.work/page1.png", "https://img.example/page2.png?t=test",
            "https://1.selfmanga.live/public/page3.png", "https://not-one-way.work/page4.png?t=test",
        ])

    def test_placeholder_is_not_an_image_to_download(self):
        self.chapter.status_code = 404
        self.chapter.text = """rm_h.readerInit(chapterInfo, [
            ['','',"/static/deleted1.png?t=1",600,800,'']
        ], false);"""
        self.loader.session.get = Mock(side_effect=[self.catalog, self.chapter])
        with patch("group_downloader.requests.get") as get:
            self.loader.run()
        get.assert_not_called()
        self.assertIn("заглушки", self.errors[0])
        self.assertFalse(list(self.root.iterdir()))
