"""Частичная загрузка Com-X на фикстурах, без сети и браузера."""
import base64
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from comx_downloader import ComXDownloadThread
from download_base import DownloadCancelled


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUB"
    "AScY42YAAAAASUVORK5CYII="
)


def manifest(*ids):
    return {"chapters": [{"chapter_id": i, "pages": [f"/{i}.png"]} for i in ids]}


class ComXPartialTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.archive = self.root / "Book.cbz"
        self.loader = ComXDownloadThread("https://com-x.life/31-book.html", tmp.name, "CBZ (архив)")
        self.data = {"title": "Book", "chapters": [
            {"id": 101, "posi": 1, "title": "# 1"},
            {"id": 102, "posi": 2, "title": "Глава 2,5"},
        ]}
        self.driver = object()
        self.loader.wait_before_retry = Mock()
        self.loader._request_manifest = Mock(return_value=manifest(101, 102))
        self.loader._download_page = Mock(return_value=PNG)
        self.loader._commit = Mock()
        self.warnings, self.status, self.completed = [], [], []
        self.loader.warning.connect(self.warnings.append)
        self.loader.status.connect(self.status.append)
        self.loader.downloaded.connect(lambda _, path: self.completed.append(path))

    def download(self):
        self.loader._download_chapters(self.driver, self.data)

    def assert_book(self, *names):
        self.assertEqual(self.completed, [str(self.archive)])
        with zipfile.ZipFile(self.archive) as zf:
            self.assertCountEqual(zf.namelist(), names)
            self.assertIsNone(zf.testzip())
        self.assertFalse(list(self.root.glob(".kirsh-*")))
        self.assertNotIn("SECRET", repr(self.status + self.warnings))

    def test_second_batch_rejects_login_after_first_was_saved(self):
        with zipfile.ZipFile(self.archive, "w") as zf:
            zf.writestr("Ch_099/001.png", PNG)
        self.data["bulkdl"] = {"batch": 1}
        self.loader._request_manifest.side_effect = [
            manifest(101), RuntimeError("Вы не авторизованы. token=SECRET")]
        self.download()
        self.assert_book("Ch_099/001.png", "Ch_001/001.png")
        self.assertIn("1 из 2", self.warnings[0])
        self.assertIn("вход", self.warnings[0])
        self.loader._commit.assert_called_once_with(self.driver, [101])

    def test_malformed_second_response_keeps_completed_folder(self):
        self.loader.output_format = "Папки с картинками"
        self.data["bulkdl"] = {"batch": 1}
        self.loader._request_manifest.side_effect = [manifest(101), {"chapters": None}]
        self.download()
        self.assertEqual(self.completed, [str(self.root / "Book")])
        self.assertEqual((self.root / "Book/Ch_001/001.png").read_bytes(), PNG)
        self.assertFalse((self.root / "Book/Ch_002").exists())
        self.assertIn("Некорректный ответ", self.warnings[0])
        self.loader._commit.assert_called_once_with(self.driver, [101])

    def test_incomplete_manifest_preserves_other_chapters_without_guessing_quota(self):
        result = manifest(101, 102)
        result["chapters"][0]["pages"].append(None)
        result["chapters"].append(None)
        self.loader._request_manifest.return_value = result
        self.download()
        self.assert_book("Ch_002/001.png")
        self.loader._download_page.assert_called_once_with("/102.png")
        self.loader._commit.assert_called_once_with(self.driver, [102])
        self.assertIn("список страниц", self.warnings[0])
        self.assertNotIn("лимит", self.warnings[0].lower())

    def test_invalid_last_page_and_commit_failure_report_both_problems(self):
        self.loader._request_manifest.return_value["chapters"][1]["pages"].append("/last.png")
        self.loader._download_page.side_effect = [PNG, PNG, b"<html>SECRET</html>"]
        self.loader._commit.side_effect = RuntimeError("HTTP 503 token=SECRET")
        with self.assertLogs(level="WARNING"):
            self.download()
        self.assert_book("Ch_001/001.png")
        self.loader._commit.assert_called_once_with(self.driver, [101])
        self.assertIn("Глава 2.5", self.warnings[0])
        self.assertIn("Страница 2", self.warnings[0])
        self.assertIn("HTTP 503", self.warnings[0])
        self.assertFalse((self.root / "Book/Ch_002").exists())

    def test_failed_confirmation_stops_before_next_request(self):
        self.data["bulkdl"] = {"batch": 1}
        self.loader._commit.side_effect = TimeoutError("SECRET")
        self.download()
        self.assert_book("Ch_001/001.png")
        self.loader._request_manifest.assert_called_once_with(self.driver, "31", [101])
        self.assertIn("не подтвердил", self.warnings[0])
        self.assertIn("время ожидания", self.warnings[0])

    def test_page_access_denied_stops_without_printing_signed_url(self):
        response = requests.Response()
        response.status_code = 403
        self.loader._download_page.side_effect = requests.HTTPError(
            "403 Forbidden for https://cdn.invalid/page.png?key=SECRET", response=response)
        with self.assertLogs(level="WARNING") as logs, self.assertRaisesRegex(RuntimeError, "HTTP 403") as error:
            self.download()
        self.assertNotIn("SECRET", repr(logs.output + self.status + [str(error.exception)]))
        self.loader._download_page.assert_called_once_with("/101.png")
        self.loader._commit.assert_not_called()
        self.assertFalse(self.completed)
        self.assertFalse(list(self.root.iterdir()))

    def test_blocked_download_can_still_pack_local_chapter(self):
        folder = self.root / "Book/Ch_001"
        folder.mkdir(parents=True)
        (folder / "001.png").write_bytes(PNG)
        self.data["bulkdl"] = {"blocked": True, "blocked_note": "SECRET"}
        self.download()
        self.assert_book("Ch_001/001.png")
        self.assertEqual((folder / "001.png").read_bytes(), PNG)
        self.loader._request_manifest.assert_not_called()
        self.loader._commit.assert_not_called()
        self.assertIn("ограничил", self.warnings[0])

    def test_packing_mixed_chapters_removes_only_new_pages(self):
        folder = self.root / "Book/Ch_001"
        folder.mkdir(parents=True)
        (folder / "001.png").write_bytes(PNG)
        (folder / "notes.txt").write_bytes(b"keep")
        self.download()
        self.assert_book("Ch_001/001.png", "Ch_002/001.png")
        self.assertEqual((folder / "001.png").read_bytes(), PNG)
        self.assertEqual((folder / "notes.txt").read_bytes(), b"keep")
        self.assertFalse((self.root / "Book/Ch_002").exists())
        self.loader._commit.assert_called_once_with(self.driver, [102])

    def test_cancel_during_second_request_does_not_report_success(self):
        self.data["bulkdl"] = {"batch": 1}
        self.loader._request_manifest.side_effect = [manifest(101), DownloadCancelled()]
        with self.assertRaises(DownloadCancelled):
            self.download()
        self.assertEqual((self.root / "Book/Ch_001/001.png").read_bytes(), PNG)
        self.assertFalse(self.completed or self.warnings or self.archive.exists())

    def test_archive_write_error_keeps_old_archive_and_completed_chapter(self):
        with zipfile.ZipFile(self.archive, "w") as zf:
            zf.writestr("Ch_002/001.png", PNG)
        previous = self.archive.read_bytes()
        with patch("download_base.os.replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            self.download()
        self.assertEqual(self.archive.read_bytes(), previous)
        self.assertEqual((self.root / "Book/Ch_001/001.png").read_bytes(), PNG)
        self.assertFalse(self.completed)
