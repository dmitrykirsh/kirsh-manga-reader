import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PyQt6.QtCore import QObject

import comx_webview
from app.ui.downloads import DownloadController
from comx_downloader import ComXDownloadThread, ComXLoginRequired, ComXPageError


class ComXWebViewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.dl = ComXDownloadThread("https://com-x.life/123-book.html", tmp.name)
        self.dl.use_webview = True
        self.view = Mock(current_url=self.dl.url, title="Com-X")
        for guard in (patch("comx_webview.ComXView", return_value=self.view),
                      patch("comx_webview.available", return_value=True),
                      patch("comx_webview.profile_dir", return_value=self.folder),
                      patch("browser_driver.launch_authenticated_browser", side_effect=AssertionError),
                      patch("browser_driver.launch_headless_browser", side_effect=AssertionError)):
            guard.start()
            self.addCleanup(guard.stop)

    def test_autoclose_only_after_sign_in_without_exporting_session(self):
        self.view.signed_in.side_effect = [False, True]
        with patch.object(self.dl._cancel_event, "wait") as wait:
            self.assertTrue(self.dl.auth_via_browser())
        wait.assert_called_once()
        self.assertTrue(self.dl._auth_done.is_set())
        self.view.quit.assert_called_once()
        self.view.get_cookies.assert_not_called()
        self.assertTrue(self.dl._cookies_loaded)

    def test_view_closed_by_user_does_not_confirm_auth(self):
        self.dl._cookies_loaded = True
        self.view.get.side_effect = RuntimeError("Закрыто")
        with self.assertLogs(level="WARNING"):
            self.assertFalse(self.dl.auth_via_browser())
        self.assertFalse(self.dl._cookies_loaded)
        self.assertTrue(self.dl._auth_done.is_set())
        self.view.quit.assert_called_once()

    def test_list_and_number_normalization(self):
        self.view.execute_script.side_effect = [200, {"chapters": [
            {"id": 41, "posi": 2, "title": "# 2", "number": 7},
            {"id": 40, "posi": 1, "title": "# 1", "number": 6}]}]
        rows = self.dl.list_chapters()
        self.assertEqual([(r["key"], r["number"]) for r in rows], [("40", "1"), ("41", "2")])
        self.view.quit.assert_called_once()
        self.view.add_cookie.assert_not_called()

    def test_retry_sign_in_once_then_download_without_sending_cookies_to_cdn(self):
        def signed_in():
            self.dl._cookies_loaded = True
            self.dl._auth_done.set()

        self.dl.need_auth.connect(signed_in)
        self.view.signed_in.return_value = True
        self.view.execute_script.return_value = "Edge"
        self.dl.session.cookies.set("old", "example")
        with patch.object(self.dl, "_open_manga_page", side_effect=[
                ComXLoginRequired("HTTP 401"), (self.view, {"title": "Sample"})]) as open_page, \
                patch.object(self.dl, "_download_chapters") as download:
            self.dl._run_webview()
        self.assertEqual(open_page.call_count, 2)
        download.assert_called_once_with(self.view, {"title": "Sample"})
        self.assertFalse(self.dl.session.cookies)
        self.view.get_cookies.assert_not_called()
        self.view.quit.assert_called_once()

    def test_forbidden_does_not_start_auth_or_retry(self):
        self.view.get.side_effect = ComXPageError("HTTP 403")
        prompt = Mock()
        self.dl.need_auth.connect(prompt)
        with self.assertRaisesRegex(ComXPageError, "403"):
            self.dl._run_webview()
        prompt.assert_not_called()
        self.view.quit.assert_called_once()

    def test_directory_alone_is_not_proof_of_login(self):
        backend = QObject()
        ctl = DownloadController(backend)
        ctl.checkAuth("Com-X.life", "com-x.life")
        self.assertEqual(ctl.authStatus["kind"], "info")
        ctl._comx_verified = True
        ctl.checkAuth("Com-X.life", "com-x.life")
        self.assertEqual(ctl.authStatus["kind"], "ok")
        self.assertTrue(ctl._make_loader("Com-X.life", self.dl.url, self.folder, "CBZ", None).use_webview)
