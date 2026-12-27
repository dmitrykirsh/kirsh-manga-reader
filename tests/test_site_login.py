"""Проверки входа и выбора домена без запуска браузера и сети."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PyQt6.QtCore import QObject
from selenium.common.exceptions import NoSuchWindowException, TimeoutException, WebDriverException

from app.ui import downloads
import browser_driver
from comx_downloader import ComXDownloadThread, check_comx_response
from mangahub_downloader import HUB_HOSTS, hub_cookie_path


class LoginTests(unittest.TestCase):
    def test_comx_book_link_never_imports_email_login_or_query(self):
        book = "https://com-x.life/3184-spider-man-chelovek-pauk-read.html"
        with patch("app.ui.downloads.QApplication.clipboard") as clipboard:
            for other in ("https://com-x.life/?login=one-time", "https://com-x.life/login/temporary",
                          "https://com-x.life/index.php?auth=temporary", "https://www.com-x.life/auth.html"):
                clipboard.return_value.text.return_value = other
                self.assertEqual(self.controller.clipboardLink(), "")
                self.assertEqual(self.controller.comxBookLink(other), "")
            clipboard.return_value.text.return_value = book + "?link=sample#fragment"
            self.assertEqual(self.controller.clipboardLink(), book)
            self.assertEqual(self.controller.comxBookLink(book.replace("life/", "life.example/")), "")

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.folder = Path(self.dir.name)
        self.backend = QObject()
        self.controller = downloads.DownloadController(self.backend)

    def test_error_page_stops_login_without_reading_token(self):
        browser = Mock(current_url="https://mangalib.me/auth/oauth/redirect/vkontakte?intent=login",
                       title="Код ошибки 1020 - MangaLIB")
        with self.assertRaisesRegex(downloads.MangaLibLoginError, "1020"):
            downloads._wait_for_mangalib_login(browser)
        browser.execute_script.assert_not_called()

    def test_explicit_edge_login_never_launches_chrome(self):
        with patch.object(browser_driver, "_launch_chrome") as chrome, \
                patch.object(browser_driver, "_launch_edge") as edge:
            driver, name = browser_driver.launch_authenticated_browser(edge_only=True)
            self.assertIs(driver, edge.return_value)
            self.assertEqual(name, "Edge")
            chrome.assert_not_called()
        with patch.object(self.controller, "_auth_mangalib") as start:
            self.controller.startAuth("MangaLib", "mangalib.org", True)
            self.controller.set("authBusy", True)
            self.controller.startAuth("MangaLib", "mangalib.org", True)
            start.assert_called_once_with(edge_only=True, preferred="mangalib.org")

    def test_explicit_mirror_or_temporary_site_error(self):
        browser = Mock()
        browser.execute_script.side_effect = [502, 200]
        downloads._open_mangalib(browser, "not-mangalib.example")
        self.assertEqual([x.args[0] for x in browser.get.call_args_list],
                         ["https://mangalib.me/", "https://mangalib.org/"])
        browser = Mock()
        browser.get.side_effect = [TimeoutException(), None]
        browser.execute_script.return_value = 200
        downloads._open_mangalib(browser, "mangalib.org")
        self.assertEqual([x.args[0] for x in browser.get.call_args_list],
                         ["https://mangalib.org/", "https://mangalib.me/"])

    def test_login_no_host_switch_on_denial_or_certificate_failure(self):
        browser = Mock()
        browser.execute_script.return_value = 403
        downloads._open_mangalib(browser)
        browser.get.assert_called_once_with("https://mangalib.me/")
        browser = Mock()
        browser.get.side_effect = WebDriverException("net::ERR_CERT_INVALID")
        with self.assertRaises(WebDriverException):
            downloads._open_mangalib(browser)
        browser.get.assert_called_once()

    def test_edge_choice_for_each_downloader(self):
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.folder)}):
            for site, host in [("MangaHub.ru","inkyhub.one"), ("ReadManga/MintManga","2.mintmanga.one"),
                               ("MangaBuff","mangabuff.ru"), ("Com-X.life","com-x.life")]:
                with self.subTest(site=site), patch.object(self.controller, "_run_auth") as run:
                    self.controller.startAuth(site, host, True)
                    self.assertTrue(run.call_args.args[0].edge_only)
                    loader = self.controller._make_loader(site, "https://" + host + "/", "", "", None)
                    self.assertTrue(loader.edge_only)
                    self.controller.set("authBusy", False)

    def test_search_uses_edge_only_for_comx_and_respects_later_choice(self):
        c = self.controller
        # Выполняем задания после обхода всего словаря, как при реальном
        # асинхронном поиске. Параметры каждого сайта должны сохраниться.
        with patch.dict(os.environ, LOCALAPPDATA=str(self.folder)), \
                patch.object(downloads, "DATA", self.folder), \
                patch.object(c, "_run_auth", side_effect=lambda loader, label, after: after()):
            c.startAuth("MangaBuff", "mangabuff.ru", True)
            for edge in (True, False):
                c.startAuth("Com-X.life", "com-x.life", edge)
                searchers = {site: (label, Mock(return_value=[{"title": site}]))
                             for site, (label, _) in downloads.site_search.SEARCHERS.items()}
                self.assertIn("Com-X.life", searchers)
                with self.subTest(edge=edge), patch.dict(downloads.site_search.SEARCHERS, searchers), \
                        patch.object(downloads, "run_async") as queue:
                    c.search("  Мне интересно  ")
                    self.assertTrue(c.searchBusy)
                    for task in reversed(queue.call_args_list):
                        work, done, _ = task.args
                        done(work(), None)
                    self.assertFalse(c.searchBusy)
                    self.assertEqual({row["site"] for row in c.searchResults}, set(searchers))
                    for site, (_, search) in searchers.items():
                        if site == "Com-X.life" and edge:
                            search.assert_called_once_with("Мне интересно", edge_only=True)
                        else:
                            search.assert_called_once_with("Мне интересно")

    @patch("comx_webview.available", return_value=False)
    def test_comx_status_rejects_expired_and_foreign_session(self, _available):
        with patch.object(downloads, "DATA", self.folder):
            path = self.folder / "comx_cookies.json"
            for domain, expiry, expected in ((".com-x.life", 4102444800, "ok"),
                                             (".com-x.life", 1, "error"),
                                             ("com-x.life.example", 4102444800, "error")):
                with self.subTest(domain=domain, expiry=expiry):
                    path.write_text(json.dumps([{"name": "dle_user_id", "domain": domain,
                                                 "value": "3", "expiry": expiry}]), encoding="utf-8")
                    self.controller.checkAuth("Com-X.life", "com-x.life")
                    self.assertEqual(self.controller.authStatus["kind"], expected)

    def test_import_mint_cookies_from_netscape_and_json(self):
        self.backend.toast = Mock()
        data = self.folder / "KirshMangaReader"
        saved = data / "group_cookies_2.mintmanga.one.json"
        source = self.folder / "cookies.txt"
        source.write_text("# Netscape HTTP Cookie File\n"
                          "#HttpOnly_.mintmanga.one\tTRUE\t/\tTRUE\t0\tremember_me\tsession\n"
                          "2.mintmanga.one\tFALSE\t/\tTRUE\t1\tJSESSIONID\texpired\n"
                          ".seimanga.me\tTRUE\t/\tTRUE\t0\tJSESSIONID\tother", encoding="utf-8")
        with patch.dict(os.environ, LOCALAPPDATA=str(self.folder)), patch.object(downloads, "DATA", data), \
                patch.object(downloads.QFileDialog, "getOpenFileName") as choose:
            choose.return_value = str(source), ""
            self.controller.importCookies("mintmanga.live")
            cookies = json.loads(saved.read_text(encoding="utf-8"))
            self.assertEqual([c["name"] for c in cookies], ["remember_me"])
            self.assertNotIn("expiry", cookies[0])  # ноль в cookies.txt означает текущий сеанс
            self.assertTrue(cookies[0]["secure"])
            self.assertEqual(self.controller.authStatus["kind"], "ok")

            source = self.folder / "cookies.json"
            choose.return_value = str(source), ""
            valid = {"domain": "2.mintmanga.one", "name": "JSESSIONID",
                     "value": "valid", "expirationDate": 4102444800.5}
            invalid = [dict(valid, domain="2.mintmanga.one.example"), dict(valid, expirationDate=1)]
            source.write_text(json.dumps([valid, *invalid]), encoding="utf-8")
            self.controller.importCookies("2.mintmanga.one")
            cookie, = json.loads(saved.read_text(encoding="utf-8"))
            self.assertEqual((cookie["name"], cookie["expiry"]), ("JSESSIONID", 4102444800))
            self.assertEqual(self.controller.authStatus["kind"], "ok")

            before = saved.read_bytes()
            source.write_text(json.dumps(invalid), encoding="utf-8")
            self.controller.importCookies("2.mintmanga.one")
            self.assertEqual(self.backend.toast.call_args.args[0], "error")
            self.assertEqual(saved.read_bytes(), before)

    def test_mint_settings_without_login_do_not_indicate_active_session(self):
        with patch.object(downloads, "DATA", self.folder):
            path = self.folder / "group_cookies_2.mintmanga.one.json"
            cookies = [{"name": "theme", "value": "dark"},
                       {"name": "remember_me", "value": "expired", "expiry": 1},
                       {"name": "JSESSIONID", "value": ""},
                       {"name": "JSESSIONID", "value": "other", "domain": ".seimanga.me"}]
            path.write_text(json.dumps(cookies), encoding="utf-8")
            self.controller.checkAuth("ReadManga/MintManga", "mintmanga.live")
            self.assertEqual(self.controller.authStatus["kind"], "info")
            self.assertIn("GroupLe", self.controller.authStatus["text"])
            cookies.append({"name": "JSESSIONID", "value": "current", "domain": ".mintmanga.one"})
            path.write_text(json.dumps(cookies), encoding="utf-8")
            self.controller.checkAuth("ReadManga/MintManga", "2.mintmanga.one")
            self.assertEqual(self.controller.authStatus["kind"], "ok")

    def test_import_only_cookies_matching_selected_domain(self):
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.folder)}):
            group = downloads.GroupDownloadThread("https://1.seimanga.me/", "")
            cookies = downloads.parse_cookie_file(
                ".seimanga.me\tTRUE\t/\tTRUE\t0\tlogin\tsample\n"
                "web.usagi.one\tFALSE\t/\tFALSE\t0\tother\tother")
            self.assertEqual([c["name"] for c in group._site_cookies(cookies, imported=True)], ["login"])
            foreign = downloads.parse_cookie_file('[{"name":"old","value":"1","domain":".mintmanga.live"}]')
            self.assertEqual(group._site_cookies(foreign, imported=True), [])

    def test_old_book_links_use_current_host_without_passing_query_or_cookie(self):
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.folder)}):
            for old, current in [("readmanga.live", "a.zazaza.me"), ("mintmanga.live", "2.mintmanga.one")]:
                url = f"https://{old}/book?ref=old#chapter"
                c = self.controller
                loader = c._make_loader(c.detect(url)["site"], url, "", "", None)
                self.assertEqual(loader.url, f"https://{current}/book")
                self.assertEqual(loader._cookies_file.name, f"group_cookies_{current}.json")
                self.assertEqual(c.groupDomain(old), current)

    def test_login_detects_connection_error_without_disclosing_parameters(self):
        browser = Mock(current_url="https://oauth.vk.com/authorize?code=private")
        browser.execute_script.return_value = True
        with self.assertRaisesRegex(downloads.MangaLibLoginError, "oauth.vk.com") as error:
            downloads._mangalib_login_step(browser)
        self.assertNotIn("private", str(error.exception))
        browser.execute_script.assert_called_once()

    def test_login_closing_browser_does_not_wait_for_timeout(self):
        browser = Mock(current_url="https://mangalib.org/", title="MangaLib")
        browser.execute_script.side_effect = NoSuchWindowException()
        with self.assertRaisesRegex(downloads.MangaLibLoginError, "закрылось"):
            downloads._wait_for_mangalib_login(browser)

    def test_login_token_only_accepted_on_mangalib(self):
        browser = Mock(title="MangaLib")
        for origin in ("https://mangalib.me.example", "http://mangalib.me", "https://mangalib.me:8000"):
            browser.current_url = origin
            self.assertIsNone(downloads._mangalib_login_step(browser))
        browser.execute_script.assert_not_called()
        browser.current_url = "https://id.vk.ru/"
        browser.execute_script.return_value = False
        self.assertIsNone(downloads._mangalib_login_step(browser))
        self.assertNotIn("localStorage", browser.execute_script.call_args.args[0])
        browser.current_url = "https://mangalib.org/ru"
        browser.execute_script.side_effect = [False, "fresh"]
        self.assertEqual(downloads._wait_for_mangalib_login(browser), "fresh")

    def test_rejected_status_follows_saved_token(self):
        with patch.object(downloads, "DATA", self.folder):
            settings = self.folder / "mangalib_token.json"
            settings.write_text(json.dumps({"token": "old"}))
            c = self.controller
            c.checkAuth("MangaLib", "")
            self.assertEqual(c.authStatus["kind"], "info")
            loader = c._make_loader("MangaLib", "https://hentailib.me/ru/manga/book", "", "", None)
            loader.session_rejected = True
            c._remember_rejected_token(loader)
            self.assertIn("401", c.authStatus["text"])
            settings.write_text(json.dumps({"token": "new"}))
            c.checkAuth("MangaLib", "")
            self.assertNotIn("401", c.authStatus["text"])

    def test_hub_hosts_and_separate_login_status(self):
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.folder)}):
            c = self.controller
            for name in HUB_HOSTS:
                self.assertEqual(c.detect(f"https://{name}/title/book")["site"], "MangaHub.ru")
                self.assertFalse(c.detect(f"https://{name}.example.org/title/book")["site"])
            path = hub_cookie_path("inkyhub.one")
            path.parent.mkdir(parents=True)
            path.write_text('[{"name":"session","value":"example"}]')
            c.checkAuth("MangaHub.ru", "inkyhub.one")
            self.assertEqual(c.authStatus["kind"], "ok")
            c.checkAuth("MangaHub.ru", "minthub.one")
            self.assertEqual(c.authStatus["kind"], "info")
            self.assertIn("minthub.one", c.authStatus["text"])

    def test_comx_empty_error_response_and_foreign_redirect(self):
        browser = Mock(current_url="https://com-x.life/", title="")
        browser.execute_script.return_value = 404
        with self.assertRaisesRegex(RuntimeError, "HTTP 404"):
            check_comx_response(browser)
        browser.current_url = "https://example.org/"
        loader = ComXDownloadThread("https://com-x.life/12-page.html", self.folder)
        loader._saved_cookies = [{"name": "dle_user_id", "value": "3"}]
        with self.assertRaisesRegex(RuntimeError, "другой сайт"):
            loader._restore_login(browser)
        browser.add_cookie.assert_not_called()

    def test_comx_auth_reports_site_error_and_preserves_saved_login(self):
        browser = Mock(current_url="https://com-x.life/", title="403 Forbidden")
        loader = ComXDownloadThread("https://com-x.life/", self.folder)
        loader._cookies_file = self.folder / "saved.json"
        loader._cookies_file.write_text("unchanged")
        with patch("browser_driver.launch_authenticated_browser", return_value=(browser, "test")):
            self.assertFalse(loader.auth_via_browser())
        self.assertIn("HTTP 403", loader.auth_error)
        self.assertEqual(loader._cookies_file.read_text(), "unchanged")
        browser.quit.assert_called_once()
        browser.get_cookies.assert_not_called()

    def test_comx_expired_login_is_not_active(self):
        self.assertFalse(ComXDownloadThread._has_login([
            {"domain": ".com-x.life", "name": "dle_user_id", "value": "3", "expiry": 1}]))


if __name__ == "__main__":
    unittest.main()
