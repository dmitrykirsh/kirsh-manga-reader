import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from app.cache import BoundedCache
from app.models import MangaItem
from app.ui.backend import Backend


class ArchiveRefreshTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "Том 1.cbz"
        self.config = Path(tmp.name) / "config.json"
        for guard in (patch("app.ui.backend.CONFIG_PATH", str(self.config)),
                      patch.object(MangaItem, "GLOBAL_CACHE", BoundedCache())):
            guard.start()
            self.addCleanup(guard.stop)
        self.add_chapter("Ch_001")

    def add_chapter(self, name):
        with zipfile.ZipFile(self.path, "a") as z:
            z.writestr(name + "/1.png", b"page 1")
            z.writestr(name + "/2.png", b"page 2")

    def test_append_and_remove_are_visible_without_rescan(self):
        self.assertEqual(len(MangaItem(self.path).pages), 2)
        self.add_chapter("Ch_002")
        self.assertEqual(len(MangaItem(self.path).pages), 4)
        self.path.unlink()
        self.assertFalse(MangaItem(self.path).pages)

    def test_v36_compatible_cache_reloads_and_detects_replaced_volume(self):
        self.config.write_text(json.dumps({"archive_cache": {str(self.path): ["stale.png"]}}))
        backend = Backend()
        first = MangaItem(self.path)
        self.assertEqual(len(first.pages), 2)
        backend.save_config()
        saved = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(saved["archive_cache"][str(self.path)], first.pages)
        Backend()
        with patch("app.models.zipfile.ZipFile", side_effect=AssertionError):
            self.assertEqual(MangaItem(self.path).pages, first.pages)
        self.add_chapter("Ch_002")
        Backend()
        self.assertEqual(len(MangaItem(self.path).pages), 4)
