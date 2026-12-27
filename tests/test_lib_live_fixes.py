"""Контракты HentaiLib, воспроизведённые локально без запросов к сервису."""
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import requests
from PyQt6.QtCore import QBuffer, QIODevice
from PyQt6.QtGui import QImage

from mangalib_downloader import MangaLibDownloadThread


def response(data=None, status=200):
    result = Mock(status_code=status)
    result.json.return_value = {"data": data}
    return result


class HentaiLibTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.loader = MangaLibDownloadThread(
            "https://hentailib.me/ru/manga/123--title", self.root,
            token="test-token", output_format="CBZ (архив)",
        )
        self.errors, self.warnings, self.downloads = [], [], []
        self.loader.error.connect(self.errors.append)
        self.loader.warning.connect(self.warnings.append)
        self.loader.downloaded.connect(lambda name, path: self.downloads.append(name))
        self.prefix = [
            response({"name": "Title"}),
            response({"imageServers": []}),
            response([{"volume": "1", "number": str(n)} for n in (1, 2, 3)]),
        ]

    def test_guest_404_does_not_prove_login_required(self):
        self.loader.token = ""
        self.loader._api_get = Mock(side_effect=self.prefix + [response(status=404)] * 3)
        with patch("mangalib_downloader.requests.get") as get, self.assertLogs(level="ERROR"):
            self.loader.run()
            get.assert_not_called()
        self.assertIn("404", self.errors[0])
        self.assertIn("Если глава доступна только после входа", self.errors[0])
        self.assertFalse(self.loader.session_rejected)
        self.assertEqual(self.loader._api_get.call_count, 6)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_stale_session_stops_after_first_404_without_reading_profile(self):
        self.loader._api_get = Mock(side_effect=self.prefix + [response(status=404)])
        denied = MagicMock(status_code=401)
        with patch("mangalib_downloader.requests.get") as get:
            get.return_value.__enter__.return_value = denied
            self.loader.run()
            get.assert_called_once_with("https://hapi.hentaicdn.org/api/auth/me",
                                        headers=self.loader._headers(), timeout=10,
                                        allow_redirects=False, stream=True)
            denied.json.assert_not_called()
        self.assertEqual(self.loader._api_get.call_count, 4)
        self.assertIn("Обновить токен", self.errors[0])
        self.assertIn("401", self.errors[0])
        self.assertTrue(self.loader.session_rejected)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_unavailable_chapters_do_not_imply_expired_session(self):
        for status in (200, None):
            with self.subTest(status=status), self.assertLogs(level="ERROR"):
                self.loader.session_status = Mock(return_value=status)
                self.loader._api_get = Mock(side_effect=self.prefix + [response(status=404)] * 3)
                self.loader.run()
                self.loader.session_status.assert_called_once()
                self.assertEqual(self.loader._api_get.call_count, 6)
                self.assertIn("404", self.errors[-1])
                self.assertNotIn("токен", self.errors[-1])
                self.assertFalse(self.loader.session_rejected)

    def test_connection_error_during_session_check_is_inconclusive(self):
        with patch("mangalib_downloader.requests.get", side_effect=requests.Timeout):
            self.assertIsNone(self.loader.session_status())

    def test_completed_chapter_is_saved_and_token_never_sent_to_image_host(self):
        self.loader._api_get = Mock(side_effect=self.prefix + [
            response({"pages": [{"url": "//manga/page"}]}),
            response(status=401),
        ])
        image = QImage(30, 40, QImage.Format.Format_RGB888)
        image.fill(0)
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        self.assertTrue(image.save(buf, "PNG"))
        raw = bytes(buf.data())
        with patch("mangalib_downloader.time.sleep"), patch("mangalib_downloader.requests.get") as get:
            get.return_value = Mock(status_code=200, headers={"content-type": "image/png"}, content=raw)
            self.loader.run()
            get.assert_called_once()
            self.assertEqual(get.call_args.args[0], "https://img3h.hentaicdn.org/manga/page")
            headers = get.call_args.kwargs["headers"]
            self.assertEqual(headers["Origin"], "https://hentailib.me")
            self.assertEqual(headers["Referer"], "https://hentailib.me/")
            self.assertNotIn("Authorization", headers)
        self.assertEqual(self.errors, [])
        self.assertEqual(self.downloads, ["Title"])
        self.assertTrue(self.loader.session_rejected)
        self.assertIn("1 из 3", self.warnings[0])
        with zipfile.ZipFile(self.root / "Title/vol1.cbz") as cbz:
            self.assertEqual(cbz.read("Глава 1/001.png"), raw)
