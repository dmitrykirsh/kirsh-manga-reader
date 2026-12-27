"""Картинки с сайтов, защищённых от хотлинка (обложки в поиске окна «Скачать мангу»).

QML Image не умеет задавать заголовки запроса, а обложки MangaLib (cover.imglib.info)
без Referer сайта отвечают 403 — в поиске вместо обложек были пустые карточки.
Такие адреса QML получает в виде image://remote/<url-encoded адрес>, а скачивает их
RemoteImageProvider через requests с нужным Referer.
"""

import logging
import threading
from collections import OrderedDict
from urllib.parse import quote, unquote, urlparse

import requests
from PyQt6.QtCore import Qt, QSize
from PyQt6.QtGui import QImage
from PyQt6.QtQuick import QQuickImageProvider

from app.image_utils import load_image_bounded

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36")

# Окончание имени хоста -> Referer, без которого хост не отдаёт картинки.
REFERERS = {
    "imglib.info": "https://mangalib.me/",
    "cdnlibs.org": "https://mangalib.me/",
    "mixlib.me": "https://mangalib.me/",
    "hentaicdn.org": "https://hentailib.me/",
}


def referer_for(host):
    host = (host or "").lower()
    for suffix, referer in REFERERS.items():
        if host == suffix or host.endswith("." + suffix):
            return referer
    return None


def qml_image_url(url):
    """Адрес картинки для QML: защищённые хосты — через image://remote, остальные как есть."""
    if not isinstance(url, str) or not url or "\\" in url:
        return ""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username is not None:
            return ""
    except ValueError:
        return ""
    if referer_for(parsed.hostname):
        return "image://remote/" + quote(url, safe="")
    return url


class RemoteImageProvider(QQuickImageProvider):
    """image://remote/<url-encoded адрес> — картинка с подстановкой Referer сайта."""

    CACHE_SIZE = 200  # обложек; повторный поиск не качает их заново
    CACHE_BYTES = 32 * 1024 * 1024
    MAX_IMAGE_BYTES = 8 * 1024 * 1024

    def __init__(self):
        super().__init__(QQuickImageProvider.ImageType.Image)
        self._cache = OrderedDict()
        self._cache_bytes = 0
        self._lock = threading.Lock()  # провайдер вызывается из нескольких потоков загрузки QML

    def _fetch(self, url):
        with self._lock:
            if url in self._cache:
                self._cache.move_to_end(url)
                return self._cache[url]
        headers = {"User-Agent": USER_AGENT, "Accept": "image/webp,image/png,image/jpeg,image/*;q=0.8"}
        referer = referer_for(urlparse(url).hostname)
        if not referer or not qml_image_url(url):
            raise ValueError("Недопустимый адрес обложки")
        headers["Referer"] = referer
        content = bytearray()
        with requests.get(url, headers=headers, stream=True, timeout=15) as resp:
            resp.raise_for_status()
            for chunk in resp.iter_content(64 * 1024):
                if len(content) + len(chunk) > self.MAX_IMAGE_BYTES:
                    raise ValueError("Обложка слишком большая")
                content.extend(chunk)
        data = bytes(content)
        with self._lock:
            self._cache_bytes -= len(self._cache.pop(url, b""))
            self._cache[url] = data
            self._cache_bytes += len(data)
            while len(self._cache) > self.CACHE_SIZE or self._cache_bytes > self.CACHE_BYTES:
                _, removed = self._cache.popitem(last=False)
                self._cache_bytes -= len(removed)
        return data

    def requestImage(self, id, requestedSize):
        url = unquote(id)
        try:
            data = self._fetch(url)
            img = load_image_bounded(data)
        except Exception as e:
            logging.info(f"Картинка {url} не загрузилась: {e}")
            return QImage(), QSize()
        if img.isNull():
            return QImage(), QSize()
        if requestedSize.width() > 0 and img.width() > requestedSize.width():
            img = img.scaledToWidth(requestedSize.width(), Qt.TransformationMode.SmoothTransformation)
        return img, QSize(img.width(), img.height())
