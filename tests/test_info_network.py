"""Выбор и обновление карточки на ответах MangaDex без сети и личной библиотеки."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from PyQt6.QtCore import QObject

from app import info_data
from app.ui.info import InfoController
from app.ui.providers import cover_url


def title(key, name, ru, volumes):
    return {"id": key, "attributes": {"title": {"en": name}, "altTitles": [{"ru": ru}],
                                      "lastVolume": str(volumes)}}


ORIGINAL = title("main", "GTO: Great Teacher Onizuka", "Великий учитель Онидзука", 25)
SEQUEL = title("side", "GTO Shonan 14Days", "Великий Учитель Онидзука: 14 дней в Шонане", 9)


class MangaDexSearchTests(unittest.TestCase):
    def setUp(self):
        stub = patch("app.info_data.mangadex.search_manga", return_value=[
            title("lost", "GTO Paradise Lost", "Крутой учитель Онидзука: Потерянный рай", 20),
            SEQUEL, title("kai", "GTO: Paradise Lost Kai", "Потерянный рай", 1), ORIGINAL,
        ])
        self.search = stub.start()
        self.addCleanup(stub.stop)

    def test_acronym_and_full_title_prefer_original_even_when_ranked_fourth(self):
        for query in ("GTO", "Great Teacher Onizuka", "Великий Учитель Онидзука", "Великий учитель Онизука"):
            with self.subTest(query=query):
                self.assertEqual(info_data.search_mangadex_best(query), [ORIGINAL])
                self.assertGreaterEqual(self.search.call_args.kwargs["limit"], 4)

    def test_explicit_sequel_beats_original_even_with_volume_mismatch(self):
        found = info_data.search_mangadex_best("GTO Shonan 14Days", volume_count=25)
        self.assertEqual(found, [SEQUEL])

    def test_volume_count_breaks_tie_between_identical_titles(self):
        self.search.return_value = [title("other", "GTO", "Другой", 9), ORIGINAL]
        self.assertEqual(info_data.search_mangadex_best("GTO", volume_count=25), [ORIGINAL])

    def test_shorter_query_after_typo_checks_original_name(self):
        self.search.side_effect = [[], [SEQUEL, ORIGINAL]]
        found = info_data.search_mangadex_best("Великий Учитель Онидсука")
        self.assertEqual(found, [ORIGINAL])
        self.assertEqual(self.search.call_args.args[0], "Великий Учитель")

    def test_author_prefix_and_russian_spelling(self):
        correct = title("right", "Book", "Моё лето", 2)
        self.search.side_effect = [[], [title("wrong", "Other", "Мое лето 2", 1), correct]]
        self.assertEqual(info_data.search_mangadex_best("Автор - Мое лето"), [correct])


class InfoRefreshTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.key = str(self.root / "GTO")
        self.custom = self.root / "cover.png"
        self.item = SimpleNamespace(path=str(self.root / "vol1.cbz"), display_name="vol1")
        self.volumes = [{"name": "vol1", "path": self.item.path}]
        self.backend = QObject()
        self.backend.config = {}
        self.backend.cover_version = Mock(return_value=4)
        self.page = InfoController(self.backend)
        self.tasks = []
        for stub in (
            patch("app.info_data.INFO_CACHE_DIR", temp.name),
            patch("app.ui.info.get_custom_cover_path", return_value=str(self.custom)),
            patch("app.ui.info.run_async", side_effect=lambda fn, done: self.tasks.append((fn, done))),
            patch("requests.Session.send", side_effect=AssertionError("network")),
        ):
            stub.start()
            self.addCleanup(stub.stop)
        self.old = {"source": "mangadex", "source_id": "main", "title": "GTO",
                    "title_ru": "Сохранённая карточка", "description": "Старые сведения",
                    "cover_url": "https://example.invalid/cover", "chapters": [{"chapter": "1"}]}

    def cache(self, stale=False, **fields):
        info_data.save_cached_info(self.key, dict(self.old, **fields))
        if stale:
            os.utime(info_data._cache_path(self.key), (1, 1))

    def show(self):
        self.page.show_for(self.item, "GTO", self.key, self.volumes)

    def finish(self):
        fn, done = self.tasks.pop(0)
        try:
            result = fn()
        except Exception as e:
            done(None, e)
        else:
            done(result, None)

    def test_background_update_keeps_manual_binding_and_cached_text_visible(self):
        self.cache(stale=True, manual=True)
        self.show()
        self.assertEqual(self.page.description, "Старые сведения")
        self.assertTrue(self.page.loading)
        with patch("app.info_data.from_mangadex", return_value=dict(self.old, description="Обновлено")) as fetch:
            self.finish()
            fetch.assert_called_once_with("main")
        self.assertFalse(self.page.loading)
        self.assertEqual(self.page.description, "Обновлено")
        self.assertTrue(info_data.load_cached_info(self.key)["manual"])
        self.show()
        self.assertFalse(self.tasks)

    def test_failed_refresh_does_not_remove_existing_cache(self):
        self.cache()
        self.show()
        self.page.refresh()
        self.assertEqual(info_data.load_cached_info(self.key), self.old)
        with patch("app.info_data.from_mangadex", side_effect=requests.Timeout()):
            self.finish()
        self.assertEqual(self.page.description, "Старые сведения")
        self.assertIn("сохранённая", self.page.banner)
        self.assertEqual(info_data.load_cached_info(self.key), self.old)

    def test_write_failure_does_not_damage_previous_card(self):
        self.cache()
        with patch("app.info_data.os.replace", side_effect=OSError()), self.assertLogs(level="ERROR"):
            info_data.save_cached_info(self.key, {"title": "Изменено"})
        self.assertEqual(info_data.load_cached_info(self.key), self.old)
        self.assertEqual(len(list(self.root.iterdir())), 1)

    def test_manual_mal_card_refreshes_by_saved_id_even_without_mangadex(self):
        self.backend.config["mangadex_enabled"] = False
        card = dict(self.old, source="mal", source_id="336")
        self.cache(stale=True, **card)
        self.show()
        self.assertFalse(self.tasks)
        self.page.refresh()
        with patch("app.info_data.from_mal", return_value=card) as fetch:
            self.finish()
            fetch.assert_called_once_with("336")
        self.assertTrue(info_data.load_cached_info(self.key)["manual"])

    def test_chapter_feed_failure_does_not_discard_details_or_previous_chapters(self):
        self.cache(stale=True)
        self.show()
        details = dict(ORIGINAL, relationships=[])
        with patch("app.info_data.mangadex.get_manga_details", return_value=details), \
                patch("app.info_data.mangadex.get_chapter_feed", side_effect=requests.Timeout()), \
                self.assertLogs(level="WARNING"):
            self.finish()
        self.assertEqual(self.page.title, "Великий учитель Онидзука")
        self.assertEqual(info_data.load_cached_info(self.key)["chapters"], self.old["chapters"])
        self.assertIn("список глав", self.page.banner)

    def test_switch_to_cached_book_discards_previous_late_response(self):
        self.cache()
        self.page.show_for(self.item, "Other", str(self.root / "other"), self.volumes)
        self.show()
        self.tasks.pop()[1](dict(self.old, title_ru="Чужая карточка"), None)
        self.assertEqual(self.page.title, "Сохранённая карточка")
        self.assertFalse(self.page.loading)

    def test_manual_mal_link_is_not_replaced_by_title_search(self):
        self.cache()
        self.show()
        self.page.changeLink("https://myanimelist.net/manga/336")
        with patch("app.info_data.from_mal_smart", return_value=dict(self.old, source_id="chosen")):
            self.finish()
        self.assertTrue(info_data.load_cached_info(self.key)["manual"])
        self.page.refresh()
        with patch("app.info_data.from_mangadex", return_value=dict(self.old, source_id="chosen")) as fetch:
            self.finish()
            fetch.assert_called_once_with("chosen")

    def test_disabled_integration_keeps_cache_and_prefers_custom_series_cover(self):
        self.backend.config["mangadex_enabled"] = False
        self.custom.touch()
        self.cache(stale=True)
        self.show()
        self.assertEqual(self.page.localCover, cover_url(self.key, True, 4))
        self.assertEqual(self.page.cover, self.page.localCover)
        self.page.refresh()
        self.assertFalse(self.tasks)
        self.assertEqual(info_data.load_cached_info(self.key), self.old)

    def test_network_cover_has_local_series_fallback(self):
        self.cache()
        self.show()
        self.assertEqual(self.page.cover, self.old["cover_url"])
        self.assertEqual(self.page.localCover, cover_url(self.key, True, 4))
