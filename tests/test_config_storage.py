"""Сохранение настроек без запуска QML и обращения к профилю пользователя."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.cache import BoundedCache
from app.models import MangaItem
from app.ui.backend import Backend


class Profile:
    _load_config = Backend._load_config
    save_config = Backend.save_config

    def __init__(self):
        self.config = {"root_dir": "", "progress": {}, "archive_cache": {}}
        self._load_config()
        MangaItem.GLOBAL_CACHE = BoundedCache(300, self.config["archive_cache"])


class ConfigStorageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "reader_config.json"
        self.backup = self.path.with_suffix(".json.bak")
        for guard in (patch("app.ui.backend.CONFIG_PATH", str(self.path)),
                      patch.object(MangaItem, "GLOBAL_CACHE", BoundedCache())):
            guard.start()
            self.addCleanup(guard.stop)

    def test_backup_keeps_previous_valid_revision_even_after_exit(self):
        profile = Profile()
        profile.config["root_dir"] = "Комиксы"
        profile.save_config()
        previous = self.path.read_bytes()
        self.assertEqual(self.backup.read_bytes(), previous)
        profile.config["progress"]["book"] = {"page": 7}
        profile.save_config()
        profile.save_config()  # повторное сохранение при выходе
        self.assertEqual(self.backup.read_bytes(), previous)
        self.assertEqual(Profile().config["progress"]["book"]["page"], 7)

    def test_recover_backup_from_missing_or_truncated_primary(self):
        original = b'{"root_dir": "Books", "progress": {"a": {"page": 9}}}'
        for broken in (None, b'{"progress":', b'{"archive_cache":null}', b"[]"):
            with self.subTest(broken=broken):
                self.backup.write_bytes(original)
                self.path.unlink(missing_ok=True)
                if broken is not None:
                    self.path.write_bytes(broken)
                with self.assertLogs(level="WARNING"):
                    profile = Profile()
                self.assertEqual(profile.config["progress"]["a"]["page"], 9)
                profile.save_config()
                self.assertEqual(self.backup.read_bytes(), original)
                self.assertEqual(json.loads(self.path.read_bytes())["root_dir"], "Books")

    def test_no_readable_copy_does_not_overwrite_on_exit(self):
        for primary, backup in ((b'{"progress":', None), (b"\xff", b"[]"), (None, b"")):
            with self.subTest(primary=primary, backup=backup):
                for path, content in ((self.path, primary), (self.backup, backup)):
                    path.unlink(missing_ok=True)
                    if content is not None:
                        path.write_bytes(content)
                with self.assertLogs(level="ERROR"):
                    profile = Profile()
                profile.save_config()
                profile.config["root_dir"] = "Changed"
                profile.save_config()
                for path, expected in ((self.path, primary), (self.backup, backup)):
                    self.assertEqual(path.read_bytes() if path.exists() else None, expected)

    def test_mutation_during_serialization_cannot_change_snapshot(self):
        profile = Profile()
        cache = MangaItem.GLOBAL_CACHE
        cache.update({"a": ["001.png"], "b": ["002.png"]})
        dumps = json.dumps

        def mutate(snapshot, **kwargs):
            cache.move_to_end("a")
            cache["c"] = ["003.png"]
            return dumps(snapshot, **kwargs)

        with patch("app.ui.backend.json.dumps", side_effect=mutate):
            profile.save_config()
        self.assertEqual(list(json.loads(self.path.read_bytes())["archive_cache"]), ["a", "b"])
        self.assertIsNot(profile.config["archive_cache"], cache)
        self.assertEqual(list(cache), ["b", "a", "c"])
        profile.save_config()
        self.assertEqual(list(json.loads(self.path.read_bytes())["archive_cache"]), ["b", "a", "c"])

    def test_mutation_while_copying_preserves_progress_and_last_cache(self):
        class BusyCache:
            def keys(self):
                raise RuntimeError("OrderedDict mutated during iteration")

        profile = Profile()
        MangaItem.GLOBAL_CACHE["book"] = ["001.png"]
        profile.save_config()
        MangaItem.GLOBAL_CACHE = BusyCache()
        profile.config["progress"]["book"] = {"page": 12}
        profile.save_config()
        data = json.loads(self.path.read_bytes())
        self.assertEqual(data["progress"]["book"]["page"], 12)
        self.assertEqual(data["archive_cache"], {"book": ["001.png"]})

    def test_failure_after_writing_temp_keeps_valid_files_and_allows_retry(self):
        profile = Profile()
        profile.save_config()
        previous = self.path.read_bytes()
        profile.config["root_dir"] = "New"
        replace = os.replace
        writes = []

        def fail_primary(temp, destination):
            writes.append((Path(temp), Path(destination)))
            if Path(destination) == self.path:
                raise PermissionError("locked")
            replace(temp, destination)

        with patch("app.ui.backend.os.replace", side_effect=fail_primary), self.assertLogs(level="ERROR"):
            profile.save_config()
        self.assertEqual([dest for _, dest in writes], [self.backup, self.path])
        self.assertTrue(all(tmp.parent == self.path.parent and not tmp.exists() for tmp, _ in writes))
        self.assertEqual(self.path.read_bytes(), previous)
        self.assertEqual(self.backup.read_bytes(), previous)
        profile.save_config()
        self.assertEqual(Profile().config["root_dir"], "New")

    def test_failed_serialization_or_flush_keeps_previous_files(self):
        profile = Profile()
        profile.save_config()
        previous = self.path.read_bytes()
        profile.config["root_dir"] = "New"
        for target in ("json.dumps", "os.fsync"):
            with self.subTest(target=target), patch("app.ui.backend." + target, side_effect=OSError), \
                    self.assertLogs(level="ERROR"):
                profile.save_config()
                self.assertEqual(self.path.read_bytes(), previous)
                self.assertEqual(self.backup.read_bytes(), previous)
                self.assertFalse(list(self.path.parent.glob("*.tmp")))
