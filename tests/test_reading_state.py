import json
import tempfile
import unittest
from pathlib import Path

from app.reading_state import export_state, import_state, move_records


class ReadingStateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "Манга"
        self.book = self.root / "GTO" / "Том 01.cbz"
        self.book.parent.mkdir(parents=True)
        self.book.touch()
        self.key = str(self.book)
        self.series = str(self.book.parent)
        self.state = {
            "root_dir": str(self.root),
            "progress": {self.key: {"page": 7, "total": 18, "updated_at": 123.5}},
            "metadata": {self.series: {"rating": 5, "status": "reading"}},
            "bookmarks": {self.key: [0, 7]},
            "webtoon_mode": {self.key: True},
            "rtl_mode": {self.series: True},
        }

    def test_roundtrip_on_another_device_excludes_cache_and_outside_books(self):
        self.state["archive_cache"] = {"private": []}
        self.state["bookmarks"][str(self.root.parent / "private.cbz")] = [1]
        payload = export_state(self.state)
        self.assertNotIn("private", json.dumps(payload))
        self.assertEqual(list(payload["progress"]), ["GTO/Том 01.cbz"])
        root = self.root.parent / "Other"
        path = root / self.book.relative_to(self.root)
        path.parent.mkdir(parents=True)
        path.touch()
        dest = {"root_dir": str(root)}
        self.assertEqual(import_state(dest, payload), (5, 0))
        self.assertEqual(dest["bookmarks"][str(path)], [0, 7])
        self.assertEqual(dest["rtl_mode"], {str(path.parent): True})
        self.assertEqual(export_state(dest), payload)

    def test_v1_does_not_clear_new_fields(self):
        old = {"format_version": 1, "progress": {r"GTO\Том 01.cbz": {"page": 2, "total": 18}}}
        self.assertEqual(import_state(self.state, old), (0, 0))
        self.assertEqual(import_state(self.state, old, True), (1, 0))
        self.assertEqual(self.state["progress"][self.key]["page"], 2)
        self.assertEqual(self.state["bookmarks"][self.key], [0, 7])

    def test_merge_and_replace_have_different_bookmark_semantics(self):
        payload = {"progress": {}, "metadata": {"GTO": {"status": "completed", "rating": 1}},
                   "bookmarks": {"GTO/Том 01.cbz": [4, 7, 4, -1, True]}}
        del self.state["metadata"][self.series]["rating"]
        self.assertEqual(import_state(self.state, payload), (2, 0))
        self.assertEqual(self.state["metadata"][self.series], {"rating": 1, "status": "reading"})
        self.assertEqual(self.state["bookmarks"][self.key], [0, 4, 7])
        self.assertEqual(import_state(self.state, payload, True), (2, 0))
        self.assertEqual(self.state["metadata"][self.series]["status"], "completed")
        self.assertEqual(self.state["bookmarks"][self.key], [4, 7])

    def test_invalid_export_and_traversal_never_replace_local_data(self):
        payload = export_state(self.state)
        with self.assertRaises(ValueError):
            import_state(self.state, dict(payload, rtl_mode=[]), True)
        bad = {"progress": {"GTO/Том 01.cbz": {"page": "9", "total": 18}},
               "bookmarks": {k: [2] for k in ("../", self.key, "missing", ".", "file:stream")}}
        self.assertEqual(import_state(self.state, bad, True), (0, 6))
        self.assertEqual(export_state(self.state), payload)

    def test_rename_and_delete_also_apply_to_nested_books(self):
        other = self.series + " 14 Days"
        self.state["bookmarks"][other] = [3]
        new = self.root / "Онидзука"
        move_records(self.state, self.series, new)
        self.assertTrue(self.state["rtl_mode"][str(new)])
        self.assertEqual(self.state["bookmarks"][str(new / self.book.name)], [0, 7])
        move_records(self.state, new)
        self.assertEqual(self.state["bookmarks"], {other: [3]})
        self.assertEqual(self.state["progress"], {})
