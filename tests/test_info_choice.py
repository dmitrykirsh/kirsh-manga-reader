"""Выбор конкретной серии MangaDex в изолированном профиле, без запросов к сети."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests
from PyQt6.QtCore import QObject, QPointF, Qt, QUrl
from PyQt6.QtQuick import QQuickView
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from app import info_data
from app.models import MangaItem
from app.ui.backend import Backend
from app.ui.providers import IconProvider


ORIGINAL = {
    "id": "original",
    "attributes": {"title": {"en": "GTO: Great Teacher Onizuka"},
                   "altTitles": [{"ru": "Великий учитель Онидзука"}],
                   "year": 1997, "lastVolume": "25", "lastChapter": "200"},
}
SEQUEL = {"id": "sequel", "attributes": {"title": {"en": "GTO Shonan 14Days"}}}


class SeriesChoiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        os.environ.setdefault("QT_QUICK_BACKEND", "software")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.key = str(Path(tmp.name) / "GTO")
        self.tasks = []
        for stub in (
            patch("app.ui.backend.CONFIG_PATH", str(Path(tmp.name) / "config.json")),
            patch.object(MangaItem, "GLOBAL_CACHE", {}),
            patch("app.info_data.INFO_CACHE_DIR", tmp.name),
            patch("app.ui.info.get_custom_cover_path", return_value=str(Path(tmp.name) / "cover")),
            patch("app.ui.info.cover_url", return_value=""),
            patch("app.ui.info.run_async", side_effect=lambda fn, done: self.tasks.append((fn, done))),
            patch("requests.Session.send", side_effect=AssertionError("network")),
        ):
            stub.start()
            self.addCleanup(stub.stop)
        self.backend = Backend()
        self.page = self.backend.info
        self.item = SimpleNamespace(path=str(Path(self.key) / "Vol1.cbz"), display_name="Vol1")
        self.volumes = [{"name": "Vol1", "path": self.item.path}]
        self.previous = {"source": "mangadex", "source_id": "sequel", "title": "GTO Shonan 14Days"}
        self.selected = {"source": "mangadex", "source_id": "original", "title": "Great Teacher Onizuka"}
        info_data.save_cached_info(self.key, self.previous)
        self.page.show_for(self.item, "GTO", self.key, self.volumes)

    def finish(self):
        fn, done = self.tasks.pop(0)
        try:
            result = fn()
        except Exception as error:
            done(None, error)
        else:
            done(result, None)

    def search(self):
        self.page.searchSeries("  GTO ")
        with patch("app.info_data.search_mangadex_best", return_value=[ORIGINAL, SEQUEL]) as lookup:
            self.finish()
            lookup.assert_called_once_with("GTO", limit=15, volume_count=1)

    def test_choice_details_and_current_id(self):
        self.assertEqual(self.page.seriesSearchTitle(), "GTO")
        self.search()
        first, second = self.page.seriesChoices
        self.assertEqual(first["name"], "Великий учитель Онидзука")
        self.assertEqual(first["original"], "GTO: Great Teacher Onizuka")
        for field in ("1997", "25", "200"):
            self.assertIn(field, first["detail"])
        self.assertFalse(first["current"])
        self.assertTrue(second["current"])
        self.assertEqual((second["original"], second["detail"]), ("", ""))
        self.page.chooseSeries("unknown")
        self.assertFalse(self.tasks)

    def test_failure_does_not_replace_previous_card(self):
        self.page.searchSeries("GTO")
        with patch("app.info_data.search_mangadex_best", side_effect=requests.Timeout()):
            self.finish()
        self.assertIn("Повторите", self.page.choiceMessage)
        self.search()
        self.page.chooseSeries("original")
        with patch("app.info_data.from_mangadex", side_effect=requests.Timeout()):
            self.finish()
        self.assertIn("сохранённая", self.page.banner)
        self.assertEqual(self.page.title, self.previous["title"])
        self.assertEqual(info_data.load_cached_info(self.key), self.previous)

    def test_stale_responses_cannot_replace_results_or_other_book(self):
        self.page.searchSeries("Previous")
        _, late = self.tasks.pop()
        self.search()
        late([], None)
        self.assertEqual(len(self.page.seriesChoices), 2)
        self.page.chooseSeries("original")
        other = self.key + "2"
        info_data.save_cached_info(other, dict(self.previous, title="Other"))
        self.page.show_for(self.item, "Other", other, self.volumes)
        self.tasks.pop()[1](self.selected, None)
        self.assertEqual(self.page.title, "Other")
        self.assertEqual(info_data.load_cached_info(self.key), self.previous)

    def test_disabled_no_search_selection_or_automatic_mangadex(self):
        self.search()
        self.backend.setMangadexEnabled(False)
        self.page.chooseSeries("original")
        self.page.searchSeries("GTO")
        self.page.refresh()
        self.assertFalse(self.tasks)
        self.assertEqual(self.page.seriesChoices, [])
        self.assertEqual(info_data.load_cached_info(self.key), self.previous)

    def test_disabled_discards_pending_selection_and_does_not_fetch_cached_cover(self):
        self.search()
        self.page.chooseSeries("original")
        self.backend.setMangadexEnabled(False)
        self.tasks.pop()[1](self.selected, None)
        self.assertFalse(self.page.loading)
        self.assertEqual(info_data.load_cached_info(self.key), self.previous)
        cached = dict(self.previous, cover_url="https://uploads.mangadex.org/covers/example.jpg")
        info_data.save_cached_info(self.key, cached)
        self.page.show_for(self.item, "GTO", self.key, self.volumes)
        self.assertEqual(self.page.cover, self.page.localCover)
        self.assertFalse(self.tasks)

    def test_qml_select_then_reopen_uses_chosen_id(self):
        view = QQuickView()
        qml = Path(__file__).resolve().parents[1] / "app" / "qml"
        view.engine().addImportPath(str(qml))
        view.engine().addImageProvider("icon", IconProvider())
        view.rootContext().setContextProperty("backend", self.backend)
        view.rootContext().setContextProperty("appDisplayFont", "Arial")
        view.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        view.resize(960, 620)

        def find(parent, name):
            if parent.objectName() == name:
                return parent
            for child in parent.childItems():
                item = find(child, name)
                if item is not None:
                    return item
            return None

        def click(name):
            item = find(view.contentItem(), name)
            self.assertIsNotNone(item, name)
            point = item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()
            QTest.mouseClick(view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
            QTest.qWait(30)

        try:
            view.setSource(QUrl.fromLocalFile(str(qml / "pages" / "InfoPage.qml")))
            page = view.rootObject()
            self.assertIsNotNone(page, view.errors())
            view.show()
            QTest.qWait(50)
            click("chooseSeriesButton")
            panel = page.findChild(QObject, "seriesPicker")
            for _ in range(40):
                if panel.property("opened"):
                    break
                QTest.qWait(25)
            self.assertTrue(panel.property("opened"))
            self.assertLessEqual(panel.property("height") + panel.property("y"), 620)
            query = find(view.contentItem(), "seriesQuery")
            self.assertEqual(query.property("text"), "GTO")
            with patch("app.info_data.search_mangadex_best", return_value=[]):
                self.finish()
            self.assertIn("Ничего", self.page.choiceMessage)
            query.setProperty("text", "Onizuka")
            click("findSeries")
            with patch("app.info_data.search_mangadex_best", return_value=[ORIGINAL, SEQUEL]) as lookup:
                self.finish()
                self.assertEqual(lookup.call_args.args[0], "Onizuka")
            QTest.qWait(50)
            click("selectSeries_0")
            for _ in range(40):
                if not panel.property("visible"):
                    break
                QTest.qWait(25)
            self.assertFalse(panel.property("visible"))
            with patch("app.info_data.from_mangadex", return_value=self.selected) as fetch:
                self.finish()
                fetch.assert_called_once_with("original")
            cached = info_data.load_cached_info(self.key)
            self.assertTrue(cached["manual"])
            self.assertEqual(cached["source_id"], "original")
            self.page.show_for(self.item, "GTO", self.key, self.volumes)
            self.assertEqual(self.page.title, self.selected["title"])
            self.assertFalse(self.tasks)
            self.backend.setMangadexEnabled(False)
            self.assertFalse(find(view.contentItem(), "chooseSeriesButton").isVisible())
        finally:
            view.close()
            view.deleteLater()
            QTest.qWait(20)
