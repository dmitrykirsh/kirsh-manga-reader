"""Сбои общих API MangaLib, HentaiLib и SlashLib без доступа к сети."""
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, call, patch

import requests

from download_base import DownloadCancelled
from mangalib_downloader import MangaLibDownloadThread


def reply(data=None, status=200, **headers):
    resp = Mock(status_code=status, headers=headers)
    resp.json.return_value = {"data": data}
    return resp


class LibTransientTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.loader = MangaLibDownloadThread(
            "https://hentailib.me/ru/manga/123--title", self.root, output_format="CBZ (архив)"
        )
        self.errors, self.warnings, self.downloads = [], [], []
        self.loader.error.connect(self.errors.append)
        self.loader.warning.connect(self.warnings.append)
        self.loader.downloaded.connect(lambda name, path: self.downloads.append(name))
        self.loader.wait_before_retry = Mock()
        stub = patch("mangalib_downloader.requests.get")
        self.get = stub.start()
        self.addCleanup(stub.stop)
        self.chapters = reply([{"volume": 1, "number": n} for n in range(1, 21)])
        self.start = [reply({"name": "Book"}), reply({"imageServers": []}), self.chapters]
        self.chapter = reply({"pages": [{"url": "/page"}]})

    def assert_outage(self, text):
        self.assertEqual(len(self.errors), 1)
        self.assertIn(text, self.errors[0])
        for phrase in ("токен", "вход", "войдите", "не найдена"):
            self.assertNotIn(phrase, self.errors[0].lower())
        self.assertFalse(self.loader.session_rejected)
        self.assertFalse(self.downloads)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_short_retry_after_timeout(self):
        self.get.side_effect = [requests.ReadTimeout(), self.chapters]
        self.assertEqual(len(self.loader.list_chapters()), 20)
        first, second = self.get.call_args_list
        self.assertEqual(first.args[0], second.args[0])
        self.assertLess(second.kwargs["timeout"][1], first.kwargs["timeout"][1])
        self.loader.wait_before_retry.assert_called_once_with(1)

    def test_chapter_picker_reports_temporary_problem(self):
        self.get.side_effect = [reply(status=502), reply(status=502)]
        with self.assertRaisesRegex(RuntimeError, "временно недоступен.*HTTP 502"):
            self.loader.list_chapters()
        self.assertFalse(self.loader.session_rejected)

    def test_502_then_timeout_preserves_initial_diagnosis(self):
        self.loader.token = "sample"
        self.get.side_effect = [reply(status=502), requests.ReadTimeout("private")]
        self.loader.run()
        self.assert_outage("HTTP 502")
        self.assertIn("не ответил вовремя", self.errors[0])
        self.assertNotIn("private", self.errors[0])

    def test_list_unavailable_during_download(self):
        self.get.side_effect = self.start[:2] + [reply(status=503)] * 2
        self.loader.run()
        self.assert_outage("HTTP 503")
        self.assertEqual(self.get.call_count, 4)

    def test_long_503_retry_after_stops_without_requesting_early(self):
        self.get.side_effect = [reply(status=503, **{"Retry-After": "60"})]
        self.loader.run()
        self.assert_outage("HTTP 503")
        self.get.assert_called_once()
        self.loader.wait_before_retry.assert_not_called()

    def test_constants_failure_uses_image_defaults(self):
        defaults = self.loader.img_domains[:]
        self.get.side_effect = [requests.ReadTimeout()]
        with self.assertLogs(level="WARNING"):
            self.loader._load_image_servers(self.loader._headers())
        self.get.assert_called_once()
        self.loader.wait_before_retry.assert_not_called()
        self.assertEqual(self.loader.img_domains, defaults)

    def test_chapter_timeout_stops_before_requesting_rest(self):
        self.get.side_effect = self.start + [requests.ReadTimeout()] * 2
        self.loader.run()
        self.assert_outage("не ответил вовремя")
        self.assertEqual(self.get.call_count, 5)

    def test_image_outage_stops_when_all_servers_fail(self):
        self.loader.img_domains = ["first.invalid", "second.invalid"]
        self.get.side_effect = self.start + [self.chapter, requests.ReadTimeout(), reply(status=503)]
        self.loader.run()
        self.assert_outage("Сервер изображений")
        self.assertIn("HTTP 503", self.errors[0])
        self.assertEqual(self.get.call_count, 6)

    def test_saved_chapter_packaged_on_later_outage(self):
        self.loader.img_domains = ["first.invalid", "second.invalid"]
        image = reply(**{"content-type": "image/png"})
        image.content = b"example"
        self.loader.valid_image = Mock(return_value=True)
        self.get.side_effect = self.start + [
            self.chapter, reply(status=502), image, reply(status=503), reply(status=503),
        ]
        with patch("mangalib_downloader.time.sleep"):
            self.loader.run()
        self.assertEqual(self.errors, [])
        self.assertEqual(self.downloads, ["Book"])
        self.assertIn("1 из 20", self.warnings[0])
        self.assertIn("HTTP 503", self.warnings[0])
        with zipfile.ZipFile(self.root / "Book/vol1.cbz") as cbz:
            self.assertEqual(cbz.read("Глава 1/001.png"), image.content)

    def test_cancellation_between_attempts(self):
        self.get.side_effect = [requests.ReadTimeout()]
        self.loader.wait_before_retry.side_effect = lambda _: self.loader.request_cancel()
        with self.assertRaises(DownloadCancelled):
            self.loader.list_chapters()
        self.get.assert_called_once()

    def test_rate_limit_still_respects_retry_after(self):
        self.get.side_effect = [reply(status=429, **{"Retry-After": "9"})] * 4 + [self.chapters]
        self.assertEqual(len(self.loader.list_chapters()), 20)
        self.assertEqual(self.loader.wait_before_retry.call_args_list, [call(9)] * 4)

    def test_401_rejected_immediately(self):
        self.loader.token = "sample"
        self.get.side_effect = [reply(status=401)]
        self.loader.run()
        self.get.assert_called_once()
        self.assertTrue(self.loader.session_rejected)
        self.assertIn("HTTP 401", self.errors[0])
