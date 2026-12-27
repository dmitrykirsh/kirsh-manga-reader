"""Проверки Com-X с изолированным хранилищем и подставным браузером."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import requests

from comx_downloader import ComXDownloadThread, ComXPageError, check_comx_response
from site_search import search_comx


HOME = "https://com-x.life/"
LOGIN = {"name": "dle_user_id", "value": "42", "domain": ".com-x.life", "path": "/"}
SESSION = {"name": "PHPSESSID", "value": "session", "domain": "com-x.life"}
OLD = [
    dict(LOGIN, name="__guard_a"),
    dict(LOGIN, name="analytics"),
    dict(LOGIN, domain="com-x.life.invalid"),
    dict(LOGIN, domain="other.com-x.life"),
    dict(LOGIN, name="dle_password", expiry=1),
    dict(LOGIN, expiry="bad"),
    dict(LOGIN, expiry=0),
    dict(LOGIN, name=[]),
    None,
]


class ComXAccessTests(unittest.TestCase):
    def test_mail_login_in_new_tab_after_closing_original(self):
        from selenium.common.exceptions import NoSuchWindowException
        from unittest.mock import PropertyMock

        self.browser.execute_script.return_value = 200
        self.browser.window_handles = ["site", "mail"]
        current = [HOME]
        self.browser.switch_to.window.side_effect = lambda handle: current.__setitem__(
            0, HOME if handle == "site" else "https://mail.example/")
        self.browser.get_cookies.return_value = [LOGIN, SESSION]
        urls = iter([HOME, NoSuchWindowException()])

        def url():
            result = next(urls, current[0])
            if isinstance(result, Exception):
                raise result
            return result

        with patch.object(type(self.browser), "current_url", new_callable=PropertyMock, create=True) as location, \
                patch("browser_driver.launch_authenticated_browser", return_value=(self.browser, "Edge")):
            location.side_effect = url
            self.assertTrue(self.loader.auth_via_browser())
        self.assertEqual(self.browser.switch_to.window.call_args_list, [call("mail"), call("site")])
        self.browser.get_cookies.assert_called_once_with()
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8")), [LOGIN, SESSION])
        self.browser.quit.assert_called_once()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for guard in (patch.dict(os.environ, LOCALAPPDATA=temp.name),
                      patch("requests.Session.send", side_effect=AssertionError("network"))):
            guard.start()
            self.addCleanup(guard.stop)
        self.loader = ComXDownloadThread(HOME + "31-book.html", temp.name)
        self.file = Path(temp.name) / "KirshMangaReader" / "comx_cookies.json"
        self.file.parent.mkdir(exist_ok=True)
        self.browser = Mock(current_url=HOME, title="Com-X")

    def test_intermediate_document_can_finish_without_another_request(self):
        self.browser.current_url = HOME + "_c?params=hidden"
        self.browser.title = "404 Not Found"

        def navigate(_):
            self.browser.current_url = HOME + "31-book.html"
            self.browser.title = "Book"
            self.browser.execute_script.return_value = 200

        check_comx_response(self.browser, wait=navigate)
        self.browser.get.assert_not_called()
        self.browser.refresh.assert_not_called()

    def test_stalled_intermediate_document_has_specific_error(self):
        self.browser.current_url = HOME + "_c?params=hidden"
        self.browser.title = "404 Not Found"
        wait = Mock()
        with self.assertRaisesRegex(ComXPageError, "проверку браузера.*HTTP 404") as error:
            check_comx_response(self.browser, wait=wait)
        self.assertNotIn("hidden", str(error.exception))
        self.assertEqual(wait.call_count, 20)
        self.browser.get.assert_not_called()
        self.browser.refresh.assert_not_called()

    def test_ordinary_failure_rejected_immediately(self):
        wait = Mock()
        for code, path in [("403 Forbidden", "_c"), ("404 Not Found", "31-book.html")]:
            self.browser.current_url = HOME + path
            self.browser.title = code
            with self.assertRaisesRegex(ComXPageError, "HTTP " + code[:3]):
                check_comx_response(self.browser, wait=wait)
        wait.assert_not_called()
        self.browser.execute_script.assert_not_called()

    def test_search_uses_edge_and_restores_only_login_for_this_domain(self):
        self.file.write_text(json.dumps(OLD + [LOGIN, SESSION]), encoding="utf-8")
        self.browser.execute_script.side_effect = [200, 200, True, [{"url": "/31-book.html", "title": "Book"}]]
        with patch("browser_driver.launch_headless_browser", return_value=self.browser) as launch:
            result = search_comx("Book", edge_only=True)
        launch.assert_called_once_with(edge_only=True)
        self.assertEqual(self.browser.add_cookie.call_args_list, [call(LOGIN), call(SESSION)])
        self.assertEqual(self.browser.get.call_args_list, [
            call(HOME), call(HOME + "index.php?do=search&subaction=search&story=Book")
        ])
        self.assertEqual(result[0]["url"], HOME + "31-book.html")
        self.browser.quit.assert_called_once()

    def test_search_with_no_valid_login_does_not_visit_home(self):
        self.file.write_text(json.dumps(OLD + [SESSION]), encoding="utf-8")
        self.browser.execute_script.side_effect = [200, True, []]
        with patch("browser_driver.launch_headless_browser", return_value=self.browser):
            self.assertEqual(search_comx("Book"), [])
        self.browser.get.assert_called_once_with(HOME + "index.php?do=search&subaction=search&story=Book")
        self.browser.add_cookie.assert_not_called()

    def test_failed_or_foreign_landing_does_not_restore_cookies_or_request_search(self):
        self.file.write_text(json.dumps([LOGIN]), encoding="utf-8")
        for url in (HOME, "https://other.invalid/"):
            browser = Mock(current_url=url, title="403 Forbidden")
            with patch("browser_driver.launch_headless_browser", return_value=browser):
                with self.assertRaises(ComXPageError):
                    search_comx("Book")
            browser.get.assert_called_once_with(HOME)
            browser.add_cookie.assert_not_called()
            browser.quit.assert_called_once()

    def test_auth_and_session_filter_cookies(self):
        self.browser.get_cookies.return_value = OLD + [LOGIN, SESSION]
        self.browser.execute_script.return_value = 200
        with patch("browser_driver.launch_authenticated_browser", return_value=(self.browser, "Edge")):
            self.assertTrue(self.loader.auth_via_browser())
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8")), [LOGIN, SESSION])
        self.browser.execute_script.return_value = "browser"
        self.loader._sync_session(self.browser)
        self.assertEqual(self.loader.session.cookies.get_dict(), {"dle_user_id": "42", "PHPSESSID": "session"})
        for url in ("http://com-x.life/", "https://img.example/"):
            req = self.loader.session.prepare_request(requests.Request("GET", url))
            self.assertNotIn("Cookie", req.headers)


if __name__ == "__main__":
    unittest.main()
