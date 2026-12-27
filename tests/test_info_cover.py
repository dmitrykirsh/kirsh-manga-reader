"""Локальная обложка, приоритет пользовательского файла и отрисовка карточки."""

import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from PyQt6.QtCore import QBuffer, QEvent, QIODevice, QObject, QPointF, QSize, QUrl, pyqtProperty
from PyQt6.QtGui import QColor, QImage
from PyQt6.QtQuick import QQuickItem, QQuickView
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from app import models
from app.ui import volumes
from app.ui.info import InfoController
from app.ui.providers import CoverProvider, IconProvider, cover_url


def _png(color):
    img = QImage(90, 130, QImage.Format.Format_RGB32)
    img.fill(QColor(color))
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    assert img.save(buf, "PNG")
    return bytes(buf.data())


class _Backend(QObject):
    def __init__(self):
        super().__init__()
        self.config = {"mangadex_enabled": False}
        self._info = InfoController(self)

    @pyqtProperty(QObject, constant=True)
    def info(self):
        return self._info

    def cover_version(self, path):
        return 2 if os.path.isdir(path) else 1


class InfoCoverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        os.environ.setdefault("QT_QUICK_BACKEND", "software")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for guard in (patch.object(models, "COVERS_DIR", temp.name),
                      patch.object(models, "COVER_CACHE", {}),
                      patch.object(models.MangaItem, "GLOBAL_CACHE", {})):
            guard.start()
            self.addCleanup(guard.stop)
        self.backend = _Backend()
        self.info = self.backend.info
        self.series = self.root / "Серия"
        self.series.mkdir()
        self.volume = self.series / "1.cbz"
        with zipfile.ZipFile(self.volume, "w") as archive:
            archive.writestr("1.png", _png("#00ff00"))
        self.custom = Path(models.get_custom_cover_path(self.series))

    def show_series(self, url):
        with patch("app.info_data.load_cached_info", return_value={"cover_url": url}):
            self.info.show_for(models.MangaItem(self.volume), self.series.name, str(self.series),
                               volumes.compute_local_volumes(str(self.series)))

    def assert_cover(self, url, expected):
        img, size = CoverProvider().requestImage(url.removeprefix("image://cover/"), QSize(45, 65))
        self.assertEqual(size, QSize(45, 65))
        self.assertEqual(img.pixelColor(20, 20).name(), expected)

    def test_series_uses_its_own_custom_cover_and_version(self):
        self.custom.write_bytes(_png("#ff0000"))
        self.show_series("https://example.invalid/online.png")
        self.assertEqual(self.info.localCover, cover_url(str(self.series), True, 2))
        self.assertEqual(self.info.cover, self.info.localCover)
        self.assert_cover(self.info.cover, "#ff0000")

    def test_bad_custom_cover_falls_back_without_modifying_it(self):
        self.show_series("")
        for content in (b"", b"<html>not an image</html>"):
            self.custom.write_bytes(content)
            self.assert_cover(self.info.localCover, "#00ff00")
            self.assertEqual(self.custom.read_bytes(), content)

    def test_folder_of_pages_uses_the_first_page_directly(self):
        folder = self.root / "Книга"
        folder.mkdir()
        (folder / "1.png").write_bytes(_png("#0000ff"))
        self.info.show_for(models.MangaItem(folder), folder.name, str(folder), [])
        self.assertEqual(self.info.localCover, cover_url(str(folder), False, 2))
        self.assert_cover(self.info.localCover, "#0000ff")

    def test_qml_draws_local_until_a_replacement_is_ready(self):
        # Файловые URL имитируют доступное и недоступное изображение без сети.
        other = self.root / "online.png"
        other.write_bytes(_png("#ff0000"))
        missing = (self.root / "missing.png").as_uri()
        self.show_series(missing)
        qml = Path(__file__).resolve().parents[1] / "app" / "qml"
        view = QQuickView()
        view.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        view.resize(1000, 770)
        engine = view.engine()
        engine.addImportPath(str(qml))
        providers = {"cover": CoverProvider(), "icon": IconProvider()}
        for key, provider in providers.items():
            engine.addImageProvider(key, provider)
        engine.rootContext().setContextProperty("backend", self.backend)
        engine.rootContext().setContextProperty("appDisplayFont", "Arial")
        try:
            view.setSource(QUrl.fromLocalFile(str(qml / "pages" / "InfoPage.qml")))
            self.assertIsNotNone(view.rootObject(), view.errors())
            view.show()
            local = view.rootObject().findChild(QQuickItem, "infoLocalCover")
            online = view.rootObject().findChild(QQuickItem, "infoOnlineCover")

            def wait_for_pixel(item, color):
                deadline = time.monotonic() + 4
                expected = QColor(color).getRgb()
                actual = None
                while time.monotonic() < deadline:
                    QTest.qWait(25)
                    if not item.isVisible() or not item.property("loaded"):
                        continue
                    point = item.mapToScene(QPointF(item.width() / 2, item.height() / 2))
                    window = view.grabWindow()
                    center = (point * window.devicePixelRatio()).toPoint()
                    actual = window.pixelColor(center).getRgb()
                    # При программном смешивании слоёв Qt округляет канал 255 до 254.
                    if all(abs(a - b) <= 1 for a, b in zip(actual, expected)):
                        return
                self.fail(f"{item.objectName()} — ожидался {expected}, в окне {actual}")

            wait_for_pixel(local, "#00ff00")
            self.info.set("cover", other.as_uri())
            wait_for_pixel(online, "#ff0000")
            self.info.set("cover", missing)
            wait_for_pixel(local, "#00ff00")
        finally:
            view.close()
            view.deleteLater()
            self.app.sendPostedEvents(view, QEvent.Type.DeferredDelete)
