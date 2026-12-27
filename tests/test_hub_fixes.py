"""MangaHub: домены, проверка страниц и сохранность загруженных глав."""
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import requests
from PyQt6.QtCore import QBuffer, QIODevice
from PyQt6.QtGui import QImage

from mangahub_downloader import (
    HUB_DEFAULT, HUB_HOSTS, HubPageError, MangaHubDownloadThread, hub_auth_host, hub_cookie_path, hub_search_page,
)


def response(html="", code=200):
    result = requests.Response()
    result.status_code = code
    result._content = html if isinstance(html, bytes) else ('<meta charset="utf-8">' + html).encode()
    return result


CHALLENGE = '<title>Проверяем, что вы не бот!</title><script id="anubis_challenge"></script>'
CHAPTERS = """
    <div data-item-number="1"><bookmark-progress item-id="31"></bookmark-progress>
    <a href="/read/31">Том 1. Глава 3</a></div>
"""
READER = '<reader-scan><img data-src="//images.test/001.png"></reader-scan>'


class MangaHubTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.library = Path(temp.name) / "library"
        self.library.mkdir()
        for guard in (patch.dict(os.environ, LOCALAPPDATA=temp.name),
                      patch("mangahub_downloader._legacy_disconnected", Event()),
                      patch("requests.Session.send", side_effect=AssertionError("network"))):
            guard.start()
            self.addCleanup(guard.stop)

    def loader(self, host=HUB_DEFAULT):
        return MangaHubDownloadThread(f"https://{host}/title/book/chapters", self.library, "CBZ (архив)")

    def cookies(self, host, user):
        path = hub_cookie_path(host)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([dict(name="user", value=user, domain=host)]), encoding="utf-8")

    def test_exact_hosts_and_separate_cookie_files(self):
        self.assertEqual(hub_cookie_path("mangahub.ru").name, "mangahub_cookies.json")
        self.assertEqual(len({hub_cookie_path(host) for host in HUB_HOSTS}), len(HUB_HOSTS))
        for host in HUB_HOSTS:
            self.assertEqual(self.loader(host).base, "https://" + host)
        for host in ("mangahub.ru.example.org", "user@minthub.one", "minthub.one:80", "../invalid"):
            with self.assertRaises(ValueError):
                self.loader(host)
            with self.assertRaises(ValueError):
                hub_cookie_path(host)

    def test_legacy_transport_failure_switches_domain_without_forwarding_cookie(self):
        self.cookies("mangahub.ru", "old")
        self.cookies(HUB_DEFAULT, "new")
        loader = self.loader("mangahub.ru")
        with patch("requests.Session.send", side_effect=[
            requests.exceptions.SSLError("UNEXPECTED_EOF_WHILE_READING"), response(CHAPTERS)
        ]) as send:
            self.assertEqual(loader.list_chapters()[0]["number"], "3")
        old, new = (entry.args[0] for entry in send.call_args_list)
        self.assertEqual(old.headers["Cookie"], "user=old")
        self.assertEqual(new.headers["Cookie"], "user=new")
        self.assertEqual(new.headers["Referer"], f"https://{HUB_DEFAULT}/")
        self.assertEqual(new.headers["User-Agent"], requests.utils.default_user_agent())
        self.assertEqual(new.url, f"https://{HUB_DEFAULT}/title/book/chapters")
        self.assertTrue(all(entry.kwargs["verify"] for entry in send.call_args_list))
        self.assertEqual(hub_auth_host("mangahub.ru"), HUB_DEFAULT)
        self.assertEqual(self.loader("mangahub.ru").domain, HUB_DEFAULT)
        self.assertEqual(hub_auth_host("inkyhub.one"), "inkyhub.one")

    def test_no_retry_on_denial_certificate_or_user_consent(self):
        for result, reason in [
            (requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED"), "TLS"),
            (response("", 403), "HTTP 403"),
            (response(CHALLENGE), "Anubis"),
            (response("<title>О нет!</title> Доступ запрещён. Защищено Anubis"), "доступ запрещён"),
            (response('<input name="confirm_age[_token]">'), "возраста"),
        ]:
            loader = self.loader("mangahub.ru")
            loader.session.get = Mock(side_effect=[result])
            with self.assertRaisesRegex(HubPageError, reason):
                loader.list_chapters()
            loader.session.get.assert_called_once()
            self.assertEqual(hub_auth_host("mangahub.ru"), "mangahub.ru")

    def test_search_uses_saved_domain_and_recognizes_http_200_challenge(self):
        self.cookies("inkyhub.one", "inky")
        with patch("requests.Session.send", side_effect=[response(CHALLENGE)]) as send:
            with self.assertRaisesRegex(HubPageError, "Anubis"):
                hub_search_page("cat")
        req = send.call_args.args[0]
        self.assertEqual(req.url, "https://inkyhub.one/search?query=cat")
        self.assertEqual(req.headers["Cookie"], "user=inky")

    def test_anubis_page_from_image_server_is_not_published(self):
        loader = self.loader()
        loader.session.get = Mock(side_effect=[response("<h1>Title</h1>"), response(CHAPTERS), response(READER)])
        archive = self.library / "Title.cbz"
        archive.write_bytes(b"old")
        errors = []
        loader.error.connect(errors.append)
        with patch("mangahub_downloader.requests.get", return_value=response(CHALLENGE)) as fetch:
            with self.assertLogs(level="ERROR"):
                loader.run()
        fetch.assert_called_once()
        self.assertIn("Anubis", errors[0])
        self.assertEqual(archive.read_bytes(), b"old")
        self.assertEqual(list(self.library.iterdir()), [archive])

    def test_reader_and_archive_use_selected_host(self):
        loader = self.loader("inkyhub.one")
        missing = CHAPTERS.replace('number="1"', 'number="0"').replace("31", "30").replace("Глава 3", "Глава 2")
        loader.session.get = Mock(side_effect=[response("<h1>Title</h1>"), response(missing + CHAPTERS),
                                               response("", 404), response(READER)])
        warnings = []
        loader.warning.connect(warnings.append)
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        image = QImage(20, 30, QImage.Format.Format_RGB32)
        image.fill(42)
        self.assertTrue(image.save(buf, "PNG"))
        with patch("mangahub_downloader.requests.get", return_value=response(bytes(buf.data()))) as fetch:
            loader.run()
        self.assertIn("404", warnings[0])
        self.assertEqual(loader.session.get.call_args.args[0], "https://inkyhub.one/read/31")
        self.assertEqual(fetch.call_args.args[0], "https://images.test/001.png")
        self.assertNotIn("cookies", fetch.call_args.kwargs)
        with zipfile.ZipFile(self.library / "Title.cbz") as archive:
            self.assertEqual(archive.namelist(), ["vol1/3/001.png"])
            self.assertIsNone(archive.testzip())
            self.assertEqual(QImage.fromData(archive.read("vol1/3/001.png")).size(), image.size())

    def test_browser_confirmation_is_bound_to_login_host(self):
        loader = self.loader("inkyhub.one")
        driver = Mock(title="MangaHub")
        driver.current_url = "https://another.example/"
        driver.get_cookies.return_value = [{"name": "user", "value": "test", "domain": "inkyhub.one"}]
        loader.confirm_manual_auth()
        with patch("browser_driver.launch_authenticated_browser", return_value=(driver, "Mock")), \
             patch.object(loader._cancel_event, "wait", side_effect=[False, True]):
            self.assertFalse(loader.auth_via_browser())
        driver.get_cookies.assert_not_called()
        driver.quit.assert_called_once()
        self.assertFalse(hub_cookie_path("inkyhub.one").exists())


if __name__ == "__main__":
    unittest.main()
